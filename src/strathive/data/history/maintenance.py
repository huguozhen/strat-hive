"""Remove abandoned staging only; this module has no optional dependencies."""
from hashlib import sha256
from pathlib import Path
import shutil
import sqlite3
import time


def staged_response_name(key):
    return sha256(repr(tuple(key)).encode()).hexdigest() + '.json'


def clean_sync_responses(root, cutoff):
    directory = Path(root) / 'sync-staging'
    path = Path(root) / 'strathive-sync.sqlite3'
    if directory.is_symlink() or not directory.is_dir() or not path.is_file():
        return 0
    try:
        with sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True) as db:
            protected = {staged_response_name(row) for row in db.execute(
                "SELECT observed_on,session_date,kind FROM daily_check WHERE state IN ('running','failed')")}
    except sqlite3.Error:
        return 0
    removed = 0
    for file in directory.iterdir():
        if (file.suffix in ('.json', '.tmp') and file.name not in protected
                and not file.is_symlink() and file.is_file() and file.stat().st_mtime <= cutoff):
            file.unlink(missing_ok=True)
            removed += 1
    return removed


def clean_staging(root, grace_hours=24):
    cutoff = time.time() - grace_hours * 3600
    responses = clean_sync_responses(root, cutoff)
    staging = Path(root) / 'lake' / 'staging'
    removed, reclaimed = 0, 0
    if staging.is_symlink() or not staging.is_dir():
        return {'staging_directories_removed': 0, 'staging_bytes_removed': 0, 'sync_response_files_removed': responses}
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
    return {'staging_directories_removed': removed, 'staging_bytes_removed': reclaimed, 'sync_response_files_removed': responses}
