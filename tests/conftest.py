"""Tests run on a real PostgreSQL database, signed in as the same limited roles the app uses.

File storage is a small S3 server started for the tests, and Gemini is replaced by a stand-in.
"""
import os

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
    S3_ACCESS_KEY_ID="test", S3_SECRET_ACCESS_KEY="test",
)

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

from app import embeddings, set_passwords, storage, worker  # noqa: E402
from app.config import EMBEDDING_SIZE  # noqa: E402
from app.db import organisation_session  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base, Document  # noqa: E402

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


@pytest.fixture
def api():
    with TestClient(app) as client:
        yield client


class Account:
    """A person signed in to their organisation, with a document of their own."""

    def __init__(self, api, name):
        body = {"organisation_name": name, "email": f"admin@{name}.example", "password": PASSWORD}
        response = api.post("/v1/auth/register", json=body)
        assert response.status_code == 201, response.text
        self.tokens = response.json()
        self.org_id, self.user_id = self.tokens["organisation_id"], self.tokens["user_id"]
        self.email = body["email"]
        self.headers = {"Authorization": f"Bearer {self.tokens['access_token']}"}
        self.document_id = self.add_document(f"{name}.pdf")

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

    def status(self, api, document_id):
        return api.get(f"/v1/documents/{document_id}/status", headers=self.headers).json()

    def set_role(self, role):
        with owner.begin() as connection:
            connection.execute(text("UPDATE memberships SET role = :role WHERE org_id = :org"), {
                "role": role, "org": self.org_id,
            })


class StandInGemini:
    def __init__(self):
        self.texts = []
        self.error = None

    def embed_documents(self, texts, title):
        if self.error:
            raise self.error
        self.texts += texts
        return [[1.0] + [0.0] * (EMBEDDING_SIZE - 1) for _ in texts]


@pytest.fixture
def gemini(monkeypatch):
    stand_in = StandInGemini()
    monkeypatch.setattr(embeddings, "embed_documents", stand_in.embed_documents)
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
