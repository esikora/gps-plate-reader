"""OllamaClient against a fake /api/chat that streams NDJSON like Ollama."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from gps_plate_reader.vlm import OllamaClient, OllamaError


def _serve(lines: list[dict], status: int = 200, body_after: bytes = b""):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.end_headers()
            for line in lines:
                self.wfile.write(json.dumps(line).encode() + b"\n")
            self.wfile.write(body_after)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    return OllamaClient(f"http://127.0.0.1:{server.server_port}", timeout=10)


def _chunk(text, done=False, **extra):
    return {"message": {"role": "assistant", "content": text}, "done": done, **extra}


def test_stream_is_collected_into_one_answer():
    client = _serve([_chunk("Breite: "), _chunk("54°05'"),
                     _chunk("", True, done_reason="stop", eval_count=3, prompt_eval_count=900)])
    text, stats = client.chat("m", "read", b"jpeg")
    assert text == "Breite: 54°05'"
    assert stats["eval_count"] == 3 and stats["prompt_eval_count"] == 900
    assert stats["done_reason"] == "stop"


def test_abort_mid_stream_keeps_the_partial_answer():
    client = _serve([_chunk("ROSTOCK KONTROLLPUNKT "), _chunk("ROSTOCK KONTROLLPUNKT "),
                     {"error": "prediction aborted, token repeat limit reached"}])
    with pytest.raises(OllamaError, match="repeat limit") as exc:
        client.chat("m", "read", b"jpeg")
    assert exc.value.details["content"] == "ROSTOCK KONTROLLPUNKT ROSTOCK KONTROLLPUNKT "


def test_http_error_before_any_answer():
    client = _serve([], status=500, body_after=b'{"error":"model failed to load"}')
    with pytest.raises(OllamaError, match="HTTP 500") as exc:
        client.chat("m", "read", b"jpeg")
    assert not (exc.value.details or {}).get("content")
