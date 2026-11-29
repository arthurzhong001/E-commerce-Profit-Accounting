"""Transactional per-target checkpoints. Successful captures belong to one run only."""
import json
import hashlib
import sqlite3
import threading
import time
from dataclasses import asdict, fields

from .models import CapturedPage, Snapshot, Variant


def page_metadata(page):
    return {f.name: getattr(page, f.name) for f in fields(page) if f.name not in ("html", "screenshot", "responses")}


def encode_snapshot(snapshot):
    # Do not deepcopy raw HTML/response bodies just to discard them afterward.
    data = {f.name: getattr(snapshot, f.name) for f in fields(snapshot) if f.name not in ("evidence", "variants")}
    data["variants"] = [asdict(v) for v in snapshot.variants]
    data["evidence"] = page_metadata(snapshot.evidence)
    return data


def decode_snapshot(data):
    data = dict(data)
    data["evidence"] = CapturedPage(html="", **data["evidence"])
    data["variants"] = [Variant(**v) for v in data["variants"]]
    return Snapshot(**data)


class Checkpoint:
    def __init__(self, path, fingerprint, targets, run_id, max_age, resume=False):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS tasks(position INTEGER, product_id TEXT PRIMARY KEY,
            target TEXT, status TEXT, attempts INTEGER DEFAULT 0, payload TEXT, error TEXT,
            next_retry_at REAL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS attempts(product_id TEXT, number INTEGER, status TEXT,
            evidence TEXT, error TEXT, PRIMARY KEY(product_id, number));
          CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, data TEXT NOT NULL);
        """)
        old = self.db.execute("SELECT value FROM meta WHERE key='fingerprint'").fetchone()
        try:
            if resume:
                if not old or old[0] != fingerprint:
                    raise ValueError("Resume job differs from checkpoint (market/category/source/targets/schema)")
                created = float(self.db.execute("SELECT value FROM meta WHERE key='created_at'").fetchone()[0])
                if time.time() - created > max_age:
                    raise ValueError("Checkpoint is too old; start a new run instead of mixing stale observations")
                for row in self.db.execute("SELECT payload FROM tasks WHERE status='success'"):
                    evidence = json.loads(row[0])["evidence"]
                    file = (path.parent / evidence["evidence_path"]).resolve()
                    try:
                        file.relative_to(path.parent.resolve())
                    except ValueError as exc:
                        raise ValueError("Checkpoint evidence path escapes its run directory") from exc
                    if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != evidence["html_sha256"]:
                        raise ValueError("Checkpoint evidence is missing or changed; start a new run")
                    if evidence.get("responses_path"):
                        response_file = (path.parent / evidence["responses_path"]).resolve()
                        response_file.relative_to(path.parent.resolve())
                        if not response_file.is_file() or hashlib.sha256(response_file.read_bytes()).hexdigest() != evidence["responses_sha256"]:
                            raise ValueError("Checkpoint response evidence is missing or changed")
                    combined = hashlib.sha256((evidence["html_sha256"] + ":" + evidence["responses_sha256"]).encode()).hexdigest()
                    if combined != evidence["evidence_id"]:
                        raise ValueError("Checkpoint evidence manifest differs from its content hashes")
                self.db.execute("UPDATE attempts SET status='interrupted' WHERE status='running'")
                self.db.execute("UPDATE tasks SET status='pending' WHERE status IN ('running','needs_attention')")
            else:
                if old:
                    raise ValueError("Checkpoint already exists; use explicit resume")
                self.db.executemany("INSERT INTO meta VALUES (?,?)", [
                    ("fingerprint", fingerprint), ("created_at", str(time.time())), ("run_id", run_id)])
                self.db.executemany("INSERT INTO tasks(position,product_id,target,status) VALUES (?,?,?,'pending')", targets)
            self.db.commit()
        except BaseException:
            self.db.close()
            raise

    def rows(self):
        with self.lock:
            return [dict(row) for row in self.db.execute("SELECT * FROM tasks ORDER BY position")]

    def begin(self, pid):
        with self.lock, self.db:
            self.db.execute("UPDATE tasks SET status='running',attempts=attempts+1 WHERE product_id=?", (pid,))
            number = self.db.execute("SELECT attempts FROM tasks WHERE product_id=?", (pid,)).fetchone()[0]
            self.db.execute("INSERT INTO attempts VALUES (?,?,'running',NULL,NULL)", (pid, number))
            return number

    def finish(self, pid, number, status, snapshot=None, error=None, evidence=None, next_retry_at=0):
        payload = json.dumps(encode_snapshot(snapshot), ensure_ascii=False) if snapshot else None
        failure = json.dumps(error, ensure_ascii=False) if error else None
        with self.lock, self.db:
            self.db.execute("UPDATE tasks SET status=?,payload=?,error=?,next_retry_at=? WHERE product_id=?",
                            (status, payload, failure, next_retry_at, pid))
            self.db.execute("UPDATE attempts SET status=?,evidence=?,error=? WHERE product_id=? AND number=?",
                            (status, json.dumps(evidence, ensure_ascii=False), failure, pid, number))

    def history(self):
        with self.lock:
            rows = [dict(r) for r in self.db.execute("SELECT * FROM attempts ORDER BY product_id,number")]
        for row in rows:
            for key in ("evidence", "error"):
                row[key] = json.loads(row[key]) if row[key] else None
        return rows

    def close(self):
        self.db.close()

    def event(self, error):
        with self.lock, self.db:
            self.db.execute("INSERT INTO events(data) VALUES (?)", (json.dumps(error, ensure_ascii=False),))

    def events(self):
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute("SELECT data FROM events ORDER BY id")]
