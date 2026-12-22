"""Entender lo que dicta el profesional y convertirlo en un borrador estructurado.

Dos motores con la misma salida:
  - LLM local (Qwen vía API compatible OpenAI) -> mejor con frases libres, dialectos y correcciones.
  - Reglas + vocabulario del sector -> sin modelo, rápido, para demo y como red de seguridad.
Después, `finalize()` aplica las tarifas del usuario, calcula importes y detecta lo que falta.
"""
import copy
import difflib
import json
import re
import unicodedata
from functools import lru_cache

import httpx

from . import config

# ---------------------------------------------------------------- vocabulario


@lru_cache
def vocab(sector: str = config.SECTOR) -> dict:
    return json.loads((config.ROOT / "sectores" / f"{sector}.json").read_text(encoding="utf-8"))


def fold(s: str) -> str:
    """Minúsculas sin tildes, conservando la longitud (para alinear posiciones)."""
    return "".join(unicodedata.normalize("NFD", c)[0] for c in s.lower())


_UNITS = {
    "cero": 0, "un": 1, "uno": 1, "una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6,
    "siete": 7, "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12, "trece": 13, "catorce": 14,
    "quince": 15, "dieciseis": 16, "diecisiete": 17, "dieciocho": 18, "diecinueve": 19, "veinte": 20,
    "veintiun": 21, "veintiuno": 21, "veintiuna": 21, "veintidos": 22, "veintitres": 23, "veinticuatro": 24,
    "veinticinco": 25, "veintiseis": 26, "veintisiete": 27, "veintiocho": 28, "veintinueve": 29,
    "treinta": 30, "cuarenta": 40, "cincuenta": 50, "sesenta": 60, "setenta": 70, "ochenta": 80, "noventa": 90,
    "cien": 100, "ciento": 100, "doscientos": 200, "doscientas": 200, "trescientos": 300, "trescientas": 300,
    "cuatrocientos": 400, "quinientos": 500, "quinientas": 500, "seiscientos": 600, "setecientos": 700,
    "ochocientos": 800, "novecientos": 900,
}


_UNIT_WORDS = {"mil", "euro", "euros", "metro", "metros", "m2", "ml", "metre", "metres", "hora", "horas"}


def words_to_digits(t: str) -> str:
    """'treinta y cinco metros' -> '35 metros'; 'mil doscientos' -> '1200'. Trabaja sobre texto plegado."""
    toks = re.findall(r"\w+|\W+", t)
    out, i = [], 0
    while i < len(toks):
        w = toks[i]
        nw0 = _next_word(toks, i)
        if w == "mil" or (w in _UNITS and not (w in ("un", "una") and nw0 not in _UNITS and nw0 not in _UNIT_WORDS)):
            total, cur, j = 0, 0, i
            nw = _next_word(toks, i)
            if 1 <= _UNITS.get(w, 0) <= 9 and nw in _UNITS and _UNITS[nw] % 10 == 0 and 10 <= _UNITS[nw] <= 90:
                # "seis cincuenta" (precio hablado) -> 6.50
                out.append(f"{_UNITS[w]}.{_UNITS[nw]:02d}")
                i = toks.index(nw, i + 1) + 1
                continue
            while j < len(toks):
                tok = toks[j]
                if tok in _UNITS:
                    v = _UNITS[tok]
                    # solo se suman piezas de un mismo número: 200+50, 30+5, 100+20. "8 60" son dos números.
                    if cur and not ((cur % 100 == 0 and v < 100) or (cur % 10 == 0 and cur % 100 and v < 10)):
                        break
                    cur += v
                elif tok == "mil":
                    total += (cur or 1) * 1000
                    cur = 0
                elif tok in _MULT:  # "dos cents" -> 200
                    cur = (cur or 1) * _MULT[tok]
                elif tok == "y" and _next_word(toks, j) in _UNITS and cur % 10 == 0 and cur % 100 \
                        and _UNITS[_next_word(toks, j)] < 10:
                    pass  # "treinta y cinco", pero no "ocho y sesenta"
                elif tok.isspace():
                    pass
                else:
                    break
                j += 1
            while j > i and toks[j - 1].isspace():
                j -= 1
            out.append(str(total + cur))
            i = j
            continue
        out.append(w)
        i += 1
    s = "".join(out)
    s = re.sub(r"\b(\d+) y medio\b", lambda m: f"{m.group(1)}.5", s)
    s = re.sub(r"\b(\d+) (m2|ml|metros|metro) y medio\b", lambda m: f"{m.group(1)}.5 {m.group(2)}", s)
    s = re.sub(r"\b(\d+) con (\d{1,2})\b", lambda m: f"{m.group(1)}.{m.group(2)}", s)
    s = re.sub(r"(\d),(\d)", r"\1.\2", s)  # 6,5 -> 6.5
    s = re.sub(r"(\d)\.(\d{3})\b(?!\.)", r"\1\2", s)  # 1.200 -> 1200
    return s


def _next_word(toks, i):
    for t in toks[i + 1:]:
        if not t.isspace():
            return t
    return ""


@lru_cache
def langs() -> dict:
    """Packs de idioma (idiomas/*.json): valenciano/catalán hoy; gallego, euskera… se añaden igual."""
    out = {}
    for f in sorted((config.ROOT / "idiomas").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        out[d["idioma"]] = d
        _UNITS.update({fold(k): n for k, n in d.get("numeros", {}).items()})
        _MULT.update({fold(k): n for k, n in d.get("multiplicadores", {}).items()})
    return out


_MULT: dict[str, int] = {}


@lru_cache
def _maps() -> tuple[list, dict]:
    """(frases regex en orden, mapa palabra->forma canónica) combinando idiomas + sector."""
    v, frases, words = vocab(), [], {}
    for d in langs().values():
        frases += list(d.get("frases", {}).items())
        words.update({fold(k): w for k, w in d.get("palabras", {}).items()})
    frases += list(v["frases"].items())
    for d in v.get("idiomas", {}).values():
        words.update({fold(k): w for k, w in d.items()})
    words.update({fold(k): w for k, w in v["correcciones"].items()})
    return frases, words


def answers(kind: str) -> set[str]:
    """Respuestas cortas en otros idiomas ('d'acord', 'deixa-ho'…), plegadas."""
    return {fold(x) for d in langs().values() for x in d.get("respuestas", {}).get(kind, [])}


def normalize(text: str) -> str:
    """Texto plegado + idiomas/dialectos -> forma canónica + correcciones del sector + números en cifras."""
    langs()
    frases, words = _maps()
    t = re.sub(r"(?<=[^\W\d_])-(?=[^\W\d_])", " ", text.lower())  # vint-i-cinc, pintar-ho
    for pat, rep in frases:
        t = re.sub(pat, rep, t)
    t = re.sub(r"\w+", lambda m: words.get(fold(m.group(0)), m.group(0)), t)
    t = words_to_digits(fold(t))
    t = re.sub(r"[^\S\n]+", " ", t)  # espacios a uno, pero los saltos de línea separan trabajos en un mensaje escrito
    return re.sub(r" ?\n[\s]*", "\n", t).strip()


# ---------------------------------------------------------------- utilidades


def money(x: float) -> str:
    s = f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{s} €"


UNIT_LABEL = {"m2": "m²", "ml": "m", "ud": "ud", "h": "h", "global": "global", "pa": "global"}

_NUM = r"(\d+(?:\.\d+)?)"
_STOP_NAME = {"el", "la", "los", "las", "un", "una", "que", "mi", "su", "pintar", "quitar", "hacer", "alisar",
              "lacar", "barnizar", "arreglar", "presupuesto", "factura", "obra", "vivienda", "todo", "toda"}


def _num(s: str) -> float:
    return float(s)


# ---------------------------------------------------------------- motor de reglas


def _match_partida(seg: str) -> dict | None:
    v = vocab()
    for p in v["partidas"]:
        for k in sorted(p["claves"], key=len, reverse=True):
            if re.search(rf"\b{re.escape(k)}\b", seg):
                return p
    return None


def _estancias(seg: str) -> list[str]:
    v = vocab()
    found = []
    for k in sorted(v["estancias"], key=len, reverse=True):
        if re.search(rf"\b{re.escape(k)}\b", seg) and not any(fold(f) .find(k) >= 0 for f in found):
            found.append(v["estancias"][k])
    return found


def _parse_segment(seg: str) -> dict | None:
    item = {"partida_id": None, "concepto": None, "estancia": None, "cantidad": None, "unidad": None,
            "precio_unitario": None, "total": None}
    # precio: "a 7 euros (el metro)" = unitario; "por 300 euros" / "300 euros en total" = total
    m = re.search(rf"\ba\s+{_NUM}\s*euros(?:\s+(?:el|la|al|cada|por)\s+\w+)?", seg) or \
        re.search(rf"\ba\s+{_NUM}\s+(?:el|la|cada|por)\s+(?:metro|m2|ml|unidad|ud|una|uno|hora)\b", seg) or \
        re.search(rf"\ba\s+{_NUM}\b(?!\s*(?:m2|ml|metros?|mts|m\b|unidades|uds?|horas?|h\b|manos|capas|%|de\b))", seg)
    if m:
        item["precio_unitario"] = _num(m.group(1))
        # "passadís 15 m2, tot a 5,50": el precio vale también para lo anterior que no lo tenía
        item["_todo"] = bool(re.search(r"\b(?:todo|toda|todos|todas|tot|tots|totes)\s*$", seg[: m.start()]))
        seg = seg[: m.start()] + " " + seg[m.end():]
    else:
        m = re.search(rf"(?:\bpor\s+|\btodo\s+)?{_NUM}\s*euros(?:\s+(?:en total|todo|el total|total))?", seg)
        if m:
            item["total"] = _num(m.group(1))
            # "pintar-lo 6 euros" (sin "a" ni "por"): con una cifra pequeña es el precio del metro, no el total
            item["_suelto"] = m.group(0).strip() == f"{m.group(1)} euros" and item["total"] <= 50
            seg = seg[: m.start()] + " " + seg[m.end():]

    p = _match_partida(seg)
    est = _estancias(seg)
    # "3 habitaciones de 12 m2"
    m = re.search(rf"{_NUM}\s+(habitaciones|dormitorios|cuartos|banos|despachos)\s+de\s+{_NUM}\s*(m2|metros|m)?\b", seg)
    if m:
        a, b = _num(m.group(1)), _num(m.group(3))
        item["cantidad"], item["unidad"] = a * b, "m2"
        est = [f"{int(a)} {vocab()['estancias'].get(m.group(2), m.group(2)).lower()} de {b:g} m²"]
    else:
        m = re.search(rf"{_NUM}\s*(m2|ml|metros|metro|mts|m|unidades|uds|ud|horas|h)\b", seg)
        if m:
            u = m.group(2)
            item["cantidad"] = _num(m.group(1))
            item["unidad"] = {"m2": "m2", "ml": "ml", "unidades": "ud", "uds": "ud", "ud": "ud", "horas": "h", "h": "h"}.get(u)
            if item["unidad"] is None:  # "metros" a secas: lineal si la partida se mide en ml
                item["unidad"] = "ml" if p and p["unidad"] == "ml" else "m2"
        else:
            # número suelto, pero no "3 dormitorios" / "dos pisos" (eso cuenta estancias, no metros)
            rooms = "|".join(re.escape(k) for k in vocab()["estancias"]) + "|oficinas|plantas|pisos|manos|capas|de"
            md = re.search(rf"\b{_NUM}\s+de\s+(?:la |las |los |el )?(\w+)", seg)  # "95 de paredes", "80 de techo"
            m = (md if md and _match_partida(md.group(2)) else None) or re.search(rf"{_NUM}\s+(?:\w+\s+)?(puertas?|radiadores?|ventanas?|persianas?|rejas?|armarios?)\b", seg) or \
                re.search(rf"\b{_NUM}\b(?!\s+(?:{rooms})\b)", seg)
            if m:
                item["cantidad"] = _num(m.group(1))

    if not p and not item["cantidad"] and not item["total"] and (item["precio_unitario"] is None or not est):
        return None
    if not p and (est or item["cantidad"]):
        p = next(x for x in vocab()["partidas"] if x.get("generica"))
    if p:
        item["partida_id"], item["concepto"] = p["id"], p["nombre"]
        item["unidad"] = item["unidad"] or p["unidad"]
    item["estancia"] = " y ".join(est) if est else None
    item["_tiene_clave"] = bool(_match_partida(seg))
    alz = re.search(rf"\b{_ALZADA_O_PINTURA}\b\s*$|^(?:y\s+)?{_ALZADA_O_PINTURA}\b", seg.strip())
    if alz and item["total"] is not None and not item["cantidad"]:
        item["unidad"], item["cantidad"] = "pa", 1.0
    if item.pop("_suelto", False) and item["unidad"] in ("m2", "ml") and (item["cantidad"] or item["_tiene_clave"]):
        item["precio_unitario"], item["total"] = item["total"], None
    return item


def _split(t: str) -> list[str]:
    # "a 7, 8 y 9 euros" es una lista de precios (uno por trabajo): no se corta por las comas ni la "y"
    t = re.sub(r"\ba \d+(?:\.\d+)?(?:\s*(?:,|\by\b)\s*\d+(?:\.\d+)?)+(?=\s*euros|\s*$|\s*[.;\n])",
               lambda m: m.group(0).replace(",", " \x01 ").replace(" y ", " \x02 "), t)
    parts = re.split(r"[;\n]|(?<!\d)\.|\.(?!\d)|,| y luego| luego | ademas | tambien | aparte | despues | aparte de eso |"
                     r"(?<=\beuros) y |(?<=\bm2) y |(?<=\bml) y |(?<=\bmetros) y ", t)
    out = []
    for part in parts:
        out.extend(x for x in re.split(r" y (?=(?:\w+ ){0,3}?(?:\d|el |la |los |las |els |les |o |os |as |un |una |quitar|pintar|lacar|esmaltar|barnizar|alisar|tratar|arreglar|reparar|proteger|limpiar))", part))
    return [re.sub(r"\s*\x01\s*", ", ", s).replace(" \x02 ", " y ").strip() for s in out if s and s.strip()]


# verbos y muletillas que cortan un nombre: "a don Julián lijar...", "para Pepe quiere pintar..."
_NAME_BREAK = set("""lijar pintar quitar hacer alisar lacar barnizar arreglar rascar raspar picar tapar poner cambiar limpiar
sanear reparar esmaltar tratar dar quiere quieren quiero queria vol vull volen necesita necessita necesito pues bueno eh
vale mira oye tio quillo chacho acho maño nano xe home ho aupa ene pa para pal que""".split())


# tras "Para María, no ..." estas palabras indican una negación, no "no, Mari Carmen" (autocorrección del nombre)
_NOT_NAME = set("""cal hay hace hi se es fa tiene te lleva porta me li le lo la ho les queda toca falta sera son
estan esta tienen fan cap hem hemos vamos van val vale""".split())


def _extract_client(raw: str) -> dict:
    # Sobre el texto original (no traducido): nombres y direcciones se quedan como los dijo ("carrer Major").
    t = re.sub(r"\bpal\b", "para el", re.sub(r"\bpa['’]?\s", "para ", raw.lower()))
    t = re.sub(r"^\W*pero a\b", "per a", t)  # "Per a Maria..." mal oído como "Pero a María..." (al principio)
    cli = {"nombre": None, "direccion": None, "nif": None, "telefono": None}
    caps = {fold(w) for w in re.findall(r"\b[A-ZÁÉÍÓÚÑÀÈÒÇÜ][^\W\d_]*", raw)}
    L = "a-zñáéíóúüàèòïç·"
    titles = (r"(?:(?:el|la|en|na|a|o)\s+)?(?:(?:se[nñ]or|se[nñ]ora|senyor|senyora|sr|sra|don|do[nñ]a|dona|cliente|clienta|"
              r"client)\.?\s+)?")
    trig = r"cliente|clienta|client|para|per a|per al|a nombre de|a nom de|de parte de|se llama|es diu|" \
           r"a(?=\s+(?:don|do[nñ]a|dona|se[nñ]or|se[nñ]ora|senyor|senyora|sr|sra)\b)"
    for m in re.finditer(rf"\b(?:{trig})\s+(?:(?:es|és)\s+)?{titles}([{L}]+(?:\s+[{L}]+){{0,3}})", t):
        words = []
        org = m.group(1).split()[0] in ("comunidad", "comunitat", "bar", "restaurante", "restaurant", "hotel", "colegio",
                                         "col·legi", "farmacia", "farmàcia", "taller", "asociacion", "asociación", "associació")
        for w in m.group(1).split():
            if org and fold(w) in ("de", "del", "la", "el", "dels"):
                words.append(w)
                continue
            if fold(w) in _NAME_BREAK and words:
                break
            nw_ = normalize(w)
            if words and (fold(w) == "c" or nw_ in vocab()["estancias"] or _match_partida(nw_) or not org and
                          fold(words[0]) in caps and fold(w) not in caps):
                break  # "Carmen Lopez c/ Mayor", "Amparo cuina...", "Lola encintar..." (el nombre iba en mayúscula)
            if fold(w) in {"en", "de", "del", "que", "con", "amb", "y", "i", "calle", "carrer", "avenida", "avinguda", "plaza",
                           "placa", "para", "per", "por", "a", "al", "su", "el", "la", "els", "les", "no", "ni", "cal", "nomes",
                           "només", "si", "sí", "pero"} and words:
                break
            words.append(w)
        while words and fold(words[-1]) in ("de", "del", "la", "el", "dels", "d'"):  # "Comunitat de Veïns del [carrer]"
            words.pop()
        first = normalize(words[0]) if words else ""
        if words and first not in _STOP_NAME and fold(words[0]) not in _STOP_NAME and first not in vocab()["estancias"] \
                and not _match_partida(first):
            end = m.start(1) + len(" ".join(words))
            fix = re.match(rf"[\s.…,]*(?:no|digo|perd[oó]n|mejor dicho)[\s.…,]+(?:la |el |na |en |don |do[nñ]a )?([{L}]{{3,}})", t[end:])
            if fix and fix.group(1) not in _STOP_NAME and fold(fix.group(1)) not in _STOP_NAME | _NAME_BREAK | _NOT_NAME:
                words = [fix.group(1)]
            cli["nombre"] = " ".join(w if w in ("de", "del", "la", "el") else w.capitalize() for w in words)
            break
    if not cli["nombre"]:  # "comunidad de vecinos Los Pinos, fachada..." al principio, sin "para"
        m = re.match(rf"^\W*((?:comunidad|comunitat)\s+(?:de\s+)?(?:vecinos|propietarios|veïns|veins|propietaris)"
                     rf"(?:\s+[{L}]+){{0,4}})", t)
        if m:
            ws = []
            for w in m.group(1).split():
                if len(ws) >= 2 and (_match_partida(normalize(w)) or normalize(w) in vocab()["estancias"]):
                    break
                ws.append(w)
            cli["nombre"] = " ".join(w if w in ("de", "del", "la", "el", "los", "las") else w.capitalize() for w in ws)
    if not cli["nombre"]:  # euskera: "Mikel jaunarentzat", "Anerentzat" (= para ...)
        m = re.search(rf"\b([{L}]{{3,}}) (?:jaunarentzat|andrearentzat|jaunari|andreari)\b", t) or \
            re.search(rf"\b([{L}]{{3,}}?)(?:ren|en)tzat\b", t)
        if m and fold(m.group(1)) not in _STOP_NAME:
            cli["nombre"] = m.group(1).capitalize()
    m = re.search(r"\b((?:calle|c/|carrer|avenida|avinguda|avda\.?|av\.|plaza|pla[çc]a|paseo|passeig|camino|cam[ií]|"
                  r"carretera|urbanizaci[oó]n?|urb\.|barrio|barri|ronda|traves[ií]a|travessia|pol[ií]gono|pol[ií]gon)\s+"
                  r"[^,;\n]+?" + _ADDR_NUM.replace("atico", "[aá]tico") +
                  r")(?=,|;|\n|\.\s|\.$|$|\s+[yi]\s+(?:hay|hi ha|son|són|pintar|quitar|llevar|el|la)\b|"
                  r"\s+(?:hay|hi ha|son|són|que)\s|\s+(?:a\s+fecha|con\s+fecha|fecha|por\s+los?\s+trabajos?|por\s+trabajos?|seg[uú]n)\b)", t)
    if m:
        raw_addr = re.sub(r"\s+a$", "", m.group(1).strip(), flags=re.I) if re.match(r"\s+fecha\b", t[m.end():]) else m.group(1).strip()
        cli["direccion"] = re.sub(r"\b(\w)", lambda x: x.group(1).upper(), raw_addr, count=0)
        for w in (" De ", " Del ", " La ", " El ", " D'", " Dels "):
            cli["direccion"] = cli["direccion"].replace(w, w.lower())
    m = re.search(r"\b(\d{8}[a-z]|[xyz]\d{7}[a-z]|[abcdefghjnpqrsuvw]\d{7}[0-9a-j])\b", t)
    if m:
        cli["nif"] = m.group(1).upper()
    m = _TEL_RX.search(raw)
    if m:
        cli["telefono"] = re.sub(r"\D", "", m.group("tel"))[-9:]
    return cli


# "teléfono 612 34 56 78", "su móvil es el 612345678", "+34 612-345-678": 9 cifras que empiezan por 6, 7, 8 o 9
_TEL_RX = re.compile(
    r"(?:\b(?:y\s+|i\s+)?(?:(?:el|su|mi|la|seu|seua)\s+)*(?:tel[eéè]f(?:ono?)?|tel|tlfn?o?|tf|m[oóò][vb]il|whatsapp|wasap)\b\.?\s*"
    r"(?:de\s+contacto\s*)?(?:es|és)?\s*(?:el\s+)?[:\s]*)?"
    r"(?<![\d.,])(?P<tel>(?:(?:\+|00)34[\s.-]?)?[6-9](?:[\s.-]?\d){8})(?![\d]|[.,]\d|\s*(?:€|euros|m2|m²|metros))", re.I)
_NIF_RX = re.compile(
    r"(?:\b(?:con\s+|amb\s+|y\s+|i\s+)?(?:(?:el|su|la)\s+)*(?:nif|dni|cif|nie)\b\s*(?:es|és)?\s*(?:el\s+)?[:\s]*)?"
    r"\b(?:\d{8}[\s-]?[a-z]|[xyz][\s-]?\d{7}[\s-]?[a-z]|[abcdefghjnpqrsuvw][\s-]?\d{7}[0-9a-j])\b", re.I)


def _strip_contacto(text: str) -> str:
    """Quita teléfono y NIF: identifican al cliente, no son metros."""
    return _NIF_RX.sub(" ", _TEL_RX.sub(" ", text))


# ---------------------------------------------------------------- descuento y anticipo

_PCT = r"(?:%|(?:por|per)\s*(?:ciento|cent|100)\b)"
_DTO = r"(?:descuento|descompte|rebaja(?:le|r)?|rebaixa(?:li)?|desconto)"
_ANT = (r"(?:anticipo|adelanto|avance|bestreta|paga y senal|paga i senyal|senal|senyal|por adelantado|per avancat|"
        r"a la firma|al empezar|al comenzar|al comencar|al aceptar|a cuenta)")
_VAL = rf"(\d+(?:\.\d+)?)\s*({_PCT}|euros?)"
_LINK = r"(?:\s+(?:de|del|un|una|el|d|la|en|como|com|per|por|hazle|ponle|fes li|es|son))*\s*"


def _extract_condicion(t: str, kw: str) -> tuple[dict | None, str]:
    """("10 % de descuento" | "descuento de 50 euros" | "sin descuento") -> ({"tipo","valor"} o None, texto sin eso).
    tipo: "pct" | "eur" | "no" (quitarlo). Trabaja sobre texto normalizado."""
    m = re.search(rf"\b(?:sin|sense|quita(?:le|r)?|lleva(?:li)?|elimina|borra)\s+(?:el\s+|la\s+|ningun\s+)?{kw}\b", t)
    if m:
        return {"tipo": "no", "valor": 0}, t[: m.start()] + " " + t[m.end():]
    m = re.search(rf"\bla\s+(?:mitad|meitat)\s+(?:{_LINK})?{kw}\b|\b{kw}\s+(?:de\s+)?la\s+(?:mitad|meitat)\b", t)
    if m:
        return {"tipo": "pct", "valor": 50.0}, t[: m.start()] + " " + t[m.end():]
    pre = r"(?:\b(?:y|con|amb|i|mas|menos|hazle|hacerle|haz|aplica(?:le)?|ponle|pon|pide(?:le)?|fes-?li|posa-?li|un|una|el|le hago|"\
          r"hacemos|descuentale|quiero|que pague)\s+)*"
    for rx in (rf"{pre}\b{_VAL}{_LINK}{kw}\b", rf"{pre}\b{kw}{_LINK}{_VAL}"):
        m = re.search(rx, t)
        if m:
            tipo = "eur" if m.group(2).startswith("euro") else "pct"
            val = float(m.group(1))
            if tipo == "pct" and not 0 < val <= 100:
                return None, t
            return {"tipo": tipo, "valor": val}, t[: m.start()] + " " + t[m.end():]
    return None, t


def _condiciones(t: str) -> tuple[dict | None, dict | None, str]:
    dto, t = _extract_condicion(t, _DTO)
    ant, t = _extract_condicion(t, _ANT)
    return dto, ant, t


def _extract_iva(t: str) -> float | None:
    m = re.search(r"\biva\s*(?:del?\s+|al?\s+)?(\d{1,2})\b", t) or re.search(r"\b(\d{1,2})\s*(?:%|por\s*(?:ciento|100))\s+(?:de\s+|d\s+)?iva\b", t)
    return float(m.group(1)) if m and m.group(1) in ("0", "4", "10", "21") else None


_MONTHS = {
    "enero": 1, "gener": 1, "febrero": 2, "febrer": 2, "marzo": 3, "marc": 3, "abril": 4,
    "mayo": 5, "maig": 5, "junio": 6, "juny": 6, "julio": 7, "juliol": 7, "agosto": 8, "agost": 8,
    "septiembre": 9, "setembre": 9, "octubre": 10, "noviembre": 11, "novembre": 11,
    "diciembre": 12, "desembre": 12,
}


_DATE_RX_NUM = re.compile(
    r"\b(?:(?:y\s+)?(?:a|con|de)?\s*(?:la\s+)?)?fecha\s+(?:es\s+)?(?:el\s+|del?\s+)?(\d{1,2})\s*(?:/|-|\s+del?\s+)\s*(\d{1,2})\s*(?:/|-|\s+del?\s+)\s*(\d{2,4})\b",
    re.I,
)
_DATE_RX_WORD = re.compile(
    r"\b(?:(?:y\s+)?(?:a|con|de)?\s*(?:la\s+)?)?(?:fecha\s+(?:es\s+)?(?:el\s+|del?\s+)?)?(\d{1,2})\s+de\s+([a-z]+)(?:\s+(?:de|del)\s+(\d{4}))?\b",
    re.I,
)


def _extract_fecha(raw: str) -> str | None:
    """Extrae una fecha explícita ('a fecha del 3 del 12 de 2026', 'la fecha es el 3 del 12 de 2026', '03/12/2026', '3 de diciembre de 2026')."""
    from datetime import date
    t = fold(raw)
    m = _DATE_RX_NUM.search(t) or re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None
    m = _DATE_RX_WORD.search(t)
    if m and m.group(2) in _MONTHS:
        d, mo = int(m.group(1)), _MONTHS[m.group(2)]
        y = int(m.group(3)) if m.group(3) else date.today().year
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None
    return None


def _strip_fecha(t: str) -> str:
    """Quita cláusulas de fecha para que 'la fecha es el 3 del 12 de 2026' nunca se confunda con una partida."""
    t = _DATE_RX_NUM.sub(" ", t)
    t = re.sub(r"\b\d{1,2}[/-]\d{1,2}[/-]20\d{2}\b", " ", t)
    t = _DATE_RX_WORD.sub(lambda m: " " if m.group(2) in _MONTHS else m.group(0), t)
    return t


_IVA_CLAUSE_RX = re.compile(
    r"\b(?:(?:mas|con|y)\s+)?(?:un\s+)?(?:\d{1,2}\s*(?:%|por\s*(?:ciento|100))\s+(?:de\s+)?iva\b|iva\s*(?:del?\s+|al?\s+)?\d{1,2}\b\s*(?:%|por\s*(?:ciento|100))?)",
    re.I,
)


def _strip_iva(t: str) -> str:
    """Quita cláusulas de IVA ('más 10% de IVA', 'IVA del 10%') para que el 10 nunca se tome como 10 m²."""
    return _IVA_CLAUSE_RX.sub(" ", t)


def _extract_lump_sum(raw: str, cli: dict) -> list[dict]:
    """Fallback para trabajos a precio cerrado / partida alzada sin medidas:
    'por los trabajos de pintura realizados en el patio de luces según presupuesto. El precio es 495 (euros)'."""
    t_norm = _strip_fecha(normalize(raw))
    t_no_iva = _strip_iva(t_norm)
    mp = re.search(
        r"\b(?:el\s+)?(?:precio(?:\s+(?:de\s+los?\s+trabajos?|trabajos?|total))?\s*(?:es|son|de)|"
        r"importe(?:\s+(?:es|de))|total(?:\s+(?:es|de)))\s+(\d+(?:\.\d+)?)(?:\s*euros?)?\b",
        t_no_iva,
    ) or re.search(
        r"\b(?:por\s+(?:un\s+(?:importe|total)\s+de)?|son|cuesta)\s+(\d+(?:\.\d+)?)\s*euros?\b",
        t_no_iva,
    ) or re.search(r"\b(\d+(?:\.\d+)?)\s*euros?\b", t_no_iva)
    price = float(mp.group(1)) if mp and float(mp.group(1)) > 0 else None

    # Buscar descripción explícita: "por los trabajos de..." o "por pintar..."
    mc = re.search(
        r"\bpor\s+((?:los\s+)?(?:trabajos?|treballs?|pintar|pintura|lacar|reparaci[oó]n|saneamiento|alisar|obras?)[^.\n]+)",
        raw,
        re.I,
    )
    if price is None and not mc:
        return []
    if mc:
        concepto = re.sub(r"^(?:los|las|el|la|els|les)\s+", "", mc.group(1).strip(" ,;."), flags=re.I)
    else:
        # Limpiar cabecera de petición, cliente, dirección, fecha y precio
        concepto = raw
        concepto = re.sub(r"^\s*(?:necesito que me hagas|hazme|quiero|preparame|prepárame|dame|factura|presupuesto|pressupost)\b[^,.\n]*?(?:\bpara\b)?", "", concepto, flags=re.I)
        if cli.get("nombre"):
            concepto = re.sub(re.escape(cli["nombre"]), "", concepto, flags=re.I)
        if cli.get("direccion"):
            concepto = re.sub(re.escape(cli["direccion"]), "", concepto, flags=re.I)
        concepto = re.sub(r"\b(?:a|con)?\s*fecha\s+[^,.\n]+", "", concepto, flags=re.I)
        concepto = re.sub(r"\b(?:el\s+)?(?:precio|importe|total)[^.\n]*?\d+[^.\n]*", "", concepto, flags=re.I)
        concepto = re.sub(r"\b(?:m[aá]s|con)?\s*(?:un\s+)?iva\b.*$", "", concepto, flags=re.I)
        concepto = re.sub(r"\s+", " ", concepto).strip(" ,;.-")

    # Recortar cualquier frase de precio, IVA o "%" suelto que quedara pegado al concepto
    concepto = re.sub(r"[.,;\s]*\b(?:el\s+)?(?:precio|importe|total)\b.*$", "", concepto, flags=re.I)
    concepto = re.sub(r"[.,;\s]*\b(?:m[aá]s|con)?\s*(?:un\s+)?iva\b.*$", "", concepto, flags=re.I)
    concepto = re.sub(r"[.,;\s]*\bpor\s+\d+(?:[.,]\d+)?\s*(?:euros?|€).*$", "", concepto, flags=re.I)
    concepto = re.sub(r"\s*%\s*$", "", concepto).strip(" ,;.")
    if not concepto or len(concepto) < 4:
        concepto = "Trabajos de pintura según presupuesto"
    concepto = concepto[:1].upper() + concepto[1:]

    return [{
        "partida_id": None,
        "concepto": concepto,
        "estancia": None,
        "cantidad": 1.0,
        "unidad": "pa",
        "precio_unitario": price,
        "total": price,
        "_clase": None,
    }]


# número y piso tras el nombre de la calle: ", 74 bajo b", " n 5, 3º 2ª", " numero 12 puerta 4"
_ADDR_NUM = (r"(?:\s*,?\s*(?:n[º°o]?\.?\s*|num\.?\s*|numero\s+)?\d{1,4}[a-z]?\b"
             r"(?:[\s,]+(?:bajos?|entresuelo|atico|piso|planta|puerta|pta\.?|esc(?:alera)?|izq(?:uierda)?|dcha|"
             r"derecha|n[º°o]?|\d{1,2}[ºª]?|[a-h])\b)*)?")
_ADDR_NORM = re.compile(
    r"\b(?:calle|c/|avenida|avda|plaza|paseo|camino|carretera|urbanizacion|barrio|ronda|travesia|poligono)\s+.*?"
    + _ADDR_NUM +
    r"(?=,|;|\n|\.\s|\.$|$|\s+y\s+(?:hay|son|pintar|quitar|lacar|el|la|los|las)\b|\s+(?:hay|son|que)\s)")
# "no hay que quitar el gotelé", "sin quitar el gotelé": lo negado no es una partida
_NEG = re.compile(r"\b(?:no|sin|ni)\b.*$")
# "4 por 3 metros" = 12 m2
_DIMS = re.compile(r"\b(\d+(?:\.\d+)?)\s*(?:m|metros)?\s*(?:\bpor\b|x)\s*(\d+(?:\.\d+)?)\b(?!\s*euros)")


def _drop_negated(seg: str) -> str:
    """Quita de 'no/sin' hasta el trabajo negado; lo que viene detrás (precio, medida) se queda."""
    m = _NEG.search(seg)
    if not m:
        return seg
    tail, end = m.group(0), None
    for p in vocab()["partidas"]:
        for k in p["claves"]:
            km = re.search(rf"\b{re.escape(k)}\b", tail)
            if km and (end is None or km.end() > end):
                end = km.end()
    if end is None:
        pre = seg[: m.start()]
        if re.search(r"\b\w+(?:ar|er|ir)(?:lo|la|los|las|le)\b|\b(?:lo|la|los|las|ho)\b|^(?:no|ni)\s+se\s+\w+", tail):
            last = None
            for p in vocab()["partidas"]:
                for k in p["claves"]:
                    for km in re.finditer(rf"\b{re.escape(k)}\b", pre):
                        if last is None or km.start() > last[0]:
                            last = (km.start(), km.end())
            if last:
                return (pre[: last[0]] + " " + pre[last[1]:]).strip()
        return seg
    return (seg[: m.start()] + " " + tail[end:]).strip()


# ---------------------------------------------------------------- concepto con las palabras del pintor
# No hay catálogo visible: cada trabajo sale en el documento como lo dijo él, en su idioma ("Treure el gotelé del
# passadís"). El vocabulario del sector solo sirve por dentro para entender la frase (qué es trabajo, medida o precio).

_TOK = re.compile(r"\d+(?:[.,]\d+)?|[^\W_]+(?:['’·-][^\W_]+)*|[^\w\s]")
_MEASURE = {"m2", "ml", "metro", "metros", "mts", "m", "unidades", "unidad", "uds", "ud", "horas", "hora", "h", "euros",
            "euro", "eur", "€", "%", "x", "cuadrados", "cuadrado", "lineales", "lineal", "quadrats", "lineals", "manos"}
_GLUE_BEFORE = {"a", "de", "por", "unos", "unas", "son", "sobre", "aproximadamente", "mas", "menos", "x", "que", "como",
                "unos", "en", "total", "todo", "toda", "cada", "al", "per"}
_GLUE_BEFORE_UNIT = {"el", "la", "los", "las", "lo"}
_GLUE_AFTER = {"de", "del", "en", "total", "todo", "toda", "cada", "uno", "una", "cuadrados", "lineales", "mas", "menos",
               "aproximadamente", "o", "asi"}
_EDGE = {"y", "e", "i", "eta", "que", "de", "del", "a", "al", "el", "la", "los", "las", "lo", "en", "con", "por", "para",
         "todo", "toda", "total", "tambien", "mas", "o", "u", "un", "una", "unos", "unas", "l", "els", "les", "os", "as",
         "pues", "bueno", "vale", "mira", "oye", "luego", "despues", "ademas", "aparte", "eh", "es", "son", "hay"}
# muletillas y arranques que no son el trabajo ("pues mira, vull...", "presupuesto para...", "behar dut..."), en
# cualquier idioma (formas plegadas o ya normalizadas)
_LEAD = set("""quiero queria quiere quieren necesito necesita necesitan hay tengo tienes tiene hace falta hacer haz pon
ponme ponle apunta apuntame anota presupuesto factura para mira oye bueno pues vale venga entonces ahora aqui eso esto
anade anademe anadele agrega agregale incluye suma mete afegix afegeix primero segundo otra otro cosa bien vull volem vol voldria necessite necessito necessita cal hi ha fer fes posa apunta
doncs be xe home quillo nano tio chacho acho mano illo eh ehm em este quero teño tes ten pois logo despois enton agora
tamen behar dut nahi gero baita orain beraz eta ere bai ba""".split())
# trozos de números compuestos que, sueltos, no se traducen ("hogeita hamar" = 30)
_NUM_PART = {"hogeita", "berrogeita", "hirurogeita", "laurogeita", "ta"}
_ARTICLE = {"el", "la", "los", "las", "lo", "l", "els", "les", "o", "os", "as", "un", "una", "unos", "unas", "en", "na"}
_PUNCT_NOSPACE = set(",.;:!?)»”")


@lru_cache(maxsize=4096)
def _tok_norm(tok: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\d+(?:\.\d+)?|[^\W_]+", normalize(tok)))


def _is_num(w: str) -> bool:
    return bool(re.fullmatch(r"\d+(?:[.,]\d+)?", w))


def _raw_tokens(text: str) -> tuple[list, list]:
    """Tokens del texto original + lista (palabra normalizada, índice del token) para alinear segmentos."""
    toks = [(m.group(0), m.start(), m.end()) for m in _TOK.finditer(text)]
    norm = []
    for i, (tok, _, _) in enumerate(toks):
        if re.fullmatch(r"[^\w]", tok):
            continue
        for w in _tok_norm(tok.replace(",", ".") if _is_num(tok) else tok):
            norm.append((w, i))
    return toks, norm


def _align(seg: str, norm: list, cursor: int) -> tuple[tuple[int, int] | None, int]:
    """Qué tokens del texto original corresponden a un segmento ya normalizado (en orden, desde cursor)."""
    sw = re.findall(r"\d+(?:\.\d+)?|[^\W_]+", seg)
    window = norm[cursor: cursor + 3 * len(sw) + 15]
    if not sw or not window:
        return None, cursor
    blocks = [b for b in difflib.SequenceMatcher(None, [w for w, _ in window], sw, autojunk=False).get_matching_blocks()
              if b.size]
    if not blocks:
        return None, cursor
    # nos quedamos con el primer grupo de coincidencias seguidas (evita palabras sueltas que caen lejos)
    a0, a1 = blocks[0].a, blocks[0].a + blocks[0].size
    for b in blocks[1:]:
        if b.a - a1 > 6:
            break
        a1 = b.a + b.size
    return (window[a0][1], window[a1 - 1][1]), cursor + a1


def _concept_from(toks: list, text: str, span: tuple[int, int] | None, cli: dict | None = None) -> str | None:
    if not span:
        return None
    idx = list(range(span[0], span[1] + 1))
    kind, nw = {}, {}
    for i in idx:
        tok = toks[i][0]
        ws = _tok_norm(tok.replace(",", ".") if _is_num(tok) else tok)
        nw[i] = ws[0] if ws else fold(tok)  # "pintar-lo" -> "pintar" (no el pronombre)
        if re.fullmatch(r"[^\w]", tok):
            kind[i] = "p"
        elif ws and all(_is_num(w) or w in _NUM_PART for w in ws):
            kind[i] = "n"
        elif ws and all(_is_num(w) or w in _MEASURE for w in ws):
            kind[i] = "u"
        else:
            kind[i] = "w"
    gone = {i for i in idx if kind[i] in "nu"}
    words = [i for i in idx if kind[i] != "p"]
    changed = True
    while changed:  # "a quatre euros el metre", "de 20 metros", "300 euros en total": el pegamento de la medida
        changed = False
        for n, i in enumerate(words):
            if i in gone:
                continue
            nxt = words[n + 1] if n + 1 < len(words) else None
            prv = words[n - 1] if n else None
            if nxt in gone and (nw[i] in _GLUE_BEFORE or nw[i] in _GLUE_BEFORE_UNIT and kind.get(nxt) == "u") or \
                    prv in gone and nw[i] in _GLUE_AFTER:
                gone.add(i)
                changed = True
    keep = [i for i in idx if i not in gone]
    colon = [n for n, i in enumerate(keep) if toks[i][0] == ":"]
    if colon:  # "pinta-ho tot: el menjador..." -> lo concreto va detrás de los dos puntos
        keep = keep[colon[-1] + 1:] or keep[: colon[-1]]
    # fuera muletillas del principio ("pues mira, vull treure..." -> "treure..."); lo demás, tal cual lo dijo
    while keep and (kind[keep[0]] == "p" or nw[keep[0]] in _EDGE or nw[keep[0]] in _LEAD
                    or fold(toks[keep[0]][0]) in _LEAD) and not re.match(
                        r"(?:mano\s+de\s+obra|ma\s+d['’]obra)\b", fold(text[toks[keep[0]][1]:])):
        keep.pop(0)
    while keep and (kind[keep[-1]] == "p" and toks[keep[-1]][0] not in ")»”" or nw[keep[-1]] in _EDGE):
        keep.pop()
    if not keep:
        return None
    out, prev = "", None
    for i in keep:
        tok = toks[i][0]
        if prev is None:
            out = tok
        elif i == prev + 1:
            out += text[toks[prev][2]: toks[i][1]] + tok
        else:
            out += ("" if tok in _PUNCT_NOSPACE else " ") + tok
        prev = i
    out = re.sub(r"\s+", " ", out)
    out = re.sub(r"\s*,(\s*,)+", ",", out).strip(" ,;:")
    out = re.sub(r"[,\s]*\b(?:iva|i va|y va)\b.*$", "", out, flags=re.I)  # "...i va del deu" = el IVA, no el trabajo
    if cli and cli.get("nombre"):  # "pintar el salón para Pepe": el cliente no es parte del trabajo
        out = re.sub(rf"\s*\b(?:para|per a|per|a nombre de|a nom de|de)?\s*(?:(?:el|la|en|na|don|doña|dona|sr|sra|"
                     rf"señor|señora|senyor|senyora)\.?\s+)?{re.escape(cli['nombre'])}\b", "", out, flags=re.I).strip(" ,")
    if cli and cli.get("direccion"):
        out = re.sub(re.escape(cli["direccion"]), "", out, flags=re.I).strip(" ,")
    while True:  # lo que quede colgando al principio tras quitar el cliente ("de pintar el salón")
        m = re.match(r"([^\W\d_]+)[\s,]+", out)
        if not m or fold(m.group(1)) not in _EDGE | _LEAD or re.match(r"mano\s+de\s+obra", fold(out)):
            break
        out = out[m.end():]
    return (out[:1].upper() + out[1:]) if out else None


def _room_phrase(concepto: str) -> str | None:
    """"Llevar el gotelé del menjador" -> "el menjador" (el lugar tal y como lo dijo, para el trabajo que lo hereda)."""
    rooms = vocab()["estancias"]
    toks = re.findall(r"[^\W\d_]+(?:['’][^\W\d_]+)?", concepto)
    for n, tok in enumerate(toks):
        if any(w in rooms for w in _tok_norm(tok)):
            prep = fold(toks[n - 1]) if n else ""
            art = {"del": "el", "dels": "els", "al": "el"}.get(prep)
            if art:
                return f"{art} {' '.join(toks[n:])}"
            if prep in _ARTICLE and n >= 1:
                return " ".join(toks[n - 1:])
            return " ".join(toks[n:])
    return None


def concept_key(concepto: str) -> str:
    """Clave del precio de un trabajo dicho con sus palabras: sin lugar, artículos ni números, en forma canónica
    ("Treure el gotelé del passadís" y "quitar el gotelé del salón" -> "c:quitar gotele")."""
    v = vocab()
    rooms = {w for k in v["estancias"] for w in k.split()}
    ws = [w for w in re.findall(r"[^\W\d_]+", normalize(concepto or ""))
          if w not in _EDGE and w not in _ARTICLE and w not in rooms and w not in _MEASURE and len(w) > 1]
    ws = [w for w in ws if w not in {"del", "de", "con", "sin", "y", "o", "su", "sus", "mi"}]
    return "c:" + " ".join(ws) if ws else ""


def tarifa_keys(it: dict) -> list[str]:
    """Dónde se guarda/busca su precio: primero el trabajo como lo llama él ("c:quitar gotele"); además su clase
    interna si es un trabajo reconocido, o si solo dijo el lugar ("el salón, 30 metros"). Un trabajo nuevo que no
    conocemos ("encintar marcos") nunca hereda el precio de otro."""
    k = concept_key(it.get("concepto"))
    cls = it["_clase"] if "_clase" in it else it.get("partida_id")
    if not cls and not k:
        cls = it.get("partida_id")
    return [x for x in (k, cls) if x]


def estancia_extra(it: dict) -> str:
    """El lugar solo se añade aparte si no lo dijo ya dentro del concepto."""
    est = it.get("estancia") or ""
    if not est:
        return ""
    if re.search(r"\d", est):  # "3 habitaciones de 12 m²" es un detalle que no está en el concepto
        return est
    con = normalize(it.get("concepto") or "")
    rooms = [k for k in sorted(vocab()["estancias"], key=len, reverse=True) if re.search(rf"\b{re.escape(k)}\b", con)]
    names = {fold(vocab()["estancias"][k]) for k in rooms}
    parts = [p for p in re.split(r"\s+y\s+|,\s*", est) if p]
    return "" if parts and all(fold(p) in names or any(fold(p).find(n) >= 0 for n in names) for p in parts) else est


# ---------------------------------------------------------------- mensajes escritos

_ABREV = {"ptas": "puertas", "pta": "puerta", "hab": "habitación", "habs": "habitaciones", "hbt": "habitación",
          "rad": "radiador", "rads": "radiadores", "uds": "unidades", "ud": "unidad", "tb": "también", "tmb": "también",
          "q": "que", "xq": "porque", "pq": "porque", "hab.": "habitación", "dorm": "dormitorio", "dormit": "dormitorio"}
_UNIT_PER = {"m2": "el metro", "m²": "el metro", "m": "el metro", "metro": "el metro", "ml": "el metro", "ud": "la unidad",
             "u": "la unidad", "unidad": "la unidad", "uni": "la unidad", "h": "la hora", "hora": "la hora"}


def escrito(text: str) -> str:
    """Un mensaje escrito como se escribe en WhatsApp -> como se diría ("40€/m2" -> "a 40 euros el metro",
    listas con guiones, "+", "ptas", "Rosa: ..."). En un audio transcrito no cambia nada."""
    t = text.replace("\r", "")
    t = re.sub(r"(?m)^\s*(?:[-*•·]|\d+[.)])\s+", "", t)  # viñetas y listas numeradas
    t = t.replace("m²", "m2").replace("M²", "m2")
    # "45€/ud", "a 6,50 €/m2", "40 €/u" -> precio unitario
    t = re.sub(r"(?:\ba\s+)?(\d+(?:[.,]\d+)?)\s*(?:€|eur(?:os)?)\s*/\s*(m2|m|ml|metro|ud|u|unidad|uni|h|hora)\b",
               lambda m: f"a {m.group(1)} euros {_UNIT_PER[m.group(2).lower()]}", t, flags=re.I)
    t = re.sub(r"(\d)\s*€", r"\1 euros", t).replace("€", " euros")
    t = re.sub(r"\b(\d+(?:[.,]\d+)?)\s*m\.(?=\s|$)", r"\1 metros.", t)  # "30 m." -> metros
    t = re.sub(r"\s+\+\s+", ", ", t)  # "4 puertas a 45 + 2 radiadores"
    t = re.sub(r"(\d)\s*[x×]\s*(\d)", r"\1 por \2", t)  # "4x3"
    t = re.sub(r"\bx\s+(?=\d+(?:[.,]\d+)?\s*euros)", "por ", t, flags=re.I)  # "120m2 x 1500€"
    t = re.sub(r"^\s*x\s+a\s+", "para ", t, flags=re.I)  # "x a Julián" (= para)
    t = re.sub(r"\b[\w.]+\b", lambda m: _ABREV.get(m.group(0).lower(), m.group(0)) if not m.group(0)[0].isdigit() else m.group(0), t)
    t = _alzadas(t)
    # "Rosa: 4 puertas..." / "toni: lacar..." -> el nombre del cliente va delante con dos puntos
    t = re.sub(r"^\s*([^\W\d_]{2,}(?:\s+[^\W\d_]{2,})?)\s*:\s*", lambda m: m.group(0) if fold(m.group(1)) in
               {"presupuesto", "pressupost", "factura", "cliente", "client", "obra", "trabajos", "treballs", "nota"}
               else f"para {m.group(1)}, ", t)
    # "Pepa 3 habitacions..." -> nombre propio en mayúscula delante de una cifra, que no es un trabajo ni un lugar ni un verbo de orden
    _CMD_START = {"anade", "anadir", "agrega", "agregar", "pon", "poner", "suma", "sumar", "incluye", "incluir",
                  "mete", "meter", "quita", "quitar", "cambia", "cambiar", "borra", "borrar", "elimina", "eliminar",
                  "cobra", "cobrar", "afegix", "afegeix", "posa", "lleva", "treu", "factura", "presupuesto"}
    m = re.match(r"^\s*([A-ZÁÉÍÓÚÑÀÈÒÇ][a-záéíóúñàèòïüç]+)\s+(?=\d)", t)
    if m:
        nw = normalize(m.group(1))
        fw = fold(m.group(1))
        if not (_match_partida(nw) or nw in vocab()["estancias"] or nw in _LEAD or nw in _EDGE or fw in _CMD_START or nw in _CMD_START):
            t = f"para {m.group(1)}, " + t[m.end():]
    return t


# lo que se apunta por un importe y no por metros ("50 de pintura y 300 de mano de obra")
_ALZADA = (r"(?:mano\s+de\s+obra|m[aà]\s+d['’]obra|materiales?|materials?|desplazamientos?|despla[cç]aments?|andamios?|bastides?|"
           r"dietas?|transporte|transport|protecci[oó]n(?:es)?|limpieza final)")
_ALZADA_O_PINTURA = _ALZADA[:-1] + r"|pinturas?)"


def _alzadas(t: str) -> str:
    """"300 de mano de obra", "mano de obra 300" -> "mano de obra por 300 euros" (importe, no metros)."""
    n = r"(?P<n>\d[\d.,]*\d|\d|[^\W\d_]+(?:\s+(?:y|i)\s+[^\W\d_]+)?)"

    def before(m):
        num, pre = m.group("n"), ""
        if not re.fullmatch(r"\d+(?:\.\d+)?", normalize(num)) and re.search(r"\s(?:y|i)\s", num):
            pre, sep, num = re.split(r"(\s(?:y|i)\s)", num, maxsplit=1)  # "...obra y cincuenta de materiales"
            pre += sep
        return f"{pre}{m.group('x')} por {num} euros" if re.fullmatch(r"\d+(?:\.\d+)?", normalize(num)) else m.group(0)

    t = re.sub(rf"\b{n}\s+(?:euros|eur)\s+(?:de|en|per a|para)\s+(?:la\s+)?(?P<x>{_ALZADA_O_PINTURA})\b(?!\s+(?:de|del|a|en)\s)", before, t, flags=re.I)
    t = re.sub(rf"\b{n}\s+(?:de|en)\s+(?:la\s+)?(?P<x>{_ALZADA})\b", before, t, flags=re.I)
    return re.sub(rf"\b(?P<x>{_ALZADA_O_PINTURA})\s*[:=]?\s+(?P<n>\d[\d.,]*\d|\d)(?:\s*(?:euros|eur)\b)?"
                  r"(?!\s*(?:€|m2|m²|ml|m\b|metros?|metres?|uds?|unidades|%|horas?|hores|h\b|por\b|x\s*\d))", before, t, flags=re.I)


def parse_rules(text: str) -> dict:
    text = escrito(text)
    cli_full = _extract_client(text)
    text = _strip_contacto(text)
    t = normalize(text)
    iva = _extract_iva(t)
    dto, ant, t = _condiciones(t)
    # fuera dirección, códigos postales, fechas e IVA: "10% de IVA" o "fecha 3 del 12" no son m²
    t = _ADDR_NORM.sub(" ", t)
    t = _strip_fecha(t)
    t = _strip_iva(t)
    t = re.sub(r"\b[0-5]\d{4}\b", " ", t)
    t = _DIMS.sub(lambda m: f"{float(m.group(1)) * float(m.group(2)):g}", t)
    # "tres habitaciones de doce, o sea treinta y seis": la cuenta repetida no es otra medida
    t = re.sub(r"(\d[^,.;]*?)[,.\s]*\b(?:o sea|es decir)\s+(?:unos?\s+)?\d+(?:\.\d+)?(?:\s*(?:m2|ml|metros))?",
               r"\1", t)
    items, last = [], None
    pending_ctx, ctx_span = "", None
    toks, norm = _raw_tokens(text)
    cursor = 0
    cli = cli_full
    segs = [s for s in (_drop_negated(x) for x in _split(t)) if s]
    # "los techos del salon, 30 metros": trabajo sin medida + medida sin trabajo -> un solo segmento
    merged, i = [], 0
    while i < len(segs):
        s = segs[i]
        nxt = segs[i + 1] if i + 1 < len(segs) else None
        ps, pn = _match_partida(s), (_match_partida(nxt) if nxt else None)
        if nxt and ps and not re.search(r"\d", s) and re.search(r"\d", nxt) and not re.match(r"(?:(?:y|pues|vale|todo|tot) )?a\s+\d", nxt) \
                and (pn is None or pn["id"] == ps["id"]) and not _estancias(nxt):
            s, i = s + " " + nxt, i + 1
        merged.append(s)
        i += 1
    for seg in merged:
        span, cursor = _align(seg, norm, cursor)
        if re.search(r"\b(?:iva|cliente|clienta|calle|avenida|plaza|a nombre de)\b", seg) and not _match_partida(seg) \
                and not re.search(r"\d+\s*(?:m2|ml|metros)", seg):
            continue
        # "a 7 y 8 euros" tras "salón 30 m, techo 30 m": un precio para cada uno, en orden
        mm = re.match(rf"^(?:y |pues |vale )?a\s+{_NUM}((?:\s*(?:,|y)\s*\d+(?:\.\d+)?)+)\s*(?:euros?\b.*)?$", seg)
        if mm:
            nums = [_num(mm.group(1))] + [_num(x) for x in re.findall(r"\d+(?:\.\d+)?", mm.group(2))]
            free = [x for x in items if x["precio_unitario"] is None and x["total"] is None]
            if len(free) >= len(nums):
                for x, n in zip(free[-len(nums):], nums):
                    x["precio_unitario"] = n
                continue
        it = _parse_segment(pending_ctx + " " + seg if pending_ctx else seg)
        if it is None:
            mp = re.match(rf"^(?:y |pues |vale )?(?:(?:todo|toda|todos|todas|tot|tots|totes) )?a\s+{_NUM}(?:\s*euros?\b|"
                          rf"\s+(?:el|la|cada|por)\s+(?:metros?|m2|ml|unidad|ud|una|uno|puerta|hora)\b|\s*$)", seg)
            if mp and items and items[-1]["precio_unitario"] is None and items[-1]["total"] is None:
                # "el salón 30 metros, a 7 euros"; con "todo" vale para todo lo que no tenía precio
                todo = re.search(r"\b(?:todo|toda|todos|todas|tot|tots|totes)\b", seg)
                for x in (items if todo else items[-1:]):
                    if x["precio_unitario"] is None and x["total"] is None:
                        x["precio_unitario"] = _num(mp.group(1))
                continue
            # sin trabajo ni cantidad: se lo pasamos como contexto a lo siguiente ("el salon y el comedor 40 m2")
            if _estancias(seg):
                pending_ctx = (pending_ctx + " " + seg).strip()
                ctx_span = ctx_span or span
            continue
        if it["partida_id"] is None and it["cantidad"] is None and it["total"] is not None and items \
                and items[-1]["precio_unitario"] is None and items[-1]["total"] is None and not _estancias(seg):
            items[-1]["total"] = it["total"]  # "la fachada, 140 metros, por 2000 euros": el total es de lo anterior
            continue
        used_ctx, pending_ctx = bool(pending_ctx), ""
        if used_ctx and ctx_span and span:
            span = (ctx_span[0], span[1])
        ctx_span = None
        it["_span"] = span
        prev = next((x for x in items if x["partida_id"] == it["partida_id"] and x["cantidad"] is None
                     and x["total"] is None and (used_ctx or not x["estancia"] or not it["estancia"]
                                                 or x["estancia"] == it["estancia"])), None)
        if prev and it["cantidad"] is not None and it["_tiene_clave"]:
            # "pintar las puertas de la cocina, tres puertas a 30": es la misma partida, ahora con medida
            prev["cantidad"] = it["cantidad"]
            prev["precio_unitario"] = it["precio_unitario"] if it["precio_unitario"] is not None else prev["precio_unitario"]
            if prev["estancia"] and it["estancia"] and it["estancia"] not in prev["estancia"]:
                prev["estancia"] = f"{prev['estancia']} y {it['estancia']}"  # "las puertas de la cocina y el aseo"
            prev["estancia"] = prev["estancia"] or it["estancia"]
            continue
        waiting = [x for x in items if x["cantidad"] is None and x["total"] is None and x["unidad"] in ("m2", "ml")]
        if waiting and it["cantidad"] is not None and (not it["_tiene_clave"] or it["partida_id"] == "paredes"
                                                       and not re.search(r"\b(pintar|pared|paredes)\b", seg)):
            # "pintar el techo y las paredes, todo son 200 metros": la medida final es para lo que no la tenía
            for x in waiting:
                x["cantidad"] = it["cantidad"]
                if it["precio_unitario"] is not None:
                    x["precio_unitario"] = it["precio_unitario"]
            continue
        if it["precio_unitario"] is not None and it["cantidad"] is None and items:
            # "a 6.50 el metro las paredes": precio para partidas ya dichas
            targets = [x for x in items if x["partida_id"] == it["partida_id"]] if it["_tiene_clave"] else [items[-1]]
            for x in targets:
                x["precio_unitario"], x["total"] = it["precio_unitario"], None
            if targets:
                continue
        if it["cantidad"] is None and it["total"] is None and it["precio_unitario"] is None and any(
                x["partida_id"] == it["partida_id"] and (not it["estancia"] or x["estancia"] == it["estancia"])
                for x in items):
            continue  # "pintura plástica" tras haber dicho ya las paredes: aclara, no es otra partida
        if it["cantidad"] is None and it["total"] is None and last is not None and it["_tiene_clave"] \
                and it["unidad"] in ("m2", "ml") and last["unidad"] in ("m2", "ml"):
            # "quitar el gotelé del pasillo (15 m2) y pintarlo" -> hereda medida y estancia
            it["cantidad"], it["estancia"] = last["cantidad"], it["estancia"] or last["estancia"]
            it["_hereda"] = last
        if it.pop("_todo", False):
            for x in items:
                if x["precio_unitario"] is None and x["total"] is None and x["unidad"] == it["unidad"]:
                    x["precio_unitario"] = it["precio_unitario"]
        items.append(it)
        last = it
    # partidas que ya van dentro de otra dicha en la misma frase ("quitar el gotelé y alisar" = una sola)
    incl = {p["id"]: set(p.get("incluida_en", [])) for p in vocab()["partidas"]}
    keep = []
    for x in items:
        host = next((g for g in items if g["partida_id"] in incl.get(x["partida_id"], ()) and
                     (not x["estancia"] or not g["estancia"] or x["estancia"] == g["estancia"])), None)
        if host is None:
            keep.append(x)
            continue
        hs, xs = host.get("_span"), x.get("_span")
        if hs and xs:  # "quitar el gotelé i allisar": el concepto abarca las dos cosas que dijo
            lo, hi = min(hs[0], xs[0]), max(hs[1], xs[1])
            if not any(o is not host and o is not x and o.get("_span") and lo < o["_span"][0] < hi for o in items):
                host["_span"] = (lo, hi)
        for k in ("cantidad", "precio_unitario", "total"):  # la medida dicha al final era para las dos
            if host[k] is None and x[k] is not None:
                host[k] = x[k]
    items = keep
    for it in items:
        it["_clase"] = it["partida_id"] if it.pop("_tiene_clave", None) else None
        it["concepto"] = _concept_from(toks, text, it.pop("_span", None), cli) or it.get("estancia") or it["concepto"]
    for it in items:  # "llevar el gotelé del menjador i pintar-lo" -> "Pintar el menjador"
        prev = it.pop("_hereda", None)
        m = re.fullmatch(r"([^\W\d_]+?(?:ar|er|ir|re))[-' ]?(?:lo|la|los|las|ho|les|li)", it["concepto"] or "", re.I)
        if m and prev:
            room = _room_phrase(prev.get("concepto") or "")
            if room:
                it["concepto"] = f"{m.group(1)} {room}"
    if not items or (
        len(items) == 1
        and items[0]["cantidad"] is None
        and items[0]["precio_unitario"] is None
        and items[0]["total"] is None
        and re.search(r"\b(?:seg[uú]n\s+presupuesto|trabajos?\s+de\s+pintura|precio\s+(?:es|cerrado))\b", text, re.I)
    ):
        lump = _extract_lump_sum(text, cli)
        if lump:
            items = lump
    return {"cliente": cli, "partidas": items, "iva": iva, "descuento": dto if dto and dto["tipo"] != "no" else None,
            "anticipo": ant if ant and ant["tipo"] != "no" else None, "fecha": _extract_fecha(text),
            "notas": None, "_texto": text, "_motor": "reglas"}


# ---------------------------------------------------------------- motor LLM (Qwen local)

_llm_ok: bool | None = None


def llm_available() -> bool:
    global _llm_ok
    if config.LLM_ENABLED == "off":
        return False
    if _llm_ok is None:
        try:
            httpx.get(config.LLM_BASE_URL.rstrip("/") + "/models", timeout=2,
                      headers={"Authorization": f"Bearer {config.LLM_API_KEY}"}).raise_for_status()
            _llm_ok = True
        except Exception:
            _llm_ok = config.LLM_ENABLED == "on"
    return _llm_ok


def llm_json(system: str, user: str, timeout: float = 90) -> dict:
    r = httpx.post(
        config.LLM_BASE_URL.rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {config.LLM_API_KEY}"},
        json={"model": config.LLM_MODEL, "temperature": 0, "response_format": {"type": "json_object"},
              "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
        timeout=timeout,
    )
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    m = re.search(r"\{.*\}", content, re.S)
    return json.loads(m.group(0) if m else content)


def _system_prompt(tarifas: dict) -> str:
    v = vocab()
    cat = "\n".join(f'- id="{p["id"]}": {p["nombre"]} (unidad {p["unidad"]})' for p in v["partidas"])
    return f"""Eres el asistente de un autónomo de {v['sector']} en España. Recibes lo que dicta (transcrito de un audio de
WhatsApp, puede tener errores de transcripción, faltas de ortografía, jerga del oficio o expresiones de cualquier región
de España) y extraes los datos para un presupuesto o factura. Puede venir en castellano, valenciano/catalán, gallego o
euskera, o mezclando idiomas, y mal escrito (p. ej. "sostre"=techo, "parets"=paredes, "portes"=puertas, "llevar el
gotelé"=quitar el gotelé, "vint-i-cinc"=25, "huit"=8). Nombres y direcciones tal y como los dice (p. ej. "carrer
Major 5").

MUY IMPORTANTE: "concepto" es el trabajo con LAS PALABRAS DEL PROFESIONAL y en SU idioma, sin medidas ni precios
(p. ej. dice "vull treure el gotelé del passadís, quinze metres a quatre euros" -> concepto "Treure el gotelé del
passadís"). No lo traduzcas ni lo cambies por un nombre de catálogo: cada pintor llama a las cosas a su manera.

Clasificación interna (solo para partida_id, nunca para el concepto; si no encaja ninguna, partida_id=null):
{cat}

Reglas:
- Una partida por cada trabajo y estancia. "3 habitaciones de 12 metros" = 36 m2.
- "quitar el gotelé y pintar" son DOS partidas (gotele + paredes) con la misma medida.
- unidad ∈ m2, ml, ud, h, global. "metros" en paredes/techos = m2; en rodapiés/rejas = ml.
- precio_unitario solo si lo dice explícitamente; si no, null (se aplicará su tarifa). Si dice un precio cerrado
  por un trabajo ("por 300 euros"), pon total=300.
- iva: solo si lo menciona (21, 10, 4 o 0); si no, null.
- No inventes datos. Lo que no se diga = null.
Devuelve SOLO JSON con esta forma:
{{"cliente": {{"nombre": str|null, "direccion": str|null, "nif": str|null, "telefono": str|null}},
 "partidas": [{{"partida_id": str|null, "concepto": str|null, "estancia": str|null, "cantidad": number|null,
   "unidad": str|null, "precio_unitario": number|null, "total": number|null}}],
 "iva": number|null, "notas": str|null}}"""


def parse_llm(text: str, tarifas: dict, draft: dict | None = None) -> dict:
    sys_p = _system_prompt(tarifas)
    if draft:
        clean = {k: draft.get(k) for k in ("cliente", "partidas", "iva", "notas")}
        user = (f"Borrador actual:\n{json.dumps(clean, ensure_ascii=False)}\n\nEl profesional pide este cambio:\n«{text}»\n\n"
                "Devuelve el borrador COMPLETO ya corregido (mismo formato). Mantén lo que no se cambia.")
    else:
        user = f"Texto dictado:\n«{text}»"
    data = llm_json(sys_p, user)
    data.setdefault("cliente", {})
    data.setdefault("partidas", [])
    data["_texto"], data["_motor"] = text, "llm"
    return data


# ---------------------------------------------------------------- correcciones sin LLM


def correct_rules(draft: dict, text: str) -> dict:
    d = copy.deepcopy(draft)
    text = escrito(text)
    t = normalize(text)
    iva = _extract_iva(t)
    if iva is not None:
        d["iva"] = iva
    dto, ant, resto = _condiciones(normalize(_strip_contacto(text)))
    for k, v in (("descuento", dto), ("anticipo", ant)):
        if v:
            d[k] = None if v["tipo"] == "no" else v
    if (dto or ant) and not re.search(r"\d", _strip_iva(resto)):
        return d  # "hazle un 10 % de descuento": nada más que cambiar
    # "la 2 ponla como rascar paredes", "lo del gotelé llámalo «rascar gotelé»": el nombre lo decide él
    m = re.search(r"\b(?:p[oó]n(?:lo|la|le)|ll[aá]ma(?:lo|la|le)|c[aá]mbia(?:lo|la|le) (?:por|a)|que (?:ponga|diga|pose)|"
                  r"posa-(?:ho|li)|posa'?l|digues-li|anomena-(?:ho|la|lo))\s+(?:como\s+|com\s+|per\s+)?[«\"'“]?(.+?)[»\"'”]?\s*[.!]?$",
                  text, re.I)
    if m and d["partidas"] and not re.search(r"\d", m.group(1)):
        before = normalize(text[: m.start()])
        n = re.search(r"\b(\d+)\b", before)
        p, est = _match_partida(before), _estancias(before)
        it = (d["partidas"][int(n.group(1)) - 1] if n and 0 < int(n.group(1)) <= len(d["partidas"]) else None) or \
            next((x for x in d["partidas"] if p and x.get("partida_id") == p["id"]), None) or \
            next((x for x in d["partidas"] if est and fold(est[0]) in fold(x.get("estancia") or "")), None) or \
            d["partidas"][-1]
        name = m.group(1).strip()
        it["concepto"], it["_concepto_manual"] = name[:1].upper() + name[1:], True
        return d
    # anclado al inicio: el valenciano "lleva" (= quita) se traduce a "quita", pero "el salón lleva gotelé" no es borrar
    m = re.search(r"^(?:(?:y|oye|vale|pues|ahora|bueno|mira) )?(?:quita|quitame|quitar|elimina|borra|sobra|fuera)\s+"
                  r"(?:la partida de |lo de |el |la |los |las )?(.+)", t)
    # "quitar gotelé, 20 metros a 9": con medida o precio es un trabajo, no una orden de borrar
    if m and not re.search(rf"\bquitar\b.*{_NUM}\s*(?:m2|ml|m|metros|euros|€|horas?|h)\b", t):
        target = m.group(1)
        p = _match_partida(target)
        est = _estancias(target)
        keep = []
        for it in d["partidas"]:
            hit = (p and it.get("partida_id") == p["id"] and (not est or fold(it.get("estancia") or "").find(fold(est[0])) >= 0)) \
                or (not p and est and fold(it.get("estancia") or "").find(fold(est[0])) >= 0)
            tw = [w for w in concept_key(target)[2:].split() if len(w) >= 4]
            if not p and not est and tw:  # un trabajo con su nombre propio: "quita lo de encintar"
                hit = all(w in concept_key(it.get("concepto") or "") for w in tw)
            if not hit:
                keep.append(it)
        d["partidas"] = keep
        return d
    cli = _extract_client(text)
    m = re.search(r"\b(?:el cliente es|la clienta es|cliente|clienta|se llama|a nombre de)\s+(.+)", text, re.I)
    if m and not cli["nombre"]:
        cli["nombre"] = m.group(1).strip().title()
    # "la dirección es ...", "l'adreça és ...", "vive en ...": todo lo que sigue es la dirección, no trabajos
    m = re.search(r"\b(?:(?:la |l')?(?:direcci[oó]n|adre[çc]a)(?:\s+(?:es|és|correcta es|bona és))?|"
                  r"(?:vive|viu) (?:en|a|al))\s*:?\s+(.+)", text, re.I)
    if m:
        cli["direccion"] = cli["direccion"] if cli["direccion"] and len(cli["direccion"]) >= len(m.group(1).strip()) - 3 \
            else re.sub(r"^(?:la|el|en|al)\s+|^l'", "", m.group(1).strip().rstrip("."), flags=re.I)
        cli["direccion"] = cli["direccion"][:1].upper() + cli["direccion"][1:]
        text = text[: m.start()]
    for k, v in cli.items():
        if v:
            d["cliente"][k] = v
    new = parse_rules(text)["partidas"] if text.strip() else []
    # "añade 2 puertas a 50": es un trabajo MÁS; no cambia las puertas que ya había
    anade = bool(re.search(r"^(?:(?:y|oye|vale|pues|ahora|bueno|mira|tambien) )*(?:anad\w*|agreg\w*|suma\w*|mete\w*|incluy\w*|"
                           r"afeg\w*|apunta\w*|(?:pon|ponle|posa|ponme) (?:tambien|ademas|mas|otr[oa]s?)|otr[oa]s?)\b", t))
    mas = re.search(rf"^(?:\w+ )?(?:anad|agreg|sum|afeg)\w* {_NUM}\s*(?:m2|ml|metros)\s+(?:mas\s+)?(?:a|al|en)\s+(.+)$", t)
    if mas:  # "añade 10 metros al salón": suma a lo que ya está
        p, est = _match_partida(mas.group(2)), _estancias(mas.group(2))
        it = next((x for x in d["partidas"] if (p and x.get("partida_id") == p["id"] or est and
                   fold(est[0]) in fold(f"{x.get('estancia') or ''} {x.get('concepto') or ''}"))), None)
        if it and it.get("cantidad"):
            it["cantidad"], it["total"] = float(it["cantidad"]) + _num(mas.group(1)), None
            return d
    for n in new:
        target = None
        if anade:
            d["partidas"].append(n)
            continue
        for it in d["partidas"]:
            same_est = n.get("estancia") and fold(n["estancia"]) == fold(it.get("estancia") or "")
            if (n["partida_id"] == it.get("partida_id") and (same_est or not n.get("estancia"))) or \
                    (same_est and n["partida_id"] == "paredes"):
                target = it
                break
        if target is None and len(d["partidas"]) == 1 and not n.get("estancia") and n["partida_id"] == "paredes":
            target = d["partidas"][0]
        if target:
            for k in ("cantidad", "precio_unitario", "total"):
                if n.get(k) is not None:
                    target[k] = n[k]
            if n.get("precio_unitario") is not None:
                target["total"] = None
        else:
            d["partidas"].append(n)
    return d


# ---------------------------------------------------------------- API pública


def _needs_llm(r: dict, draft: dict | None) -> bool:
    """¿Las reglas se han quedado cortas? Solo entonces pagamos los segundos del LLM."""
    if draft is not None:
        return {k: r.get(k) for k in ("cliente", "partidas", "iva")} == {k: draft.get(k) for k in ("cliente", "partidas", "iva")}
    its = r["partidas"]
    return not its or any(it.get("cantidad") is None and it.get("total") is None and
                          (it.get("unidad") or "m2") in ("m2", "ml") for it in its)


def interpret(text: str, tarifas: dict, draft: dict | None = None) -> dict:
    """Modo híbrido (LLM_MODE=fallback): reglas al instante; el LLM solo si las reglas no lo resuelven.
    LLM_MODE=always: siempre LLM (más preciso, más lento). off: solo reglas."""
    use_llm = config.LLM_MODE != "off" and llm_available()
    if use_llm and config.LLM_MODE == "always":
        try:
            return parse_llm(text, tarifas, draft)
        except Exception as e:
            print("[nlu] LLM falló, uso reglas:", e)
    r = correct_rules(draft, text) if draft else parse_rules(text)
    if use_llm and config.LLM_MODE == "fallback" and _needs_llm(r, draft):
        try:
            print("[nlu] reglas insuficientes -> LLM")
            return parse_llm(text, tarifas, draft)
        except Exception as e:
            print("[nlu] LLM falló, me quedo con reglas:", e)
    return r


def finalize(d: dict, tarifas: dict, iva_defecto: float) -> dict:
    """Aplica tarifas, calcula importes y anota qué falta."""
    cat = {p["id"]: p for p in vocab()["partidas"]}
    d.setdefault("cliente", {})
    for k in ("nombre", "direccion", "nif", "telefono"):
        d["cliente"].setdefault(k, None)
    out = []
    generic = next((x for x in vocab()["partidas"] if x.get("generica")), None)
    for it in d.get("partidas", []):
        if not it.get("partida_id") and not it.get("concepto") and it.get("cantidad") and generic \
                and it.get("unidad") in (None, "m2") and it.get("estancia"):
            it["partida_id"] = generic["id"]  # "el salón, 35 metros" sin decir el trabajo = pintar paredes
        p = cat.get(it.get("partida_id") or "")
        if p:
            it["unidad"] = it.get("unidad") or p["unidad"]
        if not it.get("concepto"):  # siempre sus palabras; el nombre interno solo si no dijo nada más
            it["concepto"] = it.get("estancia") or (p["nombre"] if p else None)
        it["unidad"] = it.get("unidad") or "ud"
        if not it.get("concepto"):
            continue
        if it.get("total") is not None and not it.get("precio_unitario"):
            if it.get("cantidad") is None and it["unidad"] in ("m2", "ml", "h"):
                it["unidad"] = "pa"  # "pintar el piso entero 1800 euros": precio cerrado, no 1 m²
            q = it.get("cantidad") or 1
            it["cantidad"] = q
            it["precio_unitario"] = round(float(it["total"]) / q, 2)
        if it.get("cantidad") is None:
            it["cantidad"] = 1
            if it["unidad"] in ("m2", "ml", "h"):
                it["_falta_cantidad"] = True
        # Precios: lo que dice > su precio habitual (aprendido de él) > se le pregunta. Nunca un precio inventado.
        saved = next((tarifas[k] for k in tarifa_keys(it) if k in tarifas), None)
        if it.get("precio_unitario") is None and saved is not None:
            it["precio_unitario"], it["_precio_guardado"] = saved, True
        elif it.get("_precio_guardado") and it.get("precio_unitario") != saved:
            it.pop("_precio_guardado")
        if it.get("precio_unitario") is not None:
            it["importe"] = round(float(it["cantidad"]) * float(it["precio_unitario"]), 2)
            tot = it.get("total")
            if tot is not None and abs(it["importe"] - float(tot)) <= float(it["cantidad"]) * 0.005 + 0.01:
                it["importe"] = float(tot)  # precio cerrado ("por 2000 euros"): manda lo que dijo, sin céntimos de redondeo
        out.append(it)
    d["partidas"] = out
    if d.get("iva") is None:
        d["iva"] = iva_defecto
    bruto = round(sum(it.get("importe") or 0 for it in out), 2)
    dto = d.get("descuento") or None
    d["bruto"] = bruto
    d["cuota_descuento"] = 0.0 if not dto else round(
        min(bruto, bruto * dto["valor"] / 100 if dto["tipo"] == "pct" else dto["valor"]), 2)
    base = round(bruto - d["cuota_descuento"], 2)
    d["base"] = base
    d["cuota_iva"] = round(base * d["iva"] / 100, 2)
    d["retencion"] = d.get("retencion") or 0
    d["cuota_retencion"] = round(base * d["retencion"] / 100, 2)
    d["total"] = round(base + d["cuota_iva"] - d["cuota_retencion"], 2)
    ant = d.get("anticipo") or None
    d["importe_anticipo"] = 0.0 if not ant else round(
        min(d["total"], d["total"] * ant["valor"] / 100 if ant["tipo"] == "pct" else ant["valor"]), 2)
    return d


def missing(d: dict) -> list[str]:
    falt = []
    if not d["partidas"]:
        falt.append("partidas")
    if not d["cliente"].get("nombre"):
        falt.append("cliente.nombre")
    for i, it in enumerate(d["partidas"]):
        if it.get("precio_unitario") is None:
            falt.append(f"precio:{i}")
        elif it.get("_falta_cantidad"):
            falt.append(f"cantidad:{i}")
    return falt
