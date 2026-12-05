"""Download, verify, isolate, and execute pinned SCIP indexers across Linux, macOS, and Windows.

Security invariants:
- Direct binary downloads are verified against exact pinned SHA-256 digests before use, and a cached binary is
  checked again against the digest recorded at install.
- An indexer with no pinned digest is never fetched or installed (no go install, dotnet tool, composer,
  docker pull): it is used only when the person put it on PATH, never through the current directory.
- Indexers and the builds they start get a minimal environment (see ``_ENV_KEEP``), never the service's own.
- Non-loopback downloads require HTTPS with TLS verification enabled.
- All downloaded binaries, toolchains, and temporary index outputs live under
  ``<data_dir>/runtime/scip/`` with owner-only private permissions.
- Archive extraction rejects absolute paths, path traversal (``..``), symlinks, and
  decompression bombs.
- Indexer subprocesses never write ``index.scip`` into the user's git working tree; they
  run in isolated process groups/Job Objects killed completely on timeout.
- Optional Docker fallback (for indexers without native binaries on a host, such as
  ``scip-clang`` and ``scip-ruby`` on Windows) runs with ``--network=none`` and mounts
  the project root read-only (``:ro``).
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import subprocess
import tarfile
import time
import urllib.request
import zipfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from cairnmind.config import Settings
from cairnmind.pal import kill_log
from cairnmind.pal.file_locks import locked_path
from cairnmind.pal.private_files import (
    atomic_replace,
    ensure_private_dir,
    is_link,
    is_reparse_point,
    make_executable,
    make_private,
    write_durable_private,
)
from cairnmind.pal.process_control import ProcessJob, job_popen_kwargs
from cairnmind.scip.scip_registry import (
    INDEXERS,
    BinaryAsset,
    IndexerSpec,
    detect_project_languages,
    find_compile_commands,
    host_platform,
)

MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024  # 256 MiB compressed asset ceiling
MAX_EXTRACTED_BYTES = 512 * 1024 * 1024  # 512 MiB extracted binary ceiling
_COPY_CHUNK_BYTES = 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
log = logging.getLogger(__name__)


class ScipError(RuntimeError):
    """Base error for SCIP indexer installation or execution failures."""


class ScipChecksumError(ScipError):
    """Raised when a downloaded indexer asset fails exact SHA-256 verification."""


class ScipRunError(ScipError):
    """Raised when running a SCIP indexer fails or times out."""


@dataclass(slots=True)
class InstalledIndexer:
    """Resolved installation state for one SCIP indexer on the current host."""
    indexer_id: str
    version: str
    status: str  # ready | docker | missing_toolchain | not_installed | unsupported_platform | download_disabled | install_failed
    mode: str  # native | path | docker | none
    executable: Path | None = None
    missing_tools: list[str] = field(default_factory=list)
    docker_image: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "indexer_id": self.indexer_id,
            "version": self.version,
            "status": self.status,
            "mode": self.mode,
            "executable": str(self.executable) if self.executable else None,
            "missing_tools": list(self.missing_tools),
            "docker_image": self.docker_image or None,
            "detail": self.detail or None,
        }


def scip_runtime_dir(settings: Settings) -> Path:
    """Private runtime root for cached SCIP indexers and temporary index outputs."""
    return settings.data_dir / "runtime" / "scip"


def _ensure_private_tree(root: Path, *parts: str) -> Path:
    """Create nested private directories under ``root`` without weakening permissions."""
    current = ensure_private_dir(root)
    for part in parts:
        current = ensure_private_dir(current / part)
    return current


def _resolve_java_for_scip(settings: Settings) -> str | None:
    """Locate Java 21+ using Cairnmind's managed runtime first, then PATH."""
    try:
        from cairnmind.storage.engine import managed_java_executable, resolve_java
        managed = managed_java_executable(settings)
        if managed and Path(managed).is_file():
            return managed
        resolved = resolve_java(settings)
        if resolved:
            return resolved
    except (OSError, RuntimeError, ValueError) as exc:
        log.debug("Managed Java lookup failed; falling back to PATH: %s", exc)
    return shutil.which("java")


def _find_host_tool(settings: Settings, tool: str, *, passive: bool = False) -> str | None:
    if tool == "java":
        if passive:
            configured = settings.java_executable
            if isinstance(configured, str) and configured and Path(configured).is_file():
                return configured
            return shutil.which("java")
        return _resolve_java_for_scip(settings)
    return shutil.which(tool)


def _missing_host_tools(settings: Settings, spec: IndexerSpec, *, passive: bool = False) -> list[str]:
    return [tool for tool in spec.required_tools if not _find_host_tool(settings, tool, passive=passive)]


def _is_usable_file(path: Path) -> bool:
    try:
        return path.is_file() and not is_link(path) and not is_reparse_point(path)
    except OSError:
        return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_COPY_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_verified_install(target: Path, install_dir: Path) -> bool:
    """A cached binary counts only while it still has the digest recorded when it was verified and extracted."""
    if not _is_usable_file(target):
        return False
    try:
        recorded = json.loads((install_dir / ".installed.json").read_text(encoding="utf-8")).get("binary_sha256")
        return isinstance(recorded, str) and hmac.compare_digest(_sha256_file(target), recorded)
    except (OSError, ValueError, AttributeError):
        return False


def _path_indexer(name: str) -> str | None:
    """The indexer named ``name`` on PATH, never one found through the current directory (a repository's own binary)."""
    def inside_cwd(candidate: Path) -> bool:
        try:
            return Path.cwd().resolve() in (candidate.resolve(), *candidate.resolve().parents)
        except (OSError, ValueError, RuntimeError):
            return True

    entries = [e for e in os.environ.get("PATH", "").split(os.pathsep) if e and Path(e).is_absolute()]
    # On Windows which() tries the current directory first, but a name that holds a directory is looked up only
    # there: so ask for each absolute entry on its own.
    for entry in entries:
        if inside_cwd(Path(entry)):
            continue
        found = shutil.which(os.path.join(entry, name))
        # What it returns must still be absolute and outside the current directory.
        if found and Path(found).is_absolute() and not inside_cwd(Path(found)):
            return found
    return None


def _validate_download_url(url: str) -> None:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https":
        return
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return
    raise ScipError(f"Refusing non-HTTPS indexer download URL: {url}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect target against the HTTPS-only (or loopback HTTP) rule."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_verified(url: str, expected_sha256: str, staging_dir: Path) -> Path:
    """Download ``url`` into ``staging_dir``, enforcing size cap and exact SHA-256."""
    _validate_download_url(url)
    tmp_path = staging_dir / f".download-{secrets.token_hex(8)}.tmp"
    hasher = hashlib.sha256()
    total = 0
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    try:
        # Keep the environment's proxy and CA trust for release downloads (as in engine.py).
        with opener.open(url, timeout=120) as response, tmp_path.open("wb") as handle:
            while True:
                chunk = response.read(_COPY_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise ScipError(
                        f"Downloaded indexer exceeds {MAX_DOWNLOAD_BYTES} bytes limit"
                    )
                hasher.update(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        make_private(tmp_path)
        actual = hasher.hexdigest().lower()
        if not hmac.compare_digest(actual, expected_sha256.lower()):
            raise ScipChecksumError(
                f"SHA-256 mismatch for {url}: expected {expected_sha256.lower()}, got {actual}"
            )
        return tmp_path
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _safe_member_name(name: str) -> str:
    """Reject absolute or traversal archive member paths and return clean POSIX path."""
    norm = name.replace("\\", "/")
    if not norm or norm.startswith("/") or "\x00" in norm:
        raise ScipError(f"Unsafe archive member path: {name!r}")
    parts = PurePosixPath(norm).parts
    if any(part in ("..", "") for part in parts) or (parts and ":" in parts[0]):
        raise ScipError(f"Unsafe archive member path: {name!r}")
    return norm


def _copy_bounded(src, dst_path: Path) -> None:
    """Copy bytes from stream ``src`` to ``dst_path`` with a strict decompression cap."""
    written = 0
    with dst_path.open("wb") as handle:
        while True:
            chunk = src.read(_COPY_CHUNK_BYTES)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_EXTRACTED_BYTES:
                raise ScipError(f"Extracted indexer exceeds {MAX_EXTRACTED_BYTES} bytes limit")
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())


def _extract_asset(downloaded: Path, asset: BinaryAsset, install_dir: Path) -> Path:
    """Extract verified ``downloaded`` archive/binary safely into ``install_dir``."""
    target = install_dir / asset.binary_name
    staged = install_dir / f".extract-{secrets.token_hex(8)}.tmp"
    try:
        if asset.archive == "raw":
            atomic_replace(downloaded, target)
            make_executable(target)
            return target
        if asset.archive == "gz":
            with gzip.open(downloaded, "rb") as gz_in:
                _copy_bounded(gz_in, staged)
        elif asset.archive == "tar.gz":
            found = False
            with tarfile.open(downloaded, "r:gz") as archive:
                for member in archive.getmembers():
                    clean = _safe_member_name(member.name)
                    if member.issym() or member.islnk() or member.isdev():
                        raise ScipError(f"Refusing special tar member: {member.name!r}")
                    if member.isfile() and PurePosixPath(clean).name == asset.binary_name:
                        extracted = archive.extractfile(member)
                        if extracted is None:
                            raise ScipError(f"Unable to read tar member {member.name!r}")
                        with extracted:
                            _copy_bounded(extracted, staged)
                        found = True
                        break
            if not found:
                raise ScipError(f"Binary {asset.binary_name!r} not found in archive")
        elif asset.archive == "zip":
            found = False
            with zipfile.ZipFile(downloaded, "r") as archive:
                for info in archive.infolist():
                    clean = _safe_member_name(info.filename)
                    if info.is_dir():
                        continue
                    # Reject Unix symlink entries encoded in zip external_attr
                    unix_mode = (info.external_attr >> 16) & 0o170000
                    if unix_mode == 0o120000:
                        raise ScipError(f"Refusing symlink in zip archive: {info.filename!r}")
                    if PurePosixPath(clean).name == asset.binary_name:
                        with archive.open(info, "r") as zipped:
                            _copy_bounded(zipped, staged)
                        found = True
                        break
            if not found:
                raise ScipError(f"Binary {asset.binary_name!r} not found in zip archive")
        else:
            raise ScipError(f"Unsupported archive format: {asset.archive!r}")
        make_executable(staged)
        atomic_replace(staged, target)
        return target
    finally:
        staged.unlink(missing_ok=True)
        downloaded.unlink(missing_ok=True)


# What an indexer, and any build it starts, may see: where tools and caches live, never a token, a password or a
# CAIRNMIND_* variable of the service. Names only; a proxy is left out because its value can carry credentials.
_ENV_KEEP = frozenset({
    "PATH", "PATHEXT", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "JAVA_HOME", "CARGO_HOME", "RUSTUP_HOME",
    "GOPATH", "GOROOT", "GOCACHE", "DOTNET_ROOT", "GRADLE_USER_HOME", "DOCKER_HOST", "DOCKER_CONFIG",
})


def _indexer_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.upper() in _ENV_KEEP}


def _run_managed_process(
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 300.0,
) -> tuple[int, str, str]:
    """Run subprocess in an isolated process group / Windows Job Object, killing whole tree on timeout."""
    proc = None
    job = None
    waited = False
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            env=_indexer_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **job_popen_kwargs(),
        )
        job = ProcessJob()
        job.adopt(proc.pid)
        stdout_b, stderr_b = proc.communicate(timeout=timeout)
        waited = True
    except subprocess.TimeoutExpired:
        if job is not None:
            with suppress(OSError):
                job.terminate()
        if proc is not None:
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                kill_log.record(proc.pid)
                with suppress(OSError):
                    proc.kill()
                with suppress(OSError):
                    proc.communicate()
            except OSError:
                with suppress(OSError):
                    proc.kill()
            waited = True
        raise ScipRunError(f"Command timed out after {timeout:.0f}s: {argv[0]}") from None
    except OSError as exc:
        if job is not None:
            with suppress(OSError):
                job.terminate()
        raise ScipRunError(f"Failed to run {argv[0]}: {exc}") from exc
    except BaseException:
        if job is not None:
            with suppress(OSError):
                job.terminate()
        raise
    finally:
        if proc is not None and not waited:
            with suppress(OSError):
                proc.kill()
            if hasattr(proc, "wait"):
                with suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
            for stream_name in ("stdout", "stderr"):
                stream = getattr(proc, stream_name, None)
                if stream is not None and hasattr(stream, "close"):
                    with suppress(OSError):
                        stream.close()
        if job is not None:
            job.close()
    if proc is None:
        raise ScipRunError(f"Failed to start {argv[0]}")
    stdout = stdout_b.decode("utf-8", "replace") if isinstance(stdout_b, bytes) else (stdout_b or "")
    stderr = stderr_b.decode("utf-8", "replace") if isinstance(stderr_b, bytes) else (stderr_b or "")
    return proc.returncode, stdout, stderr


def ensure_indexer(
    settings: Settings,
    indexer_id: str,
    *,
    allow_download: bool = True,
    platform_override: tuple[str, str] | None = None,
) -> InstalledIndexer:
    """Ensure ``indexer_id`` is available in ``<data_dir>/runtime/scip/`` or via Docker fallback."""
    if indexer_id not in INDEXERS:
        raise ValueError(f"Unknown SCIP indexer: {indexer_id!r}")
    spec = INDEXERS[indexer_id]
    os_name, arch = platform_override or host_platform()
    asset = spec.assets.get((os_name, arch))
    missing_tools = _missing_host_tools(settings, spec)

    runtime_root = scip_runtime_dir(settings)
    install_dir = runtime_root / spec.indexer_id / spec.version

    # 1. Direct pinned binary release asset for this platform.
    if asset is not None:
        target = install_dir / asset.binary_name
        if not _is_verified_install(target, install_dir):
            if not allow_download:
                return InstalledIndexer(
                    indexer_id=spec.indexer_id,
                    version=spec.version,
                    status="download_disabled",
                    mode="native",
                    missing_tools=missing_tools,
                    detail=("Indexer binary is present but no longer matches the digest recorded at install: "
                            "run `cairnmind scip install`." if _is_usable_file(target)
                            else "Indexer binary is not installed locally and downloading is disabled."),
                )
            _ensure_private_tree(settings.data_dir, "runtime", "scip", spec.indexer_id, spec.version)
            staging_dir = _ensure_private_tree(settings.data_dir, "runtime", "scip", "downloads")
            lock_path = runtime_root / f".{spec.indexer_id}.lock"
            with locked_path(lock_path):
                if not _is_verified_install(target, install_dir):
                    downloaded = _download_verified(asset.url, asset.sha256, staging_dir)
                    target = _extract_asset(downloaded, asset, install_dir)
                    write_durable_private(
                        install_dir / ".installed.json",
                        json.dumps(
                            {
                                "indexer_id": spec.indexer_id,
                                "version": spec.version,
                                "sha256": asset.sha256,
                                "binary_sha256": _sha256_file(target),
                                "binary": asset.binary_name,
                                "installed_at": time.time(),
                            },
                            indent=2,
                        )
                        + "\n",
                        prefix=".meta-",
                    )
        if missing_tools:
            return InstalledIndexer(
                indexer_id=spec.indexer_id,
                version=spec.version,
                status="missing_toolchain",
                mode="native",
                executable=target,
                missing_tools=missing_tools,
                detail=f"Missing required host tool(s): {', '.join(missing_tools)}",
            )
        return InstalledIndexer(
            indexer_id=spec.indexer_id,
            version=spec.version,
            status="ready",
            mode="native",
            executable=target,
        )

    # 2. No checksum is kept for it, so Cairnmind never fetches or installs it (no go install, dotnet tool, composer):
    # it is used only when the person put it on PATH.
    if spec.ecosystem_installer:
        found = _path_indexer(spec.indexer_id)
        if not found:
            return InstalledIndexer(
                indexer_id=spec.indexer_id,
                version=spec.version,
                status="not_installed",
                mode="path",
                missing_tools=missing_tools,
                detail=(f"{spec.indexer_id} has no pinned checksum, so Cairnmind does not download it: install it "
                        f"yourself ({spec.ecosystem_installer}: {spec.ecosystem_package}) and put it on PATH."),
            )
        return InstalledIndexer(
            indexer_id=spec.indexer_id,
            version=spec.version,
            status="missing_toolchain" if missing_tools else "ready",
            mode="path",
            executable=Path(found),
            missing_tools=missing_tools,
            detail=f"Missing required host tool(s): {', '.join(missing_tools)}" if missing_tools else "",
        )

    # 3. Optional Docker fallback for platforms without native binaries (e.g. scip-clang/scip-ruby on Windows).
    if spec.docker_image and settings.scip_docker_fallback and shutil.which("docker"):
        return InstalledIndexer(
            indexer_id=spec.indexer_id,
            version=spec.version,
            status="docker",
            mode="docker",
            docker_image=spec.docker_image,
            detail=(f"Using Docker fallback ({spec.docker_image}) with --network=none; Cairnmind never pulls it, "
                    f"so `docker pull {spec.docker_image}` yourself first."),
        )

    return InstalledIndexer(
        indexer_id=spec.indexer_id,
        version=spec.version,
        status="unsupported_platform",
        mode="none",
        docker_image=spec.docker_image,
        detail=(
            f"{spec.indexer_id} has no native binary for {os_name}/{arch}. "
            + ("Install Docker for offline container fallback or use `cairnmind scip import`."
               if spec.docker_image else "Use `cairnmind scip import` with a CI-generated index.")
        ),
    )


def _indexer_command(
    settings: Settings,
    installed: InstalledIndexer,
    root: Path,
    out_file: Path,
) -> tuple[list[str], Path]:
    """Build exact argv and cwd for executing an installed SCIP indexer."""
    indexer_id = installed.indexer_id
    if installed.mode == "docker":
        docker_exe = shutil.which("docker")
        if not docker_exe:
            raise ScipRunError("Docker executable is not available for SCIP fallback.")
        out_dir = out_file.parent
        docker_prefix = [
            docker_exe,
            "run",
            "--rm",
            "--pull=never",  # the image is a mutable tag with no digest here: never fetched, used only if already present
            "--network=none",
            "-v",
            f"{root}:/workspace:ro",
            "-v",
            f"{out_dir}:/out:rw",
            "-w",
            "/workspace",
            installed.docker_image,
        ]
        if indexer_id == "scip-clang":
            compdb = find_compile_commands(root)
            if compdb is None:
                raise ScipRunError(
                    "C/C++ SCIP indexing requires compile_commands.json "
                    "(e.g. `cmake -DCMAKE_EXPORT_COMPILE_COMMANDS=ON`) or `cairnmind scip import`."
                )
            rel_compdb = compdb.relative_to(root).as_posix()
            return (
                [*docker_prefix, "--compdb-path", f"/workspace/{rel_compdb}", "--index-output-path", "/out/index.scip"],
                root,
            )
        if indexer_id == "scip-ruby":
            return ([*docker_prefix, "--index-file", "/out/index.scip"], root)
        raise ScipRunError(f"Docker fallback is not configured for {indexer_id}")

    if installed.executable is None:
        raise ScipRunError(f"Indexer {indexer_id} is not ready ({installed.status}): {installed.detail}")
    exe = str(installed.executable)

    if indexer_id == "scip-go":
        return ([exe, "--output", str(out_file)], root)
    if indexer_id == "rust-analyzer":
        return ([exe, "scip", ".", "--output", str(out_file)], root)
    if indexer_id == "scip-java":
        java_exe = _resolve_java_for_scip(settings)
        if not java_exe:
            raise ScipRunError("Java 21+ is required to run scip-java.")
        return ([java_exe, "-jar", exe, "index", "--output", str(out_file)], root)
    if indexer_id == "scip-clang":
        compdb = find_compile_commands(root)
        if compdb is None:
            raise ScipRunError(
                "C/C++ SCIP indexing requires compile_commands.json "
                "(e.g. `cmake -DCMAKE_EXPORT_COMPILE_COMMANDS=ON`) or `cairnmind scip import`."
            )
        return ([exe, "--compdb-path", str(compdb), "--index-output-path", str(out_file)], root)
    if indexer_id == "scip-dotnet":
        return ([exe, "index", "--output", str(out_file)], root)
    if indexer_id == "scip-php":
        php_exe = shutil.which("php")
        if not php_exe:
            raise ScipRunError("php executable is required to run scip-php.")
        return ([php_exe, exe, "--output", str(out_file)], root)
    if indexer_id == "scip-ruby":
        return ([exe, "--index-file", str(out_file)], root)
    raise ScipRunError(f"No invocation command defined for {indexer_id}")


def run_indexer(
    settings: Settings,
    indexer_id: str,
    root: Path,
    *,
    installed: InstalledIndexer | None = None,
    timeout: float | None = None,
) -> Path:
    """Run ``indexer_id`` against ``root`` and return path to generated ``index.scip``.

    Caller is responsible for deleting the returned file's parent temp directory after
    ingestion (``cleanup_temp_index(path)``).
    """
    try:
        root = Path(root).resolve()
        is_dir = root.is_dir()
    except (OSError, ValueError, RuntimeError) as exc:
        raise ScipRunError(f"Project directory cannot be resolved: {exc}") from None
    if not is_dir:
        raise ScipRunError(f"Project directory does not exist: {root}")
    resolved = installed or ensure_indexer(settings, indexer_id, allow_download=False)
    if resolved.status not in {"ready", "docker"}:
        raise ScipRunError(resolved.detail or f"Indexer {indexer_id} unavailable ({resolved.status})")

    run_dir = _ensure_private_tree(settings.data_dir, "runtime", "scip", "tmp", uuid4().hex)
    out_file = run_dir / "index.scip"
    budget = float(timeout if timeout is not None else settings.scip_timeout)
    try:
        argv, cwd = _indexer_command(settings, resolved, root, out_file)
        rc, stdout, stderr = _run_managed_process(argv, cwd=cwd, timeout=budget)
        if rc != 0:
            snippet = (stderr or stdout).strip()[-800:]
            raise ScipRunError(f"{indexer_id} exited with code {rc}: {snippet}")
        if not _is_usable_file(out_file) or out_file.stat().st_size == 0:
            # Some indexers (e.g. older scip-dotnet/scip-ruby) write index.scip in cwd if --output is ignored.
            raise ScipRunError(f"{indexer_id} completed without writing {out_file.name}")
        return out_file
    except BaseException:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise


def cleanup_temp_index(scip_path: Path) -> None:
    """Remove temporary directory created by ``run_indexer``."""
    parent = Path(scip_path).parent
    if parent.parent.name == "tmp":
        shutil.rmtree(parent, ignore_errors=True)


def scip_status(
    settings: Settings,
    root: Path | None = None,
    *,
    platform_override: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Strictly read-only SCIP readiness report (zero downloads, zero filesystem writes)."""
    os_name, arch = platform_override or host_platform()
    runtime_root = scip_runtime_dir(settings)
    docker_ok = bool(shutil.which("docker"))
    indexers_report: dict[str, dict[str, Any]] = {}

    for indexer_id, spec in INDEXERS.items():
        asset = spec.assets.get((os_name, arch))
        missing_tools = _missing_host_tools(settings, spec, passive=True)
        install_dir = runtime_root / spec.indexer_id / spec.version
        if asset is not None:
            candidate = install_dir / asset.binary_name
            is_installed = _is_verified_install(candidate, install_dir)
            mode = "native"
        elif spec.ecosystem_installer:
            found = _path_indexer(spec.indexer_id)
            candidate = Path(found) if found else None
            is_installed = candidate is not None
            mode = "path"
        elif spec.docker_image and settings.scip_docker_fallback and docker_ok:
            candidate = None
            is_installed = False
            mode = "docker"
        else:
            candidate = None
            is_installed = False
            mode = "none"

        indexers_report[indexer_id] = {
            "version": spec.version,
            "languages": list(spec.languages),
            "installed": is_installed,
            "mode": mode,
            "executable": str(candidate) if (candidate and is_installed) else None,
            "missing_tools": missing_tools,
            "docker_image": spec.docker_image or None,
        }

    report: dict[str, Any] = {
        "mode": settings.scip_mode,
        "timeout": settings.scip_timeout,
        "docker_fallback": settings.scip_docker_fallback,
        "docker_available": docker_ok,
        "platform": f"{os_name}/{arch}",
        "runtime_dir": str(runtime_root),
        "indexers": indexers_report,
    }
    if root is not None:
        report["detected_languages"] = detect_project_languages(root)
    return report
