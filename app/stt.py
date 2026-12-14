"""Voz -> texto con Whisper large-v3-turbo, sesgado con el vocabulario del sector (initial_prompt + hotwords).

Tres sitios donde transcribir, con el MISMO modelo (lo que se prueba en casa vale para producción):
  - local: faster-whisper en este equipo (GPU de casa; en un servidor sin GPU, lento).
  - cloudflare: Workers AI (céntimos; tramo gratis diario).
  - groq: API compatible OpenAI (céntimos).
STT_BACKEND="cloudflare,groq" = si falla uno, el siguiente. A las APIs solo se envía el audio y las pistas de
vocabulario (oficio y pueblos), nunca el nombre ni el teléfono del usuario.
"""
import base64
import threading
import time

from . import config
from .nlu import vocab

_model = None
_device = None
_lock = threading.Lock()


def _cuda_dlls():
    """En Windows, las DLL de CUDA instaladas por pip (nvidia-cublas-cu12, nvidia-cudnn-cu12) no están en el PATH."""
    import os
    import sys
    from pathlib import Path

    base = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    for b in base.glob("*/bin"):
        os.add_dll_directory(str(b))
        os.environ["PATH"] = str(b) + os.pathsep + os.environ["PATH"]


def _load(device: str):
    from faster_whisper import WhisperModel

    if device == "cuda":
        _cuda_dlls()
    compute = "float16" if device == "cuda" else "int8"
    name = config.WHISPER_MODEL
    if name == "auto":  # GPU: el bueno (~1 s por audio); CPU: el ligero (~10 s)
        name = "large-v3-turbo" if device == "cuda" else "small"
    print(f"[stt] cargando whisper '{name}' en {device} ({compute})…")
    return WhisperModel(name, device=device, compute_type=compute)


def _get():
    global _model, _device
    if _model is None:
        order = ["cuda", "cpu"] if config.WHISPER_DEVICE == "auto" else [config.WHISPER_DEVICE]
        for dev in order:
            try:
                _model, _device = _load(dev), dev
                break
            except Exception as e:
                print(f"[stt] {dev} no disponible: {e}")
    return _model


def _decode(path: str):
    """ogg (WhatsApp) / webm / m4a -> PCM 16 kHz mono con ffmpeg. Si no hay ffmpeg, se lo deja a faster-whisper."""
    import shutil
    import subprocess

    import numpy as np

    if not shutil.which("ffmpeg"):
        return path
    raw = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-f", "f32le", "-ac", "1",
                          "-ar", "16000", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32)


def _pick(det: str | None, prob: float | None, prefer: str | None, allowed: list[str]) -> str | None:
    """Si la detección duda (<90 %) y este usuario suele hablar otro idioma permitido, manda su costumbre: un
    valenciano dicho con acento castellano ("Per a Maria, no cal...") se detectaba como castellano (74 %)."""
    if prefer in allowed and det != prefer and (prob is None or prob < 0.9):
        return prefer
    return det


def _language(model, audio) -> str:
    """Elige entre los idiomas permitidos (STT_LANGS, p. ej. es,ca) el más probable. Valenciano = 'ca' en Whisper.
    Sin esto Whisper fuerza castellano y 'traduce' mal un audio en valenciano."""
    allowed = [x.strip() for x in config.STT_LANGS.split(",") if x.strip()]
    if len(allowed) < 2 or isinstance(audio, str):
        return (allowed[0] if allowed else "es"), 1.0
    try:
        _, _, probs = model.detect_language(audio[: 16000 * 30])
        best = max((p for p in probs if p[0] in allowed), key=lambda p: p[1], default=(allowed[0], 0))
        print(f"[stt] idioma: {best[0]} ({best[1]:.2f})")
        return best
    except Exception as e:
        print("[stt] no pude detectar idioma:", e)
        return allowed[0], None


def _prompt(lang: str | None, lugares: list[str] | None) -> str:
    v = vocab()
    prompt = v.get(f"whisper_prompt_{lang}", v["whisper_prompt"]) if lang else v["whisper_prompt"]
    return f"{prompt} {', '.join(lugares[:12])}." if lugares else prompt


def _allowed() -> list[str]:
    return [x.strip() for x in config.STT_LANGS.split(",") if x.strip()] or ["es"]


def transcribe(path: str, lugares: list[str] | None = None, prefer: str | None = None) -> str:
    return transcribe_full(path, lugares, prefer)[0]


def transcribe_full(path: str, lugares: list[str] | None = None, prefer: str | None = None) -> tuple[str, str]:
    """-> (texto, idioma). lugares: pueblos propios de ESTE usuario (el suyo y los de sus clientes), para que Whisper
    los escriba bien. prefer: el idioma en que suele hablar este usuario (desempata cuando la detección duda)."""
    err = None
    for backend in [b.strip() for b in config.STT_BACKEND.split(",") if b.strip()]:
        try:
            t0 = time.time()
            res = _local(path, lugares, prefer) if backend == "local" else _api(backend, path, lugares, prefer)
            print(f"[stt] {backend}: {time.time() - t0:.1f} s")
            return res
        except Exception as e:
            print(f"[stt] {backend} falló: {e}")
            err = e
    raise err or RuntimeError("STT_BACKEND vacío")


def _local(path: str, lugares: list[str] | None, prefer: str | None = None) -> tuple[str, str]:
    global _model, _device
    audio = _decode(path)
    v = vocab()
    with _lock:
        model = _get()
        lang = _pick(*_language(model, audio), prefer, _allowed())
        kwargs = dict(language=lang, initial_prompt=_prompt(lang, lugares), vad_filter=True,
                      beam_size=5, hotwords=" ".join(p["claves"][0] for p in v["partidas"]) if lang == "es" else None)
        try:
            segs, _ = model.transcribe(audio, **kwargs)
            return " ".join(s.text.strip() for s in segs).strip(), lang
        except Exception as e:  # p.ej. faltan DLLs de CUDA -> reintento en CPU
            if _device == "cuda":
                print("[stt] fallo en GPU, paso a CPU:", e)
                _model, _device = _load("cpu"), "cpu"
                segs, _ = _model.transcribe(audio, **kwargs)
                return " ".join(s.text.strip() for s in segs).strip(), lang
            raise


# ---------------------------------------------------------------- APIs (Cloudflare Workers AI, Groq)

_LANG_NAMES = {"spanish": "es", "castilian": "es", "catalan": "ca", "valencian": "ca", "galician": "gl",
               "basque": "eu", "english": "en", "portuguese": "pt", "italian": "it", "french": "fr"}


def _wav(path: str) -> bytes:
    """Cualquier nota de voz (ogg/opus de WhatsApp, m4a...) -> WAV 16 kHz mono: lo aceptan todas las APIs."""
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        with open(path, "rb") as f:
            return f.read()
    return subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-ac", "1", "-ar", "16000",
                           "-f", "wav", "-"], capture_output=True, check=True).stdout


def _code(lang) -> str | None:
    if not lang:
        return None
    lang = str(lang).strip().lower()
    return _LANG_NAMES.get(lang, lang[:2] if len(lang) <= 3 else lang)


def _call(backend: str, wav: bytes, lang: str | None, prompt: str) -> tuple[str, str | None, float, float | None]:
    """-> (texto, idioma detectado, confianza media de los segmentos, probabilidad del idioma si la da)"""
    import httpx

    if backend == "cloudflare":
        if not (config.CF_ACCOUNT_ID and config.CF_API_TOKEN):
            raise RuntimeError("faltan CF_ACCOUNT_ID / CF_API_TOKEN")
        body = {"audio": base64.b64encode(wav).decode(), "task": "transcribe", "vad_filter": True,
                "initial_prompt": prompt, "beam_size": 5}
        if lang:
            body["language"] = lang
        r = httpx.post(f"https://api.cloudflare.com/client/v4/accounts/{config.CF_ACCOUNT_ID}/ai/run/{config.CF_STT_MODEL}",
                       headers={"Authorization": f"Bearer {config.CF_API_TOKEN}"}, json=body, timeout=config.STT_TIMEOUT)
        r.raise_for_status()
        res = r.json().get("result") or {}
        info = res.get("transcription_info") or {}
        text, det, segs = res.get("text") or "", info.get("language"), res.get("segments") or []
        prob = info.get("language_probability")
    elif backend == "groq":
        if not config.GROQ_API_KEY:
            raise RuntimeError("falta GROQ_API_KEY")
        data = {"model": config.GROQ_STT_MODEL, "prompt": prompt, "response_format": "verbose_json", "temperature": "0"}
        if lang:
            data["language"] = lang
        r = httpx.post("https://api.groq.com/openai/v1/audio/transcriptions",
                       headers={"Authorization": f"Bearer {config.GROQ_API_KEY}"}, data=data,
                       files={"file": ("nota.wav", wav, "audio/wav")}, timeout=config.STT_TIMEOUT)
        r.raise_for_status()
        res = r.json()
        text, det, segs = res.get("text") or "", res.get("language"), res.get("segments") or []
        prob = None  # Groq no da la probabilidad del idioma
    else:
        raise RuntimeError(f"STT_BACKEND desconocido: {backend}")
    lp = [s["avg_logprob"] for s in segs if isinstance(s, dict) and s.get("avg_logprob") is not None]
    return text.strip(), _code(det), (sum(lp) / len(lp) if lp else -9.0), prob


def _api(backend: str, path: str, lugares: list[str] | None, prefer: str | None = None) -> tuple[str, str]:
    """Igual que en local: idioma solo entre los permitidos (STT_LANGS) y pistas de vocabulario en ese idioma."""
    wav, allowed = _wav(path), _allowed()
    if len(allowed) == 1:
        return _call(backend, wav, allowed[0], _prompt(allowed[0], lugares))[0], allowed[0]
    text, det, _, prob = _call(backend, wav, None, _prompt(None, lugares))
    lang = _pick(det, prob, prefer, allowed) if det in allowed else None
    print(f"[stt] {backend} idioma: {det} ({prob if prob is not None else '?'}) -> {lang}")
    if lang:
        if lang != det or _prompt(lang, lugares) != _prompt(None, lugares):  # otra pasada en su idioma y con sus palabras
            text = _call(backend, wav, lang, _prompt(lang, lugares))[0]
        return text, lang
    # lo ha tomado por otro idioma (valenciano mal pronunciado -> "italiano"): el permitido con más confianza
    best = max(((lg, _call(backend, wav, lg, _prompt(lg, lugares))) for lg in allowed), key=lambda r: r[1][2])
    return best[1][0], best[0]
