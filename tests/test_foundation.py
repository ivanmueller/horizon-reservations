import ast
import zoneinfo
from datetime import date, time, timedelta
from pathlib import Path

import pytest
import yaml
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from conftest import TRAVEL_DATE
from fastapi.testclient import TestClient
from pydantic import ValidationError

from horizon import localtime
from horizon.app import create_app
from horizon.channels.gyg.generated import gyg_api, supplier_api
from horizon.cli import main
from horizon.config import GygSettings, Settings
from horizon.db import EnvironmentMismatch
from horizon.models import Base

ROOT = Path(__file__).parent.parent


# --- timezone ---


@pytest.mark.parametrize("month", [1, 7, 12])
def test_edmonton_is_utc_minus_6_all_year(month):
    localtime.check_timezone_data()
    utc = localtime.to_utc(date(2027, month, 1), time(8), localtime.EDMONTON)
    assert utc.hour == 14


def test_outdated_timezone_data_is_refused(monkeypatch):
    class Outdated(zoneinfo.ZoneInfo):
        def utcoffset(self, _):
            return timedelta(hours=-7)

    monkeypatch.setattr(localtime.zoneinfo, "ZoneInfo", Outdated)
    with pytest.raises(localtime.TimezoneDataError):
        localtime.check_timezone_data()


def test_local_times_that_do_not_exist_once_are_refused():
    for day in (date(2027, 3, 14), date(2027, 11, 7)):
        with pytest.raises(localtime.InvalidLocalTime):
            localtime.to_utc(day, time(2 if day.month == 3 else 1, 30), "America/New_York")


# --- environments ---


def test_settings_have_no_defaults(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HORIZON_ENVIRONMENT", raising=False)
    monkeypatch.delenv("HORIZON_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings()


def test_app_starts_only_against_its_own_database(db, database_url):
    gyg = GygSettings(username="synthetic-user", password="synthetic-password-0123456789")

    def app(environment):
        return create_app(Settings(environment=environment, database_url=database_url), gyg)

    with TestClient(app("test")) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.post("/1/reserve/").json()["errorCode"] == "AUTHORIZATION_FAILURE"
    with pytest.raises(EnvironmentMismatch), TestClient(app("production")):
        pass


def test_weak_or_incomplete_credentials_are_refused(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    good = {"username": "synthetic-user", "password": "synthetic-password-0123456789"}
    for bad in (
        {},
        {**good, "password": "short"},
        {**good, "username": ""},
        {**good, "previous_username": "synthetic-old"},
    ):
        with pytest.raises(ValidationError):
            GygSettings(**bad)


# --- structure ---


def test_engine_never_imports_a_channel():
    for path in (ROOT / "src/horizon/engine").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                names = [f"{node.module}.{a.name}" for a in node.names]
            assert not any(name.startswith("horizon.channels") for name in names), path


def test_migrations_match_the_models(db):
    with db.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


@pytest.mark.parametrize(
    ("spec", "path", "module", "model"),
    [
        ("supplier", "/1/reserve/", supplier_api, "ReservationRequest"),
        ("supplier", "/1/cancel-reservation/", supplier_api, "ReservationCancellationRequest"),
        ("supplier", "/1/book/", supplier_api, "BookingRequest"),
        ("supplier", "/1/cancel-booking/", supplier_api, "BookingCancellationRequest"),
        ("gyg", "/1/notify-availability-update", gyg_api, "NotifyAvailabilityUpdateRequest"),
    ],
)
def test_generated_models_accept_every_example_in_the_spec(spec, path, module, model):
    document = yaml.safe_load(
        (ROOT / f"openapi/supplier-api-{spec}-endpoints.bundled.yaml").read_text()
    )
    content = document["paths"][path]["post"]["requestBody"]["content"]["application/json"]
    examples = [e["value"] for e in content.get("examples", {}).values()]
    assert examples
    for example in examples:
        try:
            getattr(module, model).model_validate({**example, "aFutureField": 1})
        except ValidationError as error:
            # GYG's schema requires these, but some of its own book examples omit them.
            # The book endpoint must therefore accept requests without them.
            assert path == "/1/book/"
            missing = {(e["type"], e["loc"][-1]) for e in error.errors()}
            assert missing <= {
                ("missing", "currency"),
                ("missing", "retailPrice"),
                ("missing", "comment"),
            }


# --- command line ---


def run_seats(world, *args):
    return main(
        ["seats", world.product("a"), TRAVEL_DATE.isoformat(), "08:00", *args]
        + ["--by", "dana", "--reason", "bigger bus"]
    )


def test_staff_can_raise_lower_and_set_seats(world, capsys):
    assert run_seats(world, "--raise", "4") == 0
    assert "from 10 to 14" in capsys.readouterr().out
    assert run_seats(world, "--lower", "6") == 0
    assert run_seats(world, "--set", "0") == 0
    assert "[test]" in capsys.readouterr().out
    assert world.seats() == 0


def test_refused_seat_change_explains_why(world, capsys):
    assert run_seats(world, "--set", "99") == 1
    assert "assigned vehicles have 14 seats" in capsys.readouterr().err
