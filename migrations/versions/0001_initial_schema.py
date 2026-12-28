"""initial schema"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Needed by the constraint that stops a vehicle being on two runs at once.
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.create_table(
        "audit_events",
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("request_id", sa.String(), nullable=True),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("entity_type", sa.String(), nullable=False),
        sa.Column("entity_id", sa.BigInteger(), nullable=False),
        sa.Column("before", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_events")),
    )
    op.create_index(
        op.f("ix_audit_events_entity_type_entity_id"),
        "audit_events",
        ["entity_type", "entity_id"],
        unique=False,
    )
    op.create_table(
        "channels",
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channels")),
        sa.UniqueConstraint("code", name=op.f("uq_channels_code")),
    )
    op.create_table(
        "database_environment",
        sa.Column("only_row", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.CheckConstraint(
            "name IN ('development', 'test', 'sandbox', 'production')",
            name=op.f("ck_database_environment_known_name"),
        ),
        sa.CheckConstraint("only_row", name=op.f("ck_database_environment_only_row")),
        sa.PrimaryKeyConstraint("only_row", name=op.f("pk_database_environment")),
    )
    op.create_table(
        "products",
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("timezone", sa.String(), nullable=False),
        sa.Column("min_party", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("max_party", sa.BigInteger(), nullable=False),
        sa.Column("cutoff_seconds", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint("cutoff_seconds >= 0", name=op.f("ck_products_cutoff")),
        sa.CheckConstraint("max_party >= min_party", name=op.f("ck_products_max_party")),
        sa.CheckConstraint("min_party >= 1", name=op.f("ck_products_min_party")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_products")),
        sa.UniqueConstraint("code", name=op.f("uq_products_code")),
    )
    op.create_table(
        "vehicle_runs",
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seats_sellable", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint("ends_at > starts_at", name=op.f("ck_vehicle_runs_times")),
        sa.CheckConstraint("seats_sellable >= 0", name=op.f("ck_vehicle_runs_seats_sellable")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_vehicle_runs")),
    )
    op.create_table(
        "vehicles",
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("seats", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint("seats > 0", name=op.f("ck_vehicles_seats")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_vehicles")),
        sa.UniqueConstraint("name", name=op.f("uq_vehicles_name")),
    )
    op.create_table(
        "channel_products",
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("external_id", sa.String(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint(
            "length(external_id) BETWEEN 1 AND 255 AND position(chr(37) in external_id) = 0",
            name=op.f("ck_channel_products_external_id"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channels.id"], name=op.f("fk_channel_products_channel_id")
        ),
        sa.ForeignKeyConstraint(
            ["product_id"], ["products.id"], name=op.f("fk_channel_products_product_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channel_products")),
        sa.UniqueConstraint(
            "channel_id", "external_id", name=op.f("uq_channel_products_channel_id_external_id")
        ),
        sa.UniqueConstraint(
            "channel_id", "product_id", name=op.f("uq_channel_products_channel_id_product_id")
        ),
    )
    op.create_index(
        op.f("ix_channel_products_product_id"), "channel_products", ["product_id"], unique=False
    )
    op.create_table(
        "departures",
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("local_time", sa.Time(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("blocked", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["product_id"], ["products.id"], name=op.f("fk_departures_product_id")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["vehicle_runs.id"], name=op.f("fk_departures_run_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_departures")),
        sa.UniqueConstraint(
            "product_id",
            "local_date",
            "local_time",
            name=op.f("uq_departures_product_id_local_date_local_time"),
        ),
        sa.UniqueConstraint(
            "product_id", "starts_at", name=op.f("uq_departures_product_id_starts_at")
        ),
    )
    op.create_index(op.f("ix_departures_run_id"), "departures", ["run_id"], unique=False)
    op.create_table(
        "product_categories",
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("min_age", sa.BigInteger(), nullable=False),
        sa.Column("max_age", sa.BigInteger(), nullable=True),
        sa.Column("needs_adult", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint(
            "min_age >= 0 AND (max_age IS NULL OR max_age >= min_age)",
            name=op.f("ck_product_categories_ages"),
        ),
        sa.ForeignKeyConstraint(
            ["product_id"], ["products.id"], name=op.f("fk_product_categories_product_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_product_categories")),
        sa.UniqueConstraint(
            "product_id", "code", name=op.f("uq_product_categories_product_id_code")
        ),
    )
    op.create_table(
        "vehicle_assignments",
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("vehicle_id", sa.BigInteger(), nullable=False),
        sa.Column("period", postgresql.TSTZRANGE(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        postgresql.ExcludeConstraint(
            (sa.column("vehicle_id"), "="),
            (sa.column("period"), "&&"),
            using="gist",
            name="ex_vehicle_assignments_overlap",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["vehicle_runs.id"], name=op.f("fk_vehicle_assignments_run_id")
        ),
        sa.ForeignKeyConstraint(
            ["vehicle_id"], ["vehicles.id"], name=op.f("fk_vehicle_assignments_vehicle_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_vehicle_assignments")),
        sa.UniqueConstraint(
            "run_id", "vehicle_id", name=op.f("uq_vehicle_assignments_run_id_vehicle_id")
        ),
    )
    op.create_table(
        "reservations",
        sa.Column("reference", sa.String(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_reference", sa.String(), nullable=False),
        sa.Column("departure_id", sa.BigInteger(), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("seats", sa.BigInteger(), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("held_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('held', 'booked', 'cancelled', 'expired')",
            name=op.f("ck_reservations_known_status"),
        ),
        sa.CheckConstraint("held_until >= expires_at", name=op.f("ck_reservations_grace")),
        sa.CheckConstraint("seats > 0", name=op.f("ck_reservations_seats")),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channels.id"], name=op.f("fk_reservations_channel_id")
        ),
        sa.ForeignKeyConstraint(
            ["departure_id"], ["departures.id"], name=op.f("fk_reservations_departure_id")
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["vehicle_runs.id"], name=op.f("fk_reservations_run_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reservations")),
        sa.UniqueConstraint("reference", name=op.f("uq_reservations_reference")),
    )
    op.create_index(
        op.f("ix_reservations_departure_id"), "reservations", ["departure_id"], unique=False
    )
    op.create_index(
        "ix_reservations_run_held",
        "reservations",
        ["run_id"],
        unique=False,
        postgresql_where=sa.text("status = 'held'"),
    )
    op.create_index(
        "uq_reservations_active_hold",
        "reservations",
        ["channel_id", "channel_reference", "fingerprint"],
        unique=True,
        postgresql_where=sa.text("status = 'held'"),
    )
    op.create_table(
        "bookings",
        sa.Column("reference", sa.String(), nullable=False),
        sa.Column("reservation_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_reference", sa.String(), nullable=False),
        sa.Column("departure_id", sa.BigInteger(), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("seats", sa.BigInteger(), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("currency", sa.String(), nullable=True),
        sa.Column("contact_first_name", sa.String(), nullable=False),
        sa.Column("contact_last_name", sa.String(), nullable=False),
        sa.Column("contact_email", sa.String(), nullable=True),
        sa.Column("contact_phone", sa.String(), nullable=True),
        sa.Column("pickup", sa.String(), nullable=True),
        sa.Column("language", sa.String(), nullable=True),
        sa.Column("comment", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint(
            "(status = 'cancelled') = (cancelled_at IS NOT NULL)",
            name=op.f("ck_bookings_cancelled_at"),
        ),
        sa.CheckConstraint(
            "status IN ('confirmed', 'cancelled')", name=op.f("ck_bookings_known_status")
        ),
        sa.CheckConstraint("seats > 0", name=op.f("ck_bookings_seats")),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channels.id"], name=op.f("fk_bookings_channel_id")
        ),
        sa.ForeignKeyConstraint(
            ["departure_id"], ["departures.id"], name=op.f("fk_bookings_departure_id")
        ),
        sa.ForeignKeyConstraint(
            ["reservation_id"], ["reservations.id"], name=op.f("fk_bookings_reservation_id")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["vehicle_runs.id"], name=op.f("fk_bookings_run_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_bookings")),
        sa.UniqueConstraint("reference", name=op.f("uq_bookings_reference")),
        sa.UniqueConstraint("reservation_id", name=op.f("uq_bookings_reservation_id")),
    )
    op.create_index(op.f("ix_bookings_departure_id"), "bookings", ["departure_id"], unique=False)
    op.create_index(
        "ix_bookings_run_confirmed",
        "bookings",
        ["run_id"],
        unique=False,
        postgresql_where=sa.text("status = 'confirmed'"),
    )
    op.create_index(
        "uq_bookings_confirmed",
        "bookings",
        ["channel_id", "channel_reference", "fingerprint"],
        unique=True,
        postgresql_where=sa.text("status = 'confirmed'"),
    )
    op.create_table(
        "reservation_items",
        sa.Column("reservation_id", sa.BigInteger(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("count", sa.BigInteger(), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint("count > 0", name=op.f("ck_reservation_items_count")),
        sa.ForeignKeyConstraint(
            ["reservation_id"],
            ["reservations.id"],
            name=op.f("fk_reservation_items_reservation_id"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reservation_items")),
        sa.UniqueConstraint(
            "reservation_id", "category", name=op.f("uq_reservation_items_reservation_id_category")
        ),
    )
    op.create_table(
        "passengers",
        sa.Column("booking_id", sa.BigInteger(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("first_name", sa.String(), nullable=True),
        sa.Column("last_name", sa.String(), nullable=True),
        sa.Column("retail_price", sa.BigInteger(), nullable=True),
        sa.Column("ticket_code", sa.String(), nullable=False),
        sa.Column("redeemed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.CheckConstraint("retail_price >= 0", name=op.f("ck_passengers_retail_price")),
        sa.ForeignKeyConstraint(
            ["booking_id"], ["bookings.id"], name=op.f("fk_passengers_booking_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_passengers")),
        sa.UniqueConstraint("ticket_code", name=op.f("uq_passengers_ticket_code")),
    )
    op.create_index(op.f("ix_passengers_booking_id"), "passengers", ["booking_id"], unique=False)
    op.execute("""
        CREATE FUNCTION reject_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'audit events cannot be changed or deleted';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER audit_events_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_events
        FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_change()
    """)


def downgrade() -> None:
    op.drop_index(op.f("ix_passengers_booking_id"), table_name="passengers")
    op.drop_table("passengers")
    op.drop_table("reservation_items")
    op.drop_index(
        "uq_bookings_confirmed",
        table_name="bookings",
        postgresql_where=sa.text("status = 'confirmed'"),
    )
    op.drop_index(
        "ix_bookings_run_confirmed",
        table_name="bookings",
        postgresql_where=sa.text("status = 'confirmed'"),
    )
    op.drop_index(op.f("ix_bookings_departure_id"), table_name="bookings")
    op.drop_table("bookings")
    op.drop_index(
        "uq_reservations_active_hold",
        table_name="reservations",
        postgresql_where=sa.text("status = 'held'"),
    )
    op.drop_index(
        "ix_reservations_run_held",
        table_name="reservations",
        postgresql_where=sa.text("status = 'held'"),
    )
    op.drop_index(op.f("ix_reservations_departure_id"), table_name="reservations")
    op.drop_table("reservations")
    op.drop_table("vehicle_assignments")
    op.drop_table("product_categories")
    op.drop_index(op.f("ix_departures_run_id"), table_name="departures")
    op.drop_table("departures")
    op.drop_index(op.f("ix_channel_products_product_id"), table_name="channel_products")
    op.drop_table("channel_products")
    op.drop_table("vehicles")
    op.drop_table("vehicle_runs")
    op.drop_table("products")
    op.drop_table("database_environment")
    op.drop_table("channels")
    op.drop_index(op.f("ix_audit_events_entity_type_entity_id"), table_name="audit_events")
    op.drop_table("audit_events")
    op.execute("DROP FUNCTION reject_audit_change()")
