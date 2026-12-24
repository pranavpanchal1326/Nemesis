#!/usr/bin/env python3
"""Create a named console user in a city tenant, and print its password once.

**Why this exists.** The console signs people in through Phase 13's
``POST /auth/token`` now, so somebody has to be able to sign in. The only
account the identity package can make on its own is the deployment's first
*platform* operator (``identity.bootstrap.ensure_first_operator``), and that
account lives in the reserved system tenant — it can provision tenants and it
cannot see a single complaint, because the tenant on its token is not the
city's. Every other account is created by somebody holding ``users:write`` in
the city, which a fresh deployment does not have yet.

So this is the city's equivalent of the bootstrap, and it keeps the bootstrap's
rules rather than inventing looser ones:

- **No known password.** The password is generated here, printed once, and
  never written to a file. ``bootstrap.py`` rejects a shipped default and an
  environment-variable password for reasons that apply unchanged.
- **Shell access is the authority.** It runs inside the api container, which is
  the same authority a database password gives, so it grants nothing that was
  not already held.
- **An existing account is not touched** unless ``--reset`` says so, and then
  only its password changes and its sessions are revoked: a re-run of a setup
  script must not silently hand a second person somebody else's account.

The roles default to ``tenant_admin`` and ``reviewer``, because ``tenant_admin``
deliberately does not carry ``review:read`` (deciding on a citizen's report is a
separate duty from configuring the city) and a local console without the review
queue is not the console anybody is trying to run.

Usage::

    nem console-operator --tenant <tenant-uuid> --email officer@example.org
    nem console-operator --tenant <tenant-uuid> --email officer@example.org --reset
    nem console-operator --tenant <tenant-uuid> --email crew@example.org \
        --roles field_staff --contractor <registration-id>
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose"]
DEFAULT_ROLES = "tenant_admin,reviewer"

# The snippet runs inside the api container. Values arrive through argv rather
# than string interpolation, so an email address cannot become Python source.
SNIPPET = """
import asyncio, json, secrets, sys, uuid
from sqlalchemy import select
from nemesis.db.models.organisation import Contractor, User
from nemesis.db.session import session_scope
from nemesis.identity import bootstrap, roles, sessions, users
from nemesis.tenancy.context import tenant_scope

TENANT = uuid.UUID(sys.argv[1])
EMAIL = sys.argv[2].strip().lower()
NAME = sys.argv[3]
ROLES = [code for code in sys.argv[4].split(',') if code]
RESET = sys.argv[5] == '1'
FIRM = sys.argv[6]

async def main():
    password = secrets.token_urlsafe(bootstrap.BOOTSTRAP_PASSWORD_CHARS)
    async with session_scope() as session:
        with tenant_scope(TENANT):
            await bootstrap.install_roles(session, tenant_id=TENANT, section='tenant')
            library = {r.code: r.id for r in await roles.list_roles(session, tenant_id=TENANT)}
            unknown = [code for code in ROLES if code not in library]
            if unknown:
                print('OPERATOR_JSON' + json.dumps({'error': 'unknown roles', 'unknown': unknown,
                    'available': sorted(library)}))
                return
            firm = None
            if FIRM:
                firm = (await session.execute(select(Contractor.id).where(
                    Contractor.tenant_id == TENANT,
                    Contractor.registration_id == FIRM))).scalar_one_or_none()
                if firm is None:
                    print('OPERATOR_JSON' + json.dumps({'error': 'unknown contractor'}))
                    return
            existing = (await session.execute(
                select(User).where(User.tenant_id == TENANT, User.email == EMAIL))).scalar_one_or_none()
            if existing is not None and not RESET:
                print('OPERATOR_JSON' + json.dumps({'error': 'exists'}))
                return
            if existing is not None:
                await users.set_password(session, tenant_id=TENANT, user_id=existing.id,
                    password=password)
                await sessions.revoke_for_user(session, tenant_id=TENANT, user_id=existing.id,
                    reason=sessions.REVOKED_SIGNED_OUT)
                user_id = existing.id
            else:
                created = await users.create_user(session, tenant_id=TENANT, display_name=NAME,
                    email=EMAIL, password=password,
                    kind=users.KIND_CONTRACTOR if firm else users.KIND_OPERATOR, contractor_id=firm)
                for code in ROLES:
                    await roles.grant(session, tenant_id=TENANT, user_id=created.id,
                        role_id=library[code], reason='console operator setup',
                        **({'scope_kind': 'contractor_org', 'scope_ref': str(firm)} if firm else {}))
                user_id = created.id
    print('OPERATOR_JSON' + json.dumps({'user_id': str(user_id), 'password': password,
        'reset': existing is not None}))

asyncio.run(main())
"""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="nem console-operator",
        description="Create a named console user in a city tenant.",
    )
    parser.add_argument("--tenant", required=True, help="the city tenant's id (NEMESIS_TENANT_ID)")
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", default=None, help="display name; defaults to the email")
    parser.add_argument(
        "--roles",
        default=DEFAULT_ROLES,
        help=f"comma-separated role codes from the shipped library (default {DEFAULT_ROLES})",
    )
    parser.add_argument(
        "--contractor",
        default="",
        metavar="REGISTRATION_ID",
        help="the account belongs to this registered firm, and its roles reach only the firm's work",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="the account exists: replace its password and sign it out everywhere",
    )
    args = parser.parse_args(argv)

    try:
        tenant = str(uuid.UUID(args.tenant))
    except ValueError:
        print(f"--tenant must be a tenant id (a UUID), not {args.tenant!r}", file=sys.stderr)
        return 2

    result = subprocess.run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "api",
            "python",
            "-c",
            SNIPPET,
            tenant,
            args.email,
            args.name or args.email,
            args.roles,
            "1" if args.reset else "0",
            args.contractor,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0 or "OPERATOR_JSON" not in output:
        print(f"could not create the operator — is the stack up (`nem up`)?\n{output}", file=sys.stderr)
        return 1

    body = json.loads(output.split("OPERATOR_JSON", 1)[1].splitlines()[0])
    if body.get("error") == "exists":
        print(
            f"{args.email} already has an account in this tenant. Nothing was changed.\n"
            "Pass --reset to replace its password and end its sessions.",
            file=sys.stderr,
        )
        return 1
    if body.get("error") == "unknown contractor":
        print(f"no contractor in this tenant is registered as {args.contractor!r}", file=sys.stderr)
        return 2
    if body.get("error") == "unknown roles":
        print(
            f"unknown role codes {body['unknown']}; this tenant has {body['available']}",
            file=sys.stderr,
        )
        return 2

    verb = "Password reset for" if body["reset"] else "Created"
    print(f"{verb} {args.email} ({body['user_id']}).")
    print()
    print(f"  password: {body['password']}")
    print()
    print("Shown once and stored nowhere. Put it in a password manager, then sign in at /sign-in.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
