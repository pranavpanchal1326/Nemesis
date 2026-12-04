"""The seeded template library — a campus, an industrial park, a municipality.

**Why these are data files and not Python.** The program plan's test for the
whole control plane is "could a solutions engineer onboard a new campus without
opening an editor?", and a template written as a module fails that test in the
most embarrassing way: the library that exists to prove nothing is hardcoded
would itself be hardcoded. A JSON file can be copied, edited, diffed by a
non-engineer, and shipped by a customer.

**Why they are validated at import rather than at use.** ``load()`` parses a
template through the same Pydantic models the API binds, so a malformed template
fails when it is loaded — and ``all_templates()`` in the test suite loads every
one of them, which means a broken template fails CI rather than the first
onboarding that reaches for it.

**Versioning.** Each template declares its own ``version``, recorded on the
tenant and in ``tenant_provisioned``. The library will drift — that is what a
library is for — and without the version a support engineer cannot tell why a
campus onboarded in March behaves differently from one onboarded in September.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any, Final

from pydantic import Field, model_validator
from pydantic import ValidationError as PydanticValidationError

from nemesis.control_plane.errors import NotFoundError, ValidationError
from nemesis.control_plane.schemas import (
    CalendarSpec,
    ControlPlaneModel,
    DepartmentSpec,
    PromptSetSpec,
    ShiftSpec,
    TaxonomyNodeSpec,
    TranslationBundle,
    ZoneSpec,
)

# `policy.documents` imports three annotated key types from `control_plane.schemas`,
# so this looks like it should close an import cycle and does not: neither
# `control_plane/__init__` nor `schemas` imports anything from `policy`, and
# `provisioning` has imported `policy.service` since Phase 6. Verified in both
# import orders by `test_control_plane_templates`, because "it happens to work"
# is not a property to leave unasserted.
from nemesis.policy.documents import PolicyKind, validate_body
from nemesis.policy.errors import PolicyValidationError

TEMPLATE_DIR: Final = Path(__file__).resolve().parent / "templates"
TEMPLATE_SUFFIX: Final = ".json"


class PolicyDocumentSpec(ControlPlaneModel):
    """One §6 policy document carried by a template rather than by the baseline.

    **Why a template needs these, and the platform baseline must not have them.**
    ``policy/baselines.py`` is seeded to *every* tenant, so anything in it has to
    be true of a campus, an industrial park and a city alike — which is why its
    safety ruleset is restricted to hazards that are hazards everywhere and names
    no category. Phase 10 fitted a tighter dedup radius for compact point defects
    and had nowhere to put it: the *statement* is general, but the keys
    (``pothole``, ``open_manhole``) are a municipality's taxonomy. Put in the
    baseline they are refused for every other template by
    ``policy.service._validate_references``, which is right to refuse them — an
    entry that never resolves reads on screen exactly like one that works.

    So they live here, next to the taxonomy whose keys they name.
    ``provisioning.py`` has carried a comment anticipating exactly this since
    Phase 5: "the baselines name none, but a template that carries its own policy
    documents will".

    ``body`` is validated at template load through ``policy.documents.validate_body``
    — the same entry point the API and the provisioner use — so a malformed band
    fails when the library is loaded, which ``all_templates()`` makes a CI failure
    rather than a surprise at the first onboarding that reaches for it.
    """

    #: A ``PolicyKind`` value. Held as a string here and resolved by the loader,
    #: so a template naming an unknown kind produces a message listing the real
    #: ones instead of a Pydantic enum error quoting the whole enum.
    kind: str = Field(min_length=1, max_length=64)
    body: dict[str, Any] = Field(min_length=1)
    #: Why this template overrides the baseline for this kind. Required, and it
    #: is written onto the seeded document's ``change_reason`` — a tenant's
    #: policy history should say where a non-default document came from.
    reason: str = Field(min_length=1, max_length=500)


class TenantTemplate(ControlPlaneModel):
    """A ready-made deployment shape, applied at provisioning time."""

    name: str = Field(min_length=1, max_length=64)
    version: str = Field(min_length=1, max_length=32)
    description: str = Field(min_length=1, max_length=500)

    #: Locales the template's own strings are written in. Checked against the
    #: tenant's declared set at provisioning time: applying a template whose
    #: translations are in a language the tenant did not declare would write
    #: rows nothing ever resolves.
    locales: list[str] = Field(default_factory=lambda: ["en"], min_length=1)

    taxonomy: list[TaxonomyNodeSpec] = Field(default_factory=list)
    departments: list[DepartmentSpec] = Field(default_factory=list)
    zones: list[ZoneSpec] = Field(default_factory=list)
    calendars: list[CalendarSpec] = Field(default_factory=list)
    shifts: list[ShiftSpec] = Field(default_factory=list)
    prompt_sets: list[PromptSetSpec] = Field(default_factory=list)
    translations: list[TranslationBundle] = Field(default_factory=list)

    #: Policy documents this template seeds *instead of* the platform baseline
    #: for those kinds. See ``PolicyDocumentSpec`` on why a template needs them
    #: at all and why the baseline must not carry them.
    policies: list[PolicyDocumentSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _one_document_per_kind(self) -> TenantTemplate:
        kinds = [item.kind for item in self.policies]
        duplicates = sorted({kind for kind in kinds if kinds.count(kind) > 1})
        if duplicates:
            raise ValueError(
                f"template declares more than one {', '.join(duplicates)} document. "
                f"Provisioning seeds one document per kind, so the second would either "
                f"be dropped or silently win depending on list order"
            )
        return self


def available() -> list[str]:
    """Template names on disk, sorted. Empty is a packaging failure, not a state."""
    return sorted(path.stem for path in TEMPLATE_DIR.glob(f"*{TEMPLATE_SUFFIX}"))


@cache
def load(name: str) -> TenantTemplate:
    """Parse and validate one template.

    Cached because provisioning reads the same three files repeatedly and they
    do not change within a process. The cache is keyed by name and the return
    value is a frozen-by-convention Pydantic model — callers must not mutate it,
    and nothing in this package does.

    The path is built from a validated name rather than from caller input:
    ``TEMPLATE_DIR / f"{name}.json"`` with an unvalidated name is a traversal,
    and this function is reachable from an HTTP request body.
    """
    if name not in available():
        raise NotFoundError(f"no template {name!r}; available templates are {available()}")

    path = TEMPLATE_DIR / f"{name}{TEMPLATE_SUFFIX}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"template {name!r} is not valid JSON: {exc}") from exc

    try:
        template = TenantTemplate.model_validate(raw)
    except PydanticValidationError as exc:
        raise ValidationError(f"template {name!r} failed validation: {exc}") from exc

    if template.name != name:
        raise ValidationError(
            f"template file {name!r} declares name {template.name!r}. The two must "
            f"agree — the filename is what a caller asks for and the declared name "
            f"is what gets recorded on the tenant."
        )

    _validate_policies(name, template)
    return template


def policy_documents(template: TenantTemplate) -> dict[PolicyKind, Any]:
    """The template's policy documents, parsed, keyed by kind.

    Returned as bodies rather than raw dicts so provisioning hands validated
    objects to ``seed_baselines`` and there is no second parse — and therefore no
    second chance for the two parses to disagree.
    """
    return {
        PolicyKind(item.kind): validate_body(PolicyKind(item.kind), item.body)
        for item in template.policies
    }


def policy_reasons(template: TenantTemplate) -> dict[PolicyKind, str]:
    """Why each overriding document exists, for its ``change_reason``."""
    return {PolicyKind(item.kind): item.reason for item in template.policies}


def _validate_policies(name: str, template: TenantTemplate) -> None:
    """Fail template load on an unknown kind or an invalid body.

    At load rather than at provisioning, for the reason the module docstring
    gives: ``all_templates()`` loads every template in the test suite, so a
    broken document fails CI instead of the first onboarding that reaches for it.
    """
    for item in template.policies:
        try:
            kind = PolicyKind(item.kind)
        except ValueError as exc:
            raise ValidationError(
                f"template {name!r} declares a policy of kind {item.kind!r}, which is "
                f"not one of {', '.join(sorted(member.value for member in PolicyKind))}"
            ) from exc
        try:
            validate_body(kind, item.body)
        except PolicyValidationError as exc:
            raise ValidationError(
                f"template {name!r} carries an invalid {kind.value} document: {exc}"
            ) from exc


def all_templates() -> list[TenantTemplate]:
    """Every template, loaded. Used by the test that proves the library parses."""
    return [load(name) for name in available()]
