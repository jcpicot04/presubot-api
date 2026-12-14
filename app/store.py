"""Persistencia mínima en SQLite (blobs JSON). Suficiente para piloto; migrar a Postgres al escalar."""
import json
import sqlite3
import threading
import time
from datetime import date

from .config import DATA

_DB = DATA / "presubot.db"
_lock = threading.Lock()


def _conn():
    c = sqlite3.connect(_DB)
    c.row_factory = sqlite3.Row
    return c


with _conn() as _c:
    _c.executescript(
        """
        CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, tipo TEXT,
            numero TEXT, data TEXT, created REAL);
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, msg TEXT);
        """
    )


def get_user(uid: str) -> dict:
    with _lock, _conn() as c:
        r = c.execute("SELECT data FROM users WHERE id=?", (uid,)).fetchone()
    return json.loads(r["data"]) if r else {"id": uid, "state": "NEW", "created": time.time()}


def save_user(u: dict) -> None:
    with _lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO users(id,data) VALUES(?,?)", (u["id"], json.dumps(u, ensure_ascii=False)))


def delete_user(uid: str) -> None:
    with _lock, _conn() as c:
        c.execute("DELETE FROM users WHERE id=?", (uid,))
        c.execute("DELETE FROM docs WHERE user_id=?", (uid,))
        c.execute("DELETE FROM outbox WHERE user_id=?", (uid,))


def next_number(uid: str, tipo: str) -> str:
    """Numeración correlativa por serie y año (obligatoria en facturas, RD 1619/2012)."""
    year = date.today().year
    prefix = ("P" if tipo == "presupuesto" else "F") + f"-{year}-"
    with _lock, _conn() as c:
        n = c.execute("SELECT COUNT(*) FROM docs WHERE user_id=? AND numero LIKE ?", (uid, prefix + "%")).fetchone()[0]
    return f"{prefix}{n + 1:04d}"


def save_doc(uid: str, doc: dict) -> int:
    with _lock, _conn() as c:
        cur = c.execute(
            "INSERT INTO docs(user_id,tipo,numero,data,created) VALUES(?,?,?,?,?)",
            (uid, doc["tipo"], doc["numero"], json.dumps(doc, ensure_ascii=False), time.time()),
        )
        return cur.lastrowid


def get_doc(uid: str, doc_id: int) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT id,data FROM docs WHERE user_id=? AND id=?", (uid, doc_id)).fetchone()
    return {**json.loads(r["data"]), "id": r["id"]} if r else None


def list_docs(uid: str, limit: int = 5, tipo: str | None = None) -> list[dict]:
    q, args = "SELECT id,data FROM docs WHERE user_id=?", [uid]
    if tipo:
        q += " AND tipo=?"
        args.append(tipo)
    with _lock, _conn() as c:
        rows = c.execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    return [{**json.loads(r["data"]), "id": r["id"]} for r in rows]


def push_outbox(uid: str, msgs: list[dict]) -> None:
    with _lock, _conn() as c:
        c.executemany("INSERT INTO outbox(user_id,msg) VALUES(?,?)", [(uid, json.dumps(m, ensure_ascii=False)) for m in msgs])


def pop_outbox(uid: str) -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute("SELECT id,msg FROM outbox WHERE user_id=? ORDER BY id", (uid,)).fetchall()
        c.execute("DELETE FROM outbox WHERE user_id=?", (uid,))
    return [json.loads(r["msg"]) for r in rows]
