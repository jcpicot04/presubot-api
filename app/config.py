"""Configuración por variables de entorno (lee .env si existe, sin dependencias)."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("DATA_DIR") or ROOT / "data")
FILES = DATA / "files"
for d in (DATA, FILES):
    d.mkdir(parents=True, exist_ok=True)

_env = ROOT / ".env"
if _env.exists():
    for line in _env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.split(" #", 1)[0]
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


SECTOR = env("SECTOR", "pintura")
DATABASE_URL = env("DATABASE_URL", "")  # vacío = SQLite local; postgresql://... = Postgres persistente

# LLM local (Qwen vía Ollama / LM Studio / llama.cpp / vLLM: cualquier API compatible OpenAI)
LLM_BASE_URL = env("LLM_BASE_URL", "http://localhost:11434/v1")
LLM_MODEL = env("LLM_MODEL", "qwen")
LLM_API_KEY = env("LLM_API_KEY", "local")
LLM_ENABLED = env("LLM_ENABLED", "off")  # off (producción: solo reglas) | auto | on (solo desarrollo)
LLM_MODE = env("LLM_MODE", "fallback")  # fallback: reglas y LLM solo si no basta | always | off
# Callejero del IGN (CartoCiudad) para corregir el nombre de la calle. Solo se envían calle + pueblo, nunca
# número, piso ni nombre del cliente. on | off
CALLEJERO = env("CALLEJERO", "on")

# Transcripción
WHISPER_MODEL = env("WHISPER_MODEL", "auto")  # auto | small | large-v3-turbo
WHISPER_DEVICE = env("WHISPER_DEVICE", "auto")  # auto | cuda | cpu
STT_LANGS = env("STT_LANGS", "es,ca")  # idiomas que puede hablar el usuario (ca = valenciano/catalán; gl, eu…)
# Dónde se transcribe: local (Whisper en este equipo) | cloudflare | groq. Varios separados por comas = orden de
# reserva si uno falla (p. ej. "cloudflare,groq"). Las APIs usan el mismo modelo que el local (large-v3-turbo).
STT_BACKEND = env("STT_BACKEND", "local")
STT_TIMEOUT = float(env("STT_TIMEOUT", "40"))
CF_ACCOUNT_ID = env("CF_ACCOUNT_ID")
CF_API_TOKEN = env("CF_API_TOKEN")  # token con permiso solo de Workers AI
CF_STT_MODEL = env("CF_STT_MODEL", "@cf/openai/whisper-large-v3-turbo")
GROQ_API_KEY = env("GROQ_API_KEY")
GROQ_STT_MODEL = env("GROQ_STT_MODEL", "whisper-large-v3-turbo")

# Negocio
PRICE_EUR_MONTH = env("PRICE_EUR_MONTH", "9,90")
TRIAL_DAYS = int(env("TRIAL_DAYS", "14"))
PAYMENT_LINK = env("PAYMENT_LINK", "")  # Stripe Payment Link en producción; vacío = pago simulado
BASE_URL = env("BASE_URL", "")  # URL pública (túnel) para enlaces en WhatsApp

# WhatsApp Cloud API (opcional)
WA_TOKEN = env("WA_TOKEN")
WA_PHONE_ID = env("WA_PHONE_ID")
WA_VERIFY_TOKEN = env("WA_VERIFY_TOKEN", "presubot-verify")
WA_API_VERSION = env("WA_API_VERSION", "v23.0")

# Página de pago de prueba (marca el plan como pagado sin cobrar). En producción: off.
PAGO_SIMULADO = env("PAGO_SIMULADO", "on") != "off"
