"""Acceso de cada pintor y enlaces firmados.

- Cada móvil recibe un token secreto al darse de alta; el servidor solo guarda su huella (sha256).
- "Código para cambiar de móvil": sirve para entrar desde otro teléfono, sin correo ni contraseña.
- Los ficheros (PDF, Excel, logo, fotos) se abren con una firma que caduca, para poder verlos desde el visor del móvil.
"""
import hashlib
import hmac
import secrets
import time

from . import store

MAX_TOKENS = 5  # móviles a la vez por pintor
_ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sin 0/O, 1/I/L: se dicta y se copia a mano
_secreto: str | None = None


def huella(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def nuevo_token(u: dict, token: str | None = None) -> str:
    token = token or secrets.token_urlsafe(32)
    u["tokens"] = [*[h for h in u.get("tokens", []) if h != huella(token)], huella(token)][-MAX_TOKENS:]
    return token


def token_valido(u: dict, token: str) -> bool:
    h = huella(token or "")
    return bool(token) and any(hmac.compare_digest(h, x) for x in u.get("tokens", []))


def _canon(codigo: str) -> str:
    return "".join(c for c in (codigo or "").upper() if c.isalnum())


def nuevo_codigo(u: dict) -> str:
    """Genera el código de recuperación (anula el anterior). Solo se guarda su huella."""
    if u.get("codigo_huella"):
        store.del_enlace("rec:" + u["codigo_huella"])
    c = "".join(secrets.choice(_ALFABETO) for _ in range(12))
    u["codigo_huella"] = huella(c)
    store.set_enlace("rec:" + u["codigo_huella"], u["id"])
    return "-".join((c[:4], c[4:8], c[8:]))


def usuario_por_codigo(codigo: str) -> str | None:
    r = store.get_enlace("rec:" + huella(_canon(codigo))) if len(_canon(codigo)) == 12 else None
    return r[0] if r else None


def firma(texto: str) -> str:
    global _secreto
    _secreto = _secreto or store.secreto()
    return hmac.new(_secreto.encode(), texto.encode(), hashlib.sha256).hexdigest()[:32]


def firmar(ruta: str, horas: float = 24) -> str:
    """'/files/x/y.pdf' -> '/files/x/y.pdf?e=caducidad&s=firma'"""
    e = int(time.time() + horas * 3600)
    return f"{ruta}?e={e}&s={firma(f'{ruta}|{e}')}"


def firma_ok(ruta: str, e: int, s: str) -> bool:
    return e >= time.time() and hmac.compare_digest(firma(f"{ruta}|{e}"), s or "")


_intentos: dict[str, list[float]] = {}


def frenar(clave: str, maximo: int = 10, segundos: int = 600) -> bool:
    """True si ya ha probado demasiadas veces (códigos de recuperación)."""
    ahora = time.time()
    if len(_intentos) > 5000:
        _intentos.clear()
    v = _intentos[clave] = [t for t in _intentos.get(clave, []) if ahora - t < segundos]
    v.append(ahora)
    return len(v) > maximo
