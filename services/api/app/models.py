from datetime import UTC, datetime
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, JSON, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .database import Base

def utc_now() -> datetime:
    """Naive UTC for database columns without triggering utcnow deprecation."""
    return datetime.now(UTC).replace(tzinfo=None)

class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[dict] = mapped_column(JSON)
    country_code: Mapped[str] = mapped_column(String(8))
    country_name: Mapped[dict] = mapped_column(JSON)
    domain: Mapped[dict] = mapped_column(JSON)
    region: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(40), default="ACTIVE")
    risk_level: Mapped[str] = mapped_column(String(20), default="LOW")
    # Languages used on the project are kept as native self-names
    # (glossonyms) and are intentionally not translated.
    languages: Mapped[list] = mapped_column(JSON, default=list)

class Case(Base):
    __tablename__ = "cases"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    title: Mapped[dict] = mapped_column(JSON)
    description: Mapped[dict] = mapped_column(JSON)
    type: Mapped[dict] = mapped_column(JSON)
    risk: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(40), default="NEW")
    deadline: Mapped[dict] = mapped_column(JSON)
    source_language: Mapped[dict] = mapped_column(JSON)
    detected_issues: Mapped[list] = mapped_column(JSON, default=list)
    project_routing_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    routing_status: Mapped[str] = mapped_column(String(40), default="ROUTED")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    project = relationship("Project")

class Claim(Base):
    """A case-scoped assertion that can be traced to one or more evidence rows."""
    __tablename__ = "claims"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    statement: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), default="UNVERIFIED")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    claim_id: Mapped[int | None] = mapped_column(ForeignKey("claims.id"), nullable=True, index=True)
    title: Mapped[dict] = mapped_column(JSON)
    source_type: Mapped[dict] = mapped_column(JSON)
    source_ref: Mapped[str] = mapped_column(String(160))
    excerpt: Mapped[dict] = mapped_column(JSON)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)

class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    agent: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(40), default="COMPLETED")
    summary: Mapped[dict] = mapped_column(JSON)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

class AgentTrace(Base):
    """One step of an agent-organization run (team assembly, a specialist
    round, coordination, planning or verification), with the tool calls it
    made and its structured output. Replaced on every re-analysis."""
    __tablename__ = "agent_traces"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    run_id: Mapped[str] = mapped_column(String(40), index=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    agent_id: Mapped[str] = mapped_column(String(40), index=True)
    round: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(24), default="COMPLETED", index=True)
    rationale: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    tool_calls: Mapped[list] = mapped_column(JSON, default=list)
    output: Mapped[dict] = mapped_column(JSON, default=dict)
    method: Mapped[str] = mapped_column(String(16), default="rules")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

class FieldMedia(Base):
    """Validated original field evidence (photo, video or voice), addressed by
    its SHA-256 so retries and duplicates store one copy."""
    __tablename__ = "field_media"
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id"), nullable=True, index=True
    )
    media_type: Mapped[str] = mapped_column(String(80))
    size: Mapped[int] = mapped_column(Integer)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    uploaded_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class FieldMediaGrant(Base):
    """Tenant/project authorization for globally content-addressed media.

    The blob can be deduplicated by SHA-256 without making its first uploader
    the global owner. Access is always decided by this explicit grant.
    """
    __tablename__ = "field_media_grants"
    __table_args__ = (
        UniqueConstraint(
            "sha256", "organization_id", "project_id",
            name="uq_field_media_grant_scope",
        ),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sha256: Mapped[str] = mapped_column(ForeignKey("field_media.sha256"), index=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    uploaded_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

class CaseInput(Base):
    """A question an agent needs a human to answer before it can conclude.
    Survives re-analysis so answers feed the next run."""
    __tablename__ = "case_inputs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    agent_id: Mapped[str] = mapped_column(String(40))
    question_key: Mapped[str] = mapped_column(String(120), index=True)
    question: Mapped[dict] = mapped_column(JSON)
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="OPEN", index=True)
    answered_by: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CompetitionSession(Base):
    """Isolated, resettable competition sandbox bound to one synthetic case."""
    __tablename__ = "competition_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), unique=True, index=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    reset_count: Mapped[int] = mapped_column(Integer, default=0)
    snapshot_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    title: Mapped[dict] = mapped_column(JSON)
    approver_role: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(40), default="PENDING")
    risk: Mapped[str] = mapped_column(String(20), default="HIGH")
    # Break the intentional Approval <-> Action metadata cycle for ordered DDL
    # generation. The persisted constraint already has this name (migration
    # 0004); use_alter changes creation order, not the relational contract.
    action_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "actions.id",
            name="fk_approvals_action_id",
            use_alter=True,
        ),
        nullable=True,
        index=True,
    )
    sandbox_session_id: Mapped[str | None] = mapped_column(ForeignKey("competition_sessions.id"), nullable=True, index=True)
    required_role: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    policy_version: Mapped[str] = mapped_column(String(64), default="legacy.v5", index=True)
    decided_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    decided_role: Mapped[str | None] = mapped_column(String(40), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decision_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision_signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decision_key_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class Action(Base):
    """A governed, idempotent intent to invoke one real tool."""
    __tablename__ = "actions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    approval_id: Mapped[int] = mapped_column(ForeignKey("approvals.id"), index=True)
    action_type: Mapped[str] = mapped_column(String(80), index=True)
    status: Mapped[str] = mapped_column(String(40), default="AWAITING_APPROVAL", index=True)
    evidence_refs: Mapped[list] = mapped_column(JSON, default=list)
    input_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    output_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    artifact_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    policy_version: Mapped[str] = mapped_column(String(64), default="legacy.v5", index=True)
    proposed_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    proposal_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    closed_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closure_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    closure_signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    closure_key_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Artifact(Base):
    """Content-addressed output produced by a governed action."""
    __tablename__ = "artifacts"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    action_id: Mapped[str] = mapped_column(ForeignKey("actions.id"), unique=True, index=True)
    artifact_ref: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    artifact_type: Mapped[str] = mapped_column(String(80))
    media_type: Mapped[str] = mapped_column(String(120))
    content: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class ExecutionReceipt(Base):
    """Immutable audit record for one real tool invocation."""
    __tablename__ = "execution_receipts"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    action_id: Mapped[str] = mapped_column(ForeignKey("actions.id"), unique=True, index=True)
    approval_id: Mapped[int] = mapped_column(ForeignKey("approvals.id"), index=True)
    executor: Mapped[str] = mapped_column(String(120))
    executor_role: Mapped[str | None] = mapped_column(String(40), nullable=True)
    policy_version: Mapped[str] = mapped_column(String(64), default="legacy.v5", index=True)
    action_type: Mapped[str] = mapped_column(String(80))
    started_at: Mapped[datetime] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(40), index=True)
    evidence_refs: Mapped[list] = mapped_column(JSON, default=list)
    input_digest: Mapped[str] = mapped_column(String(64))
    output_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    artifact_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    error_detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    receipt_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    receipt_signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    key_id: Mapped[str | None] = mapped_column(String(80), nullable=True)


class VerificationReceipt(Base):
    """Independent post-execution verification, distinct from analysis scoring."""
    __tablename__ = "verification_receipts"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    action_id: Mapped[str] = mapped_column(ForeignKey("actions.id"), unique=True, index=True)
    execution_receipt_id: Mapped[str] = mapped_column(ForeignKey("execution_receipts.id"), unique=True, index=True)
    approval_id: Mapped[int] = mapped_column(ForeignKey("approvals.id"), index=True)
    verified_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    verifier_role: Mapped[str | None] = mapped_column(String(40), nullable=True)
    policy_version: Mapped[str] = mapped_column(String(64), default="legacy.v5", index=True)
    status: Mapped[str] = mapped_column(String(40), index=True)
    findings: Mapped[list] = mapped_column(JSON, default=list)
    checks: Mapped[dict] = mapped_column(JSON, default=dict)
    evidence_refs: Mapped[list] = mapped_column(JSON, default=list)
    artifact_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    artifact_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verification_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verification_signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    key_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    verified_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class Verification(Base):
    __tablename__ = "verifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(40))
    citation_score: Mapped[float] = mapped_column(Float)
    evidence_score: Mapped[float] = mapped_column(Float)
    consistency_score: Mapped[float] = mapped_column(Float)
    findings: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[dict] = mapped_column(JSON)
    category: Mapped[dict] = mapped_column(JSON)
    jurisdiction: Mapped[dict] = mapped_column(JSON)
    language: Mapped[dict] = mapped_column(JSON)
    source_ref: Mapped[str] = mapped_column(String(160))
    content: Mapped[dict] = mapped_column(JSON)
    summary: Mapped[dict] = mapped_column(JSON)
    country_code: Mapped[str | None] = mapped_column(String(8), nullable=True, index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    document_type: Mapped[str] = mapped_column(String(40), default="GUIDANCE", index=True)
    authority: Mapped[str | None] = mapped_column(String(160), nullable=True)
    version: Mapped[str] = mapped_column(String(64), default="1.0")
    status: Mapped[str] = mapped_column(String(32), default="CURRENT", index=True)
    effective_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    review_due: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    lifecycle_stages: Mapped[list] = mapped_column(JSON, default=list)
    confidentiality: Mapped[str] = mapped_column(String(24), default="PUBLIC")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class CountryPack(Base):
    """Versioned jurisdiction configuration plus curated source registry."""
    __tablename__ = "country_packs"
    code: Mapped[str] = mapped_column(String(8), primary_key=True)
    name: Mapped[dict] = mapped_column(JSON)
    region: Mapped[str] = mapped_column(String(32), index=True)
    version: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(24), default="REVIEWED", index=True)
    languages: Mapped[list] = mapped_column(JSON, default=list)
    default_locale: Mapped[str] = mapped_column(String(20))
    timezone: Mapped[str] = mapped_column(String(64))
    currency: Mapped[str] = mapped_column(String(8))
    units: Mapped[str] = mapped_column(String(20), default="metric")
    supported_domains: Mapped[list] = mapped_column(JSON, default=list)
    authorities: Mapped[list] = mapped_column(JSON, default=list)
    permit_catalog: Mapped[list] = mapped_column(JSON, default=list)
    compliance_topics: Mapped[list] = mapped_column(JSON, default=list)
    glossary: Mapped[dict] = mapped_column(JSON, default=dict)
    data_policy: Mapped[dict] = mapped_column(JSON, default=dict)
    approval_policy: Mapped[dict] = mapped_column(JSON, default=dict)
    source_registry: Mapped[list] = mapped_column(JSON, default=list)
    disclaimer: Mapped[dict] = mapped_column(JSON)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    reviewed_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    review_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    source_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)

class TrainingModule(Base):
    __tablename__ = "training_modules"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[dict] = mapped_column(JSON)
    languages: Mapped[list] = mapped_column(JSON, default=list)
    risk: Mapped[str] = mapped_column(String(20))
    duration_min: Mapped[int] = mapped_column(Integer)
    modules: Mapped[list] = mapped_column(JSON, default=list)

# --- V1.3 M1: Universal Intake Foundation ------------------------------------
# These two tables are introduced *through Alembic* (migration 0002); they are
# also part of models.Base.metadata so the offline/test ``create_all`` path in
# main.lifespan keeps producing an identical schema without running migrations.

class IntakeSubmission(Base):
    """One universal-intake event: the raw text/document that was submitted,
    the deterministic language detection result and a link to the Case it
    produced. ``input_hash`` lets a reviewer confirm the parsed text or source
    document matches the original submission."""
    __tablename__ = "intake_submissions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id"), nullable=True, index=True
    )
    # Reference to the original input, not the input itself: "text:inline" for
    # a pasted notice, or the uploaded filename for a document.
    raw_input_ref: Mapped[str] = mapped_column(String(255))
    input_hash: Mapped[str] = mapped_column(String(64), index=True)
    parsed_text: Mapped[str] = mapped_column(Text)
    detected_language: Mapped[str] = mapped_column(String(8))
    case_id: Mapped[str | None] = mapped_column(ForeignKey("cases.id"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

class SourceDocument(Base):
    """A file attached to an intake submission (PDF / DOCX / TXT).

    The original bytes are retained with a content-addressed reference so a
    scanned document can enter the governed intake queue before OCR is
    available.  No public download endpoint is exposed by this model.
    """
    __tablename__ = "source_documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id"), nullable=True, index=True
    )
    intake_submission_id: Mapped[int] = mapped_column(ForeignKey("intake_submissions.id"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    file_type: Mapped[str] = mapped_column(String(16))
    storage_ref: Mapped[str] = mapped_column(String(255))
    parse_status: Mapped[str] = mapped_column(String(16), default="PARSED")
    content_type: Mapped[str | None] = mapped_column(String(160), nullable=True)
    byte_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    original_content: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


# --- V6.1 finals extension: evidence-grounded drawing intelligence ----------

class DrawingDocument(Base):
    """Immutable, tenant-scoped engineering drawing source."""

    __tablename__ = "drawing_documents"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    filename: Mapped[str] = mapped_column(String(255))
    file_type: Mapped[str] = mapped_column(String(16), index=True)
    content_type: Mapped[str] = mapped_column(String(160))
    byte_size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    storage_ref: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(32), default="RECEIVED", index=True)
    data_classification: Mapped[str] = mapped_column(String(24), default="internal", index=True)
    discipline: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    drawing_number: Mapped[str | None] = mapped_column(String(96), nullable=True, index=True)
    revision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    scale: Mapped[str | None] = mapped_column(String(32), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(24), nullable=True)
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
    original_content: Mapped[bytes] = mapped_column(LargeBinary)
    uploaded_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)


class DrawingSheet(Base):
    """One normalized page with reproducible text/vector parser results."""

    __tablename__ = "drawing_sheets"
    __table_args__ = (UniqueConstraint("drawing_id", "page_number"),)
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    drawing_id: Mapped[str] = mapped_column(ForeignKey("drawing_documents.id"), index=True)
    page_number: Mapped[int] = mapped_column(Integer)
    width: Mapped[float] = mapped_column(Float)
    height: Mapped[float] = mapped_column(Float)
    extracted_text: Mapped[str] = mapped_column(Text, default="")
    word_count: Mapped[int] = mapped_column(Integer, default=0)
    vector_primitive_count: Mapped[int] = mapped_column(Integer, default=0)
    parse_status: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class DrawingElement(Base):
    """Structured engineering fact with an exact source-sheet anchor."""

    __tablename__ = "drawing_elements"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    drawing_id: Mapped[str] = mapped_column(ForeignKey("drawing_documents.id"), index=True)
    sheet_id: Mapped[str] = mapped_column(ForeignKey("drawing_sheets.id"), index=True)
    element_type: Mapped[str] = mapped_column(String(48), index=True)
    label: Mapped[str] = mapped_column(String(160))
    value: Mapped[str] = mapped_column(Text)
    unit: Mapped[str | None] = mapped_column(String(24), nullable=True)
    bbox: Mapped[list] = mapped_column(JSON)
    confidence: Mapped[float] = mapped_column(Float)
    extraction_method: Mapped[str] = mapped_column(String(48))
    review_status: Mapped[str] = mapped_column(String(32), default="EXTRACTED", index=True)
    properties: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class DrawingAnalysisRun(Base):
    """Reproducible parse run and fail-closed model-readiness decision."""

    __tablename__ = "drawing_analysis_runs"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    drawing_id: Mapped[str] = mapped_column(ForeignKey("drawing_documents.id"), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    parser_version: Mapped[str] = mapped_column(String(64))
    source_sha256: Mapped[str] = mapped_column(String(64), index=True)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    model_ready: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    blockers: Mapped[list] = mapped_column(JSON, default=list)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DrawingModelRun(Base):
    """P1/P2 artifact slot; generation is separate from source analysis."""

    __tablename__ = "drawing_model_runs"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    drawing_document_id: Mapped[str] = mapped_column(ForeignKey("drawing_documents.id"), index=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    assumptions: Mapped[dict] = mapped_column(JSON, default=dict)
    manifest: Mapped[dict] = mapped_column(JSON, default=dict)
    validation: Mapped[dict] = mapped_column(JSON, default=dict)
    gltf_content: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    ifc_content: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    gltf_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ifc_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)

# --- V3.0 / Phase 7: production-pilot operating plane -----------------------

class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(24), default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class Identity(Base):
    """OIDC subject mapped to a GlobalInfra organization and project scope."""
    __tablename__ = "identities"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    issuer: Mapped[str] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(160))
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    roles: Mapped[list] = mapped_column(JSON, default=list)
    project_ids: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="ACTIVE")
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    actor_id: Mapped[str] = mapped_column(String(255), index=True)
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(160), index=True)
    resource_type: Mapped[str] = mapped_column(String(80), index=True)
    resource_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    outcome: Mapped[str] = mapped_column(String(24), index=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)


class FieldObservation(Base):
    __tablename__ = "field_observations"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(96), unique=True, index=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    twin_id: Mapped[str | None] = mapped_column(ForeignKey("twin_objects.id"), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(48), index=True)
    severity: Mapped[str] = mapped_column(String(20), index=True)
    description: Mapped[str] = mapped_column(Text)
    location: Mapped[dict] = mapped_column(JSON, default=dict)
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    reporter_id: Mapped[str] = mapped_column(String(255), index=True)
    sync_status: Mapped[str] = mapped_column(String(24), default="SYNCED", index=True)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("cases.id"), nullable=True, index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime)
    # Agent-organization analysis of the report and the AI's risk view; the
    # case risk is the higher of the reporter's severity and the AI's.
    analysis_status: Mapped[str] = mapped_column(String(16), default="PENDING", server_default="NOT_ANALYZED", index=True)
    ai_risk: Mapped[str | None] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class TwinSource(Base):
    __tablename__ = "twin_sources"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    source_type: Mapped[str] = mapped_column(String(40), index=True)
    name: Mapped[str] = mapped_column(String(160))
    uri: Mapped[str] = mapped_column(String(500))
    version: Mapped[str] = mapped_column(String(80))
    coordinate_reference_system: Mapped[str | None] = mapped_column(String(80), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="REGISTERED", index=True)
    checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class Connector(Base):
    __tablename__ = "connectors"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    connector_type: Mapped[str] = mapped_column(String(48), index=True)
    name: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(24), default="CONFIGURED", index=True)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class ConnectorSyncRun(Base):
    __tablename__ = "connector_sync_runs"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    connector_id: Mapped[str] = mapped_column(ForeignKey("connectors.id"), index=True)
    status: Mapped[str] = mapped_column(String(24), index=True)
    cursor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    records_read: Mapped[int] = mapped_column(Integer, default=0)
    records_written: Mapped[int] = mapped_column(Integer, default=0)
    records_rejected: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class IngestionReceipt(Base):
    """Immutable control-plane receipt for one data-ingestion operation.

    The receipt records validation and lineage without forcing documents,
    telemetry, master data or models into an event-shaped payload.  Domain
    objects stay in their native tables; actionable changes may emit events
    later through the workflow layer.
    """
    __tablename__ = "ingestion_receipts"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    channel: Mapped[str] = mapped_column(String(48), index=True)
    source_type: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    records_received: Mapped[int] = mapped_column(Integer, default=1)
    records_accepted: Mapped[int] = mapped_column(Integer, default=1)
    records_rejected: Mapped[int] = mapped_column(Integer, default=0)
    target_type: Mapped[str] = mapped_column(String(64))
    target_id: Mapped[str | None] = mapped_column(String(96), nullable=True, index=True)
    checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mapping_version: Mapped[str] = mapped_column(String(64), default="globalinfra.canonical.v1")
    validation_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    lineage: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)


class AIQualityRun(Base):
    __tablename__ = "ai_quality_runs"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    suite: Mapped[str] = mapped_column(String(80), index=True)
    model_provider: Mapped[str] = mapped_column(String(48))
    model_name: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(24), index=True)
    score: Mapped[float] = mapped_column(Float)
    thresholds: Mapped[dict] = mapped_column(JSON, default=dict)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    dataset_version: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class PilotMeasurement(Base):
    """Evidence-linked baseline/assisted measure for an ROI shadow pilot."""
    __tablename__ = "pilot_measurements"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    metric_name: Mapped[str] = mapped_column(String(80), index=True)
    direction: Mapped[str] = mapped_column(String(16))
    baseline_value: Mapped[float] = mapped_column(Float)
    assisted_value: Mapped[float] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(32))
    sample_size: Mapped[int] = mapped_column(Integer)
    evidence_ref: Mapped[str] = mapped_column(String(255))
    evidence_digest: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), default="RECORDED_UNVERIFIED", index=True)
    recorded_by: Mapped[str] = mapped_column(String(120))
    verified_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

# --- V2.0: Full-lifecycle Digital Twin --------------------------------------

class TwinObject(Base):
    """A stable, source-neutral identity for a spatial or functional asset."""
    __tablename__ = "twin_objects"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("twin_objects.id"), nullable=True, index=True)
    object_type: Mapped[str] = mapped_column(String(40), index=True)
    name: Mapped[dict] = mapped_column(JSON)
    lifecycle_stage: Mapped[str] = mapped_column(String(40), index=True)
    status: Mapped[str] = mapped_column(String(48), index=True)
    health_score: Mapped[float] = mapped_column(Float, default=100.0)
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    geometry_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ifc_guid: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    location: Mapped[dict] = mapped_column(JSON, default=dict)
    properties: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

class TwinRelation(Base):
    __tablename__ = "twin_relations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("twin_objects.id"), index=True)
    target_id: Mapped[str] = mapped_column(ForeignKey("twin_objects.id"), index=True)
    relation_type: Mapped[str] = mapped_column(String(40), index=True)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)

class TwinStateHistory(Base):
    __tablename__ = "twin_state_history"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    twin_id: Mapped[str] = mapped_column(ForeignKey("twin_objects.id"), index=True)
    previous_status: Mapped[str] = mapped_column(String(48))
    status: Mapped[str] = mapped_column(String(48), index=True)
    source_system: Mapped[str] = mapped_column(String(64))
    evidence_ref: Mapped[str] = mapped_column(String(255))
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    effective_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)

class TwinEvent(Base):
    __tablename__ = "twin_events"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    twin_id: Mapped[str] = mapped_column(ForeignKey("twin_objects.id"), index=True)
    event_type: Mapped[str] = mapped_column(String(40), index=True)
    severity: Mapped[str] = mapped_column(String(20), index=True)
    title: Mapped[dict] = mapped_column(JSON)
    domain: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(40))
    evidence_refs: Mapped[list] = mapped_column(JSON, default=list)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)

class TwinScheduleLink(Base):
    __tablename__ = "twin_schedule_links"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    twin_id: Mapped[str] = mapped_column(ForeignKey("twin_objects.id"), index=True)
    wbs_code: Mapped[str] = mapped_column(String(64), index=True)
    activity_id: Mapped[str] = mapped_column(String(64), index=True)
    planned_progress: Mapped[float] = mapped_column(Float)
    actual_progress: Mapped[float] = mapped_column(Float)
    schedule_variance_days: Mapped[int] = mapped_column(Integer, default=0)
    cost_code: Mapped[str] = mapped_column(String(64))
    budget: Mapped[float] = mapped_column(Float, default=0.0)
    forecast: Mapped[float] = mapped_column(Float, default=0.0)

class TwinSensor(Base):
    __tablename__ = "twin_sensors"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    twin_id: Mapped[str] = mapped_column(ForeignKey("twin_objects.id"), index=True)
    sensor_type: Mapped[str] = mapped_column(String(40))
    unit: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="ONLINE")
    threshold_warning: Mapped[float] = mapped_column(Float)
    threshold_critical: Mapped[float] = mapped_column(Float)
    latest_value: Mapped[float] = mapped_column(Float)
    sampled_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

class CommissioningItem(Base):
    __tablename__ = "commissioning_items"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    twin_id: Mapped[str] = mapped_column(ForeignKey("twin_objects.id"), index=True)
    system: Mapped[dict] = mapped_column(JSON)
    test_pack: Mapped[str] = mapped_column(String(80))
    stage: Mapped[str] = mapped_column(String(40), index=True)
    punch_open: Mapped[int] = mapped_column(Integer, default=0)
    document_completeness: Mapped[float] = mapped_column(Float, default=0.0)
    readiness: Mapped[float] = mapped_column(Float, default=0.0)

class MaintenanceRecord(Base):
    __tablename__ = "maintenance_records"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    twin_id: Mapped[str] = mapped_column(ForeignKey("twin_objects.id"), index=True)
    work_type: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(40), index=True)
    priority: Mapped[str] = mapped_column(String(20))
    description: Mapped[dict] = mapped_column(JSON)
    due_at: Mapped[datetime] = mapped_column(DateTime)

class TwinScenario(Base):
    __tablename__ = "twin_scenarios"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[dict] = mapped_column(JSON)
    scenario_type: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="READY")
    assumptions: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

# --- V4.0 / Phase 8: operational twin --------------------------------------

class TwinProfile(Base):
    __tablename__ = "twin_profiles"
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40))
    slug: Mapped[str] = mapped_column(String(96), unique=True, index=True)
    center: Mapped[list] = mapped_column(JSON)
    version: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(32), default="OPERATIONAL")
    generated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class TwinModelVersion(Base):
    __tablename__ = "twin_model_versions"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    version: Mapped[str] = mapped_column(String(80), index=True)
    format: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24), index=True)
    checksum: Mapped[str] = mapped_column(String(64))
    uri: Mapped[str] = mapped_column(String(500))
    object_count: Mapped[int] = mapped_column(Integer, default=0)
    change_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class TwinConversionJob(Base):
    __tablename__ = "twin_conversion_jobs"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    input_format: Mapped[str] = mapped_column(String(24))
    input_ref: Mapped[str] = mapped_column(String(500))
    input_checksum: Mapped[str] = mapped_column(String(64))
    output_formats: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), index=True)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    adapter: Mapped[str] = mapped_column(String(80))
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error_detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class TwinTelemetryReading(Base):
    __tablename__ = "twin_telemetry_readings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    sensor_id: Mapped[str] = mapped_column(ForeignKey("twin_sensors.id"), index=True)
    twin_id: Mapped[str] = mapped_column(ForeignKey("twin_objects.id"), index=True)
    value: Mapped[float] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(20))
    quality: Mapped[str] = mapped_column(String(20), default="GOOD")
    sampled_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class TwinCopilotRun(Base):
    __tablename__ = "twin_copilot_runs"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    query: Mapped[str] = mapped_column(Text)
    intent: Mapped[str] = mapped_column(String(48))
    answer: Mapped[str] = mapped_column(Text)
    citations: Mapped[list] = mapped_column(JSON, default=list)
    confidence: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(24), default="GROUNDED")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class AssistantSession(Base):
    """Server-side memory of one assistant conversation: the recent turns and
    what "this case" / "this project" currently refer to."""
    __tablename__ = "assistant_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    subject: Mapped[str] = mapped_column(String(255), index=True)
    turns: Mapped[list] = mapped_column(JSON, default=list)
    context: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class RectificationTask(Base):
    """A corrective-action task (整改任务) derived from an NCR / SIR / safety NCR case.

    Status moves only through ``app.rectification`` transitions. Dispatch approval,
    engineer sign-off and owner/supervisor acceptance are stored on the task with
    their own digests and signatures; they never touch ``Approval``/``Action`` rows
    of the case, so the document workflow's approval gating is unaffected.
    """
    __tablename__ = "rectification_tasks"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(64), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    source_ref: Mapped[str] = mapped_column(String(120))
    source_kind: Mapped[str] = mapped_column(String(24))
    issue_key: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    requirement_items: Mapped[list] = mapped_column(JSON, default=list)
    responsible_subject: Mapped[str] = mapped_column(String(255))
    responsible_name: Mapped[str] = mapped_column(String(160))
    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    status: Mapped[str] = mapped_column(String(40), index=True)
    escalation_level: Mapped[int] = mapped_column(Integer, default=0)
    recurrence_of: Mapped[str | None] = mapped_column(String(96), nullable=True, index=True)
    created_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    dispatch_decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    dispatch_decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    dispatch_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dispatch_signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    dispatch_key_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    accepted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    accepted_role: Mapped[str | None] = mapped_column(String(40), nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closure_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    closure_signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    closure_key_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    chain_head: Mapped[str | None] = mapped_column(String(64), nullable=True)


class RectificationEvidence(Base):
    """One before/after photo of a corrective action, bound to its content hash,
    the server receipt time and the previous record in the task's digest chain."""
    __tablename__ = "rectification_evidence"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("rectification_tasks.id"), index=True)
    phase: Mapped[str] = mapped_column(String(16))
    media_sha256: Mapped[str] = mapped_column(ForeignKey("field_media.sha256"), index=True)
    storage_ref: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(80))
    size: Mapped[int] = mapped_column(Integer)
    captured_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    description: Mapped[str] = mapped_column(Text, default="")
    submitted_by: Mapped[str] = mapped_column(String(255))
    submitted_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    prev_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record_digest: Mapped[str] = mapped_column(String(64), index=True)


class RectificationGapCheck(Base):
    """Snapshot of the evidence-gap hints for one evidence set. It is advisory:
    it lists what is missing or unaddressed and never states a pass or fail."""
    __tablename__ = "rectification_gap_checks"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("rectification_tasks.id"), index=True)
    evidence_digest: Mapped[str] = mapped_column(String(64), index=True)
    result: Mapped[str] = mapped_column(String(24))
    gaps: Mapped[list] = mapped_column(JSON, default=list)
    items: Mapped[list] = mapped_column(JSON, default=list)
    requested_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    prev_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record_digest: Mapped[str] = mapped_column(String(64))


class RectificationInspection(Base):
    """Qualified engineer re-inspection decision. Signed by a person; the system
    never produces a PASS on its own."""
    __tablename__ = "rectification_inspections"
    id: Mapped[str] = mapped_column(String(96), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("rectification_tasks.id"), index=True)
    outcome: Mapped[str] = mapped_column(String(16))
    inspector_subject: Mapped[str] = mapped_column(String(255))
    qualification_ref: Mapped[str] = mapped_column(String(160))
    comments: Mapped[str] = mapped_column(Text, default="")
    gap_check_id: Mapped[str] = mapped_column(ForeignKey("rectification_gap_checks.id"))
    gap_override_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    evidence_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    prev_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record_digest: Mapped[str] = mapped_column(String(64), index=True)
