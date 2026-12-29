from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from horizon.channels.gyg.routes import create_router
from horizon.clock import system_clock
from horizon.config import GygSettings, Settings, get_settings
from horizon.db import check_environment, make_web_engine
from horizon.localtime import check_timezone_data


def create_app(settings: Settings | None = None, gyg: GygSettings | None = None) -> FastAPI:
    settings = settings or get_settings()
    gyg = gyg or GygSettings()  # type: ignore[call-arg]  # values come from the environment
    engine = make_web_engine(settings.database_url.get_secret_value())

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        check_timezone_data()
        check_environment(engine, settings.environment)
        yield
        engine.dispose()

    # No public API documentation pages: partners have their own specs.
    # No slash redirects either: a redirected POST can lose its body.
    app = FastAPI(title="Horizon", lifespan=lifespan, openapi_url=None, redirect_slashes=False)
    app.include_router(create_router(engine, gyg.credentials(), system_clock))

    @app.get("/healthz")
    def health() -> dict[str, str]:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok"}

    return app
