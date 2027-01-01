"""Save everything to a folder, and bring it back somewhere else.

    python -m app.backup save backups/monday       while the site keeps running
    python -m app.backup restore backups/monday    into an empty database and a private bucket

It uses OWNER_DATABASE_URL and the storage settings, and needs no PostgreSQL tools. The folder holds every document,
question and password hash, so keep it as safe as the database itself.
"""
import argparse
import gzip
import hashlib
import json
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import Connection, sql
from sqlalchemy import create_engine

from app import set_passwords, storage
from app.config import database_url
from app.models import Base
from app.security import now

# Old sign-ins and links could be used again after a restore. People sign in anew, and admins make new links.
# The counts and the worker's sign of life are about the old place, not the new one.
LEFT_OUT = {"refresh_tokens", "invitations", "email_codes", "rate_limits", "service_counts", "worker_status"}
TABLES = [table.name for table in Base.metadata.sorted_tables if table.name not in LEFT_OUT]  # parents come first
BLOCK = 1024 * 1024

migrations = Config(Path(__file__).parent.parent / "alembic.ini")


def save(folder: Path) -> dict:
    folder.mkdir(parents=True)  # stops if it's there already, so an older backup is never mixed with this one
    (folder / "tables").mkdir()
    with create_engine(database_url("OWNER_DATABASE_URL")).connect() as connection:
        db = connection.connection.driver_connection
        # Every table as it was at one moment, although people go on using the site.
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        # Without this, a role that the isolation rules apply to would save empty tables. Now it gets an error.
        db.execute("SET LOCAL row_security = off")
        [revision] = db.execute("SELECT version_num FROM alembic_version").fetchone()
        if revision != ScriptDirectory.from_config(migrations).get_current_head():
            raise SystemExit("The database and this code are different versions. Run the migrations first.")
        tables = {name: copy_out(db, name, folder / "tables" / f"{name}.gz") for name in TABLES}
        files = db.execute("SELECT storage_key, sha256 FROM documents").fetchall()

    missing = [key for key, sha256 in files if not save_file(key, sha256, folder / "files" / key)]
    about = {
        "saved_at": now().isoformat(), "revision": revision, "tables": tables, "files": len(files) - len(missing),
        "missing": missing,
    }
    # Written last, so a folder without it is a backup that didn't finish.
    (folder / "backup.json").write_text(json.dumps(about, indent=2) + "\n", encoding="utf-8")
    return about


def columns_of(db: Connection, table: str) -> list[str]:
    """Those that hold data. PostgreSQL works out the generated ones again."""
    return [name for [name] in db.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped"
        " AND attgenerated = '' ORDER BY attnum", [table],
    )]


def copy_out(db: Connection, table: str, file: Path) -> dict:
    columns = columns_of(db, table)
    statement = sql.SQL("COPY {} ({}) TO STDOUT").format(
        sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns))
    )
    with db.cursor() as cursor, gzip.open(file, "wb") as output:
        with cursor.copy(statement) as rows:
            for block in rows:
                output.write(block)
        return {"rows": cursor.rowcount, "columns": columns}


def copy_in(db: Connection, table: str, columns: list[str], file: Path) -> int:
    statement = sql.SQL("COPY {} ({}) FROM STDIN").format(
        sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns))
    )
    with db.cursor() as cursor, gzip.open(file, "rb") as saved:
        with cursor.copy(statement) as rows:
            while block := saved.read(BLOCK):
                rows.write(block)
        return cursor.rowcount


def save_file(key: str, sha256: str, file: Path) -> bool:
    """False if it isn't there, for example because someone deleted the document a moment ago."""
    try:
        content = storage.load(key)
    except storage.FileMissing:
        return False
    if hashlib.sha256(content).hexdigest() != sha256:
        raise SystemExit(f"The stored file {key} isn't the one that was uploaded.")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content)
    return True


def restore(folder: Path) -> dict:
    if not (folder / "backup.json").exists():
        raise SystemExit("That folder has no finished backup.")
    about = json.loads((folder / "backup.json").read_text(encoding="utf-8"))
    engine = create_engine(database_url("OWNER_DATABASE_URL"))
    with engine.connect() as connection:
        db = connection.connection.driver_connection
        db.execute("SET LOCAL row_security = off")
        for table in TABLES:
            if db.execute("SELECT to_regclass(%s)", [table]).fetchone()[0] and db.execute(
                sql.SQL("SELECT EXISTS (SELECT FROM {})").format(sql.Identifier(table))
            ).fetchone()[0]:
                raise SystemExit(f"This database isn't empty: there are rows in {table}. Nothing was changed.")

    # The tables as they were when the backup was made. After that, the newer migrations also change what's in them.
    command.downgrade(migrations, "base")
    command.upgrade(migrations, about["revision"])
    with engine.begin() as connection:
        db = connection.connection.driver_connection
        for table, saved in about["tables"].items():
            rows = copy_in(db, table, saved["columns"], folder / "tables" / f"{table}.gz")
            if rows != saved["rows"]:
                raise SystemExit(f"{table} should have {saved['rows']} rows, but the backup holds {rows}.")
        # New rows carry on counting after the restored ones.
        db.execute(
            "SELECT setval(pg_get_serial_sequence('query_run_chunks', 'id'), max(id)) FROM query_run_chunks"
            " HAVING max(id) IS NOT NULL"
        )
        documents = db.execute("SELECT storage_key, sha256, mime_type FROM documents").fetchall()
    command.upgrade(migrations, "head")
    set_passwords.main()

    storage.make_bucket()
    for key, sha256, mime_type in documents:
        if key in about["missing"]:
            continue
        content = (folder / "files" / key).read_bytes()
        if hashlib.sha256(content).hexdigest() != sha256:
            raise SystemExit(f"The saved file {key} has changed since it was uploaded.")
        storage.save(key, content, mime_type)
    return about


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["save", "restore"])
    parser.add_argument("folder", type=Path)
    options = parser.parse_args()
    if options.action == "save" and options.folder.exists():
        parser.error("That folder is there already. Choose a new one.")
    about = {"save": save, "restore": restore}[options.action](options.folder)
    rows = sum(table["rows"] for table in about["tables"].values())
    print(f"{'Saved' if options.action == 'save' else 'Restored'} {rows} rows and {about['files']} files.")
    if about["missing"]:
        print(f"{len(about['missing'])} documents had no file in storage: {', '.join(about['missing'])}")


if __name__ == "__main__":
    main()
