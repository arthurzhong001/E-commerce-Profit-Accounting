"""Atomic UTF-8 output, JSON/CSV serialization, and explicit CSV cell escaping."""
import contextlib
import csv
import json
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit


@contextlib.contextmanager
def _atomic_file(path, **options):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    file = tempfile.NamedTemporaryFile(**options,
                                       dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False)
    try:
        with file:
            yield file
            file.flush()
            os.fsync(file.fileno())
        for delay in (0.01, 0.025, 0.05, 0.1):
            try:
                os.replace(file.name, path)
                break
            except PermissionError as exc:
                # Windows can briefly deny replacement while another writer renames its file.
                if getattr(exc, 'winerror', None) not in (5, 32, 33):
                    raise
                time.sleep(delay)
        else:
            os.replace(file.name, path)
    finally:
        if os.path.exists(file.name):
            os.unlink(file.name)


def atomic_text(path, newline=""):
    return _atomic_file(path, mode="w", encoding="utf-8", newline=newline)


def atomic_bytes(path):
    return _atomic_file(path, mode="wb")


def safe_http_url(value):
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in ('http', 'https') and url.hostname and url.username is None and url.password is None:
            return value
    except ValueError:
        pass
    return None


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
