"""Writing a file so that a failed write leaves the previous one in place."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def atomic_write(path: Path) -> Generator[Path]:
    """Yield a temporary sibling of *path* to write, then rename it over *path*.

    The rename stays within one folder, so a reader sees the old file or the
    new one, never a partial write. If the block raises, *path* is untouched
    and the temporary file is removed. Its '.part' suffix keeps a file left by
    a hard crash from passing for a project, campaign or recording file.
    """
    tmp = path.with_name(path.name + ".part")
    try:
        yield tmp
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
