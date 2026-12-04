"""CLI commands for multi-language SCIP code indexing."""
from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from cairnmind.cli_cmds import io as _io
from cairnmind.cli_cmds.cli_arguments import (
    ProjectArg,
)
from cairnmind.cli_cmds.io import initialized


def register(apps: dict[str, typer.Typer]) -> None:
    scip_app = apps["scip_app"]

    @scip_app.command("status")
    def scip_status_cmd(
        ctx: typer.Context,
        project: Annotated[
            str | None,
            typer.Argument(metavar="[PROJECT]", help="Optional project name or id to detect languages in."),
        ] = None,
        root: Annotated[Path | None, typer.Option("--root", help="Optional folder path to detect SCIP languages in.")] = None,
    ):
        """Show installed SCIP indexers, host toolchains, and detected languages. Read-only."""
        from cairnmind.scip.scip_manager import scip_status
        target_root = root
        if project:
            store = _io.store_for_read(ctx.obj)
            selected = _io.resolve_project(store, project)
            scoped = _io.actor_scope(store, selected["id"], root)
            if target_root is None:
                target_root = Path(scoped or selected["root"])
        elif root is not None and _io.session_value("SESSION_ID"):
            raise typer.BadParameter("A model session must inspect SCIP status of its own project.")
        _io.output(scip_status(ctx.obj, target_root))

    @scip_app.command("install")
    @initialized
    def scip_install_cmd(
        ctx: typer.Context,
        targets: Annotated[
            list[str] | None,
            typer.Argument(
                metavar="[TARGETS]...",
                help="Languages (go, rust, java, kotlin, c, cpp, csharp, php, ruby) or indexer IDs. Omit for all.",
            ),
        ] = None,
    ):
        """Download and verify pinned SCIP indexers into Cairnmind's private runtime directory."""
        if _io.session_value("SESSION_ID"):
            raise typer.BadParameter("A model session cannot install SCIP indexers; a person runs this command.")
        from cairnmind.scip.scip_manager import ScipError, ensure_indexer
        from cairnmind.scip.scip_registry import INDEXERS, LANGUAGE_TO_INDEXER

        if not targets:
            indexer_ids = list(INDEXERS.keys())
        else:
            indexer_ids = []
            for item in targets:
                key = item.strip().lower()
                mapped = key if key in INDEXERS else LANGUAGE_TO_INDEXER.get(key)
                if not mapped:
                    _io.refuse(f"Unknown SCIP language or indexer: {item!r}")
                if mapped not in indexer_ids:
                    indexer_ids.append(mapped)

        results = {}
        failed = False
        for indexer_id in indexer_ids:
            try:
                installed = ensure_indexer(ctx.obj, indexer_id, allow_download=True)
                results[indexer_id] = installed.to_dict()
            except (ScipError, ValueError, OSError) as exc:
                failed = True
                results[indexer_id] = {"indexer_id": indexer_id, "status": "install_failed", "error": str(exc)}
        _io.output({"indexers": results})
        if failed:
            raise typer.Exit(1)

    @scip_app.command("index")
    @initialized
    def scip_index_cmd(
        ctx: typer.Context,
        project: ProjectArg,
        lang: Annotated[
            list[str] | None,
            typer.Option("--lang", help="Limit indexing to specific language(s). Repeatable."),
        ] = None,
        worktree: Annotated[Path | None, typer.Option("--worktree", help="Registered project folder to index.")] = None,
        no_download: Annotated[
            bool, typer.Option("--no-download", help="Use only already-installed indexers; do not download.")
        ] = False,
    ):
        """Run SCIP indexer(s) for a project and update its ArcadeDB code graph immediately."""
        if _io.session_value("SESSION_ID"):
            raise typer.BadParameter("A model session cannot run SCIP indexing; a person runs this command.")
        from cairnmind.scip.scip_ingest import index_project_scip
        store = _io.store_for(ctx.obj)
        result = index_project_scip(
            store,
            ctx.obj,
            project,
            languages=lang or None,
            worktree=worktree,
            allow_download=not no_download,
        )
        _io.output(result)
        if result.get("errors"):
            raise typer.Exit(1)

    @scip_app.command("import")
    @initialized
    def scip_import_cmd(
        ctx: typer.Context,
        project: ProjectArg,
        index_file: Annotated[
            Path,
            typer.Argument(
                metavar="INDEX_FILE",
                exists=True,
                dir_okay=False,
                readable=True,
                help="Path to an externally or CI-generated binary SCIP index (index.scip).",
            ),
        ],
        root: Annotated[Path | None, typer.Option("--root", help="Registered project folder the SCIP paths are relative to.")] = None,
        manifest: Annotated[
            Path | None,
            typer.Option(
                "--manifest", exists=True, dir_okay=False, readable=True,
                help="JSON list of {path, sha256} for every file the index was built from (`cairnmind scip manifest` "
                     "makes it). A document whose file differs, is absent or is not named is left out and listed.",
            ),
        ] = None,
        matches_current_tree: Annotated[
            bool,
            typer.Option("--matches-current-tree", help="State that this index was built from the files as they are now "
                                                        "(recorded in the result). Needed when there is no --manifest."),
        ] = False,
    ):
        """Import an externally generated index.scip into a project's ArcadeDB code graph; needs --manifest or --matches-current-tree."""
        if _io.session_value("SESSION_ID"):
            raise typer.BadParameter("A model session cannot import SCIP indexes; a person runs this command.")
        from cairnmind.cli_cmds.first_start import SCIP_IMPORT_NEEDS_TREE
        from cairnmind.scip.scip_ingest import apply_scip_index, read_manifest
        if manifest is None and not matches_current_tree:
            _io.refuse(SCIP_IMPORT_NEEDS_TREE)
        store = _io.store_for(ctx.obj)
        proj = _io.resolve_project(store, project)
        target_root = root if root is not None else Path(proj["root"])
        try:
            hashes = read_manifest(manifest, target_root) if manifest is not None else None
        except (OSError, ValueError) as exc:
            _io.refuse(f"The manifest is refused: {exc}")
        result = apply_scip_index(store, proj["id"], target_root, index_file.expanduser().resolve(),
                                  content_hashes=hashes, stated_by_person=hashes is None)
        _io.output({**result, "tree_match": "manifest"} if hashes is not None else result)  # the maker's claim, not our hashes

    @scip_app.command("manifest")
    def scip_manifest_cmd(
        index_file: Annotated[
            Path,
            typer.Argument(metavar="INDEX_FILE", exists=True, dir_okay=False, readable=True,
                           help="The binary SCIP index (index.scip) just made from the files in --root."),
        ],
        root: Annotated[Path | None, typer.Option("--root", help="The folder the index was built from; default: here.")] = None,
    ):
        """Write INDEX_FILE.manifest.json beside the index: the SHA-256 of each file it names, for `scip import --manifest`. Run it right after the indexer."""
        if _io.session_value("SESSION_ID"):
            raise typer.BadParameter("A model session cannot write a SCIP manifest; a person runs this command.")
        from cairnmind.scip.scip_ingest import write_manifest
        try:
            written, count = write_manifest(index_file.expanduser().resolve(), root if root is not None else Path.cwd())
        except (OSError, ValueError) as exc:
            _io.refuse(f"The manifest cannot be made: {exc}")
        _io.output({"manifest": str(written), "documents": count})

    @scip_app.command("enable")
    @initialized
    def scip_enable_cmd(
        ctx: typer.Context,
        project: ProjectArg,
        yes: Annotated[bool, typer.Option("--yes", help="Turn it on for the project; without it nothing changes.")] = False,
    ):
        """Say which indexers would run in the background for a project, from where, and that they may run its build; with --yes turn that on and install the pinned ones."""
        if _io.session_value("SESSION_ID"):
            raise typer.BadParameter("A model session cannot enable SCIP indexing; a person runs this command.")
        from cairnmind.cli_cmds.first_start import SCIP_ENABLE_NOTE
        from cairnmind.scip import scip_consent
        from cairnmind.scip.scip_manager import ScipError, ensure_indexer
        from cairnmind.scip.scip_registry import detect_project_languages, indexers_for_languages

        proj = _io.resolve_project(_io.store_for_read(ctx.obj), project)
        indexer_ids = indexers_for_languages([item["language"] for item in detect_project_languages(Path(proj["root"]))])
        plan = [scip_consent.describe(indexer_id) for indexer_id in indexer_ids]
        if not yes or not indexer_ids:
            _io.output({"project": proj["name"], "enabled": False, "indexers": plan, "note": SCIP_ENABLE_NOTE})
            return
        installed = {}
        for indexer_id in indexer_ids:
            try:
                installed[indexer_id] = ensure_indexer(ctx.obj, indexer_id, allow_download=True).to_dict()
            except (ScipError, ValueError, OSError) as exc:
                installed[indexer_id] = {"indexer_id": indexer_id, "status": "install_failed", "error": str(exc)}
        failed = any(item.get("status") == "install_failed" for item in installed.values())
        if not failed:  # a failed install records no consent: the output, the file and the exit code agree
            scip_consent.set_allowed(ctx.obj, proj["id"], indexer_ids)
        _io.output({"project": proj["name"], "enabled": not failed, "indexers": plan, "installed": installed})
        if failed:
            raise typer.Exit(1)

    @scip_app.command("disable")
    @initialized
    def scip_disable_cmd(ctx: typer.Context, project: ProjectArg):
        """Turn off background SCIP indexing for a project."""
        if _io.session_value("SESSION_ID"):
            raise typer.BadParameter("A model session cannot disable SCIP indexing; a person runs this command.")
        from cairnmind.scip import scip_consent

        proj = _io.resolve_project(_io.store_for_read(ctx.obj), project)
        scip_consent.set_allowed(ctx.obj, proj["id"], [])
        _io.output({"project": proj["name"], "enabled": False})
