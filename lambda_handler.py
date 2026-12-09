"""Handler de AWS Lambda para el bot DIAN.

Una sola Lambda con router por tipo de evento:

- **EventBridge Scheduler** (o invocación directa con {"action":"scrape"}):
  ejecuta el scraping y notifica según NOTIFY_MODE.
- **API Gateway** (webhook de Telegram): parsea el comando del mensaje y
  responde. `/consultar` dispara un scrape asíncrono (auto-invoca esta misma
  Lambda con action=scrape) para no exceder el timeout del webhook.

Los secretos (token/chat_id) se leen de SSM Parameter Store en Lambda, con
fallback a variables de entorno para pruebas locales.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import replace

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger("dian_bot.lambda")


def _load_secrets_from_ssm() -> None:
    token_param = os.getenv("SSM_TOKEN_PARAM")
    chat_param = os.getenv("SSM_CHAT_ID_PARAM")
    if not (token_param or chat_param):
        return
    import boto3

    ssm = boto3.client("ssm")

    def _get(name: str) -> str:
        return ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]

    if token_param and not os.getenv("TELEGRAM_BOT_TOKEN"):
        os.environ["TELEGRAM_BOT_TOKEN"] = _get(token_param)
    if chat_param and not os.getenv("TELEGRAM_CHAT_ID"):
        os.environ["TELEGRAM_CHAT_ID"] = _get(chat_param)

    secret_param = os.getenv("SSM_WEBHOOK_SECRET_PARAM")
    if secret_param and not os.getenv("TELEGRAM_WEBHOOK_SECRET"):
        try:
            os.environ["TELEGRAM_WEBHOOK_SECRET"] = _get(secret_param)
        except Exception:  # noqa: BLE001 - si no está, el webhook queda sin validar
            log.warning("No se pudo leer el webhook secret de SSM")


# --------------------------- acción: scraping ---------------------------

def _run_scrape(categoria: str | None = None, forced: bool = False) -> dict:
    from dian_bot.config import Config

    cfg = Config.from_env()
    overrides = {}
    if categoria:
        # Override puntual de la categoría para consultas a demanda.
        overrides["categoria"] = categoria
        # `servicio` es el nombre que muestran los mensajes.
        overrides["servicio"] = categoria.rstrip(".")
    if forced:
        # Consulta a demanda (/consultar): SIEMPRE responde el resultado, haya
        # o no citas. El only_hits es solo para el cron automático (no spamear).
        overrides["notify_mode"] = "always"
    if overrides:
        cfg = replace(cfg, **overrides)

    # Pre-chequeo barato (sin navegador): si la DIAN tarda más de unos segundos en
    # responder, el scrape completo no cabe en el presupuesto y solo gastaría cómputo.
    from dian_bot.precheck import measure_latency

    if measure_latency(cfg.url, cfg.precheck_timeout_s) is None:
        log.warning("DIAN lenta o caída (> %ss en responder); se salta la ronda", cfg.precheck_timeout_s)
        if forced:
            from dian_bot.notifier import build_slow_message

            asyncio.run(_send_all(cfg, build_slow_message(cfg.precheck_timeout_s)))
        else:
            _track_health(cfg, ok=False)
        return {"statusCode": 200, "notified": False, "skipped": True}

    # El scrape corre en un PROCESO HIJO matable. Con Chromium --single-process,
    # un cuelgue del navegador NO lo cortan ni el timeout de Playwright ni
    # asyncio.wait_for (cancelación cooperativa sobre un transporte CDP muerto).
    # El proceso padre nunca se bloquea, así que puede matar al hijo a los budget
    # segundos de forma garantizada. Ver docs/PLAN-AMPLIACION.md.
    #
    # El resultado se pasa por ARCHIVO en /tmp (no multiprocessing.Queue): las
    # Queue usan semáforos POSIX en /dev/shm, que NO existe en Lambda -> FileNotFoundError.
    import multiprocessing as mp

    result_path = "/tmp/scrape_result.json"
    try:
        os.remove(result_path)
    except OSError:
        pass

    ctx = mp.get_context("fork")
    proc = ctx.Process(target=_scrape_child, args=(cfg, result_path))
    proc.start()
    proc.join(cfg.scrape_budget_s)
    timed_out = proc.is_alive()
    if timed_out:
        log.warning("scrape excedió %ss; matando proceso hijo", cfg.scrape_budget_s)
        proc.terminate()
        proc.join(5)
        if proc.is_alive():
            proc.kill()

    result: dict = {}
    if not timed_out:
        try:
            with open(result_path) as fh:
                result = json.load(fh)
        except (OSError, ValueError):
            pass

    # Si el hijo murió o falló, no alcanzó a responder: /consultar se avisa desde acá.
    if forced and not result.get("completed"):
        from dian_bot.notifier import build_error_message

        detail = "la DIAN tardó demasiado" if timed_out else "falló el navegador"
        asyncio.run(_send_all(cfg, build_error_message(detail)))

    if not forced:
        _track_health(cfg, ok=bool(result.get("scraped")))

    response = {"statusCode": 200, "notified": bool(result.get("notified"))}
    if timed_out:
        response["timedOut"] = True
    return response


def _scrape_child(cfg, result_path: str) -> None:
    """Corre en el proceso hijo: ejecuta el scrape+notificación y escribe el
    resultado a un archivo en /tmp. Si falla, deja completed=False (el padre no
    se bloquea). No usa Queue/semáforos (no hay /dev/shm en Lambda)."""
    from dian_bot.main import run_check

    notified = False
    completed = False
    scraped = False
    try:
        outcome = asyncio.run(run_check(cfg))
        notified, scraped = bool(outcome.notified), bool(outcome.scraped)
        completed = True
    except Exception as e:  # noqa: BLE001 - el hijo nunca debe tumbar al padre
        log.error("scrape hijo falló: %s", e)
    try:
        with open(result_path, "w") as fh:
            json.dump({"notified": notified, "completed": completed, "scraped": scraped}, fh)
    except OSError:
        pass


# ------------------- salud del monitoreo (alerta tras horas sin consultar) -------------------

def _health_load():
    from dian_bot.health import Health

    param = os.getenv("SSM_HEALTH_PARAM")
    if not param:
        return Health()
    import boto3

    value = boto3.client("ssm").get_parameter(Name=param)["Parameter"]["Value"]
    return Health.from_json(value)


def _health_save(h) -> None:
    param = os.getenv("SSM_HEALTH_PARAM")
    if not param:
        return
    import boto3

    boto3.client("ssm").put_parameter(Name=param, Value=h.to_json(), Type="String", Overwrite=True)


def _track_health(cfg, ok: bool) -> None:
    """Registra el resultado de una ronda del cron y avisa si cambia el estado.
    Nunca debe tumbar la ronda: cualquier error se registra y se ignora."""
    from datetime import datetime, timezone

    from dian_bot.health import update
    from dian_bot.notifier import build_down_message, build_recovered_message

    try:
        h, event = update(_health_load(), ok, datetime.now(timezone.utc))
        _health_save(h)
        if event == "down":
            asyncio.run(_send_all(cfg, build_down_message()))
        elif event == "recovered":
            asyncio.run(_send_all(cfg, build_recovered_message()))
    except Exception as e:  # noqa: BLE001
        log.warning("No se pudo registrar la salud del monitoreo: %s", type(e).__name__)


# --------------------------- acción: discover ----------------------------

def _run_discover(tipo_persona: str | None = None) -> dict:
    """Lista los trámites/categorías reales que la DIAN ofrece ahora mismo.
    No agenda ni notifica; sirve para configurar multi-trámite sin adivinar labels.
    """
    from dian_bot.config import Config
    from dian_bot.scraper import discover

    cfg = Config.from_env()
    if tipo_persona:
        cfg = replace(cfg, tipo_persona=tipo_persona)
    result = asyncio.run(discover(cfg))
    log.info("discover result: %s", json.dumps(result, ensure_ascii=False))
    return {"statusCode": 200, "discover": result}


# --------------------------- acción: heartbeat ---------------------------

def _run_heartbeat(phase: str) -> dict:
    """Mensaje de inicio/fin de la jornada de monitoreo (no scrapea).

    phase='start' -> aviso de que empezó el monitoreo (7:00).
    phase='end'   -> aviso de que terminó por hoy (17:00).
    """
    from dian_bot.config import Config

    cfg = Config.from_env()
    if phase == "end":
        text = (
            "🌙 *Monitoreo DIAN finalizado por hoy*\n"
            "Revisé citas de devolución IVA cada 5 min (7am–5pm). "
            "Mañana L-V vuelvo a las 7am. Si aparecieron citas, ya te avisé. "
            "Igual podés usar `/consultar` cuando quieras."
        )
    else:
        text = (
            "☀️ *Monitoreo DIAN iniciado*\n"
            "Voy a revisar citas de *devolución IVA* (Videoatención) cada 5 min "
            "hasta las 5pm. Te aviso apenas aparezca un cupo."
        )
    sent = asyncio.run(_send_all(cfg, text))
    return {"statusCode": 200, "sent": sent}


async def _send_all(cfg, text: str) -> int:
    from dian_bot.notifier import notify

    return await notify(cfg.telegram_token, cfg.all_chat_ids, text)


# --------------------------- acción: webhook ---------------------------

# Categorías consultables por comando (mapa: alias en minúscula -> nombre real
# del combo Categorias en la DIAN). El cron automático solo usa "Devoluciones".
_CATEGORIAS = {
    "devoluciones": "Devoluciones.",
    "devolucion": "Devoluciones.",
    "iva": "Devoluciones.",
    "rut": "RUT y orientación TAC.",
    "cobranzas": "Cobranzas.",
    "defensoria": "Defensoría.",
    "conferencias": "Conferencias o capacitaciones.",
    "naf": "Autogestión servicios en línea con NAF.",
    "inconsistencias": "Inconsistencias Grandes Contribuyentes.",
}

_HELP = (
    "🤖 *Bot de citas DIAN*\n\n"
    "*Comandos:*\n"
    "• `/consultar` — revisa YA citas de *devolución IVA*\n"
    "• `/consultar <categoría>` — revisa otra categoría\n"
    "   ej: `/consultar rut`, `/consultar cobranzas`\n"
    "• `/categorias` — lista lo que puedo consultar\n"
    "• `/estado` — última consulta\n"
    "• `/ayuda` — este mensaje\n\n"
    "_Automático (cron): solo devolución IVA, L-V 7am-5pm._\n"
    "_El resto es a demanda, cuando quieras._"
)

_CATEGORIAS_MSG = "📋 *Categorías consultables:*\n" + "\n".join(
    f"• `{alias}`" for alias in ["devoluciones", "rut", "cobranzas", "defensoria",
                                  "conferencias", "naf", "inconsistencias"]
) + "\n\nUsa: `/consultar <categoría>`"


async def _send(chat_id: str, text: str) -> None:
    from telegram import Bot
    from telegram.constants import ParseMode

    bot = Bot(token=os.environ["TELEGRAM_BOT_TOKEN"])
    async with bot:
        await bot.send_message(
            chat_id=chat_id, text=text, parse_mode=ParseMode.MARKDOWN,
            disable_web_page_preview=True,
        )


def _self_invoke_scrape(categoria: str | None = None) -> None:
    """Auto-invoca esta Lambda en modo async para hacer el scrape sin bloquear
    el webhook. Puede pasar una categoría a consultar (default: la del cron)."""
    import boto3

    payload = {"action": "scrape", "forced": True}
    if categoria:
        payload["categoria"] = categoria
    boto3.client("lambda").invoke(
        FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"],
        InvocationType="Event",
        Payload=json.dumps(payload).encode(),
    )


def _allowed_chats() -> set[str]:
    ids = [os.getenv("TELEGRAM_CHAT_ID", ""), *os.getenv("TELEGRAM_EXTRA_CHAT_IDS", "").split(",")]
    return {i.strip() for i in ids if i.strip()}


def _handle_webhook(event: dict) -> dict:
    # Validar el secret token del webhook de Telegram (anti-spoofing).
    expected = os.getenv("TELEGRAM_WEBHOOK_SECRET")
    if expected:
        headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
        got = headers.get("x-telegram-bot-api-secret-token")
        if got != expected:
            log.warning("Webhook con secret inválido")
            return {"statusCode": 403, "body": "forbidden"}

    body = event.get("body") or "{}"
    try:
        update = json.loads(body)
    except json.JSONDecodeError:
        return {"statusCode": 200, "body": "ok"}  # ignora ruido

    msg = update.get("message") or update.get("edited_message") or {}
    text = (msg.get("text") or "").strip().lower()
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    # El secret solo prueba que viene de Telegram, no quién escribe.
    if chat_id not in _allowed_chats():
        log.warning("Mensaje de un chat no autorizado; se ignora")
        return {"statusCode": 200, "body": "ok"}

    if text.startswith("/consultar"):
        # /consultar [categoria]  -> default: devolución IVA (la del cron)
        parts = text.split(maxsplit=1)
        categoria = None
        etiqueta = "devolución IVA"
        if len(parts) > 1:
            alias = parts[1].strip().lower()
            categoria = _CATEGORIAS.get(alias)
            if categoria is None:
                asyncio.run(_send(
                    chat_id,
                    f"❓ No conozco la categoría '{alias}'. Usa /categorias para ver las opciones.",
                ))
                return {"statusCode": 200, "body": "ok"}
            etiqueta = categoria
        asyncio.run(_send(chat_id, f"🔎 Consultando *{etiqueta}* en la DIAN, te aviso en unos segundos…"))
        _self_invoke_scrape(categoria)
    elif text.startswith("/categorias"):
        asyncio.run(_send(chat_id, _CATEGORIAS_MSG))
    elif text.startswith("/estado"):
        asyncio.run(_send(chat_id, _estado_text()))
    else:  # /ayuda, /start o cualquier otra cosa
        asyncio.run(_send(chat_id, _HELP))

    return {"statusCode": 200, "body": "ok"}


def _estado_text() -> str:
    """Lee el último estado persistido (si existe en /tmp) para /estado."""
    import json as _json
    from pathlib import Path

    p = Path(os.getenv("STATE_PATH", "/tmp/last.json"))
    if not p.exists():
        return "ℹ️ Aún no hay una consulta registrada en esta instancia."
    try:
        d = _json.loads(p.read_text(encoding="utf-8"))
        estado = "hay citas ✅" if d.get("available") else "sin citas"
        return f"📊 Última consulta: {estado}\n_{d.get('checked_at', '')}_"
    except (ValueError, OSError):
        return "ℹ️ No pude leer el último estado."


# --------------------------- router ---------------------------

def handler(event, context):
    _load_secrets_from_ssm()

    # API Gateway (webhook): el evento trae 'requestContext'/'body'.
    if isinstance(event, dict) and (
        "requestContext" in event or "rawPath" in event or "httpMethod" in event
    ):
        return _handle_webhook(event)

    # Heartbeat de inicio/fin de jornada (schedules 7:00 y 17:00 L-V).
    if isinstance(event, dict) and event.get("action") == "heartbeat":
        return _run_heartbeat(event.get("phase", "start"))

    # Descubrimiento: lista los trámites/categorías reales que ofrece la DIAN ahora.
    # Invocación directa: {"action":"discover"} (opcional "tipo_persona").
    if isinstance(event, dict) and event.get("action") == "discover":
        return _run_discover(event.get("tipo_persona"))

    # Por defecto (EventBridge / invocación directa): scraping.
    # forced=True viene de /consultar (a demanda) -> notifica siempre.
    categoria = event.get("categoria") if isinstance(event, dict) else None
    forced = bool(event.get("forced")) if isinstance(event, dict) else False
    return _run_scrape(categoria, forced=forced)
