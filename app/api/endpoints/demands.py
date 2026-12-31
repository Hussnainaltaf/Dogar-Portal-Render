"""Demand File endpoints + Trade (JobCategory) management + Assignment workflow.

The Trades tab returns rich candidate cards (photo, name, S/O father, status pill)
ready for the reference grid layout. Unassignment performs *full cleanup*:
- delete the CandidateAssignment row,
- clear derived workflow stage on the candidate (back to NEW or DOCS_PENDING),
- clear any cached document_merge state on GeneratedDocument rows tied to this
  assignment context,
- emit an AuditLog row capturing the snapshot.
"""
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.permissions import require_permission
from app.core.tenancy import get_tenant_db
from app.core.workflow import (
    AuditAction,
    AuditEntity,
    CandidateStage,
    normalize_demand_status,
    normalize_stage,
    stage_label,
    stage_pill_classes,
)
from app.models import (
    Candidate,
    CandidateAssignment,
    Client,
    Demand,
    GeneratedDocument,
    JobCategory,
    User,
)
from app.models.lookups import ClientStatement, CompanySettings
from app.services import audit as audit_svc
from app.services.cache import get_cache, make_key
from app.services.validation import (
    WorkflowValidationError,
    validate_demand_status_change,
)

router = APIRouter()


def _to_dict(row):
    out = {}
    for col in row.__table__.columns:
        v = getattr(row, col.name)
        if hasattr(v, "isoformat"):
            v = v.isoformat()
        out[col.name] = v
    return out


# ============================================================================
# File-number convention (REAL DATA DRIVEN - verified against legacy MySQL
# backup in /home/user/uploaded_files/ and 2,249 migrated rows in the live DB)
#
#   STORAGE  : `demands.file_number` is the raw sequential integer as a string
#              ("5983", "6022", "8185"). This preserves byte-for-byte
#              compatibility with the legacy MySQL `receipts` table whose
#              file numbers were also raw integers (see cash_book row 24:
#              "...balance file no.5819" and ref_id columns).
#
#   DISPLAY  : Always render as `{file_prefix}{file_number}` where
#              `file_prefix` comes from CompanySettings (default "DTC/786/").
#              Result: "DTC/786/8185", "DTC/786/8186" etc.
#
#   AUTO-GEN : `_next_file_number()` finds the highest integer across the
#              demands table (handling both raw and prefixed values for
#              safety) and returns the next integer as a string.
#
#   USER OVERRIDE: If the create-demand payload supplies a file_number, we
#              strip any leading prefix before storage so storage stays
#              consistent. So a user typing "DTC/786/9000" or just "9000"
#              both end up stored as "9000".
# ============================================================================
import re

# M-2 FIX (audit 2026-07-03): removed hardcoded "DTC/786/" fallback that was
# leaking Dogar Trading's branding onto every other tenant's file numbers.
# The prefix now comes exclusively from CompanySettings.file_prefix (which is
# seeded per-tenant at provisioning time in tenant_service.py). If a tenant
# genuinely has an empty file_prefix, we return "" (no prefix) rather than
# forging a Dogar-branded one.
_PREFIX_DEFAULT = ""


def _get_prefix(db: Session) -> str:
    from app.core.company_settings_cache import get_company_settings_dict
    settings = get_company_settings_dict(db, CompanySettings)
    if settings and settings.get("file_prefix"):
        p = settings["file_prefix"].strip()
        if not p:
            return _PREFIX_DEFAULT
        # Ensure trailing separator
        if p.endswith("/") or p.endswith("-") or p.endswith("_"):
            return p
        return p + "/"
    return _PREFIX_DEFAULT


def _strip_prefix(file_number, prefix=None):
    """Extract the trailing integer portion of a file_number, whatever format."""
    if not file_number:
        return ""
    s = str(file_number).strip()
    if prefix and s.startswith(prefix):
        s = s[len(prefix):].strip()
    m = re.search(r"(\d+)\s*$", s)
    return m.group(1) if m else s


def display_file_number(file_number, prefix=None):
    """Render a file_number for display. Always returns prefixed form.

    Examples (with prefix='DTC/786/' resolved from CompanySettings):
        '8185'         -> 'DTC/786/8185'
        'DTC/786/8185' -> 'DTC/786/8185'  (idempotent)
        '6022'         -> 'DTC/786/6022'
        ''             -> ''

    M-2 FIX: when prefix is not passed and no tenant-level prefix is set,
    the function returns the raw file_number unchanged (never forges a
    Dogar-branded prefix onto another tenant's data).
    """
    if not file_number:
        return ""
    s = str(file_number).strip()
    p = prefix or _PREFIX_DEFAULT
    if s.startswith(p):
        return s
    # If it's already a formatted non-numeric string, leave alone
    if not s.isdigit() and "/" in s:
        return s
    return f"{p}{_strip_prefix(s, p)}"


def _next_file_number(db: Session) -> str:
    """Return the next file_number AS A RAW INTEGER STRING (not prefixed).

    Scans every existing row, extracts the trailing integer part, finds the
    max, and returns max+1 as a plain string. Falls back to
    settings.starting_point if no rows exist or all rows are malformed.
    """
    settings = db.query(CompanySettings).first()
    start = (settings.starting_point if settings else 0) or 0
    prefix = _get_prefix(db)

    rows = db.query(Demand.file_number).all()
    max_n = start
    for (fn,) in rows:
        tail = _strip_prefix(fn, prefix)
        if not tail:
            continue
        try:
            n = int(tail)
            if n > max_n:
                max_n = n
        except (ValueError, TypeError):
            continue
    return str(max_n + 1)


def _normalize_user_file_number(file_number, prefix=None):
    """Convert a user-supplied file_number to canonical storage form.

    Users may type 'DTC/786/9000' or just '9000' - we always store as '9000'
    so the storage convention stays clean and queries remain consistent.
    """
    if not file_number:
        return ""
    return _strip_prefix(str(file_number).strip(), prefix or _PREFIX_DEFAULT) or str(file_number).strip()


# Date handling (2026-07-03): date coercion now lives at the column-type
# level -- see app/db/types.py FlexibleDate, applied to every Date column on
# all models. The helpers below delegate to the shared coerce_date so any
# code that still calls them keeps working, and _DEMAND_DATE_COLS detects
# FlexibleDate columns correctly (the old check matched the raw "Date" type
# name only, which broke silently once the models switched to FlexibleDate).
from app.db.types import FlexibleDate as _FlexDate  # noqa: E402
from app.db.types import coerce_date as _coerce_date

_DEMAND_DATE_COLS = {
    c.name for c in Demand.__table__.columns
    if isinstance(c.type, _FlexDate) or type(c.type).__name__ in ("Date", "DATE")
}


def _coerce_demand_dates(data: dict) -> dict:
    """Convert any date-typed Demand columns in-place to Python date objects."""
    for k in list(data.keys()):
        if k in _DEMAND_DATE_COLS:
            data[k] = _coerce_date(data[k])
            if data[k] is None:
                data.pop(k)
    return data


# ============================================================================
# Demand CRUD
# ============================================================================
@router.get("/config/next-file-number")
def get_next_file_number(
    db: Session = Depends(get_tenant_db),
    user: User = Depends(require_permission("demands:create")),
):
    """Peek at the next demand file number.

    SECURITY (audit 2026-08-10): this was the only demand route with no
    permission dependency, so it answered anonymously. That leaked two things
    about the tenant to an unauthenticated caller: the file-number scheme
    (``prefix``) and, via ``next_seq``, the running count of demand files ever
    created -- a direct read on business volume, and pollable to watch that
    volume change over time.

    It is guarded with ``demands:create`` rather than ``demands:view`` because
    its only caller is the "Add Demand" wizard, which pre-fills the file-number
    field; a user who cannot create a demand has no reason to reserve one.
    """
    prefix = _get_prefix(db)
    nxt = _next_file_number(db)
    return {"prefix": prefix, "next_seq": nxt, "display": display_file_number(nxt, prefix)}

@router.get("/")
def list_demands(request: Request, db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:view")),
                 q: Optional[str] = None, status: Optional[str] = None, client_id: Optional[int] = None,
                 skip: int = 0, limit: int = 200,
                 compact: bool = False):
    limit = min(limit, 500)  # hard cap; clamp for backward compat
    """List demands. ``compact=true`` returns only picker fields.

    PERF 2026-08-01: the Candidates and Demands screens populate filter
    dropdowns with ``GET /api/demands/?limit=500``, then immediately reduce each
    row to ``{value: id, label: file_number_display}``. Measured cost of that one
    request: 490 KB of JSON (50 KB gzipped) and ~111 ms, versus 29 KB for the
    actual page of candidate data it sits next to. Every row also carried a
    joinedload of job_categories + client and a per-row assigned-count
    aggregation that the dropdown throws away.

    ``compact`` is a new opt-in parameter, so every existing caller keeps byte-
    identical responses; only the SPA's option fetches pass it.
    """
    # AUDIT FIX (2026-06-19): cache key scoped by tenant slug as well as
    # user.id -- see the matching fix/comment in candidates.py for the
    # cross-tenant cache-collision rationale.
    _req_tenant = getattr(request.state, "tenant", None)
    _tenant_key = _req_tenant.slug if _req_tenant else "root"
    cache = get_cache()
    # `compact` is part of the cache key: without it a compact response could be
    # served to a caller that asked for the full shape, and vice versa.
    _cache_key = make_key("demands", f"{_tenant_key}:{user.id}", q=q, status=(status.strip().lower() if status else None), client_id=client_id, skip=skip,
                          limit=limit, compact=compact)
    _cached = cache.get(_cache_key)
    if _cached is not None:
        return _cached

    if compact:
        # Same filters and ordering as the full path (so the picker lists exactly
        # the demands the user may see, in the same order), but no eager loads and
        # no per-row aggregation.
        cq = db.query(Demand.id, Demand.file_number)
        if user.role == "agent":
            cq = cq.filter(Demand.created_by_id == user.id)
        if status:
            cq = cq.filter(func.lower(Demand.status) == status.strip().lower())
        if client_id is not None:
            cq = cq.filter(Demand.client_id == client_id)
        if q:
            cq = cq.filter(
                (Demand.file_number.ilike(f"%{q}%"))
                | (Demand.permission_no.ilike(f"%{q}%"))
                | (Demand.sponsor_name.ilike(f"%{q}%"))
            )
        c_total = cq.count()
        prefix = _get_prefix(db)
        c_items = [
            {
                "id": rid,
                "file_number": fnum,
                "file_number_display": display_file_number(fnum, prefix),
            }
            for rid, fnum in cq.order_by(Demand.id.desc()).offset(skip).limit(limit).all()
        ]
        c_result = {"total": c_total, "items": c_items}
        cache.set(_cache_key, c_result, ttl=60)
        return c_result

    query = db.query(Demand).options(joinedload(Demand.job_categories), joinedload(Demand.client))

    if user.role == "agent":
        query = query.filter(Demand.created_by_id == user.id)
    if status:
        query = query.filter(func.lower(Demand.status) == status.strip().lower())
    if client_id is not None:
        query = query.filter(Demand.client_id == client_id)

    if q:
        query = query.filter(
            (Demand.file_number.ilike(f"%{q}%")) |
            (Demand.permission_no.ilike(f"%{q}%")) |
            (Demand.sponsor_name.ilike(f"%{q}%"))
        )
    total = query.count()
    rows = query.order_by(Demand.id.desc()).offset(skip).limit(limit).all()
    prefix = _get_prefix(db)
    # Pre-compute assigned counts per job_category for the visible page (one query)
    jc_ids = [jc.id for d in rows for jc in d.job_categories]
    assigned_by_jc = {}
    if jc_ids:
        for jc_id, cnt in (
            db.query(CandidateAssignment.job_category_id, func.count(CandidateAssignment.id))
            .filter(CandidateAssignment.job_category_id.in_(jc_ids))
            .group_by(CandidateAssignment.job_category_id)
            .all()
        ):
            assigned_by_jc[jc_id] = cnt
    items = []
    for d in rows:
        total_slots = sum(jc.quantity for jc in d.job_categories)
        assigned_count = sum(assigned_by_jc.get(jc.id, 0) for jc in d.job_categories)
        items.append({
            **_to_dict(d),
            "file_number_display": display_file_number(d.file_number, prefix),
            "client_name": d.client.company_name if d.client else "",
            "client_id": d.client_id,
            "trades_count": len(d.job_categories),
            "total_slots": total_slots,
            "assigned_count": assigned_count,
            "status": normalize_demand_status(d.status),
        })
    result = {"total": total, "items": items}
    cache.set(_cache_key, result, ttl=60)
    return result


@router.post("/")
def create_demand(payload: dict, request: Request, db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:create"))):
    # Stable Pydantic/Zod-compatible issue shape lets the SPA render errors at
    # their fields instead of turning validation failures into global toasts.
    issues = []
    # Keep the long-standing programmatic API backwards compatible while the
    # three-step SPA opts into its stricter contract explicitly.
    wizard_validation = payload.get("validation_mode") == "wizard"
    required = {"client_id": "Client is required"}
    if wizard_validation:
        required.update({
            "receiving_date": "Receiving date is required",
            "status": "Status is required",
            "visa_number": "Visa number is required",
            "bataka_number": "Bataka number is required",
            "visa_issue_date": "Visa issue date is required",
            "country": "Country is required",
            "embassy": "Embassy is required",
            "sponsor_name": "Sponsor name is required",
        })
    for field, message in required.items():
        if payload.get(field) is None or (isinstance(payload.get(field), str) and not payload[field].strip()):
            issues.append({"loc": ["body", field], "msg": message, "type": "value_error.required"})
    try:
        client_id = int(payload.get("client_id") or 0)
    except (TypeError, ValueError):
        client_id = 0
    if payload.get("client_id") and client_id < 1:
        issues.append({"loc": ["body", "client_id"], "msg": "Select a valid client", "type": "value_error"})
    elif client_id and not db.query(Client.id).filter(Client.id == client_id).first():
        issues.append({"loc": ["body", "client_id"], "msg": "Selected client does not exist", "type": "value_error"})
    positions = payload.get("positions")
    if wizard_validation and (not isinstance(positions, list) or not positions):
        issues.append({"loc": ["body", "positions", 0, "trade"], "msg": "Add at least one visa position", "type": "value_error.required"})
    elif wizard_validation and isinstance(positions, list):
        for index, pos in enumerate(positions):
            if not isinstance(pos, dict) or not str(pos.get("trade") or "").strip():
                issues.append({"loc": ["body", "positions", index, "trade"], "msg": "Visa category is required", "type": "value_error.required"})
            try:
                quantity = int(pos.get("quantity") or 0) if isinstance(pos, dict) else 0
            except (TypeError, ValueError):
                quantity = 0
            if quantity < 1:
                issues.append({"loc": ["body", "positions", index, "quantity"], "msg": "Quantity must be at least 1", "type": "value_error.number.not_ge"})
    if issues:
        raise HTTPException(status_code=422, detail=issues)

    # `demand_code` is excluded for the same reason as `file_number`: both are
    # DERIVED here, not client-supplied. Below we build the row with
    # `Demand(file_number=..., demand_code=file_number, ...)`, and PATCH mirrors
    # file_number onto demand_code too (see update_demand). Leaving demand_code
    # in `data` meant that a payload containing it -- which the public
    # DemandCreate schema marks REQUIRED -- passed the same keyword twice and
    # raised TypeError, so every documented create request returned 500.
    # Found by installing the release build and calling the endpoint; the unit
    # suite never sent the documented body. Regression test:
    # tests/test_release_acceptance.py::test_create_demand_accepts_the_documented_payload
    allowed = {c.name for c in Demand.__table__.columns} - {
        "id", "created_at", "updated_at", "file_number", "demand_code",
    }
    data = {k: v for k, v in payload.items() if k in allowed and v is not None}
    try:
        _coerce_demand_dates(data)  # ISO strings from SPA -> Python date objects
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=[{
            "loc": ["body", "receiving_date"],
            "msg": "Enter valid dates in YYYY-MM-DD format",
            "type": "value_error.date",
        }]) from exc
    if "status" in data:
        data["status"] = normalize_demand_status(data["status"])

    # Normalize user-supplied file_number (strip any prefix). If blank, auto-generate.
    raw_input = (payload.get("file_number") or "").strip()
    file_number = _normalize_user_file_number(raw_input, _get_prefix(db)) if raw_input else _next_file_number(db)

    # Collision safety: if user typed a duplicate, bump to next available
    while db.query(Demand).filter(Demand.file_number == file_number).first():
        try:
            file_number = str(int(file_number) + 1)
        except ValueError:
            file_number = _next_file_number(db)

    obj = Demand(file_number=file_number, demand_code=file_number, **data)
    db.add(obj); db.commit(); db.refresh(obj)

    # Optional: create visa positions (trades) in the same call — used by the
    # 3-step Create Demand wizard (step 3 "Visa positions"). Purely additive:
    # payloads without "positions" behave exactly as before.
    positions = payload.get("positions") or []
    if isinstance(positions, list):
        created_any = False
        for pos in positions:
            if not isinstance(pos, dict) or not str(pos.get("trade") or "").strip():
                continue
            try:
                qty = max(1, int(pos.get("quantity") or 1))
            except (TypeError, ValueError):
                qty = 1
            try:
                sal = float(pos.get("salary") or 0)
            except (TypeError, ValueError):
                sal = 0.0
            db.add(JobCategory(
                demand_id=obj.id,
                trade=str(pos["trade"]).strip(),
                quantity=qty,
                salary=sal,
                salary_currency=str(pos.get("salary_currency") or "SAR"),
                contract_years=2,
            ))
            created_any = True
        if created_any:
            db.commit()

    audit_svc.log_event(
        db, entity_type=AuditEntity.DEMAND.value, entity_id=obj.id,
        action=AuditAction.CREATE.value, actor=user, request=request,
        summary=f"Created Demand File {display_file_number(obj.file_number, _get_prefix(db))} for client #{obj.client_id}",
        after=obj,
    )
    _tslug = getattr(getattr(request.state, "tenant", None), "slug", None) or "root"
    get_cache().delete_pattern(f"demands:{_tslug}:*")
    out = _to_dict(obj)
    out["file_number_display"] = display_file_number(obj.file_number, _get_prefix(db))
    return out


@router.get("/{demand_id}")
def get_demand(demand_id: int, db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:view"))):
    obj = db.query(Demand).options(joinedload(Demand.job_categories), joinedload(Demand.client)).filter(Demand.id == demand_id).first()
    if not obj:
        raise HTTPException(404, "Demand not found")
    out = _to_dict(obj)
    out["file_number_display"] = display_file_number(obj.file_number, _get_prefix(db))
    out["client_name"] = obj.client.company_name if obj.client else ""
    out["status"] = normalize_demand_status(obj.status)
    out["created_by"] = "Dogar Trading"
    out["job_categories"] = [_to_dict(jc) for jc in obj.job_categories]
    return out


@router.get("/{demand_id}/summary")
def demand_summary(demand_id: int, db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:view"))):
    obj = db.query(Demand).options(joinedload(Demand.job_categories)).filter(Demand.id == demand_id).first()
    if not obj:
        raise HTTPException(404, "Demand not found")
    trades = obj.job_categories
    total_slots = sum(jc.quantity for jc in trades)
    assigned = db.query(func.count(CandidateAssignment.id)).filter(
        CandidateAssignment.job_category_id.in_([jc.id for jc in trades] or [0])
    ).scalar() or 0
    return {
        "trades": len(trades),
        "total_slots": total_slots,
        "assigned": assigned,
        "available": max(total_slots - assigned, 0),
        "created_by": "Dogar Trading",
        "created": obj.created_at.date().isoformat() if obj.created_at else None,
        "updated": obj.updated_at.date().isoformat() if obj.updated_at else None,
    }


@router.put("/{demand_id}")
def update_demand(demand_id: int, payload: dict, request: Request, db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:edit"))):
    obj = db.query(Demand).filter(Demand.id == demand_id).first()
    if not obj:
        raise HTTPException(404, "Demand not found")
    before = {c.name: getattr(obj, c.name) for c in obj.__table__.columns}
    allowed = {c.name for c in Demand.__table__.columns} - {"id", "created_at", "updated_at"}
    # Enforce the demand status lifecycle: reject illegal state transitions
    # (e.g. cancelled -> filled) before mutating the record. Same status is a no-op.
    if "status" in payload:
        current_status = normalize_demand_status(obj.status)
        target_status = normalize_demand_status(payload["status"])
        if target_status != current_status:
            try:
                validate_demand_status_change(current_status, target_status)
            except WorkflowValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
    for k, v in payload.items():
        if k in allowed:
            if k == "status":
                v = normalize_demand_status(v)
            elif k in _DEMAND_DATE_COLS:
                v = _coerce_date(v)
            setattr(obj, k, v)
    if "file_number" in payload:
        # Normalize user input to canonical raw integer form
        normalized = _normalize_user_file_number(payload["file_number"], _get_prefix(db))
        if normalized:
            obj.file_number = normalized
            obj.demand_code = normalized
    db.commit(); db.refresh(obj)
    audit_svc.log_event(
        db, entity_type=AuditEntity.DEMAND.value, entity_id=obj.id,
        action=AuditAction.UPDATE.value, actor=user, request=request,
        summary=f"Updated Demand File {display_file_number(obj.file_number, _get_prefix(db))}",
        before={k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in before.items()},
        after=obj,
    )
    _tslug = getattr(getattr(request.state, "tenant", None), "slug", None) or "root"
    get_cache().delete_pattern(f"demands:{_tslug}:*")
    out = _to_dict(obj)
    out["file_number_display"] = display_file_number(obj.file_number, _get_prefix(db))
    return out


@router.delete("/{demand_id}")
def delete_demand(demand_id: int, request: Request, db: Session = Depends(get_tenant_db),
                  user: User = Depends(require_permission("demands:delete"))):
    obj = db.query(Demand).filter(Demand.id == demand_id).first()
    if not obj:
        raise HTTPException(404, "Demand not found")
    audit_svc.log_event(
        db, entity_type=AuditEntity.DEMAND.value, entity_id=obj.id,
        action=AuditAction.DELETE.value, actor=user, request=request,
        summary=f"Deleted Demand File {obj.file_number}",
        before=obj,
    )
    db.delete(obj); db.commit()
    _tslug = getattr(getattr(request.state, "tenant", None), "slug", None) or "root"
    get_cache().delete_pattern(f"demands:{_tslug}:*")
    return {"ok": True}


# ============================================================================
# Trades (JobCategory) within a demand
# ============================================================================
@router.get("/{demand_id}/trades")
def list_trades(demand_id: int, db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:view"))):
    """Return trades with RICH assigned-candidate cards.

    Each candidate card includes: id, full_name, name_arabic, father_name,
    photo, passport_no, profession, phone, status (canonical), status_label,
    status_classes. This is what the demand_detail Trades tab renders.
    """
    rows = db.query(JobCategory).filter(JobCategory.demand_id == demand_id).all()
    _by_jc: dict[int, list] = {jc.id: [] for jc in rows}
    if rows:
        for _a, _c in (db.query(CandidateAssignment, Candidate).join(
            Candidate, Candidate.id == CandidateAssignment.candidate_id
        ).filter(CandidateAssignment.job_category_id.in_(list(_by_jc))).all()):
            _by_jc[_a.job_category_id].append((_a, _c))
    items = []
    for jc in rows:
        assignments = _by_jc.get(jc.id, [])
        cand_list = []
        for (a, c) in assignments:
            canonical = normalize_stage(a.status or c.status)
            cand_list.append({
                "assignment_id": a.id,
                "id": c.id,
                "full_name": c.full_name or "",
                "name_arabic": c.name_arabic or "",
                "father_name": c.father_name or "",
                "photo": c.photo or "",
                "passport_no": c.passport_no or "",
                "cnic": c.cnic or "",
                "profession": c.profession or "",
                "phone": c.phone or "",
                "status": canonical,
                "status_label": stage_label(canonical),
                "status_classes": stage_pill_classes(canonical),
                "assigned_at": a.assigned_at.isoformat() if a.assigned_at else None,
            })
        assigned_cnt = len(cand_list)
        # Show "available" as max(quantity, assigned) - assigned so the bar
        # always makes sense even when legacy migration over-assigned.
        total_slots = max(jc.quantity, assigned_cnt)
        items.append({
            "id": jc.id,
            "trade": jc.trade,
            "quantity": jc.quantity,
            "assigned": assigned_cnt,
            "available": max(total_slots - assigned_cnt, 0),
            "salary": jc.salary,
            "salary_currency": jc.salary_currency,
            "contract_years": jc.contract_years,
            "notes": jc.notes,
            "candidates": cand_list,
        })
    return items


@router.post("/{demand_id}/trades")
def add_trade(demand_id: int, payload: dict, request: Request, db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:edit"))):
    demand = db.query(Demand).filter(Demand.id == demand_id).first()
    if not demand:
        raise HTTPException(404, "Demand not found")
    if not payload.get("trade"):
        raise HTTPException(400, "trade is required")
    jc = JobCategory(
        demand_id=demand_id,
        trade=payload["trade"],
        quantity=int(payload.get("quantity", 1) or 1),
        salary=float(payload.get("salary", 0) or 0),
        salary_currency=payload.get("salary_currency", "SAR"),
        contract_years=int(payload.get("contract_years", 2) or 2),
        notes=payload.get("notes", ""),
        custom_fields=payload.get("custom_fields") or {},
    )
    db.add(jc); db.commit(); db.refresh(jc)
    audit_svc.log_event(
        db, entity_type=AuditEntity.TRADE.value, entity_id=jc.id,
        action=AuditAction.CREATE.value, actor=user, request=request,
        summary=f"Added trade '{jc.trade}' x{jc.quantity} to Demand {demand.file_number}",
        after=jc,
    )
    return _to_dict(jc)


@router.put("/trades/{trade_id}")
def update_trade(trade_id: int, payload: dict, request: Request, db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:edit"))):
    jc = db.query(JobCategory).filter(JobCategory.id == trade_id).first()
    if not jc:
        raise HTTPException(404, "Trade not found")
    before = {c.name: getattr(jc, c.name) for c in jc.__table__.columns}
    for k in ("trade", "quantity", "salary", "salary_currency", "contract_years", "notes", "custom_fields"):
        if k in payload and payload[k] is not None:
            if k in ("quantity", "contract_years"):
                setattr(jc, k, int(payload[k] or 0))
            elif k == "salary":
                setattr(jc, k, float(payload[k] or 0))
            elif k == "custom_fields":
                # Accept dict directly or JSON string
                v = payload[k]
                if isinstance(v, str):
                    import json
                    try:
                        v = json.loads(v)
                    except (ValueError, TypeError):
                        v = {}
                setattr(jc, k, v or {})
            else:
                setattr(jc, k, payload[k])
    db.commit(); db.refresh(jc)
    audit_svc.log_event(
        db, entity_type=AuditEntity.TRADE.value, entity_id=jc.id,
        action=AuditAction.UPDATE.value, actor=user, request=request,
        summary=f"Updated trade '{jc.trade}'",
        before={k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in before.items()},
        after=jc,
    )
    return _to_dict(jc)


@router.delete("/trades/{trade_id}")
def delete_trade(trade_id: int, request: Request, db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:edit"))):
    jc = db.query(JobCategory).filter(JobCategory.id == trade_id).first()
    if not jc:
        raise HTTPException(404, "Trade not found")

    # Audit each existing assignment as unassigned before cascade-delete kicks in
    for a in list(jc.assignments):
        cand = db.query(Candidate).filter(Candidate.id == a.candidate_id).first()
        if cand:
            audit_svc.log_unassign(
                db, candidate=cand, job_category=jc,
                assignment_snapshot={"assignment_id": a.id, "status": a.status, "trade": jc.trade},
                cleared_fields=["assignment_row (via trade deletion)"],
                actor=user, request=request,
            )

    snapshot = _to_dict(jc)
    db.delete(jc); db.commit()
    audit_svc.log_event(
        db, entity_type=AuditEntity.TRADE.value, entity_id=trade_id,
        action=AuditAction.DELETE.value, actor=user, request=request,
        summary=f"Deleted trade '{snapshot.get('trade')}' from demand #{snapshot.get('demand_id')}",
        before=snapshot,
    )
    return {"ok": True}


# ============================================================================
# Candidate assignment workflow
# ============================================================================

def _create_assignment_invoice(db: Session, jc: "JobCategory", cand: "Candidate", amount: float) -> None:
    """Create a ClientStatement INVOICE for an assignment charge.

    Matches the Assign-Wizard "Charge Summary" step: 'An invoice will be
    created for this client and added to their statement.'  The invoice is
    tied to the demand file so it also shows in the demand's Payments tab.
    """
    if not amount or amount <= 0:
        return
    demand = db.query(Demand).filter(Demand.id == jc.demand_id).first()
    if not demand or not demand.client_id:
        return
    db.add(ClientStatement(
        client_id=demand.client_id,
        demand_id=demand.id,
        entry_type="INVOICE",
        reference=f"ASSIGN-{cand.id}",
        description=f"Candidate assignment charge — {cand.full_name} ({jc.trade})",
        debit=amount,
        credit=0,
        entry_date=date.today(),
    ))


@router.post("/trades/{trade_id}/assign")
def assign_candidate(trade_id: int, payload: dict, request: Request,
                     db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("candidates:assign"))):
    jc = db.query(JobCategory).filter(JobCategory.id == trade_id).first()
    if not jc:
        raise HTTPException(404, "Trade not found")
    candidate_id = payload.get("candidate_id")
    if not candidate_id:
        raise HTTPException(400, "candidate_id required")
    cand = db.query(Candidate).filter(Candidate.id == candidate_id).first()
    if not cand:
        raise HTTPException(404, "Candidate not found")
    if db.query(CandidateAssignment).filter(
        CandidateAssignment.candidate_id == candidate_id,
        CandidateAssignment.job_category_id == trade_id,
    ).first():
        raise HTTPException(400, "Candidate already assigned to this trade")

    # Enforce slot quantity — identical to the assign-new check
    assigned_count = db.query(CandidateAssignment).filter(
        CandidateAssignment.job_category_id == trade_id
    ).count()
    if assigned_count >= (jc.quantity or 0):
        raise HTTPException(
            400,
            f"Trade '{jc.trade}' is fully assigned ({assigned_count}/{jc.quantity}) — no slots remaining"
        )

    # Inherit the embassy (Islamabad/Karachi) from the demand this trade
    # belongs to. The embassy drives which visa form is available for the
    # candidate, so it must be stamped on the assignment at creation time
    # (mirrors the demand — the single source of truth for the visa office).
    dem = db.query(Demand).filter(Demand.id == jc.demand_id).first()
    a = CandidateAssignment(
        candidate_id=candidate_id,
        job_category_id=trade_id,
        status=CandidateStage.DOCS_PENDING.value,
        embassy=(dem.embassy if dem else "") or "",
    )
    db.add(a)

    # When you assign a fresh candidate (status=new), bump to docs_pending
    if normalize_stage(cand.status) == CandidateStage.NEW.value:
        old = cand.status
        cand.status = CandidateStage.DOCS_PENDING.value
        db.commit()
        audit_svc.log_stage_change(
            db, candidate=cand, old_stage=normalize_stage(old),
            new_stage=cand.status, actor=user, request=request, reason="assigned to trade",
        )
    else:
        db.commit()

    audit_svc.log_assign(db, candidate=cand, job_category=jc, actor=user, request=request)
    return {"ok": True, "assignment_id": a.id, "candidate_id": cand.id, "trade_id": jc.id}


@router.delete("/assignments/{assignment_id}")
def remove_assignment(
    assignment_id: int, request: Request,
    db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("candidates:assign")),
):
    """Fully unassign a candidate from a trade, clearing every derived ref.

    Cleanup performed:
      1. Capture full assignment snapshot for audit.
      2. Delete the CandidateAssignment row.
      3. If candidate has no remaining assignments and stage is anywhere past
         DOCS_PENDING but before DEPLOYED, reset stage to NEW (back to pool).
      4. Clear derived document-context fields on any GeneratedDocument rows
         that referenced this assignment.
      5. Emit unassign audit log with cleared_fields list.
    """
    a = db.query(CandidateAssignment).filter(CandidateAssignment.id == assignment_id).first()
    if not a:
        raise HTTPException(404, "Assignment not found")

    cand = db.query(Candidate).filter(Candidate.id == a.candidate_id).first()
    jc = db.query(JobCategory).filter(JobCategory.id == a.job_category_id).first()

    # Snapshot BEFORE we mutate anything
    snapshot = {
        "assignment_id": a.id,
        "candidate_id": a.candidate_id,
        "candidate_name": cand.full_name if cand else "",
        "job_category_id": a.job_category_id,
        "trade": jc.trade if jc else "",
        "demand_id": jc.demand_id if jc else None,
        "assignment_status": a.status,
        "candidate_status_before": cand.status if cand else "",
        "assigned_at": a.assigned_at.isoformat() if a.assigned_at else None,
    }

    cleared_fields = ["candidate_assignment_row"]

    # 1. Delete the assignment row
    db.delete(a)
    db.flush()

    # 2. Cascade clean derived state on candidate
    if cand:
        remaining = db.query(CandidateAssignment).filter(
            CandidateAssignment.candidate_id == cand.id
        ).count()
        if remaining == 0:
            old_stage = normalize_stage(cand.status)
            # Reset workflow if still in mid-processing stages
            if old_stage not in (CandidateStage.DEPLOYED.value, CandidateStage.CANCELLED.value, CandidateStage.NEW.value):
                cand.status = CandidateStage.NEW.value
                cleared_fields.append("candidate.status -> new")
                audit_svc.log_stage_change(
                    db, candidate=cand, old_stage=old_stage,
                    new_stage=CandidateStage.NEW.value, actor=user, request=request,
                    reason="unassigned from all trades",
                )

    # 3. Purge stale generated documents for this candidate.
    #    GeneratedDocument logs one row per generated PDF, keyed by `record_id`
    #    (the candidate id for candidate-scoped documents). It intentionally has
    #    NO demand_id / job_category_id / candidate_id columns — the merge context
    #    lives in the rendered file, not in relational links. So the correct
    #    cleanup on unassign is: drop the candidate's generated-document rows and
    #    unlink their files, so any later regeneration rebuilds fresh (non-stale)
    #    context instead of reusing a PDF baked with the now-removed trade/demand.
    if cand:
        doc_rows = (
            db.query(GeneratedDocument)
            .filter(GeneratedDocument.record_id == cand.id)
            .all()
        )
        for d in doc_rows:
            # Best-effort unlink of the on-disk artifact (never fatal).
            fp = (d.file_path or "").strip()
            if fp:
                try:
                    p = Path(fp)
                    if p.is_file():
                        p.unlink()
                except OSError:
                    pass
            db.delete(d)
            cleared_fields.append(f"generated_document#{d.id} purged (record {cand.id})")

    db.commit()

    # 4. Emit unassign audit log
    if cand:
        audit_svc.log_unassign(
            db, candidate=cand, job_category=jc,
            assignment_snapshot=snapshot,
            cleared_fields=cleared_fields,
            actor=user, request=request,
        )

    return {"ok": True, "cleared_fields": cleared_fields, "snapshot": snapshot}


@router.post("/trades/{trade_id}/assign-new")
def assign_new_candidate(
    trade_id: int, payload: dict, request: Request,
    db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("candidates:assign")),
):
    """Create a brand-new candidate AND assign to this trade in one transaction.

    This is the workflow opened by the "Assign" button on the Demand File →
    Trades tab (NOT a candidate picker -- a full data-entry wizard).

    Expected payload structure (5-step wizard):
        {
          "personal_info":  {full_name, name_arabic, mother_name, father_name,
                             father_name_arabic, gender, marital_status, religion,
                             date_of_birth, place_of_birth, place_of_birth_arabic,
                             nationality, address, phone, tehsil, district, province,
                             photo (filename)},
          "identification": {passport_no, passport_issue_date, passport_expiry_date,
                             issuing_authority, issuing_authority_arabic,
                             passport_issue_place, cnic, nadra_token_no},
          "employment":     {permission_no, permission_date, qualification},
          "next_of_kin":    {next_of_kin_name, next_of_kin_nic, next_of_kin_relation},
          "charge_summary": {salary, price, ticket_included, accommodation_allowance,
                             food_allowance, slot_notes}
        }
    """
    jc = db.query(JobCategory).filter(JobCategory.id == trade_id).first()
    if not jc:
        raise HTTPException(404, "Trade not found")

    # Check availability
    assigned = db.query(CandidateAssignment).filter(
        CandidateAssignment.job_category_id == trade_id
    ).count()
    if assigned >= (jc.quantity or 0):
        raise HTTPException(400, f"Trade '{jc.trade}' is fully assigned ({assigned}/{jc.quantity})")

    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid payload")

    p = payload.get("personal_info") or {}
    if not (p.get("full_name") or "").strip():
        raise HTTPException(400, "full_name is required")

    i = payload.get("identification") or {}
    e = payload.get("employment") or {}
    k = payload.get("next_of_kin") or {}
    cs = payload.get("charge_summary") or {}

    # M-3 FIX (audit 2026-07-03): delegate to the shared coerce_date helper
    # so every date format the rest of the codebase accepts (ISO, dd/mm/yyyy,
    # dd-mm-yyyy, mm/dd/yyyy, dd.mm.yyyy, native date/datetime) works here
    # too. Previously only ISO and dd/mm/yyyy were parsed.
    from app.db.types import coerce_date as _date  # noqa: F401

    # 1. Create the candidate
    cand = Candidate(
        # Personal
        full_name=p.get("full_name", "").strip(),
        name_arabic=p.get("name_arabic", "") or "",
        mother_name=p.get("mother_name", "") or "",
        father_name=p.get("father_name", "") or "",
        father_name_arabic=p.get("father_name_arabic", "") or "",
        gender=p.get("gender", "Male") or "Male",
        marital_status=p.get("marital_status", "Single") or "Single",
        religion=p.get("religion", "Islam") or "Islam",
        date_of_birth=_date(p.get("date_of_birth")),
        place_of_birth=p.get("place_of_birth", "") or "",
        place_of_birth_arabic=p.get("place_of_birth_arabic", "") or "",
        nationality=p.get("nationality", "PAKISTANI") or "PAKISTANI",
        address=p.get("address", "") or "",
        phone=p.get("phone", "") or "",
        tehsil=p.get("tehsil", "") or "",
        district=p.get("district", "") or "",
        province=p.get("province", "") or "",
        photo=p.get("photo", "") or "",
        # Identification
        passport_no=i.get("passport_no", "") or "",
        passport_issue_date=_date(i.get("passport_issue_date")),
        passport_expiry_date=_date(i.get("passport_expiry_date")),
        issuing_authority=i.get("issuing_authority", "PAKISTAN") or "PAKISTAN",
        issuing_authority_arabic=i.get("issuing_authority_arabic", "") or "",
        passport_issue_place=i.get("passport_issue_place", "") or "",
        cnic=i.get("cnic", "") or "",
        nadra_token_no=i.get("nadra_token_no", "") or "",
        # Employment
        permission_no=e.get("permission_no", "") or "",
        permission_date=_date(e.get("permission_date")),
        qualification=e.get("qualification", "") or "",
        profession=jc.trade,
        # Charge summary
        salary=float(cs.get("salary") or jc.salary or 0),
        price=float(cs.get("price") or 0),
        ticket_included=cs.get("ticket_included", "No") or "No",
        accommodation_allowance=str(cs.get("accommodation_allowance", "") or ""),
        food_allowance=str(cs.get("food_allowance", "") or ""),
        slot_notes=cs.get("slot_notes", "") or "",
        # Next of Kin
        next_of_kin_name=k.get("next_of_kin_name", "") or "",
        next_of_kin_nic=k.get("next_of_kin_nic", "") or "",
        next_of_kin_relation=k.get("next_of_kin_relation", "") or "",
        # Stage
        status=CandidateStage.DOCS_PENDING.value,
    )
    db.add(cand)
    db.flush()

    # 2. Create the assignment — stamp the embassy (Islamabad/Karachi) from the
    # demand this trade belongs to so the correct visa form is available for the
    # candidate. The embassy is the demand's (single source of truth).
    dem = db.query(Demand).filter(Demand.id == jc.demand_id).first()
    a = CandidateAssignment(
        candidate_id=cand.id,
        job_category_id=trade_id,
        status=CandidateStage.DOCS_PENDING.value,
        embassy=(dem.embassy if dem else "") or "",
    )
    db.add(a)

    # 3. Charge Summary invoice — the wizard's final step promises "An invoice
    # will be created for this client and added to their statement." Create a
    # ClientStatement INVOICE (debit) for the candidate price if > 0.
    _create_assignment_invoice(db, jc, cand, float(cs.get("price") or 0))

    db.commit()
    db.refresh(cand)
    db.refresh(a)

    # 4. Audit
    audit_svc.log_event(
        db, entity_type=AuditEntity.CANDIDATE.value, entity_id=cand.id,
        action=AuditAction.CREATE.value, actor=user, request=request,
        summary=f"Created candidate '{cand.full_name}' via Assign-to-Trade wizard ({jc.trade})",
        after=cand,
    )
    audit_svc.log_assign(db, candidate=cand, job_category=jc, actor=user, request=request)

    return {
        "ok": True,
        "candidate_id": cand.id,
        "assignment_id": a.id,
        "trade_id": jc.id,
        "trade": jc.trade,
    }


@router.put("/assignments/{assignment_id}/status")
def update_assignment_status(
    assignment_id: int, payload: dict, request: Request,
    db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("candidates:assign")),
):
    """Move an assignment to a new canonical stage."""
    a = db.query(CandidateAssignment).filter(CandidateAssignment.id == assignment_id).first()
    if not a:
        raise HTTPException(404, "Assignment not found")
    new_stage = normalize_stage(payload.get("status"))
    old_stage = normalize_stage(a.status)
    a.status = new_stage
    # Mirror on the candidate row so list views agree
    cand = db.query(Candidate).filter(Candidate.id == a.candidate_id).first()
    if cand:
        cand.status = new_stage
    db.commit()
    if cand:
        audit_svc.log_stage_change(
            db, candidate=cand, old_stage=old_stage, new_stage=new_stage,
            actor=user, request=request, reason="assignment status change",
        )
    return {"ok": True, "status": new_stage}


# Legacy alias kept for backward compat
@router.post("/{demand_id}/categories")
def add_job_category_legacy(demand_id: int, payload: dict, request: Request,
                            db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("demands:edit"))):
    return add_trade(demand_id, payload, request, db, user)


# ============================================================================
# Payments (against this Demand File) -- also write to ClientStatement so
# the client's running balance stays in sync.
# ============================================================================
def _next_receipt_no(db: Session) -> str:
    """Auto-incrementing receipt number: RCP-YYYY-NNNN (per-year reset)."""
    year = datetime.now().year
    prefix = f"RCP-{year}-"
    rows = db.query(ClientStatement.receipt_no).filter(
        ClientStatement.receipt_no.like(f"{prefix}%")
    ).all()
    max_n = 0
    for (rn,) in rows:
        try:
            n = int((rn or "").replace(prefix, "").strip())
            if n > max_n:
                max_n = n
        except (ValueError, AttributeError):
            continue
    return f"{prefix}{max_n + 1:04d}"


@router.get("/{demand_id}/payments")
def list_demand_payments(
    demand_id: int,
    db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("receipts:view")),
):
    """Return every PAYMENT against this Demand File with a running balance."""
    demand = db.query(Demand).filter(Demand.id == demand_id).first()
    if not demand:
        raise HTTPException(404, "Demand not found")

    rows = (
        db.query(ClientStatement)
        .filter(ClientStatement.demand_id == demand_id)
        .order_by(ClientStatement.entry_date.asc(), ClientStatement.id.asc())
        .all()
    )

    items = []
    total_debit = 0.0
    total_credit = 0.0
    for r in rows:
        d = float(r.debit or 0)
        c = float(r.credit or 0)
        total_debit += d
        total_credit += c
        items.append({
            "id": r.id,
            "entry_type": r.entry_type,
            "reference": r.reference,
            "description": r.description,
            "debit": d,
            "credit": c,
            "payment_method": r.payment_method or "",
            "receipt_no": r.receipt_no or "",
            "received_by": r.received_by or "",
            "entry_date": r.entry_date.isoformat() if r.entry_date else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })

    return {
        "demand_id": demand_id,
        "file_number": demand.file_number,
        "file_number_display": display_file_number(demand.file_number, _get_prefix(db)),
        "total_debit": total_debit,
        "total_credit": total_credit,
        "balance": total_debit - total_credit,
        "items": items,
    }


@router.post("/{demand_id}/payments")
def create_demand_payment(
    demand_id: int, payload: dict, request: Request,
    db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("receipts:create")),
):
    """Record a payment received against this Demand File.

    Body: {
      entry_type: "PAYMENT" | "INVOICE",
      amount: 50000,
      payment_method: "Cash" | "Bank Transfer" | "Cheque" | "Online",
      reference: optional invoice/cheque no,
      received_by: name of person who received,
      description: free text,
      entry_date: ISO date (default today)
    }
    """
    demand = db.query(Demand).filter(Demand.id == demand_id).first()
    if not demand:
        raise HTTPException(404, "Demand not found")

    entry_type = (payload.get("entry_type") or "PAYMENT").upper()
    if entry_type not in ("PAYMENT", "INVOICE"):
        raise HTTPException(400, "entry_type must be PAYMENT or INVOICE")

    amount = float(payload.get("amount") or 0)
    if amount <= 0:
        raise HTTPException(400, "amount must be > 0")

    # PAYMENT = client paid us => credit. INVOICE = we charged client => debit.
    debit = amount if entry_type == "INVOICE" else 0.0
    credit = amount if entry_type == "PAYMENT" else 0.0

    receipt_no = (payload.get("receipt_no") or "").strip() or _next_receipt_no(db)
    entry_date_str = payload.get("entry_date")
    try:
        entry_date_val = datetime.fromisoformat(entry_date_str).date() if entry_date_str else date.today()
    except (ValueError, TypeError):
        entry_date_val = date.today()

    row = ClientStatement(
        client_id=demand.client_id,
        demand_id=demand_id,
        entry_type=entry_type,
        reference=payload.get("reference", "") or "",
        description=payload.get("description", "") or f"{entry_type} against Demand {demand.file_number}",
        debit=debit,
        credit=credit,
        payment_method=payload.get("payment_method", "") or "",
        receipt_no=receipt_no,
        received_by=payload.get("received_by", "") or (user.full_name if hasattr(user, "full_name") else (user.email or "")),
        entry_date=entry_date_val,
    )
    db.add(row); db.commit(); db.refresh(row)

    audit_svc.log_event(
        db, entity_type=AuditEntity.DEMAND.value, entity_id=demand_id,
        action=AuditAction.UPDATE.value, actor=user, request=request,
        summary=f"Recorded {entry_type} {receipt_no} of {amount:,.2f} against Demand {demand.file_number}",
        after={"receipt_no": receipt_no, "amount": amount, "entry_type": entry_type,
               "payment_method": row.payment_method},
    )
    return {
        "ok": True, "id": row.id, "receipt_no": receipt_no,
        "amount": amount, "entry_type": entry_type,
    }


@router.delete("/{demand_id}/payments/{pid}")
def delete_demand_payment(
    demand_id: int, pid: int, request: Request,
    db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("receipts:create")),
):
    row = db.query(ClientStatement).filter(
        ClientStatement.id == pid, ClientStatement.demand_id == demand_id
    ).first()
    if not row:
        raise HTTPException(404, "Payment not found")
    receipt_no = row.receipt_no
    db.delete(row); db.commit()
    audit_svc.log_event(
        db, entity_type=AuditEntity.DEMAND.value, entity_id=demand_id,
        action=AuditAction.DELETE.value, actor=user, request=request,
        summary=f"Deleted payment {receipt_no} on Demand #{demand_id}",
    )
    return {"ok": True}


# ----------------------------------------------------------------------
# Helper: build the dicts the receipts_renderer module expects
# ----------------------------------------------------------------------
def _company_dict(company, request: Optional[Request] = None) -> dict:
    if not company:
        return {
            "name": "Dogar Trading Corporation",
            "tagline": "Overseas Employment Promoters",
            "address": "",
            "phone": "",
            "email": "",
            "license_no": "",
        }
    return {
        "name": getattr(company, "company_name", None) or "Dogar Trading Corporation",
        "tagline": "Overseas Employment Promoters · Licensed Recruiter",
        "address": getattr(company, "address", "") or "",
        "phone": getattr(company, "phone", "") or "",
        "email": getattr(company, "email", "") or "",
        "license_no": getattr(company, "oep_license_number", "") or "",
        "authorised_signatory": getattr(company, "signing_authority_name", None)
                                or "Ghazanfar Manzoor Dogar",
    }


@router.get("/{demand_id}/payments/{pid}/receipt", response_class=HTMLResponse)
def print_payment_receipt(
    demand_id: int, pid: int, request: Request,
    db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("receipts:print")),
):
    """Official PAYMENT / INVOICE receipt -- logo + watermark + QR code.

    Rendered server-side as a single self-contained HTML document; the
    browser auto-prints on load.
    """
    from app.services.receipts_renderer import render_payment_receipt

    row = db.query(ClientStatement).filter(
        ClientStatement.id == pid, ClientStatement.demand_id == demand_id
    ).first()
    if not row:
        raise HTTPException(404, "Payment not found")
    demand = db.query(Demand).filter(Demand.id == demand_id).first()
    client = db.query(Client).filter(Client.id == row.client_id).first() if row.client_id else None
    company = db.query(CompanySettings).first()

    payment_dict = {
        "id": row.id,
        "receipt_no": row.receipt_no,
        "entry_date": row.entry_date,
        "entry_type": row.entry_type,
        "debit": float(row.debit or 0),
        "credit": float(row.credit or 0),
        "payment_method": row.payment_method,
        "reference": row.reference,
        "description": row.description,
        "received_by": row.received_by,
        "currency": "PKR",
    }
    demand_dict = None
    if demand:
        demand_dict = {
            "id": demand.id,
            "file_number": display_file_number(demand.file_number, _get_prefix(db)),
        }
    client_dict = {"company_name": client.company_name} if client else None

    # Build absolute verify URL using the current host
    base = str(request.base_url).rstrip("/")
    verify_url = f"{base}/demands/{demand_id}/payments/{pid}/receipt"

    html = render_payment_receipt(
        payment_dict,
        demand=demand_dict,
        client=client_dict,
        company=_company_dict(company),
        verify_url=verify_url,
        auto_print=request.query_params.get("auto", "1") != "0",
        nonce=getattr(getattr(request, "state", None), "csp_nonce", "") or "",
    )
    return HTMLResponse(html)


# ============================================================================
# Demand File Receipt -- official document with logo + watermark + QR
# ============================================================================
@router.get("/{demand_id}/file-receipt", response_class=HTMLResponse)
def print_demand_file_receipt(
    demand_id: int, request: Request,
    db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("receipts:print")),
):
    """Print-ready Demand File receipt -- issued when a new demand file is
    opened.  Carries the company logo, an angled DOGAR TRADING watermark,
    sponsor + visa + recruitment-categories block, and a verification QR.
    """
    from app.services.receipts_renderer import render_demand_file_receipt

    demand = db.query(Demand).filter(Demand.id == demand_id).first()
    if not demand:
        raise HTTPException(404, "Demand not found")
    client = db.query(Client).filter(Client.id == demand.client_id).first() if demand.client_id else None
    company = db.query(CompanySettings).first()

    trades_rows = db.query(JobCategory).filter(
        JobCategory.demand_id == demand_id
    ).all()
    trades_list = [{
        "trade": t.trade,
        "quantity": t.quantity,
        "salary": float(t.salary or 0),
        "salary_currency": t.salary_currency or "SAR",
        "contract_years": t.contract_years or 2,
    } for t in trades_rows]

    demand_dict = {
        "id": demand.id,
        "file_number": display_file_number(demand.file_number, _get_prefix(db)),
        "receiving_date": demand.receiving_date,
        "created_at": demand.created_at,
        "reference": demand.reference,
        "permission_no": demand.permission_no,
        "permission_date": demand.permission_date,
        "sponsor_name": demand.sponsor_name,
        "sponsor_address": demand.sponsor_address,
        "country": demand.country,
        "embassy": demand.embassy,
        "visa_number": demand.visa_number,
        "status": demand.status,
    }
    client_dict = {"company_name": client.company_name} if client else None

    base = str(request.base_url).rstrip("/")
    verify_url = f"{base}/demands/{demand_id}"

    html = render_demand_file_receipt(
        demand_dict,
        client=client_dict,
        company=_company_dict(company),
        trades=trades_list,
        verify_url=verify_url,
        auto_print=request.query_params.get("auto", "1") != "0",
        nonce=getattr(getattr(request, "state", None), "csp_nonce", "") or "",
    )
    return HTMLResponse(html)


# ============================================================================
# Visa Receipt
# ============================================================================
@router.get("/{demand_id}/visa-receipt")
def print_visa_receipt(
    demand_id: int,
    request: Request,
    db: Session = Depends(get_tenant_db), user: User = Depends(require_permission("receipts:print")),
):
    """Print-ready visa-process receipt for ALL candidates in a demand."""
    demand = db.query(Demand).filter(Demand.id == demand_id).first()
    if not demand:
        raise HTTPException(404, "Demand not found")
    client = db.query(Client).filter(Client.id == demand.client_id).first()
    company = db.query(CompanySettings).first()
    company_name = (company.company_name if company else "Dogar Trading Corporation") or "Dogar Trading Corporation"
    company_addr = (company.address if company else "") or ""
    company_phone = (company.phone if company else "") or ""
    company_email = (company.email if company else "") or ""
    license_no = (company.oep_license_number if company else "") or ""
    rows = db.query(
        Candidate.full_name, Candidate.passport_no, Candidate.cnic,
        Candidate.visa_stamp_date,
        JobCategory.trade
    ).join(
        CandidateAssignment, CandidateAssignment.candidate_id == Candidate.id
    ).join(
        JobCategory, JobCategory.id == CandidateAssignment.job_category_id
    ).filter(JobCategory.demand_id == demand_id).all()
    cand_rows = ""
    for idx, r in enumerate(rows, 1):
        cand_rows += f"""<tr>
            <td>{idx}</td><td>{r[0] or '--'}</td>
            <td>{r[1] or '--'}</td><td>{r[2] or '--'}</td>
            <td>{r[4] or '--'}</td>
            <td>{r[3].strftime('%d %b %Y') if r[3] else '--'}</td>
        </tr>"""
    # CSP nonce so <style> passes strict style-src-elem.
    _nonce = getattr(getattr(request, "state", None), "csp_nonce", None)
    nonce_attr = f' nonce="{_nonce}"' if _nonce else ""
    html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Visa Receipt {demand.file_number or ''}</title>
<style{nonce_attr}>
  @media print {{ .no-print {{ display:none }} body {{ margin:0 }} @page {{ size: A4; margin: 14mm }} }}
  body {{ font-family: 'Segoe UI', Arial, sans-serif; color:#1f2937; max-width: 900px; margin: 18px auto; padding:0 18px; }}
  .header {{ border-bottom: 3px double #1e40af; padding-bottom: 12px; margin-bottom: 18px; text-align:center }}
  .header h1 {{ margin: 4px 0; color:#1e40af; font-size: 22px; letter-spacing:.5px }}
  .header .meta {{ font-size: 12px; color:#475569 }}
  .title-row {{ display:flex; align-items:center; justify-content:space-between; margin: 14px 0 18px }}
  .title-row h2 {{ margin:0; font-size:18px; color:#0f172a }}
  table.kv {{ width:100%; border-collapse:collapse; margin: 10px 0 18px; font-size:13.5px }}
  table.kv td {{ padding: 7px 10px; border-bottom: 1px solid #e2e8f0; vertical-align:top }}
  table.kv td:first-child {{ width: 30%; color:#64748b; font-weight:600 }}
  table.cand {{ width:100%; border-collapse:collapse; font-size:12px; margin: 10px 0 }}
  table.cand th {{ background:#f1f5f9; color:#475569; font-weight:700; padding:6px 8px; border:1px solid #cbd5e1; text-align:left }}
  table.cand td {{ padding:5px 8px; border:1px solid #e2e8f0 }}
  .footer {{ margin-top: 28px; padding-top: 8px; border-top: 1px solid #cbd5e1; font-size:11px; color:#64748b; text-align:center }}
  .printbtn {{ background:#1e40af; color:white; border:0; padding:9px 18px; border-radius:6px; cursor:pointer; font-weight:600; font-size:13px }}
</style></head>
<body>
  <div class="no-print" style="text-align:right;margin-bottom:8px">
    <button class="printbtn" onclick="window.print()">🖨 Print Visa Receipt</button>
    <button class="printbtn" style="background:#64748b;margin-left:6px" onclick="window.close()">✕ Close</button>
  </div>
  <div class="header">
    <h1>{company_name}</h1>
    <div class="meta">{company_addr}</div>
    <div class="meta">{('Tel: ' + company_phone) if company_phone else ''} {('· ' + company_email) if company_email else ''}</div>
    <div class="meta">{('OEP License No: ' + license_no) if license_no else ''}</div>
  </div>
  <div class="title-row"><h2>VISA PROCESS RECEIPT</h2></div>
  <table class="kv">
    <tr><td>Demand File No.</td><td><strong>{display_file_number(demand.file_number, _get_prefix(db)) if demand else '--'}</strong></td></tr>
    <tr><td>Client / Company</td><td>{(client.company_name if client else '--')}</td></tr>
    <tr><td>Country</td><td>{demand.country or '--'}</td></tr>
    <tr><td>Embassy</td><td>{demand.embassy or '--'}</td></tr>
    <tr><td>Total Candidates</td><td><strong>{len(rows)}</strong></td></tr>
  </table>
  <table class="cand">
    <tr><th>#</th><th>Name</th><th>Passport</th><th>CNIC</th><th>Trade</th><th>Visa Stamp Date</th></tr>
    {cand_rows or '<tr><td colspan="6" style="text-align:center;color:#94a3b8">No candidates assigned</td></tr>'}
  </table>
  <div class="footer">This is a computer-generated visa receipt. {company_name} · OEP Licensed Recruiter</div>
</body></html>
"""
    return HTMLResponse(html)


def _amount_in_words(amount: float) -> str:
    """Convert a number to English words (Pakistani lakh/crore style)."""
    n = int(round(amount))
    if n == 0:
        return "Rupees Zero Only"
    ones = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
            "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
            "Seventeen", "Eighteen", "Nineteen"]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]
    def two(num):
        if num < 20: return ones[num]
        return tens[num // 10] + (" " + ones[num % 10] if num % 10 else "")
    def three(num):
        if num >= 100:
            return ones[num // 100] + " Hundred" + ((" " + two(num % 100)) if num % 100 else "")
        return two(num)
    parts = []
    crore = n // 10000000; n %= 10000000
    lakh  = n // 100000;   n %= 100000
    thou  = n // 1000;     n %= 1000
    rest  = n
    if crore: parts.append(three(crore) + " Crore")
    if lakh:  parts.append(three(lakh)  + " Lakh")
    if thou:  parts.append(three(thou)  + " Thousand")
    if rest:  parts.append(three(rest))
    paisa = int(round((amount - int(amount)) * 100))
    out = "Rupees " + " ".join(parts)
    if paisa:
        out += " and " + two(paisa) + " Paisa"
    out += " Only"
    return out
