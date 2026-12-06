"""SQLite metadata and out-of-sandbox files."""

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .config import atomic_write

MAX_UPLOAD = 25 * 1024**2
MAX_FILES = 10
EXTENSIONS = frozenset(".pdf .doc .docx .xls .xlsx .txt .md .csv .png .jpg .jpeg".split())
PREPROCESSOR_EXTENSIONS = EXTENSIONS | {".ppt", ".pptx", ".zip"}
KINDS = {"detail": "产品详情页", "training": "培训资料", "assessment": "产品分析报告"}


class Problem(Exception):
    def __init__(self, code: int, message: str):
        self.code, self.message = code, message
        super().__init__(message)


def new_id() -> str:
    return uuid4().hex


def password_hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024**2
    ).hex()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Storage:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = self.root / "app.sqlite"
        self.blobs = self.root / "files"
        self.blobs.mkdir(mode=0o700, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY, role TEXT NOT NULL, salt TEXT NOT NULL,
                    password TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS logins (
                    token TEXT PRIMARY KEY, username TEXT NOT NULL REFERENCES users(username),
                    expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, external TEXT,
                    title TEXT NOT NULL, kind TEXT, archived INTEGER NOT NULL DEFAULT 0,
                    updated REAL NOT NULL, UNIQUE(owner, external)
                );
                CREATE TABLE IF NOT EXISTS sources (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, session_id TEXT REFERENCES sessions(id),
                    name TEXT NOT NULL, ext TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    note TEXT, manifest TEXT, created REAL NOT NULL, preprocessor_batch TEXT
                );
                CREATE TABLE IF NOT EXISTS messages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
                    role TEXT NOT NULL, text TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, state TEXT NOT NULL,
                    stage TEXT NOT NULL, text TEXT NOT NULL, kind TEXT, partial INTEGER NOT NULL,
                    input_only INTEGER NOT NULL, reply TEXT, created REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_run ON runs(session_id)
                    WHERE state = 'running';
                CREATE TABLE IF NOT EXISTS outputs (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    name TEXT NOT NULL, media TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS a2a_tasks (
                    owner TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (owner, id)
                );
                CREATE TABLE IF NOT EXISTS feishu_events (id TEXT PRIMARY KEY, created REAL NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            if "preprocessor_batch" not in {
                row["name"] for row in db.execute("PRAGMA table_info(sources)")
            }:
                db.execute("ALTER TABLE sources ADD COLUMN preprocessor_batch TEXT")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def recover(self):
        with self.connect() as db:
            interrupted = list(db.execute("SELECT session_id FROM runs WHERE state='running'"))
            for row in interrupted:
                self.message(db, row["session_id"], "assistant", "上次任务因服务重启中断，可重试。")
            db.execute(
                "UPDATE runs SET state='interrupted', stage='interrupted', "
                "reply='任务因服务重启中断，可重试。' WHERE state='running'"
            )
            db.execute("UPDATE sources SET status='pending' WHERE status='parsing'")

    def put_user(self, username, password, role="employee", *, create=True):
        salt = secrets.token_bytes(16)
        hashed = password_hash(password, salt)
        with self.connect() as db:
            if create:
                try:
                    db.execute(
                        "INSERT INTO users(username,role,salt,password) VALUES(?,?,?,?)",
                        (username, role, salt.hex(), hashed),
                    )
                except sqlite3.IntegrityError:
                    raise Problem(409, "账号已存在") from None
            else:
                result = db.execute(
                    "UPDATE users SET salt=?, password=? WHERE username=?",
                    (salt.hex(), hashed, username),
                )
                if not result.rowcount:
                    raise Problem(404, "账号不存在")
                db.execute("DELETE FROM logins WHERE username=?", (username,))

    def login(self, username, password):
        with self.connect() as db:
            user = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            salt = bytes.fromhex(user["salt"]) if user else bytes(16)
            hashed = password_hash(password, salt)
            if not user or not user["enabled"] or not hmac.compare_digest(user["password"], hashed):
                raise Problem(401, "账号或密码错误")
            token = secrets.token_urlsafe(32)
            db.execute("DELETE FROM logins WHERE expires<=?", (time.time(),))
            db.execute(
                "INSERT INTO logins VALUES(?,?,?)",
                (token_hash(token), username, time.time() + 12 * 3600),
            )
            return token

    def user_for(self, token):
        with self.connect() as db:
            return db.execute(
                """
                SELECT u.username,u.role FROM logins l JOIN users u USING(username)
                WHERE token=? AND expires>? AND enabled=1
            """,
                (token_hash(token), time.time()),
            ).fetchone()

    def session(self, owner, sid, db=None):
        if db is None:
            with self.connect() as conn:
                return self.session(owner, sid, conn)
        row = db.execute("SELECT * FROM sessions WHERE id=? AND owner=?", (sid, owner)).fetchone()
        if not row:
            raise Problem(404, "会话不存在")
        return dict(row)

    def create_session(self, owner, title="新会话", external=None):
        sid = new_id()
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO sessions(id,owner,external,title,updated) VALUES(?,?,?,?,?)",
                (sid, owner, external, title, time.time()),
            )
            if external is not None:
                sid = db.execute(
                    "SELECT id FROM sessions WHERE owner=? AND external=?", (owner, external)
                ).fetchone()["id"]
        return self.session(owner, sid)

    def route_feishu_message(self, owner, event_id, *, external="dm", reset=False, start=True):
        """Deduplicate and route a private conversation or a group topic."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT id FROM sessions WHERE owner=? AND external=?", (owner, external)
            ).fetchone()
            if current is None and not start:
                return None
            if not db.execute(
                "INSERT OR IGNORE INTO feishu_events VALUES(?,?)", (event_id, time.time())
            ).rowcount:
                return None
            if current:
                if not reset:
                    return current["id"]
                db.execute("UPDATE sessions SET external=NULL WHERE id=?", (current["id"],))
            sid = new_id()
            db.execute(
                "INSERT INTO sessions(id,owner,external,title,updated) VALUES(?,?,?,?,?)",
                (sid, owner, external, "新会话", time.time()),
            )
            return sid

    @staticmethod
    def message(db, sid, role, text):
        if text:
            db.execute(
                "INSERT INTO messages(session_id,role,text,created) VALUES(?,?,?,?)",
                (sid, role, text, time.time()),
            )

    def add_source(self, owner, name, content, sid=None):
        return self.add_sources(owner, [(name, content)], sid)[0]

    def add_sources(self, owner, entries, sid=None, *, preprocess=False):
        rows = [
            self.check_source(name, content, preprocess=preprocess) for name, content in entries
        ]
        batch = rows[0][0] if preprocess and rows else None
        written = []
        try:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if sid:
                    session = self.session(owner, sid, db)
                    if session["archived"]:
                        raise Problem(409, "请先恢复归档会话")
                    if db.execute(
                        "SELECT 1 FROM runs WHERE session_id=? AND state='running'", (sid,)
                    ).fetchone():
                        raise Problem(409, "请等待当前任务完成")
                    count = db.execute(
                        "SELECT count(*) FROM sources WHERE session_id=?", (sid,)
                    ).fetchone()[0]
                    if count + len(rows) > 50:
                        raise Problem(413, "每个会话最多 50 份资料")
                for fid, name, ext, content in rows:
                    atomic_write(self.blobs / fid, content)
                    written.append(fid)
                    db.execute(
                        "INSERT INTO sources(id,owner,session_id,name,ext,created,preprocessor_batch) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (fid, owner, sid, name, ext, time.time(), batch),
                    )
        except Exception:
            for fid in written:
                (self.blobs / fid).unlink(missing_ok=True)
            raise
        return [{"id": fid, "name": name, "status": "pending"} for fid, name, _, _ in rows]

    @staticmethod
    def check_source(name, content, *, preprocess=False):
        name = Path(name.replace("\\", "/")).name
        ext = Path(name).suffix.lower()
        formats = PREPROCESSOR_EXTENSIONS if preprocess else EXTENSIONS
        if ext not in formats or any(ord(c) < 32 for c in name) or len(name) > 200:
            raise Problem(415, "文件名或格式不受支持")
        if not 0 < len(content) <= MAX_UPLOAD:
            raise Problem(413, "单个文件须大于 0 字节且不超过 25 MiB")
        return new_id(), name, ext, content

    def source_rows(self, sid):
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM sources WHERE session_id=? ORDER BY created", (sid,)
                )
            ]

    def set_source(self, fid, status, note=None, manifest=None):
        self.set_sources([(fid, status, note, manifest)])

    def set_sources(self, results):
        with self.connect() as db:
            db.executemany(
                "UPDATE sources SET status=?,note=?,manifest=? WHERE id=?",
                [
                    (
                        status,
                        note,
                        json.dumps(manifest, ensure_ascii=False) if manifest else None,
                        fid,
                    )
                    for fid, status, note, manifest in results
                ],
            )

    def outputs(self, run_id):
        with self.connect() as db:
            return [
                dict(row) for row in db.execute("SELECT * FROM outputs WHERE run_id=?", (run_id,))
            ]
