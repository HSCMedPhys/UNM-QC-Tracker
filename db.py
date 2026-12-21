"""Database models (SQLAlchemy). SQLite by default, PostgreSQL via QC_DB_URL."""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import (
    JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint,
    create_engine, event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


def now_local() -> datetime:
    """Server local time (DICOM acquisition times are local too)."""
    return datetime.now().replace(microsecond=0)


class Base(DeclarativeBase):
    pass


class QCSession(Base):
    """One QC acquisition (normally one DICOM series) analysed against a protocol."""
    __tablename__ = "qc_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    scanner_id: Mapped[str] = mapped_column(String(64), index=True)
    protocol_id: Mapped[str] = mapped_column(String(64), index=True)
    # one session per (study, protocol); it may hold several series / images
    group_key: Mapped[str] = mapped_column(String(300), unique=True)
    study_uid: Mapped[str | None] = mapped_column(String(128))
    series_uid: Mapped[str | None] = mapped_column(String(128))
    acquired_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    source: Mapped[str] = mapped_column(String(32), default="dicom")  # dicom | upload | manual
    n_images: Mapped[int] = mapped_column(Integer, default=0)
    roles: Mapped[dict | None] = mapped_column(JSON)  # role -> number of images
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pass|warn|fail|error|pending
    error: Mapped[str | None] = mapped_column(Text)
    analysis_version: Mapped[str | None] = mapped_column(String(32))
    header: Mapped[dict | None] = mapped_column(JSON)
    overlay_file: Mapped[str | None] = mapped_column(String(256))
    files_dir: Mapped[str | None] = mapped_column(String(512))
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    review_comment: Mapped[str | None] = mapped_column(Text)
    alert_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime)  # failure escalated to Biomed / vendor
    # Record integrity: a signed-off session (or one inside a signed period) is locked.
    # Changing it needs an unlock with a reason, which is logged and flags the period review.
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Sessions are never deleted, only voided with a reason (kept for the record).
    voided: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    void_reason: Mapped[str | None] = mapped_column(Text)
    voided_by: Mapped[str | None] = mapped_column(String(64))
    voided_at: Mapped[datetime | None] = mapped_column(DateTime)

    measurements: Mapped[list["Measurement"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", order_by="Measurement.id")

    @property
    def when(self) -> datetime:
        return self.acquired_at or self.received_at


class Measurement(Base):
    __tablename__ = "measurements"
    __table_args__ = (UniqueConstraint("session_id", "metric_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("qc_sessions.id", ondelete="CASCADE"), index=True)
    metric_key: Mapped[str] = mapped_column(String(64), index=True)
    value: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), default="info")  # pass|warn|fail|info|missing
    reference: Mapped[float | None] = mapped_column(Float)  # nominal or baseline used
    tolerance_text: Mapped[str | None] = mapped_column(String(128))
    manual: Mapped[bool] = mapped_column(Boolean, default=False)
    entered_by: Mapped[str | None] = mapped_column(String(64))

    session: Mapped[QCSession] = relationship(back_populates="measurements")


class Baseline(Base):
    __tablename__ = "baselines"
    __table_args__ = (UniqueConstraint("scanner_id", "protocol_id", "metric_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    scanner_id: Mapped[str] = mapped_column(String(64))
    protocol_id: Mapped[str] = mapped_column(String(64))
    metric_key: Mapped[str] = mapped_column(String(64))
    value: Mapped[float] = mapped_column(Float)
    set_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    set_by: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(Text)


class UnmatchedSeries(Base):
    """Series received that could not be assigned to a scanner/protocol."""
    __tablename__ = "unmatched_series"

    id: Mapped[int] = mapped_column(primary_key=True)
    series_uid: Mapped[str] = mapped_column(String(128), unique=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    reason: Mapped[str] = mapped_column(Text)
    tags: Mapped[dict | None] = mapped_column(JSON)
    files_dir: Mapped[str] = mapped_column(String(512))
    n_images: Mapped[int] = mapped_column(Integer, default=0)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)


class ServiceEvent(Base):
    """Scanner fault / service log entry."""
    __tablename__ = "service_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    scanner_id: Mapped[str] = mapped_column(String(64), index=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    opened_by: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32), default="fault")  # fault | service | note
    description: Mapped[str] = mapped_column(Text)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("qc_sessions.id", ondelete="SET NULL"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_by: Mapped[str | None] = mapped_column(String(64))
    resolution: Mapped[str | None] = mapped_column(Text)


class AuditLog(Base):
    """Append-only trail of every change: who, when, what, and why."""
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now_local, index=True)
    user: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    detail: Mapped[str | None] = mapped_column(Text)
    scanner_id: Mapped[str | None] = mapped_column(String(64), index=True)
    session_id: Mapped[int | None] = mapped_column(Integer, index=True)
    reason: Mapped[str | None] = mapped_column(Text)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    full_name: Mapped[str] = mapped_column(String(128), default="")
    credentials: Mapped[str | None] = mapped_column(String(64))  # e.g. "RT(R)(MR)", "MD", "PhD, DABR"
    email: Mapped[str | None] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(16), default="viewer")
    password_hash: Mapped[str] = mapped_column(String(256))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    auth: Mapped[str] = mapped_column(String(16), default="local")  # local | ldap
    site: Mapped[str | None] = mapped_column(String(128))           # default site filter
    prefs: Mapped[dict | None] = mapped_column(JSON)                # personal dashboard views (web/dashprefs.py)

    @property
    def display(self) -> str:
        name = self.full_name or self.username
        return f"{name}, {self.credentials}" if self.credentials else name


class PeriodReview(Base):
    """Signature that a scanner's QC for a week / month / quarter / year has been reviewed."""
    __tablename__ = "period_reviews"

    id: Mapped[int] = mapped_column(primary_key=True)
    scanner_id: Mapped[str] = mapped_column(String(64), index=True)
    period_type: Mapped[str] = mapped_column(String(16))  # week | month | quarter | year
    period_start: Mapped[datetime] = mapped_column(DateTime)
    period_end: Mapped[datetime] = mapped_column(DateTime)  # exclusive
    signer_role: Mapped[str] = mapped_column(String(16))   # tech | physician | physicist
    username: Mapped[str] = mapped_column(String(64))
    signer_display: Mapped[str] = mapped_column(String(200))  # name + credentials at signing time
    signed_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    comment: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[dict | None] = mapped_column(JSON)      # snapshot of what was reviewed
    content_hash: Mapped[str] = mapped_column(String(64))  # SHA-256 of the reviewed records
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime)
    invalidated_reason: Mapped[str | None] = mapped_column(Text)


def _add_missing_columns(engine) -> None:
    """Tiny forward-only migration: add columns introduced by newer versions to existing tables."""
    from sqlalchemy import inspect
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in have:
                    ddl = col.type.compile(dialect=engine.dialect)
                    default = ""
                    if isinstance(col.type, Boolean):
                        default = " DEFAULT 0" if engine.dialect.name == "sqlite" else " DEFAULT false"
                    conn.exec_driver_sql(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {ddl}{default}')


def make_engine(url: str):
    kwargs = {}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    engine = create_engine(url, json_serializer=lambda o: json.dumps(o, default=str), **kwargs)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _pragma(dbapi_conn, _):  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
    if url.startswith("sqlite"):
        # Make the audit trail and signatures append-only at the database level.
        with engine.begin() as conn:
            conn.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
                BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END""")
            conn.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
                BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END""")
            conn.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS review_no_delete BEFORE DELETE ON period_reviews
                BEGIN SELECT RAISE(ABORT, 'signatures cannot be deleted'); END""")
            conn.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS session_no_delete BEFORE DELETE ON qc_sessions
                BEGIN SELECT RAISE(ABORT, 'QC records cannot be deleted; void them instead'); END""")
    return engine


def make_sessionmaker(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)


def audit(db, user: str | None, action: str, detail: str | None = None, *, scanner_id: str | None = None,
          session_id: int | None = None, reason: str | None = None) -> None:
    db.add(AuditLog(user=user, action=action, detail=detail, scanner_id=scanner_id,
                    session_id=session_id, reason=reason))


# ============================================================================ inventory & programme
class Equipment(Base):
    """Every piece of equipment under QC: scanners, X-ray rooms, ultrasound units, reading monitors...

    Scanners listed in the config file are synced in here at start-up (their DICOM match rules stay
    in the config); everything else can be added from the web UI."""
    __tablename__ = "equipment"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    modality: Mapped[str] = mapped_column(String(16))  # CT MR MG DX RF US NM PT DISPLAY OTHER
    site: Mapped[str] = mapped_column(String(128), default="Main")
    location: Mapped[str | None] = mapped_column(String(128))
    manufacturer: Mapped[str | None] = mapped_column(String(128))
    model: Mapped[str | None] = mapped_column(String(128))
    serial: Mapped[str | None] = mapped_column(String(128))
    install_date: Mapped[datetime | None] = mapped_column(DateTime)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    service_vendor: Mapped[str | None] = mapped_column(String(128))
    service_contract: Mapped[str | None] = mapped_column(String(128))
    service_phone: Mapped[str | None] = mapped_column(String(64))
    contract_expires: Mapped[datetime | None] = mapped_column(DateTime)
    accreditation_expires: Mapped[datetime | None] = mapped_column(DateTime)
    survey_date: Mapped[datetime | None] = mapped_column(DateTime)   # annual physics survey anniversary
    notes: Mapped[str | None] = mapped_column(Text)
    from_config: Mapped[bool] = mapped_column(Boolean, default=False)
    match: Mapped[dict | None] = mapped_column(JSON)          # DICOM rules (UI-added equipment)
    tests: Mapped[list | None] = mapped_column(JSON)          # extra test ids assigned in the UI
    operating_days: Mapped[list | None] = mapped_column(JSON)
    parent_id: Mapped[str | None] = mapped_column(String(64), index=True)  # e.g. a probe's ultrasound unit
    barcode: Mapped[str | None] = mapped_column(String(64), index=True)
    contact_email: Mapped[str | None] = mapped_column(String(200))     # user of a (home) reading monitor
    escalation_email: Mapped[str | None] = mapped_column(String(200))  # Biomed / vendor for failures
    intracavitary: Mapped[bool] = mapped_column(Boolean, default=False)  # probe needs high-level disinfection


class TestTemplate(Base):
    """A checklist / form test built in the UI (test builder)."""
    __tablename__ = "test_templates"
    __test__ = False  # not a pytest test class

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    modality: Mapped[str] = mapped_column(String(16))
    frequency: Mapped[str] = mapped_column(String(16), default="monthly")
    description: Mapped[str | None] = mapped_column(Text)
    items: Mapped[list] = mapped_column(JSON)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    updated_by: Mapped[str | None] = mapped_column(String(64))


class PhantomDesign(Base):
    """A phantom defined in the browser (phantom builder): ROIs placed on a reference image, in mm from the
    phantom centre, and measurements made from them. Becomes an image-analysis test with no code change."""
    __tablename__ = "phantom_designs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    modality: Mapped[str] = mapped_column(String(16))
    frequency: Mapped[str] = mapped_column(String(16), default="monthly")
    description: Mapped[str | None] = mapped_column(Text)
    identify: Mapped[dict | None] = mapped_column(JSON)       # header rules, e.g. {"SeriesDescription": "(?i)vendor qc"}
    slice: Mapped[str] = mapped_column(String(16), default="middle")
    instance: Mapped[int | None] = mapped_column(Integer)
    anchor: Mapped[str] = mapped_column(String(16), default="phantom")   # phantom | image
    bright: Mapped[bool | None] = mapped_column(Boolean)
    max_rotation: Mapped[float] = mapped_column(Float, default=10.0)
    rois: Mapped[list] = mapped_column(JSON, default=list)
    tools: Mapped[list | None] = mapped_column(JSON)          # profile / MTF / bars / low-contrast / geometry tools
    measures: Mapped[list] = mapped_column(JSON, default=list)
    ref_file: Mapped[str | None] = mapped_column(String(128))   # under data/phantoms
    ref_info: Mapped[dict | None] = mapped_column(JSON)          # spacing, size, centre, header summary
    ref_means: Mapped[list | None] = mapped_column(JSON)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    updated_by: Mapped[str | None] = mapped_column(String(64))


class ToleranceOverride(Base):
    """Limits for an image-analysis metric changed in the UI (instead of the config file)."""
    __tablename__ = "tolerance_overrides"
    __table_args__ = (UniqueConstraint("protocol_id", "metric_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    protocol_id: Mapped[str] = mapped_column(String(64))
    metric_key: Mapped[str] = mapped_column(String(64))
    tolerance: Mapped[dict] = mapped_column(JSON)
    set_by: Mapped[str | None] = mapped_column(String(64))
    set_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    note: Mapped[str | None] = mapped_column(Text)


class Document(Base):
    """Stored file: annual physicist survey, accreditation certificate, service report, attachment..."""
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    doc_type: Mapped[str] = mapped_column(String(32), default="other")
    filename: Mapped[str] = mapped_column(String(256))       # original name
    stored_as: Mapped[str] = mapped_column(String(128))      # name under data/documents
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64))
    equipment_id: Mapped[str | None] = mapped_column(String(64), index=True)
    session_id: Mapped[int | None] = mapped_column(Integer, index=True)
    service_event_id: Mapped[int | None] = mapped_column(Integer, index=True)
    staff_id: Mapped[int | None] = mapped_column(Integer, index=True)
    doc_date: Mapped[datetime | None] = mapped_column(DateTime)
    expires: Mapped[datetime | None] = mapped_column(DateTime)
    uploaded_by: Mapped[str | None] = mapped_column(String(64))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    voided: Mapped[bool] = mapped_column(Boolean, default=False)
    void_reason: Mapped[str | None] = mapped_column(Text)


class Staff(Base):
    """People whose credentials are tracked (they do not need a login)."""
    __tablename__ = "staff"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    title: Mapped[str | None] = mapped_column(String(64))     # technologist, radiologist, physicist...
    modalities: Mapped[list | None] = mapped_column(JSON)
    site: Mapped[str | None] = mapped_column(String(128))
    email: Mapped[str | None] = mapped_column(String(128))
    username: Mapped[str | None] = mapped_column(String(64))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Credential(Base):
    __tablename__ = "credentials"

    id: Mapped[int] = mapped_column(primary_key=True)
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id"), index=True)
    kind: Mapped[str] = mapped_column(String(64))             # ARRT, state license, MQSA, ABR, BLS...
    number: Mapped[str | None] = mapped_column(String(64))
    issued: Mapped[datetime | None] = mapped_column(DateTime)
    expires: Mapped[datetime | None] = mapped_column(DateTime)
    notes: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class CEEntry(Base):
    __tablename__ = "ce_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id"), index=True)
    date: Mapped[datetime] = mapped_column(DateTime)
    hours: Mapped[float] = mapped_column(Float)
    category: Mapped[str | None] = mapped_column(String(64))  # e.g. Mammography, CT, MR, General
    title: Mapped[str] = mapped_column(String(200))
    provider: Mapped[str | None] = mapped_column(String(128))
    entered_by: Mapped[str | None] = mapped_column(String(64))


class CERequirement(Base):
    """e.g. 'MQSA technologist CE': 15 h in Mammography per 36 months for staff with modality MG."""
    __tablename__ = "ce_requirements"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    hours: Mapped[float] = mapped_column(Float)
    window_months: Mapped[int] = mapped_column(Integer)
    category: Mapped[str | None] = mapped_column(String(64))  # only CE in this category counts
    applies_to_modality: Mapped[str | None] = mapped_column(String(16))
    applies_to_title: Mapped[str | None] = mapped_column(String(64))


class ExperienceEntry(Base):
    """Continuing experience: exams read or performed (a count for a period), or a physicist survey of one unit."""
    __tablename__ = "experience_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="exams")     # exams | survey
    date: Mapped[datetime] = mapped_column(DateTime)                    # exams: last day of the period counted
    modality: Mapped[str] = mapped_column(String(16), default="MG")
    count: Mapped[int] = mapped_column(Integer, default=1)              # exams in the period; 1 for a survey
    facility: Mapped[str | None] = mapped_column(String(128))           # surveys: facility surveyed
    unit: Mapped[str | None] = mapped_column(String(128))               # surveys: unit (name / serial)
    notes: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(32))              # manual | import
    entered_by: Mapped[str | None] = mapped_column(String(64))
    entered_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    voided: Mapped[bool] = mapped_column(Boolean, default=False)
    void_reason: Mapped[str | None] = mapped_column(Text)


class ExperienceRequirement(Base):
    """e.g. MQSA physicist: 6 units at 2 facilities per 24 months; MQSA technologist: 200 exams per 24 months."""
    __tablename__ = "experience_requirements"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16), default="exams")      # exams | survey
    modality: Mapped[str] = mapped_column(String(16))
    applies_to_title: Mapped[str | None] = mapped_column(String(64))
    window_months: Mapped[int] = mapped_column(Integer, default=24)
    min_count: Mapped[int] = mapped_column(Integer)                     # exams, or distinct units surveyed
    min_facilities: Mapped[int | None] = mapped_column(Integer)         # surveys: distinct facilities
    waived_by: Mapped[str | None] = mapped_column(String(64))           # credential kind that satisfies it (ABR MOC)
    source: Mapped[str | None] = mapped_column(String(200))


# ============================================================================ shielding, probes, EQUIP, notices
class Garment(Base):
    """Lead apron, thyroid shield, gonad shield, lead glasses... tracked by a barcode tag."""
    __tablename__ = "garments"

    id: Mapped[int] = mapped_column(primary_key=True)
    tag: Mapped[str] = mapped_column(String(64), unique=True)      # barcode printed on the label
    kind: Mapped[str] = mapped_column(String(32), default="apron")
    lead_mm: Mapped[float | None] = mapped_column(Float)            # lead equivalence
    size: Mapped[str | None] = mapped_column(String(32))
    manufacturer: Mapped[str | None] = mapped_column(String(128))
    serial: Mapped[str | None] = mapped_column(String(64))
    site: Mapped[str | None] = mapped_column(String(128))
    location: Mapped[str | None] = mapped_column(String(128))
    purchased: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(16), default="in_service")  # in_service | removed
    notes: Mapped[str | None] = mapped_column(Text)


class GarmentInspection(Base):
    __tablename__ = "garment_inspections"

    id: Mapped[int] = mapped_column(primary_key=True)
    garment_id: Mapped[int] = mapped_column(ForeignKey("garments.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    method: Mapped[str] = mapped_column(String(32), default="visual+fluoro")  # visual | fluoro | visual+fluoro
    result: Mapped[str] = mapped_column(String(8))                  # pass | fail
    defect_mm2: Mapped[float | None] = mapped_column(Float)
    defect_location: Mapped[str | None] = mapped_column(String(64))  # e.g. thyroid / gonads / other
    notes: Mapped[str | None] = mapped_column(Text)
    inspector: Mapped[str] = mapped_column(String(64))
    action: Mapped[str | None] = mapped_column(String(32))          # none | removed | repaired | recheck


class HLDLog(Base):
    """High-level disinfection of an intracavitary ultrasound probe."""
    __tablename__ = "hld_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    probe_id: Mapped[str] = mapped_column(String(64), index=True)   # Equipment id of the probe
    at: Mapped[datetime] = mapped_column(DateTime, default=now_local, index=True)
    method: Mapped[str] = mapped_column(String(64))                  # e.g. trophon, Cidex OPA
    cycle_id: Mapped[str | None] = mapped_column(String(64))         # device cycle / chemical lot
    indicator_pass: Mapped[bool] = mapped_column(Boolean, default=True)  # chemical indicator / test strip
    exposure_min: Mapped[float | None] = mapped_column(Float)
    temperature_c: Mapped[float | None] = mapped_column(Float)
    accession: Mapped[str | None] = mapped_column(String(64))        # exam it was used for (optional)
    operator: Mapped[str] = mapped_column(String(64))
    notes: Mapped[str | None] = mapped_column(Text)


class ImageQualityReport(Base):
    """MQSA / EQUIP clinical image quality feedback and corrective action."""
    __tablename__ = "image_quality_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    equipment_id: Mapped[str | None] = mapped_column(String(64), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now_local, index=True)
    reported_by: Mapped[str] = mapped_column(String(64))
    technologist: Mapped[str | None] = mapped_column(String(128))
    accession: Mapped[str | None] = mapped_column(String(64))
    deficiency: Mapped[str] = mapped_column(String(64))  # positioning, compression, exposure, motion, artifact...
    description: Mapped[str | None] = mapped_column(Text)
    corrective_action: Mapped[str | None] = mapped_column(Text)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    closed_by: Mapped[str | None] = mapped_column(String(64))


class ValidationRecord(Base):
    """Physicist validation of an automated analysis on a given scanner (before clinical use).

    kind: value    a manual measurement compared with the automated value for one metric
          overlay  ROI / overlay placement checked on this session
          signoff  the physicist accepts the analysis for clinical use on this scanner
    """
    __tablename__ = "validation_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    scanner_id: Mapped[str] = mapped_column(String(64), index=True)
    protocol_id: Mapped[str] = mapped_column(String(64), index=True)
    session_id: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))
    metric_key: Mapped[str | None] = mapped_column(String(64))
    auto_value: Mapped[float | None] = mapped_column(Float)
    manual_value: Mapped[float | None] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(Text)
    by: Mapped[str] = mapped_column(String(128))
    at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    voided: Mapped[bool] = mapped_column(Boolean, default=False)


class ParamOverride(Base):
    """An analysis parameter set in the browser (e.g. the ACR CT water-insert position), per protocol."""
    __tablename__ = "param_overrides"
    __table_args__ = (UniqueConstraint("protocol_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    protocol_id: Mapped[str] = mapped_column(String(64))
    key: Mapped[str] = mapped_column(String(64))
    value: Mapped[dict | list | float | str] = mapped_column(JSON)
    set_by: Mapped[str | None] = mapped_column(String(64))
    set_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class NoticeLog(Base):
    """Scheduled notices already sent (so a restart does not send them twice)."""
    __tablename__ = "notice_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(200), unique=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    recipients: Mapped[str | None] = mapped_column(Text)
    subject: Mapped[str | None] = mapped_column(String(300))


# ============================================================================ workflow (v1.10)
class SessionComment(Base):
    """Notes on a result, with @mentions. Append-only (comments are never edited or deleted)."""
    __tablename__ = "session_comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(Integer, index=True)
    author: Mapped[str] = mapped_column(String(64))
    author_display: Mapped[str] = mapped_column(String(200))
    text: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(16), default="note")    # note | repeat | first_fail
    at: Mapped[datetime] = mapped_column(DateTime, default=now_local)


class Notification(Base):
    """In-app notification for one user; personal alert rules decide whether and when it is e-mailed."""
    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("user_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    key: Mapped[str] = mapped_column(String(200))           # de-duplication key, e.g. "fail|123"
    kind: Mapped[str] = mapped_column(String(16))           # fail | warn | mention | missed | signoff
    text: Mapped[str] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_local)
    read_at: Mapped[datetime | None] = mapped_column(DateTime)
    delivery: Mapped[str] = mapped_column(String(12), default="none")   # immediate | digest | none
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime)


class ProtocolCard(Base):
    """Set-up instructions and a photo for a test, shown at the scanner."""
    __tablename__ = "protocol_cards"

    protocol_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    setup: Mapped[str | None] = mapped_column(Text)
    scan: Mapped[str | None] = mapped_column(Text)
    photo: Mapped[str | None] = mapped_column(String(200))
    updated_by: Mapped[str | None] = mapped_column(String(200))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)
