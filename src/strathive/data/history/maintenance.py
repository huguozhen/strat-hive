"""Remove abandoned staging only; this module has no optional dependencies."""
from pathlib import Path
import shutil
import time


def clean_staging(root, grace_hours=24):
    staging = Path(root) / 'lake' / 'staging'
    removed, reclaimed = 0, 0
    if staging.is_symlink() or not staging.is_dir():
        return {'staging_directories_removed': 0, 'staging_bytes_removed': 0}
    cutoff = time.time() - grace_hours * 3600
    # Caller holds the history writer lock, so no managed write is staging now.
    for entry in staging.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        paths = [entry, *entry.rglob('*')]
        if any(p.is_symlink() for p in paths) or any(p.stat().st_mtime > cutoff for p in paths):
            continue
        size = sum(p.stat().st_size for p in paths if p.is_file())
        shutil.rmtree(entry)
        removed += 1
        reclaimed += size
    return {'staging_directories_removed': removed, 'staging_bytes_removed': reclaimed}
