"""
safe_write.py: replace a file without ever leaving half of it behind.

Writing over a note in place empties it first, so a full disk or a killed
process can destroy the only copy of a paper. Here the new content goes to a
temporary file in the same folder and replaces the original only once it is
complete. If anything fails, the original is untouched and the error is raised.

A symlink stays a symlink: the file it points to is replaced. The temporary
name starts with a dot and does not end in .md, so no vault scan picks it up.
A file that is not writable is refused: swapping it would only need permission
on the folder, and someone made it read-only on purpose.

replace_body() is for scripts that swap a note's text for a better version. The
user may have written notes in the old text, so it first saves the whole file
to $NAV_DIR/replaced-notes/ (default NAV_DIR: $VAULT_DIR/../nav). Without that
copy the note is not touched.

Every text that a script writes into a note is remembered as a checksum in
$NAV_DIR/_pipeline-texts.txt (create_note, replace_body). As long as the text of
a note is in that list, nobody has edited it, and a later version of the paper
may replace it. Without the list, notes are compared with their source instead
(text_compare.py), which leaves more of them alone.
"""

import hashlib
import os
import re
import shutil
from contextlib import contextmanager
from pathlib import Path


class NoteNotWritten(OSError):
    """This one file was left as it was. Batch scripts log it and go on."""


@contextmanager
def replacing(path):
    """Yield a binary file; on a clean exit it becomes `path`."""
    target = Path(path).resolve()
    if target.exists() and not os.access(target, os.W_OK):
        raise NoteNotWritten(f"{target.name} is read-only")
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


def _nav_dir(path="."):
    vault = Path(os.environ.get("VAULT_DIR") or Path(path).parent).expanduser()
    return vault, Path(os.environ.get("NAV_DIR") or vault.parent / "nav").expanduser()


def _checksum(text):
    """Of a note's text without its header. Spaces and line breaks do not count."""
    text = re.sub(r"\A---\n.*?\n---[ \t]*(?:\n|\Z)", "", text, count=1, flags=re.DOTALL)
    return hashlib.sha256(" ".join(text.split()).encode("utf-8", "surrogateescape")).hexdigest()


def remember(text, name=""):
    """List `text` (a whole note, or its body) as holding nothing of the user's."""
    try:
        folder = _nav_dir()[1]
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / "_pipeline-texts.txt", "a", encoding="utf-8") as f:
            f.write(f"{_checksum(text)}  {name}\n")
    except OSError as e:
        print(f"  WARNING: {name} could not be listed as unedited ({e}); later versions will not replace its text")


def is_unedited(text):
    """Whether a note's text is exactly what a script of this pipeline wrote."""
    if not text.strip():
        return True
    try:
        listed = (_nav_dir()[1] / "_pipeline-texts.txt").read_text(encoding="utf-8")
    except OSError:
        return False
    return re.search(rf"(?m)^{_checksum(text)}\b", listed) is not None


def create_note(path, text):
    """write_text() for a new note, whose text is all from a source."""
    write_text(path, text)
    remember(text, Path(path).name)


def save_copy(path):
    """Copy a note to $NAV_DIR/replaced-notes/ and return the copy's path. Never
    overwrites an earlier copy: a different version gets a -2, -3, ... suffix,
    and an identical one is reused."""
    path = Path(path)
    vault, nav = _nav_dir(path)
    folder = nav / "replaced-notes"
    try:
        if folder.resolve().is_relative_to(vault.resolve()):
            raise OSError(f"{folder} is inside the vault; set NAV_DIR to a folder outside it")
        data = path.read_bytes()
        folder.mkdir(parents=True, exist_ok=True)
        dest, n = folder / path.name, 1
        while True:
            try:
                f = open(dest, "xb")
                break
            except FileExistsError:
                if dest.is_file() and dest.read_bytes() == data:
                    return dest
                n += 1
                dest = folder / f"{path.stem}-{n}{path.suffix}"
        try:
            with f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        return dest
    except OSError as e:
        raise NoteNotWritten(f"no copy of {path.name} could be saved, so its text was not replaced: {e}") from e


def replace_body(path, text, log):
    """write_text() for a note whose body changes: save a copy first."""
    log(f"  Previous version saved to {save_copy(path)}")
    write_text(path, text)
    remember(text, Path(path).name)
