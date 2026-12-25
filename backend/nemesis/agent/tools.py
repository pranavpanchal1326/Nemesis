"""The two read-only tools this slice ships.

Neither returns a resident's words. Their results go into this report's
permanent log, and a neighbour's description does not belong there.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Final, Literal

from geoalchemy2 import Geometry
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.agent.contracts import (
    LocationHistoryArgs,
    LocationHistoryResult,
    MapDistanceArgs,
    MapDistanceResult,
    NearbyIncident,
    PlaceReading,
)
from nemesis.agent.registry import ToolContext, ToolSpec, register
from nemesis.config import get_settings
from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.work_order import WorkOrder
from nemesis.dedup.candidates import find_candidates
from nemesis.dedup.engine import load_embeddings
from nemesis.dedup.similarity import score_candidates
from nemesis.domain.lifecycle import WORK_ORDER_TERMINAL_STATUSES
from nemesis.enrichment import cache
from nemesis.enrichment.scales import POI_ZERO_SCORE_RADIUS_M

_SECONDS_PER_HOUR: Final = 3600.0


async def _location_history(
    session: AsyncSession, context: ToolContext, args: LocationHistoryArgs
) -> LocationHistoryResult:
    """Incidents near this report, nearest first, without the report's own."""
    row = (
        await session.execute(
            select(
                func.ST_Y(Complaint.location.cast(Geometry)),
                func.ST_X(Complaint.location.cast(Geometry)),
                Complaint.reported_at,
                Complaint.category,
                Complaint.cluster_id,
            ).where(Complaint.tenant_id == context.tenant_id, Complaint.id == context.complaint_id)
        )
    ).one()
    latitude, longitude, reported_at, category, own_cluster = row

    # The same Stage 1 query dedup runs, so the two cannot disagree about what
    # is nearby. One extra row, because the report's own incident is in range.
    found = await find_candidates(
        session,
        tenant_id=context.tenant_id,
        latitude=float(latitude),
        longitude=float(longitude),
        reported_at=reported_at,
        radius_meters=args.radius_meters,
        window_hours=args.window_hours,
        category=category,
        limit=args.limit + 1,
    )
    others = [item for item in found.candidates if item.cluster_id != own_cluster]
    kept = others[: args.limit]
    cluster_ids = [item.cluster_id for item in kept]

    text_vector, image_vector = await load_embeddings(
        session, tenant_id=context.tenant_id, complaint_id=context.complaint_id
    )
    scores = await score_candidates(
        session,
        tenant_id=context.tenant_id,
        cluster_ids=cluster_ids,
        text_embedding=text_vector,
        image_embedding=image_vector,
        exclude_complaint_id=context.complaint_id,
        max_members_per_cluster=get_settings().dedup.max_members_per_cluster,
    )
    jobs = await _jobs(session, tenant_id=context.tenant_id, cluster_ids=cluster_ids)

    incidents = []
    for item in kept:
        score = scores.get(item.cluster_id)
        image = None if score is None else score.image_similarity
        words = None if score is None else score.text_similarity
        incidents.append(
            NearbyIncident(
                cluster_id=str(item.cluster_id),
                distance_meters=round(item.geo_distance_meters, 1),
                report_count=item.report_count,
                hours_apart=round(
                    abs((reported_at - item.last_reported).total_seconds()) / _SECONDS_PER_HOUR, 1
                ),
                image_similarity=None if image is None else round(image, 4),
                text_similarity=None if words is None else round(words, 4),
                job=jobs.get(item.cluster_id, "none"),
            )
        )
    return LocationHistoryResult(
        incidents=tuple(incidents), truncated=found.truncated or len(others) > len(kept)
    )


async def _jobs(
    session: AsyncSession, *, tenant_id: uuid.UUID, cluster_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Literal["none", "open", "finished"]]:
    if not cluster_ids:
        return {}
    rows = (
        await session.execute(
            select(WorkOrder.complaint_cluster_id, WorkOrder.status).where(
                WorkOrder.tenant_id == tenant_id, WorkOrder.complaint_cluster_id.in_(cluster_ids)
            )
        )
    ).all()
    jobs: dict[uuid.UUID, Literal["none", "open", "finished"]] = {}
    for cluster_id, status in rows:
        # Any live job makes the incident live, whatever its older jobs say.
        if status not in WORK_ORDER_TERMINAL_STATUSES:
            jobs[cluster_id] = "open"
        else:
            jobs.setdefault(cluster_id, "finished")
    return jobs


async def _map_distance(
    session: AsyncSession, context: ToolContext, args: MapDistanceArgs
) -> MapDistanceResult:
    """Nearest road and sensitive place, for the report and each incident."""
    report = (
        await session.execute(
            select(
                func.ST_Y(Complaint.location.cast(Geometry)),
                func.ST_X(Complaint.location.cast(Geometry)),
            ).where(Complaint.tenant_id == context.tenant_id, Complaint.id == context.complaint_id)
        )
    ).one()
    wanted = [uuid.UUID(value) for value in args.cluster_ids]
    rows = (
        await session.execute(
            select(
                ComplaintCluster.id,
                func.ST_Y(ComplaintCluster.centroid.cast(Geometry)),
                func.ST_X(ComplaintCluster.centroid.cast(Geometry)),
            ).where(
                ComplaintCluster.tenant_id == context.tenant_id, ComplaintCluster.id.in_(wanted)
            )
        )
    ).all()
    points = {str(row[0]): (float(row[1]), float(row[2])) for row in rows}

    places = [await _read_place(session, None, float(report[0]), float(report[1]))]
    for cluster_id in args.cluster_ids:
        if cluster_id in points:
            places.append(await _read_place(session, cluster_id, *points[cluster_id]))
    return MapDistanceResult(places=tuple(places))


async def _read_place(
    session: AsyncSession, cluster_id: str | None, latitude: float, longitude: float
) -> PlaceReading:
    covered = await cache.coverage(
        session,
        latitude=latitude,
        longitude=longitude,
        zoom=get_settings().osm.tile_zoom,
        now=datetime.now(tz=UTC),
    )
    if not covered.usable:
        failed = covered.status == cache.STATUS_FAILED
        return PlaceReading(cluster_id=cluster_id, coverage="failed" if failed else "not_fetched")
    road = await cache.nearest_road(session, latitude=latitude, longitude=longitude)
    amenity = await cache.nearest_poi_distance(
        session, latitude=latitude, longitude=longitude, radius_m=POI_ZERO_SCORE_RADIUS_M
    )
    return PlaceReading(
        cluster_id=cluster_id,
        coverage="measured",
        road_type=None if road is None else road.highway,
        road_distance_meters=None if road is None else round(road.distance_m, 1),
        amenity=None if amenity is None else amenity[0],
        amenity_distance_meters=None if amenity is None else round(amenity[1], 1),
    )


LOCATION_HISTORY = register(
    ToolSpec(
        name="location_history",
        args=LocationHistoryArgs,
        result=LocationHistoryResult,
        permission="complaints:read",
        timeout_seconds=5.0,
        max_calls=2,
        run=_location_history,
    )
)
MAP_DISTANCE = register(
    ToolSpec(
        name="map_distance",
        args=MapDistanceArgs,
        result=MapDistanceResult,
        permission="complaints:read",
        timeout_seconds=5.0,
        max_calls=1,
        run=_map_distance,
    )
)
