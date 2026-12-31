"""Staff command line. Run `horizon --help`."""

import argparse
import logging
import signal
import sys
import threading
import tomllib
from collections.abc import Callable, Sequence
from datetime import date, time
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from horizon import audit, setup_file
from horizon.audit import SYSTEM, Actor
from horizon.clock import system_clock
from horizon.config import Settings, get_settings
from horizon.db import check_environment, label_database, make_engine, make_web_engine
from horizon.engine import inventory
from horizon.engine.errors import EngineError, InvalidRequest, ProductNotFound
from horizon.localtime import InvalidLocalTime, check_timezone_data, to_utc
from horizon.logs import use_json_logs
from horizon.models import (
    ApiExchange,
    AuditEvent,
    Booking,
    Channel,
    ChannelProduct,
    Departure,
    NotificationOutbox,
    Product,
    VehicleRun,
)
from horizon.release import ReleaseSettings, prepare_database
from horizon.staff import accounts
from horizon.worker import prepare_worker

Command = Callable[[Session, argparse.Namespace], str]


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _departure(session: Session, args: argparse.Namespace) -> Departure:
    return inventory.find_departure(
        session, args.product, to_utc(args.date, args.time, _timezone(session, args.product))
    )


def _timezone(session: Session, product: str) -> str:
    timezone = session.scalar(select(Product.timezone).where(Product.code == product))
    if timezone is None:
        raise ProductNotFound(f"Unknown product {product!r}.")
    return timezone


def _actor(args: argparse.Namespace) -> Actor:
    return Actor(f"staff:{args.by}")


# --- commands ---


def _seats(session: Session, args: argparse.Namespace) -> str:
    change = inventory.change_seats(
        session,
        _departure(session, args).run_id,
        set_to=args.set,
        change_by=args.raise_by or (-args.lower_by if args.lower_by else None),
        actor=_actor(args),
        reason=args.reason,
        now=system_clock,
    )
    return (
        f"Seats changed from {change.before} to {change.after}. "
        f"{change.committed} sold or held, {change.available} left."
    )


def _block(session: Session, args: argparse.Namespace) -> str:
    blocked = args.command == "block"
    inventory.set_blocked(
        session,
        _departure(session, args),
        blocked,
        actor=_actor(args),
        reason=args.reason,
        now=system_clock,
    )
    return "Blocked. Existing bookings are kept." if blocked else "Open for sale again."


def _pause(session: Session, args: argparse.Namespace) -> str:
    listing = session.scalar(
        select(ChannelProduct)
        .join(Channel)
        .join(ChannelProduct.product)
        .where(Channel.code == args.channel, Product.code == args.product)
    )
    if listing is None:
        raise ProductNotFound(f"{args.product!r} is not listed on {args.channel!r}.")
    inventory.set_listing_active(
        session,
        args.channel,
        listing.external_id,
        args.command == "resume",
        actor=_actor(args),
        reason=args.reason,
        now=system_clock,
    )
    return f"{args.product} is {args.command}d on {args.channel}."


def _departures(session: Session, args: argparse.Namespace) -> str:
    last = args.last_date or args.date
    timezone = ZoneInfo(_timezone(session, args.product))
    rows = session.execute(
        select(Departure, VehicleRun)
        .join(VehicleRun, VehicleRun.id == Departure.run_id)
        .join(Departure.product)
        .where(Product.code == args.product, Departure.local_date.between(args.date, last))
        .order_by(Departure.starts_at)
    ).all()
    if not rows:
        return "No departures."
    committed = inventory.committed_seats(session, (run.id for _, run in rows), system_clock())
    lines = ["date        time   limit  taken  left   (the whole vehicle, all products)"]
    for departure, run in rows:
        local = departure.starts_at.astimezone(timezone)
        taken = committed[run.id]
        lines.append(
            f"{local:%Y-%m-%d  %H:%M}  {run.seats_sellable:5}  {taken:5}  "
            f"{max(0, run.seats_sellable - taken):4}" + ("   BLOCKED" if departure.blocked else "")
        )
    return "\n".join(lines)


def _booking(session: Session, args: argparse.Namespace) -> str:
    rows = session.execute(
        select(Booking, Channel, Product)
        .join(Channel, Channel.id == Booking.channel_id)
        .join(Departure, Departure.id == Booking.departure_id)
        .join(Product, Product.id == Departure.product_id)
        .where(
            (Booking.reference == args.reference) | (Booking.channel_reference == args.reference)
        )
        .order_by(Booking.created_at)
    ).all()
    if not rows:
        return "No booking with that reference."
    blocks = []
    for booking, channel, product in rows:
        local = booking.departure.starts_at.astimezone(ZoneInfo(product.timezone))
        party: dict[str, int] = {}
        for passenger in booking.passengers:
            party[passenger.category] = party.get(passenger.category, 0) + 1
        details = {
            "Booking": f"{booking.reference} ({booking.status})",
            "Channel": f"{channel.name}, {booking.channel_reference}",
            "Departure": f"{product.name}, {local:%Y-%m-%d %H:%M}",
            "Passengers": ", ".join(f"{count} {code}" for code, count in party.items()),
            "Contact": f"{booking.contact_first_name} {booking.contact_last_name}",
            "Email": booking.contact_email,
            "Phone": booking.contact_phone,
            "Pickup": booking.pickup,
            "Language": booking.language,
            "Comment": booking.comment,
        }
        blocks.append("\n".join(f"{k + ':':12}{v}" for k, v in details.items() if v))
    return "\n\n".join(blocks)


def _load(session: Session, args: argparse.Namespace) -> str:
    try:
        content = setup_file.SetupFile.model_validate(tomllib.loads(args.file.read_text()))
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as error:
        raise InvalidRequest(f"{args.file}: {error}") from None
    try:
        counts = setup_file.load(session, content, actor=_actor(args), now=system_clock)
    except IntegrityError as error:
        if "ex_vehicle_assignments_overlap" in str(error.orig):
            raise InvalidRequest("A vehicle would be on two runs at the same time.") from None
        raise
    return "\n".join(f"{n:5}  {name}" for name, n in sorted(counts.items())) or "Nothing to do."


def _notifications(session: Session, args: argparse.Namespace) -> str:
    channel = session.scalar(select(Channel).where(Channel.code == args.channel))
    if channel is None:
        raise InvalidRequest(f"Unknown channel {args.channel!r}.")
    switched = select(AuditEvent.id).where(
        AuditEvent.action == "channel.notifications_changed", AuditEvent.entity_id == channel.id
    )
    decided = args.first_time and session.scalar(switched.limit(1)) is not None
    if args.action in ("on", "off") and not decided:
        wanted = args.action == "on"
        audit.record(
            session,
            at=system_clock(),
            actor=_actor(args),
            action="channel.notifications_changed",
            entity_type="channel",
            entity_id=channel.id,
            before={"on": channel.notify_availability},
            after={"on": wanted},
        )
        channel.notify_availability = wanted
    if args.action == "retry":
        session.execute(
            update(NotificationOutbox)
            .where(NotificationOutbox.channel_id == channel.id)
            .values(failed_at=None, next_attempt_at=system_clock())
        )
    session.flush()
    rows = session.execute(
        select(
            NotificationOutbox.failed_at.isnot(None), NotificationOutbox.last_error, func.count()
        )
        .where(NotificationOutbox.channel_id == channel.id)
        .group_by(NotificationOutbox.failed_at.isnot(None), NotificationOutbox.last_error)
    ).all()
    lines = [
        f"Notifications to {channel.name} are {'on' if channel.notify_availability else 'off'}."
    ]
    lines += [
        f"{count:5}  {'refused' if failed else 'waiting'}{f' ({error})' if error else ''}"
        for failed, error, count in rows
    ]
    sent = session.scalars(
        select(ApiExchange)
        .where(ApiExchange.channel == channel.code, ApiExchange.endpoint.startswith("sent: "))
        .order_by(ApiExchange.id.desc())
        .limit(5)
    ).all()
    lines.append("Latest messages:" if sent else "No messages sent in the last 90 days.")
    for message in sent:
        seats = ", ".join(
            f"{slot['productId']} {slot['dateTime']} = {slot['vacancies']}"
            for slot in ((message.request or {}).get("data") or {}).get("availabilities", [])[:3]
        )
        answer = message.error_code or "accepted"
        lines.append(f"  {message.at:%Y-%m-%d %H:%M:%S} UTC  {answer}  {seats}")
    return "\n".join(lines)


# --- start-up ---


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="horizon")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    who = argparse.ArgumentParser(add_help=False)
    who.add_argument("--by", required=True, metavar="NAME", help="who is making the change")
    why = argparse.ArgumentParser(add_help=False, parents=[who])
    why.add_argument("--reason", required=True)
    where = argparse.ArgumentParser(add_help=False)
    where.add_argument("product", help="product code")
    where.add_argument("date", type=date.fromisoformat, help="local date, YYYY-MM-DD")
    where.add_argument("time", type=time.fromisoformat, help="local time, HH:MM")

    listing = commands.add_parser("departures", help="show departures and their seats")
    listing.add_argument("product")
    listing.add_argument("date", type=date.fromisoformat)
    listing.add_argument("last_date", type=date.fromisoformat, nargs="?")
    listing.set_defaults(run=_departures)

    booking = commands.add_parser("booking", help="find bookings by our or the channel's reference")
    booking.add_argument("reference")
    booking.set_defaults(run=_booking)

    seats = commands.add_parser(
        "seats",
        parents=[where, why],
        help="raise or lower the seats we may sell on a departure",
        description="Products that share the vehicle share the limit, so all of them change.",
    )
    amount = seats.add_mutually_exclusive_group(required=True)
    amount.add_argument("--set", type=int, metavar="N", help="new number of seats")
    amount.add_argument("--raise", type=_positive, metavar="N", dest="raise_by")
    amount.add_argument("--lower", type=_positive, metavar="N", dest="lower_by")
    seats.set_defaults(run=_seats)

    for name, text in (
        ("block", "stop selling one departure"),
        ("unblock", "sell a blocked departure again"),
    ):
        commands.add_parser(name, parents=[where, why], help=text).set_defaults(run=_block)
    for name, text in (
        ("pause", "stop selling a product on one channel"),
        ("resume", "sell a paused product again"),
    ):
        pause = commands.add_parser(name, parents=[why], help=text)
        pause.add_argument("product")
        pause.add_argument("--channel", required=True)
        pause.set_defaults(run=_pause)

    load = commands.add_parser(
        "load", parents=[who], help="add products and departures from a setup file"
    )
    load.add_argument("file", type=Path)
    load.set_defaults(run=_load)

    notify = commands.add_parser(
        "notifications", parents=[who], help="see, switch or retry availability notifications"
    )
    notify.add_argument("channel")
    notify.add_argument("action", choices=["status", "on", "off", "retry"])
    notify.add_argument(
        "--first-time", action="store_true", help="do nothing if it was ever switched before"
    )
    notify.set_defaults(run=_notifications)

    commands.add_parser("worker", help="run the background worker")
    commands.add_parser(
        "label-database", help="mark a new database with this environment's name (once)"
    )
    commands.add_parser(
        "prepare-database",
        help="update the schema and the application's database account (each release)",
    )
    return parser


def _run_worker(settings: Settings) -> None:
    if settings.environment.hosted:
        use_json_logs()
    else:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    engine = make_web_engine(settings.database_url.get_secret_value())
    work = prepare_worker(settings, engine)
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    work(stop)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    check_timezone_data()
    engine = make_engine(settings.database_url.get_secret_value())
    if args.command == "label-database":
        label_database(engine, settings.environment)
        print(f"This database belongs to {settings.environment.value}.")
        return 0

    if args.command == "prepare-database":
        release = ReleaseSettings()
        password = release.app_database_password
        prepare_database(
            engine, settings.environment, password.get_secret_value() if password else None
        )
        if release.staff_password:
            with Session(engine) as session, session.begin():
                accounts.set_owner_password(
                    session, release.staff_password.get_secret_value(), SYSTEM, system_clock
                )
        print(f"The {settings.environment.value} database is ready.")
        return 0

    check_environment(engine, settings.environment)
    if args.command == "worker":
        _run_worker(settings)
        return 0
    command: Command = args.run
    try:
        with Session(engine) as session, session.begin():
            message = command(session, args)
    except (EngineError, InvalidLocalTime) as error:
        print(f"Not done: {error}", file=sys.stderr)
        return 1
    print(f"[{settings.environment.value}]\n{message}")
    return 0
