"""The real Gemini client, talking to a small stand-in server."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import ai, health
from app.config import EMBEDDING_SIZE


@pytest.fixture
def server(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        problems = {}  # by model
        requests, status, size, pieces, limit = [], 200, EMBEDDING_SIZE, [], "PerMinute"

        def do_GET(self):
            Handler.requests.append((self.path, None))
            data = json.dumps({"name": "models/any"} if Handler.status == 200 else {"error": {"code": Handler.status}}).encode()
            self.send_response(Handler.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            Handler.requests.append((self.path, body))
            if int(self.headers.get("X-Server-Timeout", 60)) < 10:  # as the real one does
                Handler.status = 400
            if "streamGenerateContent" in self.path:
                problem = Handler.problems.get(self.path.split("/")[-1].split(":")[0])
                if problem == "silent":
                    time.sleep(0.5)
                if not problem or problem == "stops early":
                    return self.stream(cut=bool(problem))
                Handler.status = 503
            reply = {"error": {"code": Handler.status, "message": "no", "status": "NO", "details": [
                {"violations": [{"quotaId": f"EmbedContentRequests{Handler.limit}PerProjectPerModel-FreeTier"}]}
            ]}}
            if Handler.status == 200 and ":generateContent" in self.path:
                reply = {
                    "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 7},
                }
            elif Handler.status == 200:
                reply = {"embeddings": [{"values": [0.1] * Handler.size} for _ in body["requests"]]}
            data = json.dumps(reply).encode()
            self.send_response(Handler.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def stream(self, cut):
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
                self.wfile.flush()
                if cut:
                    time.sleep(0.5)
                    return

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


def test_calls_are_counted_for_the_status_page(server):
    server.pieces = [("Yes.", "STOP")]
    list(ai.write("Be kind", "Well?", ai.Usage()))
    ai.embed_question("Well?")
    server.status = 429
    with pytest.raises(ai.AIUnavailable):
        ai.embed_question("Well?")
    counts = {part: (tally.ok, tally.failed, tally.last_problem) for (part, _), tally in health.tallies.items()}
    assert counts == {"gemini_answers": (1, 0, None), "gemini_search": (1, 1, "Busy or out of reach (429 NO)")}


def test_the_access_check_asks_no_question(server):
    ai.check_access()
    [(path, _)] = server.requests
    assert path.endswith(ai.ANSWER_MODEL)
    server.status = 403
    with pytest.raises(ai.AIRefused):
        ai.check_access()
    assert health.tallies == {}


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


def test_a_quick_reply_in_a_given_shape(server):
    usage = ai.Usage("gemini-3.1-flash-lite")
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    assert ai.write_json("Fine?", schema, "Be brief.", usage, patient=False) == '{"ok": true}'
    [(path, body)] = server.requests
    assert "gemini-3.1-flash-lite" in path and body["systemInstruction"]["parts"] == [{"text": "Be brief."}]
    assert body["generationConfig"]["thinkingConfig"] == {"thinking_level": "LOW"}
    assert (usage.input_tokens, usage.output_tokens) == (20, 7)
    server.status = 503
    with pytest.raises(ai.AIUnavailable):
        ai.write_json("Fine?", schema, usage=usage, patient=False)
    assert len(server.requests) == 2  # it didn't try again


@pytest.mark.parametrize("reason", ["MAX_TOKENS", "SAFETY", None])
def test_half_a_reply_does_not_count(server, reason):
    server.pieces = [("On the ", reason)]
    with pytest.raises(ai.AIRefused):
        list(ai.write("the rules", "the sources", ai.Usage()))


# --- The backup model ---

FIRST, BACKUP = "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"


def models_asked(server):
    return [path.split("/")[-1].split(":")[0] for path, _ in server.requests]


@pytest.mark.parametrize("problem", ["busy", "silent"])
def test_the_backup_answers_when_the_first_cannot(server, monkeypatch, problem):
    monkeypatch.setattr(ai, "SILENCE_SECONDS", 0.2)
    server.problems = {FIRST: problem}
    server.pieces = [("On the ", None), ("fifth [1].", "STOP")]
    usage = ai.Usage()
    assert list(ai.write_with_backup("the rules", "the sources", usage)) == ["On the ", "fifth [1]."]
    assert models_asked(server) == [FIRST, BACKUP]  # one refusal is enough
    assert usage.model == BACKUP and float(usage.cost) == pytest.approx((20 * 0.25 + 10 * 1.50) / 1e6)


def test_the_first_model_is_left_alone_when_it_works(server):
    server.pieces = [("On the fifth [1].", "STOP")]
    usage = ai.Usage()
    assert list(ai.write_with_backup("the rules", "the sources", usage)) == ["On the fifth [1]."]
    assert (models_asked(server), usage.model) == ([FIRST], FIRST)


def test_the_backup_does_not_finish_a_started_answer(server, monkeypatch):
    monkeypatch.setattr(ai, "SILENCE_SECONDS", 0.2)
    server.problems = {FIRST: "stops early"}
    server.pieces = [("On the ", None), ("fifth [1].", "STOP")]
    reply = ai.write_with_backup("the rules", "the sources", ai.Usage())
    assert next(reply) == "On the "
    with pytest.raises(ai.AIUnavailable):
        next(reply)
    assert models_asked(server) == [FIRST]
