"""Adaptador WhatsApp Cloud API (oficial de Meta). Traduce mensajes entrantes al motor y las respuestas a la API.

Configurar en .env: WA_TOKEN, WA_PHONE_ID, WA_VERIFY_TOKEN, BASE_URL (URL pública https del túnel).
Webhook en Meta: {BASE_URL}/webhook  (campo "messages").
"""
import mimetypes

import httpx

from . import config, engine
from .config import FILES

GRAPH = f"https://graph.facebook.com/{config.WA_API_VERSION}"


def enabled() -> bool:
    return bool(config.WA_TOKEN and config.WA_PHONE_ID)


def _h():
    return {"Authorization": f"Bearer {config.WA_TOKEN}"}


def _download(media_id: str, uid: str, ext: str) -> str:
    meta = httpx.get(f"{GRAPH}/{media_id}", headers=_h(), timeout=20).json()
    data = httpx.get(meta["url"], headers=_h(), timeout=60).content
    d = FILES / uid
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"in_{media_id}{ext}"
    path.write_bytes(data)
    return str(path)


def _send(to: str, payload: dict) -> None:
    r = httpx.post(f"{GRAPH}/{config.WA_PHONE_ID}/messages", headers=_h(), timeout=30,
                   json={"messaging_product": "whatsapp", "to": to, **payload})
    if r.status_code >= 400:
        print("[wa] error enviando:", r.status_code, r.text)


def _upload(path: str) -> str:
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    with open(path, "rb") as fh:
        r = httpx.post(f"{GRAPH}/{config.WA_PHONE_ID}/media", headers=_h(), timeout=60,
                       data={"messaging_product": "whatsapp", "type": mime},
                       files={"file": (path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1], fh, mime)})
    r.raise_for_status()
    return r.json()["id"]


def send_out(to: str, msgs: list[dict]) -> None:
    for m in msgs:
        if m["type"] == "text":
            _send(to, {"type": "text", "text": {"body": m["text"][:4096], "preview_url": True}})
        elif m["type"] == "buttons":
            _send(to, {"type": "interactive", "interactive": {
                "type": "button", "body": {"text": m["text"][:1024]},
                "action": {"buttons": [{"type": "reply", "reply": {"id": b["id"][:256], "title": b["title"][:20]}}
                                       for b in m["buttons"][:3]]}}})
        elif m["type"] == "document":
            _send(to, {"type": "document", "document": {"id": _upload(m["path"]), "filename": m["filename"],
                                                          "caption": m.get("caption", "")}})


def process(body: dict) -> None:
    """Procesa el webhook (se llama en segundo plano para responder 200 a Meta al momento)."""
    for entry in body.get("entry", []):
        for ch in entry.get("changes", []):
            for msg in ch.get("value", {}).get("messages", []):
                uid = msg["from"]
                t = msg.get("type")
                if t == "text":
                    inc = {"type": "text", "text": msg["text"]["body"]}
                elif t == "audio":
                    inc = {"type": "audio", "path": _download(msg["audio"]["id"], uid, ".ogg")}
                elif t == "image":
                    inc = {"type": "image", "path": _download(msg["image"]["id"], uid, ".jpg")}
                elif t == "interactive" and msg["interactive"].get("type") == "button_reply":
                    r = msg["interactive"]["button_reply"]
                    inc = {"type": "button", "id": r["id"], "title": r["title"]}
                else:
                    send_out(uid, [engine.T("De momento entiendo texto, audios y fotos (para el logo) 🙂")])
                    continue
                send_out(uid, engine.handle(uid, inc))
