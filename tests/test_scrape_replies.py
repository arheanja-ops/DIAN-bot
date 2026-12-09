"""/consultar debe recibir siempre una respuesta, también si el scrape falla.

Usa un proceso hijo real (fork); solo se reemplazan el scraper, la medición de
latencia de la DIAN, el estado de salud y Telegram.
"""
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dian_bot.main as bot_main
import dian_bot.precheck as precheck
import lambda_handler as lh
from dian_bot.config import Config
from dian_bot.health import Health
from dian_bot.main import RunResult


@pytest.fixture
def sent(monkeypatch):
    messages = []

    async def fake_send_all(cfg, text):
        messages.append(text)
        return 1

    base = Config(telegram_token="t", telegram_chat_id="123", scrape_budget_s=1)
    monkeypatch.setattr(Config, "from_env", classmethod(lambda cls: replace(base)))
    monkeypatch.setattr(lh, "_send_all", fake_send_all)
    monkeypatch.setattr(precheck, "measure_latency", lambda url, timeout_s: 0.2)
    return messages


@pytest.fixture
def health(monkeypatch):
    store = {"h": Health()}
    monkeypatch.setattr(lh, "_health_load", lambda: store["h"])
    monkeypatch.setattr(lh, "_health_save", lambda h: store.__setitem__("h", h))
    return store


def _hang(monkeypatch):
    async def run_check(cfg):
        time.sleep(30)

    monkeypatch.setattr(bot_main, "run_check", run_check)


def _crash(monkeypatch):
    async def run_check(cfg):
        raise RuntimeError("chromium no arrancó")

    monkeypatch.setattr(bot_main, "run_check", run_check)


def _scrape_falla(monkeypatch):
    async def run_check(cfg):
        return RunResult(scraped=False, notified=False)

    monkeypatch.setattr(bot_main, "run_check", run_check)


def _ok(monkeypatch, notified=True):
    async def run_check(cfg):
        return RunResult(scraped=True, notified=notified)

    monkeypatch.setattr(bot_main, "run_check", run_check)


@pytest.mark.parametrize("failure", [_hang, _crash])
def test_consulta_a_demanda_avisa_si_el_scrape_falla(monkeypatch, sent, health, failure):
    failure(monkeypatch)
    lh._run_scrape(forced=True)
    assert len(sent) == 1
    assert "no pude verificar" in sent[0]


@pytest.mark.parametrize("failure", [_hang, _crash])
def test_cron_no_avisa_si_el_scrape_falla(monkeypatch, sent, health, failure):
    failure(monkeypatch)
    lh._run_scrape()
    assert sent == []


def test_consulta_exitosa_no_envia_aviso_de_error(monkeypatch, sent, health):
    _ok(monkeypatch)
    assert lh._run_scrape(forced=True)["notified"] is True
    assert sent == []


def test_respuesta_nombra_la_categoria_consultada(monkeypatch, sent, health, tmp_path):
    seen = tmp_path / "servicio.txt"

    async def run_check(cfg):
        seen.write_text(cfg.servicio, encoding="utf-8")
        return RunResult(scraped=True, notified=True)

    monkeypatch.setattr(bot_main, "run_check", run_check)
    lh._run_scrape("RUT y orientación TAC.", forced=True)
    assert seen.read_text(encoding="utf-8") == "RUT y orientación TAC"


# ---- DIAN lenta: no se abre el navegador ----

@pytest.fixture
def dian_lenta(monkeypatch, tmp_path):
    marker = tmp_path / "navegador_abierto"

    async def run_check(cfg):
        marker.write_text("x")
        return RunResult(scraped=True, notified=False)

    monkeypatch.setattr(bot_main, "run_check", run_check)
    monkeypatch.setattr(precheck, "measure_latency", lambda url, timeout_s: None)
    return marker


def test_dian_lenta_no_abre_el_navegador(sent, health, dian_lenta):
    result = lh._run_scrape()
    assert not dian_lenta.exists()
    assert result["skipped"] is True


def test_dian_lenta_en_consulta_a_demanda_lo_dice(sent, health, dian_lenta):
    lh._run_scrape(forced=True)
    assert len(sent) == 1
    assert "lenta" in sent[0]


def test_dian_lenta_en_el_cron_no_avisa_cada_ronda(sent, health, dian_lenta):
    lh._run_scrape()
    assert sent == []


# ---- salud del monitoreo (solo rondas del cron) ----

def test_ronda_exitosa_registra_el_ultimo_intento(monkeypatch, sent, health):
    _ok(monkeypatch, notified=False)
    lh._run_scrape()
    assert health["h"].last_round is not None
    assert health["h"].fail_since is None


def test_ronda_fallida_empieza_una_racha(monkeypatch, sent, health):
    _scrape_falla(monkeypatch)
    lh._run_scrape()
    assert health["h"].fail_since is not None


def test_consulta_a_demanda_no_toca_la_salud(monkeypatch, sent, health):
    _scrape_falla(monkeypatch)
    lh._run_scrape(forced=True)
    assert health["h"] == Health()


def _racha(horas):
    now = datetime.now(timezone.utc)
    return Health(
        fail_since=(now - timedelta(hours=horas)).isoformat(),
        last_round=(now - timedelta(minutes=5)).isoformat(),
    )


def test_avisa_si_lleva_dos_horas_sin_poder_consultar(monkeypatch, sent, health):
    _scrape_falla(monkeypatch)
    health["h"] = _racha(3)
    lh._run_scrape()
    assert len(sent) == 1
    assert "sin poder consultar" in sent[0]
    assert health["h"].alerted is True


def test_avisa_cuando_la_dian_se_recupera(monkeypatch, sent, health):
    _ok(monkeypatch, notified=False)
    health["h"] = replace(_racha(3), alerted=True)
    lh._run_scrape()
    assert len(sent) == 1
    assert "volví" in sent[0].lower()
    assert health["h"].alerted is False


def test_error_guardando_la_salud_no_rompe_la_ronda(monkeypatch, sent, health):
    _ok(monkeypatch)

    def boom(h):
        raise RuntimeError("ssm caído")

    monkeypatch.setattr(lh, "_health_save", boom)
    assert lh._run_scrape()["notified"] is True
