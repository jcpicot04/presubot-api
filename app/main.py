"""Servidor: simulador de chat para el móvil + webhook de WhatsApp + página de pago simulada.

    .venv\\Scripts\\python -m app.main            # HTTPS en :8443 (necesario para el micro del móvil)
    .venv\\Scripts\\python -m app.main --http     # HTTP en :8000 (audio por archivo)
"""
import re
import shutil
import socket
import sys
import uuid
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from . import config, engine, mobile_api, publico, seguridad, store, whatsapp
from .config import FILES, ROOT

app = FastAPI(title="PresuBot")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # sin cookies: el acceso va en la cabecera Authorization
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(mobile_api.router)
app.include_router(publico.router)
_SAFE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def _uid(uid: str) -> str:
    if not _SAFE.match(uid):
        raise HTTPException(400, "uid inválido")
    return "web_" + uid


def _web(uid: str, msgs: list[dict]) -> list[dict]:
    """Convierte rutas locales de documentos en URLs servidas."""
    out = []
    for m in msgs:
        if m["type"] == "document":
            m = {**m, "url": seguridad.firmar(f"/files/{uid}/{Path(m['path']).name}")}
            m.pop("path")
        out.append(m)
    return out


@app.get("/", response_class=HTMLResponse)
def index():
    return (ROOT / "static" / "index.html").read_text(encoding="utf-8")


@app.post("/api/send")
async def send(uid: str = Form(...), text: str = Form(""), button_id: str = Form(""), button_title: str = Form(""),
               kind: str = Form(""), file: UploadFile | None = File(None)):
    u = _uid(uid)
    if file is not None:
        d = FILES / u
        d.mkdir(parents=True, exist_ok=True)
        ext = Path(file.filename or "").suffix.lower()[:6] or (".webm" if kind == "audio" else ".jpg")
        path = d / f"in_{uuid.uuid4().hex[:8]}{ext}"
        with path.open("wb") as fh:
            shutil.copyfileobj(file.file, fh)
        is_audio = kind == "audio" or (file.content_type or "").startswith(("audio", "video"))
        msg = {"type": "audio" if is_audio else "image", "path": str(path)}
    elif button_id:
        msg = {"type": "button", "id": button_id, "title": button_title}
    else:
        msg = {"type": "text", "text": text}
    try:
        return {"messages": _web(u, await run_in_threadpool(engine.handle, u, msg))}
    finally:
        if file is not None:
            path.unlink(missing_ok=True)  # el audio y la foto ya están procesados


@app.get("/salud")
def salud():
    return {"ok": True, "datos": store.backend_name()}


@app.get("/api/poll")
def poll(uid: str):
    u = _uid(uid)
    return {"messages": _web(u, store.pop_outbox(u))}


@app.post("/api/reset")
def reset(uid: str = Form(...)):
    store.delete_user(_uid(uid))
    return {"ok": True}


@app.get("/files/{uid}/{name}")
def files(uid: str, name: str, e: int = 0, s: str = ""):
    if not seguridad.firma_ok(f"/files/{uid}/{name}", e, s):
        raise HTTPException(403, "Enlace caducado")
    p = (FILES / uid / name).resolve()
    if not p.is_relative_to(FILES.resolve()) or not p.exists():
        raise HTTPException(404)
    return FileResponse(p, filename=name, content_disposition_type="inline")


# ---------------------------------------------------------------- pago simulado (en producción: Stripe)

_PAY = """<!doctype html><html lang=es><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Pago PresuBot</title><style>body{font-family:system-ui;background:#f4f6f8;margin:0;padding:24px 16px;color:#1d2733}
.c{max-width:420px;margin:auto;background:#fff;border-radius:16px;padding:24px;box-shadow:0 4px 20px #0001}
h1{font-size:20px;margin:0 0 4px}.p{font-size:34px;font-weight:700;margin:16px 0}.b{display:block;width:100%;padding:14px;
border:0;border-radius:10px;background:#111;color:#fff;font-size:17px;margin-top:10px}.n{font-size:13px;color:#667;margin-top:16px}
</style><div class=c><h1>PresuBot · Plan mensual</h1><div>Presupuestos y facturas ilimitados</div>
<div class=p>%PRICE% €<small style="font-size:15px;font-weight:400">/mes</small></div>
<form method=post><button class=b>💳 Pagar (simulado)</button></form>
<p class=n>⚠️ Página de <b>pago simulado</b> para la demo. En producción aquí va un Stripe Payment Link
(tarjeta, Apple Pay, Google Pay) y, más adelante, Bizum.</p></div>"""


def _pago_valido(uid: str, e: int, s: str) -> None:
    """Solo en pruebas, y solo con el enlace que ha recibido ese pintor."""
    if not config.PAGO_SIMULADO:
        raise HTTPException(404)
    if not seguridad.firma_ok(f"/pago/{uid}", e, s):
        raise HTTPException(403, "Enlace caducado")


@app.get("/pago/{uid}", response_class=HTMLResponse)
def pago(uid: str, e: int = 0, s: str = ""):
    _pago_valido(uid, e, s)
    return _PAY.replace("%PRICE%", config.PRICE_EUR_MONTH)


@app.post("/pago/{uid}", response_class=HTMLResponse)
def pago_ok(uid: str, e: int = 0, s: str = ""):
    _pago_valido(uid, e, s)
    if not store.get_user(uid).get("negocio"):
        raise HTTPException(404)
    engine.mark_paid(uid)
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<body style='font-family:system-ui;text-align:center;padding:60px 16px'><h1>✅ Pago completado</h1>"
            "<p>Ya puedes volver a PresuBot.</p>")


# ---------------------------------------------------------------- WhatsApp Cloud API


@app.get("/webhook")
def wa_verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == config.WA_VERIFY_TOKEN:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403)


@app.post("/webhook")
async def wa_hook(request: Request, bg: BackgroundTasks):
    if not whatsapp.enabled():
        raise HTTPException(503, "WhatsApp no configurado")
    bg.add_task(whatsapp.process, await request.json())
    return {"ok": True}


# ---------------------------------------------------------------- arranque


def _lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def _cert(ip: str) -> tuple[str, str]:
    """Certificado autofirmado para que el navegador del móvil permita usar el micrófono."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    d = config.DATA / "certs"
    d.mkdir(exist_ok=True)
    key_p, crt_p = d / f"{ip}.key", d / f"{ip}.crt"
    if not crt_p.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "PresuBot local")])
        now = datetime.datetime.now(datetime.timezone.utc)
        crt = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
               .serial_number(x509.random_serial_number()).not_valid_before(now)
               .not_valid_after(now + datetime.timedelta(days=825))
               .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                                           x509.IPAddress(ipaddress.ip_address(ip)),
                                                           x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
               .sign(key, hashes.SHA256()))
        key_p.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
        crt_p.write_bytes(crt.public_bytes(serialization.Encoding.PEM))
    return str(key_p), str(crt_p)


def run():
    import uvicorn

    from . import nlu

    http = "--http" in sys.argv
    ip, port = _lan_ip(), (8000 if http else 8443)
    url = f"{'http' if http else 'https'}://{ip}:{port}"
    print("\n  PresuBot listo")
    print(f"  Móvil (misma wifi): {url}")
    print(f"  Motor de lenguaje:  {'LLM ' + config.LLM_MODEL + ' @ ' + config.LLM_BASE_URL if nlu.llm_available() else 'reglas (sin LLM)'}")
    print(f"  WhatsApp Cloud API: {'activo' if whatsapp.enabled() else 'no configurado'}\n")
    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.print_ascii(invert=True)
    except Exception:
        pass
    if not http:
        print("  (El móvil avisará de 'conexión no segura' la primera vez: Avanzado → Continuar. Es tu propio PC.)\n")
    import threading

    from . import stt
    if config.STT_BACKEND.split(",")[0].strip() == "local":
        threading.Thread(target=stt._get, daemon=True).start()  # precarga Whisper: el primer audio ya va rápido
    kw = {} if http else dict(zip(("ssl_keyfile", "ssl_certfile"), _cert(ip)))
    uvicorn.run(app, host="0.0.0.0", port=port, **kw)


if __name__ == "__main__":
    run()
