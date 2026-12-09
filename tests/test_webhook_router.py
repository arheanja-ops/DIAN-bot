"""Tests del router del webhook de Telegram en lambda_handler.

Verifican el ruteo de comandos y la validación del secret token, mockeando el
envío a Telegram y la auto-invocación (sin red ni AWS).
"""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lambda_handler as lh


@pytest.fixture(autouse=True)
def _mocks(monkeypatch):
    sent = []
    invoked = []

    async def fake_send(chat_id, text):
        sent.append((chat_id, text))

    monkeypatch.setattr(lh, "_send", fake_send)
    monkeypatch.setattr(lh, "_self_invoke_scrape", lambda categoria=None: invoked.append(True))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
    lh._sent = sent
    lh._invoked = invoked
    return sent, invoked


def _event(text, secret_header=None):
    ev = {
        "requestContext": {"http": {"method": "POST"}},
        "headers": {},
        "body": json.dumps({"message": {"text": text, "chat": {"id": 123}}}),
    }
    if secret_header is not None:
        ev["headers"]["x-telegram-bot-api-secret-token"] = secret_header
    return ev


def test_consultar_dispara_scrape_async(_mocks):
    sent, invoked = _mocks
    resp = lh._handle_webhook(_event("/consultar"))
    assert resp["statusCode"] == 200
    assert invoked == [True]  # se auto-invocó el scrape
    assert any("Consultando" in t for _, t in sent)


def test_consultar_con_categoria_valida(monkeypatch, _mocks):
    sent, _ = _mocks
    captured = {}
    monkeypatch.setattr(lh, "_self_invoke_scrape", lambda categoria=None: captured.setdefault("cat", categoria))
    lh._handle_webhook(_event("/consultar rut"))
    # Label REAL de la DIAN (con punto final, confirmado por el modo descubrimiento).
    assert captured["cat"] == "RUT y orientación TAC."


def test_categorias_usan_labels_reales(_mocks):
    # Todos los labels del mapeo deben terminar en punto (formato real de la DIAN)
    # y no deben existir los alias inválidos que se quitaron (aduanas, recaudo).
    assert all(v.endswith(".") for v in lh._CATEGORIAS.values())
    assert "aduanas" not in lh._CATEGORIAS
    assert "recaudo" not in lh._CATEGORIAS


def test_router_discover(monkeypatch):
    # Invocación directa {"action":"discover"} -> _run_discover.
    called = {}
    monkeypatch.setattr(lh, "_run_discover", lambda tp=None: called.setdefault("tp", tp) or {"statusCode": 200})
    monkeypatch.setattr(lh, "_load_secrets_from_ssm", lambda: None)
    lh.handler({"action": "discover", "tipo_persona": "Jurídica"}, None)
    assert called.get("tp") == "Jurídica"


def test_consultar_categoria_invalida_avisa(_mocks):
    sent, invoked = _mocks
    lh._handle_webhook(_event("/consultar noexiste"))
    assert any("No conozco" in t for _, t in sent)
    assert invoked == []  # no dispara scrape


def test_categorias_lista(_mocks):
    sent, _ = _mocks
    lh._handle_webhook(_event("/categorias"))
    assert any("Categorías consultables" in t for _, t in sent)


def test_ayuda_responde_help(_mocks):
    sent, _ = _mocks
    lh._handle_webhook(_event("/ayuda"))
    assert any("Comandos" in t for _, t in sent)


def test_comando_desconocido_responde_help(_mocks):
    sent, _ = _mocks
    lh._handle_webhook(_event("hola"))
    assert any("Comandos" in t for _, t in sent)


def test_secret_invalido_devuelve_403(monkeypatch, _mocks):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "esperado")
    resp = lh._handle_webhook(_event("/consultar", secret_header="incorrecto"))
    assert resp["statusCode"] == 403


def test_secret_valido_pasa(monkeypatch, _mocks):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "esperado")
    resp = lh._handle_webhook(_event("/ayuda", secret_header="esperado"))
    assert resp["statusCode"] == 200


def test_router_scrape_por_defecto(monkeypatch):
    # Evento sin marcadores de API Gateway -> acción scrape.
    called = {}
    monkeypatch.setattr(lh, "_run_scrape", lambda categoria=None, forced=False: called.setdefault("scrape", (categoria, forced)) or {"statusCode": 200})
    monkeypatch.setattr(lh, "_load_secrets_from_ssm", lambda: None)
    lh.handler({"action": "scrape"}, None)
    assert called.get("scrape") == (None, False)


def test_router_scrape_forced_desde_consultar(monkeypatch):
    # /consultar auto-invoca con forced=True -> el handler debe propagarlo
    # para que notifique siempre (haya o no citas).
    called = {}
    monkeypatch.setattr(lh, "_run_scrape", lambda categoria=None, forced=False: called.setdefault("scrape", (categoria, forced)) or {"statusCode": 200})
    monkeypatch.setattr(lh, "_load_secrets_from_ssm", lambda: None)
    lh.handler({"action": "scrape", "forced": True}, None)
    assert called.get("scrape") == (None, True)


def test_router_heartbeat(monkeypatch):
    # Los schedules de 7am/5pm invocan con action=heartbeat -> _run_heartbeat.
    called = {}
    monkeypatch.setattr(lh, "_run_heartbeat", lambda phase: called.setdefault("phase", phase) or {"statusCode": 200})
    monkeypatch.setattr(lh, "_load_secrets_from_ssm", lambda: None)
    lh.handler({"action": "heartbeat", "phase": "end"}, None)
    assert called.get("phase") == "end"


@pytest.mark.parametrize("text", ["/consultar", "/estado", "/ayuda"])
def test_chat_no_autorizado_se_ignora(monkeypatch, _mocks, text):
    sent, invoked = _mocks
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999")
    resp = lh._handle_webhook(_event(text))
    assert resp["statusCode"] == 200  # 200 para que Telegram no reintente
    assert sent == []
    assert invoked == []


def test_chat_extra_autorizado(monkeypatch, _mocks):
    sent, _ = _mocks
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999")
    monkeypatch.setenv("TELEGRAM_EXTRA_CHAT_IDS", "555, 123")
    lh._handle_webhook(_event("/ayuda"))
    assert [chat for chat, _ in sent] == ["123"]


def test_categorias_solo_ofrece_alias_que_existen(_mocks):
    import re

    sent, _ = _mocks
    lh._handle_webhook(_event("/categorias"))
    offered = [a for a in re.findall(r"`([^`]+)`", sent[0][1]) if not a.startswith("/")]
    assert offered
    assert [a for a in offered if a not in lh._CATEGORIAS] == []


@pytest.mark.parametrize("phase", ["start", "end"])
def test_heartbeat_dice_la_frecuencia_real(monkeypatch, phase):
    texts = []

    async def fake_send_all(cfg, text):
        texts.append(text)
        return 1

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setattr(lh, "_send_all", fake_send_all)
    lh._run_heartbeat(phase)
    assert "cada 5 min" in texts[0]
