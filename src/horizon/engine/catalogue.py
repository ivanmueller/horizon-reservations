"""Setting up runs, vehicles and departures."""

from datetime import date, time

from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.orm import Session

from horizon.engine.errors import InvalidRequest
from horizon.localtime import to_utc
from horizon.models import Departure, Product, Vehicle, VehicleAssignment, VehicleRun


def add_departure(
    session: Session, product: Product, run: VehicleRun, local_date: date, local_time: time
) -> Departure:
    starts_at = to_utc(local_date, local_time, product.timezone)
    if not run.starts_at <= starts_at < run.ends_at:
        raise InvalidRequest(
            f"{local_date} {local_time:%H:%M} is outside the time its vehicle is scheduled for."
        )
    departure = Departure(
        product_id=product.id,
        run_id=run.id,
        local_date=local_date,
        local_time=local_time,
        starts_at=starts_at,
    )
    session.add(departure)
    session.flush()
    return departure


def assign_vehicle(session: Session, run: VehicleRun, vehicle: Vehicle) -> None:
    """The database rejects a vehicle that is already on an overlapping run."""
    session.add(
        VehicleAssignment(
            run_id=run.id, vehicle_id=vehicle.id, period=Range(run.starts_at, run.ends_at)
        )
    )
    session.flush()
