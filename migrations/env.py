from alembic import context
from sqlalchemy import create_engine

from app.config import database_url
from app.models import Base

# Migrations run as the owner of the tables. The API's own role can't change the schema.
with create_engine(database_url("OWNER_DATABASE_URL")).connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
