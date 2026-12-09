"""El pre-chequeo mide cuánto tarda la DIAN en responder, sin abrir un navegador."""
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from dian_bot.precheck import measure_latency


@pytest.fixture
def server():
    delay = {"s": 0.0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(delay["s"])
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/", delay
    srv.shutdown()


def test_sitio_rapido_devuelve_la_latencia(server):
    url, _ = server
    latency = measure_latency(url, timeout_s=2)
    assert latency is not None and latency < 1


def test_sitio_lento_devuelve_none(server):
    url, delay = server
    delay["s"] = 1.5
    assert measure_latency(url, timeout_s=0.3) is None


def test_sitio_caido_devuelve_none():
    assert measure_latency("http://127.0.0.1:9/", timeout_s=1) is None
