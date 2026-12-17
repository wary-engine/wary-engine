"""Durable single-job journal and shared pre-dispatch call/token reservations.

A failed or unconfirmed request retains its reservation;
resumption never silently spends that budget twice. No API credentials are stored.
"""
import json
from pathlib import Path
import sqlite3
import time


def reservation_size(config, body):
    # Conservative UTF-8 byte count is an explicit upper-bound proxy, not tokenizer usage.
    return len(json.dumps(body, ensure_ascii=False).encode('utf-8')) + int(
        body.get('max_tokens') or body.get('max_completion_tokens') or config['max_output_tokens'])


class Journal:
    def __init__(self, folder: Path, config: dict):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.db = sqlite3.connect(folder / 'journal.sqlite', isolation_level=None)
        self.db.executescript('''CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT);
            CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY,role TEXT,state TEXT,reserved INTEGER,
                used INTEGER,request TEXT,response TEXT);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,at REAL,kind TEXT,payload TEXT);''')
        old = self.db.execute("SELECT v FROM meta WHERE k='config'").fetchone()
        encoded = json.dumps(config, sort_keys=True)
        if old and old[0] != encoded:
            self.db.close()
            raise ValueError('Job configuration changed; create a new job')
        self.db.execute("INSERT OR IGNORE INTO meta VALUES('config',?)", (encoded,))
        self.config = config

    def event(self, kind, value):
        self.db.execute('INSERT INTO events(at,kind,payload) VALUES(?,?,?)',
                        (time.time(), kind, json.dumps(value, ensure_ascii=False, default=str)))

    def reserve(self, role: str, body: dict) -> int:
        reserved = reservation_size(self.config, body)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            calls, total = self.db.execute(
                "SELECT COUNT(*),COALESCE(SUM(reserved),0) FROM calls WHERE state != 'refused_before_send'"
            ).fetchone()
            call_limit = self.config['max_calls']
            token_limit = self.config['token_budget']
            if ((call_limit is not None and calls >= call_limit)
                    or (token_limit is not None and total + reserved > token_limit)):
                raise RuntimeError('Shared model-call/token budget exhausted before dispatch')
            cursor = self.db.execute('INSERT INTO calls(role,state,reserved,request) VALUES(?,?,?,?)',
                (role, 'reserved', reserved, json.dumps(body, ensure_ascii=False)))
            self.db.execute('COMMIT')
            return cursor.lastrowid
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def complete(self, call_id, response):
        usage = response.get('usage')
        used = usage.get('total_tokens') if isinstance(usage, dict) else None
        self.db.execute('UPDATE calls SET state=?,used=?,response=? WHERE id=?',
            ('complete', used if type(used) is int and used >= 0 else None,
             json.dumps(response, ensure_ascii=False), call_id))

    def save(self, name, value):
        path = self.folder / name
        temporary = path.with_suffix(path.suffix + '.tmp')
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        temporary.replace(path)

    def pending(self):
        return self.db.execute("SELECT COUNT(*) FROM calls WHERE state='reserved'").fetchone()[0]
