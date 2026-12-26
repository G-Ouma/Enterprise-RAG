#!/bin/sh
# Starts the site on Render. It's a file because Render doesn't pass on a command that joins several steps.
set -e
alembic upgrade head
python -m app.set_passwords
# The API starts without the owner's address, which could skip the isolation rules.
exec env -u OWNER_DATABASE_URL uvicorn app.main:app --host 0.0.0.0 --port "$PORT" --no-access-log
