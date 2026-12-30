"""How long people wait when several of them ask at the same time.

    python -m evals.load             10 people ask 3 questions each, all at the same moment, with real Gemini
    python -m evals.load --pretend   a stand-in for Gemini that always takes the same time, to see what our part adds

It starts the API as a program of its own and asks over HTTP, as a browser does. With real Gemini it leaves 90 seconds
between the rounds, because the free tier allows 15 answers a minute.

It uses the database from your settings, works in an organisation of its own, and deletes that at the end.
"""
import argparse
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from random import Random
from statistics import median
from time import perf_counter, sleep
from uuid import uuid4

import httpx
from sqlalchemy import delete

from app.config import EMBEDDING_SIZE
from app.db import SessionLocal
from app.models import Membership, User
from app.security import make_access_token
from evals.dataset import load_questions
from evals.run import clean_up, percentile_95, set_up
from evals.vectors import saved_vectors

TARGET = 5  # seconds for 95 of 100 answers, milestone 7's pass mark
PORT = 8123
EMBED_SECONDS, WRITE_SECONDS, CHECK_SECONDS = 0.3, 0.9, 0.7  # about what Gemini takes when it isn't busy


class PretendGemini(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "streamGenerateContent" in self.path:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            pieces = ["The answer", " is in the first source,", " as far as a stand-in", " can tell", " [1]."]
            for piece in pieces:
                sleep(WRITE_SECONDS / len(pieces))
                self.wfile.write(f"data: {json.dumps(reply(piece, piece == pieces[-1]))}\r\n\r\n".encode())
                self.wfile.flush()
            return
        if ":generateContent" in self.path:
            sleep(CHECK_SECONDS)
            verdict = {
                "statements": [{
                    "statement": "x", "source_words": "x", "statement_is_about": "x", "source_is_about": "x",
                    "source_says_so": True, "about_the_same": True,
                }],
                "left_out": [], "answers_something": True,
            }
            found = reply(json.dumps(verdict), True)
        else:
            sleep(EMBED_SECONDS)
            random = Random(json.dumps(body))
            found = {"embeddings": [{"values": [random.gauss() for _ in range(EMBEDDING_SIZE)]} for _ in body["requests"]]}
        data = json.dumps(found).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


def reply(text: str, last: bool) -> dict:
    candidate = {"content": {"role": "model", "parts": [{"text": text}]}, **({"finishReason": "STOP"} if last else {})}
    return {"candidates": [candidate], "usageMetadata": {"promptTokenCount": 2000, "candidatesTokenCount": 40}}


@contextmanager
def running_api(pretend: bool, prefix: list[str]):
    settings = {f"S3_{name}": "not-used" for name in ("BUCKET", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY")} | os.environ
    settings.pop("RUN_WORKER", None)
    stand_in = None
    if pretend:
        stand_in = ThreadingHTTPServer(("localhost", 0), PretendGemini)
        threading.Thread(target=stand_in.serve_forever, daemon=True).start()
        settings |= {"GEMINI_BASE_URL": f"http://localhost:{stand_in.server_port}", "GEMINI_API_KEY": "none"}
    api = subprocess.Popen(
        [*prefix, sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT), "--no-access-log"], env=settings,
        stdout=subprocess.DEVNULL,  # its log
    )
    try:
        for _ in range(240):
            if api.poll() is not None:
                raise SystemExit("The API stopped while starting.")
            try:
                if httpx.get(f"http://localhost:{PORT}/readyz").is_success:
                    break
            except httpx.TransportError:
                pass
            sleep(0.5)
        yield
    finally:
        api.terminate()
        api.wait()
        if stand_in:
            stand_in.shutdown()


def ask(question: str, token: str) -> dict:
    """When each part of the reply arrived, in seconds after asking."""
    started = perf_counter()
    since = {}
    body = {"question": question}
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.stream("POST", f"http://localhost:{PORT}/v1/chat", json=body, headers=headers, timeout=120) as response:
        if response.status_code != 200:
            response.read()
            return {"problem": response.json()["error"]["code"]}
        for line in response.iter_lines():
            if line.startswith("event: "):
                name = line.removeprefix("event: ")
                since.setdefault(name, perf_counter() - started)
            elif name == "error":
                since["problem"] = json.loads(line.removeprefix("data: "))["code"]
    return since


def add_people(org_id, count: int) -> list[User]:
    people = [User(email=f"{uuid4().hex}@evaluation.invalid", password_hash="nobody can sign in") for _ in range(count)]
    with SessionLocal() as db:
        db.add_all(people)
        db.flush()
        db.add_all(Membership(org_id=org_id, user_id=person.id, role="viewer") for person in people)
        db.commit()
    return people


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--users", type=int, default=10)
    parser.add_argument("--rounds", type=int, default=3, help="how many questions each person asks")
    parser.add_argument("--pretend", action="store_true")
    parser.add_argument("--run-with", default="", help="a command to start the API with, such as one that limits its processor")
    options = parser.parse_args()

    questions = [question.question for question in load_questions()]
    # Spread over the test set, so that the easy and hard ones, and those without an answer, all take part.
    count = options.users * options.rounds
    chosen = [questions[(number * 37) % len(questions)] for number in range(count)]
    with saved_vectors():
        member = set_up()
    people = []
    try:
        people = add_people(member.org_id, options.users)
        results = []
        with running_api(options.pretend, options.run_with.split()), ThreadPoolExecutor(options.users) as pool:
            for turn in range(options.rounds):
                if turn:
                    sleep(7 if options.pretend else 90)  # everyone may ask 10 questions a minute
                asked = chosen[turn * options.users:][:options.users]
                tokens = [make_access_token(member.org_id, person.id) for person in people]
                for question, since in zip(asked, pool.map(ask, asked, tokens), strict=True):
                    results.append(since)
                    print({name: value if name == "problem" else round(value, 1) for name, value in since.items()}, question, flush=True)
    finally:
        clean_up(member)
        with SessionLocal() as db:
            db.execute(delete(User).where(User.id.in_([person.id for person in people])))
            db.commit()

    good = [since for since in results if "problem" not in since]
    print(f"\n{options.users} people at once, {options.rounds} times: {len(good)} of {count} questions got a reply")
    if not good:
        raise SystemExit(1)
    # "citations" comes when the last word has been written, and "done" after the check.
    for name, label in (("citations", "Whole answer on the screen"), ("done", "Checked against its sources")):
        times = [since[name] for since in good]
        print(f"{label:30} median {median(times):5.2f} s   95% within {percentile_95(times):5.2f} s")
    # A question without a reply counts as too slow.
    in_time = sum(since["citations"] <= TARGET for since in good) / count
    print(f"{in_time:.0%} of the answers were on the screen within {TARGET} seconds; the pass mark is 95%")
    if options.pretend:
        spent = EMBED_SECONDS + WRITE_SECONDS
        print(f"The stand-in takes {spent:.1f} s of that, and {spent + CHECK_SECONDS:.1f} s with the check")


if __name__ == "__main__":
    main()
