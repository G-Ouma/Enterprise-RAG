"""Give the API and worker roles the passwords in DATABASE_URL and WORKER_DATABASE_URL.

Run it after the first migration and whenever a password changes: python -m app.set_passwords
"""
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from app.config import database_url

ROLES = {"DATABASE_URL": "ekis_api", "WORKER_DATABASE_URL": "ekis_worker"}


def main() -> None:
    with create_engine(database_url("OWNER_DATABASE_URL")).begin() as connection:
        for setting, role in ROLES.items():
            url = make_url(database_url(setting))
            if url.username != role or not url.password:
                raise SystemExit(f"{setting} must sign in as {role}, with a password.")
            # ALTER ROLE takes no parameters, so psycopg quotes the password itself.
            statement = sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(url.password))
            connection.connection.driver_connection.execute(statement)
    print("Passwords set for", " and ".join(ROLES.values()))


if __name__ == "__main__":
    main()
