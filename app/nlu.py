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

_STOP_NAME = {"el", "la", "los", "las", "un", "una", "que", "mi", "su", "pintar", "quitar", "hacer", "alisar",
              "lacar", "barnizar", "arreglar", "presupuesto", "factura", "obra", "vivienda", "todo", "toda"}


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


# verbos y muletillas que cortan un nombre: "a don Julián lijar...", "para Pepe quiere pintar..."
_NAME_BREAK = set("""lijar pintar quitar hacer alisar lacar barnizar arreglar rascar raspar picar tapar poner cambiar limpiar
sanear reparar esmaltar tratar dar quiere quieren quiero queria vol vull volen necesita necessita necesito pues bueno eh
vale mira oye tio quillo chacho acho maño nano xe home ho aupa ene pa para pal que""".split())


# tras "Para María, no ..." estas palabras indican una negación, no "no, Mari Carmen" (autocorrección del nombre)
_NOT_NAME = set("""cal hay hace hi se es fa tiene te lleva porta me li le lo la ho les queda toca falta sera son
estan esta tienen fan cap hem hemos vamos van val vale""".split())


# "teléfono 612 34 56 78", "su móvil es el 612345678", "+34 612-345-678": 9 cifras que empiezan por 6, 7, 8 o 9
_TEL_RX = re.compile(
    r"(?:\b(?:y\s+|i\s+)?(?:(?:el|su|mi|la|seu|seua)\s+)*(?:tel[eéè]f(?:ono?)?|tel|tlfn?o?|tf|m[oóò][vb]il|whatsapp|wasap)\b\.?\s*"
    r"(?:de\s+contacto\s*)?(?:es|és)?\s*(?:el\s+)?[:\s]*)?"
    r"(?<![\d.,])(?P<tel>(?:(?:\+|00)34[\s.-]?)?[6-9](?:[\s.-]?\d){8})(?![\d]|[.,]\d|\s*(?:€|euros|m2|m²|metros))", re.I)
_NIF_RX = re.compile(
    r"(?:\b(?:con\s+|amb\s+|y\s+|i\s+)?(?:(?:el|su|la)\s+)*(?:nif|dni|cif|nie)\b\s*(?:es|és)?\s*(?:el\s+)?[:\s]*)?"
    r"\b(?:\d{8}[\s-]?[a-z]|[xyz][\s-]?\d{7}[\s-]?[a-z]|[abcdefghjnpqrsuvw][\s-]?\d{7}[0-9a-j])\b", re.I)


# ---------------------------------------------------------------- descuento y anticipo

_PCT = r"(?:%|(?:por|per)\s*(?:ciento|cent|100)\b)"
_DTO = r"(?:descuento|descompte|rebaja(?:le|r)?|rebaixa(?:li)?|desconto)"
_ANT = (r"(?:anticipo|adelanto|avance|bestreta|vestreta|paga y senal|paga i senyal|senal|senyal|por adelantado|per avanca[tr]|antitipo|"
        r"a la firma|al empezar|al comenzar|al comencar|al aceptar|a cuenta|por adelantar|"
        r"de entrada|(?:me\s+|nos\s+)?adelant(?:e|en|a|an|ar)\b|adelantad[oa]s?|anticipad[oa]s?|avancad[oa]s?)")
_VAL = rf"(\d+(?:\.\d+)?)\s*({_PCT}|euros?)"
_LINK = r"(?:\s+(?:de|del|un|una|el|d|la|en|como|com|per|por|hazle|ponle|fes li|es|son))*\s*"


def _busca_condicion(t: str, kw: str) -> tuple[dict | None, int, int] | None:
    """("10 % de descuento" | "descuento de 50 euros" | "sin descuento") -> ({"tipo","valor"}, principio, fin).
    tipo: "pct" | "eur" | "no" (quitarlo). Trabaja sobre texto normalizado."""
    m = re.search(rf"\b(?:sin|sense|quita(?:le|r)?|lleva(?:li)?|elimina|borra)\s+(?:el\s+|la\s+|ningun\s+)?{kw}\b", t)
    if m:
        return {"tipo": "no", "valor": 0}, m.start(), m.end()
    pre = r"(?:\b(?:y|con|amb|i|mas|menos|hazle|hacerle|haz|aplica(?:le)?|ponle|pon|pide(?:le)?|piden?|fes-?li|posa-?li|(?<!cada )un|(?<!cada )una|el|la|le hago|"\
          r"li faig|hacemos|descuentale|quiero|quiere|que|me|pague|paga|pagan|dejar?|deja)\s+)*"
    m = re.search(rf"{pre}\b(?:mitad|meitat|mitat)\s+(?:{_LINK})?{kw}\b|{pre}\b{kw}\s+(?:de\s+)?la\s+(?:mitad|meitat|mitat)\b", t)
    if m:
        return {"tipo": "pct", "valor": 50.0}, m.start(), m.end()
    antes = _LINK.replace("hazle|ponle|fes li|", "")  # "190 euros, hazle un descuento de 15"
    for rx in (rf"{pre}\b{_VAL}{antes}{kw}\b", rf"{pre}\b{kw}{_LINK}{_VAL}"):
        m = re.search(rx, t)
        if m and rx.endswith(rf"{kw}\b") and re.match(rf"{_LINK}{_VAL}", t[m.end():]):
            continue  # "...en 220 euros descuento del 10 %": el valor del descuento es el que va detrás
        if m:
            tipo, val = "eur" if m.group(2).startswith("euro") else "pct", float(m.group(1))
            if tipo == "pct" and not 0 < val <= 100:
                return None
            return {"tipo": tipo, "valor": val}, m.start(), m.end()
    if m := re.search(rf"\b{kw} (?::|,(?= [\d.]+ (?:euros|%)(?: [.,;\n]|$))) {_VAL}", t):  # "Descuento: 5 %", "Descuento, cinco por ciento."
        return {"tipo": "eur" if m.group(2).startswith("euro") else "pct", "valor": float(m.group(1))}, m.start(), m.end()
    if kw == _ANT and (m := re.search(  # "le descuento los cien euros que me adelantó"
            r"(?:\b(?:y|i|le|li|les|se) )*\b(?:descuent\w*|descompt\w*|rest[oae]\w*|quit\w*) (?:(?:los|las|els|unos) )?(\d+(?:\.\d+)?) euros que (?:ya )?(?:me|nos|m|ens) (?:(?:ha|han|va) )?(?:adelant|dio|dieron|dejo|pag|avanc|don|deix|dad|dej)\w*", t)):
        return {"tipo": "eur", "valor": float(m.group(1))}, m.start(), m.end()
    if kw == _ANT and (m := re.search(  # "la mitad ahora y la mitad al terminar", "300 euros al principio y el resto al final"
            rf"(?:\b(?:y|i|que|con|amb|a pagar|pagando|pago|cobro|me paga|me pagan|la|el|un|una) )*(?:\b(?P<m>mitad|meitat|mitat)|\b{_VAL})(?: ,)? (?:ahora|ara|al principio|al principi|al inicio|a l ?inici|al comienzo|al comencament|antes de empezar|abans de comencar|para empezar|per comencar|"
            r"cuando (?:empiece|empecemos|empiezo|empezamos)|quan (?:comence|comencem|comenci))(?:(?: ,)? (?:y |i )?(?:(?:la|el|lo|l) )?(?:otra |altra )?(?:mitad|meitat|mitat|resto|resta|demas|que falta)(?: ,)?"
            r"(?: (?:al|a l|a la|cuando|quan|en|despues|despres) ?(?:terminar|acabar|final|entregar|entrega|acabe|acabemos|termine|terminemos|acabem|acabado|acabat)?)?)?(?= |$)", t)):
        v = m.groupdict()["m"]
        tipo = "pct" if v or not m.group(3).startswith("euro") else "eur"
        return {"tipo": tipo, "valor": 50.0 if v else float(m.group(2))}, m.start(), m.end()
    if kw == _ANT and (m := re.search(  # "ya me ha pagado 100 euros", "y me da mil euros para empezar"
            r"(?:\b(?:y|que|ya|ja) )*\b(?:me|m|nos|ens) (?:(?:ha|han) (?:pagado|pagat|dado|donat|dejado|deixat)|pago|pagaron|dio|dieron|va pagar|va donar)(?: (?:ya|unos))* (\d+(?:\.\d+)?) euros\b"
            r"(?: (?:a cuenta|a compte|para empezar|per comencar|de senal|de senyal))?", t) or re.search(
            r"(?:\b(?:y|que|ya|ja) )*\b(?:me|m|nos|ens) (?:da|dan|de|den|paga|pagan|pague|paguen|dona|donen) (?:unos )?(\d+(?:\.\d+)?) euros (?:para|al|antes de|per|per a|en) (?:empezar|comenzar|comencar|el inicio|firmar)\b", t)):
        return {"tipo": "eur", "valor": float(m.group(1))}, m.start(), m.end()
    if kw == _ANT and (m := re.search(  # "me paga la mitad por delante", "me tiene que dar cuatrocientos antes de empezar", "que pague tres-cents a l'avançada"
            rf"(?:\b(?:y|i|que|me|em|m|nos|ens|ya|ja|tiene|tienen|te|ha|de|dar|dar-?me|donar|pagar|pagarme|da|dan|paga|paguen|pague|pagan|deja|deje) )*\b(?:(?:la|el) (?P<m>mitad|meitat|mitat)|(\d+(?:\.\d+)?)(?: euros?)?) "
            r"(?:por delante|per davant|a l ?avancada|antes de (?:empezar|comenzar|entrar)|abans de (?:comencar|entrar)|para reservar|per reservar)(?= |$)", t)):
        if m.group("m") or float(m.group(2)) >= 20:
            return {"tipo": "pct" if m.group("m") else "eur", "valor": 50.0 if m.group("m") else float(m.group(2))}, m.start(), m.end()
    if kw == _ANT and (m := re.search(  # "Ya me dio ciento cincuenta.", "y ya me pagó doscientos": sin decir euros
            r"(?:\b(?:y|i) )?\b(?:ya|ja) (?:me|m|em|nos|ens) (?:(?:ha|han|va|van) )?(?:dio|dieron|pago|pagaron|dado|pagado|dejo|dejado|pagat|donat|pagar|donar|deixat|deixar)(?: unos)? (\d+(?:\.\d+)?)(?: euros)?(?= [.,;\n]| y |$)", t)) and float(m.group(1)) >= 20:
        return {"tipo": "eur", "valor": float(m.group(1))}, m.start(), m.end()
    if kw == _ANT:  # "que em pague dos-cents per avançat", "pide 200 de señal", "me adelantó 500 euros"
        m = re.search(rf"{pre}\b(\d+(?:\.\d+)?)(?: (?:de|d))? {kw}\b", t) or \
            re.search(r"(?:\b(?:y|que|me|ya|nos|te|le|ha|han|em|m) )*\b(?:adelant|anticip|avanc|avanz)(?:o|aron|ado|a|an|e|en|at|aren)\b(?: (?:ya|unos))* (\d+(?:\.\d+)?)(?: euros)?\b", t)
        if m and float(m.group(1)) >= 20:
            return {"tipo": "eur", "valor": float(m.group(1))}, m.start(), m.end()
    if kw == _DTO and (m := re.search(  # "y le quito cincuenta euros"
            r"(?:\b(?:y|que|yo|ya|pero) )*\b(?:le|les|li|te|se los?|els) (?:quito|quite|rebajo|rebaixe|rebaixo|descuento|bajo|perdono|llevo|lleve|quitamos|rebajamos)(?: unos)? "
            r"(\d+(?:\.\d+)?) euros\b(?! (?:el|la|por|cada|de) )", t)):
        return {"tipo": "eur", "valor": float(m.group(1))}, m.start(), m.end()
    if kw == _DTO and (m := re.search(  # "que le quite el cinco por ciento", "li baixe un 10 %"
            rf"(?:\b(?:y|que|me|te|le|li|les|pide|piden|demana|ha|pedido|quiere) )*\b(?:quit|baj|baix|rebaj|rebaix|descuent|descompt|llev|lleve)\w*"
            rf"(?: (?:le|li|les))?(?: (?:un|el|unos|como))* (\d+(?:\.\d+)?)\s*{_PCT}", t)) and 0 < float(m.group(1)) < 100:
        return {"tipo": "pct", "valor": float(m.group(1))}, m.start(), m.end()
    if kw == _DTO and (m := re.search(  # "le quitas 30 euros del total"
            r"(?:\b(?:y|que|me|te|le|li|les|al final) )*\b(?:quit|baj|baix|rebaj|rebaix|descuent|descompt|rest)\w*(?: (?:le|li|les|unos))* (\d+(?:\.\d+)?) euros (?:del?|al) (?:total|todo|precio|final|presupuesto)\b", t)):
        return {"tipo": "eur", "valor": float(m.group(1))}, m.start(), m.end()
    if kw == _DTO and (m := re.search(  # "Quítale diez euros.", "Le descuentas cien euros."
            r"(?:(?<=[.,;:\n] )|(?<=\by )|^)(?:(?:y|i|al final|luego|despues) )*(?:(?:le|li|les) (?:quitas|quites|descuentas|descuentes|rebajas|rebajes|restas|descomptes|baixes|bajas)|(?:quita|descuenta|rebaja|resta|baja|descompta|baixa|lleva)-? ?(?:le|li|les|selos?))"
            r"(?: unos)? (\d+(?:\.\d+)?) euros(?= [.,;\n]|$)", t)):
        return {"tipo": "eur", "valor": float(m.group(1))}, m.start(), m.end()
    return None


_MONTHS = {
    "enero": 1, "gener": 1, "febrero": 2, "febrer": 2, "marzo": 3, "marc": 3, "abril": 4,
    "mayo": 5, "maig": 5, "junio": 6, "juny": 6, "julio": 7, "juliol": 7, "agosto": 8, "agost": 8,
    "septiembre": 9, "setembre": 9, "octubre": 10, "noviembre": 11, "novembre": 11,
    "diciembre": 12, "desembre": 12,
}


# ---------------------------------------------------------------- concepto con las palabras del pintor
# No hay catálogo visible: cada trabajo sale en el documento como lo dijo él, en su idioma ("Treure el gotelé del
# passadís"). El vocabulario del sector solo sirve por dentro para entender la frase (qué es trabajo, medida o precio).

_MEASURE = {"m2", "ml", "metro", "metros", "mts", "m", "unidades", "unidad", "uds", "ud", "horas", "hora", "h", "euros",
            "euro", "eur", "€", "%", "x", "cuadrados", "cuadrado", "lineales", "lineal", "quadrats", "lineals", "manos"}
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
_ARTICLE = {"el", "la", "los", "las", "lo", "l", "els", "les", "o", "os", "as", "un", "una", "unos", "unas", "en", "na"}
@lru_cache(maxsize=4096)
def _tok_norm(tok: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\d+(?:\.\d+)?|[^\W_]+", normalize(tok)))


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

_ABREV = {"presu": "presupuesto", "ppto": "presupuesto", "ppt": "presupuesto", "pto": "presupuesto", "pressu": "presupuesto", "fra": "factura", "dto": "descuento", "dcto": "descuento", "desc": "descuento", "hs": "horas", "hrs": "horas", "mo": "mano de obra", "ptas": "puertas", "pta": "puerta", "hab": "habitación", "habs": "habitaciones", "hbt": "habitación",
          "rad": "radiador", "rads": "radiadores", "uds": "unidades", "ud": "unidad", "tb": "también", "tmb": "también",
          "q": "que", "xq": "porque", "pq": "porque", "hab.": "habitación", "dorm": "dormitorio", "dormit": "dormitorio"}
_UNIT_PER = {"m2": "el metro", "m²": "el metro", "m": "el metro", "metro": "el metro", "ml": "el metro", "ud": "la unidad",
             "u": "la unidad", "unidad": "la unidad", "uni": "la unidad", "h": "la hora", "hora": "la hora"}


def _no_es_nombre(s: str) -> bool:
    """"Toma nota: ...", "A ver: ...", "Salón comedor: ..." no presentan a un cliente."""
    from .dictado import _corriente, _nombres
    ws = fold(s).split()
    return ws[0] not in _nombres()[0] and any(_corriente(w) or w in ("toma", "nota", "ver", "lista", "resumen", "detalle", "siguiente", "ojo", "urgente", "importante",
                                                                     "conceptos", "partidas", "escucha", "escolta", "anota", "direccion", "fecha") for w in ws)


def _ficha(t: str) -> str:
    """"Trabajo: pintar nave / Metros: 300 / Precio: 6 euros / IVA: 21": un dato por línea, como en un impreso."""
    ini = r"(?im)(^|(?<=[.;\n]))[ \t]*"
    num = r"[ \t]*[:=][ \t]*(\d+(?:[.,]\d+)?)[ \t]*"
    medida = re.search(rf"{ini}(?:metros|m2|superficie|medidas?|cantidad|unidades|uds)(?: cuadrados)?{num}", t)
    t = re.sub(rf"{ini}(?:trabajos?|conceptos?|descripci[oó]n|treballs?|concepte)[ \t]*:[ \t]*(?=\w)", r"\1", t)
    t = re.sub(rf"{ini}(?:metros|m2|superficie|medidas?|metres)(?: cuadrados| quadrats)?{num}(?:metros|metres|m2|m)?(?=\W|$)", r"\1 \2 metros", t)
    t = re.sub(rf"{ini}(?:cantidad|unidades|uds|quantitat|unitats){num}(?:unidades|uds|ud)?(?=\W|$)", r"\1 \2 unidades", t)
    t = re.sub(rf"{ini}(?:precio|preu)(?: unitario| unitari|/m2| m2| metro| por metro)?{num}(?:euros?)?(?=\W|$)", r"\1 a \2 euros" if medida else r"\1 \2 euros", t)
    return re.sub(rf"{ini}iva{num}%?(?=\W|$)", r"\1 IVA \2%", t)


def escrito(text: str) -> str:
    """Un mensaje escrito como se escribe en WhatsApp -> como se diría ("40€/m2" -> "a 40 euros el metro",
    listas con guiones, "+", "ptas", "Rosa: ..."). En un audio transcrito no cambia nada."""
    t = text.replace("\r", "")
    t = re.sub(r"(?m)^\s*(?:[-*•·]|\d+[.)])\s+", "", t)  # viñetas y listas numeradas
    t = t.replace("m²", "m2").replace("M²", "m2")
    # "45€/ud", "a 6,50 €/m2", "40 €/u" -> precio unitario
    t = re.sub(r"(?:\ba\s+)?(\d+(?:[.,]\d+)?)\s*(?:€|eur(?:os)?)\s*/\s*(m2|m|ml|metro|ud|u|unidad|uni|h|hora)\b",
               lambda m: f"a {m.group(1)} euros {_UNIT_PER[m.group(2).lower()]}", t, flags=re.I)
    t = re.sub(r"\bc\s?/\s?(?:u|una|uno|ud)\b", "cada una", t, flags=re.I)
    t = re.sub(r"(\d)\s*€", r"\1 euros", t).replace("€", " euros")
    t = re.sub(r"\b(\d+(?:[.,]\d+)?)\s*m\.(?=\s|$)", r"\1 metros.", t)  # "30 m." -> metros
    t = re.sub(r"\b(Dra?|Sr|Sra|Srta|Sto|Sta|Avda|Pza|Gral|Ntra)\.(?= )", r"\1", t)  # el punto de "Dr. Fleming" no acaba la frase
    t = re.sub(r"\s*(?:->|=>|→)\s*", " ", t)
    t = re.sub(r"\s+\+\s+", ", ", t)  # "4 puertas a 45 + 2 radiadores"
    t = re.sub(r"\b(\d{1,2})\s*[x×]\s*(\d+(?:[.,]\d+)?)\s*euros\b", r"\1 a \2 euros cada una", t, flags=re.I)  # "puertas 7 x 65 €"
    t = re.sub(r"\b(\d{1,2}\s+[^\W\d_]{4,}s)\s+[x×]\s*(\d+(?:[.,]\d+)?)\s*euros\b", r"\1 a \2 euros cada una", t, flags=re.I)  # "3 ventanas x 50€"
    t = re.sub(r"(\d)\s*[x×]\s*(\d)", r"\1 por \2", t)  # "4x3"
    t = _ficha(t)
    t = re.sub(r"\bx\s+(?=\d+(?:[.,]\d+)?\s*euros)", "por ", t, flags=re.I)  # "120m2 x 1500€"
    t = re.sub(r"^\s*x\s+a\s+", "para ", t, flags=re.I)  # "x a Julián" (= para)
    t = re.sub(r"\b[\w.]+\b", lambda m: _ABREV.get(m.group(0).lower(), m.group(0)) if not m.group(0)[0].isdigit() else m.group(0), t)
    t = re.sub(r"^\s*(?:[Rr]eforma|[Oo]bra|[Tt]rabajos?|[Pp]iso|[Cc]asa|[Ll]ocal) (?=[A-ZÁÉÍÓÚÑ][^:\n]{2,30}:)", "", t)  # "Reforma Sonia Vidal: ..."
    if (m := re.match(r"\s*([^\W\d_]{2,}(?: [A-ZÁÉÍÓÚÑ][^\W\d_]+)?)\s+[-–—]\s+(?=[^\W\d_])", t)):  # "Lola - puerta entrada 120, ..."
        from .dictado import _nombres
        if fold(m.group(1)).split()[0] in _nombres()[0] | _nombres()[1]:
            t = f"para {m.group(1)}, " + t[m.end():]
    # "Rosa: 4 puertas..." / "toni: lacar..." -> el nombre del cliente va delante con dos puntos
    t = re.sub(r"^\s*([^\W\d_]{2,}(?:\s+[^\W\d_]{2,})?)\s*:\s*", lambda m: m.group(0) if fold(m.group(1)) in
               {"presupuesto", "pressupost", "factura", "cliente", "client", "obra", "trabajos", "treballs", "nota"} or _no_es_nombre(m.group(1))
               else f"para {m.group(1)}, ", t)
    # "Pepa 3 habitacions..." -> un nombre de pila delante de una cifra ("Pone 25 metros" no lo es)
    from .dictado import _nombres
    m = re.match(r"^\s*([A-ZÁÉÍÓÚÑÀÈÒÇ][a-záéíóúñàèòïüç]+)\s+(?=\d)", t)
    if m and fold(m.group(1)) in _nombres()[0] | _nombres()[1]:
        t = f"para {m.group(1)}, " + t[m.end():]
    return t


def parse_rules(text: str) -> dict:
    from . import dictado
    return dictado.parse(text)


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
    from . import dictado
    return dictado.cambia(draft, text)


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
    if not draft and config.IA_APOYO == "on":
        from . import ia
        r = ia.apoya(text, r)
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
    if d.pop("_iva_incluido", False):  # "1.210 euros IVA incluido": lo que dijo es lo que paga el cliente
        d["_total_dicho"] = round(sum(it.get("importe") or 0 for it in out), 2)
        for it in out:
            if it.get("importe"):
                it["importe"] = round(it["importe"] / (1 + d["iva"] / 100), 2)
                it["precio_unitario"] = round(it["precio_unitario"] / (1 + d["iva"] / 100), 2)
                it["total"] = it["importe"]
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
    if d.get("_total_dicho") and 0 < abs(d["total"] - d["_total_dicho"]) <= 0.02 * max(1, len(out)):
        d["cuota_iva"] = round(d["cuota_iva"] + d["_total_dicho"] - d["total"], 2)  # céntimos de redondeo al quitar el IVA
        d["total"] = d["_total_dicho"]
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
