import os
import logging
import hmac
import json
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone, date, timedelta
from zoneinfo import ZoneInfo

import requests
import psycopg
from psycopg.rows import dict_row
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

DIR_CONFIG = {
    "compra": {"emoji": "🟢", "label": "COMPRA", "arrow": "🔼"},
    "venta":  {"emoji": "🔴", "label": "VENTA",  "arrow": "🔽"},
}

KZ_EMOJIS = {
    "asia":     "🌏 Asia",
    "london":   "🌍 London",
    "new york": "🗽 New York",
    "ny":       "🗽 New York",
}

TIPO_EMOJIS = {
    "liq+fvg":  "📦💧 Liq + FVG",
    "fvg":      "📦 FVG H1",
    "liquidez": "💧 Toma de Liquidez",
}

_NY_TZ = ZoneInfo("America/New_York")


def utc_now():
    return datetime.now(timezone.utc)


def safe_int(val, default=0):
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def to_num(v):
    """Castea texto/num del Pine a Decimal. None si es vacio, 'N/A' o no parseable."""
    if v is None:
        return None
    s = str(v).strip()
    if s == "" or s.upper() in ("N/A", "NA"):
        return None
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError, TypeError):
        return None


def bar_time_to_utc(bar_time_ms) -> datetime:
    return datetime.fromtimestamp(int(bar_time_ms) / 1000, tz=timezone.utc)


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
    Nunca DROP ni ALTER destructivo — solo CREATE IF NOT EXISTS."""
    if not DATABASE_URL:
        logger.warning("DATABASE_URL ausente — sin persistencia.")
        return
    conn = get_db_connection()
    if not conn:
        logger.error("init_db: conexion fallo — bot sigue sin persistencia.")
        return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS signals (
                    id              SERIAL PRIMARY KEY,
                    received_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    tipo_msg        TEXT NOT NULL,
                    par             TEXT,
                    contrato        TEXT,
                    version         TEXT,
                    direccion       TEXT,
                    ciclo           TEXT,
                    kz              TEXT,
                    tipo            TEXT,
                    fvg_src         TEXT,
                    calidad         TEXT,
                    cierre_fuerte   TEXT,
                    vela_comp       TEXT,
                    vic_robusta     TEXT,
                    daily           TEXT,
                    ops_asia        INTEGER,
                    ops_lon         INTEGER,
                    ops_ny          INTEGER,
                    pendientes      INTEGER,
                    sl              NUMERIC,
                    precio          NUMERIC,
                    dist_obj        TEXT,
                    bar_time_ms     BIGINT,
                    bar_time        TIMESTAMPTZ,
                    fecha_ciclo     DATE,
                    notificado_at   TIMESTAMPTZ,
                    raw_payload     JSONB
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_signals_received_at ON signals(received_at DESC);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_signals_par ON signals(par);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_signals_fecha_ciclo ON signals(fecha_ciclo);")
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_signals_signal
                    ON signals(par, direccion, bar_time_ms) WHERE tipo_msg = 'signal';
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS ciclos (
                    id            SERIAL PRIMARY KEY,
                    received_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    fecha_ciclo   DATE NOT NULL,
                    par           TEXT NOT NULL,
                    contrato      TEXT,
                    version       TEXT,
                    direccion     TEXT NOT NULL,
                    criterio      TEXT,
                    liq_high      NUMERIC,
                    liq_low       NUMERIC,
                    proyeccion    NUMERIC,
                    bar_time_ms   BIGINT,
                    notificado_at TIMESTAMPTZ,
                    raw_payload   JSONB,
                    UNIQUE (par, fecha_ciclo, direccion)
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_ciclos_fecha ON ciclos(fecha_ciclo DESC);")

            conn.commit()
            logger.info("Esquema listo (signals + ciclos).")
    except Exception as e:
        logger.error(f"Error en init_db: {e}")
    finally:
        conn.close()


def _insert_or_get_signal(data: dict, raw_json: str):
    """INSERT en signals con ON CONFLICT DO NOTHING (indice parcial uq_signals_signal).
    Retorna dict {id, notificado_at} de la fila nueva o existente, o None si la DB fallo."""
    conn = get_db_connection()
    if not conn:
        logger.error("_insert_or_get_signal: DB no disponible.")
        return None
    try:
        bar_time_ms = safe_int(data.get("bar_time"), 0) or None
        bar_time_dt = bar_time_to_utc(bar_time_ms) if bar_time_ms else None
        fc = fecha_ciclo(bar_time_ms) if bar_time_ms else None
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""
                INSERT INTO signals (
                    tipo_msg, par, contrato, version, direccion, ciclo, kz, tipo,
                    fvg_src, calidad, cierre_fuerte, vela_comp, vic_robusta, daily,
                    ops_asia, ops_lon, ops_ny, pendientes, sl, precio, dist_obj,
                    bar_time_ms, bar_time, fecha_ciclo, raw_payload
                ) VALUES (
                    'signal', %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                ON CONFLICT (par, direccion, bar_time_ms) WHERE tipo_msg = 'signal'
                DO NOTHING
                RETURNING id, notificado_at
            """, (
                data.get("par"), data.get("contrato"), data.get("version"),
                data.get("direccion"), data.get("ciclo"), data.get("kz"), data.get("tipo"),
                data.get("fvg_src"), data.get("calidad"), data.get("cierre_fuerte"),
                data.get("vela_comp"), data.get("vic_robusta"), data.get("daily"),
                safe_int(data.get("ops_asia")), safe_int(data.get("ops_lon")), safe_int(data.get("ops_ny")),
                safe_int(data.get("pendientes")), to_num(data.get("sl")), to_num(data.get("precio")),
                data.get("dist_obj"),
                bar_time_ms, bar_time_dt, fc, raw_json,
            ))
            row = cur.fetchone()
            if row is None:
                cur.execute("""
                    SELECT id, notificado_at FROM signals
                    WHERE tipo_msg = 'signal' AND par = %s AND direccion = %s AND bar_time_ms = %s
                """, (data.get("par"), data.get("direccion"), bar_time_ms))
                row = cur.fetchone()
            conn.commit()
            return row
    except Exception as e:
        logger.error(f"Error guardando signal: {e}")
        conn.rollback()
        return None
    finally:
        conn.close()


def _insert_or_get_ciclo(data: dict, raw_json: str):
    """INSERT en ciclos con ON CONFLICT DO NOTHING (UNIQUE par,fecha_ciclo,direccion).
    Retorna dict {id, notificado_at} de la fila nueva o existente, o None si la DB fallo
    o si bar_time no permite calcular fecha_ciclo."""
    bar_time_ms = safe_int(data.get("bar_time"), 0) or None
    if not bar_time_ms:
        return None
    fc = fecha_ciclo(bar_time_ms)
    conn = get_db_connection()
    if not conn:
        logger.error("_insert_or_get_ciclo: DB no disponible.")
        return None
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""
                INSERT INTO ciclos (
                    fecha_ciclo, par, contrato, version, direccion, criterio,
                    liq_high, liq_low, proyeccion, bar_time_ms, raw_payload
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s
                )
                ON CONFLICT (par, fecha_ciclo, direccion) DO NOTHING
                RETURNING id, notificado_at
            """, (
                fc, data.get("par"), data.get("contrato"), data.get("version"),
                data.get("direccion"), data.get("criterio"),
                to_num(data.get("liq_high")), to_num(data.get("liq_low")), to_num(data.get("proyeccion")),
                bar_time_ms, raw_json,
            ))
            row = cur.fetchone()
            if row is None:
                cur.execute("""
                    SELECT id, notificado_at FROM ciclos
                    WHERE par = %s AND fecha_ciclo = %s AND direccion = %s
                """, (data.get("par"), fc, data.get("direccion")))
                row = cur.fetchone()
            conn.commit()
            return row
    except Exception as e:
        logger.error(f"Error guardando ciclo: {e}")
        conn.rollback()
        return None
    finally:
        conn.close()


def _insert_fin_dia(data: dict, raw_json: str):
    """INSERT simple en signals (tipo_msg='fin_dia'), sin ON CONFLICT.
    Retorna dict {id, notificado_at} de la fila insertada, o None si la DB fallo."""
    conn = get_db_connection()
    if not conn:
        logger.error("_insert_fin_dia: DB no disponible.")
        return None
    try:
        bar_time_ms = safe_int(data.get("bar_time"), 0) or None
        bar_time_dt = bar_time_to_utc(bar_time_ms) if bar_time_ms else None
        fc = fecha_ciclo(bar_time_ms) if bar_time_ms else None
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""
                INSERT INTO signals (
                    tipo_msg, par, contrato, version, daily,
                    ops_asia, ops_lon, ops_ny, bar_time_ms, bar_time, fecha_ciclo, raw_payload
                ) VALUES (
                    'fin_dia', %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s
                )
                RETURNING id, notificado_at
            """, (
                data.get("par"), data.get("contrato"), data.get("version"), data.get("daily"),
                safe_int(data.get("ops_asia")), safe_int(data.get("ops_lon")), safe_int(data.get("ops_ny")),
                bar_time_ms, bar_time_dt, fc, raw_json,
            ))
            row = cur.fetchone()
            conn.commit()
            return row
    except Exception as e:
        logger.error(f"Error guardando fin_dia: {e}")
        conn.rollback()
        return None
    finally:
        conn.close()


def _marcar_notificado_signal(row_id):
    conn = get_db_connection()
    if not conn:
        logger.error(f"No se pudo marcar notificado_at en signals id={row_id}: DB no disponible.")
        return
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE signals SET notificado_at = NOW() WHERE id = %s", (row_id,))
            conn.commit()
    except Exception as e:
        logger.error(f"Error marcando notificado_at en signals id={row_id}: {e}")
        conn.rollback()
    finally:
        conn.close()


def _marcar_notificado_ciclo(row_id):
    conn = get_db_connection()
    if not conn:
        logger.error(f"No se pudo marcar notificado_at en ciclos id={row_id}: DB no disponible.")
        return
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE ciclos SET notificado_at = NOW() WHERE id = %s", (row_id,))
            conn.commit()
    except Exception as e:
        logger.error(f"Error marcando notificado_at en ciclos id={row_id}: {e}")
        conn.rollback()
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
    fail-open y lo tiene documentado como deuda de seguridad.
    Acepta el secret por query param ?key= o header X-Webhook-Secret.
    Nunca loguea el valor recibido ni la URL completa (solo mensajes genericos)."""
    if not WEBHOOK_SECRET:
        logger.warning("WEBHOOK_SECRET no configurado — rechazo (fail-closed).")
        return False
    recibido = req.args.get("key", "") or req.headers.get("X-Webhook-Secret", "")
    return hmac.compare_digest(recibido, WEBHOOK_SECRET)


# ═══ FORMATTERS TELEGRAM ═══

def format_signal(data: dict) -> str:
    par        = str(data.get("par", "N/A")).upper()
    contrato   = data.get("contrato", "N/A")
    version    = data.get("version", "N/A")
    dir_raw    = str(data.get("direccion", "")).lower()
    kz_raw     = str(data.get("kz", "")).lower()
    tipo_raw   = str(data.get("tipo", "")).lower()
    calidad    = data.get("calidad", "ESTANDAR")
    cf         = data.get("cierre_fuerte", "no") == "si"
    v_comp     = data.get("vela_comp", "no") == "si"
    v_rob      = data.get("vic_robusta", "no") == "si"
    daily      = data.get("daily", "N/A")
    ops_a      = safe_int(data.get("ops_asia"))
    ops_l      = safe_int(data.get("ops_lon"))
    ops_n      = safe_int(data.get("ops_ny"))
    pend       = data.get("pendientes", "0")
    sl         = data.get("sl", "N/A")
    dist       = data.get("dist_obj", "No definido")
    precio     = data.get("precio", "N/A")
    fvg_src    = data.get("fvg_src", "N/A")
    now        = utc_now().strftime("%Y-%m-%d %H:%M UTC")

    dir_cfg  = DIR_CONFIG.get(dir_raw, {"emoji": "⚪", "label": dir_raw.upper(), "arrow": "➡️"})
    kz_label = KZ_EMOJIS.get(kz_raw, f"🕐 {kz_raw.upper()}")
    tipo_lbl = TIPO_EMOJIS.get(tipo_raw, f"📊 {tipo_raw.upper()}")

    cal_emoji = "⭐⭐⭐" if calidad == "ALTA" else "⭐⭐" if calidad == "MEDIA" else "⭐"
    total_ops = ops_a + ops_l + ops_n

    msg = f"""
🎯 <b>SETUP DETECTADO — SmartFlow FUT {version}</b>
━━━━━━━━━━━━━━━━━━━━━
📌 <b>Par:</b> {par} ({contrato})
{dir_cfg['emoji']} <b>Dirección:</b> {dir_cfg['arrow']} {dir_cfg['label']}
🕐 <b>Kill Zone:</b> {kz_label}
📊 <b>Tipo:</b> {tipo_lbl}
📈 <b>Daily:</b> {daily}
💰 <b>Precio:</b> {precio}
🛑 <b>SL:</b> {sl}
━━━━━━━━━━━━━━━━━━━━━
💡 <b>CONTEXTO</b>
{cal_emoji} <b>Calidad:</b> {calidad}
📦 <b>FVG:</b> {fvg_src}
🕯️ <b>Cierre:</b> {"Fuerte ✅" if cf else "Débil ⚠️"}
🔬 <b>Vela tomadora:</b> {"Comprimida ✅" if v_comp else "Normal"}
🔬 <b>Vela víctima:</b> {"Robusta ✅" if v_rob else "Normal"}
📏 <b>Dist. objetivo:</b> {dist}
━━━━━━━━━━━━━━━━━━━━━
📊 <b>KZs del ciclo:</b> 🌏{ops_a} 🌍{ops_l} 🗽{ops_n} | Total: {total_ops} | Pend: {pend}
━━━━━━━━━━━━━━━━━━━━━
🤖 Bot de futuros. Independiente de forex.
🕒 {now}
""".strip()
    return msg


def format_ciclo(data: dict) -> str:
    par        = str(data.get("par", "N/A")).upper()
    contrato   = data.get("contrato", "N/A")
    dir_raw    = str(data.get("direccion", "")).lower()
    criterio   = data.get("criterio", "N/A")
    liq_high   = data.get("liq_high", "N/A")
    liq_low    = data.get("liq_low", "N/A")
    proyeccion = to_num(data.get("proyeccion"))
    fc         = data.get("fecha_ciclo", "N/A")

    dir_cfg = DIR_CONFIG.get(dir_raw, {"emoji": "⚪", "label": dir_raw.upper(), "arrow": "➡️"})

    lineas = [
        f"🔔 <b>CICLO DE INVERSIÓN ABIERTO — {par} ({contrato})</b>",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"{dir_cfg['emoji']} <b>Dirección:</b> {dir_cfg['arrow']} {dir_cfg['label']}",
        f"📊 <b>Criterio:</b> {criterio}",
        f"📈 <b>Liquidez:</b> H:{liq_high} L:{liq_low}",
    ]
    if proyeccion is not None and proyeccion > 0:
        lineas.append(f"🎯 <b>Proyección:</b> {proyeccion}")
    lineas.append("━━━━━━━━━━━━━━━━━━━━━")
    lineas.append(f"📅 <b>Fecha ciclo:</b> {fc}")
    return "\n".join(lineas)


def format_fin_dia(data: dict) -> str:
    par      = str(data.get("par", "N/A")).upper()
    contrato = data.get("contrato", "N/A")
    daily    = data.get("daily", "N/A")
    ops_a    = safe_int(data.get("ops_asia"))
    ops_l    = safe_int(data.get("ops_lon"))
    ops_n    = safe_int(data.get("ops_ny"))
    asia     = data.get("asia", "N/A")
    london   = data.get("london", "N/A")
    ny       = data.get("ny", "N/A")
    total    = ops_a + ops_l + ops_n
    now      = utc_now().strftime("%Y-%m-%d %H:%M UTC")

    msg = f"""
⏰ <b>FIN DEL CICLO DE INVERSIÓN</b>
━━━━━━━━━━━━━━━━━━━━━
📌 <b>Par:</b> {par} ({contrato})
📈 <b>Confirmación daily:</b> {daily}
━━━━━━━━━━━━━━━━━━━━━
📊 <b>Resumen del ciclo:</b>
🌏 Asia: {ops_a} entrada(s) — {asia}
🌍 London: {ops_l} entrada(s) — {london}
🗽 NY: {ops_n} entrada(s) — {ny}
📈 <b>Total operaciones:</b> {total}
━━━━━━━━━━━━━━━━━━━━━
🕒 {now}
""".strip()
    return msg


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
    if not validate_secret(request):
        return jsonify({"error": "Unauthorized"}), 401
    msg = ("🔔 <b>futures-signals — prueba de conexion</b>\n"
           "━━━━━━━━━━━━━━━━━━━━━\n"
           f"✅ Backend v{VERSION_BACKEND} activo.\n"
           f"📅 Dia de trading: {fecha_ciclo(int(utc_now().timestamp() * 1000))}\n"
           "🤖 Bot de futuros. Independiente de forex.")
    ok = send_telegram(msg)
    return (jsonify({"status": "ok"}), 200) if ok else (jsonify({"status": "error"}), 500)


@app.route("/webhook", methods=["POST"])
def webhook():
    if not validate_secret(request):
        logger.warning("Webhook rechazado: secret invalido.")
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(silent=True)
    if not data:
        try:
            data = json.loads(request.data.decode("utf-8"))
        except Exception:
            return jsonify({"error": "Invalid payload"}), 400

    tipo = data.get("tipo_msg")
    if tipo not in ("signal", "ciclo", "fin_dia"):
        logger.warning(f"tipo_msg invalido o ausente: {tipo!r}")
        return jsonify({"error": "tipo_msg invalido"}), 400

    if tipo == "signal":
        required = ["par", "contrato", "direccion", "kz", "tipo", "bar_time"]
    elif tipo == "ciclo":
        required = ["par", "direccion", "bar_time"]
    else:
        required = ["par"]

    faltantes = [f for f in required if not str(data.get(f) or "").strip()]
    if faltantes:
        logger.warning(f"Payload '{tipo}' rechazado (campos invalidos): {faltantes}")
        return jsonify({"error": f"Campos invalidos: {faltantes}"}), 400

    raw_json = json.dumps(data)

    if tipo == "signal":
        row = _insert_or_get_signal(data, raw_json)
        marcar = _marcar_notificado_signal
        mensaje = format_signal(data)
    elif tipo == "ciclo":
        row = _insert_or_get_ciclo(data, raw_json)
        marcar = _marcar_notificado_ciclo
        bar_time_ms = safe_int(data.get("bar_time"), 0) or None
        fc = fecha_ciclo(bar_time_ms) if bar_time_ms else None
        data["fecha_ciclo"] = fc.isoformat() if fc else "N/A"
        mensaje = format_ciclo(data)
    else:
        row = _insert_fin_dia(data, raw_json)
        marcar = _marcar_notificado_signal
        mensaje = format_fin_dia(data)

    if row is not None and row.get("notificado_at") is not None:
        return jsonify({"status": "duplicate"}), 200

    ok = send_telegram(mensaje)
    if not ok:
        return jsonify({"status": "error"}), 500

    if row is not None:
        marcar(row["id"])

    return jsonify({"status": "ok"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    logger.info(f"futures-signals v{VERSION_BACKEND} en puerto {port}...")
    app.run(host="0.0.0.0", port=port)
