"""The one place this system talks to OpenStreetMap.

Overpass is OSM's read API. It takes a query in its own language and answers
with JSON. This module builds one query — classified ways and selected amenities
inside a tile's bounding box — sends it, and parses the answer into plain
dataclasses. It touches no database and knows nothing about tiles beyond the
four numbers of a box.

**Why the parsing is defensive to the point of being boring.** This is the only
untrusted input in the enrichment path, it arrives as JSON from a service nobody
here operates, and the rows it produces are written to a table that a pipeline
stage then reads on a citizen's submission path. So every element is checked for
the fields it must have, anything malformed is *skipped rather than raising*, and
the count of what was skipped is returned. A single odd element must not be able
to abandon a whole square — and a square silently half-populated must not be
indistinguishable from a complete one, which is what the skip count is for.

**Why the query asks for geometry rather than node references.** Overpass can
answer with bare node ids and leave the caller to resolve them, which halves the
payload and triples the code. ``out geom`` returns the coordinates inline, so a
way becomes a LINESTRING with no second request and no local node table — and
the payload size for one 2.4 km square is measured in hundreds of kilobytes.

**Why failures are exceptions here and statuses one layer up.** This module's
job ends at "the service answered, and here is what it said". Whether a failure
means retry, give up, or alert is a question about a *tile*, which has an
attempt count and a history; ``enrichment.warm`` owns that and this module would
have to invent it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

import httpx

from nemesis.observability.logging import get_logger

log = get_logger(__name__)


class OverpassError(RuntimeError):
    """Overpass was unreachable, slow, or answered with something unusable.

    One exception for every failure mode on purpose: the caller's decision is
    the same for all of them — record the attempt, record the message, try again
    later or give up — and splitting it into a hierarchy would invite a caller to
    branch on a distinction it has no different behaviour for.
    """


#: Overpass's own server-side timeout, in seconds, written into the query.
#: Distinct from the HTTP timeout and necessarily smaller: if the client gives up
#: first, Overpass keeps computing an answer nobody will read, which is exactly
#: the load its fair-use policy asks callers not to generate.
_QUERY_TIMEOUT_MARGIN: Final = 10

#: Minimum coordinate pairs for a line. A "way" with one node cannot be a
#: LINESTRING and PostGIS would reject it; OSM does contain such ways, usually
#: mid-edit.
_MIN_LINE_POINTS: Final = 2


@dataclass(frozen=True, slots=True)
class FetchedRoad:
    """One classified way, with its geometry as ``(longitude, latitude)`` pairs.

    Longitude first, matching ``ST_MakePoint`` and the WKT this becomes. Overpass
    answers with ``{"lat": ..., "lon": ...}`` per point, so the swap happens here,
    once, at the boundary — rather than in the writer where it would be a second
    place to get it wrong.
    """

    osm_id: int
    highway: str
    points: tuple[tuple[float, float], ...]


@dataclass(frozen=True, slots=True)
class FetchedPoi:
    """One amenity node."""

    osm_id: int
    amenity: str
    longitude: float
    latitude: float


@dataclass(frozen=True, slots=True)
class FetchResult:
    """What one square's fetch produced.

    ``skipped`` counts elements that were well-formed JSON but not usable — a
    way with one node, a node with no coordinates, an element missing the tag it
    was selected by. Returned rather than only logged because an operator asking
    "is this square complete?" needs a number, and because a sudden rise in it
    means the query or the API changed shape.
    """

    roads: tuple[FetchedRoad, ...]
    pois: tuple[FetchedPoi, ...]
    skipped: int


def build_query(
    *,
    south: float,
    west: float,
    north: float,
    east: float,
    amenities: Sequence[str],
    timeout_seconds: int,
) -> str:
    """The Overpass QL for one square.

    Two selectors, unioned:

    * ``way["highway"]`` — every classified way *intersecting* the box. Overpass
      returns whole ways, so the geometry extends past the edges, which is why
      ``enrichment.cache`` queries by distance across the whole cache rather than
      within one tile.
    * ``nwr["amenity"~"^(...)$"]`` — nodes, ways and relations, because a school
      is as often a mapped campus polygon as a point. ``out center`` collapses an
      area to its centre, which for a 200 m radius is the right simplification: a
      school's gate and its centroid differ by less than the GPS error on the
      report being scored.

    The amenity list is anchored (``^...$``) so ``school`` does not also select
    ``driving_school``, and each value is checked against a conservative
    character class before it reaches the regex — the values come from
    configuration rather than from a tenant, but a query language is a query
    language and an operator typo should fail here rather than build something
    unintended.
    """
    for amenity in amenities:
        if not amenity or not all(character.isalnum() or character == "_" for character in amenity):
            raise ValueError(
                f"{amenity!r} is not a usable OSM amenity value; expected letters, "
                f"digits and underscores only"
            )
    if not amenities:
        raise ValueError("at least one amenity is required; an empty selector matches everything")

    bbox = f"{south},{west},{north},{east}"
    pattern = "|".join(amenities)
    return (
        f"[out:json][timeout:{timeout_seconds}];\n"
        f"(\n"
        f'  way["highway"]({bbox});\n'
        f'  nwr["amenity"~"^({pattern})$"]({bbox});\n'
        f");\n"
        f"out geom center tags;\n"
    )


def _parse_road(element: dict[str, Any]) -> FetchedRoad | None:
    tags = element.get("tags")
    geometry = element.get("geometry")
    osm_id = element.get("id")
    if not isinstance(tags, dict) or not isinstance(geometry, list) or not isinstance(osm_id, int):
        return None
    highway = tags.get("highway")
    if not isinstance(highway, str) or not highway:
        return None
    points: list[tuple[float, float]] = []
    for point in geometry:
        # Overpass emits a null geometry entry for a node outside the queried
        # area when a way is clipped. Skipping the point rather than the way:
        # the remaining vertices are still the road.
        if not isinstance(point, dict):
            continue
        lat, lon = point.get("lat"), point.get("lon")
        if isinstance(lat, int | float) and isinstance(lon, int | float):
            points.append((float(lon), float(lat)))
    if len(points) < _MIN_LINE_POINTS:
        return None
    return FetchedRoad(osm_id=osm_id, highway=highway, points=tuple(points))


def _parse_poi(element: dict[str, Any]) -> FetchedPoi | None:
    tags = element.get("tags")
    osm_id = element.get("id")
    if not isinstance(tags, dict) or not isinstance(osm_id, int):
        return None
    amenity = tags.get("amenity")
    if not isinstance(amenity, str) or not amenity:
        return None
    # A node carries lat/lon directly; a way or relation carries `center`
    # because the query asked for it.
    centre = element.get("center")
    lat = element.get("lat") if not isinstance(centre, dict) else centre.get("lat")
    lon = element.get("lon") if not isinstance(centre, dict) else centre.get("lon")
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return None
    return FetchedPoi(osm_id=osm_id, amenity=amenity, longitude=float(lon), latitude=float(lat))


def parse(document: Any) -> FetchResult:
    """Turn an Overpass JSON body into roads and POIs, skipping what is unusable.

    An element can be both — a pedestrianised street tagged ``amenity`` — and is
    then stored in both tables, which is correct: it is a road for the road-class
    question and a place for the proximity one. An element that is neither is
    counted as skipped, because the query selected it and something about it was
    not what the query asked for.
    """
    if not isinstance(document, dict):
        raise OverpassError("Overpass returned JSON that is not an object")
    elements = document.get("elements")
    if not isinstance(elements, list):
        raise OverpassError("Overpass returned a body with no 'elements' list")

    roads: list[FetchedRoad] = []
    pois: list[FetchedPoi] = []
    skipped = 0
    for element in elements:
        if not isinstance(element, dict):
            skipped += 1
            continue
        tags = element.get("tags")
        wanted_road = isinstance(tags, dict) and "highway" in tags
        wanted_poi = isinstance(tags, dict) and "amenity" in tags
        road = _parse_road(element) if wanted_road else None
        poi = _parse_poi(element) if wanted_poi else None
        if road is not None:
            roads.append(road)
        if poi is not None:
            pois.append(poi)
        if road is None and poi is None:
            skipped += 1
    return FetchResult(roads=tuple(roads), pois=tuple(pois), skipped=skipped)


async def fetch_tile(
    *,
    south: float,
    west: float,
    north: float,
    east: float,
    amenities: Sequence[str],
    overpass_url: str,
    request_timeout_seconds: float,
    connect_timeout_seconds: float,
    client: httpx.AsyncClient | None = None,
) -> FetchResult:
    """Fetch one square. Raises ``OverpassError`` on anything but a usable answer.

    ``client`` is injectable for the same reason ``identity.oidc`` injects one:
    the tests must exercise the parsing and the error handling without a network,
    and a module that constructs its own client privately can only be tested by
    monkeypatching the library.

    ``follow_redirects=False``: a redirect from a geodata API is either a
    misconfigured URL or something worse, and following it would send the query
    somewhere an operator did not configure.

    **Overpass signals overload with an HTTP 429 and with a 200 carrying a
    ``remark``.** The first is obvious; the second is the one that costs a
    morning, because a body that parses perfectly and contains no elements looks
    exactly like an unmapped square. Both are failures here.
    """
    query = build_query(
        south=south,
        west=west,
        north=north,
        east=east,
        amenities=amenities,
        timeout_seconds=max(int(request_timeout_seconds) - _QUERY_TIMEOUT_MARGIN, 1),
    )
    timeout = httpx.Timeout(request_timeout_seconds, connect=connect_timeout_seconds)
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)
    try:
        response = await http.post(
            overpass_url,
            content=query.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8"},
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise OverpassError(f"{overpass_url} unreachable: {exc}") from exc
    finally:
        if owns_client:
            await http.aclose()

    if response.status_code != 200:
        raise OverpassError(f"{overpass_url} answered HTTP {response.status_code}")
    try:
        document = response.json()
    except ValueError as exc:
        raise OverpassError(f"{overpass_url} returned a non-JSON body") from exc
    if isinstance(document, dict) and document.get("remark"):
        # See the docstring: a 200 with a remark is Overpass declining, and
        # treating it as an empty square would cache "there is nothing here".
        raise OverpassError(f"Overpass declined the query: {document['remark']}")
    return parse(document)


__all__ = [
    "FetchResult",
    "FetchedPoi",
    "FetchedRoad",
    "OverpassError",
    "build_query",
    "fetch_tile",
    "parse",
]
