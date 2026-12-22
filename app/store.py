"""Persistencia dual: SQLite por defecto (local/demo) o PostgreSQL si existe DATABASE_URL.

Sin DATABASE_URL se comporta exactamente igual que antes (SQLite en data/presubot.db).
Con DATABASE_URL=postgresql://... (Neon, Supabase, Render Postgres) persiste entre reinicios.
"""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date

from . import config
from .config import DATA

_DB = DATA / "presubot.db"
_lock = threading.Lock()
_pg_ready = False


def _use_pg() -> bool:
    url = (config.DATABASE_URL or "").strip()
    return url.startswith(("postgres://", "postgresql://"))


def _pg_dsn() -> str:
    url = config.DATABASE_URL.strip()
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://"):]
    return url


@contextmanager
def _conn():
    if _use_pg():
        import psycopg
        from psycopg.rows import dict_row

        conn = psycopg.connect(_pg_dsn(), row_factory=dict_row)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        c = sqlite3.connect(_DB)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()


def _q(sql: str) -> str:
    return sql.replace("?", "%s") if _use_pg() else sql


def _init_schema() -> None:
    global _pg_ready
    if _use_pg():
        if _pg_ready:
            return
        with _conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            c.execute(
                "CREATE TABLE IF NOT EXISTS docs(id SERIAL PRIMARY KEY, user_id TEXT, tipo TEXT, "
                "numero TEXT, data TEXT, created DOUBLE PRECISION)"
            )
            c.execute("CREATE TABLE IF NOT EXISTS outbox(id SERIAL PRIMARY KEY, user_id TEXT, msg TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS enlaces(token TEXT PRIMARY KEY, user_id TEXT NOT NULL, doc_id INTEGER)")
            c.execute("CREATE TABLE IF NOT EXISTS ficheros(id TEXT PRIMARY KEY, user_id TEXT NOT NULL, mime TEXT, datos BYTEA)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_docs_user ON docs(user_id, id DESC)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_outbox_user ON outbox(user_id, id)")
        _pg_ready = True
    else:
        with _conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, tipo TEXT,
                    numero TEXT, data TEXT, created REAL);
                CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, msg TEXT);
                CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS enlaces(token TEXT PRIMARY KEY, user_id TEXT NOT NULL, doc_id INTEGER);
                CREATE TABLE IF NOT EXISTS ficheros(id TEXT PRIMARY KEY, user_id TEXT NOT NULL, mime TEXT, datos BLOB);
                """
            )


_init_schema()


def backend_name() -> str:
    return "postgres" if _use_pg() else "sqlite"


def get_user(uid: str) -> dict:
    _init_schema()
    with _lock, _conn() as c:
        r = c.execute(_q("SELECT data FROM users WHERE id=?"), (uid,)).fetchone()
    return json.loads(r["data"]) if r else {"id": uid, "state": "NEW", "created": time.time()}


def save_user(u: dict) -> None:
    _init_schema()
    blob = json.dumps(u, ensure_ascii=False)
    with _lock, _conn() as c:
        if _use_pg():
            c.execute(
                "INSERT INTO users(id, data) VALUES(%s, %s) "
                "ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data",
                (u["id"], blob),
            )
        else:
            c.execute("INSERT OR REPLACE INTO users(id,data) VALUES(?,?)", (u["id"], blob))


def delete_user(uid: str) -> None:
    _init_schema()
    with _lock, _conn() as c:
        c.execute(_q("DELETE FROM users WHERE id=?"), (uid,))
        c.execute(_q("DELETE FROM docs WHERE user_id=?"), (uid,))
        c.execute(_q("DELETE FROM outbox WHERE user_id=?"), (uid,))
        c.execute(_q("DELETE FROM enlaces WHERE user_id=?"), (uid,))
        c.execute(_q("DELETE FROM ficheros WHERE user_id=?"), (uid,))


PREFIJOS = {"presupuesto": "P", "factura": "F", "rectificativa": "R"}


def _siguiente(c, uid: str, prefix: str, minimo: int) -> str:
    """Después del MAYOR número emitido (no del recuento: borrar o perder documentos nunca debe repetir un número)."""
    rows = c.execute(_q("SELECT numero FROM docs WHERE user_id=? AND numero LIKE ?"), (uid, prefix + "%")).fetchall()
    nums = [int(m.group(1)) for r in rows if (m := re.match(re.escape(prefix) + r"(\d+)", r["numero"] or ""))]
    return f"{prefix}{max([minimo, *nums]) + 1:04d}"


def next_number(uid: str, tipo: str, minimo: int = 0) -> str:
    """Numeración correlativa por serie y año (obligatoria en facturas, RD 1619/2012)."""
    _init_schema()
    with _lock, _conn() as c:
        return _siguiente(c, uid, f"{PREFIJOS[tipo]}-{date.today().year}-", minimo)


def emitir(uid: str, doc: dict, serie: str, minimo: int = 0) -> int:
    """Asigna número y guarda en la misma transacción: dos emisiones a la vez no pueden llevarse el mismo."""
    _init_schema()
    with _lock, _conn() as c:
        if _use_pg():
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (uid,))
        else:
            c.execute("BEGIN IMMEDIATE")
        if not doc.get("numero"):
            doc["numero"] = _siguiente(c, uid, f"{PREFIJOS[serie]}-{date.today().year}-", minimo)
        args = (uid, doc["tipo"], doc["numero"], json.dumps(doc, ensure_ascii=False), time.time())
        sql = "INSERT INTO docs(user_id,tipo,numero,data,created) VALUES(?,?,?,?,?)"
        if _use_pg():
            return int(c.execute(_q(sql) + " RETURNING id", args).fetchone()["id"])
        return int(c.execute(sql, args).lastrowid)


def update_doc(uid: str, doc: dict) -> None:
    _init_schema()
    blob = json.dumps({k: v for k, v in doc.items() if k != "id"}, ensure_ascii=False)
    with _lock, _conn() as c:
        c.execute(_q("UPDATE docs SET data=? WHERE user_id=? AND id=?"), (blob, uid, doc["id"]))


def secreto() -> str:
    """Clave para firmar enlaces. Vive en la base de datos: sobrevive a reinicios del servidor."""
    _init_schema()
    with _lock, _conn() as c:
        c.execute(_q("INSERT INTO meta(k,v) VALUES('secreto',?) ON CONFLICT (k) DO NOTHING"), (secrets.token_hex(32),))
        return c.execute("SELECT v FROM meta WHERE k='secreto'").fetchone()["v"]


def set_enlace(token: str, uid: str, doc_id: int | None = None) -> None:
    _init_schema()
    with _lock, _conn() as c:
        c.execute(_q("INSERT INTO enlaces(token,user_id,doc_id) VALUES(?,?,?) ON CONFLICT (token) DO UPDATE SET "
                     "user_id=excluded.user_id, doc_id=excluded.doc_id"), (token, uid, doc_id))


def get_enlace(token: str) -> tuple[str, int | None] | None:
    _init_schema()
    with _lock, _conn() as c:
        r = c.execute(_q("SELECT user_id, doc_id FROM enlaces WHERE token=?"), (token,)).fetchone()
    return (r["user_id"], r["doc_id"]) if r else None


def del_enlace(token: str) -> None:
    _init_schema()
    with _lock, _conn() as c:
        c.execute(_q("DELETE FROM enlaces WHERE token=?"), (token,))


def save_fichero(uid: str, datos: bytes, mime: str) -> str:
    """Logos y fotos van a la base de datos: el disco del alojamiento gratuito se borra en cada reinicio."""
    _init_schema()
    fid = secrets.token_urlsafe(16)
    with _lock, _conn() as c:
        c.execute(_q("INSERT INTO ficheros(id,user_id,mime,datos) VALUES(?,?,?,?)"), (fid, uid, mime, datos))
    return fid


def get_fichero(uid: str, fid: str) -> tuple[bytes, str] | None:
    _init_schema()
    with _lock, _conn() as c:
        r = c.execute(_q("SELECT datos, mime FROM ficheros WHERE id=? AND user_id=?"), (fid, uid)).fetchone()
    return (bytes(r["datos"]), r["mime"]) if r else None


def del_fichero(uid: str, fid: str) -> None:
    _init_schema()
    with _lock, _conn() as c:
        c.execute(_q("DELETE FROM ficheros WHERE id=? AND user_id=?"), (fid, uid))


_user_locks: dict[str, threading.RLock] = {}


def user_lock(uid: str) -> threading.RLock:
    """Un usuario, una operación a la vez: dos toques seguidos no se pisan el borrador."""
    with _lock:
        return _user_locks.setdefault(uid, threading.RLock())


def save_doc(uid: str, doc: dict) -> int:
    _init_schema()
    blob = json.dumps(doc, ensure_ascii=False)
    now = time.time()
    with _lock, _conn() as c:
        if _use_pg():
            r = c.execute(
                "INSERT INTO docs(user_id, tipo, numero, data, created) VALUES(%s, %s, %s, %s, %s) RETURNING id",
                (uid, doc["tipo"], doc["numero"], blob, now),
            ).fetchone()
            return int(r["id"])
        cur = c.execute(
            "INSERT INTO docs(user_id,tipo,numero,data,created) VALUES(?,?,?,?,?)",
            (uid, doc["tipo"], doc["numero"], blob, now),
        )
        return int(cur.lastrowid)


def get_doc(uid: str, doc_id: int) -> dict | None:
    _init_schema()
    with _lock, _conn() as c:
        r = c.execute(_q("SELECT id,data FROM docs WHERE user_id=? AND id=?"), (uid, doc_id)).fetchone()
    return {**json.loads(r["data"]), "id": r["id"]} if r else None


def list_docs(uid: str, limit: int = 5, tipo: str | None = None) -> list[dict]:
    _init_schema()
    q, args = "SELECT id,data FROM docs WHERE user_id=?", [uid]
    if tipo:
        q += " AND tipo=?"
        args.append(tipo)
    with _lock, _conn() as c:
        rows = c.execute(_q(q + " ORDER BY id DESC LIMIT ?"), (*args, limit)).fetchall()
    return [{**json.loads(r["data"]), "id": r["id"]} for r in rows]


def push_outbox(uid: str, msgs: list[dict]) -> None:
    _init_schema()
    with _lock, _conn() as c:
        for m in msgs:
            c.execute(_q("INSERT INTO outbox(user_id,msg) VALUES(?,?)"), (uid, json.dumps(m, ensure_ascii=False)))


def pop_outbox(uid: str) -> list[dict]:
    _init_schema()
    with _lock, _conn() as c:
        rows = c.execute(_q("SELECT id,msg FROM outbox WHERE user_id=? ORDER BY id"), (uid,)).fetchall()
        c.execute(_q("DELETE FROM outbox WHERE user_id=?"), (uid,))
    return [json.loads(r["msg"]) for r in rows]
