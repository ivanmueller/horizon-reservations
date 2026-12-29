"""Database connection and the check that ties a database to one environment."""

from sqlalchemy import Engine, create_engine, text

from horizon.config import Environment


class EnvironmentMismatch(RuntimeError):
    pass


def make_engine(url: str) -> Engine:
    # READ COMMITTED matters: after waiting for a row lock, the next statement must see
    # what the previous lock holder committed.
    return create_engine(
        url, isolation_level="READ COMMITTED", pool_pre_ping=True, hide_parameters=True
    )


def make_web_engine(url: str) -> Engine:
    """An engine that gives up in time to answer a partner within its 10 second limit."""
    return create_engine(
        url,
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,
        # Keep customer details out of error messages.
        hide_parameters=True,
        # Two servers, both being replaced, must fit in a small database's 60 connections.
        pool_size=5,
        max_overflow=5,
        pool_timeout=3,
        connect_args={
            "connect_timeout": 3,
            "options": "-c lock_timeout=4000 -c statement_timeout=6000",
        },
    )


def label_database(engine: Engine, environment: Environment) -> None:
    """Record which environment a new database belongs to. It can never be relabelled."""
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO database_environment (name) VALUES (:name) ON CONFLICT DO NOTHING"),
            {"name": environment.value},
        )
    check_environment(engine, environment)


def check_before_migrating(engine: Engine, expected: Environment) -> None:
    """Refuse a database of another environment, or one that is not ours, before any change."""
    with engine.connect() as connection:
        tables = set(
            connection.scalars(
                text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
            )
        )
        if "database_environment" in tables:
            name = connection.scalar(text("SELECT name FROM database_environment"))
        elif tables:
            raise EnvironmentMismatch("The database already holds the tables of something else.")
        else:
            name = None
    # No name yet: a new database, or one whose first setup was interrupted.
    if name not in (None, expected.value):
        raise EnvironmentMismatch(
            f"Refusing to change a database labelled {name!r}: this is {expected.value!r}."
        )


def check_environment(engine: Engine, expected: Environment) -> None:
    with engine.connect() as connection:
        actual = connection.scalar(text("SELECT name FROM database_environment"))
    if actual != expected.value:
        raise EnvironmentMismatch(
            f"This process is configured for {expected.value!r} but the database is "
            f"labelled {actual!r}."
        )
