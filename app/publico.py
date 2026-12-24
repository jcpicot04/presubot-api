"""Lo que ve el cliente final: abre el enlace, lee el presupuesto y lo acepta o contesta. Sin cuenta ni app."""
import html
import time
from datetime import date, timedelta

from fastapi import APIRouter, Form, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from . import config, docs_gen, documentos, nlu, seguridad, store

router = APIRouter(tags=["publico"])

TX = {
    "es": dict(titulo="Presupuesto", para="Para", total="Total", base="Base", dto="Descuento", iva="IVA",
               ant="Anticipo al aceptar", valido="Válido hasta el {f}", pdf="Descargar el PDF", aceptar="Aceptar presupuesto",
               nombre="Tu nombre y apellidos", confirma="He leído el presupuesto y lo acepto",
               rechazar="No me interesa o quiero cambios",
               coment="Cuéntaselo a {n} (opcional)", enviar="Enviar respuesta", llamar="Llamar a {n}",
               ok="Presupuesto aceptado", ok2="{q} lo aceptó el {f}. {n} ya lo sabe.", no="Respuesta enviada",
               no2="{n} la verá en su móvil.",
               viejo="Este presupuesto ya no vale: hay una versión nueva. Pídele a {n} el enlace actualizado.",
               caduco="Este presupuesto caducó el {f}. Habla con {n} para renovarlo.",
               pie="Al aceptar se guardan tu nombre y la fecha para que {n} tenga constancia.",
               falta="Escribe tu nombre para aceptar."),
    "ca": dict(titulo="Pressupost", para="Per a", total="Total", base="Base", dto="Descompte", iva="IVA",
               ant="Bestreta en acceptar", valido="Vàlid fins al {f}", pdf="Descarregar el PDF", aceptar="Acceptar pressupost",
               nombre="El teu nom i cognoms", confirma="He llegit el pressupost i l'accepte",
               rechazar="No m'interessa o vull canvis",
               coment="Conta-li-ho a {n} (opcional)", enviar="Enviar resposta", llamar="Telefonar a {n}",
               ok="Pressupost acceptat", ok2="{q} el va acceptar el {f}. {n} ja ho sap.", no="Resposta enviada",
               no2="{n} la vorà en el seu mòbil.",
               viejo="Este pressupost ja no val: hi ha una versió nova. Demana a {n} l'enllaç actualitzat.",
               caduco="Este pressupost va caducar el {f}. Parla amb {n} per a renovar-lo.",
               pie="En acceptar es guarden el teu nom i la data perquè {n} en tinga constància.",
               falta="Escriu el teu nom per a acceptar."),
}
CSS = """*{box-sizing:border-box}body{font:18px/1.5 system-ui,sans-serif;background:#f3f5fa;color:#0f172a;margin:0;padding:16px}
main{max-width:560px;margin:auto}section{background:#fff;border:1px solid #dbe2ee;border-radius:18px;padding:20px;margin:0 0 14px}
h1{font-size:26px;margin:0}h2{font-size:20px;margin:0 0 8px}.m{color:#475569;margin:2px 0}ul{list-style:none;margin:0;padding:0}
li{display:flex;justify-content:space-between;gap:14px;padding:12px 0;border-bottom:1px solid #e4eaf4}li b{white-space:nowrap}
.t{display:flex;justify-content:space-between;padding:4px 0}.tt{font-size:24px;font-weight:800;margin-top:6px}
label{display:block;font-weight:600;margin:10px 0 6px}
input[type=text],textarea{width:100%;font:inherit;padding:14px;border:1.5px solid #64748b;border-radius:12px}
.c{display:flex;gap:12px;align-items:flex-start;font-weight:500}.c input{width:24px;height:24px;margin:2px 0 0;flex:none}
button,.b{display:block;width:100%;min-height:54px;border:0;border-radius:14px;background:#15803d;color:#fff;
font:700 18px system-ui;margin-top:14px;cursor:pointer;text-align:center;text-decoration:none;padding:14px}
.s{background:#fff;color:#1d4ed8;border:1.5px solid #1d4ed8}
summary{cursor:pointer;color:#1d4ed8;font-weight:600;padding:12px 0}
.ok{border-color:#15803d;background:#ecfdf3}.av{border-color:#b45309;background:#fffbeb}
:focus-visible{outline:3px solid #1d4ed8;outline-offset:2px}small{color:#475569;display:block;margin-top:12px;font-size:15px}"""


def _doc(token: str) -> tuple[str, dict]:
    r = store.get_enlace("doc:" + token)
    d = store.get_doc(*r) if r else None
    if not d:
        raise HTTPException(404, "Este enlace no existe. Pide el presupuesto otra vez.")
    return r[0], d


def _tx(d: dict) -> dict:
    return TX["ca" if d.get("idioma") == "ca" else "es"]


def _fecha(ts: float) -> str:
    return time.strftime("%d/%m/%Y", time.localtime(ts))


def _caduca(d: dict) -> date:
    return date.fromisoformat(d["fecha"]) + timedelta(days=30)


def _linea(a: str, b: str, cls: str = "t") -> str:
    return f'<div class="{cls}"><span>{a}</span><span>{b}</span></div>'


def _pagina(token: str, d: dict, error: str = "") -> str:
    t, e = _tx(d), html.escape
    biz, st = d.get("emisor") or {}, documentos.estado(d)
    n, cli = e(biz.get("nombre") or ""), e((d.get("cliente") or {}).get("nombre") or "")
    filas = ""
    for it in d["partidas"]:
        est, q = nlu.estancia_extra(it), ""
        if it["unidad"] != "pa":
            cant = f"{it['cantidad']:g}".replace(".", ",")
            q = f'<div class="m">{cant} {nlu.UNIT_LABEL.get(it["unidad"], it["unidad"])} × {nlu.money(it["precio_unitario"])}</div>'
        filas += f"<li><div>{e(it['concepto'])}{' · ' + e(est) if est else ''}{q}</div><b>{nlu.money(it['importe'])}</b></li>"
    tot = _linea(t["dto"], "-" + nlu.money(d["cuota_descuento"])) if d.get("cuota_descuento") else ""
    tot += _linea(t["base"], nlu.money(d["base"])) + _linea(f"{t['iva']} {d['iva']:g}%", nlu.money(d["cuota_iva"]))
    tot += _linea(t["total"], nlu.money(d["total"]), "t tt")
    if d.get("importe_anticipo"):
        tot += _linea(t["ant"], nlu.money(d["importe_anticipo"]))
    cad = _caduca(d).strftime("%d/%m/%Y")
    aviso = lambda cls, tit, txt: (f'<section class="{cls}" role="status">' + (f"<h2>{tit}</h2>" if tit else "")  # noqa: E731
                                   + txt + "</section>")
    if st in ("aceptado", "facturado"):
        quien = t["ok2"].format(q=e(d["respondido_por"]), f=_fecha(d["respondido_en"]), n=n) if d.get("respondido_por") else ""
        accion = aviso("ok", "✓ " + t["ok"], quien)
    elif st == "rechazado":
        accion = aviso("av", t["no"], t["no2"].format(n=n))
    elif st == "sustituido":
        accion = aviso("av", "", t["viejo"].format(n=n))
    elif date.today() > _caduca(d):
        accion = aviso("av", "", t["caduco"].format(f=cad, n=n))
    else:
        err = f'<p class="av" role="alert">{error}</p>' if error else ""
        accion = f"""<section><form method="post" action="/p/{token}/aceptar"><label for="q">{t['nombre']}</label>
<input type="text" id="q" name="quien" required maxlength="100" autocomplete="name">{err}
<label class="c"><input type="checkbox" name="ok" value="1" required><span>{t['confirma']}</span></label>
<button>{t['aceptar']}</button></form><small>{t['pie'].format(n=n)}</small>
<details><summary>{t['rechazar']}</summary><form method="post" action="/p/{token}/rechazar">
<label for="c">{t['coment'].format(n=n)}</label><textarea id="c" name="comentario" rows="3" maxlength="500"></textarea>
<button class="s">{t['enviar']}</button></form></details></section>"""
    tel = "".join(c for c in biz.get("telefono") or "" if c.isdigit() or c == "+")
    llamar = f'<a class="b s" href="tel:{tel}">{t["llamar"].format(n=n)}</a>' if tel else ""
    return f"""<!doctype html><html lang="{'ca' if d.get('idioma') == 'ca' else 'es'}"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<meta name="referrer" content="no-referrer"><title>{t['titulo']} {e(d['numero'])} · {n}</title>
<meta property="og:title" content="{t['titulo']} · {n}"><style>{CSS}</style><main>
<section><h1>{t['titulo']}</h1><p class="m">{n} · {e(d['numero'])}</p><p class="m">{t['para']} {cli}</p>
<p class="m">{t['valido'].format(f=cad)}</p></section><section><ul>{filas}</ul>{tot}</section>{accion}
<section><a class="b s" style="margin:0" href="/p/{token}/pdf">{t['pdf']}</a>{llamar}</section></main>
<script>fetch('/p/{token}/visto',{{method:'POST'}})</script></html>"""


PRIVACIDAD = (  # si cambia un proveedor o lo que se le envía, cambiar aquí y PRIVACIDAD_FECHA
    ("Qué guarda la app", "Los datos de tu negocio, los de tus clientes (nombre, dirección, NIF y teléfono, si los das), tus presupuestos y facturas, tus precios y las fotos "
     "que añadas. Si un cliente acepta o contesta desde el enlace, también se guardan su nombre, la fecha y su comentario. Sirven solo para hacer y gestionar tus documentos. No se venden ni se usan para publicidad."),
    ("Tu voz", "El audio que dictas se envía a Cloudflare para pasarlo a texto. En nuestro servidor se borra en cuanto se transcribe."),
    ("Inteligencia artificial", "El texto de lo que dictas o escribes para un presupuesto o factura nuevos puede enviarse a una inteligencia artificial de Cloudflare (Workers AI) para entenderlo mejor. "
     "Va el texto completo: incluye el nombre del cliente y cualquier otro dato que digas, como su dirección, NIF o teléfono. "
     "Cloudflare declara que no entrena modelos con ese contenido y que no lo conserva cuando ya no hace falta para responder, salvo obligaciones legales. "
     "La IA solo propone las líneas: revisa siempre el documento antes de enviarlo."),
    ("Direcciones", "Para corregir el nombre de una calle se consulta CartoCiudad, del Instituto Geográfico Nacional. Solo se envían la calle y el pueblo, nunca el número, el piso ni el nombre del cliente."),
    ("Dónde están los datos", "El servidor está en Render y la base de datos en Neon, los dos en Fráncfort (Alemania). Cloudflare no indica en qué país procesa cada petición, así que puede ser fuera de la Unión Europea."),
    ("Tus derechos", "Puedes pedir ver, corregir, llevarte o borrar tus datos. También puedes reclamar ante la Agencia Española de Protección de Datos (aepd.es)."),
)
PRIVACIDAD_FECHA = "24/12/2026"


@router.get("/privacidad", response_class=HTMLResponse)
def privacidad():
    quien = html.escape(config.PRIVACIDAD_CONTACTO) or "PresuBot está en pruebas. Para cualquier duda sobre tus datos, habla con la persona que te ha dado la app."
    partes = "".join(f"<section><h2>{t}</h2><p>{x}</p></section>" for t, x in (*PRIVACIDAD, ("Responsable y contacto", quien)))
    return f"""<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Privacidad · PresuBot</title><style>{CSS}</style><main><section><h1>Privacidad en PresuBot</h1>
<p class="m">Actualizado el {PRIVACIDAD_FECHA}</p></section>{partes}</main></html>"""


@router.get("/p/{token}", response_class=HTMLResponse)
def ver(token: str):
    return HTMLResponse(_pagina(token, _doc(token)[1]), headers={"Cache-Control": "no-store"})


@router.post("/p/{token}/visto")
def visto(token: str):
    """Lo llama la página al abrirse (no la vista previa que hace WhatsApp del enlace)."""
    uid, _ = _doc(token)
    with store.user_lock(uid):
        d = _doc(token)[1]
        if documentos.estado(d) == "enviado" and not d.get("visto_en"):
            d["visto_en"] = time.time()
            store.update_doc(uid, d)
    return {"ok": True}


def _responder(token: str, nuevo: str, quien: str, comentario: str = "") -> None:
    uid, _ = _doc(token)
    with store.user_lock(uid):
        d = _doc(token)[1]
        if documentos.estado(d) in ("pendiente", "enviado") and date.today() <= _caduca(d):
            d["comentario"] = comentario[:500] or None
            documentos.cambiar_estado(uid, d, nuevo, quien)


@router.post("/p/{token}/aceptar", response_class=HTMLResponse)
def aceptar(token: str, quien: str = Form(""), ok: str = Form("")):
    quien = " ".join(quien.split())[:100]
    if len(quien) < 2 or not ok:
        d = _doc(token)[1]
        return HTMLResponse(_pagina(token, d, _tx(d)["falta"]), 400)
    _responder(token, "aceptado", quien)
    return RedirectResponse(f"/p/{token}", 303)


@router.post("/p/{token}/rechazar")
def rechazar(token: str, comentario: str = Form("")):
    d = _doc(token)[1]
    _responder(token, "rechazado", (d.get("cliente") or {}).get("nombre") or "cliente", comentario.strip())
    return RedirectResponse(f"/p/{token}", 303)


@router.get("/p/{token}/pdf")
def pdf(token: str):
    if seguridad.frenar(f"pdf:{token}", 60):
        raise HTTPException(429, "Demasiadas descargas seguidas. Espera unos minutos.")
    uid, d = _doc(token)
    f = docs_gen.make_pdf(store.get_user(uid), d)
    return FileResponse(f, filename=f.name, media_type="application/pdf", content_disposition_type="inline")
