"""Central filesystem paths for the agy workspace."""
from __future__ import annotations

import os

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(PACKAGE_DIR)
CONFIG_DIR = os.path.join(PROJECT_ROOT, "config")
DOCS_DIR = os.path.join(PROJECT_ROOT, "docs")
RULES_DIR = os.path.join(DOCS_DIR, "rules")
RUNTIME_DIR = os.environ.get("PAPER_RUNTIME_DIR") or os.path.join(PROJECT_ROOT, "runtime")
DATA_DIR = os.path.join(PROJECT_ROOT, "backtest_data")


def ensure_parent(path: str) -> str:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    return path


def resolve_config_file(filename: str) -> str:
    """Prefer config/<filename>, falling back to <project_root>/<filename> if present."""
    in_cfg = os.path.join(CONFIG_DIR, filename)
    if os.path.isfile(in_cfg):
        return in_cfg
    in_root = os.path.join(PROJECT_ROOT, filename)
    if os.path.isfile(in_root):
        return in_root
    return in_cfg
