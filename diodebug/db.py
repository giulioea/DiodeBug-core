from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
import uuid

from . import analytics

SCHEMA_VERSION = 5


def now():
    return datetime.now(timezone.utc).isoformat()


def identifier():
    return uuid.uuid4().hex


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-" + identifier())
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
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
                    owner TEXT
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
                    filename TEXT NOT NULL, created TEXT NOT NULL, identity TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    id TEXT PRIMARY KEY, review_id TEXT NOT NULL REFERENCES reviews(id),
                    task_key TEXT NOT NULL, status TEXT NOT NULL, started TEXT NOT NULL,
                    finished TEXT, generation_id TEXT, cost REAL, usage TEXT,
                    error TEXT, model TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS findings (
                    id TEXT PRIMARY KEY, review_id TEXT NOT NULL REFERENCES reviews(id),
                    task_id TEXT NOT NULL REFERENCES tasks(id), data TEXT NOT NULL
                );
            """)
        self.migrate()

    def migrate(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError("Database is newer than this application; restore a compatible release.")
            if version == 0:
                for statement in (
                    "CREATE TABLE users (id TEXT PRIMARY KEY,email TEXT UNIQUE NOT NULL,password_hash TEXT NOT NULL,is_admin INTEGER NOT NULL,enabled INTEGER NOT NULL,must_change INTEGER NOT NULL,created TEXT NOT NULL)",
                    "CREATE TABLE sessions (id TEXT PRIMARY KEY,user_id TEXT NOT NULL REFERENCES users(id),expires REAL NOT NULL)",
                    "CREATE TABLE login_attempts (key TEXT NOT NULL,created REAL NOT NULL)",
                    "CREATE INDEX login_window ON login_attempts(key,created)",
                    "ALTER TABLE reviews ADD COLUMN user_id TEXT REFERENCES users(id)",
                    "ALTER TABLE reviews ADD COLUMN stop_requested INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE reviews ADD COLUMN budget_started REAL",
                    "ALTER TABLE documents ADD COLUMN review_id TEXT REFERENCES reviews(id)",
                    "CREATE INDEX user_reviews ON reviews(user_id,status)",
                ):
                    db.execute(statement)
                db.execute("PRAGMA user_version=1")
                version = 1
            if version == 1:
                db.execute("ALTER TABLE users DROP COLUMN must_change")
                db.execute("PRAGMA user_version=2")
                version = 2
            if version == 2:
                db.execute("ALTER TABLE reviews ADD COLUMN budget_elapsed REAL NOT NULL DEFAULT 0")
                # Preserve existing consumption; an administrator can repair a
                # legacy pause incorrectly charged by the previous clock.
                for row in db.execute("SELECT id,budget_started,updated,settings FROM reviews WHERE budget_started IS NOT NULL").fetchall():
                    limit = json.loads(row['settings'])['review_wall_seconds']
                    elapsed = max(0, datetime.fromisoformat(row['updated']).timestamp() - row['budget_started'])
                    db.execute("UPDATE reviews SET budget_elapsed=?,budget_started=NULL WHERE id=?", (min(limit,elapsed),row['id']))
                db.execute("PRAGMA user_version=3")
                version = 3
            if version == 3:
                for statement in (
                    "ALTER TABLE users ADD COLUMN password_enrolled INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE attempts ADD COLUMN estimated_cost REAL",
                    "CREATE TABLE access_policy (singleton INTEGER PRIMARY KEY CHECK (singleton=1), require_enrollment INTEGER NOT NULL)",
                    "INSERT INTO access_policy VALUES (1,0)",
                    "CREATE TABLE password_links (digest TEXT PRIMARY KEY, user_id TEXT UNIQUE NOT NULL REFERENCES users(id), purpose TEXT NOT NULL CHECK (purpose IN ('invite','reset')), expires REAL NOT NULL)",
                    "CREATE INDEX password_link_expiry ON password_links(expires)",
                    "CREATE TABLE product_events (id INTEGER PRIMARY KEY, event TEXT NOT NULL, created REAL NOT NULL, user_id TEXT NOT NULL, review_id TEXT REFERENCES reviews(id) ON DELETE CASCADE, attempt_id TEXT, properties TEXT NOT NULL, UNIQUE(event,attempt_id))",
                    "CREATE INDEX product_events_created ON product_events(created)",
                    "CREATE TABLE review_feedback (review_id TEXT PRIMARY KEY REFERENCES reviews(id) ON DELETE CASCADE, category TEXT NOT NULL)",
                    "CREATE TABLE operator_audit (id INTEGER PRIMARY KEY, created REAL NOT NULL, actor_id TEXT NOT NULL, review_id TEXT, action TEXT NOT NULL)",
                    "CREATE INDEX operator_audit_created ON operator_audit(created)",
                ):
                    db.execute(statement)
                db.execute("PRAGMA user_version=4")
                version = 4
            if version == 4:
                for statement in (
                    "ALTER TABLE password_links RENAME TO password_links_v4",
                    "CREATE TABLE password_links (digest TEXT PRIMARY KEY, user_id TEXT UNIQUE NOT NULL REFERENCES users(id), purpose TEXT NOT NULL CHECK (purpose IN ('invite','reset','signup')), expires REAL NOT NULL)",
                    "INSERT INTO password_links SELECT * FROM password_links_v4",
                    "DROP TABLE password_links_v4",
                    "CREATE INDEX password_link_expiry ON password_links(expires)",
                    "ALTER TABLE users ADD COLUMN review_allowance INTEGER NOT NULL DEFAULT 1 CHECK(review_allowance>=0)",
                    "ALTER TABLE reviews ADD COLUMN allowance_held INTEGER NOT NULL DEFAULT 0",
                    "CREATE TABLE beta_spend (attempt_id TEXT PRIMARY KEY, review_id TEXT NOT NULL, micro_usd INTEGER NOT NULL)",
                    "CREATE INDEX beta_spend_review ON beta_spend(review_id)",
                    """CREATE TRIGGER beta_settle AFTER UPDATE OF status ON reviews
                    WHEN OLD.allowance_held=1 AND NEW.status IN ('completed','failed','interrupted')
                    BEGIN
                        UPDATE users SET review_allowance=review_allowance+1
                            WHERE id=NEW.user_id AND NEW.status!='completed';
                        UPDATE reviews SET allowance_held=0 WHERE id=NEW.id;
                    END""",
                    """CREATE TRIGGER beta_return_on_delete BEFORE DELETE ON reviews WHEN OLD.allowance_held=1
                    BEGIN UPDATE users SET review_allowance=review_allowance+1 WHERE id=OLD.user_id; END""",
                ):
                    db.execute(statement)
                db.execute("PRAGMA user_version=5")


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
        for field in ("settings", "graph", "estimate", "decomposition", "aliases", "final"):
            row[field] = json.loads(row[field]) if row[field] else None
        row["settings"].setdefault("backend", "openrouter")
        return row

    def update(self, review_id, **fields):
        allowed = {"status", "stage", "estimate", "decomposition", "aliases", "final", "error", "owner"}
        if not fields.keys() <= allowed:
            raise ValueError("Invalid review update")
        fields["updated"] = now()
        for key in ("estimate", "decomposition", "aliases", "final"):
            if key in fields:
                fields[key] = json.dumps(fields[key], ensure_ascii=False)
        with self.connect() as db:
            status = fields.get('status')
            terminal_event = {'completed': 'review_completed', 'failed': 'review_failed'}.get(status)
            if terminal_event:
                db.execute('BEGIN IMMEDIATE')
                previous = db.execute('SELECT status,user_id FROM reviews WHERE id=?', (review_id,)).fetchone()
            db.execute("UPDATE reviews SET " + ", ".join(f"{key}=?" for key in fields) + " WHERE id=?",
                       (*fields.values(), review_id))
            if terminal_event and previous and previous['status'] != status:
                analytics.record(db, terminal_event, previous['user_id'], review_id)

    def begin_gemini_attempt(self, attempt_id, review, key, settings):
        from .gemini_config import model_pricing
        import math

        with self.connect() as db:
            if settings.free_beta:
                db.execute('BEGIN IMMEDIATE')
                input_rate, output_rate, _ = model_pricing(settings, review['model'])
                # Reserve the model's full input context and maximum generation,
                # including thinking. Grounded search is disabled in this profile.
                ceiling = math.ceil(1048576 * input_rate + 65536 * output_rate)
                total, review_total = db.execute(
                    "SELECT COALESCE(SUM(micro_usd),0), "
                    "COALESCE(SUM(CASE WHEN review_id=? THEN micro_usd ELSE 0 END),0) FROM beta_spend",
                    (review['id'],)).fetchone()
                if (total + ceiling > settings.beta_budget_micro
                        or review_total + ceiling > settings.beta_review_micro):
                    raise InterruptedError('Beta provider budget reached. Please try again later.')
                db.execute('INSERT INTO beta_spend VALUES (?,?,?)', (attempt_id, review['id'], ceiling))
            db.execute("INSERT INTO attempts (id,review_id,task_key,status,started,model) VALUES (?,?,?,'sending',?,?)",
                       (attempt_id, review['id'], key, now(), review['model']))

    def finish_attempt(self, attempt_id, status, error=None, *, db=None):
        if db is None:
            with self.connect() as connection:
                self.finish_attempt(attempt_id, status, error, db=connection)
            return
        changed = db.execute("UPDATE attempts SET status=?,finished=?,error=? WHERE id=? AND status='sending'",
                             (status, now(), error, attempt_id)).rowcount
        if changed:
            db.execute("""UPDATE beta_spend SET micro_usd=CAST(estimated_cost*1000000+0.999999 AS INTEGER)
                FROM attempts WHERE beta_spend.attempt_id=attempts.id AND attempts.id=?
                AND attempts.estimated_cost IS NOT NULL""", (attempt_id,))
            analytics.record_attempt(db, attempt_id)

    def execution_seconds(self, review_id):
        review = self.review(review_id)
        elapsed = review['budget_elapsed']
        if review['budget_started'] is not None:
            active = max(0, time.time() - review['budget_started'])
            anchor = self._execution_anchors.get(review_id)
            if anchor is not None:
                active = max(active, time.monotonic() - anchor)
            elapsed += active
        return elapsed

    def begin_execution(self, review_id):
        changed = self.execute('UPDATE reviews SET budget_started=? WHERE id=? AND budget_started IS NULL', (time.time(),review_id))
        if not changed:
            raise ValueError('Review execution is already active.')
        self._execution_anchors[review_id] = time.monotonic()

    def finish_execution(self, review_id, interrupted_at=None):
        review = self.review(review_id)
        if review['budget_started'] is None:
            return
        if interrupted_at is None:
            elapsed = self.execution_seconds(review_id)
        else:
            elapsed = review['budget_elapsed'] + max(0, interrupted_at - review['budget_started'])
        self.execute('UPDATE reviews SET budget_elapsed=?,budget_started=NULL WHERE id=?', (elapsed,review_id))
        self._execution_anchors.pop(review_id, None)

    def folder(self, review_id):
        if not __import__("re").fullmatch(r"[a-f0-9]{32}", review_id):
            raise ValueError("Invalid review identifier")
        return self.root / "reviews" / review_id

    def create(self, filename, prompt, raw, graph, settings, estimate, user_id=None):
        import shutil

        review_id = identifier()
        folder = self.folder(review_id)
        folder.mkdir(parents=True)
        try:
            (folder / "original.net").write_bytes(raw)
            atomic_json(folder / "graph.json", graph)
            with self.connect() as db:
                db.execute("""INSERT INTO reviews
                           (id, filename, prompt, status, stage, created, updated, model, settings, graph, estimate, user_id)
                           VALUES (?, ?, ?, 'ready', 'estimate', ?, ?, ?, ?, ?, ?, ?)""",
                           (review_id, filename, prompt, now(), now(), settings["model"], json.dumps(settings),
                            json.dumps(graph), json.dumps(estimate), user_id))
                source = graph.get('source_format', 'wirelist')
                if source not in {'wirelist', 'edif', 'json', 'kicad'}:
                    source = 'other'
                analytics.record(db, 'netlist_uploaded', user_id, review_id, source_format=source)
                analytics.record(db, 'model_selected', user_id, review_id,
                                 backend=settings.get('backend', 'openrouter'), model=settings['model'])
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return review_id

    def claim(self, owner):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,user_id FROM reviews WHERE status='queued' AND stop_requested=0 AND user_id IN (SELECT id FROM users WHERE enabled=1) ORDER BY created LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE reviews SET status='running', owner=?, updated=? WHERE id=?",
                       (owner, now(), row["id"]))
            analytics.record(db, 'review_started', row['user_id'], row['id'])
            return row["id"]

    def queue(self, review_id, allowed):
        placeholders = ",".join("?" for _ in allowed)
        return bool(self.execute(f"UPDATE reviews SET status='queued', owner=NULL, error=NULL, updated=? WHERE id=? AND status IN ({placeholders})",
                                 (now(), review_id, *allowed)))

    def details(self, review_id):
        review = self.review(review_id)
        owner = self.rows('SELECT email FROM users WHERE id=?',(review['user_id'],))
        review['owner_email'] = owner[0]['email'] if owner else None
        review["tasks"] = self.rows("SELECT * FROM tasks WHERE review_id=? ORDER BY rowid", (review_id,))
        review["parts"] = self.rows("SELECT p.*, d.pages, d.filename FROM parts p LEFT JOIN documents d ON d.id=p.document_id WHERE p.review_id=? ORDER BY p.ref", (review_id,))
        review["attempts"] = self.rows("SELECT * FROM attempts WHERE review_id=? ORDER BY started", (review_id,))
        review["spent"] = sum(a["cost"] for a in review["attempts"] if a["cost"] is not None)
        review["unknown_costs"] = sum(a["cost"] is None for a in review["attempts"])
        review["token_usage"] = {}
        for attempt in review["attempts"]:
            for key, count in json.loads(attempt["usage"] or "{}").items():
                if key.endswith("tokens") and isinstance(count, (int, float)):
                    review["token_usage"][key] = review["token_usage"].get(key, 0) + count
        review["finished_tasks"] = sum(t["status"] == "completed" for t in review["tasks"])
        return review
