"""Pre-chequeo: ¿la DIAN responde en un tiempo razonable?

El sitio de agendamiento a veces tarda 30 s en contestar cada petición. En ese
estado el scrape completo no cabe en el presupuesto y solo gasta cómputo, así que
se mide primero con una petición HTTP simple (sin navegador).
"""
from __future__ import annotations

import time
import urllib.request

_UA = "Mozilla/5.0 (compatible; dian-bot-precheck)"


def measure_latency(url: str, timeout_s: float) -> float | None:
    """Segundos hasta recibir los encabezados de respuesta, o None si el sitio
    tarda más de `timeout_s`, devuelve error o no es alcanzable."""
    start = time.monotonic()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=timeout_s):
            pass  # basta con los encabezados; no se descarga el cuerpo
    except Exception:  # noqa: BLE001 - timeout, DNS, HTTP 5xx: todo significa "no usable"
        return None
    elapsed = time.monotonic() - start
    return elapsed if elapsed <= timeout_s else None
