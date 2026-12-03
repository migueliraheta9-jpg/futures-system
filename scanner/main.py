"""
scanner/ — Escáner de tomas de liquidez 1h y 4h (futuros CME).

Flujo:
  Pine (pine/scanner_v1.pine) → POST /webhook?key=SCANNER_SECRET → Postgres (scan_reportes)
  → consolidación por vela: espera a los 3 índices (máx. SCANNER_ESPERA_SEG) → Telegram.
  Encendido / apagado / dirección: comandos de texto en el chat de futuros → POST /telegram.

Independiente de signals/: no lee ni escribe sus tablas y no toca su código.
Solo comparte la Postgres (tablas propias scan_*) y el bot de Telegram (por referencia
de variables en Railway; este servicio es el único que recibe updates de ese bot).

Toma de máximo: la vela supera el máximo de la anterior y cierra por debajo de él.
Toma de mínimo: la vela perfora el mínimo de la anterior y cierra por encima de él.
Filtro: "compras" = solo tomas de mínimo · "ventas" = solo tomas de máximo · "ambas" = todo.
"""
import os
import re
import hmac
import json
import time
import logging
import threading
import unicodedata
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

import requests
import psycopg
from psycopg.rows import dict_row
from flask import Flask, request, jsonify

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN          = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID        = os.environ.get("TELEGRAM_CHAT_ID")
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
SCANNER_SECRET          = os.environ.get("SCANNER_SECRET", "")
DATABASE_URL            = os.environ.get("DATABASE_URL", "")
PUBLIC_DOMAIN           = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")

ESPERA_SEG         = int(os.environ.get("SCANNER_ESPERA_SEG", "90"))   # espera máx. por los 3 índices
INTERVALO_LOOP_SEG = 15                                                 # cada cuánto revisa velas vencidas
MAX_INTENTOS       = 5                                                  # reintentos de envío a Telegram
AVISO_SIN_REPORTE_MIN = 70                                              # "estado": alerta si un índice no reporta

VERSION_BACKEND = "1.0"
VERSION_SISTEMA = "scan-1.0"

LOCK_INIT = 742_001   # pg_advisory_xact_lock para init_db (2 workers arrancan a la vez)

_NY_TZ = ZoneInfo("America/New_York")
_SV_TZ = ZoneInfo("America/El_Salvador")


def _parse_indices(raw: str):
    """'YM:US30,MES:SP500,MNQ:US100' → [('YM','US30'), ...]. Raíz = syminfo.root del Pine."""
    out = []
    for item in raw.split(","):
        if ":" in item:
            raiz, nombre = item.split(":", 1)
            if raiz.strip() and nombre.strip():
                out.append((raiz.strip().upper(), nombre.strip()))
    return out


INDICES = _parse_indices(os.environ.get("SCANNER_INDICES", "YM:US30,MES:SP500,MNQ:US100"))

LADOS = {"max": {"max"}, "min": {"min"}, "ambos": {"max", "min"}, "no": set()}
PERMITIDOS = {"ambas": {"max", "min"}, "compras": {"min"}, "ventas": {"max"}}
NOMBRE_LADO = {"max": "máximo", "min": "mínimo"}
NOMBRE_DIR = {"ambas": "ambas", "compras": "compras (tomas de mínimo)", "ventas": "ventas (tomas de máximo)"}


# ═══ UTILIDADES ═══

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def safe_int(val, default=0):
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def to_num(v):
    """Numérico → Decimal; vacío / 'null' / basura → None."""
    if v is None:
        return None
    s = str(v).strip()
    if s == "" or s.lower() in ("null", "none", "nan", "n/a", "na"):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def to_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "si", "sí", "yes")


def norm_toma(v):
    """'max' | 'min' | 'ambos' | 'no' — cualquier otra cosa (incl. 'na') → None."""
    s = str(v or "").strip().lower()
    return s if s in LADOS else None


def fmt_nivel(d) -> str:
    if d is None:
        return "—"
    d = Decimal(d)
    if d == d.to_integral_value():
        return str(int(d))
    return f"{d:.2f}"


def fmt_horas(dt_utc: datetime) -> str:
    """'10:00 NY (09:00 SV)'"""
    return (f"{dt_utc.astimezone(_NY_TZ).strftime('%H:%M')} NY "
            f"({dt_utc.astimezone(_SV_TZ).strftime('%H:%M')} SV)")


def fmt_rango_1h(cierre_utc: datetime) -> str:
    """Vela de 1h con su rango, como la nombra TradingView (por apertura):
    '13:00–14:00 NY (12:00–13:00 SV)'."""
    apertura = cierre_utc - timedelta(hours=1)
    def r(tz):
        return f"{apertura.astimezone(tz).strftime('%H:%M')}–{cierre_utc.astimezone(tz).strftime('%H:%M')}"
    return f"{r(_NY_TZ)} NY ({r(_SV_TZ)} SV)"


def ms_a_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)


def normalizar_texto(t: str) -> str:
    """minúsculas, sin tildes, sin '/', espacios simples."""
    t = unicodedata.normalize("NFKD", t or "")
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.lower().replace("/", " ").strip()
    return re.sub(r"\s+", " ", t)


# ═══ DB ═══

def get_db_connection():
    if not DATABASE_URL:
        return None
    try:
        return psycopg.connect(DATABASE_URL, connect_timeout=10)
    except Exception as e:
        logger.error(f"Error conectando a DB: {e}")
        return None


def init_db():
    """Idempotente y 100% aditivo: solo CREATE ... IF NOT EXISTS de tablas propias scan_*.
    No toca signals ni ciclos."""
    if not DATABASE_URL:
        logger.warning("DATABASE_URL ausente — scanner sin persistencia.")
        return
    conn = get_db_connection()
    if not conn:
        logger.error("init_db: conexión falló.")
        return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s);", (LOCK_INIT,))
            cur.execute("""
                CREATE TABLE IF NOT EXISTS scan_reportes (
                    id            SERIAL PRIMARY KEY,
                    received_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
                    par           TEXT        NOT NULL,
                    contrato      TEXT,
                    version       TEXT,
                    bar_time_ms   BIGINT,
                    bar_close_ms  BIGINT      NOT NULL,
                    cierre_4h     BOOLEAN     NOT NULL DEFAULT false,
                    h1_toma       TEXT        NOT NULL,
                    h1_prev_hi    NUMERIC,
                    h1_prev_lo    NUMERIC,
                    h4_toma       TEXT,
                    h4_prev_hi    NUMERIC,
                    h4_prev_lo    NUMERIC,
                    close         NUMERIC,
                    raw_payload   JSONB,
                    UNIQUE (par, bar_close_ms)
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_scan_reportes_bar_close ON scan_reportes (bar_close_ms);")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS scan_sesiones (
                    id            SERIAL PRIMARY KEY,
                    iniciado_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
                    terminado_at  TIMESTAMPTZ,
                    direccion     TEXT        NOT NULL DEFAULT 'ambas'
                );
            """)
            # Como máximo UNA sesión activa (terminado_at NULL).
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_scan_sesion_activa
                ON scan_sesiones ((true)) WHERE terminado_at IS NULL;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS scan_envios (
                    bar_close_ms       BIGINT PRIMARY KEY,
                    primer_reporte_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                    procesado_at       TIMESTAMPTZ,
                    sesion_id          INTEGER,
                    enviado            BOOLEAN NOT NULL DEFAULT false,
                    cierre_4h          BOOLEAN,
                    n_reportes         INTEGER,
                    n_tomas_1h         INTEGER,
                    n_tomas_4h         INTEGER,
                    intentos           INTEGER NOT NULL DEFAULT 0,
                    error              TEXT,
                    mensaje            TEXT
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_scan_envios_pendientes ON scan_envios (primer_reporte_at) WHERE procesado_at IS NULL;")
        conn.commit()
        logger.info("init_db scanner OK (scan_reportes, scan_sesiones, scan_envios).")
    except Exception as e:
        logger.error(f"init_db scanner falló: {e}")
        conn.rollback()
    finally:
        conn.close()


def sesion_activa(cur):
    cur.execute("SELECT id, iniciado_at, direccion FROM scan_sesiones WHERE terminado_at IS NULL LIMIT 1;")
    return cur.fetchone()


# ═══ TELEGRAM ═══

def _tg(method: str, payload: dict):
    return requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}", json=payload, timeout=10)


def send_telegram(message: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("TELEGRAM_TOKEN o TELEGRAM_CHAT_ID no definidas.")
        return False
    try:
        r = _tg("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"})
        r.raise_for_status()
        logger.info("Mensaje enviado a Telegram.")
        return True
    except requests.exceptions.RequestException as e:
        logger.error(f"Error Telegram: {e}")
        return False


def validate_secret(req) -> bool:
    """FAIL-CLOSED. Llave por query ?key= (TradingView no manda headers) o header X-Scanner-Secret."""
    if not SCANNER_SECRET:
        logger.warning("SCANNER_SECRET no configurado — rechazo.")
        return False
    recibido = req.args.get("key", "") or req.headers.get("X-Scanner-Secret", "")
    return hmac.compare_digest(recibido, SCANNER_SECRET)


# ═══ MENSAJE CONSOLIDADO ═══

def _nivel(r, tf: str, lado: str):
    return r[f"{tf}_prev_hi"] if lado == "max" else r[f"{tf}_prev_lo"]


def _txt_lados(r, tf: str, lados: set) -> str:
    return " y ".join(f"{NOMBRE_LADO[l]} {fmt_nivel(_nivel(r, tf, l))}" for l in sorted(lados))


def linea_indice(nombre: str, r, permit: set):
    """Devuelve (texto, tomo_1h, tomo_4h) para un índice, ya filtrado por dirección."""
    if r is None:
        return f"⚠️ <b>{nombre}</b> · sin dato", False, False

    raw1 = LADOS.get(r["h1_toma"], set())
    s1 = raw1 & permit
    if r["cierre_4h"]:
        raw4 = LADOS.get(r["h4_toma"] or "no", set())
        s4 = raw4 & permit
    else:
        raw4, s4 = set(), set()

    if r["cierre_4h"]:
        comunes = s1 & s4
        if comunes:
            det = " y ".join(
                f"{NOMBRE_LADO[l]} (1h {fmt_nivel(_nivel(r, 'h1', l))} · 4h {fmt_nivel(_nivel(r, 'h4', l))})"
                for l in sorted(comunes))
            txt = f"⭐ <b>{nombre}</b> · COINCIDENCIA 1h+4h · {det}"
        elif s1 and s4:
            txt = f"🔀 <b>{nombre}</b> · 1h {_txt_lados(r, 'h1', s1)} · 4h {_txt_lados(r, 'h4', s4)}"
        elif s1:
            txt = f"✅ <b>{nombre}</b> · solo 1h · {_txt_lados(r, 'h1', s1)}"
        elif s4:
            txt = f"✅ <b>{nombre}</b> · solo 4h · {_txt_lados(r, 'h4', s4)}"
        else:
            txt = f"❌ <b>{nombre}</b> · sin toma" + (" en tu dirección" if (raw1 or raw4) else "")
    else:
        if s1:
            txt = f"✅ <b>{nombre}</b> · 1h · {_txt_lados(r, 'h1', s1)} (4h en curso)"
        else:
            txt = f"❌ <b>{nombre}</b> · sin toma" + (" en tu dirección" if raw1 else "")

    return txt, bool(s1), bool(s4)


def construir_mensaje(bar_close_ms: int, reportes: dict, direccion: str):
    """reportes: {par: fila}. Devuelve (texto, n_tomas_1h, n_tomas_4h, cierre_4h)."""
    permit = PERMITIDOS.get(direccion, PERMITIDOS["ambas"])
    cierre_4h = any(r["cierre_4h"] for r in reportes.values())
    total = len(INDICES)

    lineas, n1, n4 = [], 0, 0
    for par, nombre in INDICES:
        txt, t1, t4 = linea_indice(nombre, reportes.get(par), permit)
        lineas.append(txt)
        n1 += t1
        n4 += t4

    cierre = ms_a_dt(bar_close_ms)
    cab = f"🔎 <b>ESCÁNER</b> · vela 1h {fmt_rango_1h(cierre)}"
    if cierre_4h:
        cab += f" + 4h que cierra {cierre.astimezone(_NY_TZ).strftime('%H:%M')} NY"
    if n1 == 0 and n4 == 0:
        resumen = f"Sin tomas · 0/{total}"
    else:
        resumen = f"Toma en 1h: {n1}/{total}" + (f" · 4h: {n4}/{total}" if cierre_4h else "")
    partes = [cab, f"<b>{resumen}</b>"]
    if direccion != "ambas":
        partes.append(f"Filtro: {NOMBRE_DIR[direccion]}")
    partes.append("━━━━━━━━━━━━━━━━━━━━━")
    partes.extend(lineas)
    return "\n".join(partes), n1, n4, cierre_4h


# ═══ CONSOLIDACIÓN ═══

def intentar_consolidar(bar_close_ms: int, forzar: bool = False) -> str:
    """Reclama la vela (FOR UPDATE SKIP LOCKED) y, si ya están los 3 índices o venció la espera,
    la procesa: envía a Telegram si hay sesión activa; si no, solo la marca procesada.
    Devuelve un código de resultado (útil en logs/tests)."""
    conn = get_db_connection()
    if not conn:
        return "sin_db"
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""
                SELECT bar_close_ms, primer_reporte_at, intentos
                FROM scan_envios
                WHERE bar_close_ms = %s AND procesado_at IS NULL
                FOR UPDATE SKIP LOCKED;
            """, (bar_close_ms,))
            env = cur.fetchone()
            if not env:
                conn.rollback()
                return "ya_procesada_o_tomada"

            cur.execute("SELECT * FROM scan_reportes WHERE bar_close_ms = %s;", (bar_close_ms,))
            reportes = {r["par"]: r for r in cur.fetchall()}
            completos = all(par in reportes for par, _ in INDICES)
            vencido = (utc_now() - env["primer_reporte_at"]).total_seconds() >= ESPERA_SEG
            if not completos and not (forzar and vencido):
                conn.rollback()
                return "esperando"

            sesion = sesion_activa(cur)
            if sesion is None:
                cur.execute("""
                    UPDATE scan_envios SET procesado_at = now(), enviado = false, n_reportes = %s
                    WHERE bar_close_ms = %s;
                """, (len(reportes), bar_close_ms))
                conn.commit()
                return "apagado"

            texto, n1, n4, c4 = construir_mensaje(bar_close_ms, reportes, sesion["direccion"])
            if send_telegram(texto):
                cur.execute("""
                    UPDATE scan_envios
                    SET procesado_at = now(), enviado = true, sesion_id = %s, cierre_4h = %s,
                        n_reportes = %s, n_tomas_1h = %s, n_tomas_4h = %s, mensaje = %s, error = NULL
                    WHERE bar_close_ms = %s;
                """, (sesion["id"], c4, len(reportes), n1, n4, texto, bar_close_ms))
                conn.commit()
                return "enviado"

            intentos = env["intentos"] + 1
            agotado = intentos >= MAX_INTENTOS
            cur.execute("""
                UPDATE scan_envios
                SET intentos = %s, error = 'telegram', mensaje = %s,
                    procesado_at = CASE WHEN %s THEN now() ELSE NULL END
                WHERE bar_close_ms = %s;
            """, (intentos, texto, agotado, bar_close_ms))
            conn.commit()
            return "fallo_telegram"
    except Exception as e:
        logger.error(f"intentar_consolidar({bar_close_ms}) falló: {e}")
        conn.rollback()
        return "error"
    finally:
        conn.close()


def velas_vencidas() -> list:
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT bar_close_ms FROM scan_envios
                WHERE procesado_at IS NULL
                  AND primer_reporte_at <= now() - make_interval(secs => %s)
                ORDER BY bar_close_ms;
            """, (ESPERA_SEG,))
            return [r[0] for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"velas_vencidas falló: {e}")
        return []
    finally:
        conn.close()


def bucle_consolidacion():
    logger.info(f"Bucle de consolidación activo (cada {INTERVALO_LOOP_SEG}s, espera {ESPERA_SEG}s).")
    while True:
        time.sleep(INTERVALO_LOOP_SEG)
        try:
            for b in velas_vencidas():
                res = intentar_consolidar(b, forzar=True)
                logger.info(f"Vela {b} consolidada por tiempo: {res}")
        except Exception as e:
            logger.error(f"bucle_consolidacion: {e}")


# ═══ COMANDOS TELEGRAM ═══

RE_INICIAR = re.compile(
    r"^(iniciar|inicia|inicio|encender|enciende|activar|activa)( el)? (escaner|scanner|monitoreo)"
    r"(?: (compras?|ventas?|ambas|ambos|todo))?$")
RE_TERMINAR = re.compile(
    r"^(terminar|termina|termino|detener|deten|apagar|apaga|parar|para|finalizar|finaliza)( el)? (escaner|scanner|monitoreo)$")
RE_ESTADO = re.compile(r"^estado( del?)?( (escaner|scanner|monitoreo))?$")
RE_AYUDA = re.compile(r"^(ayuda|help|comandos)( (escaner|scanner))?$")

AYUDA = ("🔎 <b>Escáner — comandos</b>\n"
         "• <b>iniciar escáner</b> — reporta cada cierre de 1h (y 4h) desde ya\n"
         "• <b>iniciar escáner compras</b> / <b>ventas</b> — filtra por dirección\n"
         "• <b>terminar escáner</b> — lo apaga\n"
         "• <b>estado</b> — encendido/apagado y último reporte de cada índice")


def _dir_desde_texto(t):
    if not t:
        return "ambas"
    if t.startswith("compra"):
        return "compras"
    if t.startswith("venta"):
        return "ventas"
    return "ambas"


def cmd_iniciar(direccion: str) -> str:
    conn = get_db_connection()
    if not conn:
        return "⚠️ Escáner: sin base de datos, no pude encenderlo."
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("UPDATE scan_sesiones SET terminado_at = now() WHERE terminado_at IS NULL RETURNING id;")
            reemplazo = cur.fetchone() is not None
            cur.execute("INSERT INTO scan_sesiones (direccion) VALUES (%s) RETURNING iniciado_at;", (direccion,))
            ini = cur.fetchone()["iniciado_at"]
        conn.commit()
        extra = "\n(Reemplaza la sesión que estaba encendida.)" if reemplazo else ""
        return (f"🔎 <b>Escáner ENCENDIDO</b> · desde {fmt_horas(ini)}\n"
                f"Dirección: {NOMBRE_DIR[direccion]}\n"
                f"Te reporto cada cierre de 1h (y de 4h cuando coincide) hasta que escribas "
                f"<b>terminar escáner</b>.{extra}")
    except Exception as e:
        logger.error(f"cmd_iniciar: {e}")
        conn.rollback()
        return "⚠️ Escáner: error al encender. Revisa los logs."
    finally:
        conn.close()


def cmd_terminar() -> str:
    conn = get_db_connection()
    if not conn:
        return "⚠️ Escáner: sin base de datos."
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""
                UPDATE scan_sesiones SET terminado_at = now()
                WHERE terminado_at IS NULL
                RETURNING id, iniciado_at, terminado_at;
            """)
            s = cur.fetchone()
            if not s:
                conn.commit()
                return "El escáner ya estaba apagado."
            cur.execute("SELECT count(*) AS n FROM scan_envios WHERE sesion_id = %s AND enviado;", (s["id"],))
            n = cur.fetchone()["n"]
        conn.commit()
        mins = int((s["terminado_at"] - s["iniciado_at"]).total_seconds() // 60)
        return (f"⏹️ <b>Escáner APAGADO</b> · {fmt_horas(s['terminado_at'])}\n"
                f"Duración: {mins // 60}h {mins % 60}m · reportes enviados: {n}")
    except Exception as e:
        logger.error(f"cmd_terminar: {e}")
        conn.rollback()
        return "⚠️ Escáner: error al apagar. Revisa los logs."
    finally:
        conn.close()


def cmd_estado() -> str:
    conn = get_db_connection()
    if not conn:
        return "⚠️ Escáner: sin base de datos."
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            s = sesion_activa(cur)
            cur.execute("""
                SELECT DISTINCT ON (par) par, bar_close_ms, received_at
                FROM scan_reportes ORDER BY par, bar_close_ms DESC;
            """)
            ultimos = {r["par"]: r for r in cur.fetchall()}
        conn.rollback()
    finally:
        conn.close()

    if s:
        cab = f"🔎 Escáner <b>ENCENDIDO</b> desde {fmt_horas(s['iniciado_at'])} · dirección: {NOMBRE_DIR[s['direccion']]}"
    else:
        cab = "🔎 Escáner <b>APAGADO</b>"
    lineas = [cab, "Último reporte de TradingView por índice:"]
    for par, nombre in INDICES:
        u = ultimos.get(par)
        if not u:
            lineas.append(f"⚠️ {nombre}: nunca ha reportado")
            continue
        edad_min = int((utc_now() - u["received_at"]).total_seconds() // 60)
        marca = "⚠️" if edad_min > AVISO_SIN_REPORTE_MIN else "✅"
        lineas.append(f"{marca} {nombre}: vela {fmt_horas(ms_a_dt(u['bar_close_ms']))} · hace {edad_min} min")
    lineas.append("(Fuera de horario de CME es normal que no haya reportes.)")
    return "\n".join(lineas)


def procesar_comando(texto: str):
    t = normalizar_texto(texto)
    m = RE_INICIAR.match(t)
    if m:
        return cmd_iniciar(_dir_desde_texto(m.group(4)))
    if RE_TERMINAR.match(t):
        return cmd_terminar()
    if RE_ESTADO.match(t):
        return cmd_estado()
    if RE_AYUDA.match(t):
        return AYUDA
    return None   # cualquier otro texto se ignora en silencio


# ═══ ENDPOINTS ═══

@app.route("/health", methods=["GET"])
def health():
    db_ok, activo, direccion = False, False, None
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor(row_factory=dict_row) as cur:
                s = sesion_activa(cur)
                db_ok = True
                activo = s is not None
                direccion = s["direccion"] if s else None
        except Exception:
            pass
        finally:
            conn.close()
    return jsonify({
        "status": "online",
        "service": f"futures-scanner v{VERSION_BACKEND} ({VERSION_SISTEMA})",
        "db": "ok" if db_ok else "unavailable",
        "telegram": bool(TELEGRAM_TOKEN and TELEGRAM_CHAT_ID),
        "escaner_activo": activo,
        "direccion": direccion,
        "indices": [n for _, n in INDICES],
        "timestamp": utc_now().isoformat(),
    }), 200


@app.route("/webhook", methods=["POST"])
def webhook():
    if not validate_secret(request):
        logger.warning("Webhook rechazado: secret inválido.")
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json(silent=True)
    if not data:
        try:
            data = json.loads(request.data.decode("utf-8"))
        except Exception:
            return jsonify({"error": "Invalid payload"}), 400

    if data.get("tipo_msg") != "scan":
        return jsonify({"error": "tipo_msg invalido"}), 400

    par = str(data.get("par") or "").strip().upper()
    bar_close_ms = safe_int(data.get("bar_close"), 0)
    h1 = norm_toma(data.get("h1"))
    cierre_4h = to_bool(data.get("cierre_4h"))
    h4 = norm_toma(data.get("h4")) if cierre_4h else None
    if not par or not bar_close_ms or h1 is None or (cierre_4h and h4 is None):
        logger.warning(f"Reporte rechazado (campos inválidos): par={par!r} bar_close={bar_close_ms} h1={h1} h4={h4}")
        return jsonify({"error": "Campos invalidos"}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "DB no disponible"}), 503
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO scan_reportes (
                    par, contrato, version, bar_time_ms, bar_close_ms, cierre_4h,
                    h1_toma, h1_prev_hi, h1_prev_lo, h4_toma, h4_prev_hi, h4_prev_lo, close, raw_payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (par, bar_close_ms) DO NOTHING;
            """, (
                par, data.get("contrato"), data.get("version"), safe_int(data.get("bar_time"), 0) or None,
                bar_close_ms, cierre_4h, h1, to_num(data.get("h1_prev_hi")), to_num(data.get("h1_prev_lo")),
                h4, to_num(data.get("h4_prev_hi")), to_num(data.get("h4_prev_lo")), to_num(data.get("close")),
                json.dumps(data),
            ))
            nuevo = cur.rowcount == 1
            cur.execute("INSERT INTO scan_envios (bar_close_ms) VALUES (%s) ON CONFLICT (bar_close_ms) DO NOTHING;",
                        (bar_close_ms,))
        conn.commit()
    except Exception as e:
        logger.error(f"Error guardando reporte: {e}")
        conn.rollback()
        return jsonify({"error": "DB"}), 500
    finally:
        conn.close()

    if not nuevo:
        return jsonify({"status": "duplicate"}), 200

    res = intentar_consolidar(bar_close_ms, forzar=False)
    logger.info(f"Reporte {par} vela {bar_close_ms} guardado; consolidación: {res}")
    return jsonify({"status": "ok", "consolidacion": res}), 200


@app.route("/telegram", methods=["POST"])
def telegram_webhook():
    """Comandos de texto del chat de futuros. Siempre 200 (Telegram reintenta si no)."""
    recibido = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not TELEGRAM_WEBHOOK_SECRET or not hmac.compare_digest(recibido, TELEGRAM_WEBHOOK_SECRET):
        return jsonify({"error": "Unauthorized"}), 401

    upd = request.get_json(silent=True) or {}
    msg = upd.get("message") or {}
    if str((msg.get("chat") or {}).get("id")) != str(TELEGRAM_CHAT_ID):
        return jsonify({"status": "ignored"}), 200

    try:
        respuesta = procesar_comando(msg.get("text") or "")
    except Exception as e:
        logger.error(f"procesar_comando: {e}")
        respuesta = "⚠️ Escáner: error procesando el comando. Revisa los logs."
    if respuesta:
        send_telegram(respuesta)
    return jsonify({"status": "ok"}), 200


@app.route("/setup-telegram", methods=["POST"])
def setup_telegram():
    """Registra /telegram como webhook del bot (una vez). Protegido con SCANNER_SECRET.
    Devuelve el webhook anterior para dejar constancia de qué se reemplazó."""
    if not validate_secret(request):
        return jsonify({"error": "Unauthorized"}), 401
    if not (TELEGRAM_TOKEN and TELEGRAM_WEBHOOK_SECRET and PUBLIC_DOMAIN):
        return jsonify({"error": "Faltan TELEGRAM_TOKEN, TELEGRAM_WEBHOOK_SECRET o RAILWAY_PUBLIC_DOMAIN"}), 400
    try:
        antes = _tg("getWebhookInfo", {}).json().get("result", {})
        r = _tg("setWebhook", {
            "url": f"https://{PUBLIC_DOMAIN}/telegram",
            "secret_token": TELEGRAM_WEBHOOK_SECRET,
            "allowed_updates": ["message"],
            "drop_pending_updates": True,
        }).json()
        return jsonify({"webhook_anterior": antes.get("url") or "(ninguno)", "set_webhook": r}), 200
    except requests.exceptions.RequestException as e:
        logger.error(f"setup_telegram: {e}")
        return jsonify({"error": "telegram"}), 502


# ═══ ARRANQUE ═══

init_db()

if os.environ.get("SCANNER_DISABLE_LOOP", "") != "1":
    threading.Thread(target=bucle_consolidacion, name="consolidacion", daemon=True).start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    logger.info(f"futures-scanner v{VERSION_BACKEND} en puerto {port}...")
    app.run(host="0.0.0.0", port=port)
