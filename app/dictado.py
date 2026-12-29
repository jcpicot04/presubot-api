"""Entender un dictado completo ("pues mira, pa la Carmen, el salón cuarenta metros a siete y cuatro puertas...").

No se corta la frase por las comas (Whisper las pone donde quiere). Se trabaja sobre las palabras:
  1. Cada palabra se lleva a su forma canónica (idiomas/, sectores/) sin perder dónde estaba en el texto original.
  2. Se reconocen y apartan: números hablados, fecha, IVA, descuento, anticipo, dirección, cliente, muletillas,
     correcciones ("treinta, no, cuarenta") y lo que dice que NO hay que hacer.
  3. Se marcan medidas (40 metros, 4 puertas, 3 habitaciones de 12, 4 por 3) y precios (a 7, por 300, todo por 900).
  4. Lo que queda son los trabajos, con sus palabras. Regla: UNA medida o UN precio dicho = UNA línea.
     "quitar el gotelé y pintar, 30 metros a 12" es una línea de 360 €, no dos.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache

from . import config, lugares, nlu
from .nlu import fold

re._MAXCACHE = 8192  # se usan más de 512 expresiones por dictado: con la caché de serie se recompilaban todas (10 veces más lento)

# ---------------------------------------------------------------- palabras con su sitio en el texto


@dataclass
class Tok:
    n: str  # forma canónica, plegada
    a: int  # dónde empieza y acaba en el texto original
    b: int
    k: str = "w"  # w palabra · p puntuación · n número
    v: float = 0.0
    u: str = ""  # "" contenido · f muletilla (como si no estuviera) · c corregido por él mismo · x ya usado (separa) · e medida o precio


_TOK = re.compile(r"\.{2,}|\d+(?:[.,'’]\d+)*|m2|[^\W\d_]+|\S|\n")
_SEP = {",": 1, ":": 1, "(": 1, ")": 1, "+": 1, "!": 1, "?": 1, "…": 1, ".": 2, ";": 2, "\n": 2}
_NL = "\u2424"


def _canon(text: str) -> list[Tok]:
    nlu.langs()
    frases, words = nlu._maps()
    s = "".join(c.lower() if len(c.lower()) == 1 else c for c in text)
    s = re.sub(r"(?<=[^\W\d_])-(?=[^\W\d_])", " ", s)
    a, b = list(range(len(s))), list(range(1, len(s) + 1))
    for pat, rep in frases:
        out, na, nb, last = [], [], [], 0
        for m in re.finditer(pat, s):
            r = m.expand(rep)
            if m.start() == m.end() or r == m.group(0):
                continue
            out += [s[last:m.start()], r]
            na += a[last:m.start()] + [a[m.start()]] * len(r)
            nb += b[last:m.start()] + [b[m.end() - 1]] * len(r)
            last = m.end()
        if last:
            s, a, b = "".join(out) + s[last:], na + a[last:], nb + b[last:]
    toks: list[Tok] = []
    for m in _TOK.finditer(s):
        w, ta, tb = m.group(0), a[m.start()], b[m.end() - 1]
        while tb > ta + 1 and text[tb - 1].isspace():
            tb -= 1
        if w[0].isdigit():
            toks.append(Tok(w, ta, tb, "n", _cifra(w)))
        elif re.match(r"\w", w) and w not in "ºª":
            for x in re.findall(r"m2|\w+", fold(words.get(fold(w), w))):
                toks.append(Tok(x, ta, tb))
        elif w in _SEP or w in "/%ºª" or w[0] == ".":
            toks.append(Tok("…" if w[0] == "." and len(w) > 1 else w, ta, tb, "p"))  # los puntos suspensivos son una duda, no un final
    return toks


def _cifra(s: str) -> float:
    s = s.replace("’", "'")
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", s):  # 1.200 · 1.210,50
        s = s.replace(".", "")
    elif re.fullmatch(r"[1-9]\d{0,2}(?:,\d{3})+", s):  # 1,200
        s = s.replace(",", "")
    s = re.sub(r"[,']", ".", s)
    if s.count(".") > 1:
        s = s.replace(".", "", s.count(".") - 1)
    return float(s)


_CENT = {"cientos": 100, "cientas": 100, "cents": 100, "centes": 100}


def _numeros(toks: list[Tok], text: str) -> list[Tok]:
    """"treinta y dos" -> 32 · "mil dos-cents" -> 1200 · "seis cincuenta", "seis con cincuenta" -> 6,50 · "seis y medio" -> 6,5"""
    U, mult, contables = nlu._UNITS, {**_CENT, **nlu._MULT}, _contables()
    out: list[Tok] = []
    i, n = 0, len(toks)

    def pal(j):
        return toks[j].n if 0 <= j < n else ""

    def es_num(j):
        if j >= n or toks[j].k == "p":
            return False
        if toks[j].k == "n":
            return True
        if toks[j].n in ("un", "una", "uno"):
            return pal(j + 1) in ("mil", "metro", "metros", "m2", "euro", "euros", "%")
        return toks[j].n in U or toks[j].n == "mil"

    def compone(i):
        if toks[i].k == "n":
            v, j = toks[i].v, i + 1
            if pal(j) == "mil":  # "2 mil 500"
                resto, j2 = compone(j + 1) if es_num(j + 1) and pal(j + 1) != "mil" else (0, j + 1)
                return (v * 1000 + resto, j2) if resto < 1000 else (v * 1000, j + 1)
            if pal(j + 1) == "euros" and re.fullmatch(r"\d{3}", pal(j)) and re.fullmatch(r"\d{1,2}", toks[i].n):
                return v * 1000 + toks[j].v, j + 1  # "1 800 euros"
            if v % 10 == 0 and v % 100 >= 30 and pal(j) == "y" and re.fullmatch(r"[1-9]", pal(j + 1)) and \
                    (pal(j + 2) in ("metros", "m2", "ml", "euros", "horas", ",", ".", "", "el", "la", "cada", "por", "%", ";", "\n") or
                     pal(j + 2) == "a" and pal(i - 1) != "a"):
                return v + toks[j + 1].v, j + 2  # el transcriptor escribe "30 y 2 metros", "a 40 y 5"
            return v, j
        total, cur, hay, j = 0.0, 0.0, False, i
        while j < n:
            w, v = pal(j), U.get(pal(j))
            if toks[j].k == "w" and v is not None:
                pega = cur % 10 == 0 and cur % 100 and v < 10 and text[toks[j - 1].b: toks[j].a] == "-"  # trenta-dos
                if hay and not (total and not cur) and not (cur and cur % 100 == 0 and v < 100) and not pega:
                    break
                cur += v
            elif w == "y" and hay and cur % 10 == 0 and cur % 100 and 0 < U.get(pal(j + 1), 99) < 10:
                if i and pal(i - 1) == "a" and (pal(j + 2) in contables or pal(j + 2).endswith("s") and pal(j + 2) not in ("euros", "metros", "horas", "los", "las") and
                                                 (_clase(pal(j + 2)) or pal(j + 2) in _estancias())):
                    break  # "a cuarenta y dos radiadores": son 40 € y luego 2 radiadores
                j += 1
                cur += U[pal(j)]
            elif w == "mil" and not total:
                total, cur = (cur or 1) * 1000, 0
            elif w in mult and 1 < cur < 10:
                cur *= mult[w]
            else:
                break
            hay, j = True, j + 1
        return total + cur, j

    while i < n:
        if not es_num(i):
            out.append(toks[i])
            i += 1
            continue
        if pal(i) == "dos" and out and out[-1].k == "n" and pal(i + 1) in ("techos", "paredes", "suelos"):  # gallego: "95 dos teitos"
            out.append(Tok("de", toks[i].a, toks[i].b))
            i += 1
            continue
        hablado = toks[i].k == "w"
        v, j = compone(i)
        fin = j  # hasta dónde llega el número en sí
        extra: list[Tok] = []  # la unidad que iba en medio: "seis euros con cincuenta"
        k = j + 1 if pal(j) == "euros" and pal(j + 1) in ("con", "y") else j
        dec, j2 = compone(k + 1) if pal(k) in ("con", "coma", "punto") and es_num(k + 1) else (0, 0)
        if pal(j) in ("metros", "euros", "m2", "ml") and pal(j + 1) == "y" and pal(j + 2) in ("medio", "media"):
            v, extra, j = v + 0.5, [toks[j]], j + 3
        elif pal(j) == "y" and pal(j + 1) in ("medio", "media"):
            v, j = v + 0.5, j + 2
            fin = j
        elif 0 < dec < 100 and dec == int(dec) and v == int(v) and \
                pal(j2) not in ("manos", "mano", "capas", "%", "metros", "m2") and pal(j2) not in contables:
            v += dec / (10 if dec < 10 and pal(j2) != "centimos" else 100)
            extra, j = [toks[j]] if k != j else [], j2 + (pal(j2) == "centimos")
            fin = fin if extra else j
        elif hablado and v == int(v) and 1 <= v <= 40 and j < n and toks[j].k == "w" and 10 <= U.get(pal(j), 0) < 100 and \
                (v % 10 or v <= 20):
            dec, j2 = compone(j)  # "seis cincuenta", "once veinticinco"
            if dec < 100 and pal(j2) not in ("metros", "m2", "ml"):
                v, j = v + dec / 100, j2
                fin = j
        elif pal(i - 1) == "a" and v == int(v) and v <= 40 and re.fullmatch(r"[1-9]\d", pal(j)) and \
                pal(j + 1) in ("euros", "el", "la", "", ",", "."):
            v, j = v + toks[j].v / 100, j + 1  # "a 6 50"
            fin = j
        if pal(j) == "y" and pal(j + 1) == "pico":
            j += 2
        elif pal(j) in ("metros", "euros") and pal(j + 1) == "y" and pal(j + 2) == "pico":
            extra, j = [toks[j]], j + 3
        out += [Tok(f"{v:.2f}".rstrip("0").rstrip("."), toks[i].a, toks[fin - 1].b, "n", round(v, 2)), *extra]
        i = j
    return out


def _despega(toks: list[Tok]) -> list[Tok]:
    """"a siete y veinte de techo a ocho" llega como "a 7,20 euros de techo a 8": son 7 € y 20 metros de techo."""
    for i in range(1, len(toks) - 4):
        t = toks[i]
        j = i + 1 + (toks[i + 1].n == "euros")
        if t.k == "n" and t.v != int(t.v) and toks[i - 1].n == "a" and toks[j].n == "de" and j + 3 < len(toks) and \
                toks[j + 1].n in ("techo", "techos", "pared", "paredes") and toks[j + 2].n == "a" and toks[j + 3].k == "n":
            q = float(round((t.v - int(t.v)) * 100))
            corte = max(t.a + 1, t.b - 2)
            return [*toks[:i], Tok(str(int(t.v)), t.a, corte, "n", float(int(t.v))), Tok("y", corte, corte),
                    Tok(f"{q:.0f}", corte, t.b, "n", q), Tok("metros", t.b, t.b), *_despega(toks[j:])]
    return toks


# ---------------------------------------------------------------- vocabulario

_PRON = {"lo", "la", "los", "las", "le", "les", "se", "me", "te", "li", "ho", "hi", "nos", "els"}
_PARTIC = {"de", "del", "la", "el", "los", "las", "y", "d", "l", "els", "les", "da", "do"}
# cosas que se cuentan (además de puertas, ventanas, radiadores... del sector)
_CONTABLES = set("""marcs marc marco marcos armario armarios mueble muebles cajon cajones estante estantes estanteria estanterias mesa mesas silla sillas
columna columnas pilar pilares pilars viga vigas biga bigues tirador tiradores marco marcos buzon buzones farola farolas taquilla taquillas banco bancos mampara mamparas
bote botes cubo cubos rollo rollos lata latas saco sacos plaza plazas foco focos enchufe enchufes tapa tapas hoja hojas
caja cajas cuadro cuadros letrero letreros toldo toldos lampara lamparas panel paneles pano panos punto puntos
manilla manillas picaporte picaportes bisagra bisagras cerradura cerraduras interruptor interruptores rejilla rejillas
portada portadas tramo tramos escalon escalones peldano peldanos calaix calaixos armari armaris taula taules cadira cadires""".split())
_NO_CONTAR = {"manos", "mano", "capas", "capa", "plantas", "planta", "personas", "colores", "tonos", "anos", "meses", "caras",
              "partes", "tipos", "veces", "lados", "alturas", "euros", "metros", "pisos", "viviendas", "casas", "las", "los", "mas",
              "menos", "cosas", "otros", "otras", "unidades", "horas", "dias", "ventanas_", "cadascunes", "mans"}
_BULTO = (r"(?:mano de obra|mano d obra|ma d obra|ma de obra|materiales?|materials?|desplazamientos?|despla[cz]aments?|"
          r"andamios?|dietas?|transportes?|transport|portes|proteccion(?:es)?|limpieza(?: final)?|trabajo|faena|feina|residuos|"
          r"contenedor|gastos|permisos?|viajes?)")
_VERBO = re.compile(r"[a-z]{2,}(?:ar|er|ir|re)(?:lo|la|los|las|ho)?$")
_ORG = set("""comunidad comunitat bar restaurante restaurant hotel hostal pension colegio col farmacia taller talleres asociacion
associacio clinica reformas construcciones construccions peluqueria panaderia tienda inmobiliaria grupo familia ayuntamiento
ajuntament gimnasio academia escuela residencia cafeteria empresa promociones obras servicios instalaciones muebles edificio
metalurgica metalurgicas asesoria gestoria bodega bodegas floristeria libreria estanco optica consultoria bufete notaria cerrajeria papeleria drogueria joyeria zapateria
lavanderia pasteleria fundacion laboratorio laboratorios almacenes consulta forn cofradia finca transportes cooperativa parroquia iglesia club centro supermercado carniceria ferreteria autoescuela camping apartamentos urbanizacion urbanitzacio chalet xalet residencial""".split())
_TITULO = {"senor", "senora", "sr", "sra", "don", "dona", "d", "senyor", "senyora", "srta", "sres", "senores"}
_PARIENTE = set("""vecino vecina vei veina primo prima cunado cunada cunat hermano hermana amigo amiga amic suegro suegra sogre sogra
jefe jefa tio tia madre padre mare pare hijo hija abuelo abuela sobrino sobrina companero companera avia avi tieta oncle cosina cosi germa germana meua meva meu cunyat cunyada nuera yerno nora gendre cuñao cunao cliente clienta chica chico
mujer hombre dona home senora senor familia novio novia hermanos padres vecinos casero casera inquilino inquilina""".split())
_NO_NOMBRE = set("""hola buenas buenos bueno mira oye vale pues apunta quiero necesito hazme haz hoy manana ahora luego primero
exteriores exterior interiores interior fuera dentro toda todo todos eso esto ella ellos aqui alli casa obra terminar acabar
empezar cuando nada mano favor presupuesto factura iva total trabajo trabajos material pintar uno una dos urgente perfecto ojo importante atencion nota total""".split()) | nlu._NOT_NAME


@lru_cache
def _estancias() -> frozenset:
    return frozenset(nlu.vocab()["estancias"])


@lru_cache
def _contables() -> frozenset:
    """Palabras que se cuentan por unidades: las del sector que van por unidad + muebles, botes..."""
    ws = {k for p in nlu.vocab()["partidas"] if p["unidad"] == "ud" for k in p["claves"]
          if " " not in k and not _VERBO.match(k) and k not in ("carpinteria", "radiado", "brancal")}
    return frozenset(ws | _CONTABLES)


@lru_cache
def _nombres() -> tuple[frozenset, frozenset, frozenset]:
    """datos/nombres.json: nombres de pila claros, los que también son palabras ("rosa", "clara") y apellidos corrientes."""
    d = json.loads((config.ROOT / "datos" / "nombres.json").read_text(encoding="utf-8"))
    return frozenset(d["nombres"]), frozenset(d["dudosos"]), frozenset(d["apellidos"])


def _clase(s: str) -> dict | None:
    """Tipo interno de trabajo (sin contar lo que dice que va «sin»)."""
    return nlu._match_partida(re.sub(r"\bsin (?:\w+(?:ar|er|ir|re) )?(?:(?:el|la|los|las|l|els|es|lo) )?\w+", " ", s) if " sin " in f" {s} " else s)


def _es_oficio(w: str) -> bool:
    return w in _estancias() or bool(nlu._match_partida(w))


_TAREAS = set("""lacado lacados reforma reformas reparacion pintado pintada tratamiento arreglo arreglos barnizado limpieza trabajo trabajos suelo
suelos material materiales mano serian seria son hay toda todo todas todos entero entera piso casa local iva cif nif dni telefono movil factura
presupuesto metros euros ponlo apunta serian por con sin una uno dos tres habitacion interior exterior desplazamiento desplazamientos andamio andamios transporte transportes limpieza gastos permisos residuos contenedor
precio dietas plastico plasticos descuento anticipo""".split())


def _corriente(t: str) -> bool:
    """¿Es una palabra del oficio o del montón, y por tanto no un apellido?"""
    base = re.sub(r"(?:le|les|lo|la|los|las)$", "", t)
    part = re.sub(r"(?:ado|ada|ados|adas|ando)$", "ar", t)
    return t in _TAREAS or _es_oficio(t) or t in _contables() or t in nlu._LEAD | nlu._EDGE | nlu._NAME_BREAK | nlu._STOP_NAME | _NO_NOMBRE | _VIA or \
        any(_VERBO.match(x) and (x in nlu._NAME_BREAK or bool(nlu._match_partida(x))) for x in (base, part)) or t in nlu._UNITS or t.endswith("mente") or _VERBO.match(t) and len(t) > 5 and t not in _nombres()[2] | _nombres()[0]


def _mayusculas(text: str) -> str:
    """Un mensaje escrito sin mayúsculas: se las devuelve a nombres, negocios y calles, que es como se reconocen después."""
    claros, dudosos, apellidos = _nombres()
    ws = [(m.start(), m.end(), fold(m.group(0))) for m in re.finditer(r"[^\W_]+", text)]
    out, n, sube = list(text), len(ws), set()
    pega = lambda i: i + 1 < n and re.fullmatch(r"[ '’]+", text[ws[i][1]: ws[i + 1][0]])  # noqa: E731
    w = lambda i: ws[i][2] if 0 <= i < n else ""  # noqa: E731
    llama = {"para", "per", "a", "al", "de", "cliente", "client", "clienta", "llama", "presupuesto", "pressupost", "factura", "senora", "senor",
             "senyora", "senyor", "don", "dona", "lo", "la", "el", "en", "na", "vecina", "vecino", "mujer", "cunado", "amigo", "amiga", "primo", "prima"}
    i = 0
    while i < n:
        t, prev = w(i), w(i - 1)
        if t in claros or t in dudosos and prev in llama - {"la", "el", "de"} and not (prev == "a" and w(i + 1).isdigit()):
            sube.add(i)
            while pega(i):
                sig = w(i + 1)
                if sig in apellidos and not (sig in _estancias() or sig in _contables()) or sig in claros or \
                        prev in llama and not _corriente(sig) and len(sig) > 3 and not sig[0].isdigit() and len(sube) < 60 and sig not in dudosos:
                    i += 1
                    sube.add(i)
                    if w(i) not in apellidos | claros:
                        break  # un apellido poco corriente, y no más
                elif sig in ("de", "del") and w(i + 2) in apellidos and pega(i + 1) and not _corriente(w(i + 2)):
                    i += 2
                    sube.add(i)
                else:
                    break
        elif t in _ORG and prev in ("para", "per", "a", "al", "de", "del", "factura", "el", "la", "els") and pega(i) and \
                (not _corriente(w(i + 1)) and w(i + 1) not in _PARTIC and not w(i + 1)[0].isdigit() or w(i + 1) in ("la", "el", "los", "las", "casa") and
                 w(i + 2) and not _corriente(w(i + 2))) and not (t in ("casa", "obra", "edificio", "finca", "chalet", "xalet") and prev in ("el", "la", "del")):
            sube.add(i)
            for j in range(i + 1, min(i + 4, n)):
                if not pega(j - 1) or _corriente(w(j)) and w(j) not in ("la", "el", "los", "las", "casa") or w(j)[0].isdigit():
                    break
                if w(j) not in ("la", "el", "los", "las") or j == i + 1:
                    sube.add(j)
                i = j
        i += 1
    via = r"\b(?:calle|c/|carrer|avenida|avda\.?|avinguda|plaza|pla[cç]a|paseo|passeig|camino|cam[ií]|carretera|ronda|traves[ií]a|r[uú]a)\s+"
    for m in re.finditer(rf"{via}((?:(?:de|del|la|el|los|las|dels|les|san|santa|l['’]|d['’])\s*)*)([^\W\d_]+)((?:\s+[^\W\d_]+){{0,4}}?)\s*,?\s*\d{{1,4}}\b(?!\s*(?:metros|m2|euros|m\b|ml))", text):
        resto = [fold(x) for x in m.group(3).split()]
        if fold(m.group(2)) in ("y", "hay", "son", "a") or any(_corriente(x) and x not in apellidos and x not in _PARTIC for x in resto):
            continue
        out[m.start(2)] = out[m.start(2)].upper()
        for x in re.finditer(r"[^\W\d_]{4,}", m.group(3)):
            out[m.start(3) + x.start()] = out[m.start(3) + x.start()].upper()
        cola = re.match(r"(?:[\s,]+(?:(?:puerta|piso|planta|escalera|esc|pta|bajo|izquierda|derecha|primero|segundo|tercero|cuarto|quinto|\d+[ºª]?|[a-h])\b))*[\s,]*(?:(?:de|en|a)\s+)?",
                        text[m.end():])
        i0 = m.end() + cola.end()
        pal = re.match(r"[^\W\d_]+(?:\s+[^\W\d_]+){0,3}", text[i0:])
        ps = pal.group(0).split() if pal else []
        for k in range(len(ps), 0, -1):
            nom = " ".join(ps[:k])
            if not _corriente(fold(ps[0])) and lugares._lookup(nom, None, set(), fuzzy=False):
                for x in re.finditer(r"[^\W\d_]{3,}", text[i0: i0 + len(nom)]):
                    out[i0 + x.start()] = out[i0 + x.start()].upper()
                break
    for i in sube:
        out[ws[i][0]] = out[ws[i][0]].upper()
    r = "".join(out)
    return r if len(r) == len(text) else text


# ---------------------------------------------------------------- la frase

_NN = r"\d+(?:\.\d+)?"
N = rf"({_NN})"


class Frase:
    def __init__(self, text: str):
        self.minus = len(text) > 1 and text[1:] == text[1:].lower()  # escrito deprisa, sin mayúsculas
        self.text = _mayusculas(text) if self.minus else text
        self.toks = _despega(_numeros(_canon(self.text), self.text))

    def render(self) -> tuple[str, list[int]]:
        """Texto canónico, una palabra por espacio («¦» lo ya usado, «§» medidas y precios) + a qué palabra va cada letra."""
        parts, at, prev = [], [], ""
        for i, t in enumerate(self.toks):
            if t.u in ("f", "c"):
                continue
            w = {"x": "¦", "e": "§"}.get(t.u) or (_NL if t.n == "\n" else t.n)
            if w == prev and w in "¦§":
                continue
            prev = w
            parts.append(w)
            at += [i] * (len(w) + 1)
        return " ".join(parts), at

    def marca(self, pat: str, uso: str, si=None, veces: int = 60, solapa: bool = False) -> int:
        """Busca pat en el texto canónico y da ese uso a las palabras que ocupa (el grupo «q» si lo hay)."""
        rx, hechos = re.compile(pat), 0
        for _ in range(veces):
            s, at = self.render()
            m = rx.search(s)
            while m and (m.start() == m.end() or (si and not si(m, at, s))):
                m = rx.search(s, m.start() + 1 if solapa else max(m.end(), m.start() + 1))
            if not m:
                break
            a, b = m.span("q" if "q" in rx.groupindex and m.group("q") else 0)
            while b > a and s[b - 1] == " ":
                b -= 1
            while a < b and s[a] == " ":
                a += 1
            for i in range(at[a], at[b - 1] + 1):
                if self.toks[i].u in ("", "f", "c"):
                    self.toks[i].u = uso
            hechos += 1
        return hechos

    def usa(self, i: int, j: int, uso: str = "x"):
        for t in self.toks[i:j]:
            t.u = uso

    def crudo(self, i: int) -> str:
        return self.text[self.toks[i].a: self.toks[i].b]

    def mayus(self, i: int) -> bool:
        return 0 <= i < len(self.toks) and self.toks[i].k == "w" and self.crudo(i)[:1].isupper() and " " not in self.crudo(i)

    def pal(self, i: int) -> str:
        """Palabra canónica libre en i ("" si no hay o ya está usada)."""
        return self.toks[i].n if 0 <= i < len(self.toks) and self.toks[i].u == "" else ""


# ---------------------------------------------------------------- dirección

_VIA = {"calle", "avenida", "avda", "av", "plaza", "pza", "paseo", "camino", "carretera", "ctra", "urbanizacion", "urb", "barrio",
        "ronda", "travesia", "poligono", "partida"}
_VIA_CLARA = {"calle", "avenida", "avda", "av", "c", "ctra"}
_ORD = {"primero", "primer", "primera", "segundo", "segunda", "segon", "segona", "tercero", "tercer", "tercera", "cuarto", "cuarta",
        "quart", "quarta", "quinto", "quinta", "cinque", "sexto", "sexta", "septimo", "octavo", "noveno", "decimo", "atico", "bajo",
        "bajos", "entresuelo", "izquierda", "izq", "derecha", "dcha", "dreta", "esquerra", "centro", "baixos"}
_PISO = {"piso", "planta", "puerta", "pta", "escalera", "esc", "portal", "bloque", "numero", "num", "n", "km", "kilometro"}
_NUM_PORTAL = {"numero", "num", "n"}


def _pueblo(f: Frase, i: int) -> int:
    """Si en i empieza un municipio ("Teruel", "Ciudad Real"), dónde acaba; si no, i."""
    for j in range(min(i + 4, len(f.toks)), i, -1):
        ts = f.toks[i:j]
        if all(t.k == "w" and t.u == "" for t in ts) and f.mayus(i) and f.mayus(j - 1) and not _es_oficio(ts[0].n) and \
                lugares._lookup(f.text[ts[0].a: ts[-1].b], None, set(), fuzzy=False):
            return j
    return i


def _direccion(f: Frase) -> str | None:
    T, n, w = f.toks, len(f.toks), f.pal
    no_portal = {"metros", "m2", "euros", "ml", "m", "%"} | _contables() | _estancias()

    def portal(x):
        return x < n and T[x].k == "n" and not T[x].u and T[x].v == int(T[x].v) and T[x].v < 10000 and (
            w(x + 1) not in no_portal or w(x + 1) in _PISO and x + 2 < n and T[x + 2].k == "n" or w(x + 1) in _ORD and w(x + 2) in _ORD)

    for i in range(n):
        if T[i].k != "w" or T[i].u or not (T[i].n in _VIA or T[i].n == "c" and w(i + 1) in ("/", ".")):
            continue
        j = i + 1
        while w(j) in ("/", "."):
            j += 1
        k = j
        while w(k) in _PARTIC:
            k += 1
        if not w(k) or T[k].k == "p":
            continue
        if w(i - 1) in ("propietarios", "vecinos", "propietaris", "veins") and not any(portal(x) for x in range(i + 1, min(i + 6, n))):
            continue  # "comunidad de propietarios Avenida Sur": es su nombre
        # un nombre en mayúscula o un portal cerca; no "la puerta de la calle, 130 euros"
        e = k
        while w(e) and T[e].k == "w":
            t = T[e].n
            if e > k and (t in ("hay", "son", "que", "telefono", "nif", "cif", "dni", "tel", "movil", "con") or t in _NUM_PORTAL or
                          not f.mayus(e) and (_es_oficio(t) or _VERBO.match(t)) or t in ("y", "en", "para") and not f.mayus(e + 1)):
                break
            e += 1
        while e > k + 1 and T[e - 1].n in _PARTIC:
            e -= 1
        x = e
        if w(x) == "," and (portal(x + 1) or w(x + 1) in _NUM_PORTAL):
            x += 1
        if w(x) in _NUM_PORTAL:
            x += 1
            while w(x) in ("º", ".", "o"):
                x += 1
        if not f.mayus(k) and not ((T[i].n in _VIA_CLARA or T[k].k == "n") and (portal(x) or portal(k))):
            continue
        if T[k].k == "n":  # "calle 13"
            e = x = k
        if portal(x):
            e = x + 1
            while e < n:  # letra, piso, puerta, escalera
                y = e + (w(e) == ",")
                t = w(y)
                if not t:
                    break
                fin = w(y + 1) in ("", ",", ".", "\n", ";")
                if T[y].k == "w" and re.fullmatch(r"[a-h]", t) and (f.mayus(y) or fin and (y == e or t not in "ae")):
                    e = y + 1
                elif t in _ORD and w(y + 1) not in ("de", "el", "la"):
                    e = y + 1
                elif t in _PISO and (portal(y + 1) or w(y + 1) in _ORD or w(y + 1) == "baja" or
                                     re.fullmatch(r"[a-h]", w(y + 1)) and f.mayus(y + 1)):
                    e = y + 2
                elif T[y].k == "n" and w(y + 1) in ("º", "ª"):
                    e = y + 2
                elif t in "ºª" or y > e and re.fullmatch(r"\d{5}", t):
                    e = y + 1
                elif y > e and T[y].k == "n" and T[y].v == int(T[y].v) and T[y].v < 100 and (w(y + 1) in ("ª", "º") or re.fullmatch(r"[a-h]", w(y + 1))
                                                                                              and w(y + 2) in ("", ",", ".")):
                    e = y + 2
                elif y == e and portal(y) and "-" in f.text[T[e - 1].b: T[y].a]:
                    e = y + 1  # portal compuesto con guión: "carrer 9-3", "calle Mayor 12-14"
                else:
                    break
        # el pueblo: ", en Teruel", " de Xàtiva", ", Alzira", ", 46800 Xàtiva (València)", ", código postal 46800, Xàtiva"
        y = e + (w(e) == ",")
        cp_kw = False
        if w(y) in ("codigo", "codi") and w(y + 1) == "postal":
            y += 2
            cp_kw = True
        elif w(y) == "cp":
            y += 1
            cp_kw = True
        if re.fullmatch(r"\d{4,5}" if cp_kw else r"\d{5}", w(y)):
            y += 1
            e = y
            if w(y) == ",":
                y += 1
        q = y + (w(y) in ("de", "en", "a", "d"))
        z = _pueblo(f, q)
        if z == q and f.mayus(q) and w(q) and not _es_oficio(T[q].n) and (q > y or w(q + 1) in (",", ".", "")) and \
                lugares._lookup(f.crudo(q), None, set(), fuzzy=True):
            z = q + 1  # mal oído: "Carcaixen"
        if z > q:
            e = z + (3 if w(z) == "(" and w(z + 2) == ")" else 0)
        raw = f.text[T[i].a: T[e - 1].b].strip(" ,.")
        ini = i
        while w(ini - 1) in ("la", "el", "en", "a", "al", "l", "vive", "viu", "viven", "que", "direccion", "adreca", "es", "esta",
                             "obra", "ubicado", "sita", ",") or w(ini - 1) == ":" and w(ini - 2) in ("direccion", "obra"):
            ini -= 1
        f.usa(ini, e)
        d = re.sub(r"(?<![\w'’])[^\W\d_]+", lambda m: m.group(0) if m.start() and fold(m.group(0)) in _ORD | _PISO - {"n"} else
                   m.group(0)[0].upper() + m.group(0)[1:], raw)
        for p in ("de", "del", "la", "el", "dels", "en", "a", "los", "las", "les"):
            if re.search(rf"\s{p}\s", raw):
                d = re.sub(rf"(?<=\s){p.capitalize()}(?=\s)", p, d)
        return re.sub(r"\bD(?=['’])", "d", d)
    # Código postal suelto sin calle previa: "Código postal 46005, Valencia."
    for i in range(n):
        if T[i].u:
            continue
        k = i + 2 if w(i) in ("codigo", "codi") and w(i + 1) == "postal" else (i + 1 if w(i) == "cp" else 0)
        if not k or not re.fullmatch(r"\d{4,5}", w(k)):
            continue
        e = k + 1
        y = e + (w(e) == ",")
        q = y + (w(y) in ("de", "en", "a", "d"))
        z = _pueblo(f, q)
        if z == q and f.mayus(q) and w(q) and not _es_oficio(T[q].n) and (q > y or w(q + 1) in (",", ".", "")) and \
                lugares._lookup(f.crudo(q), None, set(), fuzzy=True):
            z = q + 1
        if z > q:
            e = z + (3 if w(z) == "(" and w(z + 2) == ")" else 0)
        raw = f.text[T[i].a: T[e - 1].b].strip(" ,.")
        ini = i
        while w(ini - 1) in ("el", "con", "en", "de", "y", ","):
            ini -= 1
        f.usa(ini, e)
        return raw
    return None


# ---------------------------------------------------------------- cliente


_FIESTA = {"navidad", "navidades", "nadal", "nochebuena", "nochevieja", "fallas", "falles", "pascua", "pascuas", "pasqua", "pasques", "carnaval", "carnavales"}
_CUANDO = {"antes", "despues", "vuelta", "abans", "despres", "tornada", "finales", "finals", "principios", "principis", "partir", "dia", "dias", "puente", "pont",
           "vispera", "visperas", "vacaciones", "vacances", "fiestas", "festes"}


def _es_fecha(f: Frase, j: int) -> bool:
    """"Antes de Reyes", "después de San Juan", "lo quieren para Navidad": eso es cuándo, no el cliente."""
    w, k = f.pal, j - 1
    while w(k) in ("la", "el", "las", "los", "les", "els", "l"):
        k -= 1
    if w(k) in ("de", "del", "d") and w(k - 1) in _CUANDO or w(k) in ("pasado", "pasada", "pasadas", "pasados", "passat", "passada", "passades"):
        return True
    fiesta = w(j) in _FIESTA and not f.mayus(j + 1) or w(j) in ("semana", "setmana") and w(j + 1) == "santa"
    if not fiesta or w(k) not in ("para", "per", "a", "por", "en", "desde", "hasta", "de", "des", "fins"):
        return False
    k -= w(k) == "a" and w(k - 1) == "per"
    return w(k - 1) not in ("presupuesto", "pressupost", "factura")


def _nombre(f: Frase, i: int, minus: bool) -> tuple[str | None, int, int]:
    """Nombre que empieza en i -> (nombre, principio, final). minus: se acepta en minúsculas (mensajes escritos)."""
    T, n, w = f.toks, len(f.toks), f.pal
    j, pariente = i, False
    while j < n:
        t = w(j)
        if t in ("a", "en") and pariente:
            break  # "para mi tía a Torrevieja": eso es el pueblo
        if T[j].u in ("f", "c") or t in _TITULO or t in _PARIENTE and t != "familia" and not f.mayus(j) or t == "." and w(j - 1) in _TITULO or \
                t in ("el", "la", "los", "las", "l", "un", "una", "mi", "mis", "su", "en", "na", "a", "es", ":") and not f.mayus(j) or \
                t in ("la", "el") and j == i and not f.mayus(j + 1) or t == "," and pariente and f.mayus(j + 1):
            pariente |= t in _PARIENTE - _TITULO
            j += 1
        else:
            break
    t = w(j)
    if not t or T[j].k != "w" or _es_fecha(f, j):
        return None, i, i
    org, cap, ini = t in _ORG, f.mayus(j), j
    if not org and (t in _PARTIC or _es_oficio(t) or t in _NO_NOMBRE or t in nlu._STOP_NAME or t in _VIA or t in nlu._MONTHS and not (cap and t in _nombres()[0] | _nombres()[1] and w(i - 1) not in ("de", "en", "")) or t in _contables() and not cap or
                    _VERBO.match(t) and not cap or
                    not cap and (not minus or t in nlu._LEAD | nlu._NAME_BREAK or t.endswith("mente") or len(t) < 3)):
        return None, i, i
    if (pariente or org and not minus and t not in ("comunidad", "comunitat", "familia")) and not cap and not (org and f.mayus(j + 1)):
        return None, i, i
    words, ap = [f.crudo(j)], _nombres()[2]
    j += 1
    while w(j) and T[j].k == "w" and len(words) < 7:
        t = w(j)
        if f.mayus(j) and not (not org and t in ("en", "con", "por", "y", "es", "son", "hay", "per", "amb", "a", "que", "para")) and not (not org and t not in ap and fold(f.crudo(j)) not in ap and (t in nlu._NAME_BREAK or _es_oficio(t) or t in _TAREAS or t in _NO_NOMBRE or t in ("gracias", "gracies"))):
            words.append(f.crudo(j))
        elif t in _PARTIC | {"vecinos", "propietarios", "veins", "propietaris", "nuestra", "san"} or org and t == "al":
            k = j
            while (w(k) in _PARTIC or org and w(k) == "al") and not f.mayus(k):
                k += 1
            grupo = w(k) in ("vecinos", "propietarios", "veins", "propietaris")
            if not (w(k) and T[k].k == "w" and (
                    org and (f.mayus(k) or grupo or minus and not _es_oficio(w(k))) or
                    not org and k > j and f.mayus(k) and t != "y" and _pueblo(f, k) == k and not _es_oficio(w(k)))):
                break
            words += [f.crudo(x) for x in range(j, k + 1)]
            j = k
        elif not cap or org and minus:
            if _corriente(t) or \
                    t in ("en", "con", "por", "que", "a", "para", "si", "no", "c", "nif", "cif", "dni", "tel", "telefono") or len(words) > 3:
                break
            words.append(f.crudo(j))
        else:
            break
        j += 1
    while len(words) > 1 and fold(words[-1]) in _PARTIC:
        words.pop()
        j -= 1
    # "Comunidad de Propietarios Echegaray 17, ...": el portal forma parte del nombre, no es un importe
    if fold(words[0]) in ("comunidad", "comunitat") and len(words) > 1 and j < n:
        x = j + (1 if w(j) in _NUM_PORTAL else 0)
        while x > j and w(x) in ("º", ".", "o"):
            x += 1
        if x < n and T[x].k == "n" and not T[x].u and T[x].v == int(T[x].v) and 1 <= T[x].v <= 500 \
                and (x + 1 >= n or T[x + 1].k == "p" and w(x + 2) not in ("por", "per")):
            words += [f.crudo(k) for k in range(j, x + 1)]
            j = x + 1
    baja = _PARTIC | {"vecinos", "propietarios", "veins", "propietaris"} if cap else _PARTIC
    nom = " ".join(x if x[0].isupper() or k and fold(x) in baja else x[:1].upper() + x[1:] for k, x in enumerate(words))
    return nom, ini, j


def _cliente(f: Frase) -> str | None:
    T, n, w = f.toks, len(f.toks), f.pal
    claros, dudosos, _ = _nombres()
    # Whisper y el teclado del móvil ponen mayúsculas; si el mensaje va todo en minúsculas, valen los nombres en minúscula
    todo_minus = f.minus or not any(f.mayus(i) for i in range(1, n))

    def pru(i, minus, ini=None, fuerte=False):
        nom, a, b = _nombre(f, i, minus)
        if not nom or not fuerte and _pueblo(f, a) >= b and fold(nom.split()[0]) not in claros | dudosos | {"santiago", "rosario"}:
            return None
        k = b  # "para la clienta Sandra, no, Sonia" -> Sonia
        while w(k) in (",", ".", "…", "no", "digo", "perdona", "perdon", "mejor", "dicho", "eh", "que", "bueno"):
            k += 1
        if any(T[x].n in ("no", "digo", "perdona", "perdon", "dicho", "bueno") for x in range(b, k)):
            m = k
            while w(m) in ("la", "el", "a", "para"):
                m += 1
            otro, a2, b2 = _nombre(f, m, False)
            if otro and f.mayus(a2):
                nom, b = otro, b2
        k = b + (w(b) == "," and w(b + 1) in ("el", "la"))  # "Pepi la del quinto", "Paco, el del bar"
        if w(k) in ("el", "la") and w(k + 1) in ("de", "del"):
            z = k
            while w(z) and T[z].k == "w" and not (z > k + 2 and w(z) in ("li", "le", "les", "me", "nos", "he", "hay", "quiere", "vol", "que", "voy", "vaig", "vamos", "tengo")):
                z += 1
            if z - k <= 6 and not (z < n and T[z].k == "n"):
                b = z
        if w(b) in ("en", "de"):  # "Xosé en Lousame"
            p = _pueblo(f, b + 1)
            b = p if p > b + 1 else b
        f.usa(i if ini is None else ini, b)
        return nom

    def atras(ini, pals):
        while w(ini - 1) in pals and not (w(ini - 1) in ("una", "uno", "un") and w(ini - 2) == "cada"):
            ini -= 1
        return ini

    s = [w(i) for i in range(n)]
    for i in range(n - 1):
        if s[i] == "se" and s[i + 1] in ("llama", "llaman") or s[i] == "nombre" and s[i + 1] == "de" and i and s[i - 1] == "a":
            ini = i - (i > 0 and s[i - 1] in ("a", "que"))
            q = next((x for x in range(ini - 1, max(ini - 9, -1), -1) if s[x] in ("para", "a")), None)
            if q is not None and set(s[q:ini]) & _PARIENTE and not any(t.k == "n" for t in T[q:ini]):
                ini = q  # "para la chica del tercero, que se llama Miriam"
            elif ini and s[ini - 1] in _PARIENTE:  # "para una señora que se llama Encarna"
                ini = atras(ini, _PARIENTE | {"una", "un", "la", "el", "para", "es", "a", "mi"})
            if r := pru(i + 2, True, ini, True):
                return r
    for i in range(n):
        if s[i] in ("cliente", "clienta") and not (i and s[i - 1] in ("mi", "un", "una")):
            j = i + 1
            while j < n and s[j] in ("es", ":", "la", "el", ",", ".", "…", "eh", "na", "en", "se", "llama"):
                j += 1
            if j < n and s[j] != "a" and (r := pru(j, True, atras(i, {"la", "el", "para", "a"}), True)):
                return r
    for i in range(1, n):  # "Comercial Tejada SL", "Pinturas Ros, S.L."
        z = i - (s[i - 1] == ",")
        if (s[i] in ("sl", "slu", "sa", "sll", "scp", "sccl") or s[i] == "s" and s[i + 1: i + 3] in ([".", "l"], [".", "a"])) and f.crudo(i)[:1].isupper() and f.mayus(z - 1):
            a = z - 1
            while a > 0 and s[a - 1] and (
                f.mayus(a - 1)
                or s[a - 1] in _ORG and (a == 1 or s[a - 2] in ("para", "a", "de", "cliente", "la", "el", ","))
                or s[a - 1] in ("y", "de", "e", "del", "la", "los", "las", "el") and (
                    f.mayus(a - 2) or a > 1 and s[a - 2] in _ORG or a > 2 and s[a - 2] == "de" and f.mayus(a - 3)
                )
                or a > 1 and s[a - 2] in _ORG and (a == 2 or s[a - 3] in ("para", "a", "de", "cliente", "la", "el", ",")) and not _es_oficio(s[a - 1])
            ) and s[a - 1] not in ("para", "factura", "presupuesto", "cliente", "a") and z - a < 6:
                a -= 1
            b = i + 1 if s[i] != "s" else i + 3 + (w(i + 3) == ".")
            nom = f.text[T[a].a: T[b - 1].b]
            nom = nom[:1].upper() + nom[1:]
            f.usa(a - (a > 0 and s[a - 1] in ("para", "a", "de", "cliente")), b)
            return nom
    if n > 2 and f.mayus(0) and s[0] in claros | dudosos and re.match(r"[a-z]{3,}(?:ar|er|ir)$", s[1]) and _VERBO.match(s[1]):  # "Marcos pintar fachada 1500 euros"
        f.usa(0, 1)
        return f.crudo(0)
    paras = [i for i in range(n) if s[i] == "para"]
    if s[:2] == ["pero", "a"]:  # "Per a Maria" mal oído como "Pero a María"
        paras.insert(0, 1)
    for i in paras:
        if r := pru(i + 1 + (w(i + 1) == "cada" and f.mayus(i + 2)), todo_minus or i <= 5 and not (i and s[i - 1] in ("pintura", "esmalte")),
                    atras(i, {"es", "este", "esta", "presupuesto", "factura", "un", "una", "la", "el", "hazme", "haz", "me", "fes", "necesito", "quiero"}), True):
            return r
    if s[:1] == ["pere"] and s[1] in claros and s[1].endswith("a") and f.mayus(1):  # "Per a Maria" oído como "Pere Maria"
        if r := pru(1, False, 0):
            return r
    for i in range(min(n, 8)):  # "un presupuesto pa Charo" oído como "un presupuesto pacharo"
        if s[i] and (not i or s[i - 1] in ("presupuesto", "factura")) and s[i] not in claros | dudosos and \
                (m := re.match(r"(?:para|pa)(\w{3,})$", s[i])) and m.group(1) in claros | dudosos:
            f.usa(i, i + 1)
            return m.group(1).capitalize()
    es_nombre = lambda x: s[x] in claros or s[x] in dudosos and f.mayus(x) and not (  # noqa: E731
        s[x] == "segundo" and w(x + 1) == "," and re.match(r"[a-z]{3,}(?:ar|er|ir)$", w(x + 2)))
    for i in range(n - 1):  # "Factura per Enric Soriano", "Per Andreu, pintar..."
        if s[i] in ("por", "per") and (not i or s[i - 1] in ("presupuesto", "factura")) and f.mayus(i + 1) and es_nombre(i + 1):
            if r := pru(i + 1, s[i + 1] in claros, i):
                return r
    for i in range(2, n - 1):  # "acabo de hablar con Remigio", "he quedado con la Merche"
        if s[i] in ("con", "amb") and s[i - 1] in ("hablar", "hablado", "estado", "quedado", "hable", "parlar", "parlat", "quedat", "estat", "reunido", "visto") and (
                f.mayus(i + 1) or es_nombre(i + 1) or s[i + 1] in ("la", "el") and f.mayus(i + 2)):
            if r := pru(i + 1, todo_minus, i, True):
                return r
    for i in range(1, min(n - 1, 25)):  # "los de la gestoría, Asesores Montiel, quieren que..."
        if s[i - 1] == "," and f.mayus(i) and f.mayus(i + 1) and w(i + 2) == "," and s[i + 3: i + 4] and s[i + 3] in ("quiere", "quieren", "me", "vol", "volen", "necesitan", "necesita"):
            f.usa(i, i + 2)
            return f"{f.crudo(i)} {f.crudo(i + 1)}"
        if s[i - 1] in _ORG and f.mayus(i) and s[i + 2: i + 3] and s[i + 2] in ("quiere", "quieren", "vol", "volen", "necesitan", "necesita") and f.mayus(i + 1):
            f.usa(atras(i - 1, {"la", "el", "los", "las", "de", "del"}), i + 2)  # "los de la gestoría Asesores Montiel quieren que..."
            return f"{f.crudo(i)} {f.crudo(i + 1)}"
    for i in range(n - 1):  # "me ha llamado Ramiro", "Ramiro quiere que..."
        if s[i] in ("llamado", "llama", "llamo", "venido", "vino", "escrito", "escribio", "pedido", "pidio", "dicho", "trucat", "cridat", "vingut",
                    "demanat") and f.mayus(i + 1) or \
                s[i] in ("presupuesto", "factura") and (f.mayus(i + 1) or es_nombre(i + 1)) and not _es_oficio(s[i + 1]) and s[i + 1] not in _TAREAS and not (_VERBO.match(s[i + 1]) and not es_nombre(i + 1)):
            if r := pru(i + 1, todo_minus, i - 2 if i > 1 and s[i - 2: i] == ["me", "ha"] else i + (s[i] in ("presupuesto", "factura")), i > 1 and s[i - 2: i] == ["me", "ha"] or i > 0 and s[i - 1: i + 1] == ["me", "llama"]):
                return r
        if s[i] in ("quiere", "vol") and i and s[i - 1] == "que" and (x := i + 1 + (s[i + 1] in ("la", "el", "en", "na"))) < n and f.mayus(x) and x + 1 < n and s[x + 1] in ("es", ","):
            if r := pru(i + 1, False, i + 1, True):  # "lo que quiere la Consuelo es pintar..."
                return r
        if es_nombre(i) and s[i + 1] in ("quiere", "adquiere", "me", "necesita", "dice", "pide", "vol", "diu", "necessita", "demana"):
            if r := pru(i, todo_minus, atras(i, _PARIENTE | {"mi", "la", "el"}) if i and s[i - 1] in _PARIENTE else i):
                return r
    for i in range(n - 1):  # "le cobro a Manolo", "un presupuesto a Fernando", "A Ricardo le voy a pintar", "factura de Rubén"
        previo, sig = s[i - 1] if i else "", s[i + 1]
        cap = f.mayus(i + 1) or sig in _TITULO | _PARIENTE | _ORG | {"la", "el", "mi", "un", "una"} and any(
            f.mayus(x) and all(s[y] in _TITULO | _PARIENTE | _ORG | {"mi", "la", "el"} for y in range(i + 2, x)) for x in range(i + 2, min(i + 5, n)))
        if s[i:i + 2] == ["a", "l"] and i + 2 < n and s[i + 2] in _ORG and (r := pru(i + 2, True, i, True)):  # "factura a l'Ajuntament de Silla"
            return r
        if s[i] in _ORG and cap and previo in ("euros", "iva", "factura", "presupuesto", "") and i and (z := next((x for x in range(i + 1, min(i + 5, n)) if s[x] == "por"), None)) and \
                z + 1 < n and _VERBO.match(s[z + 1]) and (r := pru(i, True, i, True)):  # "factura de 600 euros a Asesoría Beltrán por pintar...", sin la «a»
            return r
        if s[i] == "a" and previo in ("presupuesto", "factura") and sig in _ORG and not cap and (r := pru(i + 1, True, i, True)):  # "presupuesto a bar la esquina."
            return r
        if s[i] in ("a", "al") and (cap or sig in ("la", "el") and i + 2 < n and s[i + 2] in ("comunidad", "comunitat", "familia")) and \
                not (previo in _PARIENTE and not es_nombre(i + 1)) and \
                previo not in ("ir", "voy", "viaje", "desplazamiento", "da", "frente", "junto") or \
                s[i] in ("de", "d", "del") and previo in ("factura", "presupuesto", "lo", "el") and cap and (
                    previo != "el" or i < 2 or not s[i - 2] or T[i - 2].k == "p"):
            if r := pru(i + 1, todo_minus, i - (previo in ("lo", "el")), s[i] not in ("a", "al") or previo == "factura" or not f.mayus(i + 1)):
                return r
    m = 0
    while m < n and (not s[m] or s[m] in nlu._LEAD | {"presupuesto", "factura", ":", "hola", "buenas", ","}):
        m += 1
    if m < n and (s[m] in ("comunidad", "comunitat") or f.mayus(m) and f.mayus(m + 1) and not _es_oficio(s[m]) and
                  s[m] not in nlu._EDGE | _NO_NOMBRE and not _VERBO.match(s[m]) and not _es_oficio(s[m + 1])):
        nom, a, b = _nombre(f, m, s[m] in ("comunidad", "comunitat"))  # "Carmen López, pintar..." / "Comunidad de vecinos Los Pinos, fachada..."
        if nom and (not w(b) or T[b].k == "p" or s[m] in ("comunidad", "comunitat")):
            f.usa(m, b)
            return nom
    for i in range(1, n):  # "es la casa de mi suegra Avelina."
        if s[i - 1] in _PARIENTE and f.mayus(i) and not _es_oficio(s[i]) and s[i] not in _TAREAS and i > 1 and s[i - 2] in ("mi", "su", "un", "una", "meua", "meu", "meva"):
            if r := pru(i, False, atras(i, _PARIENTE | {"mi", "su", "un", "una", "la", "el", "de", "para", "a", "es"}), True):
                return r
    for i in range(n):  # un nombre solo entre comas: "Marina, baño completo", "apunta: Fabiola, dos puertas"
        if es_nombre(i) and (not i or not s[i - 1] or T[i - 1].k == "p") or i and f.mayus(i) and s[i - 1] in (",", ":") and w(i + 1) in (",", ".") or \
                0 < i < 8 and s[i] in dudosos and s[i - 1] == "," and w(i + 1) in (",", "."):
            nom, a, b = _nombre(f, i, todo_minus or s[i] in dudosos)
            if nom and w(b) == "," and w(b + 1) in ("la", "el") and w(b + 2) in ("de", "del"):  # "Paquita, la del horno, quiere..."
                z = next((x for x in range(b + 3, min(b + 8, n)) if not w(x) or T[x].k != "w"), n)
                if w(z) == ",":
                    f.usa(a, z)
                    return nom
            if nom and (w(b) in (",", ".", ":", "\n") or b >= n) and _pueblo(f, a) < b:
                f.usa(a, b)
                return nom
    for i in range(n - 2):  # "patio de luces de la comunidad de propietarios Avenida Sur"
        if s[i] in ("comunidad", "comunitat") and s[i + 1] == "de" and s[i + 2] in ("vecinos", "propietarios", "veins", "propietaris"):
            if r := pru(i, True, atras(i, {"de", "la", "a", "para"}), True):
                return r
    for i in range(1, n - 1):  # "todo el piso de Alicia", "la nave de Talleres Romero"
        if s[i] in ("de", "d", "del") and s[i - 1] and (
                f.mayus(i + 1) or s[i + 1] in claros or s[i + 1] in {"la", "el", "l"} | _ORG and f.mayus(i + 2)) and \
                s[i - 1] not in ("pintura", "esmalte", "marca", "plastica", "san", "color", "tipo", "modelo", "barniz"):
            if r := pru(i + 1, s[i + 1] in claros, i):
                return r
    for i in range(2, min(n - 1, 8)):  # "el piso de remedios.", "el trabajo de milagros es..." (el transcriptor lo toma por la palabra corriente)
        if s[i] == "de" and s[i - 1] in ("piso", "casa", "trabajo", "encargo", "chalet", "local", "obra") and s[i + 1] in dudosos and (not w(i + 2) or w(i + 2) in (".", ",", ":", "es")):
            f.usa(i, i + 2)
            return f.crudo(i + 1).capitalize()
    for i in range(1, n):  # un nombre de pila en mayúscula en cualquier sitio: "uno rápido Clara pintar cocina"
        if f.mayus(i) and es_nombre(i) and s[i - 1] not in ("san", "santa", "tipo", "marca", "color"):
            ini = atras(i, _PARIENTE | {"mi", "su", "la", "el", "de", "un", "una"}) if s[i - 1] in _PARIENTE else i
            if r := pru(i, False, ini):
                return r
    for i in paras:  # "para mi cuñado, pintar...": no sabemos cómo se llama, pero no es parte del trabajo
        j = i + 1
        while j < n and s[j] in _PARIENTE | {"mi", "un", "una", "el", "la", "su", "lo"}:
            j += 1
        if any(x in _PARIENTE for x in s[i + 1: j]):
            f.usa(i, _pueblo(f, j + 1) if j < n and s[j] in ("en", "de", "a") and _pueblo(f, j + 1) > j + 1 else
                  j + 2 if j + 1 < n and s[j] == "a" and f.mayus(j + 1) else j)
            break
    return None


# ---------------------------------------------------------------- IVA, fecha, condiciones


def _iva(f: Frase) -> tuple[float | None, bool]:
    """-> (tipo o None, ¿los precios que dijo ya llevan el IVA?)"""
    pre = r"(?:\b(?:y|con|mas|el|un|al|del|de|aplica\w*|lleva|ponle|pon|a) )*"
    tipo: list[float | None] = [None]
    f.marca(rf"{pre}\biva (?:incluido|inclos) no\b(?: , (?:aparte|a parte|a banda|mas iva))?", "x")
    def rate(m, at, s):
        v = m.group(1)
        if v not in ("0", "4", "10", "21"):
            return False
        crudo = fold(f.text[f.toks[at[m.start()]].a: f.toks[at[m.end() - 1]].b])
        if v == "0" and re.search(r"\b(?:sin|sense|sen)\b", crudo) and \
                re.search(r"(?:\d|\beuros|\bprecio(?: es| son)?|\bson|\bes|\btod[oa]s?|\btotal)[ ,]*$", s[: m.start()]):
            return True  # "1200 euros sin IVA" = más IVA, no una factura sin IVA
        tipo[0] = float(v)
        return True

    # "550 euros IVA incluido al 10 %" / "990 euros con el 10 % de IVA incluido"
    incl_r = (
        f.marca(rf"{pre}\biva (?:ya )?(?:incluidos?|inclos|incluida|dentro) (?:al? |del? |el )*{N}(?: %)?", "x", rate)
        + f.marca(rf"{pre}\b{N} (?:% )?(?:de |d )?(?:el )?iva (?:ya )?(?:incluidos?|inclos|incluida|dentro)\b", "x", rate)
    ) > 0
    incl = incl_r or f.marca(rf"{pre}\biva (?:ya )?(?:incluidos?|inclos|incluida|dentro)\b|"
                             rf"\b(?:ya )?(?:incluido|incluyendo|inclos|incluyo) (?:ya )?(?:el )?iva\b", "x") > 0

    f.marca(rf"{pre}\biva (?:es |va |del? |al? |el )*{N}(?: %)?", "x", rate)
    f.marca(rf"{pre}\biva [,:] (?:(?:el|al|del) )?{N} %", "x", rate)  # "IVA, diez por ciento."
    f.marca(rf"{pre}\b{N} (?:% )?(?:de |d )?(?:el )?iva\b", "x", rate)
    if f.marca(rf"{pre}\biva (?:super ?)?reducido\b", "x"):
        tipo[0] = 10.0
    f.marca(rf"{pre}\biva\b(?: (?:aparte|no incluido|sin incluir|a parte|correspondiente|normal|general))?", "x")
    f.marca(r"\b(?:el precio|los precios|esto|eso|todo) (?:es|son|va|van)(?= ¦)", "x")
    return tipo[0], incl


def _fecha(f: Frase) -> str | None:
    out: list[str] = []
    mes = "|".join(sorted(nlu._MONTHS, key=len, reverse=True))
    pre = r"\b(?:(?:y|con|a|de|la|es|el|del|dia) )*fecha (?:(?:es|el|de|del|dia|a|y|:) )*"

    def ok(m, at, s):
        d, mo, y = m.group(1), m.group(2), m.group(3)
        y = int(y) if y else date.today().year
        try:
            out.append(date(y + 2000 if y < 100 else y, nlu._MONTHS.get(mo) or int(mo), int(d)).isoformat())
        except ValueError:
            return False
        return True

    for pat in (rf"(?:{pre}|\b(?:(?:el|a|del|dia) )*)\b(\d{{1,2}}) (?:de |d )?({mes})\b(?: (?:de |del )?(?:ano )?(20\d\d))?",
                rf"{pre}(\d{{1,2}}) (?:/|de|del) (?:el )?(\d{{1,2}}) (?:/|de|del) (?:el )?(\d{{2,4}})\b",
                r"\b(\d{1,2}) / (\d{1,2}) / (20\d\d)\b"):
        if not out:
            f.marca(pat, "x", ok, 1)
    return out[0] if out else None


def _condicion(f: Frase, kw: str) -> dict | None:
    s, at = f.render()
    hit = nlu._busca_condicion(s, kw)
    if not hit:
        return None
    cond, a, b = hit
    while b > a and s[b - 1] == " ":
        b -= 1
    while s[a] == " ":
        a += 1
    f.usa(at[a], at[b - 1] + 1)
    return cond


# ---------------------------------------------------------------- muletillas, correcciones y negaciones

_YO = (r"(?:dejo|deje|deixe|deixo|dejamos|hago|hacemos|deixa|faig|fem|pongo|pose|poso|cobro|cobre|cobramos|arreglo|arregle|barnizo|laco|lijo|"
       r"quito|cambio|saco|doy|vendo|hare|dejaria|cobraria|pinto|voy a cobrar|vamos a cobrar|puedo hacer|puedo dejar|cobraba|dejaba|pedia|pido|pedi|pediria|demane|demano|he pedido|ha salido)")
_CIFRA = rf"(?:unos |unas |en |a |por |per |como |¦|§|{_NN}\b)"
_MULETILLAS = [
    r"\bapuntal[oa]\b",
    r"\bsi (?:me|nos) da tiempo\b|\b(?:que )?si (?:le|les|te) (?:hacia|hago|anado|anadia|sumaba)\b|\b(?:por )?(?:los )?trabajos (?:de|del) [a-z]+(?: pasado)?(?= :)",
    r"\b(?:hazle|hazles|haz|hazme|preparale|prepara|pasale|mandale|fesli)(?= ¦)",
    r"(?<=[,¦§] )que (?:esta|estan|es|son) (?:muy|fatal|mal|bastante|super|tan|hech\w+|un poco)(?: (?!(?:euros|metros|m2|a|y)\b)[a-z]+){0,5}(?= [.,;:]| y (?:el|la|los|las) |$)",
    r"\bque (?:esta|estan) (?:muy|fatal|mal|hech\w+|bastante|super|regular|asqueros\w+|destrozad\w+|perdid\w+)(?: (?!(?:euros|metros|m2|a|y|son|de(?! (?:grasa|humo|sucio|humedad|mierda|suciedad|nicotina)))\b)[a-z]+){0,4}(?= [.,;:]| y (?:el|la|los|las) |$)",
    r"\b(?:estoy|estamos|salgo|acabo de|ahora mismo estoy|estic) (?:saliendo|viniendo|volviendo|llegando|salir|venir|volver|llegar|eixint|sortint)? ?(?:de|del|a|en) (?:(?:la|su|mi|el|ca) )?\w+(?: de)?(?= ¦)",
    r"\b(?:el |la )?(?:trabajo|treball|obra|faena|encargo) en (?:casa|el piso|la casa|el local|el chalet)(?: de)?(?= ¦ [,.:])",
    r"\b(?:(?:le|les|li|te) )?(?:(?:voy|vamos|vaig|anem|quiero) a |quiero )cobrar(?:le|les|li)?(?= (?:solo|solamente|nomes|el|la|los|las)\b)",
    r"\b(?:y )?(?:que )?(?:eso|esto|aixo) (?=(?:lleva|quita|llevara|necesita|incluye|porta|inclou)\b)",
    r"\bte (?:paso|mando|envio|dejo|passe|envie)(?: (?:lo|esto|aixo|aco))?(?: de)?(?= (?:¦|[,:]))",
    r"\b(?:mira|vale|bueno|a ver|oye|pues|venga) te (?:cuento|digo)(?: que)?\b", r"\b(?:ja|ya) que (?:estic|estoy|estamos|estem|soc aci|soc alli|hi soc|som)(?: (?:ahi|alli|aci|alla))?\b",
    r"\b(?:he|hem|hemos) (?:estat|anat) (?:en|a) (?:(?:el|la|ca|can) )?\w+(?: de(?= ¦))?|\b(?:y |i )?vol(?:en|ia)? que (?:li |els )?(?=[a-z]+)",
    r"(?<=[,¦§] )que (?:esta|estan) (?:tot|tota|tots|totes|molt|ben|rovellad\w+|bru[t|cd]\w*)(?: (?!(?:euros|metros|m2|a|y)\b)[a-z]+){0,4}(?= [.,;:]| y (?:el|la|los|las) |$)",
    r"\b(?:li|les|els) (?:he|hem) de (?=(?:fer|pintar|posar)\b)(?:fer(?= (?:el|la|los|las|un|una)\b))?",
    r"\b(?:li l |li |els |ho )?(?:fes|fas|dis|cobra) (?:li|els)\b(?= (?:unos )?\d)",
    r"\b(?:y )?(?:ademas|tambien|aparte|luego|despues)(?: ,)?(?= \d+(?:\.\d+)? euros (?:por|de|para) )",
    r"\b(?:el otro dia|la otra semana|l altre dia|hace (?:unos|un par de|\d) dias)\b(?= (?:le |les |li )?[a-z]+(?:e|i|o|amos|imos) )",
    r"\b(?:me |nos )?(?:debe|deben|deu|deuen)\b(?= (?:¦|\d))|\b(?:para|per a) (?:manana|dema|hoy|esta semana|la semana que viene|el lunes)\b(?! \d)",
    r"\b(?:primero|segundo|tercero|cuarto|quinto|primer|segon|tercer|quart)(?= , [a-z]{3,}(?:ar|er|ir)\b)",
    r"\b(?:li |me |te |le |els |les )?(?:ix|ixen|surt|surten|eix)(?= (?:per|por|a|en) )",
    r"\b(?:yo )?(?:acabo|vengo|acabe|acabe|termino) de (?:hablar|estar|quedar|parlar)\b(?: (?:con|amb)(?= ¦))?|\b(?:he|hemos|hem) (?:hablado|parlat|quedado|quedat)\b(?: (?:con|amb)(?= ¦))?",
    r"\b(?:y )?como (?:es|son|sera) (?:(?:en|para|de) )?\w+ (?=(?:le|les|li) )|\b(?:le|les|li) (?:cobro|facturo|sumo|cobre|cobramos|facturamos)\b(?= (?:un|una|el|la|los|las|els|les) )",
    r"\b(?:tiene|te) (?:(?:una|muchas?|moltes) )?(?:humedad(?:es)?|humitats?|manchas?|taques|grietas?|clavills|goteras?|goteres)(?= , [a-z]{3,}(?:ar|er|ir)\b)",
    r"\b(?:uno|una|otro|otra|altre|altra)(?= (?:por|per|para) [a-z]{3,}(?:ar|er|ir)\b)|\bun(?:a)? tal(?= ¦)",
    r"(?<=[.,;§¦] )(?:y )?(?:(?:la|el|los|las) )?[a-z]+ (?:va|van|esta|estan) (?:inclos\w*|incluid\w+)(?= [.,;]|$)",
    r"(?:^|(?<=[.¦] ))en (?:casa|el piso|la casa|el chalet|el local)(?: de)?(?= ¦ [,.:])",
    r"\b(?:tambien )?(?:farem|haremos|hacemos|fem|hare|fare)(?= (?:el|la|los|las|l|els|les) )",
    r"\bentre (?:todas|todos|totes|tots)\b|\b(?:todo|toda|tot) junto?\b(?= (?:a )?\d)|\b(?:a |por )?(?:un )?tanto (?:alzado|alcat)\b|\b(?:y |i )?(?:por|per) ultim[oa]?\b|\b(?:lo|el) que (?:quiere|quieren|vol|volen) (?:¦ )?(?:es|son)(?: que)?\b",
    r"\b(?:la semana|el mes|el lunes|el martes|el miercoles|el jueves|el viernes|el sabado|el domingo|el fin de semana) pasad[oa]\b|\b(?:la semana|el mes) que viene\b|\bfactura(?:r|rle|rles|rli|me|le|mos)\b",
    r"\b(?:porque|ya que|perque) (?:es|son|esta|estan|lleva|quita|llevan|quitan|hay|tiene|me|se|no|ya|yo|te)\b(?:(?! (?:euros|metros|m2)\b| (?:y|i) (?:\d|el|la|los|las|un|una)\b) [^\s.,;:¦§]+){0,8}(?= [.,;:]| (?:y|i) (?:\d|el|la|los|las|un|una)\b|$)",
    r"\bcomo (?:es|son|esta|estan|lleva|hay|tiene)\b(?:(?! (?:euros|metros|m2|dejo|cobro)\b) [^\s.,;:¦§\d]+){0,6}(?= ,)",
    r"\b(?:el (?:tema|asunto|caso|problema|trabajo)|lo que pasa|lo que hay) es(?: que)?\b|\bya que voy\b|\bque me lio\b|\b(?:yo )?(?:le |les )?(?:he echado|eche|hago) (?:las )?cuentas(?: y)?\b",
    r"\b(?:quiere |queria )?saber (?:por )?(?:cuanto|que|quant) (?:(?:le|les|me|li|se) )?(?:cuesta|costaria|vale|valdria|sale|saldria|cobro|cobraria|costa|val)\b(?: a)?",
    r"(?<!cada )\b(?:uno|una|otro|otra)\b(?= (?!par|mar|mujer|taller|alquiler)[a-z]{3,}(?:ar|er|ir) (?:el|la|los|las|un|una)\b)",
    r"\btoma nota\b(?: de (?:esto|lo siguiente))?(?: es(?= para\b))?",
    r"\bo sea\b(?! (?:[,:] )?(?:que )?(?:(?:en )?total )?(?:son )?(?:unos )?\d+(?:\.\d+)?(?: (?:metros|m2|ml)\b(?! (?:de|en) )|$| [,.;]))",
    r"[,¿ ]*\b(?:sabes|sabe|entiendes|me explico|vale|saps|m entens)\b(?= [?,])[?, ]*",
    r"\b(?:y )?(?:he estado|he ido|estuve|fui|vengo|hemos estado|hemos ido) (?:en|a|de) (?:(?:el|la|su|mi) )?\w+(?: de(?= ¦))?|\b(?:han|ha) sido\b|\bfueron\b",
    r"\b(?:(?:una|un|dos|tres|\d) )?(?:cosas|cosa|trabajos|temas|partes|cositas)(?= [:,.])|\b\d (?:cosas|cositas|temas)\b",
    r"\b(?:como|que) (?:te|se|os) lo (?:digo|explico|cuento)\b|\b(?:siguiente|otra cosa|otro tema|(?:ya )?de paso|ya puestos|al final|total que|en fin(?! de)|"
    r"por cierto|entonces|asi que|bueno pues)\b(?: que)?(?: son(?= \d))?",
    r"\b(?:y )?(?:otros|otras|altres)(?= \d+(?:\.\d+)? (?:(?:euros|por|de)\b|[.,;]))(?! [1-4] , \d+ (?:metros|m2))",
    r"(?<=[,¦§] )que (?:tiene|tienen|te|tenen) (?:(?:una|un|muchas?|mucho|moltes|molta|algunas?|bastantes?|la|las|el) )?(?:manchas?|taques|grietas?|clavills|desconchon(?:es)?|moho|fongs|hongos|goteras?|goteres)(?: (?!(?:euros|metros|m2|a|y)\b)[a-z]+){0,3}(?= [.,;:])",
    r"\b(?:que )?(?:le|les|li|me|te) (?:haga|hagas|hagamos|faca|faja|faces|prepare)\b(?: (?:la|el|una|un)(?= (?:¦|[.,;])))?",
    r"\b(?:me |te |nos )?(?:ha |han |he |hemos |habiamos |hem )?(?:pedido|pide|piden|demanat|demana|quedado|quedamos|quedat)(?: en| amb| con)?(?= (?:¦|\d))",
    r"\b(?:un |el )?(?:precio|preu) (?:para|por|per|de) (?=\w+(?:ar|er|ir|re)\b)",
    r"\b(?:li |le |me )?(?:fas|fes|haces|hagas|haz|prepares?|preparas?|fare|hare)\b(?= ¦)",
    r"\b(?:y )?(?:le |li |se lo |me lo )?(?:ponle|ponme|pon(?: li)?|pones|posa li|poses|ponemos|cobras|cobres)(?= (?:unos |unas |a |en )*\d)",
    r"\b(?:queria|iba a|pensaba|habia pensado|tendria que|deberia|normalmente|podria|valdria|vale|serian|eran|costaria|cobraria|pediria|suelo cobrar|suelo pedir)\b(?: [a-z]+){0,2} \d+(?:\.\d+)?(?: euros)?(?: el metros?| la hora| cada una| cada uno)?"
    r"(?: ,)? (?:pero|aunque)(?: (?:como|al ser|por ser|siendo|ya que|es|son|eres) (?:[a-z]+ ){0,4}?[a-z]+)?(?: ,)?(?: (?:se|te|le|lo|la|li|al final|yo))*(?: (?:voy a|vamos a|puedo))? (?:dejo|dejar\w*|deixe|deixo|hago|hacer\w*|rebajo|cobro|cobrar\w*|pongo)"
    r"(?: (?:en|por|a))?(?= (?:unos )?\d)",
    r"\b(?:que )?no se me (?:olvide|pase|vaya)\b|\b(?:un[oa]?|algo) (?:rapid[oa]|facil|sencill[oa]|rapidit[oa]|cortit[oa])\b(?= [,.:;¦])|\beso (?:lo )?primero\b",
    r"\b(?:y )?(?:lo |la |ya )*(?:he|hemos) (?:medido|mirado|calculado|contado)\b(?: todo)?(?: y)?",
    r"\b(?:otro|otra|altre|altra)(?= [,:] (?:¦|(?:este|esta|es|para|a|aquest|aquesta|per)\b))",
    r"\b(?:yo |jo )?(?:ya )?(?:le|les|li|els) (?:he|hem|hemos) (?:dicho|dit|pedido|demanat|puesto|posat)\b(?: que)?(?: (?:son|serian|es))?",
    r"\b(?:hacer\w*|haz\w*|pon\w*|dale|darle|dame|pasale|fer\w*|fes\w*) (?:un )?(?:precio|preu)(?: (?:cerrado|tancat|final|fijo))?(?= (?:¦|a |para |de |por ))(?: de(?= \d))?",
    r"\b(?:le|les|li) (?:hacemos|hago|haria|haremos|fem|faig|farem)\b(?= (?:el|la|los|las|un|una|els|les|l|todo|toda)\b)",
    r"\b(?:hola|buenas(?: tardes| noches)?|buenos dias|bon dia|bona (?:tarda|vesprada|nit)|bones|kaixo|saludos|gracias|gracies)\b",
    r"\b(?:a ver|a vore|a veure|es que|la cosa es(?: que)?|resulta que|mira|oye|escucha|vamos a ver|venga|pues nada|pues|doncs|eh+|ah+|ehm|"
    r"em|mmm|hum|xe|tio|nen|nena|quillo|chacho|illo|digamos|la verdad|en principio|por favor|sisplau|per favor|claro|nada)\b(?! mas)",
    r"\b(?:yo |jo )?(?:creo|diria|calculo|supongo|crec|pienso|imagino)\b(?: que)?(?: son| es| seran)?",
    r"\b(?:mas o menos|aproximadamente|aprox|o asi|o algo asi|mes o menys|o por ahi|y eso|y tal|y poco mas|(?:y )?ya esta(?= [.,;¦]|$)|y listo|"
    r"esta bien|estara bien|esta be|y nada mas|nada mas|y se acabo|si no me equivoco|(?<!euros )la unidad y)\b",
    r"\b(?:lo mismo |lo |como )(?:que |de )?(?:hablamos|quedamos|dijimos|te dije|comentamos|acordamos|la otra vez|siempre)\b",
    r"\b(?:soy yo(?: otra vez)?|(?:que )?(?:(?:luego|despues) )?(?:se me|se m|m) (?:olvidaba|ha olvidado|olvido|olvida|oblida|oblidava|ha oblidat)|me olvidaba|se me passava|si me explico|esperate|espera t|escolta|"
    r"(?:y )?yo por ahi|por ahi|empezamos por|empezar por|comencem per|los? mismos?(?= \d)|las? mismas?(?= \d)|le dije|ya que estoy)\b",
    r"\b(?:el otro dia |ayer |hoy |esta manana |ahir )?(?:vi|fui a ver|he ido a ver|he visto|estuve en|estuve viendo|he medido|medi) "
    r"(?:el |la |los |las )\w+",
    r"\bme (?:lleva|quita|llevara|costara|ocupa) (?:un|una|medio|media|\d+) (?:dias?|horas?|manana|tarde|semanas?|jornadas?)\b",
    r"\b(?:ponle|ponme|pon|posa li|apunta|apuntale)(?= (?:unos |unas )?\d)",
    r"\b(?:el |los )?trabajos?(?= :)",
    r"\b(?:va|van) (?:aparte|a parte|a banda|por separado)\b",
    r"\b(?:trabajos? (?:hechos?|realizados?|a realizar)|los trabajos son|te cuento|toma nota|ponlo asi|pon asi|es lo siguiente|lo siguiente)(?= [:,.])",
    r"\bpinta(?:r|rlo)?(?: ho| lo)? todo(?= :)",
    r"\b(?:bueno|vale|be)\b(?! \d)",
    r"(?<!segun )(?<!segun el )\b(?:(?:este|esta|es|quiero|quieres|queria|necesito|tengo|hay|que|me|puedes|podrias|haz|hazme|hazle|hagas|"
    r"hacer|hacerme|hacerle|hacerlo|haces|prepara\w*|apunta\w*|fes|fer|fesme|vull|voldria|pon|ponme|ponle|dame|un|una|el|la|otro|otra|nuevo|"
    r"nueva|pasale|manda\w*|li|le) )*(?:presupuesto|factura)\b(?: (?:cerrado|nuevo|nueva|tancat)\b)*(?: :)?",
    r"\b(?:que )?(?:quiere|quieren|vol|volen) (?:que )?(?:le |li |les )?(?=\w+)",
    r"\b(?:quiero|queria|voy|vamos|vaig|anem|tengo que|hay que|tenemos que|he de|hem de|toca|tocaria|cal|necesito|necesita|vull|volem) (?:a )?"
    r"(?=\w+(?:ar|er|ir|re)(?:le|les|lo|la|los|las)?\b)",
    r"\b(?:cobrarles?|cobrarli|cobrale)\b(?: a(?= ¦))?",
    r"\bcobrar(?= ¦| \d)|\b(?:(?:le|les|li|te) )?(?:(?:voy|vamos) a )?cobrar(?:le|les)?(?= a (?:unos )?\d)",
    r"\b(?:el |mi )?(?:trabajo|treball|encargo) (?:¦ )?(?:es|seria)(?= [:,]| [a-z]+(?:ar|er|ir)\b)",
    r"\b(?:que )?(?:le|les|li) (?=(?:voy|vamos|pinto|pinte|quito|hago|pongo|arreglo|laco|barnizo|doy)\b)",
    r"\b(?:voy|vamos) a (?=\w+(?:ar|er|ir)\b)",
    rf"\b(?:y )?(?:yo )?(?:por (?:eso|esto|ello|todo) )?(?:eso |esto |esos |esas |todo eso )?(?:yo )?(?:(?:se|te|le|les|li|me) )?(?:li l |els l |l )?(?:lo |la |los |las |ho )?{_YO}(?= {_CIFRA})(?! \d+ (?!euros\b|metros\b|horas\b|dias\b)[a-z]{{3,}}s\b)",
    rf"\b(?:me |ens )?(?:gasto|gastare|gastamos|costara|cuesta|cuestan|costaria|sale|salen|saldria|surt|vale|valen|val|costa|costen)(?= {_CIFRA})",
    r"\b(?:y )?(?:me |nos )?(?:piden?|demana|pagan?)(?= ¦)",
]
_CORR = r"(?:no|digo|dic|perdona|perdon|espera|miento|mejor dicho|millor dit|quiero decir|vull dir|corrijo|rectifico|me he equivocado|me equivoco|ay)"
_ENTRE = rf"(?: (?:[.,:…]|{_CORR}|que|eh|son|es|mejor|eran|era|bueno)(?= ))*"


@lru_cache
def _cosas() -> str:
    ks = set(_estancias()) | _contables() | {"techo", "techos", "pared", "paredes", "fachada", "rodapie", "rodapies", "reja", "rejas"}
    return "(?:" + "|".join(sorted(map(re.escape, ks), key=len, reverse=True)) + ")"


def _numeradas(f: Frase):
    """"La consulta uno, ciento noventa, y la consulta dos, ciento noventa": ese dos es el nombre de la consulta."""
    T = f.toks
    for i, t in enumerate(T[:-1]):
        if t.k == "w" and len(t.n) > 3 and not t.u and not t.n.endswith("s") and (T[i + 1].n in ("uno", "un") or T[i + 1].v == 1):
            otras = [j for j in range(i + 2, len(T) - 1) if T[j].n == t.n and T[j + 1].k == "n" and 2 <= T[j + 1].v <= 20]
            if otras and T[otras[0] + 1].v == 2:
                for j in otras:
                    T[j + 1].k, T[j + 1].n = "w", f"n{T[j + 1].n}º"
                T[i + 1].k, T[i + 1].n = "w", "n1º"


def _contando(f: Frase):
    """"uno, dos, tres radiadores" -> 3 · "aula dos, 48 metros": ese dos es el nombre del aula."""
    s, at = f.render()
    for m in re.finditer(r"\b(?:uno|un|una|1)((?:(?: [,.:…])* \d+){2,})(?= [a-z])", s):
        ns = [int(x) for x in re.findall(r"\d+", m.group(1))]
        if ns == list(range(2, len(ns) + 2)):
            f.usa(at[m.start()], at[m.end(1) - 1], "c")
    for m in re.finditer(r"\b(?!(?:son|por|con|unos|unas|uno|los|las|euros|metros|hay|total|sobre|como|casi)\b)([a-z]{3,}[^s\W\d]) ([1-9]|1\d) , \d+(?:\.\d+)? (?:metros|m2|ml)\b", s):
        t = f.toks[at[m.start(2)]]  # "zona 2, 48 metros", aunque no conozcamos la palabra
        t.k, t.n = "w", f"n{t.n}º"
    s, at = f.render()
    sitios = "|".join(sorted({*(e for e in _estancias() if not e.endswith("s")), *_NUMERADOS}, key=len, reverse=True))
    for m in re.finditer(rf"\b(?:{sitios}) (\d{{1,2}})(?= (?:[,:.] )?(?:(?:de|la|las|el|paredes?|techos?|parets?|sostre) )*\d+(?:\.\d+)? (?:metros|m2|ml)\b)", s):
        t = f.toks[at[m.start(1)]]
        t.k, t.n = "w", f"n{t.n}º"


_NUMERADOS = {"aula", "sala", "planta", "bloque", "local", "portal", "nave", "zona", "fase", "vivienda", "piso", "numero", "escalera", "modulo",
              "lote", "edificio", "apartamento", "tramo", "fachada", "pared"}


def _corrige(f: Frase):
    """"treinta metros, no, perdona, cuarenta" -> cuarenta · "la cocina, digo, el baño" -> el baño"""
    uni = r"(?: (?:metros|m2|ml|euros|unidades|horas|dias)(?: (?:el metro|cada una|cada uno|la hora|la unidad))?)"
    f.marca(rf"(?<= )(?:, )?que no (?:son|es|eran|era) (?:unos )?{_NN}(?: (?:metros|m2|ml|euros|unidades))?(?: ,)?(?! (?:son|es|sino) )", "c")
    f.marca(rf"(?P<q>\bpor [a-z]+(?:ar|er|ir) (?:[a-z]+ ){{1,4}}(?:, )?(?:digo|no|perdona|dic)(?: ,)?) (?=por [a-z]+(?:ar|er|ir)\b)", "c")  # "por limpiar los pinceles, digo, por limpiar la terraza"
    f.marca(rf"(?P<q>\b(?:(?:mide|es de|de) )?(?:{_NN} por {_NN}(?: metros)?(?: ,)? )?(?:son )?{_NN} (?:metros|m2) , (?:menos|quitando|descontando|sin) (?:[a-z]+ ){{1,4}}(?:, )?(?:pues )?(?:pon|ponle|quedan|queda|son|se queda en|me salen))(?: unos)? (?={_NN} (?:metros|m2))", "c")
    if len(re.findall(rf"\b{_NN} (?:metros|m2)\b", f.render()[0])) > 1:  # "cuarenta y cinco metros de casa, pero de pintar son 122"
        f.marca(rf"(?:\b(?:tiene|es|un|una|son|de) )*(?:\b(?:piso|pisito|casa|casita|local|chalet|apartamento)(?: [a-z]+)? , )?{_NN} (?:metros|m2) de (?:casa|piso|vivienda|chalet|apartamento)(?= [.,;])", "c")
    dim = rf"{_NN}(?: metros)?(?: de \w+)? por {_NN}(?: metros)?(?: de \w+)?"
    f.marca(rf"(?P<q>\b{dim}(?: [.,:…])* (?:{_CORR}|bueno)\b{_ENTRE}) (?={dim})", "c")  # "seis por tres, no, cuatro por cinco"
    rx = re.compile(rf"(?<![\d.])(\ba )?\b{N}({uni})?((?: [.,:…])*(?: (?:eh|bueno|que|ay))? {_CORR}\b{_ENTRE}) (a )?{N}({uni})?(?! %)")
    for _ in range(10):
        s, at = f.render()
        m = rx.search(s)
        if not m:
            break
        t1, t2 = at[m.start(2)], at[m.start(6)]
        if m.group(3) and not m.group(7):  # "treinta metros, no, cuarenta": vale la unidad que ya dijo
            f.toks[t1].v, f.toks[t1].n = f.toks[t2].v, f.toks[t2].n
            f.usa(at[m.start(4) + 1], t2 + 1, "c")
        else:
            f.usa(at[m.start(1) if m.group(1) and m.group(5) else m.start(2)], at[m.start(5) if m.group(5) else m.start(6)], "c")
    f.marca(rf"\b(?P<q>no (?:son|es|eran|era|hay) (?:unos )?{_NN}(?: (?:metros|m2|ml|euros|unidades))?(?: ,)?) (?=(?:son|es|sino|eran|hay|que son) (?:unos )?{_NN}\b)", "c")
    f.marca(rf"(?<= )(?:[,.] )?no (?:son |eran )?{_NN}(?= [,.])(?! , {_NN})", "c",  # "seis puertas, no cinco, a setenta"
            lambda m, at, s: bool(re.search(rf"\d+ (?!metros|m2|ml|euros)[a-z]+(?: [a-z]+)? $", s[: m.start()])))
    f.marca(rf"(?P<q>\b{_NN} (?P<u>metros|m2|euros|horas)(?: ,)? bueno(?: ,)?(?: (?:mejor|pon|ponle|seran|son|casi))*) (?=(?:unos )?{_NN} (?P=u)\b)", "c")
    cosa = _cosas()
    art = rf"(?:(?:de|del|en|al|el|la|los|las|un|una|l|{_NN}) )*"
    f.marca(rf"\b(?P<q>{art}{cosa}(?: [.,:…])*(?: eh)? (?:{_CORR}|bueno)\b{_ENTRE}) (?={art}{cosa}\b)(?!{art}{cosa} (?:no\b|[.;¦]))", "c")
    f.marca(rf"(?:(?<=[.;¦] )|^)[^.;¦{_NL}]*?\b(?:no , )?eso no\b|(?:(?<=[.;¦] )|^)[^.;¦{_NL}]*? \. no , eso no\b", "x")  # "quitar los azulejos, no, eso no, solo..."


_NEGV = (r"(?:se|lo|la|los|las|le|les|me|hay|hace|cal|toca|toco|toques|quiere|quieren|vol|hacen|entra|entran|va|van|ho|hi|"
         r"\w+(?:ar|er|ir)(?:lo|la|los|las)?)")


def _niega(f: Frase):
    """Lo que dice que no se hace no es un trabajo: "no hay que quitar el gotelé", "las puertas no las toco"."""
    for _ in range(12):
        s, at = f.render()
        for m in re.finditer(rf"[^,.;:¦{_NL}]+", s):
            c = m.group(0)
            neg = re.search(rf"\b(?:no|ni|tampoco)\b(?= {_NEGV}\b)|\b(?:no|tampoco|tampoc) ?$", c)
            if not neg or re.search(r"\bno inclu", c):
                continue
            pre, cola = c[: neg.start()], c[neg.start():]
            fin = re.search(r" (?:solo|solamente|nomes|pero|sino)\b| (?=(?:a |por |unos )?\d)|(?<!ar)(?<!er)(?<!ir) (?=y (?!(?:son|es|a|por|no|ni) )[a-z]+ .*\d)", cola)
            cuartos = [m2 for m2 in re.finditer(r" (?:el|la|los|las|els|les) ([a-z]+)", cola) if m2.group(1) in _estancias()]
            if len(cuartos) > 1 and re.search(r"\d", cola) and (not fin or fin.start() > cuartos[1].start()) and not re.search(r" (?:y|ni|,)$", cola[: cuartos[1].start()]):
                fin = re.compile(r"(?= )").search(cola, cuartos[1].start())  # "no hay que empapelar la buhardilla el salón son 35 metros"
            a, b = m.start(), m.end()
            if fin:
                b = a + neg.start() + fin.start()
            if re.search(r"\d", pre) or fin and _clase(cola[: fin.start()]) and re.search(r"\d", c):
                a += neg.start()
            while a < b and s[a] == " ":
                a += 1
            while b > a and s[b - 1] == " ":
                b -= 1
            if a < b:
                f.usa(at[a], at[b - 1] + 1)
                break
        else:
            return


def _pausas(f: Frase):
    """Signos que el transcriptor mete donde no hay pausa: "lacar 25, sillas a 18", "a 5 euros. El metro"."""
    f.marca(rf"[a-z]{{3,}}(?:ar|er|ir) \d{{1,3}}(?P<q> ,) (?={_cosas()} (?:a|por) \d)", "f")
    f.marca(r"\d euros(?P<q> [.,]) (?=el metro\b(?! (?:a|es|sale|por) ))", "f")


def _limpia(f: Frase):
    f.marca(r"\bhace (?:unos |unas |un par de |mas de )?\d+ (?:anos?|anys?|meses?|mesos?|semanas?|setmanes?|dias?|dies?)(?: que(?: (?!euros|metros|m2\b)[^\s.,;:¦§]+){0,8})?(?= [.,;:]|$)", "x")
    f.marca(rf"(?:(?<=[.;¦] )|^)[^.;¦§{_NL}\d]*?\basi que\b", "x")  # "hay que trabajar de noche, así que la mano de obra son..."
    f.marca(r"\b[a-z]{2,}(?:ar|er|ir)(?P<q> (?:tambien|tambe))\b", "f")
    # "la fachada no se toca y pintar la entrada...": se acaba ahí, lo que sigue es otra cosa (aunque no haya puntuación)
    f.marca(rf"(?P<q>(?:\b(?:el|la|los|las|els|les|l) (?:(?!(?:y|no|euros|metros|a|por)\b)[a-z]+ ){{1,4}})?\bno (?:(?:se|lo|la|los|las|le|me|ho|hi|es) )+"
            rf"(?:toca|tocan|toco|tocamos|quiere|quieren|vol|volen|hace|hacen|hago|hacemos|fa|fem|entra|entran|incluye|cuenta|pinta|pintan|pinto)\b)"
            rf"(?! (?:que|falta|pintar|quitar|mas|nada|todo)\b)", "x")
    # lo que regala no se cobra: "la puerta se la pinto por la cara", "y el techo gratis"
    f.marca(rf"(?:(?<=[,.;¦§] )|^)(?:y |i |pero )?(?:(?!(?:y|i)\b)[a-z]+ ){{1,9}}(?:gratis|por la cara|per la cara|de balde|de regalo|sin cobrar(?:selo|sela|lo|la)?|sense cobrar|(?:se|ho|te) (?:lo|la|los|las|li)? ?regal\w+|(?:va|corre) de mi cuenta)(?= [,.;¦]|$)", "x",
            lambda m, at, s: bool(re.match(r"(?:y |i |pero )?(?:de )?(?:el|la|los|las|els|les|l|un|una) ", m.group(0))))
    # "de los radiadores me ha dicho que de momento nada"
    f.marca(r"(?:(?<=[.;¦] )|^)(?:y |i |pero )?(?:de|del|los?|las?|els?|les) [^.,;¦§\d]*\b(?:de momento|por ahora|de moment|per ara) (?:nada|no|res)(?= [,.;¦]|$)", "x")
    f.marca(r"(?:(?<=[.;¦] )|^)(?:cuarto|quinto|sexto|quart|cinque|sise)(?= , [a-z])", "x")  # "Cuarto, remates": va enumerando
    f.marca(r"\b(?:van a ser|seran|vindran a ser|le salen|li ixen|li surten|le sumas|li sumes|sumale)\b", "f")
    for pat in _MULETILLAS:
        f.marca(pat, "f")
    f.marca(r"\b(?:tiene|tienen|es|son|hay) un \w+ (?:vacio|vacia|grande|pequeno|nuevo|viejo) y (?:lo|la) (?:quiere )?\w+(?= [.,;])", "x")
    f.marca(rf"(?:(?<=[.;¦] )|^)(?:es|son|tiene|tienen|viven? en|te) (?:un|una) (?:(?!euros)[^.;¦])*?\d (?:metros|m2)(?:(?!euros|\d)[^.;¦])*(?=[.;])", "x",
            lambda m, at, s: bool(re.search(r"\b(?:pero|aunque|solo|solamente|nomes)\b", m.group(0)) or
                                  re.match(r"[.;](?: ¦)?(?: (?!a \d)[a-z]+,?){1,12}(?: ,)? \d+ (?:metros|m2)\b", s[m.end():])))
    f.marca(r"\bnumero \d+\b(?! (?:metros|m2|euros))", "x")  # un portal suelto
    # empezar otra cosa
    f.marca(r"\b(?:lo primero|en primer lugar|primero|primer|lo segundo|lo tercero|lo cuarto|lo quinto|(?:y )?lo ultimo|para terminar|para acabar|por ultimo|ademas|tambien|aparte|"
            r"a parte|despues|luego|tamen|baita|a mes a mes|por (?:otro|otra|un) (?:lado|parte)|de otro lado|(?:por|per) altra banda|d altra banda|per un altre costat|a banda|"
            r"a continuacion|seguidamente|acto seguido|eso (?:es|seria) todo|esto es todo|(?:y )?con (?:eso|esto) ya esta|(?:y )?eso es)\b(?: de (?:eso|esto|todo eso))?", "x",
            lambda m, at, s: not (re.match(r"a ?parte", m.group(0)) and re.search(r"\b(?:materiales?|material|obra|pintura) $", s[: m.start()]) and
                                  re.match(r" (?:[,.;]|y\b)|$", s[m.end():])))  # "materiales aparte" se queda
    f.marca(rf"(?<!\bo )(?<!\bmanos )(?<!\bmano )\bmas(?= (?:(?:el|la|los|las|lo) [a-z]+|[a-z]{{2,}}(?:ar|er|ir)|{_BULTO})\b)", "x")
    f.marca(r"(?:(?<=[,.;¦] )|^)(?:y )?(?:mas|solo|solamente|nomes|unicamente)\b(?! \d)", "f")


# ---------------------------------------------------------------- medidas y precios


@dataclass
class Ev:
    t: str  # q medida · c cuenta de cosas · p precio por unidad · t precio cerrado · m importe suelto · b número suelto · i «lo mismo»
    v: float
    i: int  # primera palabra que ocupa
    u: str | None = None
    fuerte: bool = False  # "todo por", "en total": vale para todo lo dicho
    cada: bool = False
    cosa: str = ""
    lista: list = field(default_factory=list)


_PER = (r"(?:(?:el|la|al|cada|por|per|por cada|x|a la) (?:metros?(?: cuadrados?| lineal(?:es)?)?|m2|ml|unidad|ud|uno|una|hora|h|dia|jornada|"
        r"pieza)|cada (?:cosa|\w+)|por (?:puerta|ventana|radiador|habitacion|persiana|hoja|bano|cuarto|dormitorio)|cadascun\w*|cadauna)"
        r"(?: de (?:ellas|ellos))?\b")
_APROX = r"(?:unos |unas |como |sobre |casi |aproximadamente |alrededor de )?"
_FIN_P = r"(?: euros\b(?! ?%)|(?! euros)(?! ?(?:metros|m2|ml|m|mts|%|manos|mano(?! de obra)|capas|dias|horas|km|/|\d+(?:\.\d+)?)\b)(?! [%/]))"
_NO_PRECIO = rf"(?! ?(?:metros|m2|ml|m|mts|%|manos|mano(?! de obra)|capas|dias|horas|km|/|{_NN})\b)(?! [%/])"


def _eventos(f: Frase) -> dict[int, Ev]:
    evs: dict[int, Ev] = {}

    def pon(m, at, t, v, g=None, **kw):
        i = at[m.start(g) if g else m.start()]
        evs[i] = Ev(t, round(float(v), 2), i, **kw)
        return True

    f.marca(rf"\b(?P<a>{_NN}) (?:metros|m2) y (?P<b>{_NN}) (?:metros|m2)(?= (?:[,)] )*(?:a \d|por \d|todo a|§))", "e",  # "2 baños (12 m2 y 8 m2) a 8 euros"
            lambda m, at, s: pon(m, at, "q", float(m.group("a")) + float(m.group("b")), u="metros"))
    # "tres habitaciones de doce (metros) (cada una)": se queda escrito en el nombre y cuenta como 36 m2
    def salas(m, at, s):
        k = 1.0 if m.group(1) in ("un", "una") else float(m.group(1))
        q, mt = m.group("q"), m.group("m")
        if not (re.match(r"(?:de|d) ", q) or mt and "cada" in q) or k == 1 and not mt or k > 60:
            return False
        cosa = f.text[f.toks[at[m.start("q")]].a: f.toks[at[m.end("q") - 1]].b] if k > 1 else ""
        return pon(m, at, "q", k * float(m.group("n")), "q", u="m2", cosa=cosa)
    if m0 := re.search(r"\ba (?:unos )?\d+(?:\.\d+)? (?:metros|m2)\b.*?(?=\b(?:todo|todos|todas) a \d)", f.render()[0]):  # "la primera a 14 metros, la segunda a 12 y la tercera a 11, todas a 7"
        f.marca(rf"(?<!todo )(?<!todos )(?<!todas )\ba (?:unos )?{N}(?: metros| m2)?(?= [,.;]| y )", "e",
                lambda m, at, s: m.start() < m0.end() and pon(m, at, "q", m.group(1), u="metros"))
    if re.search(r"\btiene \d+(?:\.\d+)? (?:metros|m2)\b", f.render()[0]):  # "salón a 8, tiene 28 metros; cocina 9, tiene 12"
        f.marca(rf"(?:\ba )?\b{N}(?: euros)? ,(?= (?:tiene|son|mide) {_NN}(?: metros| m2)? [.,;])", "e", lambda m, at, s: pon(m, at, "p", m.group(1)))
        f.marca(rf"(?<=§ )(?:tiene|son|mide) {N}(?: metros| m2)?(?= [.,;])", "e", lambda m, at, s: pon(m, at, "q", m.group(1), u="metros"))
    f.marca(rf"\b({_NN}|un|una) (?:habitacion(?:es|s)?|dormitorios?|cuartos?|banos?|banys?|despachos?|despatxos?|aseos?|lavabos?|oficinas?|oficines?|cocinas?|cuines?|terrazas?|terrasses?|balcon(?:es|s)?|"
            rf"aulas?|aules?|salas?|sales?|locales?|locals?|naves?|naus?|consultas?|consultes?|cambres?|"
            rf"pisos|plantas|plantes|paredes|parets|pasillos?|passadissos?|grandes|pequen[ao]s|median[ao]s|individuales|dobles)(?: (?!de |d |a |por |que |y |con |son |sal)[a-z]+)?(?: ,)?(?: que)?(?: (?:son|es|seran|tienen|miden|hacen))? "
            rf"(?P<q>(?:de |d )?{_APROX}(?P<n>{_NN})(?P<m> metros(?: cuadrados)?| m2| m)?(?: ,)?(?: (?:cada (?:una|uno)|cadascun\w*))?)"
            rf"(?! (?:por|x|euros|%)\b)(?= |$)", "e", salas, solapa=True)
    vals = {e.v for e in evs.values()}
    # "o sea, treinta y seis metros": la cuenta repetida
    f.marca(rf"(?:, )?\b(?:o sea|es decir|eso son|que son|son|total|en total|que hacen)(?: ,)? {_APROX}{N}(?: metros| m2)?(?: en total)?", "f",
            lambda m, at, s: float(m.group(1)) in vals)
    # "cuatro por tres", "diez metros de ancho por seis de alto"
    dim = r"(?: de (?:ancho|largo|alto|fondo|altura|anchura|ample|llarg|alt))"
    f.marca(rf"\b(?:de )?{N}( metros| m)?({dim})? (?:por|x) {N}( metros| m2| m)?({dim})?(?! euros)(?= |$)", "e",
            lambda m, at, s: float(m.group(4)) <= 60 and float(m.group(1)) <= 200 and
            bool(not m.group(2) or m.group(3) or m.group(5) or m.group(6) or re.search(r"\b(?:es|son|mide|miden|fa|hace|tiene)(?: de)? $", s[: m.start()] + (
                "de " if m.group(0).startswith("de ") else "")) and float(m.group(1)) <= 30 and re.match(r" (?:, )?a \d", s[m.end():])) and
            pon(m, at, "q", float(m.group(1)) * float(m.group(4)), u="m2"))
    f.marca(rf"(?:, )?\b(?:o sea|es decir)(?: ,)? {_APROX}{N}(?: metros| m2)?", "f", lambda m, at, s: bool(evs))

    # "cuatro por tres y de alto dos y medio": con la altura son paredes; no se inventa la cuenta, se pregunta
    f.marca(rf"(?:\b(?:mide|son|y) )*§(?: ,)?(?: y)? (?:de |con )?(?:alto|altura|alt|altura de|alto de) {_APROX}{_NN}(?: metros)?(?! euros)(?= [,.;]| y |$)", "x",
            lambda m, at, s: [evs.pop(i) for i in list(evs) if at[m.start()] <= i <= at[m.end() - 1]] is not None)
    f.marca(rf"(?:\b(?:que|son|es|tiene|de|mide|hace|unos) )*\b{_NN} (?:metros|m2)(?: cuadrados)? (?:utiles|construidos|de superficie|de planta|habitables|utils|construits)\b", "x")
    # metros
    def metros(m, at, s):
        k = m.group("k") or ""
        if re.match(r" de (?:altura|alto|ancho|fondo|profundidad|alt)\b", s[m.end("k"):]) or re.search(r"\bhasta(?: los)? $|\ba los $", s[: m.start()]) or (
                re.search(r"\ba $", s[: m.start()]) or m.group(0).startswith("a ")) and float(m.group(1)) <= 6:
            return False
        u = m.group("u")
        return pon(m, at, "q", m.group(1), u="ml" if "line" in k or "largo" in k or u == "ml" else "m2" if "cuad" in k or u == "m2" else "metros",
                   fuerte=bool(re.search(r"\b(?:total|todo)\b", m.group(0))))
    f.marca(rf"(?:\b(?:que )?(?:salen a|sale a|a|son|es|te|hay|tiene|tienen|mide|miden|hace|hacen|seran|sera|serian|suman|salen|eran|en total|total|todo)(?: en total)?(?: de)? )?"
            rf"{_APROX}\b{N} (?P<u>m2|ml|metros|mts|m|metro|mt)\b(?P<k>(?: cuadrados?| lineal(?:es)?| de largo)?)"
            rf"(?: (?:en total|cada (?:uno|una)|todo junto|cadascun\w*))?(?: entre (?:las )?(?:paredes|pared|techos?|parets|sostre) y (?:el |los |las )?(?:paredes|pared|techos?|parets|sostres?))?",
            "e", metros)
    # horas, días, unidades
    f.marca(rf"\b(?:en|tardar\w*|durante|tardo|tardamos)(?: unos)? {_NN} (?:dias|semanas|horas|jornadas)\b", "x")
    f.marca(rf"\b(?P<n>un|una|{_NN}) (?P<u>horas?|dias?|jornadas?) y (?:medio|media)\b", "e",
            lambda m, at, s: pon(m, at, "q", (1 if m.group("n")[0] == "u" else float(m.group("n"))) + 0.5, u="h" if m.group("u")[0] == "h" else "ud", cosa="tiempo"))
    f.marca(rf"\b{N} (?P<u>horas?|h|dias?|jornadas?|semanas?|noches|nits)\b", "e",
            lambda m, at, s: pon(m, at, "q", m.group(1), u="h" if m.group("u")[0] == "h" else "ud", cosa="tiempo"))
    f.marca(rf"\b(?:son )?{N} (?:unidades|uds?|piezas|unidad)\b", "e", lambda m, at, s: pon(m, at, "q", m.group(1), u="ud"))

    # precio por unidad
    f.marca(rf"\ba {N}(?:(?: ,)? {_NN}| y {_NN})+(?: euros)?(?= [.;¦]|$)", "e",
            lambda m, at, s: pon(m, at, "p", m.group(1), lista=[float(x) for x in re.findall(_NN, m.group(0))]))
    f.marca(rf"\b(?:el |a )?precio (?:por|del|de|el|per) (?:el )?(?:metros?(?: cuadrados?)?|m2)(?: (?:es|son|de|:|a|sera|,))* {N}(?: euros)?(?= |$)", "e", lambda m, at, s: pon(m, at, "p", m.group(1)))
    # "son 58 metros, el metro a diez euros", "la unidad sale a 45"
    f.marca(rf"\b(?:y )?(?:(?:a |por )?(?:el|la|cada) (?:metros?(?: cuadrados?| lineal)?|m2|ml|unidad|hora|dia|pieza|una|uno)|cada una|cada uno)(?: (?:me|te|le|se|lo|la))* ?"
            rf"(?:a|son|es|sale a|sale por|cuesta|vale|cobro a|cobro|dejo a|dejo en|va a|esta a|por) {_APROX}{N}{_FIN_P}", "e",
            lambda m, at, s: pon(m, at, "p", m.group(1), cada=bool(re.search(r"unidad|cada|pieza|una|uno", m.group(0)))))
    f.marca(rf"\b(?:(?:los|las|els|les) (?P<k>[2-4])|(?:ambos|ambas|cada uno de ellos))(?: ,)?(?: (?:van|salen|son|y))? a (?P<v>{_NN})(?:(?: euros)? {_PER}|{_FIN_P})", "e",
            lambda m, at, s: sum(e.t == "q" for e in evs.values()) >= max(1, int(m.group("k") or 2) - 1) and pon(m, at, "p", m.group("v"), fuerte=True))
    todos = r"\btod[oa]s?\b"
    f.marca(rf"(?<=§ )x {N}(?: euros)?\b{_NO_PRECIO}", "e", lambda m, at, s: pon(m, at, "p", m.group(1)))
    # "cinco vigas, treinta euros por viga", "cinco plantas a 480 la planta": el precio es de lo que acaba de contar
    contado = {_singular(x) for x in re.findall(r"(?:\b\d+|§) (?:[a-z]+ )?([a-z]{3,}s)\b", f.render()[0])} - {"euro", "metro", "dia", "hora", "mano", "capa", "semana"}
    luego = {x: v for x, v in re.findall(r"\b([a-z]{3,}s)(?: ,)? (?:que )?(?:son|hay) (\d+)\b(?! (?:metros|m2|ml|euros))", f.render()[0])}
    contado |= {_singular(x) for x in luego} | {x[:-2] + "a" for x in luego if x.endswith("es")}
    s0 = f.render()[0]
    for m in re.finditer(r"\b\d+(?:\.\d+)?(?: euros)? (?:cada|la|el|l|por|per) ([a-z]{3,})\b", s0):  # "aulas de primaria, seis, a 310 euros cada aula"
        if m.group(1) not in ("metro", "metros", "hora", "dia") and re.search(rf"\b{re.escape(re.sub('[ae]$', '', m.group(1)))}[ae]?s\b", s0[: m.start()]):
            contado.add(m.group(1))
    if contado:
        def por_cosa(m, at, s):
            if not any(m.group(2) + x in _contables() for x in ('s', 'es')) and (n := [*re.finditer(
                    rf"\b(\d+) (?=(?:[a-z]+ )?{m.group(2)}e?s\b)|\b{re.sub('a$', '', m.group(2))}[ae]?s(?: de [a-z]+)?(?: ,)? (?:(?:que )?(?:son|hay) )?(\d+)\b(?! (?:euros|metros|m2|ml))", s[: m.start()])]):
                g = 1 if n[-1].group(1) else 2
                x = at[n[-1].start(g)]
                evs.setdefault(x, Ev("q", float(n[-1].group(g)), x, "ud"))
                f.usa(x, x + 1, "e")
            return pon(m, at, "p", m.group(1), cada=True)
        f.marca(rf"(?:\b(?:a|por|son) )*{_APROX}\b{N}(?: euros)? (?:por|per|cada|la|el|l) ({'|'.join(map(re.escape, sorted(contado)))})\b", "e", por_cosa)
    f.marca(rf"(?:\b(?:a precio de|a razon de|a|por|x|son|cobro|y|todo|todos|todas|toda) )*{_APROX}\b{N}(?: euros)? {_PER}(?: (?:en |a )?todo\b)?", "e",
            lambda m, at, s: pon(m, at, "p", m.group(1), cada="cada" in m.group(0), fuerte=bool(re.search(todos, m.group(0)))))
    f.marca(rf"\b(?:a )?{N} euros (?:la|el) (?P<c>\w+)(?= [,.;¦]| y |$)", "e",
            lambda m, at, s: any(x.startswith(m.group("c")) and x.endswith("s") and x in _contables() for x in s[: m.start()].split()) and
            pon(m, at, "p", m.group(1), cada=True))
    f.marca(rf"(?P<t>{todos} )?\b(?:a precio de|a razon de|a) {_APROX}{N}{_FIN_P}(?P<t2> {todos})?", "e",
            lambda m, at, s: pon(m, at, "p", m.group(2), fuerte=bool(m.group("t") or m.group("t2"))))
    f.marca(r"(?:\b(?:y|a|al|el) )*\b(?:mismo|mateix) (?:precio|preu)\b|\bigual de precio\b|\ba lo mismo\b", "e",
            lambda m, at, s: pon(m, at, "p", -1))
    # "los techos lo mismo" (la misma medida que lo anterior)
    f.marca(r"\b(?:(?:lo|el|la|los|las) )?(?:mism[oa]s?|mateix(?:os|a|es)?|mesm[oa]s?|iguales|igual)\b(?: (?:metros|medidas?|superficie|cantidad))?(?= (?:[,.;¦§]|a |pero|y )|$)", "e",
            lambda m, at, s: pon(m, at, "i", 0))
    f.marca(rf"(?<=§ )(?:, )?(?:los|las|els|les) [2-4](?= [,.;¦§]| y | \d| [a-z]{2,}(?:ar|er|ir)\b|$)", "f",
            lambda m, at, s: (ult := max((e for e in evs.values() if e.t == "p" and e.i < at[m.start()]), key=lambda e: e.i, default=None)) is not None and
            setattr(ult, "fuerte", True) is None)  # "a 7 el metro los dos"
    # "pintar, los cincuenta también, a cinco" (los mismos metros que acaba de decir)
    f.marca(rf"(?:\b(?:y|i) )?\b(?:los|els|las|les) (?:mism[oa]s |mateix(?:os|es) )?{N}(?: (?:metros|tambien|tambe))*(?= , (?:a |por |per )|(?= §))", "e",
            lambda m, at, s: any(e.t == "q" and e.v == float(m.group(1)) and e.i < at[m.start()] for e in evs.values()) and pon(m, at, "q", m.group(1), u="metros"))
    # precio cerrado
    todo = r"(?:todo(?: junto| incluido| ello)?|en total|total|precio(?: (?:cerrado|total|final))?|(?:trabajo|obra|faena) (?:complet[oa]|enter[oa])|importe(?: total)?|el conjunto)"
    f.marca(rf"(?:\b(?:y|el|la|un|lo|me) )*(?<!euros )(?<!euros en )\b{todo}(?: (?:son|es|de|por|serian|seria|a|en|,|:|unos|¦))* {_APROX}{N}(?: euros)?(?: en total| todo)?{_NO_PRECIO}",
            "e", lambda m, at, s: pon(m, at, "t", m.group(1), fuerte=True))
    f.marca(rf"(?:\b(?:por|per|x) )?{_APROX}\b{N} euros (?:por )?(?:en total|todo(?: junto| incluido)?|total)\b", "e",
            lambda m, at, s: pon(m, at, "t", m.group(1), fuerte=True))
    f.marca(rf"\b(?:por|per|x) (?:un (?:total|importe) de )?{_APROX}{N}{_FIN_P}", "e",
            lambda m, at, s: pon(m, at, "t", m.group(1)))
    f.marca(rf"(?:\b(?:de|son|es|unos|unas) )*\b{N} euros\b", "e", lambda m, at, s: pon(m, at, "m", m.group(1)))
    # "300 de mano de obra" (euros sin decirlo); "80 de pintura" solo si ya está hablando de importes
    f.marca(rf"\b(?P<q>{N}) (?:de|en|para|d) (?:la |el |los )?(?P<b>{_BULTO}|pintura)\b", "e",
            lambda m, at, s: (m.group("b") != "pintura" or bool(re.search(rf"\b{_BULTO}\b", s)) and not any(e.t == "q" for e in evs.values())) and
            pon(m, at, "t", m.group(2)))

    # cuentas: "cuatro puertas", "una ventana", "doce habitaciones a 110 cada una"
    s, at = f.render()
    for m in re.finditer(rf"\b(?P<n>{_NN}|un|una) (?=(?P<c1>[a-z]+)(?: (?P<c2>[a-z]+))?)", s):
        uno = m.group("n") in ("un", "una")
        v = 1.0 if uno else float(m.group("n"))
        for c in (m.group("c1"), m.group("c2")):
            cont = c in _contables()
            if not c or c in _NO_CONTAR or c != m.group("c1") and (not cont or m.group("c1") in _COLA | {"metros"}) or \
                    not (cont or not uno and c.endswith("s") and len(c) > 3) or uno and c.endswith("s"):
                continue
            if v == int(v) and v <= 500:
                evs.setdefault(at[m.start()], Ev("c", v, at[m.start()], "ud",
                                                 cosa="sala" if c in _estancias() else "cont" if cont else "otro"))
            break
    # números que quedan sin apellido ("dos manos", "cinco plantas" o "las dos" describen: se quedan en el nombre)
    f.marca(rf"(?<!\blas )(?<!\blos )(?<!\bels )(?<!\botras )\b{N}(?! (?:%|manos?|mans|capas?|plantas?|personas|colores|tonos|caras?|cares|veces|lados|alturas|partes|(?:metros|m) de (?:altura|alto|ancho|fondo|profundidad))\b)(?= |$)",
            "e", lambda m, at, s: at[m.start()] not in evs and not (re.match(r" de [a-z]", s[m.end():]) and re.search(r"\b(?:manos?|ma|mans|capas?|capa|capes) (?!de obra|d obra)(?:[a-z]+ ){1,4}y $", s[: m.start()])) and
            pon(m, at, "b", m.group(1)))  # "una mano de imprimación y dos de esmalte"
    return evs


# ---------------------------------------------------------------- agrupar en líneas

_COLA = set("""que son es de del hay tiene tienen mide miden unos unas como en total por a al y seran sera serian eran cobro le lo se sale
salen cuesta vale precio importe el la los las un una con mas o para ya todo toda todos todas cada pero si esta estan suma
suman fa fan l d me per yo i entre cosa que eso esto esos esas estos estas mismo misma mismos mismas dicho he""".split())
_CABEZA = (nlu._EDGE | nlu._LEAD | _PRON | set("""apuntale apuntali ponlo ponla dale cobrale cobra ese esa si pero asi solo eran era
seran serian seria per cual este esta ya yo cierto quiere puedes podrias porque como tambien""".split())) - {"otra", "otro", "mano", "bien"}
_ADJUNTO = re.compile(r"(?:y )?(?:(?:con|sin)\b|incl\w+|todo incl\w+|material(?:es)?(?: y mano de obra)? (?:y \w+ )?(?:incl\w+|aparte|no incl\w+)|"
                      r"mano de obra (?:y materiales? )?incl\w+|no incl\w+|(?:en |de |color )+(?:blanco|blanc|negro|gris|crudo|beige|mate|satinado|brillo|"
                      r"color|tono)\b)")


@dataclass
class Linea:
    w: list = field(default_factory=list)  # índices de las palabras que dicen qué trabajo es
    q: float | None = None
    u: str | None = None
    p: float | None = None
    tot: float | None = None
    corte: list = field(default_factory=list)  # posiciones en w donde hubo una coma o una «y»
    cola: str = ""  # medida que se queda escrita en el nombre ("de doce metros cada una")
    rango: bool = False  # el nombre es todo lo dicho, medidas incluidas
    sep_precio: bool = False
    todos: bool = False
    igual: bool = False  # "lo mismo": la medida de la línea anterior
    pre: str = ""  # de qué son: "seis ventanas, tres grandes..." -> "ventanas grandes"
    p_antes: bool = False  # "a ocho euros el metro, el salón 40 metros y..."
    antes: bool = False  # la medida o el precio iban delante del trabajo ("mil euros por pintar...")

    @property
    def precio(self):
        return self.p is not None or self.tot is not None

    @property
    def ev(self):
        return self.q is not None or self.precio


_LINEAL = re.compile(r"\b(?:encimeras?|tanca|tanques|cornisas?|molduras?|junquillos?|canalon(?:es)?|bajantes?|bordillos?|escocias?|remates?|zocalos?|vallas?|verjas?|tuberias?|vigas?|perfiles|juntas?|cenefas?|"
                     r"pasamanos|cantoneras?|listones|canaletas?|motllures?|cornises|baranes)\b")


class Agrupa:
    def __init__(self, f: Frase, evs: dict[int, Ev]):
        self.sin_nombre: list[float] = []  # importes que no se sabe de qué trabajo son
        self.f, self.evs = f, evs
        self.L, self.lin, self.salta = Linea(), [], -1
        self.k_ev, self.salta_pal = -1, ""
        self.vale: dict[int, bool] = {}
        self.els: list[tuple] = []  # ("w", palabra, i) · ("sep", fuerza, i) · ("ev", Ev, i)
        for i, t in enumerate(f.toks):
            if i in evs:
                self.els.append(("ev", evs[i], i))
                if t.k == "n" or evs[i].t != "c":
                    continue
            if t.u in ("f", "e", "c"):
                continue
            if t.u == "x":
                self.els.append(("sep", 1, i))
            elif t.k == "p":
                if t.n in _SEP:
                    self.els.append(("sep", _SEP[t.n], i))
            else:
                if t.n == "y":
                    self.els.append(("sep", 0, i))
                self.els.append(("w", t.n, i))

    # -- mirar adelante
    def trozo(self, k: int) -> str:
        """Las palabras desde k hasta la siguiente coma, «y» o medida."""
        out = []
        for x in self.els[k:]:
            if x[0] == "w" or x[0] == "ev" and x[1].t in "cb" and (self.f.toks[x[2]].k == "n") and (x[1].t == "c" or not out):
                out.append(self.f.toks[x[2]].n)
            elif not (x[0] == "sep" and x[1] == 0 and not out):
                break
        return " ".join(out)

    def ev_tras(self, k: int) -> bool:
        """¿Al acabar las palabras que siguen viene una medida o un precio, sin coma?"""
        for n, x in enumerate(self.els[k:], k):
            if x[0] == "ev":  # "...el salón y la fachada y cuatro persianas": esas persianas no son de la fachada
                return not (n > k + 1 and self.els[n - 1][:2] == ("w", "y"))
            if x[0] == "sep" and x[1] or n > k + 1 and x[:2] == ("w", "y") and n + 1 < len(self.els) and self.els[n + 1][0] == "w" and \
                    _VERBO.match(self.els[n + 1][1]) and not _VERBO.match(self.els[n - 2][1] if self.els[n - 2][0] == "w" else ""):
                return False
        return False

    def propia(self, k: int) -> bool:
        """¿Lo que viene es UNA cosa con su propia medida detrás, aunque haya una coma en medio?"""
        for n, x in enumerate(self.els[k:], k):
            if x[0] == "ev":
                return n > k and x[1].t == "q" and x[1].u in ("m2", "metros") and not self.els[n - 1][:2] == ("w", "y") and not self.trozo(n + 1).startswith(("de ", "en "))
            if x[0] == "sep" and x[1] and not (n + 1 < len(self.els) and self.els[n + 1][0] == "ev") or n > k + 1 and x[:2] == ("w", "y"):
                return False
        return False

    def sig_ev(self, k: int, fuera: bool = True) -> Ev | None:
        """Siguiente medida o precio (fuera=False: sin salir de la oración)."""
        for n, x in enumerate(self.els[k:], k):
            if x[0] == "ev":
                if x[1].t == "c" and x[1].cosa != "cont":
                    if n not in self.vale:
                        self.vale[n] = self.cuenta_vale(x[1], n)
                    if not self.vale[n]:
                        continue
                return x[1]
            if x[0] == "sep" and x[1] == 2 and not fuera:
                return None
        return None

    def txt(self, L: Linea | None = None) -> str:
        return " ".join(self.f.toks[i].n for i in (L or self.L).w)

    def unidad(self, L: Linea) -> str | None:
        s = self.txt(L)
        p = _clase(s)
        if not p and _LINEAL.search(s):
            return "ml"
        cosas = any(w in _contables() for w in s.split())
        if p and p["unidad"] != "m2":
            return "ud" if cosas and p["unidad"] == "global" else p["unidad"]
        if cosas and not (p and p["id"] != "paredes"):
            return "ud"
        return "m2" if p or nlu._estancias(s) else None

    def clase_id(self, L: Linea) -> str:
        return (_clase(self.txt(L)) or {"id": "paredes"})["id"]

    # -- construir
    def nueva(self):
        if self.L.w or self.L.ev:
            self.lin.append(self.L)
        self.L = Linea()

    def poda(self):
        """Quita el pegamento que queda antes de una medida: "el salón que son unos [40 metros]"."""
        while self.L.w and self.f.toks[self.L.w[-1]].n in _COLA:
            self.L.w.pop()
        if self.L.w and all(self.f.toks[i].n in _CABEZA for i in self.L.w):
            self.L.w, self.L.corte = [], []

    def recupera(self) -> Linea:
        """Una medida o un precio sin nada delante es de lo último que dijo ("Los techos. 30 metros")."""
        if not self.L.w and self.L.q is None and not self.L.precio and self.lin and not self.lin[-1].precio:
            self.L = self.lin.pop()
        return self.L

    def corre(self) -> list[Linea]:
        y = None  # una «y» tras un trabajo completo: se decide con la palabra siguiente si une o empieza otro
        sep, tras, prev_p = 2, False, None  # último separador; ¿lo anterior fue una medida o precio?; último precio
        for k, (tipo, x, i) in enumerate(self.els):
            if tipo == "sep":
                sep = x if sep is None else max(sep, x)
                if self.L.w:
                    if self.L.corte and self.L.corte[-1] == len(self.L.w):
                        continue
                    self.L.corte.append(len(self.L.w))
                continue
            if tipo == "w":
                if k <= self.salta or self.salta_pal:
                    saltada, self.salta_pal = x == self.salta_pal, ""
                    if k <= self.salta or saltada:
                        continue
                if x == "y" and self.L.ev and self.L.w and self.L.precio and (self.L.q is not None or self.L.tot is not None) and (not self.L.antes or self.L.q is not None):
                    y = i
                    continue
                antes = self.L
                if y is not None and (sep is None or not self.sigue(k, sep, tras)):
                    self.nueva()
                self.palabra(k, i, sep, tras)
                if y is not None and self.L is antes:
                    self.L.w.insert(-1, y)
                sep, tras, y = None, False, None
                continue
            y = None
            e: Ev = x
            if e.t == "b":
                e = self.suelto(e, k)
            elif e.t == "m":
                e = self.importe(e)
            if e.t == "c" and not self.cuenta_vale(e, k):
                if self.f.toks[i].k == "n":  # se queda en el nombre: "pintar dos habitaciones y el pasillo"
                    self.palabra(k, i, sep, tras)
                    sep, tras = None, False
                continue
            if e.t == "c":
                if self.L.ev:
                    self.nueva()
                else:
                    self.k_ev = i
                    self.separa_ultimo()
                self.L.q, self.L.u = e.v, "ud"
                sep, tras = (sep, tras) if self.f.toks[i].k == "w" and not self.L.w else (None, False)
                continue
            if e.t == "i":
                self.L.igual = self.L.igual or bool(self.L.w)
                ant = self.lin[-1] if self.lin else None
                if self.L.w and self.L.q is None and ant and ant.q is not None and ant.u in ("m2", "ml", "metros") and self.unidad(self.L) in ("m2", None):
                    self.poda()
                    self.L.q, self.L.u = ant.q, ant.u
                continue
            if e.t == "q":
                self.medida(e, k, i, sep)
            elif e.t == "p":
                prev_p = prev_p if e.v == -1 else e.v
                if prev_p is not None:
                    self.precio(e, prev_p, sep, k)
            else:
                self.total(e, k)
            sep, tras = None, True
        self.nueva()
        a = self.lin[0] if self.lin else None  # "a siete euros el metro, el salón 40 metros y la entrada doce"
        if a and a.antes and a.p is not None and a.q is not None and all(not x.precio for x in self.lin[1:]):
            for x in self.lin[1:]:
                if x.q is not None and x.u in ("m2", "metros", "ml"):
                    x.p = a.p
        for n, a in enumerate(self.lin):
            for x in self.lin[n + 1:] if a.p_antes and a.q is not None else []:
                if x.precio or x.q is None or x.u not in ("m2", "metros", "ml"):
                    break
                x.p = a.p
        return self.lin

    def palabra(self, k: int, i: int, sep, tras: bool):
        L = self.L
        t = self.f.toks[i].n
        if (sep is not None or tras) and L.ev and L.w and not self.sigue(k, sep, tras) or \
                sep is None and not tras and L.tot is not None and L.antes and _VERBO.match(t) and (nlu._estancias(self.txt()) or _clase(self.txt())) and \
                self.f.toks[L.w[-1]].n not in _COLA | {"y"} and not _VERBO.match(self.f.toks[L.w[-1]].n) and self.sig_ev(k) or \
                sep is None and not tras and L.precio and L.antes and t in _ARTIC and (nlu._estancias(self.trozo(k)) or _clase(self.trozo(k))) and (nlu._estancias(self.txt()) or _clase(self.txt())) and \
                self.f.toks[L.w[-1]].n not in _COLA | {"y"} and not _VERBO.match(self.f.toks[L.w[-1]].n) and self.sig_ev(k) or \
                L.tot is not None and (_VERBO.match(t) or t in _ARTIC | {"para", "en"} and (nlu._estancias(self.trozo(k)) or _clase(self.trozo(k)))) and self.sig_ev(k) and \
                re.fullmatch(rf"(?:(?:de|la|el|los) )*{_BULTO}", self.txt()) or \
                sep == 2 and L.w and not L.ev and not set(self.trozo(k).split()) <= _COLA and not self.explica(k):
            self.nueva()
        if not self.L.w and self.L.ev:
            self.L.antes = self.L.u != "ud"
            self.L.p_antes = self.L.p is not None and self.L.q is None
        if self.f.toks[i].n != "y" or self.L.w:
            self.L.w.append(i)

    def explica(self, k: int) -> bool:
        """"La fachada de atrás. Limpiar y pintar con dos manos, 90 metros": el transcriptor pone un punto en cada pausa."""
        tr, s = self.trozo(k), self.txt()
        nx, punto = None, False
        for x in self.els[k:]:
            if x[0] == "ev" and not (x[1].t == "c" and x[1].cosa != "cont"):
                nx = x[1]
                break
            if x[0] == "w" and punto:
                break
            punto = punto or x[0] == "sep" and x[1] == 2  # "tapar manchas y pintar. 10 metros": la medida puede ir tras otra pausa
        if nx and nx.t in "tm" and re.match(r"(?:(?:ella|ellos|yo|el|jo) )?(?:cliente |clienta )?(?:pone|ponen|pongo|posa|posen|pose)\b", tr):
            return True  # "pintar toda la casa. Ella pone el material, 1.400 euros"
        hace = re.match(r"(?:(?:lo|la|los|las|ho) )?([a-z]+)", tr)
        return bool(tr and (_VERBO.match(tr.split()[0]) or hace and hace.group(0) != hace.group(1) and hace.group(1) in _CONJ) and nx and nx.t in "qtm" and not nlu._estancias(tr) and
                    not re.search(rf"\b{_cosas()}\b", tr) and
                    not any(_VERBO.match(w) for w in s.split()) and (nlu._estancias(s) or _clase(s)) and
                    not re.match(r"(?:es|son|hay|tiene|tienen|era|que) ", s))

    def sigue(self, k: int, sep, tras: bool) -> bool:
        """¿Lo que viene es más explicación de la misma línea o ya es otro trabajo?"""
        L, tr = self.L, self.trozo(k)
        if L.antes and L.q is not None and not L.precio and (nx := self.sig_ev(k)) and nx.t in "ptmb" and any(
                x.q is not None and not x.precio and self.txt(x) == tr for x in self.lin):
            return False  # "60 metros de paredes y 20 de techo, paredes a 6, techo a 8"
        if L.w and _VERBO.match(self.f.toks[L.w[-1]].n) and re.match(r"y [a-z]{2,}(?:ar|er|ir)\b", tr) and L.antes:
            return True  # "mil euros por reparar y pintar el pasillo"
        if L.q is not None and not L.precio and (_clase(self.txt()) or {}).get("id") in (_clase(tr) or {}).get("incluida_en", []):
            return True  # "quitar el gotelé, 15 metros, y alisarlo, a 6"
        if L.q is not None and not (L.precio and self.sig_ev(k)) and not _clase(self.txt()) and re.match(r"(?:y |a )*pintar(?:lo|la|los|las)?\b", tr) and not nlu._estancias(tr) and \
                (_clase(tr) or {}).get("generica") and not (self.sig_ev(k) and self.sig_ev(k).t in "qbc"):
            return True  # "la nave, mil metros, a pintar de gris"
        if L.q is not None and not L.precio and not _clase(self.txt()) and nlu._estancias(self.txt()) and not nlu._estancias(tr) and \
                _VERBO.match(tr.split()[0] if tr else "") and (_clase(tr) or {}).get("unidad") == "m2" and (nx := self.sig_ev(k)) and nx.t in "pt":
            return True  # "la habitación grande, 33 metros, quitar el papel, a cinco"
        if L.q is not None and not L.precio and not any(_VERBO.match(w) and not re.search(r"l[oa]s?$", w) for w in self.txt().split()) and (nx := self.sig_ev(k)) and nx.t in "pt" and \
                re.fullmatch(r"(?:(?:y )?(?:hay que |a )?\w+(?:ar|er|ir|re)(?: ?(?:lo|la|los|las|ho))(?: |$))+", tr + " "):
            return True
        if L.q is not None and not L.precio and not nlu._estancias(tr) and re.match(r"(?:(?:la|una|dos|tres|con|en) )?(?:pintura|esmalte|manos?|barniz|acabado|color|plastica)\b", tr) and \
                (nx := self.sig_ev(k)) and nx.t == "p" and (nlu._estancias(self.txt()) or _clase(self.txt())):
            return True  # "cocina y baño, 25 metros, pintura antimoho, a nueve"
        if L.q is not None and not L.precio and re.match(r"(?:y )?(?:con )?(?:una|dos|tres|[1-4]) (?:manos?|capas?) (?:de|d)\b", tr) and (nx := self.sig_ev(k)) and nx.t == "p":
            return True  # "la fachada son 210 metros, lleva imprimación y dos manos de pintura, a quince"
        if sep is None and tras and L.q is not None and re.match(r"[a-z]{2,}[ai]d[oa]s?\b(?! (?:de|del|el|la|los|las|d)\b)", tr):
            return True  # "siete puertas a ochenta y cinco cada una lacadas en blanco"
        if sep is None and tras and len(L.w) == 1 and _VERBO.match(self.txt()):
            return True  # "pintar 12 metros la terraza"
        if L.precio and re.match(rf"(?:y )?(?:la )?{_BULTO}\b", tr) and not self.sig_ev(k):
            return True  # "mil euros por el piso, mano de obra y materiales"
        if L.precio and not self.sig_ev(k) and re.fullmatch(r"(?:(?:y|todo|toda|las|los|el|la|paredes|pared|techos?|parets?|sostres?) ?)+", " ".join(
                x[1] for x in self.els[k:] if x[0] == "w")):
            return True  # "el piso, mil cien euros, todo, paredes y techos"
        if L.q is not None and L.precio and re.match(r"(?:y )?[a-z]{2,}(?:ar|er|ir)(?:lo|la|los|las)?\b", tr) and self.sig_ev(k):
            return False  # "60 metros de pladur a 18 y pintarlo a 6"
        if L.antes and L.tot is not None and sep == 0 and nlu._estancias(tr) and nlu._estancias(self.txt()) and self.propia(k):
            return False  # "900 euros por pintar el salón, y la terraza, 41 metros a doce"
        if L.antes and not (sep is not None and self.sig_ev(k) and (
                L.q is not None and L.precio and (nlu._estancias(tr) or re.search(rf"\b{_BULTO}\b", tr)) or
                re.fullmatch(rf"(?:(?:de|la|el|los) )*{_BULTO}", self.txt()) and (nlu._estancias(tr) or _clase(tr)))) and (not self.sig_ev(k) or sep == 0 and (not self.ev_tras(k) or L.q is not None and not L.precio and self.sig_ev(k).t == "p")):
            return True  # "mil euros por pintar el salón y la cocina"
        if not tr or set(tr.split()) <= _COLA or sep is None and tras and re.match(r"(?:de|del|d|con|en|por|sin|para)\b", tr) and not (
                L.precio and self.ev_tras(k) and (re.fullmatch(rf"(?:de|en|por|para) (?:(?:el|la|los) )?{_BULTO}(?: pon| ponle)?", tr) or
                                                  re.match(r"(?:por|per|de) [a-z]{2,}(?:ar|er|ir)\b", tr) or
                                                  re.match(r"(?:en|para) (?:el|la|los|las) ", tr) and nlu._estancias(tr) and (
                                                      L.q is not None and bool(nlu._estancias(self.txt())) or self.sig_ev(k).t in "qb"))) or _ADJUNTO.match(tr):
            return True
        if L.q is not None and not L.precio and not _clase(tr) and not nlu._estancias(tr) and not re.match(r"(?:y )?(?:el|la|los|las|un|una) ", tr) and \
                not any(w in _contables() or _VERBO.match(w) for w in tr.split()):
            nx = next((x[1] for x in self.els[k:] if x[0] == "ev"), None)
            return bool(nx and nx.t in ("p", "t", "m"))
        return False

    def medida(self, e: Ev, k: int, i: int, sep):
        en_nombre = e.cosa and e.cosa != "tiempo"
        if e.cosa == "tiempo" and self.L.w and not self.L.ev and (nlu._estancias(self.txt()) or _clase(self.txt())) and (nx := self.sig_ev(k + 1)) and nx.t in "tmb" and nx.v >= 30:
            return  # "el salón dos días, trescientos sesenta": lo que tarda no es lo que cobra
        if not en_nombre:
            self.poda()
        L, tr = self.L, self.trozo(k + 1)
        if L.q is not None and not L.precio and (L.q == e.v and not tr or e.fuerte and not tr.startswith("de ")):
            return  # "...en total 65 metros" tras haberlos dicho uno a uno
        if L.q is not None or L.precio and L.w and e.cosa == "tiempo" and (nx := self.sig_ev(k + 1)) and nx.t == "p" or L.precio and L.w and (sep == 2 or tr.startswith("de ") or (L.q is not None or L.tot is not None) and re.match(r"en (?:el|la|los|las|l) ", tr)):
            self.nueva()
        elif not tr.startswith("de "):
            self.recupera()
        if self.L.q is not None:
            self.nueva()
        self.separa_contables()
        L = self.L
        L.q, L.u = e.v, e.u
        if en_nombre and L.w:
            L.cola = e.cosa
        elif e.cosa == "tiempo" and not (e.u == "h" and re.search(rf"\b{_BULTO}\b", self.txt())):
            L.w.append(i + 1)

    def precio(self, e: Ev, v: float, sep, k: int):
        self.poda()
        if self.L.precio and not e.cada and self.repetido(v):
            return
        tr = self.trozo(k + 1)  # "90 de pared y 75 de techo, a 5 las paredes": dice de cuál es el precio
        if re.match(r"(?:(?:el|la|los|las) )?\w+$", tr) and (c := _clase(tr)) and self.clase_id(self.L) != c["id"] and not e.lista and not (
                self.L.w and self.L.q is None and any(x.q is not None and not x.precio and self.txt(x) == self.txt() for x in self.lin)):
            suyas = [x for x in self.lin if x.q is not None and not x.precio and self.clase_id(x) == c["id"]]
            if suyas:
                for x in suyas:
                    x.p = v
                self.salta = k + len(tr.split())
                return
        if e.lista:
            libres = [x for x in [*self.lin, self.L] if (x.w or x.q is not None) and not x.precio]
            for x, y in zip(libres[-len(e.lista):], e.lista):
                x.p = y
            return
        if self.L.precio:
            self.nueva()
        L = self.recupera()
        if L.q is None and not e.cada and re.search(rf"\b{_BULTO}\b", self.txt(L)) and not nlu._estancias(self.txt(L)) and \
                not any(_VERBO.match(x) for x in self.txt(L).split()):
            L.tot = v  # "mano de obra a cuarenta euros"
            return
        if L.q is None and v >= 100 and not e.cada and self.unidad(L) not in ("ud", "h"):
            L.tot = v  # "pintar el salón a 300 euros"
            return
        if e.cada and L.q is None and v > 25 and (partes := self.una_a_una(L)):
            for x in partes:
                x.tot = v
            self.lin += partes[:-1]
            self.L = partes[-1]
            return
        L.p, L.sep_precio, L.todos = v, sep is not None, e.fuerte
        # "el salón 30 metros y el pasillo 10, a 7": el precio del final vale para lo anterior que no lo tenía
        fam = {"m2": "m", "metros": "m", "ml": "m"}
        for n, x in reversed(list(enumerate(self.lin))):
            igual = self.clase_id(x) == self.clase_id(L)
            if x.igual and not x.precio and not L.todos and n and self.lin[n - 1].precio:
                break  # "el pasillo de la segunda, lo mismo. Comedor... a 7": lo mismo que lo de antes, no que lo de después
            if x.precio or x.q is None or fam.get(x.u, x.u) != fam.get(L.u, L.u) or \
                    not (L.todos or igual or L.sep_precio and L.u != "ud"):
                break
            x.p = v

    def una_a_una(self, L: Linea) -> list[Linea]:
        """"pintar el baño y la cocina, 140 cada uno": dos trabajos de 140."""
        cortes = [0, *(c for c in L.corte if 0 < c < len(L.w)), len(L.w)]
        trozos = [[i for n, i in enumerate(L.w[a:b]) if n or self.f.toks[i].n != "y"] for a, b in zip(cortes, cortes[1:])]
        if len(trozos) < 2 or any(len(nlu._estancias(self.txt(Linea(w=t)))) != 1 or self.unidad(Linea(w=t)) == "ud" for t in trozos):
            return []
        v = [trozos[0][0]] if _VERBO.match(self.f.toks[trozos[0][0]].n) else []
        return [Linea(w=t if not n or not v or _VERBO.match(self.f.toks[t[0]].n) else v + t) for n, t in enumerate(trozos)]

    def repetido(self, v: float) -> bool:
        """"40 metros a 7, sale a 280 euros": es la cuenta de lo que ya ha dicho, no otro precio."""
        if self.L.w and self.L.ev and self.L.precio is False:
            return False
        imp = [x.tot if x.tot is not None else (x.q or 0) * x.p for x in [*self.lin, self.L] if x.precio]
        return bool(imp) and v > 30 and (self.L.q is not None or len(imp) > 1) and (abs(imp[-1] - v) < 0.6 or len(imp) > 1 and abs(sum(imp) - v) < 0.6)

    def total(self, e: Ev, k: int):
        self.poda()
        if (self.L.precio or not self.L.w and self.L.q is None) and not self.trozo(k + 1) and self.repetido(e.v):
            return
        if e.fuerte and self.todo_por(e.v):
            return
        if e.fuerte and not (self.L.w or self.L.q is not None) and self.lin and not self.trozo(k + 1):
            return  # "en total 1.520": la suma de lo ya dicho
        if self.L.precio:
            if e.fuerte:
                return
            self.nueva()
        L = self.L if self.trozo(k + 1) else self.recupera()
        if not e.fuerte and L.q and (L.u in ("m2", "ml", "metros") and e.v <= 40 and e.v / L.q < 1.5 or L.u == "ud" and e.v / L.q < 4):
            L.p = e.v  # "80 metros por 6 euros": nadie pinta 80 metros por 6 euros
            return
        L.tot = e.v

    def todo_por(self, v: float) -> bool:
        """"..., todo por 900": un solo precio para todo lo que no lo tenía."""
        if self.L.precio:
            return False
        grupo = [self.L] if self.L.w or self.L.q is not None else []
        while self.lin and not self.lin[-1].precio:
            grupo.insert(0, self.lin.pop())
        if not grupo:
            return False
        r = grupo[0]
        if len(grupo) > 1:
            r = Linea(w=sorted({x for g in grupo for x in g.w}), rango=any(g.q is not None for g in grupo))
        r.tot, self.L = v, r
        return True

    # -- decisiones
    def cuenta_vale(self, e: Ev, k: int) -> bool:
        """"cuatro puertas a 45" sí; "dos habitaciones por 500", "son cinco plantas, 210 metros" no."""
        nx = self.sig_ev(k + 1, fuera=False)
        if len(self.L.w) > 1 and self.f.toks[self.L.w[-1]].n in ("de", "d", "amb", "con") and e.v > 1 and not self.L.ev and \
                self.f.toks[self.L.w[-2]].n in _contables() and not self.f.toks[self.L.w[-2]].n.endswith("s") and not (nx and nx.cada):
            return False  # "lacar armario de cuatro puertas"
        if nx is None and (n2 := self.sig_ev(k + 1)) and n2.t == "p" and n2.cada and not self.trozo(k + 1).count(" y "):
            nx = n2  # "pintar los tres balcones. 50 euros cada uno."
        if e.cosa == "sala":
            return bool(nx and nx.t == "p" and (nx.cada and nx.v > 15 or nx.v >= 60))
        if e.cosa == "otro":
            return bool(nx and nx.t in ("p", "b")) and not nlu._estancias(self.trozo(k + 1))
        if nx and nx.t == "q" and nx.u in ("m2", "metros", "ml"):  # "seis puertas y el salón 40 metros": los metros son de otra cosa
            fin = next(n for n in range(k + 1, len(self.els)) if self.els[n][1] is nx)
            return any(x[0] == "sep" for x in self.els[k + 1: fin])
        return True

    def separa_ultimo(self):
        """Antes de "cuatro puertas": lo de antes de la última coma es otro trabajo ("pintar el salón y lacar cuatro puertas")."""
        L = self.L
        if not L.w or not L.corte:
            return
        c = L.corte[-1]
        sig = L.w[c] if c < len(L.w) else len(self.f.toks)
        if any(t.n == ":" for t in self.f.toks[L.w[c - 1]: sig][:4]):
            return  # "lacado de la cocina: doce puertas..."
        cosa = next((self.f.toks[x].n for x in range(self.k_ev + 1, len(self.f.toks)) if self.f.toks[x].k == "w"), "")
        if cosa and c == len(L.w) and cosa in self.txt().split():
            self.salta_pal = cosa  # "señalización de plazas, doce plazas": es lo mismo, no se repite
            return
        antes = Linea(w=L.w[:c], corte=[x for x in L.corte if x < c])
        if re.match(r"(?:peldano|escalon|tabica|graon|esglaon)", cosa) and "escalera" in self.txt(antes):
            return  # "barnizar la escalera, trece peldaños a 18"
        if c == len(L.w) and (self.unidad(antes) == "ud" or re.match(r"(?:el )?(?:lacado|barnizado|esmaltado|repaso|repasado)\b", self.txt(antes))) and not any(_VERBO.match(w) for w in self.txt(antes).split()):
            return  # "lacado de la cocina, doce puertas"
        if _VERBO.match(self.f.toks[L.w[c - 1]].n) and c < len(L.w) and _VERBO.match(self.f.toks[L.w[c]].n if self.f.toks[L.w[c]].n != "y" else
                                                                                       self.f.toks[L.w[min(c + 1, len(L.w) - 1)]].n):
            return  # "lijar y barnizar una mesa"
        if len(L.corte) > 1 and nlu._estancias(self.txt(antes)) and re.search(r"[a-z](?:ar|er|ir)(?:la|lo|las|los)$", self.txt(antes)):
            return  # "la escalera, que hay que lijarla y barnizarla, son catorce escalones": son los suyos
        self.lin.append(antes)
        L.w, L.corte = L.w[c:], []

    def separa_contables(self):
        """Antes de unos metros: si lo primero eran puertas o radiadores, no van en esos metros."""
        L = self.L
        for c in L.corte:
            ini, fin = Linea(w=L.w[:c]), Linea(w=L.w[c:])
            if ini.w and fin.w and self.unidad(ini) == "ud" and self.unidad(fin) in ("m2", "ml") and \
                    not _VERBO.match(self.f.toks[fin.w[0]].n):
                self.lin.append(ini)
                L.w, L.corte = fin.w, []
                return

    def luego_por_metro(self, k: int) -> bool:
        """¿El siguiente importe que dice es un precio por metro? Entonces este número son metros, aunque sea grande."""
        for x in self.els[k + 1:]:
            if x[0] == "ev" and x[1].t in "ptm":
                return x[1].t == "p" and x[1].v <= 60 and not x[1].cada
        return False

    def suelto(self, e: Ev, k: int) -> Ev:
        """Un número sin decir de qué: "el pasillo, quince" (metros) · "repasar la escalera, ciento cincuenta" (euros)."""
        L, nx, pegado = self.L, self.sig_ev(k + 1), self.trozo(k + 1)
        if L.precio and L.q is not None and not pegado.startswith("de ") or not L.w and not L.ev and not pegado:
            L = self.lin[-1] if self.lin and not self.lin[-1].precio else L
        s = self.txt(L) or pegado
        un = self.unidad(L) if L.w else (_clase(pegado) or {}).get("unidad")
        como = lambda t, u=None: Ev(t, e.v, e.i, u)  # noqa: E731
        if re.match(r"de (?:las? |los? |el )?(?:pared|paredes|techos?|suelos?)\b", pegado):
            return como("q", "metros")  # "la casa son ciento veinte de pared y noventa y cinco de techo"
        if L.q is None and un != "ud" and re.search(rf"\b{_BULTO}\b|^(?:la )?pintura$", s) and not pegado.startswith("de "):
            return como("t")
        if L.q is None and L.p is not None:  # "paredes a siete, que son setenta"
            return como("q", "ud" if un == "ud" else "metros")
        if L.q is not None and not L.precio and not pegado.startswith("de "):
            if L.q == e.v and nx and nx.t == "p":
                return como("q", L.u)
            return como("p" if e.v <= (25 if L.u in ("m2", "metros", "ml") else 400) else "t")
        if nx and nx.t == "p" and e.v == int(e.v) and e.v <= 60 and s.split() and L.q is None and \
                (un is None and s.split()[-1].endswith("s") or un == "m2" and re.search(r"s(?: que son)?$", s) and nx.v >= (15 if nx.cada else 60)):
            return como("q", "ud")  # "cambiar las manillas, ocho a doce euros"
        if un == "ml" and re.search(r"\b(?:rejas|reixes|vallas|barandillas)\b", s) and nx and nx.t == "p" and nx.v >= 25 and e.v == int(e.v) and e.v <= 12:
            return como("q", "ud")  # "rejas, tres a cuarenta"
        if L.q is None and re.search(r"\b(?:bano|aseo|trastero|balcon|recibidor|despensa|galeria|bany|rebedor|rebost)\b", s) and e.v >= 50 and not (nx and nx.t == "p"):
            return como("t")  # "pintar baño, 90": un baño no tiene 90 metros
        if un == "ml" and nx and nx.t == "p" and nx.cada and e.v == int(e.v) and e.v <= 60:
            return como("q", "ud")  # "barandillas, nueve, a sesenta euros cada una"
        if L.q is None and e.v >= 40 and re.search(r"\b(?:repaso|repas|repasar|repassar|arreglo|arreglar|remates?|retoques?|retocar|remats?)\b", s) and not (nx and nx.t == "p"):
            return como("t")  # "repaso de la escalera, ciento diez; y la cocina, dieciocho metros a siete"
        sig_precio = bool(nx and nx.t == "p" and (nx.v < 100 or un == "ud"))
        if un != "ud" and e.v >= 20 and not any(x.t in ("q", "p", "c") for x in self.evs.values()) and any(x.t in "bmt" and x.v >= 100 or x.t in "mt" for x in self.evs.values()):
            return como("t")  # "el salón, que son doscientos ochenta; el techo del baño, noventa": está diciendo importes
        if un == "ud":
            return como("q", "ud") if (sig_precio or e.v <= 12) and e.v == int(e.v) else como("t")
        ant = self.lin[-1] if self.lin else None
        if un is None and ant and ant.q is not None and ant.u in ("m2", "metros") and not ant.precio and nx and e.v < 400:
            return como("q", "metros")  # "la planta baja sesenta y dos metros, la primera cincuenta y ocho..."
        if un in ("global", "h") or un is None and not sig_precio:
            return como("t")
        if sig_precio or e.v < 100 or un in ("m2", "ml") and self.luego_por_metro(k):
            return como("q", "metros")
        metros = any(x.t == "q" and x.u in ("m2", "metros") for x in self.evs.values())
        return como("q" if metros and not any(x.t in ("p", "t", "m") for x in self.evs.values()) else "t", "metros")

    def importe(self, e: Ev) -> Ev:
        """"N euros" sin «a» ni «por»: ¿el metro o en total?"""
        L = self.L
        if L.precio or not (L.w or L.q is not None):
            return Ev("t", e.v, e.i)
        if L.q is None:
            return Ev("p" if e.v <= 15 and self.unidad(L) in ("m2", "ml") else "t", e.v, e.i)
        corriente = any((p := _clase(w)) and p["unidad"] == "ud" for w in self.txt(L).split())  # puertas, ventanas...: nadie las pinta por 15 euros
        por_u = e.v <= {"m2": 30, "metros": 30, "ml": 30, "h": 60}.get(L.u, (26 if corriente else 9.9) * L.q if L.q > 1 else 0)
        return Ev("p" if por_u else "t", e.v, e.i)


# ---------------------------------------------------------------- nombre del trabajo


_CHARLA = set("""vi he ha has me te nos yo tu dicho soy somos era estuve fui sabes digas acuerdas otro dia ayer vez vino llamo llamado
hablado quedado va van vamos eso esto""".split())


def _sin_charla(T: list[Tok], w: list[int]) -> list[int]:
    """Lo que cuenta antes de llegar al trabajo no va en el papel ("ayer me llamó y quiere pintar el salón" -> "pintar el salón")."""
    for n, i in enumerate(w):
        t = T[i].n
        if _VERBO.match(t) and len(t) > 4 or _es_oficio(t) or t in _contables():
            while n and (T[w[n - 1]].n in _ARTIC or T[w[n - 1]].k == "n"):
                n -= 1
            if n and any(T[x].n in _CHARLA for x in w[:n]):
                return w[n + (T[w[n]].n in ("el", "la", "los", "las", "de", "del") and n + 1 < len(w)):]
            break
    return w


_ARTIC = {"el", "la", "los", "las", "un", "una", "els", "les", "l"}


# cómo se presenta un trabajo al contarlo, que no es el trabajo ("empezamos con el salón", "el trabajo consiste en pintar...")
_PRESENTA = re.compile(
    r"^(?:(?:y|que|pues|a) )*(?:(?:yo |se |le |les |li |te |me |nos |lo )*(?:empezamos|empiezo|empezando|comienzo|comenzamos|comencem|sigo|seguimos|seguim|continuamos|"
    r"acabo|acabamos|acabem|terminamos|vamos|voy|anem) (?:con|por|per|amb|a por)|(?:que )?(?:sepas|sabes|digo|dic|explico|recuerda|acuerdate)(?: que)?|"
    r"(?:(?:el|la|este|esta|l) )?(?:trabajo|treball|presupuesto|obra|encargo|faena|feina)?(?: \w+)? ?(?:consiste|consistix|consisteix|se trata|es tracta|trata)(?: en| de| d)?|"
    r"(?:(?:el|la|este|esta) )?(?:trabajo|presupuesto|obra|encargo|faena)?(?:que )?(?:lleva|quita(?= [a-z]+(?:ar|er|ir)\b)|incluye|inclou|seria|es para|es per)(?: (?:lo siguiente|tres|dos|varias) ?\w*)?|"
    r"(?:le |les |li |te |nos )*(?:ponemos|pongo|hago|hacemos|cobro|dejo|metemos|meto|posem|contamos|cuento|calculamos|apuntamos|cobramos)|(?:(?:esto|eso|aixo) )?(?:es|son) (?:un|una) \w+|"
    r"(?:hacer|hacemos|hago|fer)(?:le|les|li)?(?= (?:el|la|los|las|l|els|les) )|(?:me |nos )?(?:falta|faltan|queda|quedan|toca|tocan))(?= |$)")
_REMATA = re.compile(r"(?: que)? (?:(?:me|nos|le|les|se|m|ens) )*(?:(?:ha|han|va) (?:costado|costat|salido|sortit|costar|sumado|gastado)|costo|costaron|cuesta|cuestan|gaste|queda|quedan|"
                     r"(?:es|son) (?:tambien|igual)|sube|suben|asciende)(?: a| por| en)?$")
_OFICIO = ("pint lij barniz lac alis quit rasc rasp sell tap limpi repar arregl coloc mont cambi empapel estuc esmalt imprim proteg emplastec mas fij desmont sane san dej "
           "retoc repas cubr aplic saneo").split()
_NOMBRES_O = {"arreglo", "cambio", "sello", "repaso", "retoco", "laca", "lacas", "monte", "tapa", "tapas", "lija", "lijas", "coloca", "cobre", "pinta", "pintas", "masa", "masas",
              "sana", "sano", "sanos", "sanas", "deja", "aplique", "apliques", "quite", "fijo", "fija", "fijas", "fijos", "barniz"}  # también son nombres de cosas
_CONJ = {st + d: st[:-1] + "zar" if st == "barnic" else st + ("er" if st == "proteg" else "ir" if st in ("imprim", "cubr") else "ar")
         for st in [*_OFICIO, "barnic"] for d in ("o", "e", "a", "amos", "emos", "an", "en", "aremos", "are", "ara")}
_CONJ |= {"protejo": "proteger", "doy": "dar", "damos": "dar", "demos": "dar", "rasquemos": "rascar", "rasque": "rascar", "saque": "sacar", "saco": "sacar", "retoque": "retocar",
          "aplique": "aplicar", "puse": "poner", "pongo": "poner", "ponemos": "poner", "pusimos": "poner", "meti": "meter", "puso": "poner", "tapo": "tapar", "coloque": "colocar"}


def _infinitivo(out: str) -> str:
    """"lo rasco, lo sello y lo pinto" -> "rascar, sellar y pintar"."""
    def una(m):
        pron, v, sig = m.group(1) or "", fold(m.group(2)), fold(m.group(3) or "")
        inf = _CONJ.get(v)
        antes = fold(m.string[: m.start()]).split()
        if not inf or v in ("limpia", "limpio", "limpie", "esmalte", "esmaltes", "empapele") and not pron.strip() and sig not in ("el", "la", "los", "las") or antes and antes[-1].strip(",") in _ARTIC | {"de", "del", "con", "sin", "en", "por", "para"} and not pron.strip():
            return m.group(0)
        if not pron.strip() and v in _NOMBRES_O and sig not in ("el", "la", "los", "las") and not (v == "cambio" and sig.endswith("s")):
            return m.group(0)
        if fold(pron).split()[-1:] in (["la"], ["las"], ["los"]) and v in _NOMBRES_O:
            return m.group(0)  # "la tapa", "las lijas"
        return inf + m.group(4)
    out = re.sub(r"(?i)(?<=\w )(?:lo|la|los|las|ho|le|les|li) (?=[^\W\d_]{2,}(?:ar|er|ir)\b)", "", out)
    return re.sub(r"(?<![^\W_])((?:(?:se|te|le|les|li|lo|la|los|las|ho) )*)([^\W\d_]{3,})(?=(?:\W+([^\W\d_]+))?)()", una, out, flags=re.I)


_NO_TRABAJO = re.compile(r"(?:sab|hac|factur|cobr|dec|ve|ped|pon|llam|coment|pregunt|quer|ten|s|est|i|pas|qued|habl|cont|explic|dej|mand|envi|po[dt]|ser|entend|trabaj)(?:ar|er|ir)(?:lo|la|los|las|le|les|se|me)?$")
# palabras de contar cosas, no de nombrar trabajos: si van delante del trabajo sobran, y si un trozo solo tiene de estas, sobra entero
_CUENTO = _CHARLA - {"dia", "otro", "vez"} | set("""hice hizo hicimos hecho hacia escrito escribio llamado pedido quiere quieren queria querian saber cuanto cuesta cuestan pido pide tema asunto caso cosa
semana pasada mes proxima esta estan estaba muy mal fatal regular lio echado cuentas porque pues asi tenia tienen tuvo hubo habia dijo dice dicen dicho comento comentado
esas esos ese esa aquel aquella normales normal claro digo mirado mirando visto viendo se le les nos os yo nosotros hoy manana ayer anoche lunes martes miercoles jueves viernes sabado
domingo enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre verano invierno llama toca tocaba necesita necesitan pienso creo supongo parece gusta conozco amigo amiga chico chica chaval chavala chaval aixo volia voldria urgente prisa favor facil dificil complicado sencillo tranquilo""".split())
_CORTA = set("he hemos has han hem dit dicho pido porque saber creo supongo yo tu dijo digo".split())  # desde aquí ya no habla del trabajo


def _sin_comentarios(T: list[Tok], trozos: list[list[int]]) -> list[list[int]]:
    """De lo que dijo, lo que es trabajo: "está muy mal", "el comedor la semana pasada", "me ha escrito y quiere saber..." no va en el papel."""
    def nucleo(t):
        for n, i in enumerate(t):
            x = T[i].n
            if _VERBO.match(x) and len(x) > 4 and not _NO_TRABAJO.match(x) or x in _CONJ and x not in _NOMBRES_O or _es_oficio(x) or x in _contables() or re.fullmatch(_BULTO, x) or \
                    re.fullmatch(rf"(?:{'|'.join(_OFICIO)}|barniz)ad[oa]s?", x):
                return n
        return None
    ns = [nucleo(t) for t in trozos]
    if all(n is None for n in ns) and len(trozos) == 1:
        return trozos
    out = []
    for k, (t, n) in enumerate(zip(trozos, ns)):
        pal = [T[i].n for i in t]
        if not k and len(t) == 1 and pal[0] in ("piso", "casa", "vivienda", "chalet", "trabajo", "obra", "encargo") and len(trozos) > 1 and _VERBO.match(T[trozos[1][0]].n):
            continue  # "el piso de Remedios: tapar agujeros..."
        if n is None:
            otros = any(x is not None for y, x in enumerate(ns) if y != k)
            if len(t) > 2 and pal[0] == "que" and pal[1] in ("son", "es", "tiene", "tienen") and T[t[2]].k == "n":
                out.append(t[2:])  # "la escalera, que son cinco plantas"
                continue
            if otros and pal[0] in ("cuando", "quan", "si", "mientras", "hasta", "aunque") or otros and (any(x in _CUENTO for x in pal) or pal[0] in ("que", "porque", "perque", "ya") or set(pal) <= (_ORG - {"chalet", "xalet"}) | _PARTIC | {"al"}) and len(trozos) > 1:
                continue
            out.append(t)
            continue
        if re.match(r"(?:(?:se|le|me|les) )*(?:ha|han) (?:caido|roto|salido|levantado|desprendido|abierto|soltado|manchado|caigut|trencat)\b", " ".join(pal)) and sum(x is not None for x in ns) > 1:
            continue  # "se le ha caído un trozo de techo, le pongo escayola..."
        if k and pal[0] == "que" and set(pal[1:]) & {"se", "le", "me", "esta", "estan", "ha", "tiene"} and not _VERBO.match(pal[n]):
            continue  # "el techo, que se le cae la pintura, ..."
        a = n
        while a and (T[t[a - 1]].n in _ARTIC or T[t[a - 1]].k == "n"):
            a -= 1
        if a and set(pal[:a]) & _CUENTO:
            t = t[a:] if len(t) > a else t
            n -= a
        c = next((x for x in range(n + 1, len(t)) if T[t[x]].n in _CORTA), None)
        if c:
            while c > n + 1 and T[t[c - 1]].n in _PRON | {"y", "la", "que"}:
                c -= 1
            t = t[:c]
        out.append(t)
    return out or trozos


_DONDE = {"fuera", "fora", "dentro", "dins", "delante", "davant", "detras", "darrere", "arriba", "dalt", "abajo", "baix"}  # "por fuera, 230 metros"


def _despeja(f: Frase, w: list[int]) -> list[int]:
    """Quita del nombre cómo lo presenta y los comentarios entre comas ("el techo, que se le cae la pintura, ...")."""
    T = f.toks
    coma = lambda x, y: any(t.k == "p" or t.u == "x" for t in T[x + 1: y])  # noqa: E731
    for _ in range(4):
        s = " ".join(T[i].n for i in w)
        m = _PRESENTA.match(s)
        if not m or not m.group(0).strip():
            break
        n = len(m.group(0).split())
        if n >= len(w):
            break
        w = w[n:]
        while len(w) > 1 and T[w[0]].n in _CABEZA and T[w[1]].n not in _DONDE:
            w = w[1:]
    s = " ".join(T[i].n for i in w)
    if (m := _REMATA.search(s)) and m.start():
        w = w[: len(s[: m.start()].split())]
    if len(w) > 2 and w[0] > 1 and [T[x].n for x in range(w[0] - 2, w[0])] in (["es", "una"], ["es", "un"]) and coma(w[0], w[1]):
        w = w[1:]  # "esto es una nave de Metalúrgicas Soto, hay que..."
    trozos: list[list[int]] = []
    for i in w:
        if not trozos or coma(trozos[-1][-1], i):
            trozos.append([])
        trozos[-1].append(i)
    w = [i for t in _sin_comentarios(T, trozos) for i in t]
    w = [i for n, i in enumerate(w) if not (0 < n < len(w) - 1 and T[i].n == "de" and (_VERBO.match(T[w[n - 1]].n) or T[w[n - 1]].n in _CONJ) and any(t.u == "e" for t in T[w[n - 1] + 1: i]))]
    out = []  # "sanear noventa metros de fachada" -> "sanear fachada"
    while len(w) > 1 and T[w[0]].n in _CABEZA and T[w[0]].n not in ("todo", "toda", "total") and T[w[0]].k == "w" and not (T[w[0]].n in ("por", "per") and T[w[1]].n in _DONDE):
        w = w[1:]
    for n, i in enumerate(w):  # "el resto del local es (solo) pintar"
        sig = [T[x].n for x in w[n + 1: n + 3]]
        if n and T[i].n in ("es", "son", "seria") and sig and (_VERBO.match(sig[0]) or sig[0] in ("solo", "solamente", "nomes") and _VERBO.match(sig[-1])):
            continue
        out.append(i)
    return out


def _concepto(f: Frase, L: Linea) -> str:
    T, w = f.toks, list(L.w)
    if L.rango:
        a, b = (_despeja(f, w) or w)[0], w[-1]
        if T[min(b + 1, len(T) - 1)].n == "de" and b + 2 < len(T) and T[b + 2].u == "e" and T[b + 2].k == "n":
            b += 1  # "un piso de setenta metros"
        while b + 1 < len(T) and T[b + 1].u == "e" and (T[b + 1].k == "n" or T[b + 1].n in ("metros", "m2", "ml")):
            b += 1
        out = f.text[T[a].a: T[b].b]
        return out[:1].upper() + out[1:]
    while w and T[w[0]].n in _CABEZA and not (T[w[0]].n in ("todo", "toda") and len(w) > 2 and T[w[1]].n in ("el", "la", "l")) and not (
            T[w[0]].n in ("por", "per") and len(w) > 1 and T[w[1]].n in _DONDE):
        w.pop(0)  # "todo el piso" se queda
    while w and not L.cola and T[w[-1]].n in _COLA:
        w.pop()
    if len(w) > 2 and T[w[-2]].n == "de" and T[w[-1]].n in ("pared", "paredes") and T[w[-2] - 1].u == "e" and not L.rango and nlu._estancias(" ".join(T[x].n for x in w[:-2])):
        w = [*w[:-2], *([w[-1]] if any(t.n in ("techo", "techos") and not t.u for t in T[w[-1]:]) else [])]  # con techos aparte, conviene que lo diga
    w = _despeja(f, _sin_charla(T, w))
    if not w:
        return L.cola[:1].upper() + L.cola[1:]
    out = f.text[T[w[0]].a: T[w[0]].b]
    for p, i in zip(w, w[1:]):
        if (T[p].a, T[p].b) == (T[i].a, T[i].b):
            continue
        medio = T[p + 1: i]
        if all(t.k == "p" and not t.u for t in medio):
            out += f.text[T[p].b: T[i].b]
        else:
            coma = any(t.k == "p" or t.u == "x" or t.n in ("es", "son") and not t.u for t in medio) and not any(t.u == "c" for t in medio)
            out += (", " if coma and T[i].n != "y" else " ") + f.text[T[i].a: T[i].b]
    out = re.sub(r"\s+", " ", out)
    out = re.sub(r"^([^\W\d_]+(?:ar|er|ir|re))[- ]?(?:les?|li)\b,?(?= )", r"\1", out)  # "pintarle el salón" -> "pintar el salón"
    out = re.sub(r"^([^\W\d_]{3,}(?:ar|er|ir))(?:l[oa]s?|-(?:l[oa]s?|ho))(?= (?:en|de|con|amb|a) )", r"\1", out)  # "pintarlo en blanco roto"
    out = re.sub(r"\s*[.;]\s*(?=\w)", ", ", out)
    out = re.sub(r"(?:\s*,)+", ",", out).strip(" ,;:.-")
    out = _infinitivo(out)
    if L.cola:
        out += (" " if re.match(r"d(?:e\b|['’])", L.cola, re.I) else ", ") + L.cola
    return (out[:1].upper() + out[1:]) if out else ""


_PREVIO = {"gotele", "alisado", "papel", "temple", "estucado", "humedad", "antimanchas"}  # luego se pinta la misma pared
_CAPAS = {"gotele", "papel", "temple", "pintura", "estucado", "humedad", "humedades", "grietas", "azulejos", "manchas", "humitat", "paper", "pintures", "rajoles", "taques", "clavills"}  # lo que se quita, no lo que se pinta
_ORDEN = re.compile(r"(?:modific|cambi|corr[ei]g|edit|rectific|anad|agreg|borr|elimin|ver|mir|hac|envi|mand|duplic|cobr)")
_SOLO_VERBO = re.compile(r"([^\W\d_]+?(?:ar|er|ir|re))(?:[-' ]?(?:lo|la|los|las|ho|les|li|el))?", re.I)


_LETRA = {"be": "B", "ce": "C", "de": "D", "efe": "F", "ge": "G", "hache": "H", "jota": "J", "ene": "N", "pe": "P", "cu": "Q", "ese": "S", "uve": "V"}
_NIF = re.compile(r"(?:\b|(?<=nif)|(?<=cif)|(?<=dni))(\d{2}[\s.]?\d{3}[\s.]?\d{3}[\s-]?[a-z]|[xyz][\s.-]?(?:\d[\s.-]?){7}[a-z]|"
                  r"[abcdefghjnpqrsuvw][\s.-]{0,2}(?:\d[\s.-]?){7}[0-9a-j])\b", re.I)


_SUPERFICIE = r"(?:pared|paredes|techos?|suelos?|fachadas?)"


def _tarifas(f: Frase) -> dict[str, float]:
    """"cobro siete el metro en paredes y ocho en techos; hay ochenta de paredes..." -> precios que valen para lo que diga después."""
    uno = rf"(?:a )?{_NN}(?: euros)?(?: el metros?)? (?:en|para|por) (?:las? |los? |el )?{_SUPERFICIE}"
    otro = rf"(?:las? |los? |el )?{_SUPERFICIE} a {_NN}(?: euros)?(?: el metros?)?"
    out: dict[str, float] = {}

    def lee(m, at, s):
        if not re.search(r"\b(?:metros|m2|\d+ de)\b", s[m.end():]):
            return False
        for x in re.finditer(rf"({_NN})(?: euros)?(?: el metros?)? (?:en|para|por) (?:las? |los? |el )?({_SUPERFICIE})|({_SUPERFICIE}) a ({_NN})", m.group(0)):
            out[re.sub(r"es$|s$", "", x.group(2) or x.group(3))] = float(x.group(1) or x.group(4))
        return True
    f.marca(rf"(?:\b(?:cobro|cobramos|yo|le|les|pongo|el metro|precio|precios|son|a) )*\b{uno}(?: ,| y| , y) {uno}(?= [.,;:]|$)", "x", lee, 1)
    f.marca(rf"^(?:(?:cobro|cobramos|yo|le|les|pongo) )*{otro}(?: ,| y| , y) {otro}(?= [.;:])", "x", lee, 1)
    return out


def _telefono(text: str) -> tuple[str, str | None]:
    """"teléfono seiscientos doce, treinta y cuatro, cincuenta y seis, setenta y ocho": se dicta por grupos."""
    m = re.search(r"(?i)\b(?:tel[eéè]fono?|m[oóò][vb]il|tel|tfno|tlf)\b[\s,:.]*(?:(?:es|és|el)\s+(?:el\s+)?)*", text)
    if not m or nlu._TEL_RX.search(text):
        return text, None
    cif, fin = "", 0
    for t in _numeros(_canon(text[m.end():]), text[m.end():]):
        if (t.k == "n" or t.n in ("un", "uno", "cero", "zero")) and len(cif) < 9:
            crudo = text[m.end():][t.a: t.b]  # "doce treinta" llega junto como 12,30
            cif += crudo if crudo.isdigit() else "0" if t.n in ("cero", "zero") else "1" if t.k == "w" else re.sub(r"\D", "", f"{t.v:.2f}" if t.v != int(t.v) else str(int(t.v)))
            fin = t.b
        elif t.k != "p" and t.n not in ("y", "el", "es"):
            break
    if len(cif) != 9 or cif[0] not in "6789":
        return text, None
    fin += m.end()
    return text[: m.start()] + "," + " " * (fin - m.start() - 1) + text[fin:], cif


def _nif_dictado(text: str) -> tuple[str, str | None]:
    """"CIF be, dos, tres, cuatro, ... nueve" o "NIF doce, treinta y cuatro, ..., zeta": cifra a cifra o por grupos."""
    m = re.search(r"(?i)\b(?:cif|nif|dni|nie)\b[\s,:.]*(?:(?:es|és|el)\s+(?:el\s+)?)*", text)
    if not m or _NIF.search(text):
        return text, None
    ini, cif, fin, cola = "", "", 0, ""
    resto = text[m.end():]
    for t in _numeros(_canon(resto), resto):
        letra = _LETRA.get(t.n) or (t.n.upper() if len(t.n) == 1 and t.n.isalpha() and t.n != "y" else None)
        if t.k == "n" or t.n in ("un", "uno", "cero", "zero"):
            crudo = resto[t.a: t.b]
            cif += crudo if crudo.isdigit() else "0" if t.n in ("cero", "zero") else "1" if t.k == "w" else re.sub(r"\D", "", f"{t.v:.2f}" if t.v != int(t.v) else str(int(t.v)))
            fin = t.b
            if len(cif) >= 8 and ini:
                break
        elif letra and not cif and not ini:
            ini = letra
        elif letra and len(cif) == 8:
            cola, fin = letra, t.b
            break
        elif t.k != "p" and t.n not in ("y", "guion"):
            break
    if len(cif) != 8 or bool(ini) == bool(cola):
        return text, None
    fin += m.end()
    return text[: m.start()] + "," + " " * (fin - m.start() - 1) + text[fin:], ini + cif + cola


_ISP = re.compile(r"(?i)(?:\b(?:con|y|es|va|amb|lleva|aplica)\s+)*\b(?:la\s+)?inversi[oó]n?\s+del?\s+(?:sujeto|subjecte)\s+(?:pasivo|passiu)")


def parse(text: str) -> dict:
    text = nlu.escrito(text)
    text, tel = _telefono(text)
    text, nif = _nif_dictado(text)
    text, isp = _ISP.subn(lambda m: "," + " " * (len(m.group(0)) - 1), text)
    cli: dict[str, str | None] = {"nombre": None, "direccion": None, "nif": None, "telefono": None}
    text = re.sub(r"(?i)\b(cif|nif)[\s,:]*(?:es )?(?:el )?(be|ce|de|efe|ge|hache|jota|ene|pe|cu|ese|uve)[\s,]+(?=\d[\d\s.]{7,})",
                  lambda m: f"{m.group(1)} {_LETRA[m.group(2).lower()]}", text)
    cli["nif"] = nif
    if m := _NIF.search(text):
        cli["nif"] = re.sub(r"[\s.-]", "", m.group(1)).upper()
    if m := nlu._TEL_RX.search(text):
        cli["telefono"] = re.sub(r"\D", "", m.group("tel"))[-9:]
    cli["telefono"] = cli["telefono"] or tel
    limpio = text
    for rx in (nlu._TEL_RX, re.compile(rf"(?:\b(?:con )?(?:el |su )?(?:nif|cif|dni)\W*(?:es |és )?(?:el )?)?{_NIF.pattern}", re.I), nlu._NIF_RX):  # identifican al cliente, no son metros (misma longitud: no mueve nada)
        limpio = rx.sub(lambda x: "," + " " * (len(x.group(0)) - 1), limpio)
    f = Frase(limpio)
    for t in f.toks:
        if t.k == "n" and t.v >= 1e6:  # un CIF o una cuenta mal oídos: nunca es dinero
            t.k, t.n, t.u = "p", ",", ""
    text = f.text if len(f.text) == len(text) and f.minus else text
    fecha = _fecha(f)
    iva, incluido = _iva(f)
    iva = 0.0 if isp else iva
    dto, ant = _condicion(f, nlu._DTO), _condicion(f, nlu._ANT)
    # un CIF o un teléfono mal oídos ("CIF B-11 Boat D-344") no son trabajos ni dinero: fuera hasta la siguiente pausa
    f.marca(r"\b(?:(?:con|y|su|el|la|es) )*(?:cif|nif|dni|nic|sif|nie|telefono|movil|tel)[a-z]*\b(?: (?!(?:metros|m2|euros|ml)\b)[^\s.,;:¦§\u2424]+){1,10}(?= [.,;:]|$)", "x",
            lambda m, at, s: bool(re.search(r"\d", m.group(0))))
    f.marca(r"\b(?:con )?(?:el )?(?:cif|nif|dni)[a-z]*(?: [a-z]+){0,2} \d{4,}(?: [a-z](?: \d+)?)?\b(?! (?:euros|metros))", "x")
    cli["direccion"] = _direccion(f)
    cli["nombre"] = _cliente(f)
    _numeradas(f)
    _contando(f)
    _pausas(f)
    _corrige(f)
    _limpia(f)
    _niega(f)
    sueltos: list[str] = []  # un porcentaje suelto nunca son euros
    f.marca(rf"(?:\b(?:un|el|del|de|al) )*\b{N} %", "x", lambda m, at, s: sueltos.append(f"{float(m.group(1)):g} %".replace(".", ",")) or True)
    tarifa = _tarifas(f)
    g = Agrupa(f, _eventos(f))
    lineas = g.corre()
    for L in lineas:
        if L.q is not None and L.u in ("m2", "metros") and not L.precio:
            t = re.sub(r"es$|s$", "", next((x for x in g.txt(L).split() if re.fullmatch(_SUPERFICIE, x)), "pared" if tarifa and L.w else ""))
            L.p = tarifa.get(t)
    partidas = _partidas(f, g, lineas)
    return {"cliente": cli, "partidas": partidas, "_dudas": _dudas(f, partidas, [iva, (dto or {}).get("valor"), (ant or {}).get("valor")], [*sueltos, *(nlu.money(x) for x in g.sin_nombre)], bool(dto), bool(ant)), "iva": iva, "descuento": dto if dto and dto["tipo"] != "no" else None,
            "anticipo": ant if ant and ant["tipo"] != "no" else None, "fecha": fecha,
            "notas": "Operación con inversión del sujeto pasivo (art. 84.Uno.2.º f) de la Ley 37/1992 del IVA)." if isp else None,
            "_iva_incluido": incluido, "_texto": text, "_motor": "reglas"}


def _dudas(f: Frase, partidas: list[dict], otros: list, sueltos: list[str], dto: bool, ant: bool) -> list[str]:
    """Lo que dijo con euros o metros y no ha ido a parar a ninguna línea, y los precios imposibles: que lo mire él antes de enviarlo."""
    T = f.toks
    usados = {float(x) for x in otros if x is not None}
    for p in partidas:
        q, pu, tot = p["cantidad"], p["precio_unitario"], p["total"]
        usados |= {float(x) for x in (q, pu, tot, (q or 0) * (pu or 0)) if x}
        usados |= {_cifra(x) for x in re.findall(r"\d+(?:[.,]\d+)?", p["concepto"])}
    usados.add(round(sum(p["total"] if p["total"] is not None else (p["cantidad"] or 0) * (p["precio_unitario"] or 0) for p in partidas), 2))
    qs = [float(p["cantidad"]) for p in partidas if p["cantidad"] and p["unidad"] in ("m2", "ml")]
    usados |= {round(sum(qs), 2), round(sum(set(qs)), 2)}
    dichos, nombres = {t.v for t in T if t.k == "n"}, fold(" | ".join(p["concepto"] for p in partidas))
    out = list(dict.fromkeys(sueltos))
    for p in partidas:
        if re.search(r"\beuros?\b|\b(?:por|la|el) (\w{3,})$", c := fold(p["concepto"])) and (m := re.search(r"\beuros?\b|\bpor (\w{3,})$", c)) and (
                not m.group(1) or re.search(rf"\b{re.escape(m.group(1))}e?s\b", c)):
            out.append(p["concepto"])  # "cinco vigas, por viga"
    libres = " ".join(t.n for t in T if t.k == "w" and t.u != "x")
    for hecho, rx in ((dto, r"\b(?:descuento|descompte|rebaja|rebaixa)\b"), (ant, r"\b(?:mitad|meitat|mitat|anticipo|bestreta|paga i senyal|por adelantado|per avancat|para empezar)\b")):
        if not hecho and (m := re.search(rx, libres)) and not re.search(r"\b(?:sin|sense|ningun|no) (?:\w+ ){0,3}" + rx[2:], libres):
            out.append(m.group(0))
    for i, t in enumerate(T[:-1]):
        sig = T[i + 1].n
        if t.k != "n" or t.u in ("c", "f", "x") or sig not in ("euros", "metros", "m2", "ml") or any(abs(t.v - x) < 0.006 for x in usados):
            continue
        if any(abs(z - x) < 0.006 for y in dichos | {2.0, 3.0, 4.0} for z in (t.v * y, t.v + y) for x in usados):
            continue  # "cuatro por tres metros", "doce metros cada una", "doce metros y ocho metros"
        crudo = re.sub(r"\s+", " ", f.text[t.a: T[i + 1].b]).strip()
        luego = [x.n for x in T[i + 2: i + 7]]
        if fold(crudo) in nombres or set(luego[:4]) & {"no", "perdona", "perdon", "digo", "miento", "bueno", "dic"} or luego[:1] == ["de"] and set(luego[1:2]) & {"altura", "alto", "ancho", "alt", "largo", "alcada"}:
            continue  # se queda en el nombre ("un piso de 70 metros"), lo ha corregido, o es una altura
        out += [crudo] if crudo not in out else []
    for p in partidas:
        pu = p["precio_unitario"]
        if pu and (p["unidad"] in ("m2", "ml") and not 1 <= pu <= (90 if p["unidad"] == "m2" else 250) or p["unidad"] == "ud" and pu < 2) or p["unidad"] == "pa" and (p["total"] or 99) < 5:
            out.append(f"{p['concepto']} a {nlu.money(pu or p['total'])}")
    return out[:3]


def _separa_trabajos(f: Frase, L: Linea) -> list[Linea]:
    """Sin medida ni precio, cada trabajo distinto es una línea: "pintar el salón y lacar las puertas"."""
    out, ini, act = [], 0, Linea()
    texto = lambda ws: " ".join(f.toks[x].n for x in ws)  # noqa: E731
    for c in [*(c for c in L.corte if c < len(L.w)), len(L.w)]:
        tr, ini = L.w[ini:c], c
        p, q = _clase(texto(tr)), _clase(texto(act.w)) if act.w else None
        if p and q and p["id"] != q["id"] and q["id"] not in p.get("incluida_en", []) and p["id"] not in q.get("incluida_en", []):
            out.append(act)
            act = Linea()
        act.w += tr
    return [*out, act]


def _suma_metros(g: Agrupa, ls: list[Linea]):
    """"...En total el salón son 41 metros": repasa lo que ya ha dicho, no es otro trabajo."""
    con = [x for x in ls if x.ev]
    L = con[-1] if len(con) > 2 else None
    if L and L.q is not None and not L.precio and L.u in ("m2", "metros") and all(x.precio for x in con[:-1]):
        qs = [x.q for x in con[:-1] if x.q and x.u in ("m2", "metros")]
        if len(qs) > 1 and any(abs(z - L.q) < 0.01 for z in (sum(qs), sum(set(qs)))):
            ls.remove(L)


def _precio_luego(g: Agrupa, ls: list[Linea]):
    """"Son 44 metros de salón y 11 de aseo, el salón a 6 y el aseo a 9": primero las medidas y luego los precios de lo mismo."""
    pal = lambda L: {x for x in g.txt(L).split() if x not in _COLA | _ARTIC | {"y"}}  # noqa: E731
    for L in [x for x in ls if x.p is not None and x.q is None and x.tot is None and x.w]:
        antes = [x for x in ls[: ls.index(L)] if x.q is not None and not x.precio and pal(x) and pal(x) == pal(L)]
        if len(antes) == 1:
            antes[0].p = L.p
            ls.remove(L)


def _junta(g: Agrupa, ls: list[Linea]):
    """Lo mismo dicho en dos veces: "las puertas de la cocina... tres puertas a 30", "90 de pared y 75 de techo, a 5 las paredes"."""
    for i in range(len(ls) - 1, 0, -1):
        L, s = ls[i], g.txt(ls[i])
        c = (_clase(s) or {}).get("id")
        if not c:
            continue
        for x in reversed(ls[:i]):
            cx = (_clase(g.txt(x)) or {}).get("id")
            if x.precio or cx != c and not (cx is None and c == "paredes" and L.q is None):
                continue
            if L.q is None and L.p is not None and x.q is not None and set(nlu._estancias(s)) <= set(nlu._estancias(g.txt(x))):
                x.p = L.p
                del ls[i]
                break
            if L.q is not None and x.q is None and L.u == "ud" and not nlu._estancias(s):
                x.q, x.u, x.p, x.tot = L.q, L.u, L.p, L.tot
                del ls[i]
                break


def _sin_anuncio(g: Agrupa, ls: list[Linea]):
    """"quiere el salón y el pasillo: el salón son 35 metros y el pasillo doce": lo primero anuncia, no es otro trabajo ni va en el nombre."""
    est = lambda ws: set(nlu._estancias(g.txt(Linea(w=ws))))  # noqa: E731
    for L in list(ls):
        n = ls.index(L) + 1
        partes, suma = [], 0.0
        while n < len(ls) and ls[n].u == "ud" and ls[n].q and not any(w in _contables() for w in g.txt(ls[n]).split()) and suma < (L.q or 0):
            partes, suma, n = [*partes, ls[n]], suma + ls[n].q, n + 1
        n = ls.index(L) + 1
        pasos = []  # "la fachada, 49 metros: limpiar a dos euros, fijador a tres y dos manos de pintura a nueve"
        while n < len(ls) and ls[n].p is not None and ls[n].q is None and ls[n].p <= 40 and ls[n].w and not est(ls[n].w) and g.unidad(ls[n]) not in ("ud", "ml") and not re.search(_SUPERFICIE, g.txt(ls[n])):
            pasos, n = [*pasos, ls[n]], n + 1
        if L.q is not None and L.u in ("m2", "metros") and not L.precio and L.w and len(pasos) > 1:
            for x in pasos:
                x.q, x.u = L.q, L.u
            pasos[0].pre = _concepto(g.f, L) + ","
            ls.remove(L)
            continue
        if L.u == "ud" and not L.precio and L.w and len(partes) > 1 and suma == L.q:
            for x in partes:
                x.pre = _concepto(g.f, L)
            ls.remove(L)
    for L in list(ls):
        otras = set().union(*(est(x.w) for x in ls if x is not L and x.ev)) if len(ls) > 1 else set()
        if not L.ev and re.match(r"(?:es |tiene |era )?(?:un|una) (?:piso|casa|chalet|local|nave|adosado|duplex|bajo|estudio|finca|vivienda|apartamento|pis|xalet)\b", g.txt(L)) and not any(
                _VERBO.match(x) for x in g.txt(L).split()):
            ls.remove(L)  # "es un piso de los antiguos, techos altos": lo describe
            continue
        if not L.ev:
            e, c = est(L.w), _clase(g.txt(L))
            bastas = [x for x in ls if x is not L and x.q is not None and re.fullmatch(r"(?:(?:de|la|el|las|los|y) )*(?:pared|paredes|techos?|parets?|sostres?)", g.txt(x))]
            if len(e) > 1 and e <= otras and (not c or c.get("generica")) or L is ls[0] and (len(bastas) > 1 or re.search(r"\btod[oa]\b", g.txt(L)) and len(otras) > 1) and (not c or c.get("generica")) and not L.igual:
                ls.remove(L)
            continue
        c = max((c for c in L.corte if 0 < c < len(L.w)), default=0)
        if c and re.search(r"\b\d+ [a-z]+s\b", g.txt(Linea(w=L.w[:c]))) and re.fullmatch(r"(?:y )?(?:la|el|una|uno) ?(?:primer[ao]?|segund[ao]|delanter[ao]|traser[ao]|davanter[ao]|izquierd[ao]|derech[ao]|principal|buen[ao]|grande|pequen[ao]|de [a-z]+)?", g.txt(Linea(w=L.w[c:]))):
            L.w, L.corte = L.w[c:], []  # "tres habitaciones: la primera catorce metros, la segunda..."
            continue
        for c in reversed([c for c in L.corte if 0 < c < len(L.w)]):
            antes, fin = est(L.w[:c]), est(L.w[c:])
            if fin and len(antes) > 1 and fin <= antes and antes <= fin | otras:
                L.w, L.corte = L.w[c:], [x - c for x in L.corte if x > c]
                break


def _de_donde(base: str) -> str:
    """"llevar el gotelé de la saleta" -> "la saleta"."""
    m = re.search(r"\b(?:de (la|les|las|los)|(dels|del)) ([^\W\d_]{3,})$|\bde (l['’][^\W\d_]{3,})$", base, re.I)
    return "" if not m else m.group(4) or f"{m.group(1) or ('els' if m.group(2).lower() == 'dels' else 'el')} {m.group(3)}"


def _singular(s: str) -> str:
    for a, b in (("iones", "ión"), ("ions", "ió"), ("ores", "or"), ("ales", "al"), ("s", "")):
        if s.endswith(a):
            return s[: -len(a)] + b
    return s


def _partidas(f: Frase, g: Agrupa, lineas: list[Linea]) -> list[dict]:
    generica = next(p for p in nlu.vocab()["partidas"] if p.get("generica"))
    sueltas = [x for L in lineas for x in ([L] if L.ev or L.igual or not L.w else _separa_trabajos(f, L))]
    hay_ev = any(L.ev for L in sueltas)
    if hay_ev:
        _sin_anuncio(g, sueltas)
    _precio_luego(g, sueltas)
    _suma_metros(g, sueltas)
    _junta(g, sueltas)
    items: list[dict] = []
    prev: dict | None = None
    for L in sueltas:
        s = g.txt(L)
        p, est, con = _clase(s), nlu._estancias(s), _concepto(f, L)
        con = "Horas de trabajo" if fold(con) == "horas" else con
        if L.pre:
            con, p = f"{L.pre} {con[:1].lower()}{con[1:]}", p or _clase(fold(L.pre))
        if not L.ev and not L.igual:
            verbo = any(_VERBO.match(w) and not _ORDEN.match(w) for w in s.split())
            if not con or not p and (hay_ev or not (est or verbo)) or hay_ev and re.match(r"(?:y )?(?:es|tiene|hay|eso|que|era)\b", s):
                continue
            if hay_ev and re.search(rf"\b{_BULTO}\b.* inclu\w+$|\b(?:todo|material\w*|pintura) inclu\w+$|^(?:y |los |las |el |la )*\w+ (?:inclu\w+|inclos\w*)$", s):
                continue  # "pintura y mano de obra incluidas."
            if hay_ev and not (con and _SOLO_VERBO.fullmatch(con)) and re.fullmatch(r"(?:\w+ )?(?:pintura(?: plastica)?|plastica|pintar)(?: \w+)?", s):
                continue  # "pintura plástica" suelto aclara lo demás, no es otro trabajo
        if not con and L.q is not None and not L.precio and items:
            continue
        if items and re.fullmatch(r"(?:(?:la|el|l) ?)?(?:una|un|uno|otr[oa]|altr[ea]|altra)", fold(con)) and \
                (mo := re.match(r"(?:.*\b)?(?:dos|tres|dues|\d) ([^\W\d_]+s)\b", prev["concepto"], re.I) or re.match(r"([^\W\d_]+) 1$", prev["concepto"])):
            prev["concepto"] = _singular(mo.group(1)).capitalize() + " 1"  # "las dos habitaciones, una de doce y otra de catorce"
            con, est, p = _singular(mo.group(1)).capitalize() + " 2", [prev["estancia"] or ""], p or next((x for x in nlu.vocab()["partidas"] if x["id"] == prev["_clase"]), None)
        if L.igual and not L.precio and L.q is None and prev and prev["unidad"] == "pa" and prev["total"]:
            L.tot = prev["total"]  # "el cuarto de contadores ciento cuarenta y el de basuras lo mismo"
        q, un = L.q, L.u
        if un == "metros":
            un = "ml" if p and p["unidad"] == "ml" or _LINEAL.search(s) and (not p or p.get("generica")) else "m2"
        if L.tot is not None and q is None:
            un, q = "pa", 1.0
        elif un is None:
            un = g.unidad(L) or "m2"
            un = "ud" if un == "global" and L.p is not None else un
        m = _SOLO_VERBO.fullmatch(con) if any(_VERBO.match(w) for w in s.split()) else None  # "sostre" no es un verbo
        if m and not items and (pr := re.search(r"(lo|la|los|las)$", fold(con))) and (  # "el alicatado del baño no, solo pintarlo"
                x := next((f.toks[i] for i in range(L.w[0] - 1, -1, -1) if f.toks[i].n in _estancias()), None)):
            con = f"{m.group(1)} {dict(lo='el', la='la', los='los', las='las')[pr.group(1)]} {f.text[x.a: x.b]}"
            m = None
        medible = bool(prev and prev["unidad"] in ("m2", "ml") and prev["cantidad"] is not None)
        if m and prev and not medible and re.search(r"l[oa]s?$|-l", con) and (room := nlu._room_phrase(re.split(r"[,:]", prev["concepto"])[0])):
            con, est = f"{m.group(1)} {room}", est or [prev["estancia"] or ""]  # "limpiar la terraza, 50, y pintarla, 120"
        if m and medible:  # "llevar el gotelé del menjador, 25 metres, i pintar-lo a 6" -> "Pintar el menjador", 25 m2
            base = re.split(r"[,:]", prev["concepto"])[0]
            mo = re.match(r"[^\W\d_]+(?:ar|er|ir|re)(?:(?:,| y| i)+ [^\W\d_]+(?:ar|er|ir|re))*\s+((?:el|la|los|las|l['’]|els|les)\s*(\w+).*)", base, re.I)
            if room := mo.group(1) if mo and fold(mo.group(2)) not in _CAPAS and (_clase(fold(mo.group(2))) or re.fullmatch(r"(?:el|la|los|las|els|les|l['’])\s*\w+", mo.group(1), re.I)) else "" if re.match(r"(?:techos?|sostres?|pared(?:es)?|parets?|suelos?) (?:de|del|d)\b", fold(base)) else nlu._room_phrase(base) or _de_donde(base):
                room = re.split(r"\s(?:con|amb|en|que|sin)\s", room)[0]
                con, est = f"{m.group(1)} {room}", est or [prev["estancia"] or ""]
            elif re.match(r"[^\W\d_]{3,} (?:de|del|d['’]|dels)", base) and not any(_VERBO.match(x) and not x.startswith("sostre") or x in _CAPAS for x in fold(base).split()):
                con = f"{m.group(1)} {base[:1].lower()}{base[1:]}"  # "sostre de l'obrador, antifong... i després pintar"
        if q is None and medible and un == "m2":
            if L.igual or m or prev["_clase"] in _PREVIO and p and p.get("generica") and not nlu._estancias(s):
                q = prev["cantidad"]
        if L.igual and medible and not L.precio and prev["precio_unitario"] is not None:
            L.p = prev["precio_unitario"]  # "el salón 35 metros a 6 y el techo lo mismo"
        if q is None and not L.precio and p is None and hay_ev:
            continue
        pid = p or (generica if est or q and un in ("m2", "ml") else None)
        prev = {"partida_id": pid["id"] if pid else None,
                "concepto": con or " y ".join(est) or ("Horas de trabajo" if un == "h" else pid["nombre"] if pid else "Trabajos de pintura"),
                "estancia": " y ".join(x for x in est if x) or None, "cantidad": q, "unidad": un, "precio_unitario": L.p, "total": L.tot,
                "_clase": p["id"] if p else None}
        if not con and not est and (L.p is not None or L.tot is not None) and len(sueltas) > 1:
            g.sin_nombre.append(L.tot if L.tot is not None else L.p)
        if len(items) and all(items[-1][x] == prev[x] for x in ("cantidad", "unidad", "precio_unitario", "total")) and fold(items[-1]["concepto"]) == fold(prev["concepto"]) and prev["cantidad"]:
            continue  # "y las puertas... cuatro, cuatro puertas a setenta": lo ha repetido
        items.append(prev)
    return items


# ---------------------------------------------------------------- cambios sobre un borrador abierto

_QUITA = r"(?:quita|quitame|quitale|quitar|elimina|eliminar|borra|borrame|borrar|sobra|sobran|fuera|saca)"
_PON = r"(?:anad\w*|agreg\w*|suma\w*|mete\w*|incluy\w*|afeg\w*|afig\w*|apunta\w*|falta|faltan|(?:se me|m) ?(?:olvid\w*|oblid\w*|ha olvidado)|"\
       r"(?:pon|ponle|posa|ponme)(?: li| le)? (?:tambien|ademas|mas|otr[oa]s?)|tambien|otr[oa]s?)"
_ARRANQUE = r"^(?:(?:y|oye|vale|pues|ahora|bueno|mira|que|al final|no|espera|perdona|perdon|a) (?:, )?)*"


def _ordenes(text: str) -> list[str]:
    """"Quita el salón y añade el pasillo, 15 metros a 7" son dos órdenes."""
    f, cortes = Frase(text), [0]
    s, at = f.render()
    for m in re.finditer(rf"(?:[,.;] )?(?:y )?\b(?={_QUITA} (?:el|la|los|las|lo|\d)\b|(?:anad|agreg|afeg|afig)\w* )", s):
        if m.start() and m.end() < len(s):
            cortes.append(f.toks[at[m.start()]].a)
    return [x for a, b in zip(cortes, [*cortes[1:], len(text)]) if (x := re.sub(r"^[\s,.;]+|\s+$", "", text[a:b]))]


def _raices(s: str) -> set[str]:
    s = " ".join(t.n for t in _canon(s))
    return {re.sub(r"(?:es|s)$", "", w) for w in s.split() if len(w) > 3 and w not in _COLA | _PARTIC | nlu._LEAD | nlu._EDGE}


def _cual(d: dict, concepto: str, clase: str | None, est: list[str]) -> list[dict]:
    """Partidas del borrador a las que se refiere, la mejor primero."""
    ws, out = _raices(concepto), []
    for n, it in enumerate(d["partidas"]):
        ie = fold(f"{it.get('estancia') or ''} {it.get('concepto') or ''}")
        en = bool(est) and all(fold(e) in ie for e in est)
        misma = clase is not None and it.get("partida_id") == clase
        dentro = bool(ws) and ws <= _raices(it.get("concepto") or "")
        if misma and (en or not est) or en and clase in (None, "paredes") or dentro:
            out.append((-(3 * misma + 2 * dentro + en), n, it))
    return [x[2] for x in sorted(out, key=lambda x: x[:2])]


def cambia(draft: dict, text: str) -> dict:
    d = copy.deepcopy(draft)
    for orden in _ordenes(nlu.escrito(text)):
        _un_cambio(d, orden)
    return d


def _un_cambio(d: dict, text: str):
    # "la 2 ponla como rascar paredes", "lo del gotelé llámalo «rascar gotelé»": el nombre lo decide él
    m = re.search(r"\b(?:p[oó]n(?:lo|la|le)|ll[aá]ma(?:lo|la|le)|c[aá]mbia(?:lo|la|le) (?:por|a)|que (?:ponga|diga|pose)|"
                  r"posa-(?:ho|li)|posa'?l|digues-li|anomena-(?:ho|la|lo))\s+(?:como\s+|com\s+|per\s+)?[«\"'“]?(.+?)[»\"'”]?\s*[.!]?$", text, re.I)
    if m and d["partidas"] and text[: m.start()].strip() and not re.search(r"\d", Frase(m.group(1)).render()[0]):
        before = " ".join(t.n for t in Frase(text[: m.start()]).toks)
        n = re.search(r"\b(\d+)\b", before)
        p = _clase(before)
        it = (d["partidas"][int(n.group(1)) - 1] if n and 0 < int(n.group(1)) <= len(d["partidas"]) else None) or \
            next(iter(_cual(d, before, p["id"] if p else None, nlu._estancias(before))), None) or d["partidas"][-1]
        name = m.group(1).strip()
        it["concepto"], it["_concepto_manual"] = name[:1].upper() + name[1:], True
        return
    # "no es Juan, es Jorge" · "se llama Jorge, no Juan"
    nom = r"([A-ZÁÉÍÓÚÑ][\w'’·-]+(?: (?:de |del |la )*[A-ZÁÉÍÓÚÑ][\w'’·-]+)*)"
    if (m := re.search(rf"\b[Nn]o (?:es|se llama|és|es diu) (?:el |la )?{nom},? (?:es|sino|se llama|és|es diu|que es) (?:el |la )?{nom}", text)) or \
            (m := re.search(rf"\b(?:es|llama|és|diu) (?P<b>{nom[1:-1]}),? no {nom}", text)):
        d["cliente"]["nombre"] = m.group("b") if "b" in m.re.groupindex else m.group(2)
        return
    f = Frase(text)
    s = f.render()[0].strip(" .")
    for k, kw in (("descuento", nlu._DTO), ("anticipo", nlu._ANT)):
        if v := _condicion(f, kw):
            d[k] = None if v["tipo"] == "no" else v
            s = ""
    if m := re.fullmatch(r"(?:y )?(?:rebaja|rebajale|rebaixa(?: li)?|descuentale|quitale|hazle una rebaja de)(?: (?:el|un|unos))* (\d+(?:\.\d+)?) (euros|%)", s):
        d["descuento"] = {"tipo": "eur" if m.group(2) == "euros" else "pct", "valor": float(m.group(1))}
        return
    # quitar: "quita las puertas", "las puertas quítalas", "al final las puertas no", "quita dos puertas"
    det = r"(?:(?:lo|la partida|la linea|todo lo) (?:de |del )?|el |la |los |las |l |els |les )*"
    if (m := re.match(rf"{_ARRANQUE}{_QUITA} {det}(?P<x>.+)$", s)) and not (re.search(r"\d+(?:\.\d+)? (?:metros|m2|ml|euros)", m.group("x"))) or \
            (m := re.match(rf"{_ARRANQUE}{det}(?P<x>[^\d§]+?)(?: ,)? (?:{_QUITA}(?: ?l[oa]s?)?|no|(?:ya )?no (?:l[oa]s?|se|hay|hace|va|van|entra|quiere)\b[^\d]*)$", s)):
        x = m.group("x").strip(" ,.")
        n = re.match(r"(\d+|un|una) (.+)", x)
        x = n.group(2) if n else x
        p, est = _clase(x), nlu._estancias(x)
        its = _cual(d, x, p["id"] if p else None, est)
        if n and its and its[0].get("unidad") == "ud" and (its[0].get("cantidad") or 0) > (k := 1 if n.group(1)[0] == "u" else int(n.group(1))):
            its[0].update(cantidad=its[0]["cantidad"] - k, total=None)
            return
        if ws := _raices(x):  # si algún nombre lo dice tal cual, solo esos
            its = [it for it in its if ws == _raices(it.get("concepto") or "")] or \
                [it for it in its if ws <= _raices(it.get("concepto") or "")] or its
        if p and not est:
            its = [it for it in its if it.get("partida_id") == p["id"]] or its
        fuera = {id(it) for it in its}
        d["partidas"] = [it for it in d["partidas"] if id(it) not in fuera]
        return
    r = parse(text)
    for k, v in r["cliente"].items():
        if v:
            d["cliente"][k] = v
    # "la dirección es ...", "l'adreça és ...", "vive en ...": todo lo que sigue es la dirección, no trabajos
    if m := re.search(r"\b(?:(?:la |l')?(?:direcci[oó]n|adre[çc]a)(?:\s+(?:es|és|correcta es|bona és))?|(?:vive|viu) (?:en|a|al))\s*:?\s+(.+)", text, re.I):
        dicho, ya = m.group(1).strip().rstrip("."), r["cliente"]["direccion"]
        v = ya if ya and len(ya) >= len(dicho) - 3 else re.sub(r"^(?:la|el|en|al)\s+|^l'", "", dicho, flags=re.I)
        d["cliente"]["direccion"] = v[:1].upper() + v[1:]
        r = parse(text[: m.start()]) if text[: m.start()].strip() else {**r, "partidas": []}
    if r["iva"] is not None:
        d["iva"] = r["iva"]
    if r["fecha"]:
        d["fecha"] = r["fecha"]
    # "todo a ocho euros el metro"
    if (m := re.fullmatch(rf"{_ARRANQUE[1:]}(?:pon(?:lo|le)? |ponme )?(?:a )?(?:todo|todos|todas)(?: los metros)? (?:a|por) (\d+(?:\.\d+)?)(?: euros)?(?: (?:el|la|por) metros?)?", s)):
        its = [it for it in d["partidas"] if it.get("unidad") in ("m2", "ml")] or d["partidas"]
        for it in its:
            it.update(precio_unitario=float(m.group(1)), total=None)
        return
    anade = bool(re.search(rf"{_ARRANQUE}{_PON}\b", s))
    # "añade 10 metros al salón", "añade una puerta más": suma a lo que ya está
    if (m := re.search(r"^(?:\w+ )?(?:anad|agreg|sum|afeg|afig|pon)\w*(?: li| le)? (\d+(?:\.\d+)?) (?:m2|ml|metros) (?:mas )?(?:a|al|en|de) (.+)$", s)) or \
            (m := re.search(rf"^(?:\w+ )?(?:{_PON} )?(\d+|un|una) ([^\d]+?) mas$", s)):
        p, k = _clase(m.group(2)), 1.0 if m.group(1)[0] == "u" else float(m.group(1))
        it = next(iter(_cual(d, m.group(2), p["id"] if p else None, nlu._estancias(m.group(2)))), None)
        if it and it.get("cantidad"):
            it.update(cantidad=float(it["cantidad"]) + k, total=None)
            return
    # "el salón y el techo a nueve euros": un precio para varias
    if len(r["partidas"]) == 1 and not anade and r["partidas"][0]["precio_unitario"] and r["partidas"][0]["cantidad"] is None:
        varias = []
        for x in re.split(r"\s*,\s*|\s+(?:y|i|e)\s+", r["partidas"][0]["concepto"]):
            t = " ".join(k.n for k in _canon(x))
            p = _clase(t)
            varias += [it for it in _cual(d, t, p["id"] if p else ("paredes" if nlu._estancias(t) else None), nlu._estancias(t))[:1] if it not in varias]
        if len(varias) > 1:
            for it in varias:
                it.update(precio_unitario=r["partidas"][0]["precio_unitario"], total=None)
            return
    for n in r["partidas"]:
        est = [e for e in (n.get("estancia") or "").split(" y ") if e]
        its = [] if anade else _cual(d, n["concepto"], n["partida_id"], est)
        if not its and not anade and len(d["partidas"]) == 1 and not est and n["partida_id"] in ("paredes", None) and n["unidad"] != "pa":
            its = d["partidas"]
        if not its:
            d["partidas"].append(n)
            continue
        it = its[0]
        if n["total"] is not None:  # "las puertas, 200 euros en total"
            it.update(total=n["total"], cantidad=1.0, unidad="pa", precio_unitario=None)
            continue
        if n["cantidad"] is not None:
            it.update(cantidad=n["cantidad"], total=None)
            if n["unidad"] != it.get("unidad") and it.get("unidad") == "pa":
                it["unidad"] = n["unidad"]
        if n["precio_unitario"] is not None:
            it.update(precio_unitario=n["precio_unitario"], total=None)
