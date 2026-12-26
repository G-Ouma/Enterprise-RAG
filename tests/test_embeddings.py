"""The real Gemini client, talking to a small stand-in server."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import embeddings
from app.config import EMBEDDING_SIZE


@pytest.fixture
def server(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        requests, status, size = [], 200, EMBEDDING_SIZE

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            Handler.requests.append((self.path, body))
            reply = {"error": {"code": Handler.status, "message": "no", "status": "NO"}}
            if Handler.status == 200:
                reply = {"embeddings": [{"values": [0.1] * Handler.size} for _ in body["requests"]]}
            data = json.dumps(reply).encode()
            self.send_response(Handler.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    running = ThreadingHTTPServer(("localhost", 0), Handler)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    monkeypatch.setenv("GEMINI_BASE_URL", f"http://localhost:{running.server_port}")
    embeddings.client.cache_clear()
    yield Handler
    running.shutdown()
    embeddings.client.cache_clear()


def test_each_text_gets_its_own_vector(server):
    assert len(embeddings.embed_documents(["one", "two"], "Handbook.pdf")) == 2
    [(path, body)] = server.requests
    assert "gemini-embedding-2" in path
    assert [item["content"]["parts"] for item in body["requests"]] == [
        [{"text": "title: Handbook.pdf | text: one"}], [{"text": "title: Handbook.pdf | text: two"}],
    ]
    assert {item["outputDimensionality"] for item in body["requests"]} == {1536}


def test_errors_say_whether_trying_again_can_help(server, monkeypatch):
    server.status = 403
    with pytest.raises(embeddings.EmbeddingRefused):
        embeddings.embed_documents(["one"], "a")
    server.status = 429
    with pytest.raises(embeddings.EmbeddingUnavailable):
        embeddings.embed_documents(["one"], "a")
    monkeypatch.setenv("GEMINI_BASE_URL", "http://localhost:1")
    embeddings.client.cache_clear()
    with pytest.raises(embeddings.EmbeddingUnavailable):
        embeddings.embed_documents(["one"], "a")


def test_a_wrong_size_is_refused(server):
    server.size = 768
    with pytest.raises(embeddings.EmbeddingRefused):
        embeddings.embed_documents(["one"], "a")
