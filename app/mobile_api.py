"""API JSON estructurada para la app móvil React Native (Expo).

Reutiliza al 100 % el motor conversacional (engine), NLU, STT, store y docs_gen
existentes, añadiendo edición táctil de borradores, métricas del mes y gestión
directa de documentos, tarifas y perfil.
"""
from __future__ import annotations

import base64
import shutil
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from . import config, docs_gen, engine, lugares, nlu, store
from .config import FILES

router = APIRouter(prefix="/api/mobile", tags=["mobile"])


def _muid(uid: str) -> str:
    clean = "".join(c for c in uid if c.isalnum() or c in "_-")[:64]
    if len(clean) < 3:
        raise HTTPException(400, "uid inválido")
    return "app_" + clean


def _file_url(u_id: str, path: Path) -> str:
    return f"/files/{u_id}/{path.name}"


def _serialize_prices(u: dict) -> list[dict[str, Any]]:
    t = u.get("tarifas", {})
    names = u.get("tarifas_nombres", {})
    cat = {p["id"]: p for p in nlu.vocab()["partidas"]}
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for k, v in t.items():
        if k.startswith("c:"):
            nm = names.get(k, {"n": k[2:].capitalize(), "u": "m2"})
            fold = nlu.fold(nm["n"])
            if fold not in seen:
                seen.add(fold)
                items.append({
                    "key": k,
                    "nombre": nm["n"],
                    "unidad": nm.get("u", "m2"),
                    "unidad_label": nlu.UNIT_LABEL.get(nm.get("u", "m2"), nm.get("u", "m2")),
                    "precio": v,
                })
    named_pids = {
        (nlu._match_partida(nlu.normalize(names[k]["n"])) or {}).get("id")
        for k in t if k.startswith("c:") and k in names
    }
    for k, v in t.items():
        if k in cat and k not in named_pids:
            nombre = "Pintura general" if cat[k].get("generica") else cat[k]["nombre"]
            items.append({
                "key": k,
                "nombre": nombre,
                "unidad": cat[k]["unidad"],
                "unidad_label": nlu.UNIT_LABEL.get(cat[k]["unidad"], cat[k]["unidad"]),
                "precio": v,
            })
    return items


def _serialize_doc(u_id: str, doc: dict) -> dict[str, Any]:
    return {
        "id": doc.get("id"),
        "tipo": doc.get("tipo", "presupuesto"),
        "numero": doc.get("numero", ""),
        "fecha": doc.get("fecha", ""),
        "origen": doc.get("origen"),
        "cliente": doc.get("cliente", {}),
        "partidas": doc.get("partidas", []),
        "base": doc.get("base", 0),
        "iva": doc.get("iva", 21),
        "cuota_iva": doc.get("cuota_iva", 0),
        "retencion": doc.get("retencion", 0),
        "cuota_retencion": doc.get("cuota_retencion", 0),
        "total": doc.get("total", 0),
        "notas": doc.get("notas", ""),
        "pdf_url": f"/api/mobile/docs/{doc['id']}/pdf?uid={u_id.removeprefix('app_')}" if doc.get("id") else None,
        "xlsx_url": f"/api/mobile/docs/{doc['id']}/xlsx?uid={u_id.removeprefix('app_')}" if doc.get("id") else None,
    }


def _serialize_draft(draft: dict | None) -> dict[str, Any] | None:
    if not draft:
        return None
    partidas = []
    for i, it in enumerate(draft.get("partidas", [])):
        partidas.append({
            "index": i,
            "concepto": it.get("concepto", ""),
            "estancia": nlu.estancia_extra(it) or "",
            "cantidad": it.get("cantidad"),
            "unidad": it.get("unidad", "m2"),
            "unidad_label": nlu.UNIT_LABEL.get(it.get("unidad", "m2"), it.get("unidad", "m2")),
            "precio_unitario": it.get("precio_unitario"),
            "importe": it.get("importe"),
            "precio_guardado": bool(it.get("_precio_guardado")),
            "falta_cantidad": bool(it.get("_falta_cantidad")),
        })
    return {
        "tipo": draft.get("tipo", "presupuesto"),
        "origen": draft.get("origen"),
        "cliente": draft.get("cliente", {}),
        "dir_original": draft.get("_dir_original"),
        "partidas": partidas,
        "base": draft.get("base", 0),
        "iva": draft.get("iva", 21),
        "cuota_iva": draft.get("cuota_iva", 0),
        "retencion": draft.get("retencion", 0),
        "cuota_retencion": draft.get("cuota_retencion", 0),
        "total": draft.get("total", 0),
        "notas": draft.get("notas", ""),
    }


def _monthly_stats(docs: list[dict]) -> dict[str, Any]:
    today = date.today()
    ym = f"{today.year}-{today.month:02d}"
    month_docs = [d for d in docs if str(d.get("fecha", "")).startswith(ym)]
    total_presupuestos = sum(float(d.get("total") or 0) for d in month_docs if d.get("tipo") == "presupuesto")
    total_facturas = sum(float(d.get("total") or 0) for d in month_docs if d.get("tipo") == "factura")
    count_presupuestos = sum(1 for d in month_docs if d.get("tipo") == "presupuesto")
    count_facturas = sum(1 for d in month_docs if d.get("tipo") == "factura")

    # Serie de los últimos 7 días (L..D) para la gráfica del dashboard
    day_labels = ["L", "M", "X", "J", "V", "S", "D"]
    by_day = [0.0] * 7
    for d in docs:
        try:
            dt = datetime.strptime(d.get("fecha", ""), "%Y-%m-%d").date()
            delta = (today - dt).days
            if 0 <= delta < 7:
                by_day[dt.weekday()] += float(d.get("total") or 0)
        except ValueError:
            pass
    series = [{"label": day_labels[i], "value": round(by_day[i], 2), "is_today": i == today.weekday()} for i in range(7)]

    return {
        "month_total": round(total_presupuestos + total_facturas, 2),
        "presupuestos_total": round(total_presupuestos, 2),
        "facturas_total": round(total_facturas, 2),
        "presupuestos_count": count_presupuestos,
        "facturas_count": count_facturas,
        "total_docs": len(docs),
        "series": series,
    }


def _state_payload(u: dict) -> dict[str, Any]:
    u_id = u["id"]
    docs = store.list_docs(u_id, 50)
    neg = dict(u.get("negocio") or {})
    if neg.get("logo"):
        lp = Path(neg["logo"])
        neg["logo_url"] = _file_url(u_id, lp) if lp.exists() else None
    else:
        neg["logo_url"] = None

    plan = u.get("plan") or {}
    return {
        "uid": u_id.removeprefix("app_"),
        "state": u.get("state", "NEW"),
        "onboarded": bool(u.get("negocio", {}).get("nombre")) and not str(u.get("state", "")).startswith("ONB_") and u.get("state") != "NEW",
        "negocio": neg,
        "doc_lang": u.get("doc_lang", "es"),
        "iva_defecto": u.get("iva_defecto", 21.0),
        "modulos": bool(u.get("modulos")),
        "provincias": u.get("provincias") or ([u["provincia"]] if u.get("provincia") else []),
        "plan": {
            "status": plan.get("status", "trial"),
            "hasta": plan.get("hasta"),
            "price_eur": config.PRICE_EUR_MONTH,
        },
        "ask": u.get("ask"),
        "draft": _serialize_draft(u.get("draft")),
        "stats": _monthly_stats(docs),
        "recent_docs": [_serialize_doc(u_id, d) for d in docs[:10]],
        "prices": _serialize_prices(u),
    }


def _format_messages(u_id: str, msgs: list[dict]) -> list[dict]:
    out = []
    for m in msgs:
        if m["type"] == "document":
            m = {**m, "url": _file_url(u_id, Path(m["path"]))}
            m.pop("path", None)
        out.append(m)
    return out


# ---------------------------------------------------------------- Endpoints


@router.get("/state")
def get_state(uid: str):
    u = store.get_user(_muid(uid))
    return _state_payload(u)


class OnboardingPayload(BaseModel):
    uid: str
    demo: bool = False
    nombre: str = ""
    nif: str = ""
    direccion: str = ""
    telefono: str = ""
    email: str = ""
    iban: str = ""
    doc_lang: str = "es"
    provincias: list[str] | None = None


@router.post("/onboarding")
def onboarding(payload: OnboardingPayload):
    u = store.get_user(_muid(payload.uid))
    neg = u.setdefault("negocio", {})
    if payload.demo:
        neg.update(
            nombre="Pinturas y Decoración Paco",
            nif="12345678Z",
            direccion="C/ Real 10, 46800 Xàtiva (València)",
            telefono="600 000 000",
            email="pinturaspaco@ejemplo.es",
            iban="ES00 0000 0000 0000 0000 0000",
        )
    else:
        if not payload.nombre.strip():
            raise HTTPException(400, "El nombre del negocio es obligatorio")
        neg["nombre"] = payload.nombre.strip()
        if payload.nif.strip():
            neg["nif"] = payload.nif.strip().upper()
        if payload.direccion.strip():
            neg["direccion"] = lugares.fix_address(payload.direccion.strip(), lugares.provincia(payload.direccion))
        if payload.telefono.strip():
            neg["telefono"] = payload.telefono.strip()
        if payload.email.strip():
            neg["email"] = payload.email.strip()
        if payload.iban.strip():
            neg["iban"] = payload.iban.strip()

    u["doc_lang"] = "ca" if payload.doc_lang == "ca" else "es"
    if payload.provincias is not None:
        u["provincias"] = [p for p in payload.provincias if p in lugares.PROVINCIAS]
    u["state"] = "IDLE"
    u.setdefault("plan", {"status": "trial", "hasta": time.time() + config.TRIAL_DAYS * 86400})
    u.setdefault("iva_defecto", 21.0)
    engine._learn_home(u)
    store.save_user(u)
    return _state_payload(u)


@router.post("/dictate")
async def dictate(
    uid: str = Form(...),
    text: str = Form(""),
    button_id: str = Form(""),
    button_title: str = Form(""),
    file: UploadFile | None = File(None),
):
    u_id = _muid(uid)
    u = store.get_user(u_id)
    if u.get("state") == "NEW":
        # Auto-inicializar con demo si entra directo a dictar sin onboarding
        u.setdefault("negocio", {}).setdefault("nombre", "Mi negocio de pintura")
        u["state"] = "IDLE"
        u.setdefault("plan", {"status": "trial", "hasta": time.time() + config.TRIAL_DAYS * 86400})
        u.setdefault("iva_defecto", 21.0)
        store.save_user(u)

    if file is not None:
        d = FILES / u_id
        d.mkdir(parents=True, exist_ok=True)
        ext = Path(file.filename or "").suffix.lower()[:6] or ".m4a"
        path = d / f"in_{uuid.uuid4().hex[:8]}{ext}"
        with path.open("wb") as fh:
            shutil.copyfileobj(file.file, fh)
        msg: dict[str, Any] = {"type": "audio", "path": str(path)}
    elif button_id:
        msg = {"type": "button", "id": button_id, "title": button_title}
    else:
        if not text.strip():
            raise HTTPException(400, "Envía un audio o un texto")
        msg = {"type": "text", "text": text.strip()}

    raw_msgs = await run_in_threadpool(engine.handle, u_id, msg)
    u_after = store.get_user(u_id)
    formatted = _format_messages(u_id, raw_msgs)

    transcript = None
    for m in formatted:
        if m.get("type") == "text" and m.get("text", "").startswith("🎙️ He entendido: «"):
            t = m["text"]
            transcript = t[len("🎙️ He entendido: «"):-1] if t.endswith("»") else t

    return {
        "transcript": transcript,
        "messages": formatted,
        "state": _state_payload(u_after),
    }


class DraftItemPatch(BaseModel):
    concepto: str | None = None
    cantidad: float | None = None
    unidad: str | None = None
    precio_unitario: float | None = None


class DraftPatchPayload(BaseModel):
    uid: str
    tipo: str | None = None
    cliente_nombre: str | None = None
    cliente_direccion: str | None = None
    cliente_nif: str | None = None
    iva: float | None = None
    notas: str | None = None
    update_item_index: int | None = None
    update_item: DraftItemPatch | None = None
    delete_item_index: int | None = None
    add_item: DraftItemPatch | None = None


@router.patch("/draft")
def patch_draft(payload: DraftPatchPayload):
    u_id = _muid(payload.uid)
    u = store.get_user(u_id)
    d = u.get("draft")
    if not d:
        raise HTTPException(404, "No hay borrador activo")

    if payload.tipo in ("presupuesto", "factura"):
        d["tipo"] = payload.tipo
    cli = d.setdefault("cliente", {})
    if payload.cliente_nombre is not None:
        cli["nombre"] = payload.cliente_nombre.strip()
    if payload.cliente_direccion is not None:
        cli["direccion"] = payload.cliente_direccion.strip()
    if payload.cliente_nif is not None:
        cli["nif"] = payload.cliente_nif.strip().upper()
    if payload.iva is not None:
        d["iva"] = float(payload.iva)
    if payload.notas is not None:
        d["notas"] = payload.notas.strip()

    partidas = d.setdefault("partidas", [])
    if payload.update_item_index is not None and payload.update_item is not None:
        idx = payload.update_item_index
        if not (0 <= idx < len(partidas)):
            raise HTTPException(400, "Índice de partida inválido")
        it = partidas[idx]
        if payload.update_item.concepto is not None:
            it["concepto"] = payload.update_item.concepto.strip()
        if payload.update_item.cantidad is not None:
            it["cantidad"] = float(payload.update_item.cantidad)
            it.pop("_falta_cantidad", None)
        if payload.update_item.unidad is not None:
            it["unidad"] = payload.update_item.unidad
        if payload.update_item.precio_unitario is not None:
            it["precio_unitario"] = float(payload.update_item.precio_unitario)
            it["total"] = None
            engine._learn_price(u, it, it["precio_unitario"])

    if payload.delete_item_index is not None:
        idx = payload.delete_item_index
        if 0 <= idx < len(partidas):
            partidas.pop(idx)

    if payload.add_item is not None:
        new_it: dict[str, Any] = {
            "concepto": (payload.add_item.concepto or "Nuevo trabajo").strip(),
            "cantidad": float(payload.add_item.cantidad or 1),
            "unidad": payload.add_item.unidad or "m2",
            "precio_unitario": float(payload.add_item.precio_unitario or 0),
            "total": None,
        }
        partidas.append(new_it)
        if new_it["precio_unitario"] > 0:
            engine._learn_price(u, new_it, new_it["precio_unitario"])

    u["draft"] = nlu.finalize(d, u.get("tarifas", {}), u.get("iva_defecto", 21.0))
    if not engine._missing(u):
        u["state"] = "DRAFT"
        u.pop("ask", None)
    store.save_user(u)
    return _state_payload(u)


class UidOnly(BaseModel):
    uid: str


@router.post("/draft/confirm")
def confirm_draft(payload: UidOnly):
    u_id = _muid(payload.uid)
    u = store.get_user(u_id)
    if not u.get("draft"):
        raise HTTPException(404, "No hay borrador activo")
    u["state"] = "DRAFT"
    store.save_user(u)
    raw_msgs = engine.handle(u_id, {"type": "button", "id": "confirm", "title": "Confirmar"})
    u_after = store.get_user(u_id)
    docs = store.list_docs(u_id, 1)
    return {
        "messages": _format_messages(u_id, raw_msgs),
        "doc": _serialize_doc(u_id, docs[0]) if docs else None,
        "state": _state_payload(u_after),
    }


@router.post("/draft/cancel")
def cancel_draft(payload: UidOnly):
    u_id = _muid(payload.uid)
    u = store.get_user(u_id)
    u.pop("draft", None)
    u.pop("ask", None)
    u.pop("ask_groups", None)
    u["state"] = "IDLE"
    store.save_user(u)
    return _state_payload(u)


@router.get("/docs")
def list_documents(uid: str, tipo: str | None = None, q: str = ""):
    u_id = _muid(uid)
    docs = store.list_docs(u_id, 100, tipo if tipo in ("presupuesto", "factura") else None)
    if q.strip():
        needle = nlu.fold(q.strip())
        docs = [
            d for d in docs
            if needle in nlu.fold(d.get("numero", ""))
            or needle in nlu.fold((d.get("cliente") or {}).get("nombre", ""))
            or needle in nlu.fold((d.get("cliente") or {}).get("direccion", ""))
        ]
    return {"docs": [_serialize_doc(u_id, d) for d in docs]}


@router.get("/docs/{doc_id}/pdf")
def get_doc_pdf(doc_id: int, uid: str):
    from fastapi.responses import FileResponse

    u_id = _muid(uid)
    u = store.get_user(u_id)
    doc = store.get_doc(u_id, doc_id)
    if not doc:
        raise HTTPException(404, "Documento no encontrado")
    pdf = docs_gen.make_pdf(u, doc)
    return FileResponse(pdf, filename=pdf.name, media_type="application/pdf")


@router.get("/docs/{doc_id}/xlsx")
def get_doc_xlsx(doc_id: int, uid: str):
    from fastapi.responses import FileResponse

    u_id = _muid(uid)
    u = store.get_user(u_id)
    doc = store.get_doc(u_id, doc_id)
    if not doc:
        raise HTTPException(404, "Documento no encontrado")
    xlsx = docs_gen.make_xlsx(u, doc)
    return FileResponse(
        xlsx,
        filename=xlsx.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.post("/docs/{doc_id}/to-invoice")
def doc_to_invoice(doc_id: int, payload: UidOnly):
    u_id = _muid(payload.uid)
    raw_msgs = engine.handle(u_id, {"type": "button", "id": f"to_invoice:{doc_id}", "title": "Pasar a factura"})
    u_after = store.get_user(u_id)
    return {
        "messages": _format_messages(u_id, raw_msgs),
        "state": _state_payload(u_after),
    }


class PriceUpdatePayload(BaseModel):
    uid: str
    key: str | None = None
    nombre: str
    unidad: str = "m2"
    precio: float


@router.put("/prices")
def upsert_price(payload: PriceUpdatePayload):
    u_id = _muid(payload.uid)
    u = store.get_user(u_id)
    key = payload.key or nlu.concept_key(payload.nombre)
    if not key:
        raise HTTPException(400, "Nombre de concepto inválido")
    u.setdefault("tarifas", {})[key] = float(payload.precio)
    u.setdefault("tarifas_nombres", {})[key] = {"n": payload.nombre.strip(), "u": payload.unidad}
    store.save_user(u)
    return {"prices": _serialize_prices(u)}


class ProfileUpdatePayload(BaseModel):
    uid: str
    nombre: str | None = None
    nif: str | None = None
    direccion: str | None = None
    telefono: str | None = None
    email: str | None = None
    iban: str | None = None
    doc_lang: str | None = None
    iva_defecto: float | None = None
    modulos: bool | None = None
    provincias: list[str] | None = None


@router.put("/profile")
def update_profile(payload: ProfileUpdatePayload):
    u_id = _muid(payload.uid)
    u = store.get_user(u_id)
    neg = u.setdefault("negocio", {})
    for field in ("nombre", "nif", "direccion", "telefono", "email", "iban"):
        val = getattr(payload, field)
        if val is not None:
            neg[field] = val.strip().upper() if field == "nif" else val.strip()
    if payload.doc_lang in ("es", "ca"):
        u["doc_lang"] = payload.doc_lang
    if payload.iva_defecto is not None:
        u["iva_defecto"] = float(payload.iva_defecto)
    if payload.modulos is not None:
        u["modulos"] = bool(payload.modulos)
    if payload.provincias is not None:
        u["provincias"] = [p for p in payload.provincias if p in lugares.PROVINCIAS]
    engine._learn_home(u)
    store.save_user(u)
    return _state_payload(u)


@router.post("/logo")
async def upload_logo(uid: str = Form(...), file: UploadFile = File(...)):
    u_id = _muid(uid)
    d = FILES / u_id
    d.mkdir(parents=True, exist_ok=True)
    ext = Path(file.filename or "").suffix.lower()[:6] or ".png"
    path = d / f"logo_{uuid.uuid4().hex[:8]}{ext}"
    with path.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    u = store.get_user(u_id)
    u.setdefault("negocio", {})["logo"] = str(path)
    store.save_user(u)
    return _state_payload(u)


class Base64AudioPayload(BaseModel):
    uid: str
    audio_base64: str
    ext: str = ".m4a"


@router.post("/dictate-audio")
async def dictate_audio_b64(payload: Base64AudioPayload):
    u_id = _muid(payload.uid)
    u = store.get_user(u_id)
    if u.get("state") == "NEW":
        u.setdefault("negocio", {}).setdefault("nombre", "Mi negocio de pintura")
        u["state"] = "IDLE"
        u.setdefault("plan", {"status": "trial", "hasta": time.time() + config.TRIAL_DAYS * 86400})
        u.setdefault("iva_defecto", 21.0)
        store.save_user(u)

    d = FILES / u_id
    d.mkdir(parents=True, exist_ok=True)
    ext = payload.ext if payload.ext.startswith(".") else f".{payload.ext}"
    ext = ext.lower()[:6] or ".m4a"
    path = d / f"in_{uuid.uuid4().hex[:8]}{ext}"
    try:
        raw = base64.b64decode(payload.audio_base64)
    except Exception:
        raise HTTPException(400, "Audio base64 inválido")
    path.write_bytes(raw)

    raw_msgs = await run_in_threadpool(engine.handle, u_id, {"type": "audio", "path": str(path)})
    u_after = store.get_user(u_id)
    formatted = _format_messages(u_id, raw_msgs)
    transcript = None
    for m in formatted:
        if m.get("type") == "text" and m.get("text", "").startswith("🎙️ He entendido: «"):
            t = m["text"]
            transcript = t[len("🎙️ He entendido: «"):-1] if t.endswith("»") else t
    return {
        "transcript": transcript,
        "messages": formatted,
        "state": _state_payload(u_after),
    }


class Base64LogoPayload(BaseModel):
    uid: str
    image_base64: str
    ext: str = ".png"


MAX_LOGO_BYTES = 2 * 1024 * 1024  # 2 MB


@router.post("/logo-b64")
def upload_logo_b64(payload: Base64LogoPayload):
    u_id = _muid(payload.uid)
    d = FILES / u_id
    d.mkdir(parents=True, exist_ok=True)
    ext = payload.ext if payload.ext.startswith(".") else f".{payload.ext}"
    ext = ext.lower()[:6] or ".png"
    try:
        raw = base64.b64decode(payload.image_base64)
    except Exception:
        raise HTTPException(400, "Imagen base64 inválida")
    if len(raw) > MAX_LOGO_BYTES:
        raise HTTPException(413, "El logo supera el tamaño máximo permitido (2 MB)")
    path = d / f"logo_{uuid.uuid4().hex[:8]}{ext}"
    path.write_bytes(raw)
    u = store.get_user(u_id)
    u.setdefault("negocio", {})["logo"] = str(path)
    store.save_user(u)
    return _state_payload(u)
