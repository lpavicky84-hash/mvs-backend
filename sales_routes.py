"""
MVS Sales Intelligence — Admin API (inside the existing Admin portal/auth boundary).

All endpoints are Admin-only (get_admin) and live under /api/admin/sales/*. One canonical
aggregation service feeds every KPI/chart/table so numbers can never disagree. Money is
integer paise end-to-end; responses expose both *_minor (paise) and rupees.
"""
import io
import re
import json
from datetime import datetime, date, timedelta

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Body, Query, Request
from fastapi.responses import Response
from sqlalchemy import func, and_, or_
from sqlalchemy.orm import Session

from database import get_db
from security import get_admin
import sales_import as SI
from sales_models import (SalesImport, SalesTransaction, SalesBatchMapping,
                          SalesAlert, SalesAdjustment)

# Sales is a separate router. It does not inherit admin_routes' section guard.
_SALES_SECTIONS = {
    "overview": "sales_overview", "growth": "sales_overview", "month-compare": "sales_overview",
    "batches": "sales_batches", "daily": "sales_daily", "transactions": "sales_txns",
    "low-price": "sales_txns", "imports": "sales_imports", "mappings": "sales_imports",
    "alerts": "sales_alerts",
}
_SALES_EXPORTS = {name: _SALES_SECTIONS[name] for name in ("overview", "daily", "batches", "transactions")}


def _sales_access(request: Request, admin=Depends(get_admin)):
    # Use the matched route template, not the raw URL or a client-provided scope.
    allowed = getattr(admin, "allowed_sections", None)
    route = request.scope["route"].path.split("/sales/")[-1].split("/")[0]
    if route == "export":
        section = _SALES_EXPORTS.get(request.query_params.get("kind", "overview"))
        if not section:
            raise HTTPException(400, "Unknown sales export")
    else:
        section = _SALES_SECTIONS.get(route)
    if allowed is None:
        return
    permitted = _SALES_EXPORTS.values() if route == "years" else (section,)
    if not isinstance(allowed, (list, tuple, set)) or not any(s and s in allowed for s in permitted):
        raise HTTPException(403, "You do not have access to this sales section.")


router = APIRouter(prefix="/api/admin/sales", tags=["Sales Intelligence"],
                   dependencies=[Depends(_sales_access)])

MAX_UPLOAD_BYTES = 25 * 1024 * 1024   # 25 MB

# "paid" rows that count toward source-reported paid amount
_COUNTED_STATUSES = ("valid", "low_amount", "review")


# ---------------------------------------------------------------- helpers
def _rupees(minor):
    try:
        return round((minor or 0) / 100.0, 2)
    except Exception:
        return 0.0


def _norm_label(s):
    return (s or "").strip().lower()


def _actor(admin):
    try:
        return (getattr(admin, "name", None) or getattr(admin, "user_id", None) or "admin")
    except Exception:
        return "admin"


def _batch_name_map(db):
    """internal_batch_id -> Batch.name (best effort)."""
    try:
        from models import Batch
        return {b.id: b.name for b in db.query(Batch.id, Batch.name).all()}
    except Exception:
        return {}


def _resolve_mapping(db, item_id, label):
    """Return a CONFIRMED internal_batch_id for this source line, else None (Unmapped).
    Prefer item-id mapping, then exact normalized-label mapping. Only confirmed mappings
    drive the transaction's internal_batch_id (no silent auto-merge)."""
    nlabel = _norm_label(label)
    q = db.query(SalesBatchMapping).filter(SalesBatchMapping.active == True)  # noqa: E712
    if item_id:
        m = q.filter(SalesBatchMapping.source_item_id == item_id,
                     SalesBatchMapping.mapping_status == "confirmed").first()
        if m and m.internal_batch_id:
            return m.internal_batch_id
    m = q.filter(SalesBatchMapping.normalized_source_label == nlabel,
                 SalesBatchMapping.mapping_status == "confirmed").first()
    if m and m.internal_batch_id:
        return m.internal_batch_id
    return None


def _ensure_mapping_rows(db, pairs, actor):
    """Make sure a SalesBatchMapping row exists for each (item_id,label). Auto-suggest an
    internal batch by item_id==Batch.code or exact normalized name, but leave it as 'auto'
    (unconfirmed) / 'unmapped' — admin confirms. Never auto-merges into aggregates."""
    try:
        from models import Batch
        batches = db.query(Batch.id, Batch.code, Batch.name).all()
    except Exception:
        batches = []
    by_code = {(b.code or "").strip(): b.id for b in batches if b.code}
    by_name = {_norm_label(b.name): b.id for b in batches}
    for (iid, label) in pairs:
        nlabel = _norm_label(label)
        existing = db.query(SalesBatchMapping).filter(
            SalesBatchMapping.normalized_source_label == nlabel,
            or_(SalesBatchMapping.source_item_id == (iid or None),
                SalesBatchMapping.source_item_id == None)).first()  # noqa: E711
        if existing:
            continue
        guess = (by_code.get((iid or "").strip()) or by_name.get(nlabel))
        db.add(SalesBatchMapping(
            source_item_id=(iid or None), normalized_source_label=nlabel,
            source_item_label=label,
            internal_batch_id=None,                      # not applied until confirmed
            active=True,
            mapping_status=("auto" if guess else "unmapped"),
            created_by=actor, updated_by=actor,
        ))


def _raise_alert(db, alert_type, severity, title, dedupe_key, period="",
                 batch_id=None, txn_id=None, details=None):
    if db.query(SalesAlert).filter(SalesAlert.dedupe_key == dedupe_key,
                                   SalesAlert.status == "open").first():
        return
    db.add(SalesAlert(alert_type=alert_type, severity=severity, title=title,
                      dedupe_key=dedupe_key, period=period, related_batch_id=batch_id,
                      related_txn_id=txn_id,
                      details_json=(json.dumps(details) if details else None)))


# ---------------------------------------------------------------- import
def _commit_import(db, raw, filename, actor, dry_run=False):
    """Parse -> validate -> (preview or idempotent commit). Returns a result dict."""
    if raw is None or len(raw) == 0:
        raise HTTPException(400, "Empty file")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, "File too large")
    checksum = SI.sha256_hex(raw)
    parsed = SI.parse_file(raw)
    if parsed["missing_required"]:
        return {"ok": False, "stage": "columns",
                "encoding": parsed["encoding"], "delimiter": parsed["delimiter"],
                "missing_required": parsed["missing_required"],
                "message": "Missing required columns: " + ", ".join(parsed["missing_required"])}

    rows = parsed["rows"]
    validated = [SI.validate_row(r) for r in rows]   # [(status, note, parsed), ...]
    summary = SI.summarize(validated)

    # existing line keys already in DB (idempotency)
    keys = [SI.line_key(p["invoice"], p["item_id"], p["item"])
            for (_s, _n, p) in validated if p["invoice"]]
    existing = set()
    if keys:
        for (k,) in db.query(SalesTransaction.source_line_key).filter(
                SalesTransaction.source_line_key.in_(list(set(keys)))).all():
            existing.add(k)

    exact_dup_file = db.query(SalesImport).filter(
        SalesImport.file_checksum == checksum, SalesImport.status == "committed").first()

    preview = {
        "ok": True, "stage": "preview", "checksum": checksum,
        "encoding": parsed["encoding"], "delimiter": parsed["delimiter"],
        "headers": parsed["headers"],
        "already_imported_file": bool(exact_dup_file),
        "counts": {
            "total": summary["total_rows"],
            "valid": summary["valid_rows"],
            "low_amount": summary["low_amount_rows"],
            "review": summary["review_rows"],
            "rejected": summary["rejected_rows"],
            "unique_invoices": summary["unique_invoices"],
            "duplicates_already_imported": sum(1 for k in keys if k in existing),
            "new_rows": sum(1 for k in keys if k not in existing),
        },
        "sum_paid_minor": summary["sum_paid_minor"],
        "sum_paid": _rupees(summary["sum_paid_minor"]),
        "currencies": summary["currencies"],
        "period_start": summary["period_start"],
        "period_end": summary["period_end"],
        "sample_rows": [
            {"row": p["row_number"], "invoice": p["invoice"], "item": p["item"],
             "item_id": p["item_id"], "currency": p["currency"],
             "paid": _rupees(p["paid_minor"]), "purchase_at": (p["purchase_at"].isoformat() if p["purchase_at"] else ""),
             "status": st, "note": note}
            for (st, note, p) in validated[:20]
        ],
        "rejected_sample": [
            {"row": p["row_number"], "invoice": p["invoice"], "note": note}
            for (st, note, p) in validated if st == "rejected"
        ][:50],
    }
    if dry_run:
        return preview

    # ---- COMMIT (transactional) ----
    imp = SalesImport(
        original_filename=filename, file_checksum=checksum,
        encoding=parsed["encoding"], delimiter=parsed["delimiter"],
        uploaded_by=actor, currency=(summary["currencies"][0] if summary["currencies"] else ""),
        total_rows=summary["total_rows"], status="pending",
        period_start=SI.parse_dt(summary["period_start"]) if summary["period_start"] else None,
        period_end=SI.parse_dt(summary["period_end"]) if summary["period_end"] else None,
    )
    db.add(imp); db.flush()

    inserted = 0; dup = 0; rejected = 0; warned = 0; low = 0
    seen_in_file = set()
    # SPEED: preload all CONFIRMED mappings ONCE (in-memory resolve) — no per-row DB query.
    # Earlier 2000+ rows x 2 queries each caused the request to time out (502).
    conf_by_id = {}; conf_by_label = {}
    for m in db.query(SalesBatchMapping).filter(
            SalesBatchMapping.active == True,  # noqa: E712
            SalesBatchMapping.mapping_status == "confirmed").all():
        if m.internal_batch_id:
            if m.source_item_id:
                conf_by_id[m.source_item_id] = m.internal_batch_id
            conf_by_label[m.normalized_source_label] = m.internal_batch_id

    def _resolve_fast(iid, label):
        if iid and iid in conf_by_id:
            return conf_by_id[iid]
        return conf_by_label.get(_norm_label(label))

    distinct_pairs = {}
    now = datetime.utcnow()
    bulk = []
    for (st, note, p) in validated:
        if st == "rejected":
            rejected += 1
            continue
        k = SI.line_key(p["invoice"], p["item_id"], p["item"])
        if k in existing or k in seen_in_file:
            dup += 1
            continue
        seen_in_file.add(k)
        distinct_pairs[(p["item_id"], p["item"])] = True
        if st == "low_amount":
            low += 1
        if st in ("low_amount", "review"):
            warned += 1
        bulk.append({
            "source_system": "purchase_export", "source_invoice_no": p["invoice"],
            "source_line_key": k, "source_item_id": p["item_id"], "source_item_label": p["item"],
            "internal_batch_id": _resolve_fast(p["item_id"], p["item"]), "currency": p["currency"],
            "paid_amount_minor": p["paid_minor"], "purchase_at": p["purchase_at"],
            "start_at": p["start_at"], "expires_at": p["expires_at"], "refund_status": p["refund_status"],
            "buyer_name": p["name"], "buyer_phone": p["phone"], "buyer_email": p["email"],
            "buyer_state": p["state"], "buyer_district": p["district"],
            "import_id": imp.id, "source_row_number": p["row_number"],
            "validation_status": st, "validation_note": note, "created_at": now,
        })
        inserted += 1

    if bulk:
        db.bulk_insert_mappings(SalesTransaction, bulk)   # one fast batched INSERT

    _ensure_mapping_rows(db, list(distinct_pairs.keys()), actor)

    imp.imported_rows = inserted
    imp.duplicate_rows = dup
    imp.rejected_rows = rejected
    imp.warning_rows = warned
    imp.status = "committed"
    imp.summary_json = json.dumps({
        "sum_paid_minor": summary["sum_paid_minor"], "unique_invoices": summary["unique_invoices"],
        "period_start": summary["period_start"], "period_end": summary["period_end"],
        "currencies": summary["currencies"], "low_amount": low,
    })

    # alerts: only low paid-amount rows (genuinely needs a human look).
    # NOTE: we intentionally do NOT raise per-label "unmapped" alerts anymore — mapping is
    # optional (sales are fully counted either way), so those were just noise. Unmapped labels
    # are still visible as a soft "(unmapped)" tag on batch rows for anyone who wants to link them.
    if low:
        _raise_alert(db, "low_amount", "warning",
                     "%d low paid-amount row(s) need review" % low,
                     "low_amount:import:%d" % imp.id, period="import %d" % imp.id,
                     details={"count": low})

    db.commit()
    return {"ok": True, "stage": "committed", "import_id": imp.id,
            "inserted": inserted, "duplicates": dup, "rejected": rejected,
            "warnings": warned, "checksum": checksum,
            "message": "Imported %d new row(s). %d duplicate(s) skipped, %d rejected." % (inserted, dup, rejected)}


@router.post("/imports/preview")
async def sales_import_preview(file: UploadFile = File(...), db: Session = Depends(get_db), admin=Depends(get_admin)):
    raw = await file.read()
    return _commit_import(db, raw, file.filename or "upload", _actor(admin), dry_run=True)


@router.post("/imports/commit")
async def sales_import_commit(file: UploadFile = File(...), db: Session = Depends(get_db), admin=Depends(get_admin)):
    raw = await file.read()
    return _commit_import(db, raw, file.filename or "upload", _actor(admin), dry_run=False)


@router.get("/imports")
def sales_imports_list(db: Session = Depends(get_db), _=Depends(get_admin)):
    rows = db.query(SalesImport).order_by(SalesImport.uploaded_at.desc()).limit(200).all()
    out = []
    for r in rows:
        out.append({
            "id": r.id, "filename": r.original_filename, "uploaded_by": r.uploaded_by,
            "uploaded_at": (r.uploaded_at.strftime("%d %b %Y, %I:%M %p") if r.uploaded_at else ""),
            "encoding": r.encoding, "delimiter": ("tab" if r.delimiter == "\t" else r.delimiter),
            "period_start": (r.period_start.strftime("%d %b %Y") if r.period_start else ""),
            "period_end": (r.period_end.strftime("%d %b %Y") if r.period_end else ""),
            "total_rows": r.total_rows, "imported_rows": r.imported_rows,
            "duplicate_rows": r.duplicate_rows, "rejected_rows": r.rejected_rows,
            "warning_rows": r.warning_rows, "status": r.status, "checksum": (r.file_checksum or "")[:12],
        })
    latest = rows[0] if rows else None
    stale_days = None
    if latest and latest.uploaded_at:
        stale_days = (datetime.utcnow() - latest.uploaded_at).days
    return {"imports": out, "latest_upload": (latest.uploaded_at.strftime("%d %b %Y, %I:%M %p") if latest and latest.uploaded_at else None),
            "stale_days": stale_days}


# ---------------------------------------------------------------- aggregation (canonical)
def _date_bounds(start_s, end_s):
    """Inclusive local date range -> (start_dt, end_dt_exclusive)."""
    try:
        s = datetime.strptime(start_s, "%Y-%m-%d") if start_s else None
    except Exception:
        s = None
    try:
        e = datetime.strptime(end_s, "%Y-%m-%d") if end_s else None
    except Exception:
        e = None
    end_excl = (e + timedelta(days=1)) if e else None
    return s, end_excl


def _base_q(db, start_s, end_s, currency=None):
    q = db.query(SalesTransaction).filter(
        SalesTransaction.validation_status.in_(_COUNTED_STATUSES))
    s, end_excl = _date_bounds(start_s, end_s)
    if s is not None:
        q = q.filter(SalesTransaction.purchase_at >= s)
    if end_excl is not None:
        q = q.filter(SalesTransaction.purchase_at < end_excl)
    if currency:
        q = q.filter(SalesTransaction.currency == currency)
    return q


def _aggregate(db, start_s, end_s, currency=None):
    """One source of truth: totals, daily series, by-batch. Uses SQL GROUP BY (DB does the heavy
    lifting) so it stays fast even at 1 lakh+ rows — never pulls every row into Python."""
    from sqlalchemy import distinct as _distinct
    nm = _batch_name_map(db)
    base = _base_q(db, start_s, end_s, currency)
    SM = SalesTransaction
    # totals (1 query)
    tot = base.with_entities(func.coalesce(func.sum(SM.paid_amount_minor), 0),
                             func.count(SM.id),
                             func.count(_distinct(SM.source_invoice_no))).first()
    total_minor = int(tot[0] or 0); orders = int(tot[1] or 0); invoices = int(tot[2] or 0)
    # daily (1 query, grouped by date)
    dcol = func.date(SM.purchase_at)
    dq = base.with_entities(dcol.label("d"), func.count(SM.id),
                            func.coalesce(func.sum(SM.paid_amount_minor), 0)).group_by("d").order_by("d").all()
    daily_list = [{"date": str(r[0]), "orders": int(r[1]), "minor": int(r[2]), "paid": _rupees(int(r[2]))}
                  for r in dq if r[0]]
    # by batch (1 query, grouped) — merge mapped/unmapped in Python over the few groups
    bq = base.with_entities(SM.internal_batch_id, SM.source_item_label, func.count(SM.id),
                            func.coalesce(func.sum(SM.paid_amount_minor), 0)
                            ).group_by(SM.internal_batch_id, SM.source_item_label).all()
    by_batch = {}
    for (ibid, label, cnt, minor) in bq:
        if ibid:
            key = "b:%d" % ibid; name = nm.get(ibid, label or "Batch"); mapped = True
        else:
            key = "l:%s" % _norm_label(label); name = label or "Unmapped"; mapped = False
        bb = by_batch.setdefault(key, {"key": key, "name": name, "orders": 0, "minor": 0, "mapped": mapped})
        bb["orders"] += int(cnt); bb["minor"] += int(minor)
    batch_list = sorted(by_batch.values(), key=lambda x: x["minor"], reverse=True)
    for b in batch_list:
        b["paid"] = _rupees(b["minor"])
        b["share"] = (round(b["minor"] * 100.0 / total_minor, 1) if total_minor else 0.0)
    return {
        "total_minor": total_minor, "total_paid": _rupees(total_minor),
        "orders": orders, "unique_invoices": invoices,
        "avg_minor": (int(total_minor / orders) if orders else 0),
        "avg_paid": (_rupees(int(total_minor / orders)) if orders else 0.0),
        "batches_with_sales": len(batch_list),
        "daily": daily_list, "batches": batch_list,
        "top_batch": (batch_list[0] if batch_list else None),
    }


def _shift_month(d, n=-1):
    """Same day-of-month, n months away; short-month pe day clamp (31 Mar -> 28/29 Feb)."""
    import calendar
    m0 = (d.month - 1) + n
    y = d.year + (m0 // 12)
    m = (m0 % 12) + 1
    last = calendar.monthrange(y, m)[1]
    return d.replace(year=y, month=m, day=min(d.day, last))


def _prev_range(start_s, end_s, months=1):
    """Comparison baseline, `months` back (1/3/6/9/12...).
    - Up to ~1 month span: SAME day-of-month range `months` months earlier (month-over-month).
      e.g. 01 Dec–13 Dec, months=1 -> 01 Nov–13 Nov; months=3 -> 01 Sep–13 Sep.
    - Longer span (quarter etc.): equal-length window shifted `months` blocks before (overlap na ho)."""
    try:
        s = datetime.strptime(start_s, "%Y-%m-%d").date()
        e = datetime.strptime(end_s, "%Y-%m-%d").date()
    except Exception:
        return None, None
    try:
        months = int(months)
    except Exception:
        months = 1
    if months < 1:
        months = 1
    span = (e - s).days
    if span <= 31:
        ps = _shift_month(s, -months)
        pe = _shift_month(e, -months)
    else:
        pe = s - timedelta(days=1)
        ps = pe - timedelta(days=span)
        if months > 1:
            extra = (span + 1) * (months - 1)
            ps -= timedelta(days=extra)
            pe -= timedelta(days=extra)
    return ps.isoformat(), pe.isoformat()


def _shift_year(s, n=-1):
    """Same calendar date, n years away (Feb 29 -> Feb 28). For year-over-year."""
    try:
        d = datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None
    try:
        return d.replace(year=d.year + n).isoformat()
    except ValueError:
        return d.replace(year=d.year + n, day=28).isoformat()


@router.get("/growth")
def sales_growth(start: str = Query(""), end: str = Query(""), currency: str = Query("INR"),
                 db: Session = Depends(get_db), _=Depends(get_admin)):
    """Year-over-year: this period vs the SAME dates one year earlier, with per-batch deltas.
    Powers the Growth button — 'aaj vs pichle saal aaj'. Never fabricates: if last year has no
    data, has_data=false and growth stays null."""
    cur = _aggregate(db, start, end, currency or None)
    ls, le = _shift_year(start), _shift_year(end)
    ly = _aggregate(db, ls, le, currency or None) if (ls and le) else None
    cur_b = {b["key"]: b for b in cur["batches"]}
    ly_b = {b["key"]: b for b in (ly["batches"] if ly else [])}
    batches = []
    for k in (set(cur_b) | set(ly_b)):
        c = cur_b.get(k); l = ly_b.get(k)
        cm = int(c["minor"]) if c else 0
        lm = int(l["minor"]) if l else 0
        delta = cm - lm
        batches.append({
            "key": k, "name": (c or l)["name"], "mapped": (c or l).get("mapped", False),
            "paid": _rupees(cm), "minor": cm, "orders": (c["orders"] if c else 0),
            "ly_paid": _rupees(lm), "ly_minor": lm, "ly_orders": (l["orders"] if l else 0),
            "delta_paid": _rupees(delta), "delta_minor": delta,
            "growth_pct": (round(delta * 100.0 / lm, 1) if lm > 0 else None),
            "is_new": (lm == 0 and cm > 0), "is_lost": (cm == 0 and lm > 0),
        })
    batches.sort(key=lambda x: x["minor"], reverse=True)
    cm = cur["total_minor"]; lm = (ly["total_minor"] if ly else 0)
    delta = cm - lm
    return {
        "current": {"range": {"start": start, "end": end}, "total_paid": cur["total_paid"],
                    "total_minor": cm, "orders": cur["orders"],
                    "batches_with_sales": cur["batches_with_sales"]},
        "last_year": {"range": {"start": ls, "end": le}, "total_paid": (ly["total_paid"] if ly else 0.0),
                      "total_minor": lm, "orders": (ly["orders"] if ly else 0),
                      "has_data": bool(ly and (lm > 0 or ly["orders"] > 0))},
        "delta_paid": _rupees(delta), "delta_minor": delta,
        "growth_pct": (round(delta * 100.0 / lm, 1) if lm > 0 else None),
        "batches": batches,
    }


@router.get("/overview")
def sales_overview(start: str = Query(""), end: str = Query(""), currency: str = Query("INR"),
                   compare: str = Query("prev"), months: int = Query(1),
                   db: Session = Depends(get_db), _=Depends(get_admin)):
    cur = _aggregate(db, start, end, currency or None)
    comp = None; comp_status = "none"
    if compare == "prev":
        ps, pe = _prev_range(start, end, months)
        if ps:
            prev = _aggregate(db, ps, pe, currency or None)
            has = prev["orders"] > 0
            comp = {"range": {"start": ps, "end": pe},
                    "total_paid": prev["total_paid"], "total_minor": prev["total_minor"],
                    "orders": prev["orders"],
                    "delta_minor": cur["total_minor"] - prev["total_minor"],
                    "delta_paid": _rupees(cur["total_minor"] - prev["total_minor"]),
                    "growth_pct": (round((cur["total_minor"] - prev["total_minor"]) * 100.0 / prev["total_minor"], 1)
                                   if prev["total_minor"] > 0 else None)}
            comp_status = "ok" if has else "no_baseline"
    # insights (deterministic, explainable)
    insights = []
    tb = cur["top_batch"]
    if tb:
        insights.append({"type": "leading_batch", "severity": "info",
                         "text": "%s generated %s from %d orders in the selected period." % (tb["name"], _fmt_inr(tb["minor"]), tb["orders"])})
    if cur["orders"] == 0:
        insights.append({"type": "no_data", "severity": "info", "text": "No sales records in the selected period."})
    if comp_status == "no_baseline":
        insights.append({"type": "no_baseline", "severity": "info",
                         "text": "No historical baseline for the comparison period. Upload earlier data to enable comparisons."})
    low_n = _base_q(db, start, end, currency or None).filter(SalesTransaction.validation_status.in_(("low_amount", "review"))).count()
    if low_n:
        insights.append({"type": "low_amount", "severity": "warning",
                         "text": "%d imported rows flagged for review in this period (below 100 or negative)." % low_n})
    # Unmapped labels are intentionally NOT surfaced as an insight — mapping is optional and the
    # sales are fully counted regardless. (Shown only as a soft "(unmapped)" tag on batch rows.)
    # where does the user's data actually sit? (helps when selected period is empty)
    rng = db.query(func.min(SalesTransaction.purchase_at), func.max(SalesTransaction.purchase_at)).filter(
        SalesTransaction.validation_status.in_(_COUNTED_STATUSES)).first()
    data_min, data_max = (rng[0], rng[1]) if rng else (None, None)
    return {"generated_at": datetime.utcnow().isoformat(),
            "range": {"start": start, "end": end}, "currency": currency,
            "has_any_data": bool(data_min),
            "data_range": {"start": (data_min.date().isoformat() if data_min else None),
                           "end": (data_max.date().isoformat() if data_max else None)},
            "kpis": {"total_paid": cur["total_paid"], "total_minor": cur["total_minor"],
                     "orders": cur["orders"], "unique_invoices": cur["unique_invoices"],
                     "avg_paid": cur["avg_paid"], "batches_with_sales": cur["batches_with_sales"],
                     "top_batch": tb},
            "daily": cur["daily"], "batches": cur["batches"],
            "comparison": comp, "comparison_status": comp_status,
            "has_comparison_data": (comp_status == "ok"),
            "insights": insights}


@router.get("/month-compare")
def sales_month_compare(start: str = Query(""), end: str = Query(""), months: int = Query(3),
                        currency: str = Query("INR"), db: Session = Depends(get_db), _=Depends(get_admin)):
    """Month-by-month: current window + previous N months ka SAME day-of-month window — har mahine
    ka apna revenue/orders/top-batch (total-vs-total nahi). months=3 -> Dec1-14, Nov1-14, Oct1-14,
    Sep1-14 (current + 3 previous)."""
    try:
        s = datetime.strptime(start, "%Y-%m-%d").date()
        e = datetime.strptime(end, "%Y-%m-%d").date()
    except Exception:
        return {"months": []}
    try:
        months = int(months)
    except Exception:
        months = 3
    months = max(1, min(12, months))
    out = []
    for i in range(months + 1):   # 0 = current, 1..months = previous
        ws = _shift_month(s, -i)
        we = _shift_month(e, -i)
        agg = _aggregate(db, ws.isoformat(), we.isoformat(), currency or None)
        tb = agg.get("top_batch")
        out.append({"offset": i,
                    "label": ws.strftime("%b %Y"),
                    "start": ws.isoformat(), "end": we.isoformat(),
                    "total_paid": agg["total_paid"], "total_minor": agg["total_minor"],
                    "orders": agg["orders"],
                    "top_batch": ({"name": tb["name"], "paid": _rupees(tb["minor"]), "orders": tb["orders"]} if tb else None)})
    return {"months": out, "window_days": (e - s).days + 1, "currency": currency}


# ---------------------------------------------------------------- CSV export
def _csv_cell(v):
    """Formula-injection safe CSV cell: neutralise leading =,+,-,@ (and tab/CR) with a quote,
    then CSV-quote if it holds a separator."""
    s = "" if v is None else str(v)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        s = "'" + s
    if any(c in s for c in [",", '"', "\n", "\r"]):
        s = '"' + s.replace('"', '""') + '"'
    return s


def _csv(rows):
    return "\r\n".join(",".join(_csv_cell(c) for c in r) for r in rows) + "\r\n"


@router.get("/export")
def sales_export(kind: str = Query("overview"), start: str = Query(""), end: str = Query(""),
                 currency: str = Query("INR"), db: Session = Depends(get_db), admin=Depends(get_admin)):
    """CSV export of the current view, honouring the active date filter. Formula-injection safe.
    No student PII is included. Admin-only (same boundary as every other sales endpoint)."""
    gen = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    period = (start or "all") + " to " + (end or "now")
    agg = _aggregate(db, start, end, currency or None)
    head = [["MVS Sales Intelligence — " + kind], ["Generated", gen], ["Period", period],
            ["Note", "Paid Amount = source-reported amount; refund status not supplied in source."], []]
    rows = list(head)
    if kind == "batches":
        rows.append(["Rank", "Batch", "Mapped", "Paid Orders", "Paid Amount (INR)", "Share %"])
        for i, b in enumerate(agg["batches"], 1):
            rows.append([i, b["name"], ("yes" if b["mapped"] else "no"), b["orders"], b["paid"], b["share"]])
    elif kind == "daily":
        rows.append(["Date", "Paid Orders", "Paid Amount (INR)"])
        for d in agg["daily"]:
            rows.append([d["date"], d["orders"], d["paid"]])
    elif kind == "transactions":
        rows.append(["Date", "Invoice/Order", "Batch", "Amount (INR)", "Status"])
        q = _base_q(db, start, end, currency or None).order_by(SalesTransaction.purchase_at.desc()).limit(50000)
        for t in q.all():
            rows.append([(t.purchase_at.date().isoformat() if t.purchase_at else ""),
                         t.source_invoice_no or "", t.source_item_label or "",
                         _rupees(t.paid_amount_minor), t.validation_status])
    else:  # overview summary
        rows.append(["Metric", "Value"])
        rows += [["Paid Amount (INR)", agg["total_paid"]], ["Paid Orders", agg["orders"]],
                 ["Unique Invoices", agg["unique_invoices"]], ["Avg Paid (INR)", agg["avg_paid"]],
                 ["Batches with Sales", agg["batches_with_sales"]]]
    fn = "mvs_sales_%s_%s.csv" % (kind, datetime.utcnow().strftime("%Y%m%d_%H%M"))
    return Response(content=_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % fn})


def _fmt_inr(minor):
    r = _rupees(minor)
    try:
        return "₹" + format(int(round(r)), ",d")
    except Exception:
        return "₹%s" % r


@router.get("/daily")
def sales_daily(start: str = Query(""), end: str = Query(""), currency: str = Query("INR"),
                db: Session = Depends(get_db), _=Depends(get_admin)):
    nm = _batch_name_map(db)
    rows = _base_q(db, start, end, currency or None).all()
    days = {}
    for t in rows:
        d = t.purchase_at.date().isoformat() if t.purchase_at else "unknown"
        dd = days.setdefault(d, {"date": d, "orders": 0, "minor": 0, "invoices": set(), "batches": {}, "unmapped": 0})
        dd["orders"] += 1; dd["minor"] += (t.paid_amount_minor or 0)
        if t.source_invoice_no:
            dd["invoices"].add(t.source_invoice_no)
        bname = nm.get(t.internal_batch_id, t.source_item_label or "Unmapped") if t.internal_batch_id else (t.source_item_label or "Unmapped")
        dd["batches"][bname] = dd["batches"].get(bname, 0) + (t.paid_amount_minor or 0)
        if not t.internal_batch_id:
            dd["unmapped"] += 1
    out = []
    for d in sorted(days.values(), key=lambda x: x["date"]):
        lead = max(d["batches"].items(), key=lambda kv: kv[1]) if d["batches"] else (None, 0)
        out.append({"date": d["date"], "paid": _rupees(d["minor"]), "minor": d["minor"],
                    "orders": d["orders"], "unique_invoices": len(d["invoices"]),
                    "leading_batch": lead[0], "leading_batch_paid": _rupees(lead[1]),
                    "batch_count": len(d["batches"]), "unmapped_rows": d["unmapped"]})
    return {"days": out, "range": {"start": start, "end": end}, "currency": currency}


@router.get("/batches")
def sales_batches(start: str = Query(""), end: str = Query(""), currency: str = Query("INR"),
                  db: Session = Depends(get_db), _=Depends(get_admin)):
    cur = _aggregate(db, start, end, currency or None)
    ps, pe = _prev_range(start, end)
    prev = _aggregate(db, ps, pe, currency or None) if ps else {"batches": []}
    prev_map = {b["key"]: b for b in prev.get("batches", [])}
    rows = []
    for b in cur["batches"]:
        pm = prev_map.get(b["key"])
        prev_minor = pm["minor"] if pm else 0
        rows.append({**b, "avg_paid": _rupees(int(b["minor"] / b["orders"]) if b["orders"] else 0),
                     "prev_paid": _rupees(prev_minor),
                     "delta_paid": _rupees(b["minor"] - prev_minor),
                     "growth_pct": (round((b["minor"] - prev_minor) * 100.0 / prev_minor, 1) if prev_minor > 0 else None),
                     "trend": ("up" if b["minor"] > prev_minor else ("down" if b["minor"] < prev_minor else "flat")) if pm else "insufficient"})
    return {"batches": rows, "total_paid": cur["total_paid"], "range": {"start": start, "end": end}, "currency": currency,
            "prev_range": {"start": ps, "end": pe} if ps and pe else None}


@router.get("/years")
def sales_years(db: Session = Depends(get_db), _=Depends(get_admin)):
    """Distinct calendar years that actually have sales — powers the year dropdown.
    Dialect-agnostic: derive the span from min/max purchase_at (one query) rather than
    DB-specific date functions, so it works on both SQLite (tests) and Postgres (prod)."""
    rng = db.query(func.min(SalesTransaction.purchase_at),
                   func.max(SalesTransaction.purchase_at)).filter(
        SalesTransaction.validation_status.in_(_COUNTED_STATUSES)).first()
    lo, hi = (rng[0], rng[1]) if rng else (None, None)
    years = []
    if lo and hi:
        years = list(range(hi.year, lo.year - 1, -1))   # newest first
    return {"years": years,
            "data_range": {"start": (lo.date().isoformat() if lo else None),
                           "end": (hi.date().isoformat() if hi else None)}}


def _txn_scope(query, batch_key="", q=""):
    tx = SalesTransaction
    if batch_key:
        if re.fullmatch(r"b:[1-9][0-9]{0,17}", batch_key):
            query = query.filter(tx.internal_batch_id == int(batch_key[2:]))
        elif batch_key.startswith("l:"):
            # The same source label may also belong to a mapped batch.
            query = query.filter(tx.internal_batch_id.is_(None),
                                 func.lower(func.trim(func.coalesce(tx.source_item_label, ""))) == _norm_label(batch_key[2:]))
        else:
            raise HTTPException(422, "Unknown batch filter")
    if q.strip():
        needle = q.strip()
        query = query.filter(or_(tx.source_invoice_no.contains(needle, autoescape=True),
                                 tx.source_item_label.contains(needle, autoescape=True),
                                 tx.source_item_id.contains(needle, autoescape=True)))
    return query


def _low_price_rows(db, start, end, currency, batch_key, q, ceiling_minor):
    # Amount is per paid line. The importer's review threshold is a separate rule.
    if currency != "INR":
        raise HTTPException(422, "Choose INR for the low-price report")
    try:
        lo = date.fromisoformat(start) if start else None
        hi = date.fromisoformat(end) if end else None
        if (lo and start != lo.isoformat()) or (hi and end != hi.isoformat()) or hi == date.max or (lo and hi and lo > hi):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Choose a valid date range")
    tx = SalesTransaction
    query = _base_q(db, start, end, currency).filter(
        tx.paid_amount_minor > 0, tx.paid_amount_minor <= ceiling_minor,
        tx.purchase_at.isnot(None),
        func.lower(func.trim(func.coalesce(tx.refund_status, ""))).notin_(
            ("refunded", "full refund", "fully refunded", "refund successful", "refund completed",
             "yes", "true", "1", "reversed", "cancelled", "canceled", "chargeback")))
    return _txn_scope(query, batch_key, q)


def _buyer_contact(phone, email):
    # Purchase exports have no stable student ID. Never manufacture one from an
    # invoice or name. Normalize Indian local/country-code variants and use
    # an email only for a missing or unusable number.
    raw = re.sub(r"\.0+$", "", (phone or "").strip().lstrip("'"))
    digits = re.sub(r"[^0-9]", "", raw) if re.fullmatch(r"[+0-9() .-]+", raw) else ""
    for prefix in ("0091", "91", "0"):
        if len(digits) == len(prefix) + 10 and digits.startswith(prefix):
            digits = digits[len(prefix):]
            break
    if not 10 <= len(digits) <= 15 or len(set(digits)) == 1:
        digits = ""
    addr = (email or "").strip().casefold()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr):
        addr = ""
    return digits, addr


@router.get("/low-price")
def sales_low_price(start: str = "", end: str = "", currency: str = "INR",
                    batch_key: str = "", q: str = "", ceiling_minor: int = Query(2000, ge=1, le=100000000),
                    db: Session = Depends(get_db), _=Depends(get_admin)):
    """Read-only whole-period report. No contact information leaves the server."""
    tx = SalesTransaction
    base = _low_price_rows(db, start, end, currency, batch_key, q, ceiling_minor)
    # Stream only the narrow, qualifying projection, not buyer details or all sales.
    # Resolve email-only records to a single known matching phone if possible.
    contacts, email_only = {}, {}
    groups = {}

    def record(day, paise, phone, email):
        for period in ("total", day[:7], day):
            group = groups.setdefault(period, {"orders": 0, "minor": 0, "missing": 0, "keys": set()})
            group["orders"] += 1
            group["minor"] += paise
            if phone:
                group["keys"].add(phone)
            elif email:
                lookup = email_only.setdefault(period, {})
                lookup[email] = lookup.get(email, 0) + 1
            else:
                group["missing"] += 1

    for when, paise, raw_phone, raw_mail in base.with_entities(
            tx.purchase_at, tx.paid_amount_minor, tx.buyer_phone, tx.buyer_email).yield_per(1000):
        phone, mail = _buyer_contact(raw_phone, raw_mail)
        if phone and mail and contacts.setdefault(mail, phone) != phone:
            contacts[mail] = None  # Shared email cannot identify one of several phones.
        record(when.date().isoformat(), int(paise), phone, mail)

    def result(period):
        group = groups.get(period, {"orders": 0, "minor": 0, "missing": 0, "keys": set()})
        keys = group.pop("keys")
        for email, count in email_only.get(period, {}).items():
            key = contacts.get(email, email)
            if key:
                keys.add(key)
            else:
                group["missing"] += count
        return dict(group, students=len(keys), period=period)

    # Batch picker must still work when the currently selected batch has no matches.
    names = _batch_name_map(db)
    batches = {}
    for bid, label in _base_q(db, start, end, currency).with_entities(
            tx.internal_batch_id, tx.source_item_label).distinct():
        key = "b:%d" % bid if bid else "l:" + _norm_label(label)
        batches[key] = names.get(bid) or label or "Unmapped"
    periods = sorted(groups.keys(), reverse=True)
    return {"ceiling_minor": ceiling_minor, "total": result("total"),
            "daily": [result(d) for d in periods if len(d) == 10],
            "monthly": [result(m) for m in periods if len(m) == 7],
            "batches": [{"key": k, "name": v} for k, v in sorted(batches.items(), key=lambda p: p[1].casefold())]}


@router.get("/transactions")
def sales_transactions(start: str = Query(""), end: str = Query(""), q: str = Query(""),
                       batch_key: str = Query(""), status: str = Query(""), currency: str = Query(""),
                       page: int = Query(1), size: int = Query(50),
                       ceiling_minor: int = Query(0, ge=0, le=100000000),
                       db: Session = Depends(get_db), _=Depends(get_admin)):
    if ceiling_minor:
        qy = _low_price_rows(db, start, end, currency, batch_key, q, ceiling_minor)
    else:
        qy = _txn_scope(db.query(SalesTransaction), batch_key, q)
        s, end_excl = _date_bounds(start, end)
        if s is not None:
            qy = qy.filter(SalesTransaction.purchase_at >= s)
        if end_excl is not None:
            qy = qy.filter(SalesTransaction.purchase_at < end_excl)
        if currency:
            qy = qy.filter(SalesTransaction.currency == currency)
    if status:
        qy = qy.filter(SalesTransaction.validation_status == status)
    total = qy.count()
    page = max(1, int(page or 1)); size = min(200, max(10, int(size or 50)))
    page = min(page, max(1, (total + size - 1) // size))
    rows = qy.order_by(SalesTransaction.purchase_at.desc(), SalesTransaction.id.desc()).offset((page - 1) * size).limit(size).all()
    nm = _batch_name_map(db)

    def _mask_phone(p):
        p = (p or "").strip()
        return (p[:2] + "****" + p[-2:]) if len(p) >= 6 else ("****" if p else "")

    out = [{
        "id": t.id, "invoice": t.source_invoice_no, "item_label": t.source_item_label,
        "item_id": t.source_item_id,
        "batch": (nm.get(t.internal_batch_id) if t.internal_batch_id else (t.source_item_label or "Unmapped")),
        "mapped": bool(t.internal_batch_id),
        "paid": _rupees(t.paid_amount_minor), "currency": t.currency,
        "purchase_at": (t.purchase_at.strftime("%d %b %Y, %I:%M %p") if t.purchase_at else ""),
        "refund_status": t.refund_status or "Not supplied",
        "validation_status": t.validation_status,
        "buyer_name_masked": ((t.buyer_name[:1] + "***") if t.buyer_name else ""),
        "buyer_phone_masked": _mask_phone(t.buyer_phone),
    } for t in rows]
    return {"transactions": out, "ceiling_minor": ceiling_minor, "total": total, "page": page, "size": size,
            "pages": ((total + size - 1) // size)}


@router.get("/transactions/{tid}")
def sales_transaction_detail(tid: int, db: Session = Depends(get_db), _=Depends(get_admin)):
    """Full detail incl. PII — Admin-only (permission-controlled drawer)."""
    t = db.query(SalesTransaction).filter(SalesTransaction.id == tid).first()
    if not t:
        raise HTTPException(404, "Not found")
    nm = _batch_name_map(db)
    return {
        "id": t.id, "invoice": t.source_invoice_no, "line_key": t.source_line_key,
        "item_label": t.source_item_label, "item_id": t.source_item_id,
        "batch": (nm.get(t.internal_batch_id) if t.internal_batch_id else None),
        "mapped": bool(t.internal_batch_id), "paid": _rupees(t.paid_amount_minor),
        "currency": t.currency,
        "purchase_at": (t.purchase_at.strftime("%d %b %Y, %I:%M %p") if t.purchase_at else ""),
        "start_at": (t.start_at.strftime("%d %b %Y, %I:%M %p") if t.start_at else ""),
        "expires_at": (t.expires_at.strftime("%d %b %Y") if t.expires_at else ""),
        "refund_status": t.refund_status or "Not supplied",
        "validation_status": t.validation_status, "validation_note": t.validation_note,
        "import_id": t.import_id, "source_row_number": t.source_row_number,
        "buyer": {"name": t.buyer_name, "phone": t.buyer_phone, "email": t.buyer_email,
                  "state": t.buyer_state, "district": t.buyer_district},
    }


# ---------------------------------------------------------------- mappings
@router.get("/mappings")
def sales_mappings(db: Session = Depends(get_db), _=Depends(get_admin)):
    nm = _batch_name_map(db)
    rows = db.query(SalesBatchMapping).order_by(SalesBatchMapping.mapping_status, SalesBatchMapping.normalized_source_label).all()
    try:
        from models import Batch
        batches = [{"id": b.id, "name": b.name, "code": b.code} for b in db.query(Batch.id, Batch.name, Batch.code).all()]
    except Exception:
        batches = []
    return {"mappings": [{
        "id": m.id, "source_item_id": m.source_item_id, "label": m.source_item_label,
        "internal_batch_id": m.internal_batch_id,
        "internal_batch_name": (nm.get(m.internal_batch_id) if m.internal_batch_id else None),
        "status": m.mapping_status, "active": m.active,
    } for m in rows], "batches": batches}


@router.post("/mappings/{mid}")
def sales_mapping_update(mid: int, payload: dict = Body(...), db: Session = Depends(get_db), admin=Depends(get_admin)):
    m = db.query(SalesBatchMapping).filter(SalesBatchMapping.id == mid).first()
    if not m:
        raise HTTPException(404, "Mapping not found")
    if "internal_batch_id" in payload:
        bid = payload.get("internal_batch_id")
        m.internal_batch_id = (int(bid) if bid else None)
        m.mapping_status = "confirmed" if m.internal_batch_id else "unmapped"
    if "active" in payload:
        m.active = bool(payload.get("active"))
    m.updated_by = _actor(admin)
    db.commit()
    # re-apply confirmed mapping to existing transactions of this label (facts unchanged — only grouping)
    applied = 0
    if m.mapping_status == "confirmed" and m.internal_batch_id:
        txns = db.query(SalesTransaction).filter(
            func.lower(SalesTransaction.source_item_label) == m.normalized_source_label).all()
        for t in txns:
            if t.internal_batch_id != m.internal_batch_id:
                t.internal_batch_id = m.internal_batch_id
                applied += 1
        db.commit()
    return {"ok": True, "status": m.mapping_status, "reapplied": applied}


# ---------------------------------------------------------------- alerts
@router.get("/alerts")
def sales_alerts(status: str = Query("open"), db: Session = Depends(get_db), _=Depends(get_admin)):
    qy = db.query(SalesAlert)
    if status:
        qy = qy.filter(SalesAlert.status == status)
    # "unmapped" alerts are just noise (mapping is optional, sales still count) — hide them,
    # which also clears the backlog of old unmapped alerts from earlier imports.
    qy = qy.filter(SalesAlert.alert_type != "unmapped")
    rows = qy.order_by(SalesAlert.created_at.desc()).limit(200).all()
    return {"alerts": [{
        "id": a.id, "type": a.alert_type, "severity": a.severity, "title": a.title,
        "period": a.period, "status": a.status,
        "created_at": (a.created_at.strftime("%d %b %Y, %I:%M %p") if a.created_at else ""),
        "details": (json.loads(a.details_json) if a.details_json else None),
    } for a in rows]}


@router.post("/alerts/{aid}/acknowledge")
def sales_alert_ack(aid: int, db: Session = Depends(get_db), admin=Depends(get_admin)):
    a = db.query(SalesAlert).filter(SalesAlert.id == aid).first()
    if not a:
        raise HTTPException(404, "Not found")
    a.status = "acknowledged"; a.acknowledged_by = _actor(admin); a.acknowledged_at = datetime.utcnow()
    db.commit()
    return {"ok": True}
