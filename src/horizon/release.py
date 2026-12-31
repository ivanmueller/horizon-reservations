"""Prepares the database for a release. Runs with the administrator account."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from psycopg import sql
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Engine, text

from horizon.config import Environment
from horizon.db import check_before_migrating, label_database

APP_ROLE = "horizon_app"
SUPABASE_API_ROLES = ("anon", "authenticated", "service_role")
READ_ONLY_TABLES = ("alembic_version", "database_environment")


class ReleaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HORIZON_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    # Set: the application gets its own limited account. Not set: it shares this one.
    app_database_password: SecretStr | None = Field(default=None, min_length=24)
    # The staff page's main account. Set again to reset it.
    staff_password: SecretStr | None = Field(default=None, min_length=12)


def prepare_database(
    engine: Engine, environment: Environment, password: str | None, role: str = APP_ROLE
) -> None:
    """Update the schema, label the database and limit who can use it."""
    check_before_migrating(engine, environment)
    # Before and after: new tables are closed from the start, and so are older ones.
    _close_public_access(engine)
    command.upgrade(Config(Path("alembic.ini")), "head")
    label_database(engine, environment)
    _close_public_access(engine)
    if password:
        _limit_application(engine, role, password)


def _close_public_access(engine: Engine) -> None:
    """Supabase offers every table on a public web API. Ours hold customer details."""
    with engine.begin() as connection:
        for role in connection.scalars(
            text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:roles)"),
            {"roles": list(SUPABASE_API_ROLES)},
        ).all():
            for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
                connection.execute(text(f"REVOKE ALL ON ALL {kind} IN SCHEMA public FROM {role}"))
                connection.execute(
                    text(
                        "ALTER DEFAULT PRIVILEGES IN SCHEMA public"
                        f" REVOKE ALL ON {kind} FROM {role}"
                    )
                )


def _limit_application(engine: Engine, role: str, password: str) -> None:
    """The application can neither change the schema nor alter the audit history."""
    with engine.begin() as connection:
        raw = connection.connection.driver_connection
        assert raw is not None  # noqa: S101  (for the type checker)
        name = sql.Identifier(role)
        # Send only a hash, so the password cannot appear in the database's log.
        secret = raw.pgconn.encrypt_password(
            password.encode(), role.encode(), b"scram-sha-256"
        ).decode()
        with raw.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [role])
            verb = sql.SQL("ALTER" if cursor.fetchone() else "CREATE")
            cursor.execute(
                sql.SQL("{} ROLE {} LOGIN PASSWORD {}").format(verb, name, sql.Literal(secret))
            )
            cursor.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(name))
            cursor.execute(
                sql.SQL(
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}"
                ).format(name)
            )
            cursor.execute(sql.SQL("REVOKE UPDATE, DELETE ON audit_events FROM {}").format(name))
            for table in READ_ONLY_TABLES:
                cursor.execute(
                    sql.SQL("REVOKE INSERT, UPDATE, DELETE ON {} FROM {}").format(
                        sql.Identifier(table), name
                    )
                )
