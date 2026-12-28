"""Vida de un documento: emitir, enviar, aceptar, facturar, cobrar, versiones, rectificativas, clientes y resumen.

Presupuesto: pendiente -> enviado -> aceptado | rechazado -> facturado   (sustituido = hay una versión nueva)
Factura:     pendiente -> enviado -> cobrado                              (rectificada = la corrige una R-…)
"""
import io
import re
import secrets
import time
from datetime import date, datetime

from . import lugares, nlu, store

DIAS_RECORDAR = 3
ESTADOS = {"presupuesto": {"pendiente", "enviado", "aceptado", "rechazado"}, "factura": {"pendiente", "enviado", "cobrado"}}
CERRADOS = {"sustituido", "rectificada"}
CAMPOS_COPIA = ("cliente", "partidas", "iva", "notas", "retencion", "descuento", "anticipo")


class Error(Exception):
    """Algo que no se puede hacer, explicado para el pintor (es, ca)."""

    def __init__(self, codigo: str, es: str, ca: str, **extra):
        super().__init__(es)
        self.codigo, self.es, self.ca, self.extra = codigo, es, ca, extra


def estado(doc: dict) -> str:
    return doc.get("estado") or "pendiente"


def activo(doc: dict) -> bool:
    return estado(doc) not in CERRADOS


def visible(doc: dict) -> bool:
    """Una versión vieja de un presupuesto sobra en las listas; una factura emitida se ve siempre, aunque esté corregida."""
    return estado(doc) != "sustituido"


def debe(doc: dict) -> float:
    """Lo que falta por cobrar de una factura. `ya_cobrado`: el anticipo, o lo que pagó con la factura que esta corrige."""
    if estado(doc) == "cobrado":
        return 0.0
    return max(0.0, round(float(doc.get("total") or 0) - float(doc.get("ya_cobrado") or 0), 2))


def imagen(datos: bytes, lado: int = 1600, png: bool = False) -> tuple[bytes, str]:
    """Valida, endereza y reduce una foto. Al volver a guardarla se pierden los metadatos (GPS incluido)."""
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = 60_000_000
    try:
        im = Image.open(io.BytesIO(datos))
        im = ImageOps.exif_transpose(im)
        im.thumbnail((lado, lado))
        out = io.BytesIO()
        if png:
            im.convert("RGBA").save(out, "PNG", optimize=True)
        else:
            im.convert("RGB").save(out, "JPEG", quality=80, optimize=True)
    except Exception as e:
        raise Error("imagen", "Eso no parece una foto que pueda abrir (usa JPG o PNG).",
                    "Això no pareix una foto que puga obrir (usa JPG o PNG).") from e
    return out.getvalue(), "image/png" if png else "image/jpeg"


def guardar_logo(u: dict, datos: bytes) -> None:
    png, mime = imagen(datos, 1000, png=True)
    neg = u.setdefault("negocio", {})
    neg.pop("logo", None)
    neg["logo_id"] = store.save_fichero(u["id"], png, mime)  # el anterior se queda: lo usan documentos ya emitidos


# ---------------------------------------------------------------- borradores aparcados


def aparcar(u: dict) -> dict | None:
    """Guarda el borrador abierto para seguir luego. Nunca se mezcla con el siguiente ni se pierde."""
    d = u.pop("draft", None)
    ask, groups, st = u.pop("ask", None), u.pop("ask_groups", None), u.get("state")
    u["state"] = "IDLE"
    if not d or not d.get("partidas"):
        return None
    b = {"id": secrets.token_hex(4), "draft": d, "ask": ask, "ask_groups": groups, "state": st, "ts": time.time()}
    u["aparcados"] = [*u.get("aparcados", []), b][-20:]
    return b


def abrir_borrador(u: dict, bid: str) -> bool:
    b = next((x for x in u.get("aparcados", []) if x["id"] == bid), None)
    if not b:
        return False
    u["aparcados"] = [x for x in u["aparcados"] if x["id"] != bid]
    aparcar(u)
    u["draft"], u["state"] = b["draft"], b["state"]
    for k in ("ask", "ask_groups"):
        if b.get(k) is not None:
            u[k] = b[k]
    return True


# ---------------------------------------------------------------- clientes


def _clave(nombre: str) -> str:
    return re.sub(r"\s+", " ", nlu.fold(nombre or "")).strip()


def _alias_map(u: dict) -> dict[str, str]:
    """Mapea claves antiguas (tras renombrar un cliente) a su clave actual."""
    m: dict[str, str] = {}
    for k, v in u.get("clientes", {}).items():
        for a in v.get("alias", ()):
            if a and a != k:
                m[a] = k
    return m


def clave_cliente(u: dict, nombre: str) -> str:
    k = _clave(nombre)
    return _alias_map(u).get(k, k)


def completar_cliente(u: dict, cli: dict) -> bool:
    """Si ya es cliente suyo (mismo nombre o alias), rellena lo que no ha dicho: dirección, NIF y teléfono."""
    g = u.get("clientes", {}).get(clave_cliente(u, cli.get("nombre")))
    puesto = False
    for k in ("direccion", "nif", "telefono"):
        if g and g.get(k) and not cli.get(k):
            cli[k], puesto = g[k], True
    return puesto


def recordar_cliente(u: dict, cli: dict) -> None:
    k = clave_cliente(u, cli.get("nombre"))
    if k:
        g = u.setdefault("clientes", {}).setdefault(k, {})
        g.update({x: v for x, v in cli.items() if v and x in ("direccion", "nif", "telefono")})
        if not g.get("nombre") and cli.get("nombre"):
            g["nombre"] = cli["nombre"]


def clientes(u: dict, docs: list[dict]) -> list[dict]:
    alias = _alias_map(u)
    out = {k: {**{x: v.get(x) for x in ("nombre", "direccion", "nif", "telefono")},
               "id": k, "docs": 0, "total": 0.0, "por_cobrar": 0.0, "ultima": ""}
           for k, v in u.get("clientes", {}).items()}
    for d in docs:
        cli = d.get("cliente") or {}
        k = _clave(cli.get("nombre"))
        if not k or not visible(d):
            continue
        k = alias.get(k, k)
        c = out.setdefault(k, {"id": k, "nombre": cli["nombre"], "direccion": cli.get("direccion"), "nif": cli.get("nif"),
                               "telefono": cli.get("telefono"), "docs": 0, "total": 0.0, "por_cobrar": 0.0, "ultima": ""})
        c["docs"] += 1
        c["ultima"] = max(c["ultima"], d.get("fecha") or "")
        if d["tipo"] == "factura" and activo(d):
            c["total"] = round(c["total"] + (d.get("total") or 0), 2)
            c["por_cobrar"] = round(c["por_cobrar"] + debe(d), 2)
    return sorted(out.values(), key=lambda c: (c["ultima"], c["nombre"]), reverse=True)


# ---------------------------------------------------------------- emitir


def emitir(u: dict) -> dict:
    """Convierte el borrador en documento con número. Congela los datos del negocio: no cambiará aunque él los cambie."""
    plan = u.get("plan", {})
    if plan.get("status") != "activo" and time.time() > plan.get("hasta", 0):
        raise Error("plan_caducado", "Se ha terminado tu prueba gratis. Para seguir generando documentos activa tu plan.",
                    "S'ha acabat la teua prova gratis. Per a continuar generant documents activa el teu pla.")
    b = u["draft"]
    d = {k: v for k, v in b.items() if not k.startswith("_")}
    d["partidas"] = [{k: v for k, v in it.items() if not k.startswith("_")} for it in d["partidas"]]
    neg = u.get("negocio") or {}
    d["emisor"] = {k: neg.get(k) for k in ("nombre", "nif", "direccion", "telefono", "email", "iban", "logo", "logo_id") if neg.get(k)}
    d["idioma"] = u.get("doc_lang", "es")
    d["fecha"] = d.get("fecha") or date.today().isoformat()
    d["estado"], d["creado"] = "pendiente", time.time()
    serie, viejo = d["tipo"], store.get_doc(u["id"], b["_sustituye"]) if b.get("_sustituye") else None
    if viejo and not activo(viejo):
        raise Error("ya_corregido", f"{viejo['numero']} ya se corrigió antes. Abre la última versión.",
                    f"{viejo['numero']} ja es va corregir abans. Obri l'última versió.")
    if viejo and viejo["tipo"] == "presupuesto" and estado(viejo) == "facturado":
        raise Error("ya_facturado", f"{viejo['numero']} ya está facturado en {viejo.get('factura')}.",
                    f"{viejo['numero']} ja està facturat en {viejo.get('factura')}.")
    if viejo and viejo["tipo"] == "presupuesto" == d["tipo"]:
        base = re.sub(r"-v\d+$", "", viejo["numero"])
        d["version"] = viejo.get("version", 1) + 1
        d["numero"] = f"{base}-v{d['version']}"
        d["fotos"] = viejo.get("fotos", [])
        if viejo.get("anticipo_cobrado"):
            d["anticipo_cobrado"] = viejo["anticipo_cobrado"]
    elif viejo and viejo["tipo"] == "factura" == d["tipo"]:
        serie = "rectificativa"
        d["rectifica"] = {"numero": viejo["numero"], "fecha": viejo["fecha"], "base": viejo["base"],
                          "cuota_iva": viejo["cuota_iva"], "cuota_retencion": viejo.get("cuota_retencion", 0),
                          "total": viejo["total"], "motivo": b.get("_motivo") or ""}
        d["origen"] = viejo.get("origen")
        pagado = viejo["total"] if estado(viejo) == "cobrado" else viejo.get("ya_cobrado")
        if pagado:
            d["ya_cobrado"] = pagado
        if viejo.get("anticipo_cobrado") and estado(viejo) != "cobrado":
            d["anticipo_cobrado"] = viejo["anticipo_cobrado"]
    pres = store.get_doc(u["id"], b["_origen_id"]) if d["tipo"] == "factura" and b.get("_origen_id") else None
    if pres and not activo(pres):
        raise Error("ya_corregido", f"{pres['numero']} ya se corrigió: abre {pres.get('sustituido_por')}.",
                    f"{pres['numero']} ja es va corregir: obri {pres.get('sustituido_por')}.")
    if pres and pres.get("anticipo_cobrado") and not pres.get("factura"):  # si se factura dos veces, el anticipo se resta una
        d["ya_cobrado"] = d["anticipo_cobrado"] = pres["anticipo_cobrado"]
    prefijo = f"{store.PREFIJOS[serie]}-{date.today().year}"
    d["token"] = secrets.token_urlsafe(16)
    d["id"] = store.emitir(u["id"], d, serie, int(u.get("num_min", {}).get(prefijo, 0)))
    if d["tipo"] == "presupuesto":
        store.set_enlace("doc:" + d["token"], u["id"], d["id"])
    if viejo:
        viejo["estado"] = "sustituido" if viejo["tipo"] == "presupuesto" else "rectificada"
        viejo["sustituido_por"] = d["numero"]
        store.update_doc(u["id"], viejo)
    if pres:
        pres["estado"], pres["factura"] = "facturado", d["numero"]
        store.update_doc(u["id"], pres)
    recordar_cliente(u, d["cliente"])
    aprender_precios(u, b["partidas"])
    lugares.remember(u, d["cliente"].get("direccion"))
    for k in ("draft", "ask", "ask_groups"):
        u.pop(k, None)
    u["state"] = "IDLE"
    return d


def aprender_precios(u: dict, partidas: list[dict]) -> None:
    """La primera vez que cobra un trabajo a un precio, se le propondrá la próxima. No pisa los que ya tiene."""
    for it in partidas:
        ks = nlu.tarifa_keys(it)
        if (it.get("precio_unitario") or 0) > 0 and it.get("unidad") != "pa" and ks and not any(k in u.get("tarifas", {}) for k in ks):
            for k in ks:
                u.setdefault("tarifas", {})[k] = it["precio_unitario"]
                u.setdefault("tarifas_nombres", {})[k] = {"n": it["concepto"], "u": it.get("unidad") or "ud"}


def factura_de(uid: str, doc: dict) -> dict | None:
    """La factura vigente hecha a partir de este presupuesto, si la hay."""
    return next((x for x in store.list_docs(uid, 1000, "factura") if x.get("origen") == doc["numero"] and activo(x)), None)


def borrador_desde(doc: dict, modo: str) -> dict:
    """modo: factura (del presupuesto) | corregir (versión nueva o rectificativa) | duplicar (mismo trabajo, otro cliente)."""
    import copy

    d = copy.deepcopy({k: v for k, v in doc.items() if k in CAMPOS_COPIA and v is not None})
    if modo == "factura":
        d.update(tipo="factura", origen=doc["numero"], _origen_id=doc["id"])
        d.pop("anticipo", None)
    elif modo == "corregir":
        d.update(tipo=doc["tipo"], _sustituye=doc["id"], origen=doc.get("origen"))
        d["_skip"] = [f"cliente.{k}" for k in ("direccion", "nif") if not (doc.get("cliente") or {}).get(k)]  # ya dijo que no lo tenía
    else:
        d.update(tipo=doc["tipo"], cliente={})
    return d


# ---------------------------------------------------------------- estados y tareas


def cambiar_estado(uid: str, doc: dict, nuevo: str, quien: str | None = None) -> dict:
    act = estado(doc)
    if nuevo not in ESTADOS[doc["tipo"]] or act in CERRADOS or act == "facturado":
        raise Error("estado", "Este documento ya no se puede cambiar.", "Este document ja no es pot canviar.")
    if nuevo == "enviado" and act in ("aceptado", "rechazado", "cobrado"):
        return doc  # volver a mandarlo no borra lo que contestó el cliente
    doc["estado"] = nuevo
    if nuevo == "enviado":
        doc.setdefault("enviado_en", time.time())
        if doc["tipo"] == "factura" and not debe(doc):  # corrige a una que ya estaba pagada: no hay nada que reclamar
            doc["estado"], doc["cobrado_en"] = "cobrado", time.time()
    elif nuevo == "cobrado":
        doc["cobrado_en"] = time.time()
    elif nuevo in ("aceptado", "rechazado"):
        doc["respondido_en"], doc["respondido_por"] = time.time(), quien
        doc["aviso"] = bool(quien)
    else:
        for k in ("enviado_en", "visto_en", "recordado_en", "respondido_en", "respondido_por", "comentario", "cobrado_en", "aviso"):
            doc.pop(k, None)
    store.update_doc(uid, doc)
    return doc


def cobrar_anticipo(uid: str, doc: dict, cobrado: bool) -> dict:
    """Apunta (o borra) que ya le han dado el anticipo del presupuesto. La factura que salga de él lo restará."""
    if doc["tipo"] != "presupuesto" or not doc.get("importe_anticipo") or not activo(doc) or estado(doc) == "facturado":
        raise Error("estado", "Este documento ya no se puede cambiar.", "Este document ja no es pot canviar.")
    doc["anticipo_cobrado"] = doc["importe_anticipo"] if cobrado else None
    store.update_doc(uid, doc)
    return doc


def _dias(ts: float | None) -> int:
    return int((time.time() - ts) // 86400) if ts else 0


def tareas(docs: list[dict]) -> list[dict]:
    """Lo que toca hacer hoy, lo más importante primero."""
    out = []
    for d in docs:
        st = estado(d)
        t = {"doc_id": d["id"], "tipo_doc": d["tipo"], "numero": d["numero"], "cliente": (d.get("cliente") or {}).get("nombre") or "",
             "total": d.get("total", 0), "dias": 0, "aviso": bool(d.get("aviso"))}
        if d["tipo"] == "presupuesto":
            if st == "aceptado":
                out.append((0, {**t, "tipo": "facturar", "dias": _dias(d.get("respondido_en"))}))
            elif st == "rechazado" and d.get("aviso"):
                out.append((1, {**t, "tipo": "rechazado", "dias": _dias(d.get("respondido_en"))}))
            elif st == "enviado" and _dias(d.get("recordado_en") or d.get("enviado_en")) >= DIAS_RECORDAR:
                out.append((2, {**t, "tipo": "recordar", "dias": _dias(d.get("enviado_en")), "visto": bool(d.get("visto_en"))}))
            elif st == "pendiente":
                out.append((4, {**t, "tipo": "enviar", "dias": _dias(d.get("creado"))}))
        elif st == "pendiente":
            out.append((4, {**t, "tipo": "enviar", "dias": _dias(d.get("creado"))}))
        elif st == "enviado":
            out.append((3, {**t, "tipo": "cobrar", "total": debe(d), "dias": _dias(d.get("enviado_en"))}))
    return [t for _, t in sorted(out, key=lambda x: (x[0], -x[1]["dias"]))]


def cifras(docs: list[dict]) -> dict:
    """Presupuestado y facturado van por separado: un trabajo presupuestado y facturado no cuenta dos veces."""
    ym = date.today().isoformat()[:7]
    pres = [d for d in docs if d["tipo"] == "presupuesto" and activo(d)]
    fact = [d for d in docs if d["tipo"] == "factura" and activo(d)]
    suma = lambda ds: round(sum(float(d.get("total") or 0) for d in ds), 2)  # noqa: E731
    mes = lambda ds: [d for d in ds if str(d.get("fecha", "")).startswith(ym)]  # noqa: E731
    cobrar = [d for d in fact if debe(d)]
    espera = [d for d in pres if estado(d) == "enviado"]
    return {"presupuestado_mes": suma(mes(pres)), "presupuestos_mes": len(mes(pres)), "facturado_mes": suma(mes(fact)),
            "facturas_mes": len(mes(fact)), "por_cobrar": round(sum(map(debe, cobrar)), 2), "por_cobrar_n": len(cobrar),
            "en_espera": suma(espera), "en_espera_n": len(espera), "total_docs": len(docs)}


def resumen_trimestre(docs: list[dict], anio: int, trim: int) -> dict:
    """Facturas del trimestre para la gestoría. Una rectificativa por sustitución cuenta solo la diferencia,
    porque la original ya contó en su trimestre."""
    filas = []
    for d in docs:
        f = datetime.strptime(d["fecha"], "%Y-%m-%d").date()
        if d["tipo"] != "factura" or f.year != anio or (f.month - 1) // 3 + 1 != trim:
            continue
        r = d.get("rectifica") or {}
        dif = lambda k: round(float(d.get(k) or 0) - float(r.get(k) or 0), 2)  # noqa: B023,E731
        filas.append({"fecha": d["fecha"], "numero": d["numero"], "cliente": (d.get("cliente") or {}).get("nombre") or "",
                      "nif": (d.get("cliente") or {}).get("nif") or "", "iva": d.get("iva", 0), "base": dif("base"),
                      "cuota_iva": dif("cuota_iva"), "retencion": dif("cuota_retencion"), "total": dif("total"),
                      "rectifica": r.get("numero"), "estado": estado(d)})
    filas.sort(key=lambda x: (x["fecha"], x["numero"]))
    tot = {k: round(sum(x[k] for x in filas), 2) for k in ("base", "cuota_iva", "retencion", "total")}
    return {"anio": anio, "trimestre": trim, "facturas": filas, **tot}
