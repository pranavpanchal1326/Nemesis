"""Phase 12: the local OpenStreetMap cache (B-12.4).

Revision ID: 0b454ebd15de
Revises: a7c4e92d15b8
Create Date: 2026-12-03 14:45:50.167799

§13.1 weighs four severity components. Two of them — ``road_class`` and
``poi_proximity`` — are properties of the street network, and until this
migration there was nowhere in the database for a street network to live, so
both took the rubric's ``missing_component_score`` on every score ever written.
These three tables are where OSM lands.

**No ``tenant_id`` on any of the three, and that is the one thing to challenge
in review.** Every other domain table in this schema carries one. A road's
``highway`` tag is public geography: two tenants whose wards overlap are looking
at the same tarmac, and partitioning the cache per tenant would multiply the
storage and — far worse — the outbound request volume against a service with a
published fair-use policy, to produce byte-identical rows. Nothing
tenant-specific is stored or inferable here; a tile row says that somebody asked
about a 2.4 km square, which is not a fact about a complaint. The tenant
boundary stays exactly where it was, on ``complaints`` and on the events.

**``osm_tiles`` is bookkeeping, not data, and the system cannot work without
it.** A nearest-road query over an unmapped area and over an *unfetched* area
both return nothing, and the difference between them is the difference between a
measured "no road nearby" and a component that must be declared absent — which
§13.1 owes a citizen. A tile row is what makes those two distinguishable, and it
is also the natural unit to fetch, expire and retry.

**Both tile indexes are partial, and in opposite directions.** The warmer wants
the squares that are *not* ready, which on a warm cache is almost none of them;
the refresher wants the ones that are ready and expired. A full index on either
column would be mostly rows the querying side never looks at, on a table that
takes a write per fetched square.

**The GiST indexes are declared here and suppressed in the model.** GeoAlchemy2
emits its own ``idx_<table>_<column>`` for a geography column unless told not
to, which would mean two identical indexes on the column every lookup scans —
doubling the write cost of a cache fill for nothing. ``spatial_index=False`` in
``db/models/osm.py`` is the other half of this decision.

Reversible: ``downgrade`` drops all three. The cache holds no history and no
citizen data — losing it costs two components until the warmer refills, which is
precisely the documented cold-start state.
"""

from __future__ import annotations

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa

from alembic import op

revision: str = "0b454ebd15de"
down_revision: str | None = "a7c4e92d15b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "osm_tiles",
        sa.Column("z", sa.SmallInteger(), nullable=False),
        sa.Column("x", sa.Integer(), nullable=False),
        sa.Column("y", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("road_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("poi_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'ready', 'failed')",
            name=op.f("ck_osm_tiles_status_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_osm_tiles")),
        sa.UniqueConstraint("z", "x", "y", name="uq_osm_tiles_z_x_y"),
    )
    op.create_index(
        "ix_osm_tiles_expiry",
        "osm_tiles",
        ["expires_at"],
        unique=False,
        postgresql_where="status = 'ready'",
    )
    op.create_index(
        "ix_osm_tiles_pending",
        "osm_tiles",
        ["requested_at"],
        unique=False,
        postgresql_where="status <> 'ready'",
    )

    op.create_table(
        "osm_roads",
        sa.Column("tile_id", sa.UUID(), nullable=False),
        sa.Column("osm_id", sa.BigInteger(), nullable=False),
        sa.Column("highway", sa.String(length=64), nullable=False),
        sa.Column(
            "geom",
            geoalchemy2.types.Geography(
                geometry_type="LINESTRING",
                srid=4326,
                dimension=2,
                spatial_index=False,
                from_text="ST_GeogFromText",
                name="geography",
                nullable=False,
            ),
            nullable=False,
        ),
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tile_id"],
            ["osm_tiles.id"],
            name="fk_osm_roads_tile_id_osm_tiles",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_osm_roads")),
        sa.UniqueConstraint("tile_id", "osm_id", name="uq_osm_roads_tile_osm_id"),
    )
    op.create_index(
        "ix_osm_roads_geom", "osm_roads", ["geom"], unique=False, postgresql_using="gist"
    )
    op.create_index(op.f("ix_osm_roads_tile_id"), "osm_roads", ["tile_id"], unique=False)

    op.create_table(
        "osm_pois",
        sa.Column("tile_id", sa.UUID(), nullable=False),
        sa.Column("osm_id", sa.BigInteger(), nullable=False),
        sa.Column("amenity", sa.String(length=64), nullable=False),
        sa.Column(
            "geom",
            geoalchemy2.types.Geography(
                geometry_type="POINT",
                srid=4326,
                dimension=2,
                spatial_index=False,
                from_text="ST_GeogFromText",
                name="geography",
                nullable=False,
            ),
            nullable=False,
        ),
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tile_id"],
            ["osm_tiles.id"],
            name="fk_osm_pois_tile_id_osm_tiles",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_osm_pois")),
        sa.UniqueConstraint("tile_id", "osm_id", name="uq_osm_pois_tile_osm_id"),
    )
    op.create_index("ix_osm_pois_geom", "osm_pois", ["geom"], unique=False, postgresql_using="gist")
    op.create_index(op.f("ix_osm_pois_tile_id"), "osm_pois", ["tile_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_osm_pois_tile_id"), table_name="osm_pois")
    op.drop_index("ix_osm_pois_geom", table_name="osm_pois", postgresql_using="gist")
    op.drop_table("osm_pois")
    op.drop_index(op.f("ix_osm_roads_tile_id"), table_name="osm_roads")
    op.drop_index("ix_osm_roads_geom", table_name="osm_roads", postgresql_using="gist")
    op.drop_table("osm_roads")
    op.drop_index(
        "ix_osm_tiles_pending", table_name="osm_tiles", postgresql_where="status <> 'ready'"
    )
    op.drop_index(
        "ix_osm_tiles_expiry", table_name="osm_tiles", postgresql_where="status = 'ready'"
    )
    op.drop_table("osm_tiles")
