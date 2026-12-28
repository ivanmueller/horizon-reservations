"""Staff command line. Run `horizon --help`."""

import argparse
import sys
from collections.abc import Sequence
from datetime import date, time

from sqlalchemy import select
from sqlalchemy.orm import Session

from horizon.audit import Actor
from horizon.clock import system_clock
from horizon.config import get_settings
from horizon.db import check_environment, label_database, make_engine
from horizon.engine.errors import EngineError, ProductNotFound
from horizon.engine.inventory import change_seats, find_run_id
from horizon.localtime import InvalidLocalTime, check_timezone_data, to_utc
from horizon.models import Product


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="horizon")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "label-database", help="mark a new database with this environment's name (once)"
    )
    seats = commands.add_parser(
        "seats",
        help="raise or lower the seats we may sell on a departure",
        description="Products that share the vehicle share the limit, so all of them change.",
    )
    seats.add_argument("product", help="product code")
    seats.add_argument("date", type=date.fromisoformat, help="local date, YYYY-MM-DD")
    seats.add_argument("time", type=time.fromisoformat, help="local time, HH:MM")
    amount = seats.add_mutually_exclusive_group(required=True)
    amount.add_argument("--set", type=int, metavar="N", help="new number of seats")
    amount.add_argument("--raise", type=_positive, metavar="N", dest="raise_by")
    amount.add_argument("--lower", type=_positive, metavar="N", dest="lower_by")
    seats.add_argument("--by", required=True, metavar="NAME", help="who is making the change")
    seats.add_argument("--reason", required=True)
    return parser


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    check_timezone_data()
    engine = make_engine(settings.database_url.get_secret_value())
    if args.command == "label-database":
        label_database(engine, settings.environment)
        print(f"This database belongs to {settings.environment.value}.")
        return 0

    check_environment(engine, settings.environment)
    change_by = args.raise_by or (-args.lower_by if args.lower_by else None)
    try:
        with Session(engine) as session, session.begin():
            timezone = session.scalar(select(Product.timezone).where(Product.code == args.product))
            if timezone is None:
                raise ProductNotFound(f"Unknown product {args.product!r}.")
            run_id = find_run_id(session, args.product, to_utc(args.date, args.time, timezone))
            change = change_seats(
                session,
                run_id,
                set_to=args.set,
                change_by=change_by,
                actor=Actor(f"staff:{args.by}"),
                reason=args.reason,
                now=system_clock,
            )
    except (EngineError, InvalidLocalTime) as error:
        print(f"Not changed: {error}", file=sys.stderr)
        return 1
    print(
        f"[{settings.environment.value}] Seats changed from {change.before} to {change.after}. "
        f"{change.committed} sold or held, {change.available} left."
    )
    return 0
