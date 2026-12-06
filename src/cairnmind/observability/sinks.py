"""Private, symlink-safe rotating file sink for structured operational and audit logs (#810)."""
from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path

from cairnmind.pal.private_files import ensure_private_dir, is_link, make_private, open_no_follow
from cairnmind.pal.system_links import passes_planted_link


class PrivateRotatingFileSink:
    """Thread-safe appending file sink with atomic rotation and 0600 / user-only ACLs."""

    def __init__(self, path: Path | str, *, max_bytes: int = 10 * 1024 * 1024, backup_count: int = 5) -> None:
        self.path = Path(path)
        self.max_bytes = max(65536, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self._lock = threading.Lock()
        self._disabled = passes_planted_link(self.path)

    def _rotate_locked(self) -> None:
        if self.backup_count <= 0:
            with contextlib.suppress(OSError):
                if not is_link(self.path):
                    self.path.unlink(missing_ok=True)
            return
        for index in range(self.backup_count, 0, -1):
            src = self.path if index == 1 else self.path.with_name(f"{self.path.name}.{index - 1}")
            dst = self.path.with_name(f"{self.path.name}.{index}")
            if not src.exists() or is_link(src) or is_link(dst):
                continue
            with contextlib.suppress(OSError):
                os.replace(src, dst)
                make_private(dst)

    def write_line(self, line: str) -> bool:
        """Append one sanitized line; never raises to callers if disk permissions or space fail."""
        if self._disabled:
            return False
        encoded = (line.rstrip("\r\n") + "\n").encode("utf-8", errors="replace")
        with self._lock:
            try:
                if passes_planted_link(self.path) or is_link(self.path):
                    self._disabled = True
                    return False
                ensure_private_dir(self.path.parent)
                if self.path.exists():
                    stat_info = self.path.lstat()
                    if stat_info.st_size + len(encoded) > self.max_bytes:
                        self._rotate_locked()
                fd = open_no_follow(self.path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
                try:
                    os.write(fd, encoded)
                finally:
                    os.close(fd)
                make_private(self.path)
                return True
            except (OSError, ValueError):
                return False
