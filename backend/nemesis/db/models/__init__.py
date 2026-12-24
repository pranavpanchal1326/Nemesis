"""ORM models.

Every model module must be imported here. ``alembic/env.py`` imports this
package to populate ``Base.metadata``; a model that is defined but not imported
is invisible to autogenerate, which silently produces a migration that drops it.

Importing here also does the tenant-scoped table registration, and it does it
**from the schema rather than from a list**. Any table that has a ``tenant_id``
column is registered, whether or not it declared ``TenantScopedMixin``. A
hand-maintained list would be a second thing to remember, and the failure mode
of forgetting — a new table silently exempt from every isolation check — is the
one this module exists to prevent.
"""

from __future__ import annotations

from nemesis.db.base import Base
from nemesis.db.models.calendar import BusinessCalendar, CalendarException
from nemesis.db.models.closure import CitizenNotification, ClosureConfirmation
from nemesis.db.models.complaint import Complaint, ComplaintCluster
from nemesis.db.models.event import (
    ArchivedPartition,
    Event,
    EventChainHead,
    EventIdempotency,
    EventSnapshot,
)
from nemesis.db.models.evidence import EvidenceUpload
from nemesis.db.models.i18n import Translation
from nemesis.db.models.identity import (
    AuthorizationDecision,
    CredentialPolicy,
    IdentityProvider,
    ImpersonationSession,
    OidcAuthRequest,
    Role,
    RoleGrant,
    UserCredential,
    UserSession,
)
from nemesis.db.models.integration import (
    ApiKey,
    ApiKeyUsage,
    WebhookCursor,
    WebhookDelivery,
    WebhookEndpoint,
)
from nemesis.db.models.labelling import TrainingDataset, TrainingExample
from nemesis.db.models.organisation import (
    Contractor,
    ContractorCertification,
    Department,
    Shift,
    User,
    Zone,
)
from nemesis.db.models.osm import OsmPoi, OsmRoad, OsmTile
from nemesis.db.models.outbox import OutboxMessage, PipelineDeadLetter
from nemesis.db.models.policy import PolicyVersion
from nemesis.db.models.simulation import (
    EvaluationLabel,
    EvaluationSet,
    PolicyCertificate,
    ShadowObservation,
    SimulationRun,
)
from nemesis.db.models.taxonomy import TaxonomyNode, TaxonomyPromptSet
from nemesis.db.models.tenant import Tenant
from nemesis.db.models.trust import (
    ReviewDecision,
    ReviewQueueItem,
    SubmissionMedia,
)
from nemesis.db.models.work_order import BudgetAllocation, WorkOrder, WorkOrderSavedView
from nemesis.tenancy.registry import TENANT_COLUMN, register_tenant_scoped_table

for _table in Base.metadata.tables.values():
    if TENANT_COLUMN in _table.c:
        register_tenant_scoped_table(_table.name)

__all__ = [
    "ApiKey",
    "ApiKeyUsage",
    "ArchivedPartition",
    "AuthorizationDecision",
    "BudgetAllocation",
    "BusinessCalendar",
    "CalendarException",
    "CitizenNotification",
    "ClosureConfirmation",
    "Complaint",
    "ComplaintCluster",
    "Contractor",
    "ContractorCertification",
    "CredentialPolicy",
    "Department",
    "EvaluationLabel",
    "EvaluationSet",
    "Event",
    "EventChainHead",
    "EventIdempotency",
    "EventSnapshot",
    "EvidenceUpload",
    "IdentityProvider",
    "ImpersonationSession",
    "OidcAuthRequest",
    "OsmPoi",
    "OsmRoad",
    "OsmTile",
    "OutboxMessage",
    "PipelineDeadLetter",
    "PolicyCertificate",
    "PolicyVersion",
    "ReviewDecision",
    "ReviewQueueItem",
    "Role",
    "RoleGrant",
    "ShadowObservation",
    "Shift",
    "SimulationRun",
    "SubmissionMedia",
    "TaxonomyNode",
    "TaxonomyPromptSet",
    "Tenant",
    "TrainingDataset",
    "TrainingExample",
    "Translation",
    "User",
    "UserCredential",
    "UserSession",
    "WebhookCursor",
    "WebhookDelivery",
    "WebhookEndpoint",
    "WorkOrder",
    "WorkOrderSavedView",
    "Zone",
]
