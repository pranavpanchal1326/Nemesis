"""A signed-in person can make control-plane writes with their own token alone.

**The regression this pins.** Phase 13 gave every control-plane route the
dependency ``requires_or_control_plane_token(permission)``: a bearer token
carrying the permission, *or* the Phase 5 shared token during the migration
(ADR-0066). But each handler body still called the old ``_require_token``
afterwards, so the seam was an AND: a signed-in administrator with every grant
was refused with *"Supply the X-Control-Plane-Token header"*. Nothing caught it
because every existing test of these routes sent the shared token. The console
sign-in (ADR-0079) is the first client that sends only a bearer token.

So these tests send **only** ``Authorization: Bearer``: no shared token and no
``X-Tenant-ID``, because the token's tenant claim is the tenant. One route per
router that carried the duplicate check, plus the refusal that has to survive
the fix: a person without the permission is still turned away.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from nemesis.config import Settings
from nemesis.identity import bootstrap, roles, users
from nemesis.identity import permissions as perms
from nemesis.tenancy.context import tenant_scope
from tests.conftest import postgres_required

pytestmark = [postgres_required, pytest.mark.integration]

PASSWORD = "a-perfectly-adequate-passphrase"


@pytest.fixture
async def engine_for_api(app_settings: Settings) -> AsyncIterator[AsyncEngine]:
    from nemesis.tenancy.guard import install_tenant_guard

    engine = create_async_engine(app_settings.database_url, pool_pre_ping=True)
    install_tenant_guard(engine.sync_engine)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _create_users(engine: AsyncEngine, *, tenant_id: uuid.UUID) -> None:
    """An administrator, and a reviewer who holds none of the write permissions."""
    session = async_sessionmaker(engine, expire_on_commit=False)()
    try:
        with tenant_scope(tenant_id):
            installed = await bootstrap.install_roles(
                session, tenant_id=tenant_id, section="tenant"
            )
            library = {role.code: role.id for role in installed}
            for label, role_code in (("admin", "tenant_admin"), ("reviewer", "reviewer")):
                user = await users.create_user(
                    session,
                    tenant_id=tenant_id,
                    display_name=label,
                    email=f"{label}@example.org",
                    password=PASSWORD,
                )
                await roles.grant(
                    session,
                    tenant_id=tenant_id,
                    user_id=user.id,
                    role_id=library[role_code],
                    scope_kind=perms.SCOPE_TENANT,
                    scope_ref=None,
                )
        await session.commit()
    finally:
        await session.close()


async def _bearer(client: AsyncClient, *, tenant_id: uuid.UUID, label: str) -> dict[str, str]:
    response = await client.post(
        "/api/v1/auth/token",
        headers={"X-Tenant-ID": str(tenant_id)},
        json={"identifier": f"{label}@example.org", "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def test_a_bearer_token_alone_defines_a_category(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    await _create_users(engine_for_api, tenant_id=tenant_id)
    admin = await _bearer(api_client, tenant_id=tenant_id, label="admin")

    response = await api_client.post(
        "/api/v1/control-plane/taxonomy",
        headers=admin,
        json={"key": "bearer-only", "display_name": "Bearer only"},
    )
    assert response.status_code == 201, response.text


async def test_a_bearer_token_alone_seeds_policy_baselines(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    await _create_users(engine_for_api, tenant_id=tenant_id)
    admin = await _bearer(api_client, tenant_id=tenant_id, label="admin")

    response = await api_client.post("/api/v1/control-plane/policies/seed-baselines", headers=admin)
    assert response.status_code == 200, response.text


async def test_a_bearer_token_alone_mints_an_api_key(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    await _create_users(engine_for_api, tenant_id=tenant_id)
    admin = await _bearer(api_client, tenant_id=tenant_id, label="admin")

    response = await api_client.post(
        "/api/v1/integrations/keys",
        headers=admin,
        json={"name": "Data desk", "scopes": ["public:read"]},
    )
    assert response.status_code == 201, response.text


async def test_a_bearer_token_without_the_permission_is_still_refused(
    api_client: AsyncClient, engine_for_api: AsyncEngine, tenant_id: uuid.UUID
) -> None:
    """Removing the duplicate check must not have opened the route."""
    await _create_users(engine_for_api, tenant_id=tenant_id)
    reviewer = await _bearer(api_client, tenant_id=tenant_id, label="reviewer")

    response = await api_client.post(
        "/api/v1/control-plane/taxonomy",
        headers=reviewer,
        json={"key": "not-yours", "display_name": "Not yours"},
    )
    assert response.status_code == 403, response.text
    assert response.json()["required_permission"] == "taxonomy:write"
