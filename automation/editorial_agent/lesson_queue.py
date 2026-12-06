"""Durable local queue for a persistent worker filesystem (never a runner cache).

Deployment must set EDITORIAL_QUEUE_DB to backed-up persistent storage. SQLite
transactions fence workers; publication must renew and validate its lease before
each external mutation. This module is not activated by merely importing it.
"""
import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


STATES = {'RECEBIDO', 'VALIDADO', 'PROCESSANDO', 'AGUARDANDO_REPROCESSAMENTO',
          'CONTEUDO_GERADO', 'PUBLICANDO', 'PUBLICADO', 'PUBLICACAO_VERIFICADA', 'FALHA_CRITICA'}


class QueueBusy(RuntimeError):
    pass


class LessonQueue:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS lessons (
                    key TEXT PRIMARY KEY, state TEXT NOT NULL, hashes TEXT NOT NULL,
                    result TEXT, url TEXT, owner TEXT, lease_until REAL NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                    error TEXT, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS messages (
                    identity TEXT PRIMARY KEY, lesson_key TEXT NOT NULL,
                    message_id TEXT NOT NULL, uid TEXT NOT NULL, uidvalidity TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, lesson_key TEXT, time REAL, state TEXT);
                CREATE TABLE IF NOT EXISTS circuits (
                    provider TEXT PRIMARY KEY, failures INTEGER NOT NULL, until REAL NOT NULL);
            ''')

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def register(self, year, quarter, number, *, mailbox, uidvalidity, uid, message_id, hashes):
        if not (2000 <= year <= 2100 and 1 <= quarter <= 4 and 1 <= number <= 13):
            raise ValueError('Invalid editorial identity')
        if not uidvalidity or not message_id or not hashes:
            raise ValueError('Missing persistent message identity')
        key = f'{year}-t{quarter}-licao-{number:02d}'
        digest = json.dumps(sorted(hashes))
        identity = hashlib.sha256(f'{mailbox}|{uidvalidity}|{uid}|{message_id}'.encode()).hexdigest()
        with self.connection() as db:
            existing = db.execute('SELECT * FROM lessons WHERE key=?', (key,)).fetchone()
            if existing and existing['hashes'] != digest:
                raise ValueError('Different originals for the same lesson; review required')
            db.execute('INSERT OR IGNORE INTO lessons(key,state,hashes,updated) VALUES(?,?,?,?)',
                       (key, 'RECEBIDO', digest, time.time()))
            db.execute('INSERT OR IGNORE INTO messages VALUES(?,?,?,?,?)',
                       (identity, key, message_id, str(uid), str(uidvalidity)))
        return key

    def get(self, key):
        with self.connection() as db:
            row = db.execute('SELECT * FROM lessons WHERE key=?', (key,)).fetchone()
            return dict(row) if row else None

    def claim(self, key, lease_seconds=900):
        now = time.time()
        owner = secrets.token_hex(24)
        with self.connection() as db:
            changed = db.execute('''UPDATE lessons SET owner=?,lease_until=?,updated=?
                WHERE key=? AND lease_until<=? AND next_attempt<=?
                AND state NOT IN ('PUBLICACAO_VERIFICADA','FALHA_CRITICA')''',
                (owner, now + lease_seconds, now, key, now, now)).rowcount
            if changed != 1:
                raise QueueBusy('Lesson busy, deferred or terminal')
        return owner

    @staticmethod
    def _owned(db, key, owner):
        row = db.execute('SELECT * FROM lessons WHERE key=? AND owner=? AND lease_until>?',
                         (key, owner, time.time())).fetchone()
        if row is None:
            raise QueueBusy('Lost lease; external mutation forbidden')
        return row

    def checkpoint(self, key, owner, state, *, result=None, url=None):
        if state not in STATES:
            raise ValueError('Unknown state')
        with self.connection() as db:
            row = self._owned(db, key, owner)
            if state in ('CONTEUDO_GERADO', 'PUBLICANDO', 'PUBLICADO', 'PUBLICACAO_VERIFICADA') and not (result or row['result']):
                raise ValueError('Validated content checkpoint required')
            db.execute('''UPDATE lessons SET state=?,result=COALESCE(?,result),url=COALESCE(?,url),
                       updated=?,lease_until=? WHERE key=?''',
                       (state, json.dumps(result) if result else None, url, time.time(), time.time()+900, key))
            db.execute('INSERT INTO events(lesson_key,time,state) VALUES(?,?,?)', (key,time.time(),state))

    def reserve_call(self, key, owner, max_attempts=9):
        with self.connection() as db:
            row = self._owned(db, key, owner)
            if row['attempts'] >= max_attempts:
                raise QueueBusy('Paid call budget exhausted')
            db.execute('UPDATE lessons SET attempts=attempts+1 WHERE key=?', (key,))

    def fail(self, key, owner, reason, *, transient=True):
        # Reason codes only, never provider responses, credentials or email text.
        if not reason.replace('_', '').isalnum() or len(reason) > 64:
            reason = 'processing_failure'
        with self.connection() as db:
            row = self._owned(db, key, owner)
            retry = transient and row['attempts'] < 9
            state = 'AGUARDANDO_REPROCESSAMENTO' if retry else 'FALHA_CRITICA'
            db.execute('''UPDATE lessons SET state=?,error=?,next_attempt=?,owner=NULL,
                          lease_until=0,updated=? WHERE key=?''',
                       (state, reason, time.time()+min(3600, 60*2**row['attempts']) if retry else 0, time.time(), key))
            db.execute('INSERT INTO events(lesson_key,time,state) VALUES(?,?,?)', (key,time.time(),state))

    def release(self, key, owner):
        with self.connection() as db:
            self._owned(db, key, owner)
            db.execute('UPDATE lessons SET owner=NULL,lease_until=0 WHERE key=?', (key,))

    def provider_allowed(self, provider):
        with self.connection() as db:
            row = db.execute('SELECT * FROM circuits WHERE provider=?', (provider,)).fetchone()
            return not row or row['until'] <= time.time()

    def provider_failed(self, provider, billing=False):
        with self.connection() as db:
            row = db.execute('SELECT failures FROM circuits WHERE provider=?', (provider,)).fetchone()
            failures = (row[0] if row else 0) + 1
            until = time.time() + (43200 if billing else 900) if billing or failures >= 3 else 0
            db.execute('INSERT OR REPLACE INTO circuits VALUES(?,?,?)', (provider, failures, until))

    def provider_recovered(self, provider):
        with self.connection() as db:
            db.execute('DELETE FROM circuits WHERE provider=?', (provider,))
