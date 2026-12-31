"""Database tables. Rules live in `horizon.engine`; constraints here are the backstop."""

from datetime import date, datetime, time
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    MetaData,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSTZRANGE, ExcludeConstraint, Range
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {
        int: BigInteger,
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB(none_as_null=True),
        list[dict[str, Any]]: JSONB(none_as_null=True),
    }


class WithId:
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)


class DatabaseEnvironment(Base):
    """One row naming the environment this database belongs to."""

    __tablename__ = "database_environment"
    __table_args__ = (
        CheckConstraint("only_row", name="only_row"),
        CheckConstraint(
            "name IN ('development', 'test', 'sandbox', 'production')", name="known_name"
        ),
    )
    only_row: Mapped[bool] = mapped_column(primary_key=True, server_default=text("true"))
    name: Mapped[str]


class Channel(WithId, Base):
    """A place bookings come from: GetYourGuide, Viator, the website, the phone."""

    __tablename__ = "channels"
    code: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str]
    # Whether this channel wants to be told when seats sell out or open up.
    notify_availability: Mapped[bool] = mapped_column(server_default=text("false"))


class Product(WithId, Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("min_party >= 1", name="min_party"),
        CheckConstraint("max_party >= min_party", name="max_party"),
        CheckConstraint("cutoff_seconds >= 0", name="cutoff"),
    )
    code: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str]
    timezone: Mapped[str]
    min_party: Mapped[int] = mapped_column(server_default=text("1"))
    max_party: Mapped[int]
    cutoff_seconds: Mapped[int] = mapped_column(server_default=text("0"))
    active: Mapped[bool] = mapped_column(server_default=text("true"))
    # Often sells out: also announce changes when few seats are left.
    high_demand: Mapped[bool] = mapped_column(server_default=text("false"))

    categories: Mapped[list["ProductCategory"]] = relationship(order_by="ProductCategory.id")


class ProductCategory(WithId, Base):
    __tablename__ = "product_categories"
    __table_args__ = (
        UniqueConstraint("product_id", "code"),
        CheckConstraint("min_age >= 0 AND (max_age IS NULL OR max_age >= min_age)", name="ages"),
    )
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    code: Mapped[str]
    min_age: Mapped[int]
    max_age: Mapped[int | None]
    needs_adult: Mapped[bool] = mapped_column(server_default=text("false"))


class ChannelProduct(WithId, Base):
    """The product ID a channel uses, and whether it may currently sell the product."""

    __tablename__ = "channel_products"
    __table_args__ = (
        UniqueConstraint("channel_id", "external_id"),
        UniqueConstraint("channel_id", "product_id"),
        CheckConstraint(
            # chr(37) is the percent sign, which GetYourGuide cannot handle in product IDs.
            "length(external_id) BETWEEN 1 AND 255 AND position(chr(37) in external_id) = 0",
            name="external_id",
        ),
    )
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    external_id: Mapped[str]
    active: Mapped[bool] = mapped_column(server_default=text("true"))

    product: Mapped[Product] = relationship()


class Vehicle(WithId, Base):
    __tablename__ = "vehicles"
    __table_args__ = (CheckConstraint("seats > 0", name="seats"),)
    name: Mapped[str] = mapped_column(unique=True)
    seats: Mapped[int]


class VehicleRun(WithId, Base):
    """One trip with one pool of seats. Every departure on the run sells from that pool."""

    __tablename__ = "vehicle_runs"
    __table_args__ = (
        CheckConstraint("seats_sellable >= 0", name="seats_sellable"),
        CheckConstraint("ends_at > starts_at", name="times"),
    )
    name: Mapped[str]
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    # The seats this system may sell. Changed only through `inventory.change_seats`.
    seats_sellable: Mapped[int]


class VehicleAssignment(WithId, Base):
    __tablename__ = "vehicle_assignments"
    __table_args__ = (
        ExcludeConstraint(
            ("vehicle_id", "="), ("period", "&&"), name="ex_vehicle_assignments_overlap"
        ),
        UniqueConstraint("run_id", "vehicle_id"),
    )
    run_id: Mapped[int] = mapped_column(ForeignKey("vehicle_runs.id"))
    vehicle_id: Mapped[int] = mapped_column(ForeignKey("vehicles.id"))
    period: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)


class Departure(WithId, Base):
    __tablename__ = "departures"
    __table_args__ = (
        UniqueConstraint("product_id", "starts_at"),
        UniqueConstraint("product_id", "local_date", "local_time"),
        CheckConstraint("cancelled_at IS NULL OR blocked", name="cancelled_is_blocked"),
        Index(None, "local_date"),
    )
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    run_id: Mapped[int] = mapped_column(ForeignKey("vehicle_runs.id"), index=True)
    # The local date and time are the source of truth. `starts_at` is calculated from them
    # and must be recalculated if a government changes the timezone rules.
    local_date: Mapped[date]
    local_time: Mapped[time]
    starts_at: Mapped[datetime]
    blocked: Mapped[bool] = mapped_column(server_default=text("false"))
    # The tour will not run. Its bookings stay until each channel cancels them.
    cancelled_at: Mapped[datetime | None]

    product: Mapped[Product] = relationship()


class Reservation(WithId, Base):
    """A temporary hold on seats."""

    __tablename__ = "reservations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('held', 'booked', 'cancelled', 'expired')", name="known_status"
        ),
        CheckConstraint("seats > 0", name="seats"),
        CheckConstraint("held_until >= expires_at", name="grace"),
        Index(
            "uq_reservations_active_hold",
            "channel_id",
            "channel_reference",
            "fingerprint",
            unique=True,
            postgresql_where=text("status = 'held'"),
        ),
        Index("ix_reservations_run_held", "run_id", postgresql_where=text("status = 'held'")),
    )
    reference: Mapped[str] = mapped_column(unique=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    channel_reference: Mapped[str]
    departure_id: Mapped[int] = mapped_column(ForeignKey("departures.id"), index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("vehicle_runs.id"))
    seats: Mapped[int]
    fingerprint: Mapped[str]
    status: Mapped[str]
    # `expires_at` is what the channel is told; seats are kept until `held_until`.
    expires_at: Mapped[datetime]
    held_until: Mapped[datetime]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    items: Mapped[list["ReservationItem"]] = relationship(order_by="ReservationItem.id")
    departure: Mapped[Departure] = relationship()


class ReservationItem(WithId, Base):
    __tablename__ = "reservation_items"
    __table_args__ = (
        UniqueConstraint("reservation_id", "category"),
        CheckConstraint("count > 0", name="count"),
    )
    reservation_id: Mapped[int] = mapped_column(ForeignKey("reservations.id"))
    category: Mapped[str]
    count: Mapped[int]


class Booking(WithId, Base):
    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint("status IN ('confirmed', 'cancelled')", name="known_status"),
        CheckConstraint("(status = 'cancelled') = (cancelled_at IS NOT NULL)", name="cancelled_at"),
        CheckConstraint("seats > 0", name="seats"),
        Index(
            "uq_bookings_confirmed",
            "channel_id",
            "channel_reference",
            "fingerprint",
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
        ),
        Index("ix_bookings_run_confirmed", "run_id", postgresql_where=text("status = 'confirmed'")),
    )
    reference: Mapped[str] = mapped_column(unique=True)
    reservation_id: Mapped[int] = mapped_column(ForeignKey("reservations.id"), unique=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    channel_reference: Mapped[str]
    departure_id: Mapped[int] = mapped_column(ForeignKey("departures.id"), index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("vehicle_runs.id"))
    seats: Mapped[int]
    fingerprint: Mapped[str]
    status: Mapped[str]
    currency: Mapped[str | None]
    contact_first_name: Mapped[str]
    contact_last_name: Mapped[str]
    contact_email: Mapped[str | None]
    contact_phone: Mapped[str | None]
    pickup: Mapped[str | None]
    language: Mapped[str | None]
    comment: Mapped[str | None]
    # Everyone the channel named, when it named more people than the contact.
    travelers: Mapped[list[dict[str, Any]] | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    cancelled_at: Mapped[datetime | None]
    anonymised_at: Mapped[datetime | None]

    passengers: Mapped[list["Passenger"]] = relationship(order_by="Passenger.id")
    departure: Mapped[Departure] = relationship()


class Passenger(WithId, Base):
    """One person, one seat, one ticket."""

    __tablename__ = "passengers"
    __table_args__ = (CheckConstraint("retail_price >= 0", name="retail_price"),)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), index=True)
    category: Mapped[str]
    first_name: Mapped[str | None]
    last_name: Mapped[str | None]
    # In the currency's minor unit (cents), as charged by the channel.
    retail_price: Mapped[int | None]
    ticket_code: Mapped[str] = mapped_column(unique=True)
    redeemed_at: Mapped[datetime | None]


class NotificationOutbox(WithId, Base):
    """A departure a channel must be told about.

    Written in the same transaction as the change. It holds no seat numbers: the current
    number is read when sending, so several quick changes become one message.
    """

    __tablename__ = "notification_outbox"
    __table_args__ = (UniqueConstraint("channel_id", "departure_id"),)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    departure_id: Mapped[int] = mapped_column(ForeignKey("departures.id"))
    # Goes up with every new change, so a change made while sending is not lost.
    version: Mapped[int] = mapped_column(server_default=text("1"))
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(index=True)
    # Set when the channel refused it and repeating would not help.
    failed_at: Mapped[datetime | None]
    last_error: Mapped[str | None]

    channel: Mapped[Channel] = relationship()
    departure: Mapped[Departure] = relationship()


class ApiExchange(WithId, Base):
    """One message to or from a partner and its answer, without personal data.

    Kept for a limited time.
    """

    __tablename__ = "api_exchanges"
    at: Mapped[datetime] = mapped_column(index=True)
    channel: Mapped[str]
    request_id: Mapped[str] = mapped_column(unique=True)
    endpoint: Mapped[str]
    request: Mapped[dict[str, Any] | None]
    response: Mapped[dict[str, Any]]
    error_code: Mapped[str | None]
    duration_ms: Mapped[int]


class StaffUser(WithId, Base):
    """A person who may use the staff page. Never deleted: the audit trail names them."""

    __tablename__ = "staff_users"
    __table_args__ = (CheckConstraint("role IN ('manager', 'viewer')", name="known_role"),)
    name: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]
    role: Mapped[str]
    active: Mapped[bool] = mapped_column(server_default=text("true"))


class StaffSession(WithId, Base):
    """Someone who is logged in. Only a hash of the browser's token is kept."""

    __tablename__ = "staff_sessions"
    token_hash: Mapped[str] = mapped_column(unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("staff_users.id"), index=True)
    expires_at: Mapped[datetime]

    user: Mapped[StaffUser] = relationship()


class AuditEvent(WithId, Base):
    """Append-only: a database trigger rejects changes and deletions."""

    __tablename__ = "audit_events"
    __table_args__ = (Index(None, "entity_type", "entity_id"),)
    at: Mapped[datetime]
    actor: Mapped[str]
    request_id: Mapped[str | None]
    action: Mapped[str]
    entity_type: Mapped[str]
    entity_id: Mapped[int]
    before: Mapped[dict[str, Any] | None]
    after: Mapped[dict[str, Any] | None]
    reason: Mapped[str | None]
