"""Salud del monitoreo: avisa solo cuando lleva mucho sin poder consultar la DIAN."""
from datetime import datetime, timedelta, timezone

from dian_bot.health import Health, update

T0 = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def _rounds(h, outcomes, start=T0, step_min=5):
    """Aplica una secuencia de rondas; devuelve (estado, eventos emitidos)."""
    events = []
    for n, ok in enumerate(outcomes):
        h, ev = update(h, ok, start + timedelta(minutes=n * step_min))
        if ev:
            events.append(ev)
    return h, events


def test_exito_no_genera_evento():
    _, events = _rounds(Health(), [True, True])
    assert events == []


def test_fallos_cortos_no_avisan():
    _, events = _rounds(Health(), [False] * 20)  # 95 min de fallos
    assert events == []


def test_avisa_una_sola_vez_al_cumplir_dos_horas():
    h, events = _rounds(Health(), [False] * 40)  # 195 min de fallos
    assert events == ["down"]
    assert h.alerted is True


def test_un_exito_corta_la_racha():
    _, events = _rounds(Health(), [False] * 20 + [True] + [False] * 20)
    assert events == []


def test_avisa_cuando_se_recupera():
    h, events = _rounds(Health(), [False] * 30 + [True, True])
    assert events == ["down", "recovered"]
    assert h == Health(last_round=h.last_round)


def test_exito_sin_aviso_previo_no_avisa_recuperacion():
    _, events = _rounds(Health(), [False] * 3 + [True])
    assert events == []


def test_la_noche_o_el_fin_de_semana_no_cuentan_como_racha():
    h, _ = _rounds(Health(), [False] * 10)
    # Siguiente ronda 62 horas después (lunes 7am): racha nueva, no aviso inmediato.
    h, ev = update(h, False, T0 + timedelta(hours=62))
    assert ev is None
    assert h.fail_since == (T0 + timedelta(hours=62)).isoformat()


def test_estado_roundtrip_y_basura():
    h = Health(fail_since=T0.isoformat(), last_round=T0.isoformat(), alerted=True)
    assert Health.from_json(h.to_json()) == h
    assert Health.from_json("no es json") == Health()
    assert Health.from_json("") == Health()
