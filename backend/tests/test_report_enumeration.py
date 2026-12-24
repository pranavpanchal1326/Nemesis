"""A stranger on the public surface cannot turn it into a list of reports.

ADR-0043 makes a complaint's UUID the capability to read it, and that rests on
one property: nobody can collect the ids. ADR-0089 is the record of how the
property failed. The realtime stream needs only a tenant id, and it carried
every report's UUID as ``entity_id``; that UUID alone then returned the report's
exact position from ``GET /complaints/{id}``.

So these tests are written from the outside. They take what an anonymous
listener is handed, try all of it against the read path, and assert that nothing
opens.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient

from nemesis.api.deps import TENANT_HEADER
from nemesis.db.session import session_scope
from nemesis.outbox.relay import drain_once
from nemesis.realtime.service import load_replay
from tests.conftest import postgres_required

pytestmark = [postgres_required, pytest.mark.integration]

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 512

#: More decimal places than ``GPS_DECIMALS`` keeps, so a coarsened answer and an
#: exact one are different numbers.
EXACT_LATITUDE = 18.520431
EXACT_LONGITUDE = 73.856743


class Listener:
    """Whatever the relay hands a socket, kept. Redis is not what is under test."""

    def __init__(self) -> None:
        self.heard: list[tuple[uuid.UUID, dict[str, Any]]] = []

    async def publish(self, tenant_id: uuid.UUID, envelope: dict[str, Any]) -> int:
        self.heard.append((tenant_id, envelope))
        return 1


@pytest.fixture(autouse=True)
def _no_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nemesis.api.v1.complaints.dispatch_pipeline", lambda **_: None)


async def _file_a_report(client: AsyncClient, tenant_id: uuid.UUID) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/complaints",
        data={
            "latitude": str(EXACT_LATITUDE),
            "longitude": str(EXACT_LONGITUDE),
            "device_fingerprint": uuid.uuid4().hex,
        },
        files={"photo": ("p.jpg", JPEG, "image/jpeg")},
        headers={TENANT_HEADER: str(tenant_id)},
    )
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


async def _listen(tenant_id: uuid.UUID) -> list[dict[str, Any]]:
    """Everything a stranger holding this tenant id receives, live and replayed."""
    listener = Listener()
    async with session_scope() as session:
        while (await drain_once(session, listener)).published:  # type: ignore[arg-type]
            pass
    live = [envelope for tenant, envelope in listener.heard if tenant == tenant_id]
    replayed = await load_replay(tenant_id=tenant_id, since=0)
    assert live, "the relay published nothing, so this proves nothing"
    assert replayed, "the replay returned nothing, so this proves nothing"
    return [*live, *replayed]


async def test_nothing_on_the_stream_opens_a_report(
    api_client: AsyncClient, tenant_id: uuid.UUID
) -> None:
    receipt = await _file_a_report(api_client, tenant_id)
    heard = await _listen(tenant_id)

    for handle in sorted({str(envelope["entity_id"]) for envelope in heard}):
        for path in (f"/api/v1/complaints/{handle}", f"/api/v1/complaints/{handle}/events"):
            response = await api_client.get(path, headers={TENANT_HEADER: str(tenant_id)})
            assert response.status_code != 200, (
                f"a stranger on the stream opened {path} and read {response.text[:400]}"
            )

    # And the id is nowhere else in the envelope either.
    assert receipt["complaint_id"] not in json.dumps(heard)


async def test_a_report_id_does_not_return_the_exact_position(
    api_client: AsyncClient, tenant_id: uuid.UUID
) -> None:
    """The id is a capability, not proof of who is holding it (ADR-0043)."""
    receipt = await _file_a_report(api_client, tenant_id)
    response = await api_client.get(
        f"/api/v1/complaints/{receipt['complaint_id']}",
        headers={TENANT_HEADER: str(tenant_id)},
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["latitude"], body["longitude"]) == (18.52, 73.857)


async def test_the_reporter_is_told_the_name_the_stream_uses(
    api_client: AsyncClient, tenant_id: uuid.UUID
) -> None:
    """The other half. A tracking page has to recognise its own report, so every
    body that takes the id to reach also says what the stream calls it."""
    receipt = await _file_a_report(api_client, tenant_id)
    broadcast = {str(envelope["entity_id"]) for envelope in await _listen(tenant_id)}
    assert broadcast == {receipt["stream_handle"]}

    path = f"/api/v1/complaints/{receipt['complaint_id']}"
    for read in (path, f"{path}/events"):
        response = await api_client.get(read, headers={TENANT_HEADER: str(tenant_id)})
        assert response.json()["stream_handle"] == receipt["stream_handle"], read


#: Anonymous routes whose response may name a report, and why each one is not a
#: list of strangers' reports.
_MAY_NAME_A_REPORT = {
    "/api/v1/complaints": "the reporter's own 202",
    "/api/v1/complaints/{complaint_id}": "the caller supplied the id",
    "/api/v1/complaints/{complaint_id}/events": "the caller supplied the id",
    "/api/v1/closures/pending": "scoped to the caller's own device",
}


def test_no_other_anonymous_route_names_a_report() -> None:
    """ADR-0043's premise, checked. It reads the declared response models, so an
    untyped ``dict`` body is outside what it can see."""
    from fastapi.routing import APIRoute

    from nemesis.main import create_app

    app = create_app()
    spec = app.openapi()
    schemas = spec["components"]["schemas"]

    def declared(routes: Any) -> Iterator[APIRoute]:
        for route in routes:
            if isinstance(route, APIRoute):
                yield route
            elif (included := getattr(route, "original_router", None)) is not None:
                yield from declared(included.routes)

    def is_public(route: APIRoute) -> bool:
        return any(
            getattr(each.dependency, "__qualname__", "").startswith("public.")
            for each in route.dependencies
        )

    def fields(node: Any, seen: frozenset[str] = frozenset()) -> set[str]:
        if isinstance(node, list):
            return set().union(*(fields(item, seen) for item in node))
        if not isinstance(node, dict):
            return set()
        ref = node.get("$ref")
        if isinstance(ref, str):
            name = ref.rsplit("/", 1)[-1]
            return set() if name in seen else fields(schemas[name], seen | {name})
        found = set(node.get("properties", {}))
        return found.union(*(fields(value, seen) for value in node.values()))

    # An included router keeps its routes' unprefixed paths, so a declaration and
    # its published operation are matched on the handler name in the operation id.
    everything = list(declared(app.routes))
    anonymous = {route.name for route in everything if is_public(route)}

    checked = 0
    naming = set()
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            suffix = re.sub(r"\W", "_", path) + f"_{method}"
            if operation["operationId"].removesuffix(suffix) not in anonymous:
                continue
            checked += 1
            if any("complaint_id" in name for name in fields(operation["responses"])):
                naming.add(path)

    assert checked >= 30, f"only {checked} anonymous operations found, so this checked little"
    assert naming == set(_MAY_NAME_A_REPORT)
