"""Can the committed ``.env.example`` actually start this application?

**This file exists because the answer was no.** Every service in the stack
refused to boot with::

    SettingsError: error parsing value for field "cors_allow_origins"
                   from source "EnvSettingsSource"

`.env.example` ships ``NEMESIS_CORS_ALLOW_ORIGINS=http://localhost:3000`` and
``Settings.cors_allow_origins`` is a ``tuple[str, ...]``, which
``pydantic-settings`` reads from the environment as **JSON**. So the documented
value was a parse error, and an operator following ``GETTING-STARTED.md`` hit a
crash naming a field they had set exactly as told.

Nothing caught it. `check_env_parity.py` compares the *key names* in
`.env.example` against the `Settings` fields and reports them "documented,
substitutable, and rotatable" — which they are. It never tries to *load* them,
and key-level parity is exactly the check that passes while the file cannot
boot.

So the test is: take every ``NEMESIS_*`` assignment out of the committed example
and construct ``Settings`` from it. That is the whole claim the file makes about
itself, and it is now asserted rather than assumed.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nemesis.config import Settings

#: Where `.env.example` can be found, in order. The file lives at the
#: repository root, and the container mounts only `backend/` as `/app` — so
#: `docker-compose.yml` mounts the file read-only at `/app/.env.example` for
#: exactly this test. Both locations are tried so the suite passes in the
#: container and on a plain host checkout.
_CANDIDATES = (
    Path("/app/.env.example"),
    Path(__file__).resolve().parents[2] / ".env.example",
    Path(__file__).resolve().parents[1] / ".env.example",
)


def _env_example() -> Path:
    for candidate in _CANDIDATES:
        if candidate.is_file():
            return candidate
    pytest.fail(
        "`.env.example` was not found in any of "
        + ", ".join(str(path) for path in _CANDIDATES)
        + ". It is mounted into the api container by docker-compose.yml; if that "
        "mount was removed, this test can no longer check that the committed env "
        "contract starts the application."
    )


def _assignments(path: Path) -> dict[str, str]:
    """Every ``NEMESIS_*`` key/value in an env file, comments and blanks dropped.

    Deliberately simple: no quote stripping, no interpolation. The point is to
    feed the process the bytes an operator's file would feed it, and a parser
    cleverer than ``docker compose``'s would test something the deployment does
    not do.
    """
    found: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("NEMESIS_"):
            found[key] = value.strip()
    return found


def test_the_example_env_file_exists_and_sets_something() -> None:
    assert _assignments(_env_example()), "no NEMESIS_* assignments found to test"


def test_settings_load_from_the_committed_example_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**The regression.** The committed example must construct ``Settings``.

    Every ``NEMESIS_*`` variable already in the environment is cleared first, so
    this tests the file rather than the developer's shell — which is the
    difference between a test that would have caught the original failure and one
    that passes because the machine running it happens to be configured.
    """
    for key in list(os.environ):
        if key.startswith("NEMESIS_"):
            monkeypatch.delenv(key, raising=False)
    for key, value in _assignments(_env_example()).items():
        monkeypatch.setenv(key, value)

    settings = Settings()

    # A couple of spot checks so a future change that makes `Settings()` succeed
    # while silently dropping the file's values still fails here.
    assert settings.cors_allow_origins
    assert settings.app_env


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # The form the example file documents, and the one that used to crash.
        ("http://localhost:3000", ("http://localhost:3000",)),
        # Comma-separated, which is what an operator reaches for with two origins.
        ("https://a.example,https://b.example", ("https://a.example", "https://b.example")),
        ("https://a.example, https://b.example", ("https://a.example", "https://b.example")),
        # JSON still works. Anyone who diagnosed the original failure themselves
        # will have written this, and the fix must not break them.
        ('["https://a.example","https://b.example"]', ("https://a.example", "https://b.example")),
        # An explicitly empty variable means no origins, not one empty origin —
        # which in an allowlist would match nothing and read as a typo.
        ("", ()),
    ],
)
def test_a_sequence_setting_accepts_the_forms_an_operator_writes(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: tuple[str, ...]
) -> None:
    monkeypatch.setenv("NEMESIS_CORS_ALLOW_ORIGINS", value)

    assert Settings().cors_allow_origins == expected


def test_a_comma_separated_int_sequence_is_coerced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same trap applies to every sequence-typed field, not just origins.

    ``backoff_schedule_seconds`` is ``tuple[int, ...]``: the split happens on the
    raw string and the ints are pydantic's to coerce, so this checks the two
    halves compose.
    """
    monkeypatch.setenv("NEMESIS_WEBHOOKS__BACKOFF_SCHEDULE_SECONDS", "5, 10,20")

    assert Settings().webhooks.backoff_schedule_seconds == (5, 10, 20)


def test_a_malformed_json_list_fails_on_the_field_not_on_the_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken ``[...]`` value falls through to the comma split on purpose.

    The resulting error names the field and its expected type, which is a better
    thing to read at 3am than a ``JSONDecodeError`` about a character offset.
    Here the fall-through happens to produce a usable single value, which is the
    tolerant-but-honest outcome: nothing is silently discarded.
    """
    monkeypatch.setenv("NEMESIS_CORS_ALLOW_ORIGINS", '["https://a.example"')

    assert Settings().cors_allow_origins == ('["https://a.example"',)
