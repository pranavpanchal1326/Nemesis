"""The Overpass client, exercised without touching Overpass.

**Why none of these tests make a request.** Overpass is run by volunteers under a
published fair-use policy, and a test suite that queried it on every commit would
be the exact abuse the warmer's one-square-per-tick default exists to avoid. It
would also be a test that fails when somebody else's server is busy. So the
client takes an injectable ``httpx.AsyncClient`` and every case here drives it
through ``httpx.MockTransport`` — the same arrangement ``identity.oidc`` uses and
for the same reason.

**What is actually being claimed.** This module is the only untrusted input on
the enrichment path: JSON from a service nobody here operates, parsed into rows a
pipeline stage later reads on a citizen's submission. The claims are therefore
about *robustness*, not about happy-path shape — a malformed element must be
skipped and counted rather than abandoning a whole square, and the two ways
Overpass says "I am overloaded" must both be failures.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from nemesis.enrichment.overpass import (
    OverpassError,
    build_query,
    fetch_tile,
    parse,
)

AMENITIES = ("school", "hospital")


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _ok(document: Any) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=document)

    return handler


async def _fetch(handler: Any) -> Any:
    async with _client(handler) as client:
        return await fetch_tile(
            south=18.5,
            west=73.8,
            north=18.6,
            east=73.9,
            amenities=AMENITIES,
            overpass_url="http://overpass.test/api/interpreter",
            request_timeout_seconds=30.0,
            connect_timeout_seconds=2.0,
            client=client,
        )


# ---------------------------------------------------------------------------
# Query construction
# ---------------------------------------------------------------------------


def test_the_amenity_selector_is_anchored() -> None:
    """Unanchored, ``school`` also selects ``driving_school``.

    Which would put a driving school in the set of places §13.1 calls "where
    harm is more likely" and raise the severity of every pothole near one. The
    anchors are the whole correctness of the selector.
    """
    query = build_query(
        south=0.0, west=0.0, north=1.0, east=1.0, amenities=AMENITIES, timeout_seconds=20
    )

    assert '"amenity"~"^(school|hospital)$"' in query


def test_the_query_asks_for_inline_geometry() -> None:
    """``out geom`` rather than node ids.

    Without it a way comes back as a list of node references and the client
    would need a second request and a local node table to resolve them.
    """
    query = build_query(
        south=0.0, west=0.0, north=1.0, east=1.0, amenities=AMENITIES, timeout_seconds=20
    )

    assert "out geom center tags;" in query
    assert "[out:json]" in query


def test_the_server_side_timeout_is_below_the_client_one() -> None:
    """If the client gives up first, Overpass keeps computing an answer nobody
    will read — which is exactly the load its fair-use policy asks callers not to
    generate."""
    query = build_query(
        south=0.0, west=0.0, north=1.0, east=1.0, amenities=AMENITIES, timeout_seconds=50
    )

    assert "[timeout:50]" in query


@pytest.mark.parametrize("amenity", ['school"]; out; //', "school|hospital", "school ", ""])
def test_an_unusable_amenity_value_is_refused_before_a_request(amenity: str) -> None:
    """A query language is a query language.

    These values come from configuration rather than from a tenant, so this is
    not an injection boundary in the usual sense — but an operator typo should
    fail where it is made rather than build a selector that quietly matches
    everything, which would fetch half of OSM into the cache.
    """
    with pytest.raises(ValueError):
        build_query(
            south=0.0, west=0.0, north=1.0, east=1.0, amenities=[amenity], timeout_seconds=20
        )


def test_an_empty_amenity_list_is_refused() -> None:
    """``^()$`` matches the empty string and the selector stops selecting."""
    with pytest.raises(ValueError):
        build_query(south=0.0, west=0.0, north=1.0, east=1.0, amenities=[], timeout_seconds=20)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_a_way_and_a_node_are_parsed_into_their_own_kinds() -> None:
    result = parse(
        {
            "elements": [
                {
                    "type": "way",
                    "id": 11,
                    "tags": {"highway": "primary"},
                    "geometry": [{"lat": 18.5, "lon": 73.8}, {"lat": 18.51, "lon": 73.81}],
                },
                {"type": "node", "id": 22, "tags": {"amenity": "school"}, "lat": 18.5, "lon": 73.8},
            ]
        }
    )

    assert [(r.osm_id, r.highway) for r in result.roads] == [(11, "primary")]
    assert [(p.osm_id, p.amenity) for p in result.pois] == [(22, "school")]
    assert result.skipped == 0


def test_geometry_is_stored_longitude_first() -> None:
    """Matching ``ST_MakePoint`` and the WKT this becomes.

    Overpass answers ``{"lat": ..., "lon": ...}``, so the swap happens once at
    this boundary. Done in the writer instead, it would be a second place to get
    it wrong — and a swapped pair produces a road in the wrong hemisphere, which
    no downstream query can detect.
    """
    result = parse(
        {
            "elements": [
                {
                    "id": 1,
                    "tags": {"highway": "residential"},
                    "geometry": [{"lat": 18.5, "lon": 73.8}, {"lat": 18.6, "lon": 73.9}],
                }
            ]
        }
    )

    assert result.roads[0].points == ((73.8, 18.5), (73.9, 18.6))


def test_a_mapped_campus_is_located_by_its_centre() -> None:
    """A school is as often a polygon as a point.

    ``out center`` collapses an area to its centre, which for a 200 m radius is
    the right simplification — a school's gate and its centroid differ by less
    than the GPS error on the report being scored. Without reading ``center``
    the commonest kind of school in OSM would be skipped entirely.
    """
    result = parse(
        {
            "elements": [
                {
                    "type": "way",
                    "id": 33,
                    "tags": {"amenity": "school"},
                    "center": {"lat": 18.52, "lon": 73.85},
                }
            ]
        }
    )

    assert len(result.pois) == 1
    assert (result.pois[0].longitude, result.pois[0].latitude) == (73.85, 18.52)


def test_an_element_that_is_both_a_road_and_a_place_is_stored_as_both() -> None:
    """A pedestrianised street tagged ``amenity`` is legitimately both.

    It is a road for the road-class question and a place for the proximity one,
    so storing it once under a guessed precedence would lose one of the two
    measurements it supports.
    """
    result = parse(
        {
            "elements": [
                {
                    "id": 44,
                    "tags": {"highway": "pedestrian", "amenity": "marketplace"},
                    "geometry": [{"lat": 1.0, "lon": 2.0}, {"lat": 1.1, "lon": 2.1}],
                    "center": {"lat": 1.05, "lon": 2.05},
                }
            ]
        }
    )

    assert len(result.roads) == 1
    assert len(result.pois) == 1
    assert result.skipped == 0


def test_a_one_node_way_is_skipped_rather_than_stored() -> None:
    """PostGIS rejects a LINESTRING with one point, and OSM contains such ways.

    Usually mid-edit. Skipping the element keeps the rest of the square; letting
    it through would abort the insert and lose every road in the tile.
    """
    result = parse(
        {
            "elements": [
                {"id": 1, "tags": {"highway": "primary"}, "geometry": [{"lat": 1.0, "lon": 2.0}]}
            ]
        }
    )

    assert result.roads == ()
    assert result.skipped == 1


def test_a_clipped_vertex_loses_the_point_and_keeps_the_road() -> None:
    """Overpass emits a null geometry entry for a node outside the queried box.

    The remaining vertices are still the road, and dropping the whole way for
    one missing vertex would silently remove every road crossing a tile edge —
    which is most of the arterial network.
    """
    result = parse(
        {
            "elements": [
                {
                    "id": 1,
                    "tags": {"highway": "primary"},
                    "geometry": [
                        {"lat": 1.0, "lon": 2.0},
                        None,
                        {"lat": 1.2, "lon": 2.2},
                    ],
                }
            ]
        }
    )

    assert len(result.roads) == 1
    assert len(result.roads[0].points) == 2
    assert result.skipped == 0


def test_malformed_elements_are_counted_rather_than_silently_dropped() -> None:
    """A square half-populated must not look like a complete one.

    The count is what makes a change in Overpass's answer shape visible: a rise
    in ``skipped_elements`` in the warmer's log is the signal, and a parser that
    only dropped things would present the same square as fully measured.
    """
    result = parse(
        {
            "elements": [
                "not an element",
                {"id": 1},
                {"id": 2, "tags": {"highway": 7}},
                {"id": 3, "tags": {"amenity": "school"}},
            ]
        }
    )

    assert result.roads == ()
    assert result.pois == ()
    assert result.skipped == 4


def test_a_wrongly_typed_tag_is_skipped_even_with_usable_geometry() -> None:
    """The previous test's malformed rows all failed on an *earlier* check.

    ``{"id": 2, "tags": {"highway": 7}}`` never reaches the tag check — it has no
    ``geometry`` and is rejected for that. So the type check on the tag itself was
    unexercised, and it is the one that matters: a tag that is a number reaches
    ``road_class_score`` as a non-string and would score an arterial road as
    unranked, or raise inside a pipeline stage, depending on which. Each of these
    four elements is well-formed up to the single field under test.
    """
    result = parse(
        {
            "elements": [
                # A real geometry, but the tag is a number rather than a class.
                {"id": 1, "tags": {"highway": 7}, "geometry": [{"lat": 1.0, "lon": 2.0}]},
                # A geometry whose vertices are dicts carrying unusable values:
                # every point is dropped, so the way falls below two vertices.
                {
                    "id": 2,
                    "tags": {"highway": "primary"},
                    "geometry": [{"lat": "north", "lon": None}, {"lat": None, "lon": "east"}],
                },
                # A place whose tags are not a mapping at all.
                {"id": 3, "tags": "school", "lat": 1.0, "lon": 2.0},
                # A place tagged with an empty amenity, which is not a category.
                {"id": 4, "tags": {"amenity": ""}, "lat": 1.0, "lon": 2.0},
            ]
        }
    )

    assert result.roads == ()
    assert result.pois == ()
    assert result.skipped == 4


def test_an_element_without_an_integer_id_is_skipped() -> None:
    """``osm_id`` is the natural key a refresh deduplicates on.

    A string or absent id would either break the unique constraint it is stored
    against or make the same feature insertable twice under different keys, so it
    is rejected at the parser rather than at the database.
    """
    result = parse(
        {
            "elements": [
                {"id": "w123", "tags": {"amenity": "school"}, "lat": 1.0, "lon": 2.0},
                {"tags": {"amenity": "hospital"}, "lat": 1.0, "lon": 2.0},
            ]
        }
    )

    assert result.pois == ()
    assert result.skipped == 2


@pytest.mark.parametrize("document", [[], "elements", {"no_elements": True}, 7])
def test_a_body_that_is_not_an_overpass_answer_is_an_error(document: Any) -> None:
    with pytest.raises(OverpassError):
        parse(document)


def test_an_unmapped_square_parses_to_nothing_without_error() -> None:
    """Zero features is a *measured* fact, not a failure.

    This is the distinction the whole ``empty`` / ``failed`` split in the warmer
    rests on: an unmapped square scores normally and must not read as an outage.
    """
    result = parse({"elements": []})

    assert result.roads == ()
    assert result.pois == ()
    assert result.skipped == 0


# ---------------------------------------------------------------------------
# Transport behaviour
# ---------------------------------------------------------------------------


async def test_a_successful_fetch_returns_parsed_features() -> None:
    result = await _fetch(
        _ok(
            {
                "elements": [
                    {
                        "id": 1,
                        "tags": {"highway": "secondary"},
                        "geometry": [{"lat": 18.5, "lon": 73.8}, {"lat": 18.55, "lon": 73.85}],
                    }
                ]
            }
        )
    )

    assert [r.highway for r in result.roads] == ["secondary"]


async def test_a_two_hundred_carrying_a_remark_is_a_failure() -> None:
    """**The failure mode that costs a morning.**

    Overpass signals overload with an HTTP 429 *and* with a 200 whose body
    carries a ``remark``. The second parses perfectly and contains no elements,
    which is indistinguishable from an unmapped square — so treating it as
    success would cache "there is nothing here" over a whole city and every
    score in it would silently lose a component.
    """
    with pytest.raises(OverpassError, match="declined"):
        await _fetch(_ok({"elements": [], "remark": "runtime error: Query timed out"}))


@pytest.mark.parametrize("status", [429, 500, 504, 400])
async def test_a_non_two_hundred_is_a_failure(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="busy")

    with pytest.raises(OverpassError, match=str(status)):
        await _fetch(handler)


async def test_a_non_json_body_is_a_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>maintenance</html>")

    with pytest.raises(OverpassError, match="non-JSON"):
        await _fetch(handler)


async def test_a_transport_failure_becomes_an_overpass_error() -> None:
    """One exception type for every failure mode, on purpose.

    The caller's decision is the same for all of them — record the attempt,
    record the message, try again later or give up — so a hierarchy would invite
    branching on a distinction nothing has different behaviour for.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no route to host")

    with pytest.raises(OverpassError, match="unreachable"):
        await _fetch(handler)


async def test_the_query_is_sent_as_the_request_body() -> None:
    """POST with the query as the body, not a GET with it in the URL.

    A tile query is a few hundred bytes and some proxies truncate long query
    strings, which would present as Overpass rejecting a malformed query.
    """
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["body"] = request.content.decode("utf-8")
        return httpx.Response(200, json={"elements": []})

    await _fetch(handler)

    assert seen["method"] == "POST"
    assert "18.5,73.8,18.6,73.9" in seen["body"]


async def test_a_client_the_module_built_itself_is_always_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one branch the injectable client hides, and it is a real leak.

    Every other test here passes a client in, so ``owns_client`` is false and the
    ``finally`` that closes it never runs. In production nothing passes one: the
    Beat task calls ``fetch_tile`` with ``client=None``, so this is the branch
    that actually executes every five minutes forever. A connection pool leaked
    once per tick is an unbounded socket leak in the ``worker-io`` process, and it
    would present weeks later as a worker that dies on file descriptors with
    nothing in its logs pointing at the warmer.

    Monkeypatching the library is the only way to reach it, which is exactly the
    argument the docstring gives for making the client injectable in the first
    place — so this test asserts the closure rather than re-asserting the
    parsing, and it asserts it on the error path too, because a ``finally`` that
    is skipped when the request raises leaks a socket precisely when Overpass is
    unreachable and the warmer is retrying hardest.
    """
    closed: list[bool] = []

    class _TrackingClient(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=httpx.MockTransport(self._handle), **kwargs)

        def _handle(self, request: httpx.Request) -> httpx.Response:
            if "fail" in request.url.host:
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(200, json={"elements": []})

        async def aclose(self) -> None:
            closed.append(True)
            await super().aclose()

    monkeypatch.setattr(httpx, "AsyncClient", _TrackingClient)

    async def _fetch_from(host: str) -> Any:
        return await fetch_tile(
            south=18.5,
            west=73.8,
            north=18.6,
            east=73.9,
            amenities=AMENITIES,
            overpass_url=f"http://{host}/api/interpreter",
            request_timeout_seconds=30.0,
            connect_timeout_seconds=2.0,
        )

    result = await _fetch_from("overpass.test")

    assert result.roads == ()
    assert closed == [True], "the module built the client and must close it"

    with pytest.raises(OverpassError):
        await _fetch_from("overpass-fail.test")

    assert closed == [True, True], "a failed request must not leak the pool"
