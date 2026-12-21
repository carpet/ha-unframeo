"""A bounded on-disk cache of the frame's preview copies, for the photo table.

Files live in <root>/<frame key>/<id>.<ext>. The frame key is a hash of the
frame's name, so a name cannot reach outside the cache. A file's mtime marks
when it was last used, and the least recently used go first once the cache is
over its count or size.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
import re
import shutil

MAX_FILES = 300
MAX_BYTES = 50 * 1024 * 1024
# Frame folders only: fetches download into other folders under the root.
_FRAME_DIR = re.compile(r"[0-9a-f]{16}")


class PreviewCache:
    def __init__(
        self, root: Path, *, max_files: int = MAX_FILES, max_bytes: int = MAX_BYTES
    ) -> None:
        self.root = Path(root)
        self.max_files = max_files
        self.max_bytes = max_bytes

    def _dir(self, frame: str) -> Path:
        return self.root / hashlib.sha256(frame.encode()).hexdigest()[:16]

    def get(self, frame: str, photo_id: int) -> Path | None:
        """The cached preview, marked as just used, or None."""
        folder = self._dir(frame)
        for path in folder.glob(f"{photo_id}.*") if folder.is_dir() else ():
            with contextlib.suppress(FileNotFoundError):
                os.utime(path)
                return path
        return None

    def add(self, frame: str, photo_id: int, source: Path) -> Path:
        """Move a fetched preview into the cache, then trim the cache."""
        folder = self._dir(frame)
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob(f"{photo_id}.*"):
            old.unlink(missing_ok=True)
        suffix = Path(source).suffix.lower() or ".jpg"
        target = folder / f"{photo_id}{suffix}"
        shutil.move(source, target)
        os.utime(target)
        self._trim()
        return target

    def keep_only(self, frame: str, ids: set[int]) -> None:
        """Drop the previews of photos no longer on the frame."""
        folder = self._dir(frame)
        if not folder.is_dir():
            return
        for path in folder.iterdir():
            stem = path.name.split(".", 1)[0]
            try:
                keep = int(stem) in ids
            except ValueError:
                keep = False
            if not keep:
                path.unlink(missing_ok=True)

    def _trim(self) -> None:
        files: list[tuple[float, int, Path]] = []
        for path in self.root.glob("*/*"):
            if not _FRAME_DIR.fullmatch(path.parent.name):
                continue
            with contextlib.suppress(FileNotFoundError):
                st = path.stat()
                files.append((st.st_mtime, st.st_size, path))
        files.sort()
        count = len(files)
        total = sum(size for _, size, _ in files)
        for _, size, path in files:
            if count <= self.max_files and total <= self.max_bytes:
                break
            path.unlink(missing_ok=True)
            count -= 1
            total -= size
