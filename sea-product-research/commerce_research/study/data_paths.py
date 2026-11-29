"""Paths for mutable research data and read-only project resources."""

from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = PROJECT_ROOT.parent / 'sea-product-research-data'


def data_path(path):
    """Resolve generated artifacts under the sibling data directory."""
    root = DATA_ROOT.resolve()
    if root != DATA_ROOT:
        raise ValueError(f'数据目录必须是项目旁的实际目录：{DATA_ROOT}')
    destination = (root / path).resolve()
    if not destination.is_relative_to(root):
        raise ValueError(f'输出必须位于数据目录：{root}')
    return destination
