"""Where the library lives: one configurable root, separate from legacy project data."""
from __future__ import annotations

import os
import shutil
from pathlib import Path, PurePath

PILOT = Path(__file__).resolve().parents[2]
WORKSPACE = PILOT.parent
CONFIG = PILOT / 'configs' / 'data-dir.txt'
ENV = 'HY_MT_DATA_DIR'
FOLDERS = ('knowledge', 'wiki-cache', 'originals', 'translations', 'backups', 'reports')
LEGACY_DATA_DIRS = ('local-mt-pilot/.web-data',)
MIN_FREE_BYTES = 200 * 1024 * 1024


def expand(value):
    """Resolve a configured path. Relative paths are taken from the translation workspace."""
    if isinstance(value, PurePath):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        return None
    value = os.path.expandvars(os.path.expanduser(value.strip().strip('"')))
    if not value:
        return None
    path = Path(value)
    return (path if path.is_absolute() else WORKSPACE / path).resolve()


def read_config(path=None):
    """First non-comment line of configs/data-dir.txt, or None."""
    path = Path(path or CONFIG)
    if not path.is_file():
        return None
    for line in path.read_text('utf-8-sig').splitlines():
        line = line.strip()
        if line and not line.startswith('#'):
            return expand(line)
    return None


def data_root(explicit=None, environ=None):
    """Priority: argument, HY_MT_DATA_DIR, configs/data-dir.txt, <workspace>/data."""
    environ = os.environ if environ is None else environ
    for value in (expand(explicit), expand(environ.get(ENV, '')), read_config()):
        if value:
            return value
    return (WORKSPACE / 'data').resolve()


def ensure_layout(root):
    """Create the data root and its sub-folders; never touch legacy data directories."""
    root = Path(root)
    if any(root.as_posix().lower().replace('\\', '/').endswith(item) for item in LEGACY_DATA_DIRS):
        raise ValueError('数据目录不能指向旧工程的数据目录：' + str(root))
    for name in FOLDERS:
        (root / name).mkdir(parents=True, exist_ok=True)
    return root


def free_bytes(root):
    """Free space on the drive that will hold the library (the drive itself must exist)."""
    root = Path(root)
    while not root.exists() and root.parent != root:
        root = root.parent
    return shutil.disk_usage(root).free


def warning(root):
    """Human-readable warning when the target drive is too full for a database with backups."""
    free = free_bytes(root)
    if free < MIN_FREE_BYTES:
        return f'数据目录所在磁盘仅剩 {free // (1024 * 1024)} MB，建议在 configs/data-dir.txt 指向其他磁盘。'
    return ''
