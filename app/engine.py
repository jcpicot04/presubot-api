"""Motor de conversación, independiente del canal (simulador web o WhatsApp Cloud API).

Entrada:  {"type": "text"|"audio"|"image"|"button", "text"?, "path"?, "id"?}
Salida:   lista de {"type": "text", "text"} | {"type": "buttons", "text", "buttons": [{"id","title"}]}
          | {"type": "document", "path", "filename", "caption"}
"""
import re
import time
from pathlib import Path

from . import callejero, config, docs_gen, documentos, lugares, nlu, seguridad, store

YES = {"si", "sí", "vale", "ok", "okey", "correcto", "perfecto", "dale", "venga", "adelante", "genera", "generalo",
       "esta bien", "todo bien", "de acuerdo", "eso es", "asi", "asi esta bien", "bien", "confirmo", "hecho", "va"}
CANCEL = {"cancelar", "cancela", "anular", "anula", "olvidalo", "dejalo", "nada"}
SKIP = {"skip", "saltar", "no tiene", "no se", "no lo se", "paso", "sin"}
GREET = {"hola", "buenas", "menu", "ayuda", "help", "buenos dias", "buenas tardes", "que puedes hacer"}
# valenciano y demás idiomas (idiomas/*.json)
YES |= nlu.answers("si")
CANCEL |= nlu.answers("cancelar")
SKIP |= nlu.answers("saltar")
GREET |= nlu.answers("saludo")


def _t(u, es, ca):
    """Texto en el idioma que el pintor ha elegido para la app."""
    return ca if u.get("idioma_app") == "ca" else es


def T(text):
    return {"type": "text", "text": text}


def B(text, buttons):
    return {"type": "buttons", "text": text, "buttons": [{"id": i, "title": t} for i, t in buttons]}


def D(path, caption=""):
    return {"type": "document", "path": str(path), "filename": path.name, "caption": caption}


def _raw(s: str) -> str:
    return re.sub(r"[¡!¿?.,]", "", nlu.fold(s or "")).strip()


def _f(s: str) -> str:
    """Forma canónica para reconocer órdenes en cualquier idioma ('els meus pressupostos' -> 'mis presupuestos')."""
    return re.sub(r"[¡!¿?.,]", "", nlu.normalize(s or "")).strip()


MENU = [("new", "📝 Presupuesto"), ("docs", "📂 Mis documentos"), ("prices", "💶 Mis precios")]
EJEMPLO = ("«Presupuesto para Carmen López, calle Mayor 5. Pintar el salón de 40 metros, dos habitaciones de 12, "
           "los techos 50 metros y lacar 3 puertas.»")
EJEMPLO_CA = ("«Pressupost per a Carme López, carrer Major 5. Pintar el menjador de 40 metres, dos habitacions de 12, "
              "els sostres 50 metres i lacar 3 portes.»")


# ---------------------------------------------------------------- entrada principal


def handle(uid: str, msg: dict) -> list[dict]:
    """msg["nuevo"]=True: empieza un documento nuevo y aparca el que hubiera a medias."""
    with store.user_lock(uid):
        return _handle(uid, msg)


def _handle(uid: str, msg: dict) -> list[dict]:
    u = store.get_user(uid)
    out: list[dict] = []
    if msg["type"] == "audio":
        try:
            from . import stt
            hints = list(u.get("lugares") or [])
            for ph in lugares.province_hints(_prov(u)):
                if ph not in hints:
                    hints.append(ph)
            text, lang = stt.transcribe_full(msg["path"], lugares=hints, prefer=_usual_lang(u))
            hist = u.setdefault("idiomas_voz", {})  # en qué idioma suele dictar (desempata audios dudosos)
            hist[lang] = hist.get(lang, 0) + 1
        except Exception as e:
            print("[engine] error transcribiendo:", e)
            return [T(_t(u, "😕 No he podido escuchar bien el audio. ¿Me lo repites o me lo escribes?",
                         "😕 No he pogut escoltar bé l'àudio. M'ho repetixes o m'ho escrius?"))]
        if not text:
            return [T(_t(u, "😕 El audio me ha llegado vacío. ¿Lo repites?", "😕 L'àudio m'ha arribat buit. El repetixes?"))]
        out.append(T(f"🎙️ He entendido: «{text}»"))
        msg = {"type": "text", "text": text, "nuevo": msg.get("nuevo")}
    if msg.get("nuevo") and not str(u["state"]).startswith(("NEW", "ONB_")):
        documentos.aparcar(u)
    try:
        out += _dispatch(u, msg)
    finally:
        store.save_user(u)
    return out


def _dispatch(u: dict, msg: dict) -> list[dict]:
    st = u["state"]
    if msg["type"] == "image":
        try:
            documentos.guardar_logo(u, Path(msg["path"]).read_bytes())
        except documentos.Error as e:
            return [T(_t(u, e.es, e.ca))]
        if st == "ONB_LOGO":
            return _finish_onboarding(u, "✅ Logo guardado. Saldrá en todos tus documentos.")
        return [T("✅ He guardado la imagen como tu logo. Saldrá en los próximos documentos.")]

    text = msg.get("text") or msg.get("title") or ""
    bid = msg.get("id") if msg["type"] == "button" else None
    f = _f(text)

    if st == "NEW":
        u["state"] = "ONB_NAME"
        return [T("¡Hola! 👋 Soy *PresuBot*. Te hago presupuestos y facturas con solo mandarme un audio, "
                  "como si se lo contaras a un compañero."),
                B("Primero, tus datos para los documentos (solo una vez).\n\n¿Cómo se llama tu negocio, o tu nombre completo?",
                  [("demo_data", "Usar datos de ejemplo")])]
    if st.startswith("ONB_"):
        return _onboarding(u, st, text, bid, f)

    if bid in ("cancel",) or f in CANCEL or _raw(text) in CANCEL:
        for k in ("draft", "ask", "ask_groups"):
            u.pop(k, None)
        u["state"] = "IDLE"
        return [B(_t(u, "Vale, lo dejo. ¿Qué hacemos?", "Val, ho deixe. Què fem?"), MENU)]

    if st in ("ASK", "DRAFT") and not bid and _es_otro(u, text):
        b = documentos.aparcar(u)
        quien = ((b or {}).get("draft", {}).get("cliente") or {}).get("nombre")
        aviso = [T(_t(u, f"📌 He guardado sin terminar el de {quien}. Empiezo uno nuevo.",
                      f"📌 He guardat sense acabar el de {quien}. Comence un de nou."))] if quien else []
        resto = _idle(u, text, bid, f)
        if aviso and resto and resto[0].get("text", "").startswith("📌 "):  # la app enseña un solo aviso: van juntos
            aviso[0]["text"] += " " + resto.pop(0)["text"][2:]
        return aviso + resto

    if st in ("ASK", "DRAFT") and not bid:
        if re.fullmatch(r"(?:pasa(?:r|lo|la)?|convierte(?:lo|la)?|haz(?:lo|la)?|cambia(?:lo|la)?|que sea)(?: a| en)?(?: una)? factura", f):
            if u["draft"].get("_sustituye"):
                return [T(_t(u, "Estás corrigiendo un documento existente: no se puede cambiar el tipo.",
                             "Estàs corregint un document existent: no es pot canviar el tipus."))]
            return _set_draft(u, u["draft"], "factura", keep=u["draft"])
        if re.fullmatch(r"(?:pasa(?:r|lo|la)?|convierte(?:lo|la)?|haz(?:lo|la)?|cambia(?:lo|la)?|que sea)(?: a| en)?(?: un)? presupuesto", f):
            if u["draft"].get("_sustituye"):
                return [T(_t(u, "Estás corrigiendo una factura existente: no se puede pasar a presupuesto.",
                             "Estàs corregint una factura existent: no es pot passar a pressupost."))]
            return _set_draft(u, u["draft"], "presupuesto", keep=u["draft"])
    if st == "ASK":
        return _answer(u, text, bid, f)
    if st == "DRAFT":
        if bid == "confirm" or f in YES or _raw(text) in YES:
            return _generate(u)
        if bid == "edit":
            return [T("Dime qué cambio, por audio o escrito. Por ejemplo:\n• «el salón son 35 metros»\n"
                      "• «quita las puertas»\n• «las puertas a 70 euros»\n• «IVA 10»")]
        d = nlu.interpret(text, _tarifas(u), draft=u["draft"])
        return _set_draft(u, d, u["draft"]["tipo"], keep=u["draft"])
    return _idle(u, text, bid, f)


def _es_otro(u, text) -> bool:
    """¿Está dictando un documento para OTRO cliente con uno abierto? (si no, se mezclarían los trabajos de los dos)"""
    actual = ((u.get("draft") or {}).get("cliente") or {}).get("nombre")
    if not actual:
        return False
    d = nlu.parse_rules(text)
    nombre = d["cliente"].get("nombre")
    a, b = nlu.fold(actual), nlu.fold(nombre or "")
    if not d["partidas"] or not nombre or a in b or b in a:
        return False
    return bool(d["cliente"].get("direccion") or re.match(r"^\W*(?:\w+\W+){0,5}?(?:presupuesto|factura)\b", nlu.normalize(text)))


# ---------------------------------------------------------------- alta

_NIF = re.compile(r"^(\d{8}[A-Z]|[XYZ]\d{7}[A-Z]|[ABCDEFGHJNPQRSUVW]\d{7}[0-9A-J])$")
_NIF_FIND = re.compile(
    r"(?<![A-Z0-9])("
    r"\d{8}[\s.-]?[A-Z]|"
    r"[XYZ][\s.-]?\d{7}[\s.-]?[A-Z]|"
    r"[ABCDEFGHJNPQRSUVW][\s.-]?\d{7}[\s.-]?[0-9A-J]"
    r")(?![A-Z0-9])",
    re.I,
)


def _letra_ok(nif: str) -> bool:
    """La letra del DNI/NIE sale de los números: si no cuadra, se ha dicho u oído mal. El CIF no se comprueba."""
    m = re.match(r"^([XYZ]?)(\d{7,8})([A-Z])$", nif)
    return not m or "TRWAGMYFPDXBNJZSQVHLCKE"[int({"X": "0", "Y": "1", "Z": "2"}.get(m[1], "") + m[2]) % 23] == m[3]


def _extract_nif(text: str) -> str | None:
    nif = _busca_nif(text)
    return nif if nif and _letra_ok(nif) else None


def _busca_nif(text: str) -> str | None:
    """Extrae NIF/NIE/CIF aunque venga dentro de una frase ('El cif es h 96173265', 'H-96173265', 'H 96 173 265')."""
    m = _NIF_FIND.search(text or "")
    if m:
        return re.sub(r"[\s.-]", "", m.group(1)).upper()
    # Colapsar espacios/guiones entre dígitos consecutivos (Whisper suele dictar "H 96 173 265")
    glued = re.sub(r"(?<=\d)[\s.-]+(?=\d)", "", text or "")
    m2 = _NIF_FIND.search(glued)
    if m2:
        return re.sub(r"[\s.-]", "", m2.group(1)).upper()
    # Whisper a veces pega "CIF es B 98765432" como "CFSB 98765432" o "CIFB 98765432"
    m3 = re.search(r"\b(?:cif|nif|cf|cfs)(?:es|s)?([ABCDEFGHJNPQRSUVWXYZ])[\s.-]*(\d{7}[0-9A-J])\b", glued, re.I)
    return (m3.group(1) + m3.group(2)).upper() if m3 else None


def _onboarding(u, st, text, bid, f):
    neg = u.setdefault("negocio", {})
    if st == "ONB_NAME":
        if bid == "demo_data":
            neg.update(nombre="Pinturas y Decoración Paco", nif="12345678Z", direccion="C/ Real 10, 46800 Xàtiva (València)",
                       telefono="600 000 000", email="pinturaspaco@ejemplo.es", iban="ES00 0000 0000 0000 0000 0000")
            _learn_home(u)
            u["state"] = "ONB_LOGO"
            return [B("He puesto datos de ejemplo. Mándame una foto de tu logo 📷 (o pulsa «Sin logo»).", [("nologo", "Sin logo")])]
        neg["nombre"] = text.strip()
        u["state"] = "ONB_NIF"
        return [T(f"Encantado, {neg['nombre']}. ¿Cuál es tu NIF o DNI?")]
    if st == "ONB_NIF":
        nif = re.sub(r"[\s.-]", "", text).upper()
        if not (_NIF.match(nif) and _letra_ok(nif)) and not u.pop("_nif_retry", False):
            u["_nif_retry"] = True
            return [T("Mmm, no me cuadra. Son 8 números y una letra (o la letra del NIE/CIF). ¿Me lo repites?")]
        neg["nif"] = nif
        u["state"] = "ONB_ADDR"
        return [T("¿Y tu dirección fiscal? (calle, número, código postal y pueblo)")]
    if st == "ONB_ADDR":
        neg["direccion"] = lugares.fix_address(text.strip(), lugares.provincia(text))
        _learn_home(u)
        u["state"] = "ONB_LOGO"
        return [B("Por último, mándame una foto de tu logo 📷 para ponerlo en los documentos (o pulsa «Sin logo»).",
                  [("nologo", "Sin logo")])]
    if st == "ONB_LOGO":
        return _finish_onboarding(u, "Sin problema, se puede añadir luego mandándome la foto.")
    return []


def _learn_home(u):
    """Provincia y pueblo del propio pintor: orientan el audio y la corrección de pueblos de sus clientes."""
    addr = u.get("negocio", {}).get("direccion")
    u["provincia"] = lugares.provincia(addr)
    lugares.remember(u, addr)


def _prov(u):
    if "provincia" not in u:
        _learn_home(u)
    provs = [p for p in (u.get("provincias") or []) if p in lugares.PROVINCIAS]
    if u.get("provincia") and u["provincia"] not in provs:
        provs.append(u["provincia"])
    return provs or None


def _finish_onboarding(u, first):
    u["state"] = "IDLE"
    u.setdefault("plan", {"status": "trial", "hasta": time.time() + config.TRIAL_DAYS * 86400})
    u.setdefault("iva_defecto", 21.0)
    return [T(first),
            T(f"🎁 Tienes *{config.TRIAL_DAYS} días gratis*. Después son {config.PRICE_EUR_MONTH} €/mes y se paga aquí mismo "
              "con un enlace (escribe «pagar» cuando quieras)."),
            B(f"🎙️ Ya está. Mándame un audio con el trabajo, por ejemplo:\n\n{EJEMPLO}\n\n"
              "Yo lo apunto, te lo enseño para que lo revises y te mando el PDF.", MENU)]


# ---------------------------------------------------------------- reposo: comandos o dictado


def tipo_dictado(text: str) -> str:
    """¿Pide una factura? "Factura para...", "...600 euros, y hazme la factura". "Presupuesto" dicho antes manda."""
    f = nlu.normalize(text)
    f = re.sub(r"[^\w\s]", " ", f)
    f = re.sub(r"^\s*(?:fra|fact|fac)\b", "factura", f)
    if re.search(r"\b(?:tengo que|quiero|hay que|voy a|necesito|puedes|toca|para) factur(?:ar|arle|arles|arli)\b|^(?:\s*\w+){0,6}?\s*\bfactur(?:ar|arle|arles|ame|ale|arli|em)\b", f) and "presupuesto" not in f or re.search(r"\b(?:le|les|li|te) factur(?:o|e|amos|em)\b", f) and "presupuesto" not in f:
        return "factura"  # "quiero facturarle a Reformas Ibáñez..."
    pide = re.search(r"^(?:\s*\w+){0,8}?\s*\bfactura\b|\b(?:ha[zcg]\w*|prepar\w*|es|sera|quier\w*|necesit\w*|fes\w*|fer\w*|vull|pasa\w*)(?: (?:me|la|una|le|li|a|en))*"
                     r" factura\b", f)
    antes = f[: pide.end()] if pide else ""
    if re.search(r"\ben factura(?:\s+(?:con|sin|mas|iva)\b.*|\s*$)", f) and not re.search(r"\bpresupuesto\b", f):
        return "factura"  # "ciento veinte euros por el arreglo, en factura" / "... en factura, IVA del 10"
    return "factura" if pide and not re.search(r"\bpresupuesto\b|\b(?:no|sin|ni) (?:\w+ ){0,2}factura$", antes) else "presupuesto"


def _idle(u, text, bid, f):
    if bid == "new" or f in {"presupuesto", "nuevo presupuesto", "nuevo"} or _raw(text) in {"nou pressupost", "nou"}:
        return [T(f"🎙️ Cuéntamelo en un audio (o escríbelo): cliente, dirección y trabajos con medidas.\n\nEjemplo: {EJEMPLO}")]
    if bid == "docs" or re.search(r"\bmis (documentos|presupuestos|facturas)\b|\bhistorial\b", f):
        return _list_docs(u)
    if bid == "prices" or re.search(r"\b(mis precios|tarifas?|precios)\b$", f):
        return _list_prices(u)
    if bid == "pay" or f in {"pagar", "pago", "suscripcion", "plan", "activar"}:
        return _pay_msg(u)
    m = re.search(r"\b(?:documentos?|pdf|presupuestos?|facturas?|todo)\s+en\s+(valenciano|valencia|catalan|catala|"
                  r"castellano|espanol|castella)\b", f)
    if m:
        u["doc_lang"] = "es" if m.group(1).startswith(("castell", "espan")) else "ca"
        return [T("✅ D'acord: a partir d'ara els documents ixen en valencià." if u["doc_lang"] == "ca"
                  else "✅ Hecho: a partir de ahora los documentos salen en castellano.")]
    if re.search(r"\b(estoy|voy) en modulos\b", f):
        u["modulos"] = True
        return [T("Apuntado: estás en módulos. En facturas a empresas aplicaré la retención del 1% de IRPF.")]
    if f in GREET or _raw(text) in GREET:
        return [B("¿Qué hacemos? También puedes mandarme directamente un audio con el trabajo.", MENU)]
    if bid and bid.startswith(("to_invoice:", "excel:", "pdf:")):
        kind, _, did = bid.partition(":")
        doc = store.get_doc(u["id"], int(did))
        if not doc:
            return [T(_t(u, "No encuentro ese documento.", "No trobe eixe document."))]
        if kind == "excel":
            return [D(docs_gen.make_xlsx(u, doc), f"📊 Excel de {doc['numero']}")]
        if kind == "pdf":
            return [D(docs_gen.make_pdf(u, doc), f"{doc['tipo'].capitalize()} {doc['numero']}")]
        return _to_invoice(u, doc)
    if bid and bid.startswith("otra_factura:"):
        doc = store.get_doc(u["id"], int(bid.partition(":")[2]))
        return _to_invoice(u, doc, forzar=True) if doc else []
    if f in {"excel", "pasamelo a excel", "en excel"}:
        docs = store.list_docs(u["id"], 1)
        return [D(docs_gen.make_xlsx(u, docs[0]), f"📊 Excel de {docs[0]['numero']}")] if docs else [T("Aún no tienes documentos.")]

    # "pon el metro de techo a 9 euros"
    nt = nlu.normalize(text)
    m = re.search(r"\b(?:pon|cambia|sube|baja|actualiza|cobro)\s+(?:el precio (?:de|del) |el metro de |el |la |los |las )?(.+?)\s+a\s+(\d+(?:\.\d+)?)", nt)
    if m and not re.search(r"\d+\s*(m2|ml|metros)", nt) and nlu.concept_key(m.group(1)):
        return _set_price_by_name(u, m.group(1), float(m.group(2)))

    # "pásalo a factura" / "factura del P-2026-0003" / "necesito que me hagas una factura para..."
    tipo = tipo_dictado(text)
    d = nlu.interpret(text, _tarifas(u))
    if not d["partidas"] and re.search(r"\b(?:modificar|corregir|editar|cambiar|rectificar)\w*\b.*\bfactura\b", f):
        docs = [x for x in store.list_docs(u["id"], 20, "factura") if documentos.activo(x)]
        if docs:
            return _reopen_doc(u, docs[0])
    if tipo == "factura" and not d["partidas"]:
        num = re.search(r"p-?\s?(\d{4})-?\s?(\d{1,4})", f)
        cands = [x for x in store.list_docs(u["id"], 50, "presupuesto") if documentos.activo(x)]
        if num:
            pref = f"P-{num.group(1)}-{int(num.group(2)):04d}"
            doc = next((x for x in cands if x["numero"] == pref or x["numero"].startswith(pref + "-v")), None)
            if not doc:
                return [T(_t(u, f"No encuentro el presupuesto {pref}.", f"No trobe el pressupost {pref}."))]
        else:
            doc = cands[0] if cands else None
        return _to_invoice(u, doc) if doc else [T(_t(u, "No tengo ningún presupuesto tuyo para pasar a factura todavía.",
                                                     "Encara no tinc cap pressupost teu per a passar a factura."))]
    if not d["partidas"]:
        if re.search(r"\b(?:anadir(?:le|lo)?|agregar(?:le|lo)?|editar|modificar|corregir|cambiar(?:le|lo)?)\b", f):
            docs = [x for x in store.list_docs(u["id"], 20, "factura" if re.search(r"\bfactura\b", f) else None) if documentos.activo(x)]
            if docs:
                return _reopen_doc(u, docs[0])
        return [B(_t(u, "No he pillado ningún trabajo 🤔. Cuéntamelo así:\n\n" + EJEMPLO,
                     "No he pillat cap treball 🤔. Conta-m'ho així:\n\n" + EJEMPLO_CA), MENU)]
    d["_cliente_conocido"] = documentos.completar_cliente(u, d["cliente"])
    dudas = ", ".join(f"«{x}»" for x in d.pop("_dudas", None) or [])
    aviso = [T(_t(u, f"📌 Repásalo antes de enviarlo. De lo que has dicho, no tengo claro esto: {dudas}.",
                  f"📌 Repassa-ho abans d'enviar-ho. Del que has dit, no tinc clar açò: {dudas}."))] if dudas else []
    return aviso + _set_draft(u, d, tipo)


# ---------------------------------------------------------------- borrador, preguntas y confirmación


def _usual_lang(u):
    """El idioma en que dicta casi siempre (2+ audios y 60 %+), o el del onboarding si lo eligió."""
    hist = u.get("idiomas_voz") or {}
    total = sum(hist.values())
    if total >= 2:
        lang, n = max(hist.items(), key=lambda kv: kv[1])
        if n / total >= 0.6:
            return lang
    return "ca" if u.get("doc_lang") == "ca" else None


def _tarifas(u):
    return u.get("tarifas", {})


def _learn_price(u, it, val):
    """Guarda su precio con el nombre que él usa (y su clase interna si es un trabajo reconocido)."""
    if not val or val <= 0:
        return False
    keys = nlu.tarifa_keys(it)
    for k in keys:
        u.setdefault("tarifas", {})[k] = val
        u.setdefault("tarifas_nombres", {})[k] = {"n": it["concepto"], "u": it.get("unidad") or "ud"}
    return bool(keys)


def _set_price_by_name(u, said, val):
    """«pon el techo a 9»: cambia los precios guardados que encajan con lo que dice; si no hay, lo apunta nuevo."""
    if val <= 0:
        return [T(_t(u, "El precio tiene que ser mayor que 0.", "El preu ha de ser major que 0."))]
    key, p = nlu.concept_key(said), nlu._match_partida(said)
    names = u.setdefault("tarifas_nombres", {})
    words = set(key[2:].split())
    hits = [k for k in _tarifas(u) if k == key or (p and k == p["id"]) or
            (k.startswith("c:") and words and words <= set(k[2:].split()))]
    if p:  # mismos trabajos dichos con otras palabras ("techo" / "pintar los techos")
        hits += [k for k, v in names.items() if k.startswith("c:") and k not in hits and
                 (nlu._match_partida(nlu.normalize(v["n"])) or {}).get("id") == p["id"]]
    if not hits:
        hits = [key]
        nombre = said[:1].upper() + said[1:]
        un = p["unidad"] if p else "m2"
        names[key] = {"n": nombre, "u": un}
        if p and p["id"] not in hits:
            hits.append(p["id"])
            names[p["id"]] = {"n": nombre, "u": un}
    elif p and p["id"] not in hits:
        hits.append(p["id"])
    for k in hits:
        u.setdefault("tarifas", {})[k] = val
    shown = names.get(hits[0], {"n": said, "u": p["unidad"] if p else "m2"})
    return [T(f"✅ Precio actualizado: {shown['n']} → {nlu.money(val)}/{nlu.UNIT_LABEL.get(shown['u'], shown['u'])}")]


def _set_draft(u, d, tipo, keep=None):
    d["tipo"] = tipo
    for k in ("origen", "_skip", "fecha", "_origen_id", "_sustituye", "_motivo"):
        if keep and keep.get(k) and not d.get(k):
            d[k] = keep[k]
    nif_cli = ((d.get("cliente") or {}).get("nif") or "").upper()
    # Retención 1 % módulos: solo facturas a empresas/entidades obligadas (excluye particulares, NIE y comunidades H...)
    if u.get("modulos") and tipo == "factura" and re.match(r"^[A-GJNP-W]", nif_cli):
        d["retencion"] = 1
    elif d.get("retencion") == 1 or tipo != "factura":
        d["retencion"] = 0
    cli = d.get("cliente") or {}
    note = d.pop("_dir_original", None)
    if note and keep and cli.get("direccion") == (keep.get("cliente") or {}).get("direccion"):
        d["_dir_original"] = note  # sigue siendo la misma dirección corregida
    if cli.get("direccion"):
        fixed = lugares.fix_address(cli["direccion"], _prov(u), u.get("lugares", []))
        if not (keep and (keep.get("cliente") or {}).get("direccion") == cli["direccion"]):  # solo direcciones nuevas
            town = lugares.municipio(fixed, _prov(u), u.get("lugares", []))
            fixed = callejero.fix_street(fixed, town[0] if town else None)
        if fixed != cli["direccion"]:
            d["_dir_original"] = cli["direccion"]
            cli["direccion"] = fixed
    u["draft"] = nlu.finalize(d, _tarifas(u), u.get("iva_defecto", 21.0))
    return _next_step(u)


def _missing(u):
    d = u["draft"]
    falt = nlu.missing(d)
    if d["tipo"] == "factura":
        for k in ("cliente.direccion", "cliente.nif"):
            if not d["cliente"].get(k.split(".")[1]) and k not in d.get("_skip", []):
                falt.append(k)
    return falt


def _next_step(u):
    d = u["draft"]
    falt = _missing(u)
    if "partidas" in falt:
        u["state"] = "DRAFT"
        u.pop("ask", None)
        return [T(_t(u, "Me he quedado sin trabajos en la lista. Dímelos de nuevo.", "M'he quedat sense treballs en la llista. Torna'm a dir quins són."))]
    precios = [int(x.split(":")[1]) for x in falt if x.startswith("precio:")]
    if precios and not any(x == "cliente.nombre" for x in falt[:1]):
        return _ask_prices(u, precios)
    if falt:
        field = falt[0]
        u["state"], u["ask"] = "ASK", field
        if field == "cliente.nombre":
            return [T(_t(u, "¿A nombre de quién va? (nombre del cliente)", "A nom de qui va? (nom del client)"))]
        if field == "cliente.direccion":
            return [B(_t(u, "¿Dirección del cliente? (para la factura)", "Adreça del client? (per a la factura)"), [("skip", "Saltar")])]
        if field == "cliente.nif":
            return [B(_t(u, "¿NIF/DNI del cliente? Si es un particular y no lo tienes, pulsa «No tiene».",
                         "NIF/DNI del client? Si és un particular i no el tens, polsa «No en té»."), [("skip", _t(u, "No tiene", "No en té"))])]
        kind, i = field.split(":")
        it = d["partidas"][int(i)]
        name = it["concepto"] + (f" ({nlu.estancia_extra(it)})" if nlu.estancia_extra(it) else "")
        if kind == "precio":
            un = nlu.UNIT_LABEL.get(it["unidad"], it["unidad"])
            return [T(_t(u, f"¿A cuánto cobras «{name}»? (precio por {un})", f"A quant cobres «{name}»? (preu per {un})"))]
        un = nlu.UNIT_LABEL.get(it["unidad"])
        return [T(_t(u, f"¿Cuántos {un} son de «{name}»?", f"Quants {un} són de «{name}»?"))]
    u["state"] = "DRAFT"
    u.pop("ask", None)
    return [B(summary(d), [("confirm", "✅ Sí, generar"), ("edit", "✏️ Corregir"), ("cancel", "❌ Cancelar")])]


def _price_groups(d, idxs):
    """Agrupa partidas sin precio que son el mismo trabajo (paredes del salón y de las habitaciones = un precio)."""
    groups: dict[str, list[int]] = {}
    for i in idxs:
        it = d["partidas"][i]
        keys = nlu.tarifa_keys(it)
        groups.setdefault(keys[0] if keys else f"_{nlu.fold(it['concepto'])}", []).append(i)
    return list(groups.values())


def _ask_prices(u, idxs):
    d = u["draft"]
    groups = _price_groups(d, idxs)
    u["state"], u["ask"], u["ask_groups"] = "ASK", "precios", groups
    lines = []
    for n, g in enumerate(groups, 1):
        it = d["partidas"][g[0]]
        extra = nlu.estancia_extra(it)
        others = [d["partidas"][i]["concepto"] for i in g[1:]]
        lines.append(f"{n}. {it['concepto']}{' (' + extra + ')' if extra else ''}"
                     f"{' · también: ' + ', '.join(others) if others else ''} → €/"
                     f"{nlu.UNIT_LABEL.get(it['unidad'], it['unidad'])}")
    if len(groups) == 1:
        return [T(_t(u, f"💶 ¿A cuánto lo cobras?\n{lines[0][3:]}\n\nDime solo el precio, por ejemplo «7» o «6,50».",
                     f"💶 A quant ho cobres?\n{lines[0][3:]}\n\nDis-me només el preu, per exemple «7» o «6,50»."))]
    eje = ", ".join(["7", "8", "60", "12", "35"][: len(groups) - 1]) + " y " + ["9", "10", "45", "5", "14"][len(groups) % 5]
    return [T(_t(u, "💶 ¿A cuánto cobras cada cosa? Dímelo en este orden, por audio o escrito:\n\n" + "\n".join(lines) +
                 f"\n\nPor ejemplo: «{eje}». También vale «las paredes a 7 y los techos a 8».",
                 "💶 A quant cobres cada cosa? Dis-m'ho en este orde, per àudio o escrit:\n\n" + "\n".join(lines) +
                 f"\n\nPer exemple: «{eje}». També val «les parets a 7 i els sostres a 8»."))]


def _answer_prices(u, text):
    d, groups = u["draft"], u.get("ask_groups", [])
    nt = nlu.normalize(text)
    learned = []
    # Trozo a trozo: "los techos a 8 y las paredes a 7" (por nombre) o "7, 8 y 60" (en orden), o mezclado.
    pids = [d["partidas"][g[0]].get("partida_id") for g in groups]
    gkeys = [set(nlu.concept_key(d["partidas"][g[0]]["concepto"])[2:].split()) for g in groups]
    done: dict[int, float] = {}
    carry = None
    for seg in re.split(r",|;| y | luego | despues | ademas ", nt):
        p = nlu._match_partida(seg)
        nums = re.findall(r"\d+(?:\.\d+)?", seg)
        if not nums:
            carry = p or carry  # "las paredes, a 7"
            continue
        p = p or carry
        carry = None
        k = next((n for n, pid in enumerate(pids) if p and pid == p["id"] and n not in done), None)
        sw = set(nlu.concept_key(seg)[2:].split())
        if k is None and sw:  # por su nombre: "lo de encintar a 3"
            k = next((n for n, kw in enumerate(gkeys) if n not in done and kw and sw & kw), None)
        if k is None:
            k = next((n for n in range(len(groups)) if n not in done), None)
        if k is not None:
            done[k] = float(nums[-1])
    if not done:
        return [T(_t(u, "No he pillado ningún precio 🤔. Dime solo los números en orden, por ejemplo «7, 8 y 60».",
                     "No he pillat cap preu 🤔. Dis-me només els números en orde, per exemple «7, 8 i 60»."))]
    for k, val in done.items():
        for i in groups[k]:
            d["partidas"][i]["precio_unitario"], d["partidas"][i]["total"] = val, None
    for g in groups:
        it = d["partidas"][g[0]]
        if it.get("precio_unitario") is not None and _learn_price(u, it, it["precio_unitario"]):
            learned.append(it["concepto"])
    u.pop("ask_groups", None)
    extra = [T(_t(u, "👍 Apuntado. La próxima vez te propongo estos precios (siempre los podrás cambiar).",
                  "👍 Apuntat. La pròxima vegada et propose estos preus (sempre els podràs canviar)."))] if learned else []
    return extra + _set_draft(u, d, d["tipo"], keep=d)


def _answer(u, text, bid, f):
    d, field = u["draft"], u.get("ask", "")
    if field == "precios":
        return _answer_prices(u, text)
    if field.startswith("cliente."):
        k = field.split(".")[1]
        nt = nlu.normalize(text)
        if bid == "skip" or f in SKIP or _raw(text) in SKIP:
            d.setdefault("_skip", []).append(field)
        elif k != "direccion" and (nlu._match_partida(nt) or re.search(r"\d+\s*(m2|ml|metros|euros)|^(quita|iva|cambia|pon)\b", nt)):
            # no responde a la pregunta: es una corrección del borrador
            return _set_draft(u, nlu.interpret(text, _tarifas(u), draft=d), d["tipo"], keep=d)
        elif k == "direccion" and re.search(r"\b(?:nif|cif|dni|nie|cfs?)(?:es|s)?[a-z]?\b", nt) and (nif_val := _extract_nif(text)):
            d["cliente"]["nif"] = nif_val
        elif k == "nif":
            nif_val = _extract_nif(text)
            if not nif_val:
                return [B(_t(u, "Eso no parece un NIF/CIF (8 números y letra, o letra + 7 números + letra/número). ¿Me lo repites?",
                             "Això no pareix un NIF/CIF (8 números i lletra, o lletra + 7 números + lletra/número). M'ho repetixes?"),
                          [("skip", _t(u, "No tiene", "No en té"))])]
            d["cliente"][k] = nif_val
        else:
            val = text.strip()
            d["cliente"][k] = val.title() if k == "nombre" else val
            if k == "nombre":
                documentos.completar_cliente(u, d["cliente"])
        return _set_draft(u, d, d["tipo"], keep=d)
    m = re.search(r"\d+(?:\.\d+)?", nlu.normalize(text))
    if not m:
        return [T(_t(u, "Dime solo el número, por favor 🙂", "Dis-me només el número, per favor 🙂"))]
    kind, i = field.split(":")
    it = d["partidas"][int(i)]
    val = float(m.group(0))
    extra = []
    if kind == "precio":
        it["precio_unitario"], it["total"] = val, None
        if _learn_price(u, it, val):
            extra.append(T(_t(u, "👍 Me lo apunto como tu precio para la próxima vez.", "👍 M'ho apunte com el teu preu per a la pròxima vegada.")))
    else:
        if val <= 0:
            return [T(_t(u, "La cantidad tiene que ser mayor que 0 🙂", "La quantitat ha de ser major que 0 🙂"))]
        it["cantidad"] = val
        it.pop("_falta_cantidad", None)
    return extra + _set_draft(u, d, d["tipo"], keep=d)


def summary(d: dict) -> str:
    c = d["cliente"]
    L = [f"📋 *{d['tipo'].capitalize()}* — revisa que esté bien:", "", f"👤 {c['nombre']}"]
    if c.get("nif"):
        L.append(f"🪪 {c['nif']}")
    if c.get("direccion"):
        L.append(f"📍 {c['direccion']}")
        if d.get("_dir_original"):
            L.append(f"    _(lo he corregido con el callejero; había entendido «{d['_dir_original']}»)_")
    L.append("")
    for i, it in enumerate(d["partidas"], 1):
        est = f" – {nlu.estancia_extra(it)}" if nlu.estancia_extra(it) else ""
        q = f"{it['cantidad']:g}".replace(".", ",")
        mark = " _(tu precio habitual)_" if it.get("_precio_guardado") else ""
        if it["unidad"] == "pa":
            L.append(f"{i}. {it['concepto']}{est} = *{nlu.money(it['importe'])}*")
            continue
        L.append(f"{i}. {it['concepto']}{est}\n    {q} {nlu.UNIT_LABEL.get(it['unidad'], it['unidad'])} × "
                 f"{nlu.money(it['precio_unitario'])}{mark} = *{nlu.money(it['importe'])}*")
    if d.get("cuota_descuento"):
        L += ["", f"Descuento: -{nlu.money(d['cuota_descuento'])}"]
    L += ["", f"Base: {nlu.money(d['base'])}", f"IVA {d['iva']:g}%: {nlu.money(d['cuota_iva'])}"]
    if d.get("retencion"):
        L.append(f"Retención IRPF {d['retencion']:g}%: -{nlu.money(d['cuota_retencion'])}")
    L.append(f"*TOTAL: {nlu.money(d['total'])}*")
    if d.get("importe_anticipo"):
        L.append(f"Anticipo al aceptar: {nlu.money(d['importe_anticipo'])}")
    if d["iva"] == 21:
        L += ["", "💡 Si es la vivienda de un particular con más de 2 años, puede ir al 10% de IVA: dime «IVA 10»."]
    L += ["", "¿Está todo bien?"]
    return "\n".join(L)


def _generate(u):
    if _missing(u):
        return _next_step(u)
    try:
        d = documentos.emitir(u)
    except documentos.Error as e:
        return [T("⏳ " + _t(u, e.es, e.ca))] + (_pay_msg(u) if e.codigo == "plan_caducado" else [])
    did = d["id"]
    pdf = docs_gen.make_pdf(u, d)
    btns = [(f"excel:{did}", "📊 Excel")]
    if d["tipo"] == "presupuesto":
        btns.append((f"to_invoice:{did}", "🧾 Pasar a factura"))
    btns.append(("new", "📝 Otro presupuesto"))
    return [D(pdf, f"{d['tipo'].capitalize()} {d['numero']} · {nlu.money(d['total'])}"),
            B("Aquí lo tienes ✅. Reenvíaselo al cliente directamente desde este chat.", btns)]


def _to_invoice(u, doc, forzar=False):
    if doc["tipo"] != "presupuesto":
        return [T(_t(u, "Eso ya es una factura.", "Això ja és una factura."))]
    if not documentos.activo(doc):
        v = doc.get("sustituido_por")
        return [T(_t(u, f"Este presupuesto ya se corrigió: ahora vale {v}.",
                     f"Este pressupost ja es va corregir: ara val {v}."))]
    ya = None if forzar else documentos.factura_de(u["id"], doc)
    if ya:
        return [B(_t(u, f"⚠️ {doc['numero']} ya está facturado en {ya['numero']} ({nlu.money(ya['total'])}). ¿Hago otra factura?",
                     f"⚠️ {doc['numero']} ja està facturat en {ya['numero']} ({nlu.money(ya['total'])}). Faig una altra factura?"),
                  [(f"otra_factura:{doc['id']}", _t(u, "Sí, hacer otra", "Sí, fer-ne una altra"))])]
    documentos.aparcar(u)
    d = documentos.borrador_desde(doc, "factura")
    return [T(_t(u, f"🧾 Preparo la factura a partir del presupuesto {doc['numero']}.",
                 f"🧾 Prepare la factura a partir del pressupost {doc['numero']}."))] + _set_draft(u, d, "factura")


def _reopen_doc(u, doc):
    documentos.aparcar(u)
    d = documentos.borrador_desde(doc, "corregir")
    nombre = (doc.get("cliente") or {}).get("nombre") or "cliente"
    if doc["tipo"] == "factura":  # una factura emitida no se toca: se corrige con otra que la rectifica
        aviso = _t(u, f"✏️ Corrijo la factura {doc['numero']} ({nombre}). Saldrá una factura rectificativa que la sustituye.",
                   f"✏️ Corregisc la factura {doc['numero']} ({nombre}). Eixirà una factura rectificativa que la substituïx.")
    else:
        aviso = _t(u, f"✏️ Abro de nuevo {doc['tipo']} {doc['numero']} ({nombre}) para que añadas o cambies lo que necesites.",
                   f"✏️ Torne a obrir el pressupost {doc['numero']} ({nombre}) perquè afiges o canvies el que necessites.")
    return [T(aviso)] + _set_draft(u, d, doc["tipo"])


# ---------------------------------------------------------------- listados y pago


def _list_docs(u):
    docs = [x for x in store.list_docs(u["id"], 20) if documentos.activo(x)][:8]
    if not docs:
        return [B("Todavía no tienes documentos. ¡Mándame un audio y hacemos el primero!", MENU)]
    lines = ["📂 *Tus últimos documentos:*", ""]
    for x in docs:
        lines.append(f"• {x['numero']} · {x['cliente'].get('nombre')} · {nlu.money(x['total'])}")
    btns = [(f"pdf:{x['id']}", x["numero"][:20]) for x in docs[:3]]
    return [B("\n".join(lines) + "\n\nPulsa uno para recibir el PDF o escribe «factura del P-2026-0001».", btns)]


def _list_prices(u):
    t = _tarifas(u)
    if not t:
        return [T("💶 Aún no tengo precios tuyos. Cada pintor cobra distinto, así que no me invento ninguno: "
                  "la primera vez que me dictes un trabajo sin precio te lo pregunto y me lo apunto.\n\n"
                  "También puedes decírmelos ya: «pon el metro de pared a 7 euros», «el techo a 8»…")]
    lines = ["💶 *Tus precios* (te los propongo cuando no me dices precio; siempre los revisas antes):", ""]
    names = u.get("tarifas_nombres", {})
    seen = set()
    for k, v in t.items():
        if k.startswith("c:"):  # con sus palabras
            nm = names.get(k, {"n": k[2:].capitalize(), "u": "m2"})
            if nlu.fold(nm["n"]) not in seen:
                seen.add(nlu.fold(nm["n"]))
                lines.append(f"• {nm['n']}: {nlu.money(v)}/{nlu.UNIT_LABEL.get(nm['u'], nm['u'])}")
    cat = {p["id"]: p for p in nlu.vocab()["partidas"]}
    named = {(nlu._match_partida(nlu.normalize(names[k]["n"])) or {}).get("id") for k in t if k.startswith("c:") and k in names}
    for k, v in t.items():  # precios guardados antes solo por tipo de trabajo (sin sus palabras)
        if k in cat and k not in named:
            nombre = "Solo la habitación, sin decir el trabajo" if cat[k].get("generica") else cat[k]["nombre"]
            lines.append(f"• {nombre}: {nlu.money(v)}/{nlu.UNIT_LABEL[cat[k]['unidad']]}")
    lines += ["", "Para cambiar uno dime, por ejemplo: «pon el techo a 9 euros»."]
    return [T("\n".join(lines))]


def _pay_msg(u):
    if config.PAYMENT_LINK:
        url = f"{config.PAYMENT_LINK}?client_reference_id={u['id']}"
    else:
        url = f"{config.BASE_URL}{seguridad.firmar('/pago/' + u['id'], 72)}"
    plan = u.get("plan", {})
    estado = "✅ Plan activo" if plan.get("status") == "activo" else \
        f"🎁 Prueba gratis hasta el {time.strftime('%d/%m/%Y', time.localtime(plan.get('hasta', 0)))}"
    return [T(f"{estado}.\n\nPlan PresuBot: {config.PRICE_EUR_MONTH} €/mes, sin permanencia. Presupuestos y facturas ilimitados.\n\n"
              f"💳 Paga aquí (tarjeta, Apple Pay o Google Pay): {url}")]


def mark_paid(uid: str) -> None:
    u = store.get_user(uid)
    u["plan"] = {"status": "activo", "hasta": time.time() + 31 * 86400}
    store.save_user(u)
    store.push_outbox(uid, [B("✅ ¡Pago recibido! Tu plan está activo. Gracias por confiar en PresuBot 🎨", MENU)])
