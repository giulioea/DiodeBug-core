import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


def identifier():
    return uuid.uuid4().hex


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-" + identifier())
    try:
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Store:
    def __init__(self, directory):
        self._execution_anchors = {}
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "diodebug.sqlite3"
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS reviews (
                    id TEXT PRIMARY KEY, filename TEXT NOT NULL, prompt TEXT NOT NULL,
                    status TEXT NOT NULL, stage TEXT NOT NULL, created TEXT NOT NULL,
                    updated TEXT NOT NULL, model TEXT NOT NULL, settings TEXT NOT NULL,
                    graph TEXT NOT NULL, estimate TEXT NOT NULL, decomposition TEXT,
                    aliases TEXT NOT NULL DEFAULT '{}', final TEXT, error TEXT,
                    budget_started REAL, budget_elapsed REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, review_id TEXT NOT NULL REFERENCES reviews(id),
                    kind TEXT NOT NULL, name TEXT NOT NULL, refs TEXT NOT NULL,
                    status TEXT NOT NULL, result TEXT,
                    UNIQUE(review_id, kind, name)
                );
                CREATE TABLE IF NOT EXISTS parts (
                    review_id TEXT NOT NULL REFERENCES reviews(id), ref TEXT NOT NULL,
                    part_number TEXT NOT NULL, manufacturer TEXT NOT NULL,
                    status TEXT NOT NULL, document_id TEXT, note TEXT NOT NULL,
                    identity_ambiguous INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(review_id, ref)
                );
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, part_number TEXT NOT NULL, manufacturer TEXT NOT NULL,
                    source_url TEXT NOT NULL, final_url TEXT NOT NULL, pages INTEGER NOT NULL,
                    filename TEXT NOT NULL, created TEXT NOT NULL, identity TEXT NOT NULL,
                    review_id TEXT REFERENCES reviews(id)
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    id TEXT PRIMARY KEY, review_id TEXT NOT NULL REFERENCES reviews(id),
                    task_key TEXT NOT NULL, status TEXT NOT NULL, started TEXT NOT NULL,
                    finished TEXT, generation_id TEXT, cost REAL, usage TEXT,
                    error TEXT, model TEXT NOT NULL, estimated_cost REAL
                );
                CREATE TABLE IF NOT EXISTS findings (
                    id TEXT PRIMARY KEY, review_id TEXT NOT NULL REFERENCES reviews(id),
                    task_id TEXT NOT NULL REFERENCES tasks(id), data TEXT NOT NULL
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def execute(self, sql, args=()):
        with self.connect() as db:
            return db.execute(sql, args).rowcount

    def rows(self, sql, args=()):
        with self.connect() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def review(self, review_id):
        rows = self.rows("SELECT * FROM reviews WHERE id=?", (review_id,))
        if not rows:
            raise KeyError(review_id)
        row = rows[0]
        for field in (
            "settings",
            "graph",
            "estimate",
            "decomposition",
            "aliases",
            "final",
        ):
            row[field] = json.loads(row[field]) if row[field] else None
        row["settings"].setdefault("backend", "openrouter")
        return row

    def update(self, review_id, **fields):
        allowed = {
            "status",
            "stage",
            "estimate",
            "decomposition",
            "aliases",
            "final",
            "error",
        }
        if not fields.keys() <= allowed:
            raise ValueError("Invalid review update")
        fields["updated"] = now()
        for key in ("estimate", "decomposition", "aliases", "final"):
            if key in fields:
                fields[key] = json.dumps(fields[key], ensure_ascii=False)
        self.execute(
            "UPDATE reviews SET "
            + ", ".join(f"{key}=?" for key in fields)
            + " WHERE id=?",
            (*fields.values(), review_id),
        )

    def begin_attempt(self, attempt_id, review, key):
        self.execute(
            "INSERT INTO attempts (id,review_id,task_key,status,started,model) VALUES (?,?,?,'sending',?,?)",
            (attempt_id, review["id"], key, now(), review["model"]),
        )

    def finish_attempt(self, attempt_id, status, error=None):
        self.execute(
            "UPDATE attempts SET status=?,finished=?,error=? WHERE id=? AND status='sending'",
            (status, now(), error, attempt_id),
        )

    def review_bytes(self, review_id):
        return sum(
            path.stat().st_size
            for path in self.folder(review_id).rglob("*")
            if path.is_file()
        )

    def execution_seconds(self, review_id):
        review = self.review(review_id)
        elapsed = review["budget_elapsed"]
        if review["budget_started"] is not None:
            active = max(0, time.time() - review["budget_started"])
            anchor = self._execution_anchors.get(review_id)
            if anchor is not None:
                active = max(active, time.monotonic() - anchor)
            elapsed += active
        return elapsed

    def begin_execution(self, review_id):
        changed = self.execute(
            "UPDATE reviews SET budget_started=? WHERE id=? AND budget_started IS NULL",
            (time.time(), review_id),
        )
        if not changed:
            raise ValueError("Review execution is already active.")
        self._execution_anchors[review_id] = time.monotonic()

    def finish_execution(self, review_id, interrupted_at=None):
        review = self.review(review_id)
        if review["budget_started"] is None:
            return
        if interrupted_at is None:
            elapsed = self.execution_seconds(review_id)
        else:
            elapsed = review["budget_elapsed"] + max(
                0, interrupted_at - review["budget_started"]
            )
        self.execute(
            "UPDATE reviews SET budget_elapsed=?,budget_started=NULL WHERE id=?",
            (elapsed, review_id),
        )
        self._execution_anchors.pop(review_id, None)

    def folder(self, review_id):
        if not __import__("re").fullmatch(r"[a-f0-9]{32}", review_id):
            raise ValueError("Invalid review identifier")
        return self.root / "reviews" / review_id

    def create(self, filename, prompt, raw, graph, settings, estimate):
        import shutil

        review_id = identifier()
        folder = self.folder(review_id)
        folder.mkdir(parents=True)
        try:
            (folder / "original.net").write_bytes(raw)
            atomic_json(folder / "graph.json", graph)
            with self.connect() as db:
                db.execute(
                    """INSERT INTO reviews
                           (id, filename, prompt, status, stage, created, updated, model, settings, graph, estimate)
                           VALUES (?, ?, ?, 'running', 'estimate', ?, ?, ?, ?, ?, ?)""",
                    (
                        review_id,
                        filename,
                        prompt,
                        now(),
                        now(),
                        settings["model"],
                        json.dumps(settings),
                        json.dumps(graph),
                        json.dumps(estimate),
                    ),
                )
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return review_id

    def details(self, review_id):
        review = self.review(review_id)
        review["tasks"] = self.rows(
            "SELECT * FROM tasks WHERE review_id=? ORDER BY rowid", (review_id,)
        )
        review["parts"] = self.rows(
            "SELECT p.*, d.pages, d.filename FROM parts p LEFT JOIN documents d ON d.id=p.document_id WHERE p.review_id=? ORDER BY p.ref",
            (review_id,),
        )
        review["attempts"] = self.rows(
            "SELECT * FROM attempts WHERE review_id=? ORDER BY started", (review_id,)
        )
        review["spent"] = sum(
            a["cost"] for a in review["attempts"] if a["cost"] is not None
        )
        review["unknown_costs"] = sum(a["cost"] is None for a in review["attempts"])
        review["token_usage"] = {}
        for attempt in review["attempts"]:
            for key, count in json.loads(attempt["usage"] or "{}").items():
                if key.endswith("tokens") and isinstance(count, (int, float)):
                    review["token_usage"][key] = (
                        review["token_usage"].get(key, 0) + count
                    )
        review["finished_tasks"] = sum(
            t["status"] == "completed" for t in review["tasks"]
        )
        return review
