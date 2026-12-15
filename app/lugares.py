"""Municipios de España (INE) para corregir el pueblo de una dirección mal transcrita ("Carcaixen" -> "Carcaixent").

Nada está atado a una zona: la lista es la oficial del INE (datos/municipios.json, todo el país) y la preferencia
por la provincia sale de los datos de cada usuario (su dirección fiscal y los pueblos de sus clientes).
Las calles NO se corrigen aquí: no hay lista fiable sin un servicio externo.
"""
from __future__ import annotations

import difflib
import json
import re
import unicodedata
from functools import lru_cache

from .config import ROOT

# Provincias (código INE = 2 primeras cifras del código postal) con sus nombres de uso común en todas las lenguas.
# Son nombres válidos que nunca se "corrigen" a un municipio parecido (Castellón no es Castelló de Rugat).
PROVINCIAS = {
    "01": ["Álava", "Araba"], "02": ["Albacete"], "03": ["Alicante", "Alacant"], "04": ["Almería"], "05": ["Ávila"],
    "06": ["Badajoz"], "07": ["Baleares", "Illes Balears", "Mallorca", "Menorca", "Ibiza", "Eivissa", "Formentera"],
    "08": ["Barcelona"], "09": ["Burgos"], "10": ["Cáceres"], "11": ["Cádiz"], "12": ["Castellón", "Castelló"],
    "13": ["Ciudad Real"], "14": ["Córdoba"], "15": ["A Coruña", "La Coruña", "Coruña"], "16": ["Cuenca"],
    "17": ["Girona", "Gerona"], "18": ["Granada"], "19": ["Guadalajara"], "20": ["Gipuzkoa", "Guipúzcoa"],
    "21": ["Huelva"], "22": ["Huesca"], "23": ["Jaén"], "24": ["León"], "25": ["Lleida", "Lérida"],
    "26": ["La Rioja", "Rioja"], "27": ["Lugo"], "28": ["Madrid"], "29": ["Málaga"], "30": ["Murcia"],
    "31": ["Navarra", "Nafarroa"], "32": ["Ourense", "Orense"], "33": ["Asturias"], "34": ["Palencia"],
    "35": ["Las Palmas", "Gran Canaria", "Lanzarote", "Fuerteventura"], "36": ["Pontevedra"], "37": ["Salamanca"],
    "38": ["Santa Cruz de Tenerife", "Tenerife", "La Palma", "La Gomera", "El Hierro"], "39": ["Cantabria"],
    "40": ["Segovia"], "41": ["Sevilla"], "42": ["Soria"], "43": ["Tarragona"], "44": ["Teruel"], "45": ["Toledo"],
    "46": ["Valencia", "València"], "47": ["Valladolid"], "48": ["Bizkaia", "Vizcaya"], "49": ["Zamora"],
    "50": ["Zaragoza"], "51": ["Ceuta"], "52": ["Melilla"],
}

_STREET = r"(?:calle|c|cl|carrer|avenida|avinguda|av|avda|plaza|plaça|placa|pl|pza|paseo|passeig|camino|cami|camí|" \
          r"carretera|ctra|urbanizacion|urbanización|urb|barrio|barri|ronda|travesia|travesía|travessia|poligono|" \
          r"polígono|poligon|polígon|partida|rua|rúa|kalea)"
_PREP = {"de", "del", "en", "a", "al", "d", "dels", "do", "da"}
_WORD = re.compile(r"[^\W\d_]+(?:['’·\-][^\W\d_]+)*")


def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower().replace("’", "'").replace("·", ""))
    return re.sub(r"\s+", " ", "".join(c for c in s if not unicodedata.combining(c))).strip()


def _strip_art(f: str) -> str:
    return re.sub(r"^(?:l'|d'|el |la |els |les |los |las |o |a |os |as )", "", f)


@lru_cache(maxsize=1)
def _index() -> tuple[dict, dict]:
    """fold(variante) -> [(nombre a mostrar, provincia)]; y por inicial para el parecido."""
    idx: dict[str, list[tuple[str, str]]] = {}
    path = ROOT / "datos" / "municipios.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    for prov, nombre in data:
        for var in nombre.split("/"):
            var = var.strip()
            if ", " in var:  # "Alfàs del Pi, l'" -> "l'Alfàs del Pi"; "Bonillo, El" -> "El Bonillo"
                base, art = var.rsplit(", ", 1)
                full = art + base if art.endswith("'") else f"{art} {base}"
                for v in (full, base):
                    idx.setdefault(fold(v), []).append((full[:1].upper() + full[1:], prov))
            else:
                idx.setdefault(fold(var), []).append((var, prov))
    for prov, names in PROVINCIAS.items():
        for n in names:
            idx.setdefault(fold(n), []).append((n, prov))
    by_initial: dict[str, list[str]] = {}
    for k in idx:
        by_initial.setdefault(_strip_art(k)[:1], []).append(k)
    return idx, by_initial


def provincia(addr: str | None) -> str | None:
    """Provincia por el código postal (las 2 primeras cifras son el código INE) o por el pueblo, si es inequívoco."""
    if not addr:
        return None
    m = re.search(r"\b(0[1-9]|[1-4]\d|5[0-2])\d{3}\b", addr)
    if m:
        return m.group(1)
    t = municipio(addr)
    return t[1] if t else None


def _candidates(addr: str):
    """Trozos que pueden ser el pueblo: el final de cada tramo de palabras (entre comas, números, paréntesis),
    empezando al principio del tramo o tras una preposición ("... de Carcaixen"). Marca si está dentro del nombre
    de la calle, donde un nombre de pueblo suele ser parte de la calle ("Avenida de Madrid")."""
    runs, cur = [], []
    last_end = 0
    for m in _WORD.finditer(addr):
        gap = addr[last_end:m.start()]
        if cur and not re.fullmatch(r"[ \t]*", gap):
            runs.append(cur)
            cur = []
        cur.append(m)
        last_end = m.end()
    if cur:
        runs.append(cur)
    for run in runs:
        before = addr[: run[0].start()]
        street_run = bool(re.match(rf"{_STREET}\b", fold(run[0].group(0)))) or \
            bool(re.search(r"\b(?:c|cl|av|avda|pl|pza|ctra|urb)\s*[/.]\s*$", fold(before)))
        n = len(run)
        for i in range(n):
            prev = fold(run[i - 1].group(0)) if i else None
            if i == 0 and street_run:
                continue
            if i and prev not in _PREP and not re.fullmatch(r"[dl]'", fold(run[i].group(0))[:2]):
                continue
            if n - i > 6:
                continue
            start, end = run[i].start(), run[-1].end()
            yield start, end, addr[start:end], street_run


def _prov_set(prov) -> set[str]:
    if not prov:
        return set()
    if isinstance(prov, str):
        return {prov}
    return {str(p) for p in prov if p}


def province_hints(prov) -> list[str]:
    """Nombres de las provincias donde trabaja el pintor para pasarlos como pista a Whisper."""
    out: list[str] = []
    for code in _prov_set(prov):
        for name in PROVINCIAS.get(code, []):
            if name not in out:
                out.append(name)
    return out


def _lookup(text: str, prov, known: set[str], fuzzy: bool):
    """(nombre, provincia, parecido) del municipio más parecido, o None."""
    idx, by_initial = _index()
    provs = _prov_set(prov)
    f = fold(text)
    for key in (f, _strip_art(f), re.sub(r"^(?:d'|de |del )", "", f)):
        if key in idx:
            opts = idx[key]
            best = next((o for o in opts if o[1] in provs), opts[0])
            return best[0], best[1], 1.0
    if not fuzzy or len(_strip_art(f)) < 5:
        return None
    best = None
    core = _strip_art(f)
    for k in by_initial.get(core[:1], []):
        kc = _strip_art(k)
        if abs(len(kc) - len(core)) > 3:
            continue
        sm = difflib.SequenceMatcher(None, core, kc)
        if sm.real_quick_ratio() < 0.8 or sm.quick_ratio() < 0.8:
            continue
        r = sm.ratio()
        for name, p in idx[k]:
            in_prov = bool(provs and p in provs)
            score = r + (0.04 if in_prov else 0) + (0.06 if fold(name) in known else 0)
            local = in_prov or fold(name) in known
            need = (0.83 if len(core) >= 6 else 0.86) if local else (0.86 if not provs else 0.93)
            if r >= need - (0.06 if fold(name) in known else 0) and (best is None or score > best[3]):
                best = (name, p, r, score)
    return best[:3] if best else None


def municipio(addr: str | None, prov=None, known=()) -> tuple[str, str] | None:
    """Pueblo (nombre oficial, provincia) que aparece en la dirección, si lo hay."""
    if not addr:
        return None
    provs = _prov_set(prov)
    known = {fold(k) for k in known}
    found = []
    for start, end, text, in_street in _candidates(addr):
        hit = _lookup(text, provs, known, fuzzy=False)
        if hit and (not in_street or (provs and hit[1] in provs) or fold(hit[0]) in known):
            in_parens = addr[:start].count("(") > addr[:start].count(")")
            found.append((not in_street, not in_parens, start, hit))
    if not found:
        return None
    hit = max(found, key=lambda x: x[:3])[3]  # fuera de la calle, fuera de paréntesis y lo más a la derecha
    return hit[0], hit[1]


def fix_address(addr: str | None, prov=None, known=()) -> str | None:
    """Corrige el pueblo mal escrito/transcrito por el más parecido del INE. Si ya hay un pueblo correcto, no toca nada."""
    if not addr or municipio(addr, prov, known):
        return addr
    provs = _prov_set(prov)
    knownf = {fold(k) for k in known}
    best = None
    for start, end, text, in_street in _candidates(addr):
        hit = _lookup(text, provs, knownf, fuzzy=True)
        if not hit or hit[2] >= 1.0:
            continue
        if in_street and not ((provs and hit[1] in provs) or fold(hit[0]) in knownf):
            continue
        if best is None or (hit[2], start) > (best[0], best[1]):
            best = (hit[2], start, end, hit[0])
    if not best:
        return addr
    _, start, end, name = best
    return addr[:start] + name + addr[end:]


def remember(u: dict, addr: str | None) -> None:
    """Apunta el pueblo de una dirección en la lista del usuario (lo más reciente primero) para afinar el audio."""
    provs = u.get("provincias") or ([u["provincia"]] if u.get("provincia") else None)
    t = municipio(addr, provs, u.get("lugares", []))
    if not t:
        return
    lug = [x for x in u.get("lugares", []) if fold(x) != fold(t[0])]
    u["lugares"] = ([t[0]] + lug)[:20]
