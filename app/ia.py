"""IA de apoyo del intérprete (Cloudflare Workers AI). Apagada salvo IA_APOYO=on.

La IA lee el dictado, las reglas (`dictado.py`) lo comprueban. Si coinciden en el dinero, adelante. Si no, valen las líneas de la IA (acierta más)
y se avisa al pintor de lo que no cuadra. Si la IA falla, tarda más de IA_ESPERA o se llega a IA_TOPE_DIA, siguen las reglas solas.
Solo lee dictados nuevos; los cambios sobre un presupuesto abierto son cosa de las reglas.
"""
import json
import re
import threading
import time

import httpx

from . import config

NEURONAS = {  # por millón de tokens (entrada, salida): developers.cloudflare.com/workers-ai/platform/pricing (23-12-2026)
    "@cf/google/gemma-4-26b-a4b-it": (9091, 27273), "@cf/openai/gpt-oss-20b": (18182, 27273), "@cf/openai/gpt-oss-120b": (31818, 68182),
    "@cf/mistralai/mistral-small-3.1-24b-instruct": (31876, 50488),
}
SISTEMA = """Lees lo que dicta o escribe un pintor autónomo de España (castellano, valenciano/catalán, mezcla, con muletillas y errores de transcripción) y sacas las líneas de su presupuesto o factura. Respondes SOLO con JSON.

Reglas:
- UNA medida o UN precio dicho = UNA línea. "Quitar gotelé y pintar, 30 metros a 12" es una línea de 30 m2 a 12. "El pasillo 10 metros y el baño 5, todo a 7" son dos líneas a 7.
- concepto: el trabajo con SUS palabras y en SU idioma, sin medidas, precios, cliente ni muletillas. No traduzcas ni corrijas.
- unidad: "m2" (paredes, techos, fachadas; "metros" a secas), "ml" (metros lineales, rodapié, molduras), "ud" (cosas que se cuentan), "h" (horas), "pa" (precio cerrado por el trabajo entero: cantidad 1 y precio el importe).
- Si no dice la medida o no dice el precio: null. No inventes ni calcules precios. Lo que comenta pero no se hace o no se cobra, no es una línea.
- Si se corrige ("a siete, no, a ocho"), vale lo último.
- iva: 21 si no dice nada; 10 si dice reducido. "Sin IVA" es 0.
- descuento y anticipo: {"tipo":"pct" o "eur","valor":n} o null. No son líneas.
- cliente: el nombre tal cual, sin "señor/señora" ni "don/doña"; "" si no lo dice.
- tipo: "factura" si pide factura; si no, "presupuesto".

Forma: {"tipo":"presupuesto","cliente":"","direccion":"","nif":"","telefono":"","lineas":[{"concepto":"","cantidad":0,"unidad":"m2","precio":0}],"iva":21,"descuento":null,"anticipo":null}

Ejemplo: "Para la señora Rosa, techo del garaje, veinte metros, a nueve, y lijar la verja, sesenta euros. Que me adelante cien."
{"tipo":"presupuesto","cliente":"Rosa","direccion":"","nif":"","telefono":"","lineas":[{"concepto":"Techo del garaje","cantidad":20,"unidad":"m2","precio":9},{"concepto":"Lijar la verja","cantidad":1,"unidad":"pa","precio":60}],"iva":21,"descuento":null,"anticipo":{"tipo":"eur","valor":100}}"""

_lock = threading.Lock()
_uso = {"dia": "", "neuronas": 0.0, "parada": 0.0}  # en memoria: al reiniciar el servidor vuelve a cero


def neuronas(modelo: str, ent: int, sal: int) -> float:
    a, b = NEURONAS.get(modelo, (40000, 100000))
    return (ent * a + sal * b) / 1e6


def activa() -> bool:
    """La cuota gratuita de Cloudflare es la misma que la de la voz: la IA nunca pasa de su parte."""
    if config.IA_APOYO != "on" or not (config.CF_ACCOUNT_ID and config.CF_API_TOKEN):
        return False
    with _lock:
        hoy = time.strftime("%Y-%m-%d", time.gmtime())
        if _uso["dia"] != hoy:
            _uso.update(dia=hoy, neuronas=0.0, parada=0.0)
        return _uso["neuronas"] < config.IA_TOPE_DIA and time.time() >= _uso["parada"]


def pregunta(modelo: str, texto: str, espera: float = 90) -> dict:
    body = {"messages": [{"role": "system", "content": SISTEMA}, {"role": "user", "content": texto}], "temperature": 0, "max_tokens": 1500}
    if "gemma" in modelo:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if "gpt-oss" in modelo:
        body["reasoning_effort"] = "low"
    t0 = time.time()
    r = httpx.post(f"https://api.cloudflare.com/client/v4/accounts/{config.CF_ACCOUNT_ID}/ai/v1/chat/completions",
                   headers={"Authorization": f"Bearer {config.CF_API_TOKEN}"}, json={"model": modelo, **body}, timeout=espera)
    if r.status_code != 200:
        raise RuntimeError(f"{r.status_code} {r.text[:300]}")
    j = r.json()
    j = j.get("result") or j
    u = j.get("usage") or {}
    return {"texto": j["choices"][0]["message"].get("content") or "", "s": round(time.time() - t0, 2),
            "ent": u.get("prompt_tokens", 0), "sal": u.get("completion_tokens", 0)}


def lee(crudo: str) -> dict | None:
    m = re.search(r"\{.*\}", re.sub(r"<think>.*?</think>", "", crudo, flags=re.S), re.S)
    try:
        d = json.loads(m.group(0))
        return d if isinstance(d.get("lineas"), list) and all(isinstance(x, dict) for x in d["lineas"]) else None
    except (AttributeError, ValueError):
        return None


def _num(x) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and 0 <= x < 1e6 else None


def como_reglas(d: dict, texto: str) -> dict:
    """La respuesta de la IA con la misma forma que devuelve el intérprete."""
    from . import dictado, nlu
    f = nlu.fold(texto)
    dias = re.search(r"\b(?:dias?|jornad\w+|jornals?|dies)\b", f) and not re.search(r"\bhor(?:as?|es)\b", f)
    ps = []
    for x in d["lineas"]:
        con = re.sub(r"\s+", " ", str(x.get("concepto") or "")).strip(" .,;:")
        q, u, p = _num(x.get("cantidad")), x.get("unidad"), _num(x.get("precio"))
        u = u if u in ("m2", "ml", "ud", "h", "pa") else "m2"
        u = "ud" if u == "h" and dias else u  # "tres días a 140" no son horas
        con = con[:1].upper() + con[1:]
        c = dictado._clase(nlu.fold(con))
        ps.append({"partida_id": c["id"] if c else None, "_clase": c["id"] if c else None, "concepto": con,
                   "estancia": " y ".join(nlu._estancias(nlu.fold(con))) or None, "cantidad": 1.0 if u == "pa" else q, "unidad": u,
                   "precio_unitario": None if u == "pa" else p, "total": p if u == "pa" else None})
    aj = {}
    for k in ("descuento", "anticipo"):
        a = d.get(k)
        v = _num(a.get("valor")) if isinstance(a, dict) else None
        aj[k] = {"tipo": a["tipo"], "valor": v} if v and (a.get("tipo") == "eur" or a.get("tipo") == "pct" and v <= 100) else None
    return {"cliente": {k: (str(d.get(c) or "").strip() or None) for k, c in
                        (("nombre", "cliente"), ("direccion", "direccion"), ("nif", "nif"), ("telefono", "telefono"))},
            "partidas": ps, "iva": _num(d.get("iva")), "fecha": None, "notas": None, "_dudas": [], "_iva_incluido": False,
            **aj, "_texto": texto, "_motor": "ia"}


def _dichas(texto: str) -> set[float]:
    from . import dictado, nlu
    return {round(float(t.v), 2) for t in dictado.Frase(nlu.escrito(texto)).toks if t.k == "n"}


def _firma(p: dict) -> tuple:
    q, u, pu = p.get("cantidad"), p.get("unidad"), p.get("precio_unitario")
    if p.get("total") is not None and pu is None:
        q, u, pu = q or 1, u if q and q != 1 else "pa", round(p["total"] / (q or 1), 2)
    return q, "pa" if u == "ud" and q == 1 else u, pu


def _faltan(ps: list[dict]) -> int:
    return sum((_firma(p)[0] is None) + (_firma(p)[2] is None) for p in ps)


def _cuenta(p: dict) -> str:
    """Una línea en pocas palabras, para el aviso."""
    from . import nlu
    q, u, pu = _firma(p)
    con = p.get("concepto") or "Trabajo"
    if u == "pa" or q is None or pu is None:
        return f"{con}, {nlu.money(pu)}" if pu is not None else f"{con}, sin precio"
    return f"{con}, {q:g} {dict(m2='m²').get(u, u)} a {nlu.money(pu)}".replace(".", ",", 1 if q != int(q) else 0)


def combina(texto: str, r: dict, ia: dict) -> dict:
    """Lo de la IA contrastado con lo de las reglas (`r`)."""
    from . import nlu
    dichas, dudas = _dichas(texto), []

    def dicha(v) -> bool:
        return v is None or v in (0, 1) or any(abs(v - x) < 0.011 for x in dichas)

    def salen(q) -> bool:  # "tres baños de ocho metros" son 24, "cinco por cuatro" son 20
        return dicha(q) or q == 2 or any(abs(q - z) < 0.011 for a in dichas for b in dichas | {2.0} for z in (a * b, a + b))

    inventa = [p for p in ia["partidas"] if not dicha(_firma(p)[2]) or not salen(_firma(p)[0] or 1)]
    vacia = any(not p["concepto"] for p in ia["partidas"])  # una línea sin nombre: respuesta sin sentido
    if not ia["partidas"] or inventa or vacia:  # una cifra que nadie ha dicho: no es de fiar
        out = {**r, "_dudas": list(r.get("_dudas") or [])}
        if inventa:
            fr = [_firma(p) for p in r["partidas"]]
            otras = [p for p in ia["partidas"] if _firma(p) not in fr]
            n = [_cuenta(p) for p, s in zip(r["partidas"], fr) if s not in [_firma(x) for x in ia["partidas"]]]
            out["_dudas"] = (out["_dudas"] + (n or [_cuenta(p) for p in otras]))[:3]
        return out

    a, b = [_firma(p) for p in r["partidas"]], [_firma(p) for p in ia["partidas"]]
    out = dict(r)
    if a == b:
        out["_dudas"] = list(r.get("_dudas") or [])
    elif a and _faltan(ia["partidas"]) > _faltan(r["partidas"]):
        # "250, por pintarle el comedor": la IA pierde el precio y las reglas lo tienen. Nunca se borra algo ya entendido.
        # Se avisa solo si la IA ha tomado ese importe por una medida
        medidas = {q for q, u, pu in b if pu is None and u != "pa" and q is not None}
        out["_dudas"] = list(dict.fromkeys([*(_cuenta(p) for p, s in zip(r["partidas"], a) if s[1] == "pa" and s[2] in medidas), *(r.get("_dudas") or [])]))[:3]
    else:
        out["partidas"], out["_motor"] = ia["partidas"], "ia"
        resto = list(a)
        for p, s in zip(ia["partidas"], b):
            if s in resto:
                resto.remove(s)
            else:
                dudas.append(_cuenta(p))
        dudas = dudas or [_cuenta(p) for p, s in zip(r["partidas"], a) if s in resto] or ["el orden de los trabajos"]
        out["_dudas"] = []
    for k, nom in (("descuento", "el descuento"), ("anticipo", "lo que paga por adelantado")):
        if (x := ia.get(k)) != (y := r.get(k)) and not (x and y and (x["tipo"], x["valor"]) == (y["tipo"], y["valor"])):
            if x and dicha(x["valor"]) or x and x["tipo"] == "pct" and x["valor"] == 50:
                out[k] = x
            dudas.append(nom)
    if (ia.get("iva") if ia.get("iva") is not None else 21) != (r["iva"] if r.get("iva") is not None else 21) and re.search(r"\biva\b|reducid|reduit", nlu.fold(texto)):
        dudas.append("el IVA")
    out["_dudas"] = list(dict.fromkeys([*dudas, *(out["_dudas"] or [])]))[:3]
    nom, f = ia["cliente"].get("nombre"), nlu.fold(texto)
    if nom and nlu.fold(nom) in f and len(nom) <= 60:  # solo si de verdad lo ha dicho
        ya = r["cliente"].get("nombre")
        if not ya or a != b and nlu.fold(ya) not in nlu.fold(nom) and nlu.fold(nom) not in nlu.fold(ya):
            out["cliente"] = {**r["cliente"], "nombre": nom}
    return out


def apoya(texto: str, r: dict) -> dict:
    """Lo que han entendido las reglas, mejorado por la IA si se puede. Nunca falla: en el peor caso devuelve `r`."""
    if not activa() or not (r["partidas"] or _dichas(texto)):
        return r
    try:
        x = pregunta(config.IA_MODELO, texto, config.IA_ESPERA)
        with _lock:
            _uso["neuronas"] += neuronas(config.IA_MODELO, x["ent"], x["sal"])
        d = lee(x["texto"])
        print(f"[ia] {x['s']:.1f} s, {_uso['neuronas']:.0f} neuronas hoy{'' if d else ', respuesta ilegible'}")
        return combina(texto, r, como_reglas(d, texto)) if d else r
    except Exception as e:
        with _lock:  # lo que tarda de más también gasta. Sin cuota: hasta mañana; otro fallo: unos minutos, para no hacer esperar a todos
            _uso["neuronas"] += 10 if isinstance(e, httpx.TimeoutException) else 0
            sin_cuota = str(e).startswith("429") or "4006" in str(e)
            _uso["parada"] = time.time() + (86400 if sin_cuota else 0 if isinstance(e, httpx.TimeoutException) else 300)
        print("[ia] no disponible, siguen las reglas:", type(e).__name__, str(e)[:160])
        return r
