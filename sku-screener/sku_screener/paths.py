"""Path resolution separating code (`sku-screener`) from runtime data (`sku-screener-data`)."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def get_data_root() -> Path:
    """Return the active data directory, honoring SKU_SCREENER_DATA_DIR."""
    override = os.environ.get('SKU_SCREENER_DATA_DIR', '').strip()
    if override:
        root = Path(override).expanduser().resolve()
    else:
        root = (PROJECT_ROOT.parent / 'sku-screener-data').resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def data_path(path: str | Path) -> Path:
    """Resolve an absolute path as-is, or a relative path safely under `get_data_root()`."""
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate.resolve()
    root = get_data_root()
    destination = (root / candidate).resolve()
    if not destination.is_relative_to(root):
        raise ValueError(f'相对路径不能越出数据目录：{root}')
    return destination


def get_db_path() -> Path:
    """Return the default SQLite database path."""
    return data_path('sku_workbench.sqlite3')
