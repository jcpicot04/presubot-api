"""API JSON de la app móvil (Expo).

Acceso: cabeceras `X-Uid` y `Authorization: Bearer <token>`. El token se consigue en /registro (móvil nuevo) o en
/recuperar (con el código para cambiar de móvil). PDF, Excel y fotos se sirven con enlaces firmados que caducan.

Los errores previstos llegan como {"detail": {"codigo": ..., "mensaje": ...}} en el idioma del pintor.
"""
from __future__ import annotations

import base64
import re
import secrets
import time
import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import config, docs_gen, documentos, engine, lugares, nlu, seguridad, store
from .config import FILES

router = APIRouter(prefix="/api/mobile", tags=["mobile"])
MAX_AUDIO, MAX_IMAGEN, MAX_FOTOS = 15 * 1024 * 1024, 8 * 1024 * 1024, 8
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
UNIDADES = {"m2", "ml", "ud", "h", "pa"}
TODOS = 5000


# ---------------------------------------------------------------- acceso


def _error(status: int, codigo: str, mensaje: str, **extra) -> HTTPException:
    return HTTPException(status, {"codigo": codigo, "mensaje": mensaje, **extra})


def _falla(u: dict, e: documentos.Error, status: int = 409) -> HTTPException:
    return _error(status, e.codigo, engine._t(u, e.es, e.ca), **e.extra)


def _muid(uid: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", uid or ""):
        raise _error(400, "uid", "Identificador inválido.")
    return "app_" + uid


def _sin_acceso() -> HTTPException:
    return _error(401, "sin_acceso", "Este móvil no tiene acceso a esa cuenta.")


def usuario(x_uid: str = Header(""), authorization: str = Header("")) -> str:
    uid = _muid(x_uid)
    if not seguridad.token_valido(store.get_user(uid), authorization.removeprefix("Bearer ").strip()):
        raise _sin_acceso()
    return uid


def _b64(txt: str, maximo: int, que: str) -> bytes:
    if len(txt) > maximo * 4 // 3 + 8:
        raise _error(413, "grande", f"{que}: demasiado grande.")
    try:
        return base64.b64decode(txt, validate=True)
    except ValueError as e:
        raise _error(400, "fichero", f"{que}: no se ha podido leer.") from e


# ---------------------------------------------------------------- lo que ve la app


def _precios(u: dict) -> list[dict[str, Any]]:
    t, names = u.get("tarifas", {}), u.get("tarifas_nombres", {})
    cat = {p["id"]: p for p in nlu.vocab()["partidas"]}
    items: list[dict] = []
    seen, pids = set(), set()

    def add(k, nombre, un, v):
        items.append({"key": k, "nombre": nombre, "unidad": un, "unidad_label": nlu.UNIT_LABEL.get(un, un), "precio": v})

    for k, v in t.items():
        if not k.startswith("c:"):
            continue
        nm = names.get(k, {"n": k[2:].capitalize(), "u": "m2"})
        pids.add((nlu._match_partida(nlu.normalize(nm["n"])) or {}).get("id"))
        if nlu.fold(nm["n"]) not in seen:
            seen.add(nlu.fold(nm["n"]))
            add(k, nm["n"], nm.get("u") or "m2", v)
    for k, v in t.items():  # guardados solo por tipo de trabajo
        if k in cat and k not in pids:
            add(k, "Pintura general" if cat[k].get("generica") else cat[k]["nombre"], cat[k]["unidad"], v)
    return sorted(items, key=lambda x: nlu.fold(x["nombre"]))


_CAMPOS_DOC = ("id", "tipo", "numero", "fecha", "origen", "cliente", "partidas", "bruto", "descuento", "cuota_descuento", "base",
               "iva", "cuota_iva", "retencion", "cuota_retencion", "total", "anticipo", "importe_anticipo", "notas", "version",
               "rectifica", "sustituido_por", "factura", "enviado_en", "visto_en", "respondido_en", "respondido_por", "comentario",
               "cobrado_en", "ya_cobrado", "anticipo_cobrado", "recordado_en", "idioma")


def _doc(uid: str, d: dict) -> dict[str, Any]:
    ruta = f"/api/mobile/docs/{d['id']}"
    return {**{k: d.get(k) for k in _CAMPOS_DOC},
            "partidas": [{**x, "unidad_label": nlu.UNIT_LABEL.get(x.get("unidad"), x.get("unidad"))} for x in d.get("partidas", [])],
            "estado": documentos.estado(d), "aviso": bool(d.get("aviso")),
            "pdf_url": seguridad.firmar(f"{ruta}/pdf/{uid}"), "xlsx_url": seguridad.firmar(f"{ruta}/xlsx/{uid}"),
            "fichero": docs_gen.filename(d, "pdf")[:-4],
            "enlace": f"/p/{d['token']}" if d.get("token") and d["tipo"] == "presupuesto" else None,
            "fotos": [{"id": f, "url": seguridad.firmar(f"/api/mobile/ficheros/{uid}/{f}")} for f in d.get("fotos", [])]}


def _pregunta(u: dict) -> dict | None:
    """Lo que falta para poder generar el documento, para resaltarlo en la ficha."""
    d = u.get("draft")
    falt = engine._missing(u) if d else []
    if not falt:
        return None
    idx, campo = [int(x.split(":")[1]) for x in falt if x.startswith("precio:")], falt[0]
    grupos = []
    if idx and not campo.startswith(("cliente.nombre", "partidas")):
        campo = "precios"
        for g in engine._price_groups(d, idx):
            un = d["partidas"][g[0]]["unidad"]
            grupos.append({"indices": g, "concepto": d["partidas"][g[0]]["concepto"], "unidad_label": nlu.UNIT_LABEL.get(un, un)})
    return {"campo": campo, "faltan": falt, "grupos": grupos}


def _borrador(u: dict) -> dict[str, Any] | None:
    d = u.get("draft")
    if not d:
        return None
    viejo = store.get_doc(u["id"], d["_sustituye"]) if d.get("_sustituye") else None
    lineas = [{
        "index": i, "concepto": it.get("concepto") or "", "estancia": nlu.estancia_extra(it) or "", "cantidad": it.get("cantidad"),
        "unidad": it.get("unidad") or "ud", "unidad_label": nlu.UNIT_LABEL.get(it.get("unidad"), it.get("unidad")),
        "precio_unitario": it.get("precio_unitario"), "importe": it.get("importe"),
        "precio_guardado": bool(it.get("_precio_guardado")), "falta_cantidad": bool(it.get("_falta_cantidad")),
    } for i, it in enumerate(d.get("partidas", []))]
    return {
        "tipo": d.get("tipo", "presupuesto"), "origen": d.get("origen"), "cliente": d.get("cliente", {}),
        "cliente_conocido": bool(d.get("_cliente_conocido")), "dir_original": d.get("_dir_original"),
        "corrige": viejo["numero"] if viejo else None, "rectificativa": bool(viejo and viejo["tipo"] == "factura"),
        "fecha": d.get("fecha"), "partidas": lineas,
        **{k: d.get(k) or 0 for k in ("bruto", "cuota_descuento", "base", "iva", "cuota_iva", "retencion", "cuota_retencion",
                                      "total", "importe_anticipo")},
        "descuento": d.get("descuento"), "anticipo": d.get("anticipo"), "notas": d.get("notas") or "",
    }


def _contadores(u: dict) -> dict[str, int]:
    """El móvil los guarda: si el servidor perdiera los datos, la numeración no volvería a empezar."""
    anio, out = date.today().year, {}
    for tipo, p in store.PREFIJOS.items():
        k = f"{p}-{anio}"
        out[k] = int(store.next_number(u["id"], tipo, int(u.get("num_min", {}).get(k, 0))).rsplit("-", 1)[1]) - 1
    return out


def _estado(u: dict) -> dict[str, Any]:
    uid, docs = u["id"], store.list_docs(u["id"], TODOS)
    neg = {k: v for k, v in (u.get("negocio") or {}).items() if k not in ("logo", "logo_id")}
    lid = (u.get("negocio") or {}).get("logo_id")
    neg["logo_url"] = seguridad.firmar(f"/api/mobile/ficheros/{uid}/{lid}") if lid else None
    plan = u.get("plan") or {}
    return {
        "uid": uid.removeprefix("app_"), "onboarded": bool(neg.get("nombre")), "negocio": neg,
        "doc_lang": u.get("doc_lang", "es"), "idioma_app": u.get("idioma_app", "es"), "iva_defecto": u.get("iva_defecto", 21.0),
        "modulos": bool(u.get("modulos")),
        "provincias": u.get("provincias") or ([u["provincia"]] if u.get("provincia") else []),
        "plan": {"status": plan.get("status", "trial"), "hasta": plan.get("hasta"), "price_eur": config.PRICE_EUR_MONTH,
                 "caducado": bool(plan) and plan.get("status") != "activo" and time.time() > plan.get("hasta", 0)},
        "codigo_creado": bool(u.get("codigo_huella")),
        "draft": _borrador(u), "pregunta": _pregunta(u),
        "borradores": [{"id": b["id"], "tipo": b["draft"].get("tipo", "presupuesto"), "total": b["draft"].get("total", 0),
                        "cliente": (b["draft"].get("cliente") or {}).get("nombre"), "trabajos": len(b["draft"]["partidas"])}
                       for b in reversed(u.get("aparcados", []))],
        "stats": documentos.cifras(docs), "tareas": documentos.tareas(docs),
        "recent_docs": [_doc(uid, d) for d in docs if documentos.activo(d)][:5], "prices": _precios(u),
        "contadores": _contadores(u),
    }


def _mensajes(msgs: list[dict]) -> list[dict]:
    """Lo que la ficha no enseña ya por sí sola: avisos y dudas (sin el eco del audio ni el resumen)."""
    return [{"type": m["type"], "text": m.get("text", "").replace("*", ""), "buttons": m.get("buttons", [])} for m in msgs
            if m["type"] != "document" and not m.get("text", "").startswith(("🎙️ He entendido", "📋"))]


# ---------------------------------------------------------------- alta y cuenta


class Registro(BaseModel):
    uid: str | None = None
    token: str | None = Field(None, min_length=32, max_length=128)


def _ip(r: Request) -> str:
    return r.client.host if r.client else ""


@router.post("/registro")
def registro(p: Registro, request: Request):
    """Móvil nuevo -> cuenta nueva. Un móvil de antes de los tokens (uid sin token) reclama su cuenta una sola vez."""
    if seguridad.frenar("reg:" + _ip(request), 60):
        raise _error(429, "frenado", "Demasiados intentos. Espera unos minutos.")
    uid = _muid(p.uid) if p.uid else "app_u_" + secrets.token_hex(12)
    with store.user_lock(uid):
        u = store.get_user(uid)
        if u.get("tokens"):
            if not (p.token and seguridad.token_valido(u, p.token)):
                raise _sin_acceso()
            token = p.token
        else:
            token = seguridad.nuevo_token(u, p.token)
            store.save_user(u)
    return {"uid": uid.removeprefix("app_"), "token": token}


class Codigo(BaseModel):
    codigo: str


@router.post("/recuperar")
def recuperar(p: Codigo, request: Request):
    if seguridad.frenar("rec:" + _ip(request)):
        raise _error(429, "frenado", "Demasiados intentos. Espera unos minutos.")
    uid = seguridad.usuario_por_codigo(p.codigo)
    if not uid:
        raise _error(404, "codigo", "Ese código no es correcto. Revisa las letras.")
    with store.user_lock(uid):
        u = store.get_user(uid)
        token = seguridad.nuevo_token(u)
        store.save_user(u)
    return {"uid": uid.removeprefix("app_"), "token": token}


@router.post("/codigo")
def crear_codigo(uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u = store.get_user(uid)
        codigo = seguridad.nuevo_codigo(u)
        store.save_user(u)
    return {"codigo": codigo, "state": _estado(u)}


@router.get("/state")
def get_state(uid: str = Depends(usuario)):
    return _estado(store.get_user(uid))


class Perfil(BaseModel):
    demo: bool = False
    nombre: str | None = Field(None, max_length=120)
    nif: str | None = Field(None, max_length=20)
    direccion: str | None = Field(None, max_length=200)
    telefono: str | None = Field(None, max_length=30)
    email: str | None = Field(None, max_length=120)
    iban: str | None = Field(None, max_length=50)
    doc_lang: str | None = None
    idioma_app: str | None = None
    iva_defecto: float | None = Field(None, ge=0, le=21)
    modulos: bool | None = None
    provincias: list[str] | None = None
    proxima_factura: int | None = Field(None, ge=1, le=99999)


@router.put("/profile")
def perfil(p: Perfil, uid: str = Depends(usuario)):
    """Alta (con el nombre basta) y cambios posteriores."""
    with store.user_lock(uid):
        u = store.get_user(uid)
        neg = u.setdefault("negocio", {})
        if p.demo:
            neg.update(nombre="Pinturas y Decoración Paco", nif="12345678Z", direccion="C/ Real 10, 46800 Xàtiva (València)",
                       telefono="600 000 000", email="pinturaspaco@ejemplo.es", iban="ES00 0000 0000 0000 0000 0000")
        for k in ("doc_lang", "idioma_app"):
            if getattr(p, k) in ("es", "ca"):
                u[k] = getattr(p, k)
        if p.nombre is not None and not p.nombre.strip():
            raise _error(400, "nombre", engine._t(u, "Escribe tu nombre o el de tu negocio.", "Escriu el teu nom o el del teu negoci."))
        for k in ("nombre", "nif", "direccion", "telefono", "email", "iban"):
            v = getattr(p, k)
            if v is not None:
                neg[k] = re.sub(r"[\s.-]", "", v).upper() if k == "nif" else v.strip()
        for k in ("iva_defecto", "modulos"):
            if getattr(p, k) is not None:
                u[k] = getattr(p, k)
        if p.provincias is not None:
            u["provincias"] = [x for x in p.provincias if x in lugares.PROVINCIAS]
        if p.proxima_factura is not None:
            sig = int(store.next_number(uid, "factura", p.proxima_factura - 1).rsplit("-", 1)[1])
            if sig != p.proxima_factura:
                raise _error(409, "numero", engine._t(
                    u, f"Ya tienes facturas hasta la {sig - 1}. La siguiente tiene que ser la {sig} o mayor.",
                    f"Ja tens factures fins a la {sig - 1}. La següent ha de ser la {sig} o major."))
            u.setdefault("num_min", {})[f"F-{date.today().year}"] = p.proxima_factura - 1
        if neg.get("nombre") and str(u.get("state", "NEW")).startswith(("NEW", "ONB_")):
            u["state"] = "IDLE"
        u.setdefault("plan", {"status": "trial", "hasta": time.time() + config.TRIAL_DAYS * 86400})
        u.setdefault("iva_defecto", 21.0)
        engine._learn_home(u)
        if p.modulos is not None and u.get("draft"):
            engine._set_draft(u, u["draft"], u["draft"].get("tipo", "presupuesto"), keep=u["draft"])
        store.save_user(u)
    return _estado(u)


class Imagen(BaseModel):
    image_base64: str


@router.post("/logo")
def subir_logo(p: Imagen, uid: str = Depends(usuario)):
    datos = _b64(p.image_base64, MAX_IMAGEN, "Logo")
    with store.user_lock(uid):
        u = store.get_user(uid)
        try:
            documentos.guardar_logo(u, datos)
        except documentos.Error as e:
            raise _falla(u, e, 400) from e
        store.save_user(u)
    return _estado(u)


@router.delete("/logo")
def quitar_logo(uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u = store.get_user(uid)
        for k in ("logo", "logo_id"):
            u.get("negocio", {}).pop(k, None)
        store.save_user(u)
    return _estado(u)


class Restaurar(BaseModel):
    """Copia que guarda el móvil, por si el servidor perdiera los datos."""
    contadores: dict[str, int] = {}
    precios: list[dict] = []


@router.post("/restaurar")
def restaurar(p: Restaurar, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u = store.get_user(uid)
        nm = u.setdefault("num_min", {})
        for k, v in p.contadores.items():
            if re.fullmatch(r"[PFR]-20\d{2}", k) and 0 < v < 100000:
                nm[k] = max(nm.get(k, 0), v)
        if not u.get("tarifas"):
            for x in p.precios[:300]:
                k, n, v = str(x.get("key") or "")[:120], str(x.get("nombre") or "")[:120], x.get("precio")
                if k and n and isinstance(v, (int, float)) and v > 0:
                    u.setdefault("tarifas", {})[k] = float(v)
                    un = x.get("unidad") if x.get("unidad") in UNIDADES else "m2"
                    u.setdefault("tarifas_nombres", {})[k] = {"n": n, "u": un}
        store.save_user(u)
    return _estado(u)


# ---------------------------------------------------------------- dictar


class Dictado(BaseModel):
    texto: str = Field("", max_length=4000)
    audio_base64: str = ""
    ext: str = ".m4a"
    boton: str = ""
    nuevo: bool = False  # empezar un documento nuevo (aparca el que hubiera a medias)
    req_id: str = Field("", max_length=64)  # lo repite el móvil si reintenta: no se apunta dos veces


@router.post("/dictate")
async def dictar(p: Dictado, uid: str = Depends(usuario)):
    return await run_in_threadpool(_dictar, p, uid)


def _dictar(p: Dictado, uid: str) -> dict:
    with store.user_lock(uid):
        u = store.get_user(uid)
        if not u.get("negocio", {}).get("nombre"):
            raise _error(409, "alta", "Falta el nombre del negocio.")
        if p.req_id and p.req_id in u.get("hechos", []):
            return {"transcript": None, "messages": [], "ok": True, "state": _estado(u)}
        ruta = None
        if p.audio_base64:
            datos = _b64(p.audio_base64, MAX_AUDIO, "Audio")
            d = FILES / uid
            d.mkdir(parents=True, exist_ok=True)
            ext = re.sub(r"[^a-z0-9]", "", p.ext.lower())[:5] or "m4a"
            ruta = d / f"in_{uuid.uuid4().hex}.{ext}"
            ruta.write_bytes(datos)
            msg: dict[str, Any] = {"type": "audio", "path": str(ruta)}
        elif p.boton:
            msg = {"type": "button", "id": p.boton, "title": ""}
        elif p.texto.strip():
            msg = {"type": "text", "text": p.texto.strip()}
        else:
            raise _error(400, "vacio", "Envía un audio o un texto.")
        try:
            out = engine.handle(uid, {**msg, "nuevo": p.nuevo})
        finally:
            if ruta:
                ruta.unlink(missing_ok=True)  # la voz no se guarda: solo sirve para sacar el texto
        u = store.get_user(uid)
        eco = next((m["text"] for m in out if m.get("text", "").startswith("🎙️ He entendido: «")), None)
        oido = eco is not None or not p.audio_base64
        if p.req_id and oido:
            u["hechos"] = [*u.get("hechos", []), p.req_id][-30:]
            store.save_user(u)
        return {"transcript": eco[len("🎙️ He entendido: «"):-1] if eco else None, "messages": _mensajes(out), "ok": oido,
                "state": _estado(u)}


# ---------------------------------------------------------------- borrador


class Linea(BaseModel):
    concepto: str | None = Field(None, max_length=500)
    cantidad: float | None = Field(None, gt=0, le=1_000_000)
    unidad: str | None = None
    precio_unitario: float | None = Field(None, ge=0, le=1_000_000)


class Condicion(BaseModel):
    tipo: str  # pct | eur | no
    valor: float = Field(0, ge=0, le=1_000_000)


class CambioBorrador(BaseModel):
    tipo: str | None = None
    cliente: dict[str, str] | None = None
    iva: float | None = Field(None, ge=0, le=21)
    notas: str | None = Field(None, max_length=2000)
    fecha: str | None = None
    descuento: Condicion | None = None
    anticipo: Condicion | None = None
    editar: int | None = None
    linea: Linea | None = None
    borrar: int | None = None
    precios: dict[int, Annotated[float, Field(ge=0, le=1_000_000)]] | None = None  # {índice: precio}: contesta de una vez a «¿a cuánto lo cobras?»
    saltar: list[str] | None = None  # cliente.nif / cliente.direccion en facturas


def _linea(u: dict, it: dict, x: Linea) -> None:
    if x.concepto is not None and x.concepto.strip():
        it["concepto"] = x.concepto.strip()
        it["_clase"] = (nlu._match_partida(nlu.normalize(it["concepto"])) or {}).get("id")
    if x.unidad in UNIDADES:
        it["unidad"] = x.unidad
    if x.cantidad is not None:
        it["cantidad"] = x.cantidad
        it.pop("_falta_cantidad", None)
    if it.get("unidad") == "pa":
        it["cantidad"] = 1.0
        it.pop("_falta_cantidad", None)
    if x.precio_unitario is not None:
        it["precio_unitario"] = x.precio_unitario
        it.pop("_precio_guardado", None)
        if x.precio_unitario > 0 and it.get("unidad") != "pa":  # 0 € o un importe cerrado no son su tarifa
            engine._learn_price(u, it, x.precio_unitario)
    it["total"] = None


def _sin_borrador() -> HTTPException:
    return _error(404, "sin_borrador", "No hay ningún borrador abierto.")


@router.patch("/draft")
def cambiar_borrador(p: CambioBorrador, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u = store.get_user(uid)
        d = u.get("draft")
        if not d:
            raise _sin_borrador()
        its = d.setdefault("partidas", [])
        for i in [x for x in (p.editar, p.borrar, *(p.precios or {})) if x is not None]:
            if not 0 <= i < len(its):
                raise _error(409, "linea", "Ese trabajo ya no está en la lista.")
        if p.tipo in ("presupuesto", "factura") and not d.get("_sustituye"):
            d["tipo"] = p.tipo
        if p.cliente is not None:
            cli = d.setdefault("cliente", {})
            antes = documentos._clave(cli.get("nombre"))
            for k in ("nombre", "direccion", "nif", "telefono"):
                if k in p.cliente:
                    v = p.cliente[k].strip()[:200]
                    cli[k] = (re.sub(r"[\s.-]", "", v).upper() if k == "nif" else v) or None
            if documentos._clave(cli.get("nombre")) != antes:
                d["_cliente_conocido"] = documentos.completar_cliente(u, cli)
            d.pop("_dir_original", None)
        if p.iva is not None:
            d["iva"] = p.iva
        if p.notas is not None:
            d["notas"] = p.notas.strip() or None
        if p.fecha is not None:
            try:
                d["fecha"] = date.fromisoformat(p.fecha).isoformat()
            except ValueError as e:
                raise _error(400, "fecha", "Esa fecha no es válida.") from e
        for k in ("descuento", "anticipo"):
            c: Condicion | None = getattr(p, k)
            if c:
                if c.tipo == "pct" and c.valor > 100:
                    raise _error(400, k, "Un porcentaje no puede pasar de 100.")
                d[k] = {"tipo": c.tipo, "valor": c.valor} if c.tipo in ("pct", "eur") and c.valor > 0 else None
        if p.editar is not None and p.linea:
            _linea(u, its[p.editar], p.linea)
        elif p.linea:
            if not (p.linea.concepto or "").strip():
                raise _error(400, "linea", "Escribe qué trabajo es.")
            it: dict[str, Any] = {"concepto": "", "cantidad": 1.0, "unidad": "ud", "precio_unitario": None, "total": None}
            _linea(u, it, p.linea)
            its.append(it)
        for i, v in (p.precios or {}).items():
            _linea(u, its[i], Linea(precio_unitario=v))
        if p.borrar is not None:
            its.pop(p.borrar)
        if p.saltar:
            d["_skip"] = sorted({*d.get("_skip", []), *(x for x in p.saltar if x in ("cliente.nif", "cliente.direccion"))})
        engine._set_draft(u, d, d.get("tipo", "presupuesto"), keep=d)
        store.save_user(u)
    return _estado(u)


@router.post("/draft/confirm")
def confirmar(uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u = store.get_user(uid)
        if not u.get("draft"):
            raise _sin_borrador()
        falt = engine._missing(u)
        if falt:
            raise _error(409, "faltan_datos", engine._t(u, "Aún falta algún dato (está marcado en naranja).",
                                                        "Encara falta alguna dada (està marcada en taronja)."), faltan=falt)
        try:
            d = documentos.emitir(u)
        except documentos.Error as e:
            raise _falla(u, e, 402 if e.codigo == "plan_caducado" else 409) from e
        store.save_user(u)
    return {"doc": _doc(uid, d), "state": _estado(u)}


def _cambiar(uid: str, fn) -> dict:
    """Lee el usuario, aplica fn y lo guarda, sin que otra petición suya se cruce."""
    with store.user_lock(uid):
        u = store.get_user(uid)
        fn(u)
        store.save_user(u)
    return _estado(u)


@router.post("/draft/cancel")
def descartar(uid: str = Depends(usuario)):
    def fn(u):
        for k in ("draft", "ask", "ask_groups"):
            u.pop(k, None)
        u["state"] = "IDLE"
    return _cambiar(uid, fn)


@router.post("/draft/park")
def aparcar(uid: str = Depends(usuario)):
    return _cambiar(uid, documentos.aparcar)


@router.post("/borradores/{bid}/abrir")
def abrir_borrador(bid: str, uid: str = Depends(usuario)):
    def fn(u):
        if not documentos.abrir_borrador(u, bid):
            raise _error(404, "sin_borrador", "Ese borrador ya no existe.")
    return _cambiar(uid, fn)


@router.delete("/borradores/{bid}")
def borrar_borrador(bid: str, uid: str = Depends(usuario)):
    return _cambiar(uid, lambda u: u.update(aparcados=[x for x in u.get("aparcados", []) if x["id"] != bid]))


# ---------------------------------------------------------------- documentos


def _get(uid: str, doc_id: int) -> dict:
    d = store.get_doc(uid, doc_id)
    if not d:
        raise _error(404, "documento", "No encuentro ese documento.")
    return d


@router.get("/docs")
def lista(uid: str = Depends(usuario), tipo: str | None = None, q: str = "", estado: str = "", todos: bool = False):
    docs = store.list_docs(uid, TODOS, tipo if tipo in ("presupuesto", "factura") else None)
    if not todos:
        docs = [d for d in docs if documentos.visible(d)]
    if estado:
        docs = [d for d in docs if documentos.estado(d) in estado.split(",")]
    n = nlu.fold(q.strip())
    if n:
        docs = [d for d in docs if n in nlu.fold(" ".join([
            d.get("numero", ""), *(str(v) for v in (d.get("cliente") or {}).values() if v),
            *(it.get("concepto") or "" for it in d.get("partidas", []))]))]
    return {"docs": [_doc(uid, d) for d in docs[:300]]}


@router.get("/docs/{doc_id}")
def detalle(doc_id: int, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        d = _get(uid, doc_id)
        if d.pop("aviso", None):  # ya ha visto que el cliente contestó
            store.update_doc(uid, d)
    return {"doc": _doc(uid, d)}


class Estado(BaseModel):
    estado: str


@router.post("/docs/{doc_id}/estado")
def cambiar_estado(doc_id: int, p: Estado, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u, d = store.get_user(uid), _get(uid, doc_id)
        try:
            d = documentos.cambiar_estado(uid, d, p.estado)
        except documentos.Error as e:
            raise _falla(u, e) from e
    return {"doc": _doc(uid, d), "state": _estado(u)}


class Anticipo(BaseModel):
    cobrado: bool


@router.post("/docs/{doc_id}/anticipo")
def anticipo(doc_id: int, p: Anticipo, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u, d = store.get_user(uid), _get(uid, doc_id)
        try:
            d = documentos.cobrar_anticipo(uid, d, p.cobrado)
        except documentos.Error as e:
            raise _falla(u, e) from e
    return {"doc": _doc(uid, d), "state": _estado(u)}


@router.post("/docs/{doc_id}/recordado")
def recordado(doc_id: int, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        d = _get(uid, doc_id)
        d["recordado_en"] = time.time()
        store.update_doc(uid, d)
    return {"doc": _doc(uid, d), "state": _estado(store.get_user(uid))}


class Abrir(BaseModel):
    modo: str  # factura | corregir | duplicar
    forzar: bool = False
    motivo: str = Field("", max_length=200)


@router.post("/docs/{doc_id}/abrir")
def abrir_como(doc_id: int, p: Abrir, uid: str = Depends(usuario)):
    """Prepara un borrador a partir de un documento (sin tocar el original). El que hubiera abierto se aparca."""
    with store.user_lock(uid):
        u, doc = store.get_user(uid), _get(uid, doc_id)
        if p.modo not in ("factura", "corregir", "duplicar") or (p.modo == "factura" and doc["tipo"] != "presupuesto"):
            raise _error(400, "modo", "Acción no válida.")
        if p.modo in ("corregir", "factura") and not documentos.activo(doc):
            v = doc.get("sustituido_por")
            raise _falla(u, documentos.Error("ya_corregido", f"Este ya se corrigió: ahora vale {v}.",
                                             f"Este ja es va corregir: ara val {v}."))
        if p.modo == "corregir" and doc["tipo"] == "presupuesto" and documentos.estado(doc) == "facturado":
            fac = doc.get("factura")
            raise _falla(u, documentos.Error(
                "ya_facturado",
                f"{doc['numero']} ya está facturado en {fac}. Corrige la factura o duplica el presupuesto.",
                f"{doc['numero']} ja està facturat en {fac}. Corregix la factura o duplica el pressupost.",
            ))
        ya = documentos.factura_de(uid, doc) if p.modo == "factura" and not p.forzar else None
        if ya:
            imp = nlu.money(ya["total"])
            raise _falla(u, documentos.Error(
                "ya_facturado", f"{doc['numero']} ya está facturado en {ya['numero']} ({imp}).",
                f"{doc['numero']} ja està facturat en {ya['numero']} ({imp}).", factura_id=ya["id"]))
        documentos.aparcar(u)
        d = documentos.borrador_desde(doc, p.modo)
        if p.motivo.strip():
            d["_motivo"] = p.motivo.strip()
        engine._set_draft(u, d, d["tipo"], keep=d)
        store.save_user(u)
    return _estado(u)


@router.post("/docs/{doc_id}/fotos")
def subir_foto(doc_id: int, p: Imagen, uid: str = Depends(usuario)):
    datos = _b64(p.image_base64, MAX_IMAGEN, "Foto")
    with store.user_lock(uid):
        u, d = store.get_user(uid), _get(uid, doc_id)
        if len(d.get("fotos", [])) >= MAX_FOTOS:
            raise _falla(u, documentos.Error("fotos", f"Caben {MAX_FOTOS} fotos como mucho.",
                                             f"Caben {MAX_FOTOS} fotos com a màxim."))
        try:
            jpg, mime = documentos.imagen(datos)
        except documentos.Error as e:
            raise _falla(u, e, 400) from e
        d["fotos"] = [*d.get("fotos", []), store.save_fichero(uid, jpg, mime)]
        store.update_doc(uid, d)
    return {"doc": _doc(uid, d)}


@router.delete("/docs/{doc_id}/fotos/{fid}")
def quitar_foto(doc_id: int, fid: str, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        d = _get(uid, doc_id)
        if fid in d.get("fotos", []):
            d["fotos"] = [x for x in d["fotos"] if x != fid]
            store.update_doc(uid, d)
            if not any(fid in x.get("fotos", []) for x in store.list_docs(uid, TODOS)):  # la versión anterior puede compartirla
                store.del_fichero(uid, fid)
    return {"doc": _doc(uid, d)}


# ---------------------------------------------------------------- ficheros firmados


def _firma(request: Request, e: int = 0, s: str = "") -> None:
    if not seguridad.firma_ok(request.url.path, e, s):
        raise HTTPException(403, "Este enlace ha caducado. Vuelve a abrirlo desde la app.")


@router.get("/docs/{doc_id}/pdf/{uid}", dependencies=[Depends(_firma)])
def ver_pdf(doc_id: int, uid: str):
    f = docs_gen.make_pdf(store.get_user(uid), _get(uid, doc_id))
    return FileResponse(f, filename=f.name, media_type="application/pdf", content_disposition_type="inline")


@router.get("/docs/{doc_id}/xlsx/{uid}", dependencies=[Depends(_firma)])
def ver_xlsx(doc_id: int, uid: str):
    f = docs_gen.make_xlsx(store.get_user(uid), _get(uid, doc_id))
    return FileResponse(f, filename=f.name, media_type=XLSX)


@router.get("/ficheros/{uid}/{fid}", dependencies=[Depends(_firma)])
def ver_fichero(uid: str, fid: str):
    f = store.get_fichero(uid, fid)
    if not f:
        raise HTTPException(404)
    return Response(f[0], media_type=f[1], headers={"Cache-Control": "private, max-age=86400"})


# ---------------------------------------------------------------- precios, clientes y gestoría


class Precio(BaseModel):
    key: str | None = None
    nombre: str = Field(min_length=1, max_length=120)
    unidad: str = "m2"
    precio: float = Field(gt=0, le=100_000)


@router.put("/prices")
def guardar_precio(p: Precio, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u = store.get_user(uid)
        nueva = nlu.concept_key(p.nombre)
        if not nueva or p.unidad not in UNIDADES:
            raise _error(400, "precio", "Escribe el nombre del trabajo.")
        t, n = u.setdefault("tarifas", {}), u.setdefault("tarifas_nombres", {})
        if p.key and p.key != nueva and p.key in t:  # le ha cambiado el nombre: el viejo no debe seguir proponiéndose
            viejo_n = n.get(p.key, {}).get("n")
            for k in [p.key, *[k for k, v in n.items() if viejo_n and v.get("n") == viejo_n]]:
                t.pop(k, None)
                n.pop(k, None)
        etiqueta = {"n": p.nombre.strip(), "u": p.unidad}
        t[nueva], n[nueva] = p.precio, etiqueta
        cat = nlu._match_partida(nlu.normalize(p.nombre))
        if cat and (cat["id"] in t or not p.key):
            t[cat["id"]], n[cat["id"]] = p.precio, etiqueta
        store.save_user(u)
    return {"prices": _precios(u)}


@router.delete("/prices")
def borrar_precio(key: str, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u = store.get_user(uid)
        t, n = u.get("tarifas", {}), u.get("tarifas_nombres", {})
        nombre = n.get(key, {}).get("n")
        # el mismo trabajo se guarda por nombre y por clase interna: se olvidan los dos
        for k in [key, *[k for k, v in n.items() if nombre and v["n"] == nombre]]:
            t.pop(k, None)
            n.pop(k, None)
        store.save_user(u)
    return {"prices": _precios(u)}


@router.get("/clientes")
def lista_clientes(uid: str = Depends(usuario)):
    return {"clientes": documentos.clientes(store.get_user(uid), store.list_docs(uid, TODOS))}


@router.get("/clientes/docs")
def docs_cliente(id: str, uid: str = Depends(usuario)):
    u = store.get_user(uid)
    return {"docs": [_doc(uid, d) for d in store.list_docs(uid, TODOS)
                     if documentos.clave_cliente(u, (d.get("cliente") or {}).get("nombre")) == id and documentos.visible(d)]}


class Cliente(BaseModel):
    id: str | None = None
    nombre: str = Field(min_length=1, max_length=120)
    direccion: str = Field("", max_length=200)
    nif: str = Field("", max_length=20)
    telefono: str = Field("", max_length=30)

    def datos(self) -> dict:
        return {"nombre": self.nombre.strip(), "direccion": self.direccion.strip() or None,
                "telefono": self.telefono.strip() or None, "nif": re.sub(r"[\s.-]", "", self.nif).upper() or None}


@router.put("/clientes")
def guardar_cliente(p: Cliente, uid: str = Depends(usuario)):
    with store.user_lock(uid):
        u, k = store.get_user(uid), documentos._clave(p.nombre)
        if not k:
            raise _error(400, "cliente", "Escribe el nombre del cliente.")
        cs = u.setdefault("clientes", {})
        alias = list(cs.get(k, {}).get("alias", []))
        if p.id and p.id != k:
            viejo = cs.pop(p.id, None) or {}
            for a in (p.id, *viejo.get("alias", ())):
                if a and a != k and a not in alias:
                    alias.append(a)
        for otro_k, otro in cs.items():
            if otro_k != k and k in otro.get("alias", ()):
                otro["alias"] = [a for a in otro["alias"] if a != k]
        datos = p.datos()
        if alias:
            datos["alias"] = alias
        cs[k] = datos
        store.save_user(u)
    return {"clientes": documentos.clientes(u, store.list_docs(uid, TODOS))}


@router.post("/clientes/presupuesto")
def presupuesto_para(p: Cliente, uid: str = Depends(usuario)):
    """Abre un borrador vacío para un cliente que ya tiene."""
    def fn(u):
        documentos.aparcar(u)
        u["draft"] = nlu.finalize({"tipo": "presupuesto", "cliente": p.datos(), "partidas": []}, u.get("tarifas", {}),
                                  u.get("iva_defecto", 21.0))
        u["state"] = "DRAFT"
    return _cambiar(uid, fn)


@router.get("/resumen")
def resumen(uid: str = Depends(usuario), anio: int = 0, trimestre: int = 0):
    hoy = date.today()
    anio, trimestre = anio or hoy.year, trimestre or (hoy.month - 1) // 3 + 1
    if not (2000 < anio < 2100 and 1 <= trimestre <= 4):
        raise _error(400, "fecha", "Trimestre no válido.")
    res = documentos.resumen_trimestre(store.list_docs(uid, TODOS), anio, trimestre)
    return {**res, "xlsx_url": seguridad.firmar(f"/api/mobile/resumen/{anio}/{trimestre}/{uid}")}


@router.get("/resumen/{anio}/{trimestre}/{uid}", dependencies=[Depends(_firma)])
def resumen_xlsx(anio: int, trimestre: int, uid: str):
    res = documentos.resumen_trimestre(store.list_docs(uid, TODOS), anio, trimestre)
    f = docs_gen.make_resumen_xlsx(store.get_user(uid), res)
    return FileResponse(f, filename=f.name, media_type=XLSX)


@router.post("/pago")
def enlace_pago(uid: str = Depends(usuario)):
    if config.PAYMENT_LINK:
        return {"url": f"{config.PAYMENT_LINK}?client_reference_id={uid}"}
    if not config.PAGO_SIMULADO:
        raise _error(503, "pago", "El pago aún no está disponible.")
    return {"url": seguridad.firmar(f"/pago/{uid}", 1)}
