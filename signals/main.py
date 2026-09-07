import os
import logging
import hmac
from datetime import datetime, timezone, date, timedelta
from zoneinfo import ZoneInfo

import requests
import psycopg
from flask import Flask, request, jsonify

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
WEBHOOK_SECRET   = os.environ.get("WEBHOOK_SECRET", "")
DATABASE_URL     = os.environ.get("DATABASE_URL", "")
TELEGRAM_URL     = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"

VERSION_BACKEND = "1.0"
VERSION_SISTEMA = "futures-v1"

_NY_TZ = ZoneInfo("America/New_York")


def utc_now():
    return datetime.now(timezone.utc)


def safe_int(val, default=0):
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def fecha_ciclo(bar_time_ms) -> date:
    """Dia de trading sobre el dia sintetico anclado 17:00 NY.
    Heredado de smartflow-signals sin cambios: barra con hora NY >= 17
    pertenece al dia siguiente. DST lo maneja ZoneInfo."""
    ms = int(bar_time_ms)
    dt_utc = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    dt_ny = dt_utc.astimezone(_NY_TZ)
    base = dt_ny.date()
    return base + timedelta(days=1) if dt_ny.hour >= 17 else base


# ═══ DATABASE ═══

def get_db_connection():
    if not DATABASE_URL:
        return None
    try:
        return psycopg.connect(DATABASE_URL, connect_timeout=10)
    except Exception as e:
        logger.error(f"Error conectando a DB: {e}")
        return None


def init_db():
    """Idempotente y 100% aditivo. Corre a nivel modulo (una vez por worker).
    1.1: solo verifica conectividad. El esquema entra en 1.3 y 2.2."""
    if not DATABASE_URL:
        logger.warning("DATABASE_URL ausente — sin persistencia.")
        return
    conn = get_db_connection()
    if not conn:
        logger.error("init_db: conexion fallo — bot sigue sin persistencia.")
        return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
            conn.commit()
            logger.info("DB alcanzable. Esquema pendiente (modulos 1.3 / 2.2).")
    except Exception as e:
        logger.error(f"Error en init_db: {e}")
    finally:
        conn.close()


init_db()


# ═══ TELEGRAM ═══

def send_telegram(message: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("TELEGRAM_TOKEN o TELEGRAM_CHAT_ID no definidas.")
        return False
    try:
        r = requests.post(TELEGRAM_URL, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML"
        }, timeout=10)
        r.raise_for_status()
        logger.info("Mensaje enviado a Telegram.")
        return True
    except requests.exceptions.RequestException as e:
        logger.error(f"Error Telegram: {e}")
        return False


def validate_secret(req) -> bool:
    """FAIL-CLOSED. Divergencia intencional vs smartflow-signals, que es
    fail-open y lo tiene documentado como deuda de seguridad."""
    if not WEBHOOK_SECRET:
        logger.warning("WEBHOOK_SECRET no configurado — rechazo (fail-closed).")
        return False
    return hmac.compare_digest(req.headers.get("X-Webhook-Secret", ""), WEBHOOK_SECRET)


# ═══ ENDPOINTS ═══

@app.route("/health", methods=["GET"])
def health():
    db_ok = False
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
            db_ok = True
        except Exception:
            pass
        finally:
            conn.close()
    return jsonify({
        "status": "online",
        "service": f"futures-signals v{VERSION_BACKEND} ({VERSION_SISTEMA})",
        "db": "ok" if db_ok else "unavailable",
        "telegram": bool(TELEGRAM_TOKEN and TELEGRAM_CHAT_ID),
        "dia_trading": fecha_ciclo(int(utc_now().timestamp() * 1000)).isoformat(),
        "timestamp": utc_now().isoformat(),
    }), 200


@app.route("/test", methods=["GET"])
def test():
    msg = ("🔔 <b>futures-signals — prueba de conexion</b>\n"
           "━━━━━━━━━━━━━━━━━━━━━\n"
           f"✅ Backend v{VERSION_BACKEND} activo.\n"
           f"📅 Dia de trading: {fecha_ciclo(int(utc_now().timestamp() * 1000))}\n"
           "🤖 Bot de futuros. Independiente de forex.")
    ok = send_telegram(msg)
    return (jsonify({"status": "ok"}), 200) if ok else (jsonify({"status": "error"}), 500)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    logger.info(f"futures-signals v{VERSION_BACKEND} en puerto {port}...")
    app.run(host="0.0.0.0", port=port)
