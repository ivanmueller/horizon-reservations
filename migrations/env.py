from alembic import context

from horizon.config import get_settings
from horizon.db import make_engine
from horizon.models import Base

if context.is_offline_mode():
    raise SystemExit("Offline migrations are not supported.")

engine = make_engine(get_settings().database_url.get_secret_value())
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
