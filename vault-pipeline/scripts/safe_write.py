"""
safe_write.py: replace a file without ever leaving half of it behind.

Writing over a note in place empties it first, so a full disk or a killed
process can destroy the only copy of a paper. Here the new content goes to a
temporary file in the same folder and replaces the original only once it is
complete. If anything fails, the original is untouched and the error is raised.

A symlink stays a symlink: the file it points to is replaced. The temporary
name starts with a dot and does not end in .md, so no vault scan picks it up.
"""

import os
import shutil
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def replacing(path):
    """Yield a binary file; on a clean exit it becomes `path`."""
    target = Path(path).resolve()
    tmp = target.with_name(f".tmp-{os.getpid()}-{target.name[:40]}.part")
    try:
        with open(tmp, "wb") as f:
            yield f
            f.flush()
            os.fsync(f.fileno())
        if target.exists():
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def write_text(path, text, errors="strict"):
    """Replace `path` with `text` as UTF-8. The text is encoded before the file
    is touched, so an encoding error changes nothing."""
    data = text.encode("utf-8", errors)
    with replacing(path) as f:
        f.write(data)
