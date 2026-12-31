import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from horizon.channels.gyg.routes import create_router
from horizon.clock import system_clock
from horizon.config import GygSettings, Settings, get_settings
from horizon.db import check_environment, make_web_engine
from horizon.localtime import check_timezone_data
from horizon.logs import use_json_logs
from horizon.staff.pages import create_staff_router
from horizon.worker import prepare_worker, worker_problem


def create_app(settings: Settings | None = None, gyg: GygSettings | None = None) -> FastAPI:
    settings = settings or get_settings()
    if settings.environment.hosted:
        use_json_logs()
    gyg = gyg or GygSettings()  # type: ignore[call-arg]  # values come from the environment
    engine = make_web_engine(settings.database_url.get_secret_value())

    work = prepare_worker(settings, engine) if settings.run_worker else None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        check_timezone_data()
        check_environment(engine, settings.environment)
        stop = threading.Event()
        worker = threading.Thread(target=work, args=[stop], name="horizon-worker") if work else None
        if worker:
            worker.start()
        yield
        stop.set()
        if worker:
            worker.join()
        engine.dispose()

    # No public API documentation pages: partners have their own specs.
    # No slash redirects either: a redirected POST can lose its body.
    app = FastAPI(title="Horizon", lifespan=lifespan, openapi_url=None, redirect_slashes=False)
    app.include_router(create_router(engine, gyg.credentials(), system_clock))
    app.include_router(create_staff_router(engine, settings.environment, system_clock))

    @app.get("/health")
    def health() -> dict[str, str]:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok"}

    @app.get("/health/worker")
    def worker_health(response: Response) -> dict[str, str]:
        with Session(engine) as session:
            problem = worker_problem(session, system_clock)
        response.status_code = 503 if problem else 200
        return {"status": problem or "ok"}

    return app
