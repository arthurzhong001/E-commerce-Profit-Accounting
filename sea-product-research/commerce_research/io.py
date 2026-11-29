"""Atomic UTF-8 output, JSON/CSV serialization, and explicit CSV cell escaping."""
import contextlib
import csv
import json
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


def json_file(path, data):
    with atomic_text(str(path)) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def csv_file(path, rows, columns, *, bom=False):
    with atomic_text(str(path), newline="") as handle:
        if bom:
            handle.write("\ufeff")
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            values = {}
            for key in columns:
                value = row.get(key)
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False, sort_keys=True)
                values[key], _ = csv_escape(value)
            writer.writerow(values)
