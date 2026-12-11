"""Offline maintenance under an exclusive application lock."""
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import shutil
import sqlite3


@contextmanager
def data_lock(root, exclusive=False, blocking=True):
    root = Path(root)
    root.mkdir(parents=True,exist_ok=True)
    with (root/'maintenance.lock').open('a') as handle:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(handle,flags)
        try:
            yield
        finally:
            fcntl.flock(handle,fcntl.LOCK_UN)


def user_bytes(store,user_id):
    total=0
    for row in store.rows('SELECT id FROM reviews WHERE user_id=?',(user_id,)):
        for p in store.folder(row['id']).rglob('*'):
            try:
                if p.is_file():
                    total+=p.stat().st_size
            except FileNotFoundError:
                # An atomic artifact rename can complete during the quota scan.
                continue
    return total


def backup(root,destination):
    root,destination=Path(root).resolve(),Path(destination).resolve()
    if destination.is_relative_to(root) or root.is_relative_to(destination):
        raise ValueError('Backup destination must be outside the data directory.')
    # Nonblocking maintenance deliberately requires processes to be stopped.
    with data_lock(root,exclusive=True,blocking=False):
        if not (root/'diodebug.sqlite3').is_file():
            raise ValueError('No application database to back up.')
        destination.mkdir(mode=0o700, parents=True, exist_ok=False)
        source=sqlite3.connect(root/'diodebug.sqlite3')
        target=sqlite3.connect(destination/'diodebug.sqlite3')
        try:
            source.backup(target)
        finally:
            source.close(); target.close()
        if (root/'reviews').exists():
            shutil.copytree(root/'reviews',destination/'reviews')
        (destination/'backup.json').write_text(json.dumps({'format':1,'database':'diodebug.sqlite3'}))


def restore(source,destination):
    source,destination=Path(source).resolve(),Path(destination).resolve()
    if not (source/'backup.json').is_file() or (destination.exists() and any(destination.iterdir())):
        raise ValueError('Restore requires a valid backup and a fresh empty destination.')
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise ValueError('Restore destination must be separate from the backup.')
    with sqlite3.connect(source/'diodebug.sqlite3') as db:
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Backup database integrity check failed.')
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    if destination.stat().st_mode & 0o077:
        raise ValueError('Restore destination must be accessible only to its owner.')
    shutil.copy2(source/'diodebug.sqlite3',destination/'diodebug.sqlite3')
    if (source/'reviews').exists():
        shutil.copytree(source/'reviews',destination/'reviews')
    # Restoring a backup must not resurrect previously revoked sessions.
    with sqlite3.connect(destination/'diodebug.sqlite3') as db:
        db.execute('DELETE FROM sessions')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='password_links'").fetchone():
            db.execute('DELETE FROM password_links')


def delete_review(store,review_id):
    with data_lock(store.root,exclusive=True,blocking=False):
        review=store.review(review_id)
        if review['status'] in ('running','queued'):
            raise ValueError('Stop and interrupt the review before deleting it.')
        with store.connect() as db:
            for table in ('findings','tasks','parts','attempts','documents'):
                db.execute(f'DELETE FROM {table} WHERE review_id=?',(review_id,))
            db.execute('DELETE FROM reviews WHERE id=?',(review_id,))
        folder=store.folder(review_id)
        if folder.exists():
            shutil.rmtree(folder)


def prune_provider_diagnostics(root, *, apply=False):
    """Remove old duplicate provider artifacts without touching replay checkpoints."""
    root = Path(root)
    names = {'request.json', 'response.json', 'billing.json', 'sources.json', 'validation-error.json'}
    with data_lock(root, exclusive=apply, blocking=False):
        files = [p for p in (root/'reviews').glob('*/attempts/*/*.json') if p.name in names]
        if apply:
            for path in files:
                path.unlink(missing_ok=True)
    return len(files)
