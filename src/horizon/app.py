from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from horizon.config import Settings, get_settings
from horizon.db import check_environment, make_engine
from horizon.localtime import check_timezone_data


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings.database_url.get_secret_value())

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        check_timezone_data()
        check_environment(engine, settings.environment)
        yield
        engine.dispose()

    # No public API documentation pages: partners have their own specs.
    app = FastAPI(title="Horizon", lifespan=lifespan, openapi_url=None)

    @app.get("/healthz")
    def health() -> dict[str, str]:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok"}

    return app
