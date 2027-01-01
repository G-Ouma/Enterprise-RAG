"""Tests run on a real PostgreSQL database, signed in as the same limited roles the app uses.

File storage is a small S3 server started for the tests, and Gemini is replaced by a stand-in.
"""
import json
import os
import re
import zlib

import pytest
from moto.server import ThreadedMotoServer
from sqlalchemy.engine import make_url

OWNER = os.getenv("TEST_DATABASE_URL", "postgresql+psycopg://postgres:postgres@localhost:5432/ekis_test")
if "test" not in (make_url(OWNER).database or ""):
    raise RuntimeError("The tests empty their database, so its name must contain 'test'.")


def as_role(role: str) -> str:
    return make_url(OWNER).set(username=role, password=f"{role}-test").render_as_string(hide_password=False)


storage_server = ThreadedMotoServer(port=0, verbose=False)
storage_server.start()
host, port = storage_server.get_host_and_port()

# Set before the app loads, so a local .env can't point the tests at a real service.
os.environ.update(
    OWNER_DATABASE_URL=OWNER, DATABASE_URL=as_role("ekis_api"), WORKER_DATABASE_URL=as_role("ekis_worker"),
    JWT_SECRET="only-for-tests-" * 4, GEMINI_API_KEY="only-for-tests",
    S3_ENDPOINT_URL=f"http://localhost:{port}", S3_PUBLIC_URL="", S3_REGION="us-east-1", S3_BUCKET="test-files",
    S3_ACCESS_KEY_ID="test", S3_SECRET_ACCESS_KEY="test", BREVO_API_KEY="", EMAIL_FROM="",
)

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

from app import ai, health, set_passwords, status, storage, worker  # noqa: E402
from app.config import EMBEDDING_SIZE  # noqa: E402
from app.db import organisation_session  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base, Document  # noqa: E402
from app.search import question_vector  # noqa: E402

PASSWORD = "correct horse battery"
owner = create_engine(OWNER)


@pytest.fixture(scope="session", autouse=True)
def tables():
    with owner.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    command.upgrade(Config("alembic.ini"), "head")
    set_passwords.main()
    storage.make_bucket()
    yield
    storage_server.stop()


@pytest.fixture(autouse=True)
def empty_tables(tables):
    names = ", ".join(table.name for table in Base.metadata.sorted_tables)
    with owner.begin() as connection:
        connection.execute(text(f"TRUNCATE {names} CASCADE"))
    health.tallies.clear()
    status.last_look, worker.last_report = None, float("-inf")


@pytest.fixture
def api():
    with TestClient(app) as client:
        yield client


class Colleague:
    """A person who joined an organisation with an invitation."""

    def __init__(self, api, admin, role, email):
        self.email = email
        invited = api.post("/v1/members", json={"email": email, "role": role}, headers=admin.headers)
        assert invited.status_code == 201, invited.text
        self.user_id, self.invitation = invited.json()["user_id"], invited.json()["invitation_token"]
        joined = self.accept(api)
        assert joined.status_code == 200, joined.text
        self.tokens = joined.json()
        self.headers = {"Authorization": f"Bearer {self.tokens['access_token']}"}

    def accept(self, api, **change):
        body = {"token": self.invitation, "email": self.email, "password": PASSWORD} | change
        return api.post("/v1/auth/accept-invitation", json=body)


class Account:
    """The admin of an organisation, signed in, with a document of their own."""

    def __init__(self, api, name):
        body = {"organisation_name": name, "email": f"admin@{name}.example", "password": PASSWORD}
        response = api.post("/v1/auth/register", json=body)
        assert response.status_code == 201, response.text
        self.tokens = response.json()
        self.org_id, self.user_id = self.tokens["organisation_id"], self.tokens["user_id"]
        self.email = body["email"]
        self.headers = {"Authorization": f"Bearer {self.tokens['access_token']}"}
        self.document_id = self.add_document(f"{name}.pdf")

    def add_colleague(self, api, role="viewer", email="colleague@staff.example"):
        return Colleague(api, self, role, email)

    def add_document(self, filename):
        with organisation_session(self.org_id) as db:
            document = Document(
                org_id=self.org_id, uploaded_by=self.user_id, filename=filename, mime_type="application/pdf",
                size_bytes=1, sha256=filename, storage_key=filename,
            )
            db.add(document)
            db.commit()
            return str(document.id)

    def upload(self, api, filename, content, **form):
        return api.post(
            "/v1/documents/upload", files={"file": (filename, content)}, data=form, headers=self.headers
        )

    def ask(self, api, question, **more):
        body = {"question": question, "stream": False, **more}
        return api.post("/v1/chat", json=body, headers=self.headers)

    def status(self, api, document_id):
        return api.get(f"/v1/documents/{document_id}/status", headers=self.headers).json()

    def set_role(self, role):
        with owner.begin() as connection:
            connection.execute(text("UPDATE memberships SET role = :role WHERE org_id = :org"), {
                "role": role, "org": self.org_id,
            })


class StandInGemini:
    """Texts that share words get similar vectors, and the reply is whatever a test puts in it."""

    def __init__(self):
        self.texts, self.prompts = [], []
        self.reply = ["The answer is in the first source [1]."]
        self.checks = []  # what the checker was asked
        self.unsupported = []  # what it finds wrong, besides one statement that is right
        self.left_out = []
        self.answers_something = True
        self.conversations = []  # what a follow-up question was written out from
        self.full_question = "When is the rent for the office due?"
        self.error = None  # raised by every call
        self.error_while_writing = None  # raised after the reply

    def vector(self, text):
        vector = [0.0] * EMBEDDING_SIZE
        for word in re.findall(r"\w+", text.lower()):
            vector[zlib.crc32(word.encode()) % EMBEDDING_SIZE] += 1.0
        vector[0] += 0.01 + zlib.crc32(text.encode()) % 997 / 1e5  # so that no two texts are equally close
        return vector

    def check_access(self):
        if self.error:
            raise self.error

    def embed_documents(self, texts, title):
        if self.error:
            raise self.error
        self.texts += texts
        return [self.vector(text) for text in texts]

    def embed_question(self, question):
        return self.embed_documents([question], "")[0]

    def write(self, system, prompt, usage, patient=True):
        self.prompts.append(prompt)
        usage.input_tokens, usage.output_tokens = 1000, 100
        yield from self.reply
        if self.error_while_writing:
            raise self.error_while_writing


    def write_json(self, prompt, schema, system=None, usage=None, patient=True):
        if "question" in schema["properties"]:
            self.conversations.append(prompt)
            return json.dumps({"question": self.full_question})
        self.checks.append(prompt)
        statements = [("It is in the source.", True), *((statement, False) for statement in self.unsupported)]
        return json.dumps({"statements": [
            {"statement": statement, "source_words": "", "statement_is_about": "", "source_is_about": "", "source_says_so": supported, "about_the_same": True}
            for statement, supported in statements
        ], "left_out": self.left_out, "answers_something": self.answers_something})


@pytest.fixture
def gemini(monkeypatch):
    stand_in = StandInGemini()
    for name in ("check_access", "embed_documents", "embed_question", "write", "write_json"):
        monkeypatch.setattr(ai, name, getattr(stand_in, name))
    question_vector.cache_clear()
    return stand_in


@pytest.fixture
def work(gemini):
    """Process every waiting job."""

    def run():
        while worker.run_one():
            pass

    return run


@pytest.fixture
def acme(api):
    return Account(api, "acme")


@pytest.fixture
def zenith(api):
    return Account(api, "zenith")
