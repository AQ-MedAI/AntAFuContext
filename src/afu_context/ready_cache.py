"""Private, bounded cache of Codex summary text, shared by gateway generations.

The rest of the replacement is reconstructed from the next matching request.
No history, pinned directives, credentials, raw session identifiers or URLs.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path


# At most 64 MiB of summary text, three branches per segment. Expire even a
# frequently read entry after 30 days; an inactive install does no background IO.
MAX_TEXT = 256 * 1024
MAX_RECORDS = 256
MAX_SCOPES = 1024
TTL = 30 * 86400


class ReadyCache:
    def __init__(self, path, enabled):
        self.path = Path(path)
        self.enabled = enabled

    @contextmanager
    def connect(self):
        if not self.enabled():
            raise ValueError("disabled")
        path = self.path
        # a dedicated private directory also protects SQLite sidecars.
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or (os.name != "nt" and
                (parent.st_uid != os.getuid() or parent.st_mode & 0o077)):
            raise ValueError("untrusted cache directory")
        try:
            info = path.lstat()
        except FileNotFoundError:
            # Never open/close a live SQLite db ourselves: on POSIX doing so
            # drops SQLite file locks held by other threads of this process.
            fd, temp = tempfile.mkstemp(dir=path.parent)
            os.close(fd)
            try:
                os.link(temp, path)
            except FileExistsError:
                pass  # A concurrent gateway initialized it first.
            finally:
                os.unlink(temp)
            info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (os.name != "nt" and
                (info.st_uid != os.getuid() or info.st_mode & 0o077))):
            raise ValueError("untrusted cache file")
        with closing(sqlite3.connect(path, timeout=0.15)) as db, db:
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_TEXT + 65536)
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ready_v1'").fetchone():
                db.execute("CREATE TABLE IF NOT EXISTS scopes_v1 (scope TEXT PRIMARY KEY, "
                           "mark TEXT NOT NULL, past TEXT NOT NULL, updated REAL NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS ready_v1 (scope TEXT NOT NULL REFERENCES "
                           "scopes_v1 ON DELETE CASCADE, id TEXT PRIMARY KEY, length INTEGER NOT NULL, "
                           "fingerprint TEXT NOT NULL, summary TEXT NOT NULL, words INTEGER NOT NULL, "
                           "created REAL NOT NULL, UNIQUE(scope, fingerprint))")
            yield db

    @staticmethod
    def trim_scopes(db, now):
        db.execute("DELETE FROM scopes_v1 WHERE updated < ?", (now - TTL,))
        db.execute("DELETE FROM scopes_v1 WHERE scope IN (SELECT scope FROM scopes_v1 "
                   "ORDER BY updated DESC LIMIT -1 OFFSET ?)", (MAX_SCOPES,))

    def load(self, scope, mark, known=()):
        """Return active epoch, candidates and ids retired by a new host compaction."""
        if not mark and not self.path.exists():
            return True, [], []
        with self.connect() as db:
            now = time.time()
            def epoch():
                return db.execute("SELECT mark, past FROM scopes_v1 WHERE scope=?", (scope,)).fetchone()
            existing = epoch()
            retired = []
            if mark and (not existing or existing[0] != mark):
                # Recheck after acquiring the writer lock. Two gateways may see
                # the same transition; an already superseded mark never rewinds it.
                db.execute("BEGIN IMMEDIATE")
                existing = epoch()
                if not existing:
                    db.execute("INSERT INTO scopes_v1 VALUES (?, ?, '', ?)", (scope, mark, now))
                    self.trim_scopes(db, now)
                elif existing[0] != mark:
                    past = existing[1].split()
                    if mark in past:
                        return False, [], []
                    retired = [r[0] for r in db.execute("SELECT id FROM ready_v1 WHERE scope=?", (scope,))]
                    db.execute("DELETE FROM ready_v1 WHERE scope=?", (scope,))
                    past.append(existing[0])
                    db.execute("UPDATE scopes_v1 SET mark=?, past=?, updated=? WHERE scope=?",
                               (mark, " ".join(past[-128:]), now, scope))
            elif existing and existing[0] != mark:
                # A side request, or an older gateway still on pre-compaction history.
                return False, [], []
            # Check the epoch in the row selection as well: another writer may
            # advance it between the initial read and this one. Hot artifacts
            # only need their identity revalidated, not another copy of the text.
            warm = (list(known) + ["", "", ""])[:3]
            rows = db.execute("SELECT id, length, fingerprint, CASE WHEN id IN (?,?,?) "
                              "THEN NULL ELSE summary END, words FROM ready_v1 JOIN scopes_v1 USING(scope) "
                              "WHERE scope=? AND mark=? AND created>=? AND length(CAST(summary AS BLOB))<=? "
                              "ORDER BY length DESC, created DESC LIMIT 3",
                              (*warm, scope, mark, now - TTL, MAX_TEXT)).fetchall()
            return True, rows, retired

    def save(self, scope, mark, item, summary, words, replaced):
        if len(summary.encode()) > MAX_TEXT:
            return None  # Available in this process only.
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self.enabled():
                return False
            current = db.execute("SELECT mark FROM scopes_v1 WHERE scope=?", (scope,)).fetchone()
            if current and mark != current[0]:
                return False  # A newer host compaction retired this in-flight job.
            if db.execute("SELECT 1 FROM ready_v1 WHERE scope=? AND fingerprint=? AND created>=?",
                          (scope, item.fingerprint, now - TTL)).fetchone():
                return False
            db.execute("DELETE FROM ready_v1 WHERE created < ?", (now - TTL,))
            db.execute("INSERT INTO scopes_v1 VALUES (?, ?, '', ?) ON CONFLICT(scope) "
                       "DO UPDATE SET updated=excluded.updated", (scope, mark, now))
            # Only strictly shorter observed prefixes are replaced. If another
            # generation won this exact prefix, its id and summary stay canonical.
            retired = [i for i in replaced if db.execute(
                "DELETE FROM ready_v1 WHERE scope=? AND id=? AND length<?", (scope, i, item.length)).rowcount]
            db.execute("INSERT OR IGNORE INTO ready_v1 VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (scope, item.artifact_id, item.length, item.fingerprint, summary, int(words), now))
            db.execute("DELETE FROM ready_v1 WHERE scope=? AND id IN (SELECT id FROM ready_v1 WHERE "
                       "scope=? ORDER BY length DESC, created DESC LIMIT -1 OFFSET 3)", (scope, scope))
            db.execute("DELETE FROM ready_v1 WHERE id IN (SELECT id FROM ready_v1 ORDER BY "
                       "created DESC LIMIT -1 OFFSET ?)", (MAX_RECORDS,))
            self.trim_scopes(db, now)
            if not db.execute("SELECT 1 FROM ready_v1 WHERE id=?", (item.artifact_id,)).fetchone():
                return False
            return retired

    def forget(self, scope, artifact_id):
        # Delete only the exact receipt's artifact. A second gateway may already
        # have saved a newer version for this exact segment or prefix.
        with self.connect() as db:
            return bool(db.execute("DELETE FROM ready_v1 WHERE scope=? AND id=?",
                                   (scope, artifact_id)).rowcount)
