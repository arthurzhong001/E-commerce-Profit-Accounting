"""Atomic UTF-8 output and explicit CSV cell escaping; no upstream helpers."""
import contextlib
import os
import tempfile
from pathlib import Path


@contextlib.contextmanager
def atomic_text(path, newline=""):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    file = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline=newline,
                                       dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False)
    try:
        with file:
            yield file
            file.flush()
            os.fsync(file.fileno())
        os.replace(file.name, path)
    finally:
        if os.path.exists(file.name):
            os.unlink(file.name)


def csv_escape(value):
    escaped = isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r", "\n"))
    return ("'" + value if escaped else value), escaped
