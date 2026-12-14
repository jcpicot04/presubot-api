"""Corrige el nombre de la calle con el callejero oficial del IGN (CartoCiudad, gratuito, toda España).

Privacidad: solo se envía «tipo de vía + nombre de la calle, pueblo». Nunca número, piso, puerta ni nombre del cliente;
eso se queda en nuestro servidor y se vuelve a juntar aquí.
Prudencia: solo se cambia si hay UNA calle claramente más parecida en ese pueblo; si hay dudas, varias candidatas,
o el servicio falla o tarda, la dirección se queda como la dijo el pintor.
"""
from __future__ import annotations

import difflib
import json
import re
import urllib.parse
import urllib.request
from functools import lru_cache

from . import config
from .lugares import fold

API = "https://www.cartociudad.es/geocoder/api/geocoder/candidates"
NO_PROCESS = "municipio,poblacion,toponimo,provincia,comunidad autonoma,ngbe,expendeduria,punto_recarga_electrica," \
             "codpost,refcatastral"
TIMEOUT = 3

_TYPES = r"(?:c/|cl\.?|c\.|calle|carrer|avenida|avinguda|avda\.?|av\.?|plaza|pla[çc]a|pl\.|pza\.?|paseo|passeig|" \
         r"camino|cam[ií]|carretera|ctra\.?|ronda|traves[ií]a|travessia|r[úu]a|urbanizaci[óo]n|urb\.?)"
_ART = r"(?:de la|de les|de los|de las|del|dels|de l'|de|d'|la|el|les|els|los|las|l')"
_LOWER = {"de", "del", "dels", "la", "el", "les", "els", "los", "las", "i", "y", "en", "a"}


def _split(addr: str, town: str | None):
    """(inicio, fin) del nombre de la calle sin tipo de vía, número ni pueblo; o None."""
    m = re.match(rf"\s*{_TYPES}\s*(?=\S)", addr, re.I)
    if not m:
        return None
    start = m.end()
    rest = addr[start:]
    e = re.search(r"\s*,|\s+(?:n[º°o]\.?\s*|num\.?\s*|número\s+)?\d|\s*\(|\s*$", rest, re.I)
    name = rest[: e.start()]
    if town:  # "calle San Cristóbal de Carcaixent, 74": el pueblo no es parte de la calle
        t = re.search(rf"\s+(?:de|del|en|a|d')\s*{re.escape(town)}\s*$", name, re.I)
        if not t:
            t = re.search(rf"\s+(?:de|del|en|a|d')\s*(\S.*)$", name, re.I)
            t = t if t and fold(t.group(1)) == fold(town) else None
        if t:
            name = name[: t.start()]
    name = name.strip()
    lead = re.match(rf"{_ART}\s*(?=\S)", name, re.I)  # "de Sant Roc": el artículo lo dejamos como lo dijo
    if lead and len(name) > lead.end():
        start += lead.end()
        name = name[lead.end():]
    return (start, start + len(name)) if len(name) >= 3 else None


def _cand_name(c: dict) -> str:
    street = c["address"][: c["address"].rfind(", ")] if ", " in c["address"] else c["address"]
    tv = (c.get("tip_via") or "").upper()
    if tv and street.upper().startswith(tv + " "):
        street = street[len(tv) + 1:]
    street = re.sub(r"(?:,\s*|\s*\()(?:DE LA|DE LES|DE LOS|DE LAS|DEL|DELS|DE L'|DE|D'|LA|EL|LES|ELS|LOS|LAS|L')\)?\s*$",
                    "", street, flags=re.I)
    return street.strip()


@lru_cache(maxsize=512)
def _query(q: str) -> tuple:
    url = f"{API}?{urllib.parse.urlencode({'q': q, 'limit': 10, 'no_process': NO_PROCESS})}"
    req = urllib.request.Request(url, headers={"User-Agent": "PresuBot/1.0"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        data = json.loads(r.read().decode("utf-8"))
    return tuple((_cand_name(c), c.get("muni") or "", c.get("postalCode") or "") for c in data
                 if c.get("type") == "callejero")


def _pretty(official: str, said: str) -> str:
    """'MAJOR SANTA CATERINA' -> 'Major Santa Caterina', reaprovechando las palabras (con tildes) que dijo el pintor."""
    mine = {fold(w): w for w in said.split()}
    out = []
    for i, w in enumerate(official.split()):
        f = fold(w)
        if f in mine:
            out.append(mine[f])
        elif re.fullmatch(r"[IVXLC]{2,}", w):
            out.append(w)  # Alfonso XIII
        elif i and f in _LOWER:
            out.append(f)
        else:
            out.append(w[:1].upper() + w[1:].lower())
    return " ".join(out)


def fix_street(addr: str | None, town: str | None) -> str | None:
    """Devuelve la dirección con el nombre de la calle corregido, o tal cual si no hay una corrección segura."""
    if not addr or not town or config.CALLEJERO == "off":
        return addr
    span = _split(addr, town)
    if not span:
        return addr
    name = addr[span[0]: span[1]]
    core = fold(name)
    try:
        cands = [c for c in _query(f"{name}, {town}") if fold(c[1]) == fold(town)]
        if not cands:  # el buscador no perdona tanto: probamos con la palabra más larga
            longest = max(name.split(), key=len)
            if len(longest) >= 4 and longest != name:
                cands = [c for c in _query(f"{longest}, {town}") if fold(c[1]) == fold(town)]
    except Exception as e:
        print("[callejero] sin respuesta, dejo la dirección como está:", e)
        return addr
    scored = {}
    for n, _, _ in cands:
        f = fold(n)
        if f == core:
            return addr  # ya estaba bien
        scored[f] = (difflib.SequenceMatcher(None, core, f).ratio(), n)
    ranked = sorted(scored.values(), reverse=True)
    if not ranked or ranked[0][0] < 0.8 or (len(ranked) > 1 and ranked[1][0] > ranked[0][0] - 0.08):
        return addr
    return addr[: span[0]] + _pretty(ranked[0][1], name) + addr[span[1]:]
