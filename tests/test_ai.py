"""The real Gemini client, talking to a small stand-in server."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import ai
from app.config import EMBEDDING_SIZE


@pytest.fixture
def server(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        requests, status, size, pieces, limit = [], 200, EMBEDDING_SIZE, [], "PerMinute"

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            Handler.requests.append((self.path, body))
            if "streamGenerateContent" in self.path:
                return self.stream()
            reply = {"error": {"code": Handler.status, "message": "no", "status": "NO", "details": [
                {"violations": [{"quotaId": f"EmbedContentRequests{Handler.limit}PerProjectPerModel-FreeTier"}]}
            ]}}
            if Handler.status == 200:
                reply = {"embeddings": [{"values": [0.1] * Handler.size} for _ in body["requests"]]}
            data = json.dumps(reply).encode()
            self.send_response(Handler.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for text, finish in Handler.pieces:
                part = {
                    "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}],
                    "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 7, "thoughtsTokenCount": 3},
                }
                if finish:
                    part["candidates"][0]["finishReason"] = finish
                self.wfile.write(f"data: {json.dumps(part)}\r\n\r\n".encode())

        def log_message(self, *_):
            pass

    running = ThreadingHTTPServer(("localhost", 0), Handler)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    monkeypatch.setenv("GEMINI_BASE_URL", f"http://localhost:{running.server_port}")
    ai.client.cache_clear()
    yield Handler
    running.shutdown()
    ai.client.cache_clear()


def test_each_text_gets_its_own_vector(server):
    assert len(ai.embed_documents(["one", "two"], "Handbook.pdf")) == 2
    [(path, body)] = server.requests
    assert "gemini-embedding-2" in path
    assert [item["content"]["parts"] for item in body["requests"]] == [
        [{"text": "title: Handbook.pdf | text: one"}], [{"text": "title: Handbook.pdf | text: two"}],
    ]
    assert {item["outputDimensionality"] for item in body["requests"]} == {1536}


def test_errors_say_whether_trying_again_can_help(server, monkeypatch):
    server.status = 403
    with pytest.raises(ai.AIRefused):
        ai.embed_documents(["one"], "a")
    server.status = 429
    with pytest.raises(ai.AIUnavailable) as busy:
        ai.embed_documents(["one"], "a")
    assert not isinstance(busy.value, ai.DailyLimitReached)
    server.limit = "PerDay"
    with pytest.raises(ai.DailyLimitReached):
        ai.embed_documents(["one"], "a")
    monkeypatch.setenv("GEMINI_BASE_URL", "http://localhost:1")
    ai.client.cache_clear()
    with pytest.raises(ai.AIUnavailable):
        ai.embed_documents(["one"], "a")


def test_a_wrong_size_is_refused(server):
    server.size = 768
    with pytest.raises(ai.AIRefused):
        ai.embed_documents(["one"], "a")


def test_a_question_is_marked_as_one(server):
    assert len(ai.embed_question("When?")) == EMBEDDING_SIZE
    [(_, body)] = server.requests
    assert body["requests"][0]["content"]["parts"] == [{"text": "task: search result | query: When?"}]


def test_a_reply_arrives_in_pieces_with_its_cost(server):
    server.pieces = [("On the ", None), ("fifth [1].", "STOP")]
    usage = ai.Usage()
    assert list(ai.write("the rules", "the sources", usage)) == ["On the ", "fifth [1]."]
    [(path, body)] = server.requests
    assert "gemini-3.5-flash-lite" in path
    assert body["systemInstruction"]["parts"][0]["text"] == "the rules"
    assert body["contents"][0]["parts"][0]["text"] == "the sources"
    assert (usage.input_tokens, usage.output_tokens) == (20, 10)
    assert float(usage.cost) == pytest.approx((20 * 0.30 + 10 * 2.50) / 1e6)


@pytest.mark.parametrize("reason", ["MAX_TOKENS", "SAFETY", None])
def test_half_a_reply_does_not_count(server, reason):
    server.pieces = [("On the ", reason)]
    with pytest.raises(ai.AIRefused):
        list(ai.write("the rules", "the sources", ai.Usage()))
