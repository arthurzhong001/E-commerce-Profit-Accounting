"""Paths for mutable research data and read-only project resources."""

import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def get_data_root() -> Path:
    """Return the active research data directory, honoring SEA_RESEARCH_DATA_DIR."""
    override = os.environ.get('SEA_RESEARCH_DATA_DIR', '').strip()
    if override:
        return Path(override).expanduser().resolve()
    return (PROJECT_ROOT.parent / 'sea-product-research-data').resolve()


DATA_ROOT = get_data_root()


def data_path(path):
    """Resolve output/state paths.

    - Explicit absolute paths are used as-is (so agents and tests can write to any target folder).
    - Relative paths are resolved safely under ``get_data_root()``, creating the root directory on demand.
    """
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate.resolve()
    root = get_data_root()
    root.mkdir(parents=True, exist_ok=True)
    destination = (root / candidate).resolve()
    if not destination.is_relative_to(root):
        raise ValueError(f'相对路径不能越出数据目录：{root}')
    return destination
