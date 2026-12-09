"""/consultar debe recibir siempre una respuesta, también si el scrape falla.

Usa un proceso hijo real (fork); solo se reemplazan el scraper y Telegram.
"""
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dian_bot.main as bot_main
import lambda_handler as lh
from dian_bot.config import Config


@pytest.fixture
def sent(monkeypatch):
    messages = []

    async def fake_send_all(cfg, text):
        messages.append(text)
        return 1

    base = Config(telegram_token="t", telegram_chat_id="123", scrape_budget_s=1)
    monkeypatch.setattr(Config, "from_env", classmethod(lambda cls: replace(base)))
    monkeypatch.setattr(lh, "_send_all", fake_send_all)
    return messages


def _hang(monkeypatch):
    async def run_once(cfg):
        time.sleep(30)

    monkeypatch.setattr(bot_main, "run_once", run_once)


def _crash(monkeypatch):
    async def run_once(cfg):
        raise RuntimeError("chromium no arrancó")

    monkeypatch.setattr(bot_main, "run_once", run_once)


@pytest.mark.parametrize("failure", [_hang, _crash])
def test_consulta_a_demanda_avisa_si_el_scrape_falla(monkeypatch, sent, failure):
    failure(monkeypatch)
    lh._run_scrape(forced=True)
    assert len(sent) == 1
    assert "no pude verificar" in sent[0]


@pytest.mark.parametrize("failure", [_hang, _crash])
def test_cron_no_avisa_si_el_scrape_falla(monkeypatch, sent, failure):
    failure(monkeypatch)
    lh._run_scrape()
    assert sent == []


def test_consulta_exitosa_no_envia_aviso_de_error(monkeypatch, sent):
    async def run_once(cfg):
        return True

    monkeypatch.setattr(bot_main, "run_once", run_once)
    assert lh._run_scrape(forced=True)["notified"] is True
    assert sent == []


def test_respuesta_nombra_la_categoria_consultada(monkeypatch, sent, tmp_path):
    seen = tmp_path / "servicio.txt"

    async def run_once(cfg):
        seen.write_text(cfg.servicio, encoding="utf-8")
        return True

    monkeypatch.setattr(bot_main, "run_once", run_once)
    lh._run_scrape("RUT y orientación TAC.", forced=True)
    assert seen.read_text(encoding="utf-8") == "RUT y orientación TAC"
