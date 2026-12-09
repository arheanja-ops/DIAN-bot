"""Salud del monitoreo: detecta cuando el bot lleva demasiado sin poder consultar.

Lógica pura (sin red ni reloj propio). Una "racha" son rondas fallidas seguidas;
si pasa un hueco largo entre rondas (noche, fin de semana) la racha se reinicia
para no avisar el lunes por lo que pasó el viernes.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

ALERT_AFTER_MIN = 120
MAX_GAP_MIN = 30


@dataclass(frozen=True)
class Health:
    fail_since: str | None = None  # inicio de la racha de fallos actual
    last_round: str | None = None  # última ronda registrada
    alerted: bool = False  # ya se avisó de esta racha

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> "Health":
        try:
            data = json.loads(raw)
            return cls(
                fail_since=data.get("fail_since"),
                last_round=data.get("last_round"),
                alerted=bool(data.get("alerted", False)),
            )
        except (ValueError, TypeError, AttributeError):
            return cls()


def update(
    h: Health,
    ok: bool,
    now: datetime,
    *,
    alert_after_min: int = ALERT_AFTER_MIN,
    max_gap_min: int = MAX_GAP_MIN,
) -> tuple[Health, str | None]:
    """Registra una ronda. Devuelve (estado nuevo, evento) con evento en
    {None, "down", "recovered"}."""
    fail_since, alerted = h.fail_since, h.alerted
    if h.last_round and now - datetime.fromisoformat(h.last_round) > timedelta(minutes=max_gap_min):
        fail_since, alerted = None, False  # hueco largo: racha nueva

    if ok:
        event = "recovered" if alerted else None
        return Health(last_round=now.isoformat()), event

    if fail_since is None:
        fail_since = now.isoformat()
    event = None
    if not alerted and now - datetime.fromisoformat(fail_since) >= timedelta(minutes=alert_after_min):
        alerted, event = True, "down"
    return Health(fail_since=fail_since, last_round=now.isoformat(), alerted=alerted), event
