# Enterprise Knowledge Intelligence System

**Organisations upload their documents, ask questions about them, and get answers where every claim points back to its source.** When the documents don't hold the answer, it says so.

It grows out of [PDF Q&A](https://github.com/G-Ouma/Specialization/tree/main/Automation%20and%20Productivity/PDF%20Q%26A), my command-line app that answers questions about one PDF, and keeps its commit history.

> **Status: milestone 1 of 7.** Organisations, sign-in and isolation work. Uploading and asking questions come next.

## Milestones

| | Milestone | Done when |
|---|---|---|
| ✅ | 1. Foundation and tenancy | Organisation A gets nothing back when it asks for organisation B's records |
| | 2. Ingestion | 20 varied PDF and Word files finish without help, and repeats add nothing |
| | 3. First cited answer, deployed | On the live site, every citation opens the right page or section |
| | 4. Evaluation baseline | 50 questions scored, with the same retrieval scores on every run |
| | 5. Hybrid search, then reranking | Recall@5 of at least 0.85, and each part kept only if it improves the scores |
| | 6. Trustworthy answers | Faithfulness of at least 0.90, and 9 of 10 unanswerable questions refused |
| | 7. Hardening and release | 95% of answers within 5 seconds with 10 users, and a tested backup |

The numbers are starting targets, to be reset after milestone 4 measures a baseline.

## How organisations are kept apart

One missing filter in one query shouldn't be enough to show a company's files to another. So PostgreSQL enforces the rule itself:

- Customer data carries an `org_id`, and **row-level security** hides every row that isn't the current organisation's.
- The API signs in to the database as `ekis_api`, a limited role that can't switch those rules off. It refuses to start as a role that skips them.
- The organisation comes from the signed access token, never from the request.
- If a query runs with no organisation set, it finds nothing.

`tests/test_isolation.py` tries to break this through the API and in the database. One of its tests fails if a later table is added without a policy.

Organisations, users, memberships and refresh tokens have no such policy, because sign-in has to read them before the organisation is known. The code guards those.

## API so far

| Method and path | Purpose |
|---|---|
| `POST /v1/auth/register` | Create an organisation and its first admin |
| `POST /v1/auth/login` | Get an access token (15 minutes) and a refresh token (30 days) |
| `POST /v1/auth/refresh` | Swap a refresh token for a new pair. Using one twice ends every session |
| `POST /v1/auth/logout` | End this session |
| `GET /v1/documents` | List documents, a page at a time |
| `GET /v1/documents/{id}` | One document's details |
| `GET /healthz` | The process is running |
| `GET /readyz` | The database and pgvector version are usable |

Every error has one shape, and its `request_id` matches a line in the logs:

```json
{"error": {"code": "not_found", "message": "That document doesn't exist.", "request_id": "req_31f0c2a9d4e85b67"}}
```

## Run it

You need [Docker](https://docs.docker.com/get-docker/). Copy `.env.example` to `.env`, set `JWT_SECRET`, then:

```powershell
docker compose up --build
```

Open http://localhost:8000/docs to try the API: register, press **Authorize**, and paste in the access token.

### Tests

The tests need a PostgreSQL server with [pgvector](https://github.com/pgvector/pgvector) 0.8 or later. They empty the database they use, so give them one of their own:

```powershell
docker run -d --name ekis-test -p 5433:5432 -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=ekis_test pgvector/pgvector:pg16
$env:TEST_DATABASE_URL = "postgresql+psycopg://postgres:postgres@localhost:5433/ekis_test"
pip install -r requirements-dev.txt
python -m pytest
```

## Built with

Python, FastAPI, SQLAlchemy, Alembic and PostgreSQL with pgvector. Gemini joins in milestone 2.

## Limits today

- Nothing slows down repeated sign-in attempts yet. Rate limits come in milestone 7, so don't put it online for real users before then.
- Each user belongs to one organisation, and an admin can't add colleagues until milestone 7.

## Contact

[Gerald Ouma on GitHub](https://github.com/G-Ouma)
