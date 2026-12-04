"""The local OpenStreetMap cache — Phase 12, B-12.4.

§13.1 weighs two components this repository could not measure: ``road_class``
(how significant the affected location is) and ``poi_proximity`` (how close the
defect is to a school or hospital). Both are properties of the *street network*,
which is not tenant data and is not in any event log. They come from OSM, and
these three tables are where OSM lands.

**Why a cache at all, rather than querying Overpass per complaint.** The
severity stage runs inside the pipeline's transaction, on the critical path of a
citizen's submission. A stage that made an outbound HTTP call to a volunteer-run
service would hand a third party the ability to hold a worker slot open — the
same argument ``webhooks`` and ``ollama`` make, and the reason both are
asynchronous. So the stage reads *only* these tables, and filling them is
somebody else's job on somebody else's clock (``enrichment.warm``).

**Why there is no ``tenant_id`` on any of them, stated here because its absence
is the kind of thing a reviewer should challenge.** A road's ``highway`` tag is
public geography. Two tenants whose wards overlap are looking at the same
tarmac, and partitioning the cache per tenant would multiply both the storage
and — far worse — the outbound request volume against a service with a published
fair-use policy, to produce byte-identical rows. Nothing tenant-specific is
stored, derived or inferable here: a tile row says that somebody, somewhere,
asked about a 2.4 km square, which is not a fact about a complaint. The tenant
boundary that matters is enforced where it always was, on ``complaints`` and on
the events — the enrichment reads a coordinate and returns two floats.

**Why tiles rather than a radius query against one big table.** The cache needs
to answer a question no geometry index can: *have we ever looked here?* A
nearest-road query over an empty area and over an unfetched area both return
nothing, and the difference between them is the difference between a measured
"no mapped road nearby" and an unmeasured component that must be declared
absent (§13.1 owes a citizen that distinction — see ``severity.measure``). A
tile row is that bookkeeping, and it is also the natural unit to fetch, expire
and retry.

**Why the geometry is ``Geography`` and not ``Geometry``.** Every question asked
of these rows is a distance in metres — "the nearest road within 50 m", "a
school within 200 m". ``Geography`` answers that in metres on the spheroid;
``Geometry`` in SRID 4326 answers it in *degrees*, which near Pune would make a
200 m radius wrong by about 10% in longitude and would get silently worse the
further from the equator a tenant deployed. Phase 5's ``Zone.boundary`` is
``Geography`` for the same reason.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from geoalchemy2 import Geography
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from nemesis.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

#: Tile lifecycle, mirrored into a CHECK constraint. Mirrored rather than
#: imported for the reason ``trust.py`` states: Alembic's autogenerate reads
#: these models in a process that must not import the enrichment package, and
#: ``test_osm_models.py`` asserts this tuple equals the enum it mirrors, so a
#: member added on one side fails the build instead of producing a constraint
#: that rejects a legitimate row.
TILE_STATUSES = (
    # Requested by a complaint that landed in an uncached square. Nothing has
    # been fetched; the enrichment is degraded here until the warmer runs.
    "pending",
    # Fetched successfully. The features for this square are the rows below —
    # including, legitimately, none of them: an unmapped square is a measured
    # fact, which is why `ready` with zero features is not `empty`.
    "ready",
    # Every attempt failed. Kept rather than deleted, because the row is the
    # record of *why* this square is unmeasured, and a deleted row would be
    # re-requested on the next complaint and fail identically with no history.
    "failed",
)


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


class OsmTile(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One slippy-map square of cached OSM features, and its fetch history.

    The identity is ``(z, x, y)`` — a standard slippy tile — rather than a
    bounding box in floats. Two reasons, and the second is the load-bearing one:
    a tile index is integer arithmetic over a coordinate, so the lookup for a
    complaint is an equality hit on a unique index rather than a geometry
    predicate; and a *canonical* grid means two complaints 30 m apart cannot
    produce two overlapping fetched areas that each think they are complete.
    """

    __tablename__ = "osm_tiles"
    __table_args__ = (
        UniqueConstraint("z", "x", "y", name="uq_osm_tiles_z_x_y"),
        CheckConstraint(f"status IN ({_quoted(TILE_STATUSES)})", name="status_valid"),
        # The warmer's queue: what to fetch next, oldest request first so a
        # square somebody asked about an hour ago is not starved by one
        # requested a moment ago. Partial, because on a warm cache almost every
        # row is `ready` and the warmer never wants those.
        Index(
            "ix_osm_tiles_pending",
            "requested_at",
            postgresql_where="status <> 'ready'",
        ),
        # The refresh scan. OSM changes — a lane is pedestrianised, a clinic
        # opens — so a `ready` tile is only good until `expires_at`, and this is
        # the index that finds the stale ones without reading the whole table.
        Index(
            "ix_osm_tiles_expiry",
            "expires_at",
            postgresql_where="status = 'ready'",
        ),
    )

    #: Zoom level. Stored rather than assumed constant so that raising
    #: ``OSM_TILE_ZOOM`` later does not silently reinterpret every cached row as
    #: covering a different square — the old rows keep their own zoom and simply
    #: stop matching, which is a cold cache rather than a wrong answer.
    z: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    x: Mapped[int] = mapped_column(Integer, nullable=False)
    y: Mapped[int] = mapped_column(Integer, nullable=False)

    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")

    #: When a complaint first needed this square. The warmer orders on it.
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: When the fetch that produced the current rows completed.
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: When those rows stop being trusted. Null while pending or failed.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    #: Fetch attempts so far, successful or not. The warmer gives up after a
    #: configured count rather than retrying a square forever — a permanently
    #: failing tile is usually a query or a boundary problem, not a blip, and
    #: retrying it on every tick converts one bad square into sustained load
    #: against a service that asked us not to.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: The last failure, in words. ``Text`` rather than ``String``: this holds a
    #: third party's error message and truncating the one line that explains an
    #: outage would be a false economy.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: Counts of what the last successful fetch stored. Denormalised on purpose:
    #: the operational question is "did this square come back empty?", and
    #: answering it by counting two child tables per tile is a query nobody will
    #: run while they are trying to understand a degraded score.
    road_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    poi_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class OsmRoad(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One OSM way with a ``highway`` tag, as a line.

    Only the tag and the geometry are kept. The road's *name* was in the first
    version of this table and is deliberately gone: nothing scores on it, and an
    unused column of third-party free text is a liability that grows with the
    cache. The ``highway`` value is the explanation a citizen is owed — "a
    primary road" — and it is also the thing being measured.
    """

    __tablename__ = "osm_roads"
    __table_args__ = (
        # A way can legitimately appear in two adjacent tiles' fetches, because
        # Overpass returns any way *intersecting* the box. Uniqueness is
        # therefore per tile, not global: the same way cached twice under two
        # tiles is correct, and the same way inserted twice under one tile is a
        # re-fetch that failed to clear.
        UniqueConstraint("tile_id", "osm_id", name="uq_osm_roads_tile_osm_id"),
        Index("ix_osm_roads_geom", "geom", postgresql_using="gist"),
    )

    tile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("osm_tiles.id", ondelete="CASCADE", name="fk_osm_roads_tile_id_osm_tiles"),
        nullable=False,
        index=True,
    )
    #: OSM's own way id. ``BigInteger`` because OSM passed 2^31 ids years ago.
    osm_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: The raw ``highway`` tag value, exactly as OSM spells it. Unmapped to a
    #: score here: the mapping is a measurement decision and lives in
    #: ``enrichment.scales`` where it is documented and testable, so a tag OSM
    #: introduces tomorrow is a cache row with a known-unknown class rather than
    #: a row that failed to insert.
    highway: Mapped[str] = mapped_column(String(64), nullable=False)
    geom: Mapped[object] = mapped_column(
        # `spatial_index=False` because the GiST index is declared in
        # `__table_args__` above. Without it GeoAlchemy2 emits its own
        # `idx_osm_roads_geom` alongside ours — two identical indexes on the
        # column every lookup scans, doubling the write cost of a cache fill for
        # nothing, and one of them invisible where a reader looks.
        Geography(geometry_type="LINESTRING", srid=4326, spatial_index=False),
        nullable=False,
    )


class OsmPoi(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One OSM node with an ``amenity`` tag this system cares about, as a point.

    Which amenities are fetched is configuration (``OsmSettings.poi_amenities``)
    rather than a literal here, because "places where harm is more likely" is a
    judgement that differs between a municipality and an industrial park — the
    same reason §13.1's weights are a policy document.
    """

    __tablename__ = "osm_pois"
    __table_args__ = (
        UniqueConstraint("tile_id", "osm_id", name="uq_osm_pois_tile_osm_id"),
        Index("ix_osm_pois_geom", "geom", postgresql_using="gist"),
    )

    tile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("osm_tiles.id", ondelete="CASCADE", name="fk_osm_pois_tile_id_osm_tiles"),
        nullable=False,
        index=True,
    )
    osm_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amenity: Mapped[str] = mapped_column(String(64), nullable=False)
    geom: Mapped[object] = mapped_column(
        Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False
    )


__all__ = ["TILE_STATUSES", "OsmPoi", "OsmRoad", "OsmTile"]
