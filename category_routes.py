"""
Category management + feature configuration API.

Admin endpoints  (require admin role): manage categories and their features.
Teacher endpoint (require teacher role): list the categories assigned to me
(used by the header workspace switcher).

internal_key is generated once on create and NEVER editable from these routes.
Renaming display_name never touches internal_key, so all foreign keys stay valid.
"""
from fastapi import (APIRouter, Depends, HTTPException, Body, UploadFile,
                     File, Form, Request)
from fastapi.responses import Response
from sqlalchemy.orm import Session

from database import get_db
from security import get_admin, get_teacher
from category_models import (Category, CategoryFeature, FEATURE_CATALOG,
                             DU_SOL_DEFAULT_FEATURES)
import category_service as CS

def _hsafe(_n):
    """HTTP header (latin-1) safe filename — curly quotes/dashes ascii, baaki non-latin-1 drop."""
    _n=(_n or "file")
    for a,b in (("\u2019","'"),("\u2018","'"),("\u201c",'"'),("\u201d",'"'),("\u2013","-"),("\u2014","-")):
        _n=_n.replace(a,b)
    return _n.encode("latin-1","ignore").decode("latin-1") or "file"



def admin_guard(request: Request, current_user=Depends(get_admin)):
    """Section-aware admin gate for category endpoints. Full admins (allowed_sections
    is None) pass. Restricted sub-admins must have the section that the request path
    maps to — reusing admin_routes' ADMIN_SECTION_MAP so the new 'categories' and
    'matcheck' sections are enforced at the API layer, not just hidden in the UI.
    Imported lazily to avoid any import-order coupling."""
    try:
        from admin_routes import (ADMIN_SECTION_MAP, ADMIN_SECTION_ALIASES,
                                  admin_allowed_sections)
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="Section permissions unavailable.") from exc
    allowed = admin_allowed_sections(current_user)
    path = request.url.path
    if allowed is not None and path.startswith("/api/admin/"):
        parts = path.split("/")
        first = parts[3] if len(parts) > 3 else ""
        if first == "r2-cors":
            raise HTTPException(status_code=403, detail="Full admin access required.")
        sec = "matcheck" if first == "r2-health" else ADMIN_SECTION_MAP.get(first)
        if sec is not None:
            acceptable = ADMIN_SECTION_ALIASES.get(sec, {sec})
            if allowed.isdisjoint(acceptable):
                raise HTTPException(status_code=403,
                                    detail="You do not have access to this section.")
    return current_user

router = APIRouter(tags=["Categories"])


# ===========================================================================
# ADMIN — categories
# ===========================================================================
@router.get("/api/admin/categories")
def admin_list_categories(db: Session = Depends(get_db), _=Depends(admin_guard)):
    cats = CS.all_categories(db, include_inactive=True)
    from sqlalchemy import func
    from category_models import TeacherCategory, CategorySubject

    # One grouped count per relation for the entire list, irrespective of size.
    rows = [CS.category_dict(db, c, with_counts=False) for c in cats]
    if rows:
        for model, field, criteria in (
            (TeacherCategory, "teacher_count", ()),
            (CategorySubject, "subject_count", (CategorySubject.status == "active",)),
            (CategoryFeature, "feature_count", (CategoryFeature.enabled.is_(True),)),
        ):
            counts = dict(db.query(model.category_id, func.count(model.id))
                          .filter(*criteria).group_by(model.category_id).all())
            for row in rows:
                row[field] = counts.get(row["id"], 0)
    return {"categories": rows,
            "features": [{"key": k, "label": lbl} for k, lbl in FEATURE_CATALOG]}


def _checked_category_fields(payload):
    fields = dict(payload)
    for key, size in (("display_name", 120), ("short_name", 40), ("icon", 40), ("description", 300)):
        if key in fields:
            value = str(fields[key] or "").strip()
            if len(value) > size or (key == "display_name" and not value):
                raise HTTPException(status_code=422, detail="Invalid " + key.replace("_", " ") + ".")
            fields[key] = value
    if fields.get("display_order") is not None:
        try:
            order = int(str(fields["display_order"]).strip())
            if not -2147483648 <= order <= 2147483647:
                raise ValueError
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Order must be a whole number.")
        fields["display_order"] = order
    return fields


@router.post("/api/admin/categories")
def admin_create_category(payload: dict = Body(...),
                          db: Session = Depends(get_db), _=Depends(admin_guard)):
    name = str((payload or {}).get("display_name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Display name is required.")
    payload = _checked_category_fields(payload)
    base = CS.slugify_key(str(payload.get("internal_key") or "").strip() or name)[:40]
    key, n = base, 1
    while db.query(Category.id).filter(Category.internal_key == key).first():
        n += 1
        suffix = "_" + str(n)
        key = base[:40 - len(suffix)] + suffix
    order = payload.get("display_order")
    if order is None:
        order = (db.query(Category).count() or 0) + 1
    cat = Category(
        internal_key=key, display_name=name,
        short_name=payload.get("short_name") or name[:40],
        description=str(payload.get("description") or "").strip() or None,
        icon=str(payload.get("icon") or "").strip() or None,
        display_order=int(order), status="active")
    db.add(cat)
    db.flush()
    # seed feature rows; new categories start with a sensible professional default
    default_on = set(payload.get("features") or []) or set(DU_SOL_DEFAULT_FEATURES)
    for key_, _lbl in FEATURE_CATALOG:
        db.add(CategoryFeature(category_id=cat.id, feature_key=key_,
                               enabled=(key_ in default_on)))
    db.commit()
    return {"ok": True, "category": CS.category_dict(db, cat, with_features=True)}


@router.patch("/api/admin/categories/{cid}")
def admin_edit_category(cid: int, payload: dict = Body(...),
                        db: Session = Depends(get_db), _=Depends(admin_guard)):
    cat = db.query(Category).filter(Category.id == cid).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    payload = _checked_category_fields(payload)
    # internal_key is immutable — silently ignored if sent
    if "display_name" in payload and str(payload["display_name"]).strip():
        cat.display_name = str(payload["display_name"]).strip()
    if "short_name" in payload:
        cat.short_name = str(payload["short_name"]).strip() or None
    if "description" in payload:
        cat.description = str(payload["description"]).strip() or None
    if "icon" in payload:
        cat.icon = str(payload["icon"]).strip() or None
    if "display_order" in payload and payload["display_order"] is not None:
        cat.display_order = int(payload["display_order"])
    if "status" in payload and str(payload["status"]) in ("active", "inactive"):
        cat.status = str(payload["status"])
    db.commit()
    return {"ok": True, "category": CS.category_dict(db, cat)}


@router.post("/api/admin/categories/{cid}/status")
def admin_toggle_category(cid: int, payload: dict = Body(...),
                          db: Session = Depends(get_db), _=Depends(admin_guard)):
    cat = db.query(Category).filter(Category.id == cid).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    st = str((payload or {}).get("status") or "").strip()
    if st not in ("active", "inactive"):
        raise HTTPException(status_code=422, detail="Select active or inactive.")
    cat.status = st
    db.commit()
    return {"ok": True, "status": cat.status}


# ===========================================================================
# ADMIN — feature configuration
# ===========================================================================
@router.get("/api/admin/categories/{cid}/features")
def admin_get_features(cid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    cat = db.query(Category).filter(Category.id == cid).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    CS.ensure_feature_rows(db, cat.id)
    db.commit()
    return {"category": CS.category_dict(db, cat, with_counts=False, with_features=True)}


@router.put("/api/admin/categories/{cid}/features")
def admin_set_features(cid: int, payload: dict = Body(...),
                       db: Session = Depends(get_db), _=Depends(admin_guard)):
    cat = db.query(Category).filter(Category.id == cid).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    mapping = payload.get("features")
    if not isinstance(mapping, dict):
        raise HTTPException(status_code=400,
                            detail="Send { features: { feature_key: true/false } }.")
    CS.set_features(db, cat.id, mapping)
    db.commit()
    return {"ok": True,
            "category": CS.category_dict(db, cat, with_counts=False, with_features=True)}


# ===========================================================================
# ADMIN — assign categories + subjects to a teacher (Phase 6)
# ===========================================================================
@router.get("/api/admin/teachers/{tid}/category-access")
def admin_teacher_category_access(tid: int, db: Session = Depends(get_db),
                                  _=Depends(admin_guard)):
    from models import TeacherProfile
    from category_models import (CategorySubject, TeacherCategory,
                                 TeacherCategorySubject)
    tp = db.query(TeacherProfile).filter(TeacherProfile.id == tid).first()
    if not tp:
        raise HTTPException(status_code=404, detail="Teacher not found.")
    assigned_cats = {tc.category_id for tc in db.query(TeacherCategory)
                     .filter(TeacherCategory.teacher_id == tid).all()}
    assigned_subs = {x.category_subject_id for x in db.query(TeacherCategorySubject)
                     .filter(TeacherCategorySubject.teacher_id == tid).all()}
    out = []
    for c in CS.all_categories(db, include_inactive=False):
        subs = db.query(CategorySubject).filter(
            CategorySubject.category_id == c.id,
            CategorySubject.status == "active"
        ).order_by(CategorySubject.display_order, CategorySubject.name).all()
        out.append({
            "id": c.id, "internal_key": c.internal_key,
            "display_name": c.display_name,
            "assigned": c.id in assigned_cats,
            "subjects": [{"id": s.id, "name": s.name, "code": s.code or "",
                          "assigned": s.id in assigned_subs} for s in subs],
        })
    return {"teacher_id": tid, "categories": out}


@router.put("/api/admin/teachers/{tid}/category-access")
def admin_set_teacher_category_access(tid: int, payload: dict = Body(...),
                                      db: Session = Depends(get_db),
                                      _=Depends(admin_guard)):
    from models import TeacherProfile
    from category_models import (CategorySubject, TeacherCategory,
                                 TeacherCategorySubject)
    tp = db.query(TeacherProfile).filter(TeacherProfile.id == tid).first()
    if not tp:
        raise HTTPException(status_code=404, detail="Teacher not found.")
    access = (payload or {}).get("access") or []
    want_cats, want_subs = set(), set()
    for a in access:
        try:
            cid = int(a.get("category_id"))
        except Exception:
            continue
        want_cats.add(cid)
        for sid in (a.get("subject_ids") or []):
            try:
                want_subs.add((cid, int(sid)))
            except Exception:
                pass
    # sync category assignments
    existing_tc = {tc.category_id: tc for tc in db.query(TeacherCategory)
                   .filter(TeacherCategory.teacher_id == tid).all()}
    for cid in want_cats:
        if cid in existing_tc:
            existing_tc[cid].status = "active"
        else:
            db.add(TeacherCategory(teacher_id=tid, category_id=cid, status="active"))
    for cid, tc in existing_tc.items():
        if cid not in want_cats:
            db.delete(tc)
    # sync subject assignments
    existing_tcs = {(x.category_id, x.category_subject_id): x
                    for x in db.query(TeacherCategorySubject)
                    .filter(TeacherCategorySubject.teacher_id == tid).all()}
    for (cid, sid) in want_subs:
        if cid in want_cats and (cid, sid) not in existing_tcs:
            db.add(TeacherCategorySubject(teacher_id=tid, category_id=cid,
                                          category_subject_id=sid))
    for key, x in existing_tcs.items():
        if key[0] not in want_cats or key not in want_subs:
            db.delete(x)
    # Keep the legacy NIOS subject field in sync with the NIOS category assignment so
    # NIOS-only surfaces (video tasks, notify-students, class students) reflect it.
    # NIOS removed -> clear legacy subjects; NIOS kept -> mirror the selected NIOS
    # category-subject names. Non-NIOS categories never touch the legacy field.
    try:
        nios = db.query(Category).filter(Category.internal_key == "nios").first()
        if nios:
            if nios.id in want_cats:
                nios_sub_ids = [s for (c, s) in want_subs if c == nios.id]
                cs_rows = db.query(CategorySubject).filter(
                    CategorySubject.id.in_(nios_sub_ids)).all() if nios_sub_ids else []
                tp.subjects = [cs.name for cs in cs_rows]
                # subject_classes ko bhi sync karo (class-paired) taaki stale
                # "Political Science 12" jaisa data assign-form me na dikhe.
                tp.subject_classes = [{"subject": cs.name,
                                       "class": str(cs.class_level or "").strip()}
                                      for cs in cs_rows if cs.name]
            else:
                # NIOS hata diya -> legacy NIOS fields poori tarah clear
                tp.subjects = []
                tp.subject_classes = []
    except Exception:
        pass
    db.commit()
    return {"ok": True}


# ===========================================================================
# ADMIN — category subjects (Phase 8)
# ===========================================================================
@router.get("/api/admin/categories/{cid}/subjects")
def admin_list_cat_subjects(cid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import CategorySubject
    cat = db.query(Category).filter(Category.id == cid).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    subs = db.query(CategorySubject).filter(CategorySubject.category_id == cid) \
        .order_by(CategorySubject.display_order, CategorySubject.name).all()
    return {"category": {"id": cat.id, "display_name": cat.display_name,
                         "internal_key": cat.internal_key},
            "subjects": [{"id": s.id, "name": s.name, "code": s.code or "",
                          "description": s.description or "",
                          "display_order": s.display_order or 0,
                          "status": s.status or "active"} for s in subs]}


@router.post("/api/admin/categories/{cid}/subjects")
def admin_add_cat_subject(cid: int, payload: dict = Body(...),
                          db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import CategorySubject
    cat = db.query(Category).filter(Category.id == cid).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    name = str((payload or {}).get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Subject name is required.")
    order = payload.get("display_order")
    if order is None:
        order = (db.query(CategorySubject).filter(
            CategorySubject.category_id == cid).count() or 0) + 1
    s = CategorySubject(category_id=cid, name=name,
                        code=str(payload.get("code") or "").strip() or None,
                        description=str(payload.get("description") or "").strip() or None,
                        display_order=int(order), status="active")
    db.add(s)
    db.commit()
    return {"ok": True, "id": s.id}


@router.patch("/api/admin/category-subjects/{sid}")
def admin_edit_cat_subject(sid: int, payload: dict = Body(...),
                           db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import CategorySubject
    s = db.query(CategorySubject).filter(CategorySubject.id == sid).first()
    if not s:
        raise HTTPException(status_code=404, detail="Subject not found.")
    if "name" in payload and str(payload["name"]).strip():
        s.name = str(payload["name"]).strip()
    if "code" in payload:
        s.code = str(payload["code"]).strip() or None
    if "description" in payload:
        s.description = str(payload["description"]).strip() or None
    if "display_order" in payload and payload["display_order"] is not None:
        s.display_order = int(payload["display_order"])
    if "status" in payload and str(payload["status"]) in ("active", "inactive"):
        s.status = str(payload["status"])
    db.commit()
    return {"ok": True}


# ===========================================================================
# TEACHER — my subjects in the active category (Phase 8)
# ===========================================================================
def _teacher_submission_counts(db, tid, category_id):
    from collections import Counter, defaultdict
    from sqlalchemy import func
    from category_models import MaterialSubmission as M
    totals = Counter()
    subjects = defaultdict(Counter)
    rows = (db.query(M.category_subject_id, M.status, func.count(M.id))
            .filter(M.teacher_id == tid, M.category_id == category_id)
            .group_by(M.category_subject_id, M.status))
    for sid, status, count in rows:
        totals[status] += count
        subjects[sid][status] += count
    return totals, subjects


def _pending_materials(counts, *, include_changes=True):
    n = counts["submitted"] + counts["under_review"] + counts["resubmitted"]
    return n + counts["changes_required"] if include_changes else n


@router.get("/api/teacher/subjects")
def teacher_my_subjects(category_id: int, db: Session = Depends(get_db),
                        me=Depends(get_teacher)):
    from category_models import (CategorySubject, TeacherCategorySubject,
                                 MaterialSubmission)
    tid = CS.teacher_id_for_user(db, me)
    if not tid:
        return {"subjects": []}
    CS.assert_teacher_category(db, tid, category_id)   # 403 if not assigned
    sub_ids = [x.category_subject_id for x in db.query(TeacherCategorySubject).filter(
        TeacherCategorySubject.teacher_id == tid,
        TeacherCategorySubject.category_id == category_id).all()]
    if not sub_ids:
        return {"subjects": []}
    subs = db.query(CategorySubject).filter(
        CategorySubject.id.in_(sub_ids),
        CategorySubject.status == "active"
    ).order_by(CategorySubject.display_order, CategorySubject.name).all()
    _, counts = _teacher_submission_counts(db, tid, category_id)
    out = []
    for s in subs:
        row = counts[s.id]
        total, approved, pending = sum(row.values()), row["approved"], _pending_materials(row)
        out.append({"id": s.id, "name": s.name, "code": s.code or "",
                    "description": s.description or "",
                    "materials": total, "approved": approved, "pending": pending})
    return {"subjects": out}


# ===========================================================================
# CATEGORY PAYOUT (Phase 14) — additive; NIOS payroll engine untouched
# ===========================================================================
def _month_bounds(month):
    """'YYYY-MM' -> (first_date, last_date). Defaults to current month."""
    from datetime import date
    import calendar
    try:
        y, m = int(month[:4]), int(month[5:7])
    except Exception:
        t = date.today(); y, m = t.year, t.month
    last = calendar.monthrange(y, m)[1]
    return date(y, m, 1), date(y, m, last)


@router.get("/api/admin/categories/{cid}/work-types")
def admin_list_work_types(cid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import CategoryWorkType, CategoryPayRate
    from datetime import date
    wts = db.query(CategoryWorkType).filter(CategoryWorkType.category_id == cid) \
        .order_by(CategoryWorkType.display_order, CategoryWorkType.id).all()
    out = []
    for w in wts:
        cur = CS.effective_rate(db, w.id, date.today())
        rates = db.query(CategoryPayRate).filter(CategoryPayRate.work_type_id == w.id) \
            .order_by(CategoryPayRate.effective_from.desc(), CategoryPayRate.id.desc()).all()
        out.append({"id": w.id, "key": w.key or "", "label": w.label,
                    "unit": w.unit or "per_item", "source": w.source or "manual",
                    "is_active": bool(w.is_active), "current_rate": cur,
                    "rates": [{"id": r.id, "amount": float(r.amount or 0),
                               "effective_from": str(r.effective_from or "")[:10],
                               "note": r.note or ""} for r in rates]})
    return {"work_types": out}


@router.post("/api/admin/categories/{cid}/work-types")
def admin_add_work_type(cid: int, payload: dict = Body(...),
                        db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import CategoryWorkType
    cat = db.query(Category).filter(Category.id == cid).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    label = str((payload or {}).get("label") or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="Label is required.")
    src = str(payload.get("source") or "manual")
    if src not in ("auto_material", "manual"):
        src = "manual"
    order = (db.query(CategoryWorkType).filter(
        CategoryWorkType.category_id == cid).count() or 0) + 1
    w = CategoryWorkType(category_id=cid, key=CS.slugify_key(label),
                         label=label, unit=str(payload.get("unit") or "per_item"),
                         source=src, display_order=order, is_active=True)
    db.add(w)
    db.commit()
    return {"ok": True, "id": w.id}


@router.patch("/api/admin/work-types/{wid}")
def admin_edit_work_type(wid: int, payload: dict = Body(...),
                         db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import CategoryWorkType
    w = db.query(CategoryWorkType).filter(CategoryWorkType.id == wid).first()
    if not w:
        raise HTTPException(status_code=404, detail="Work type not found.")
    if "label" in payload and str(payload["label"]).strip():
        w.label = str(payload["label"]).strip()
    if "unit" in payload:
        w.unit = str(payload["unit"]) or "per_item"
    if "is_active" in payload:
        w.is_active = bool(payload["is_active"])
    db.commit()
    return {"ok": True}


@router.post("/api/admin/work-types/{wid}/rates")
def admin_add_rate(wid: int, payload: dict = Body(...),
                   db: Session = Depends(get_db), me=Depends(admin_guard)):
    from category_models import CategoryWorkType, CategoryPayRate
    w = db.query(CategoryWorkType).filter(CategoryWorkType.id == wid).first()
    if not w:
        raise HTTPException(status_code=404, detail="Work type not found.")
    try:
        amount = float(payload.get("amount"))
    except Exception:
        raise HTTPException(status_code=400, detail="Valid amount required.")
    eff = _parse_deadline(str(payload.get("effective_from") or "") + "T00:00:00")
    eff = eff.date() if eff else __import__("datetime").date.today()
    db.add(CategoryPayRate(work_type_id=wid, category_id=w.category_id, amount=amount,
                           effective_from=eff, note=str(payload.get("note") or "").strip() or None,
                           created_by=me.id))
    db.commit()
    return {"ok": True}


@router.get("/api/teacher/category-earnings")
def teacher_category_earnings(category_id: int, month: str = "",
                              db: Session = Depends(get_db), me=Depends(get_teacher)):
    from category_models import (CategoryWorkType, MaterialSubmission)
    tid = CS.teacher_id_for_user(db, me)
    if not tid:
        raise HTTPException(status_code=404, detail="Teacher profile not found.")
    cat = CS.assert_teacher_category(db, tid, category_id)
    first, last = _month_bounds(month)
    mkey = first.strftime("%Y-%m")

    wts = db.query(CategoryWorkType).filter(
        CategoryWorkType.category_id == category_id,
        CategoryWorkType.is_active == True).order_by(  # noqa: E712
        CategoryWorkType.display_order).all()
    # P20: saare approved materials ek baar — phir har work-type sirf APNE material_type ke
    # ginte hain (B26 double-count fix). Eligibility aur rate IMMUTABLE approved_at se
    # (B28 month-shift + B27 future-rate fix); legacy rows jinme approved_at nahi -> updated_at fallback.
    from bisect import bisect_right
    from collections import defaultdict
    from datetime import timedelta
    from sqlalchemy import func
    from category_models import CategoryPayRate as R
    M = MaterialSubmission
    # A material counts in the approval month, even when edited later.
    when = func.coalesce(M.approved_at, M.updated_at)
    approved_dates = defaultdict(list)
    for label, stamp in db.query(M.material_type, when).filter(
            M.teacher_id == tid, M.category_id == category_id, M.status == "approved",
            when >= first, when < last + timedelta(days=1)):
        approved_dates[(label or "").strip().lower()].append(stamp.date())

    dates = defaultdict(list)
    amounts = defaultdict(list)
    for wid, start, amount in db.query(R.work_type_id, R.effective_from, R.amount).filter(
            R.work_type_id.in_([w.id for w in wts]), R.effective_from <= last
            ).order_by(R.work_type_id, R.effective_from, R.id):
        dates[wid].append(start)
        amounts[wid].append(float(amount or 0))

    def rate(wid, day):
        pos = bisect_right(dates[wid], day)
        return amounts[wid][pos - 1] if pos else 0.0

    lines = []
    total = 0.0
    for w in wts:
        rate_disp = rate(w.id, last)   # display current rate
        units = 0
        amount = 0.0
        if w.source == "auto_material":
            _wlabel = (w.label or "").strip().lower()
            for day in approved_dates[_wlabel]:
                units += 1
                amount += rate(w.id, day)
            amount = round(amount, 2)
        else:
            amount = round(units * rate_disp, 2)
        total += amount
        lines.append({"work_type": w.label, "unit": w.unit or "per_item",
                      "source": w.source or "manual", "rate": rate_disp,
                      "units": units, "amount": amount,
                      "auto": (w.source == "auto_material")})
    return {"category": {"id": cat.id, "display_name": cat.display_name,
                         "internal_key": cat.internal_key},
            "month": mkey, "lines": lines, "total": round(total, 2),
            "note": "Estimated workspace earnings based on approved work and the rate "
                    "in effect. This is separate from your main salary/payroll."}


# ===========================================================================
# TEACHER — category performance (Phase 13; NIOS performance untouched)
# ===========================================================================
@router.get("/api/teacher/category-performance")
def teacher_category_performance(category_id: int, db: Session = Depends(get_db),
                                 me=Depends(get_teacher)):
    from category_models import (MaterialSubmission, CategorySubject,
                                 TeacherCategorySubject)
    tid = CS.teacher_id_for_user(db, me)
    if not tid:
        raise HTTPException(status_code=404, detail="Teacher profile not found.")
    cat = CS.assert_teacher_category(db, tid, category_id)

    totals, by_subject = _teacher_submission_counts(db, tid, category_id)
    total = sum(totals.values())
    approved, rejected = totals["approved"], totals["rejected"]
    changes = totals["changes_required"]
    pending = _pending_materials(totals, include_changes=False)
    decided = approved + rejected
    approval_rate = round(approved * 100.0 / decided, 1) if decided else 0.0

    # subject breakdown (only the teacher's assigned subjects in this category)
    sub_ids = [x.category_subject_id for x in db.query(TeacherCategorySubject).filter(
        TeacherCategorySubject.teacher_id == tid,
        TeacherCategorySubject.category_id == category_id).all()]
    subjects = []
    if sub_ids:
        for s in db.query(CategorySubject).filter(
                CategorySubject.id.in_(sub_ids)).order_by(
                CategorySubject.display_order, CategorySubject.name).all():
            counts = by_subject[s.id]
            subjects.append({"name": s.name, "code": s.code or "",
                             "total": sum(counts.values()), "approved": counts["approved"],
                             "pending": _pending_materials(counts)})

    return {
        "category": {"id": cat.id, "internal_key": cat.internal_key,
                     "display_name": cat.display_name},
        "totals": {"total": total, "approved": approved, "rejected": rejected,
                   "changes": changes, "pending": pending,
                   "in_review": pending + changes},
        "approval_rate": approval_rate,
        "subjects": subjects,
    }


# ===========================================================================
# MATERIAL CHECKER (Phase 12B) — threaded review chat + attachments
# ===========================================================================
def _att_dict(a):
    return {"id": a.id, "kind": a.kind or "file", "filename": a.filename or "file",
            "mime": a.mime or "", "is_image": (a.mime or "").startswith("image/")}


def _msg_dict(db, msg, attachments=None):
    from category_models import MaterialAttachment
    if attachments is None:
        atts = [_att_dict(a) for a in db.query(MaterialAttachment).filter(
            MaterialAttachment.message_id == msg.id).all()]
    else:
        atts = attachments.get(msg.id, [])
    return {"id": msg.id, "sender_role": msg.sender_role or "",
            "sender_user_id": msg.sender_user_id,
            "message": msg.message or "",
            "at": str(msg.created_at or "")[:19],
            "read_by_teacher": bool(msg.read_by_teacher),
            "read_by_admin": bool(msg.read_by_admin),
            "attachments": atts}


def _get_submission_for(db, sid, is_admin, user):
    from category_models import MaterialSubmission
    m = db.query(MaterialSubmission).filter(MaterialSubmission.id == sid).first()
    if not m:
        raise HTTPException(status_code=404, detail="Submission not found.")
    if not is_admin:
        tid = CS.teacher_id_for_user(db, user)
        if not tid or m.teacher_id != tid:
            raise HTTPException(status_code=404, detail="Submission not found.")
    return m


# ---- WhatsApp-style chat: typing (in-memory, ephemeral) + presence ----
_MC_TYPING = {}   # {submission_id: {"teacher": ts, "admin": ts}}


def _mc_set_typing(sid, role):
    import time as _t
    try:
        d = _MC_TYPING.setdefault(int(sid), {})
        d[role] = _t.time()
        if len(_MC_TYPING) > 800:
            cut = _t.time() - 30
            for k in list(_MC_TYPING.keys()):
                vals = _MC_TYPING.get(k) or {}
                if not vals or all((v or 0) < cut for v in vals.values()):
                    _MC_TYPING.pop(k, None)
    except Exception:
        pass


def _mc_is_typing(sid, role):
    import time as _t
    try:
        d = _MC_TYPING.get(int(sid)) or {}
        return (_t.time() - (d.get(role) or 0)) < 6
    except Exception:
        return False


def _mc_chat_status(db, m, my_role):
    """Doosre party ka naam, online/last-seen, typing — chat header ke liye."""
    from datetime import datetime as _dt
    from models import UserSession, TeacherProfile, User, UserRole
    other_role = "teacher" if my_role == "admin" else "admin"
    other_tid = None
    uids = []
    if other_role == "teacher":
        tp = db.query(TeacherProfile.id, TeacherProfile.user_id, User.name).outerjoin(
            User, User.id == TeacherProfile.user_id).filter(TeacherProfile.id == m.teacher_id).first()
        other_tid = tp.id if tp else None
        name = (tp.name if tp else None) or "Teacher"
        if tp and tp.user_id:
            uids = [tp.user_id]
    else:
        name = "MVS Foundation"
        try:
            uids = [u.id for u in db.query(User.id).filter(User.role == UserRole.admin, User.is_active == True).all()]
        except Exception:
            uids = []
    last = None
    if uids:
        try:
            s = db.query(UserSession.last_seen).filter(UserSession.user_id.in_(uids), UserSession.last_seen.isnot(None)).order_by(UserSession.last_seen.desc()).first()
            last = s.last_seen if s else None
        except Exception:
            last = None
    online = bool(last and (_dt.now() - last).total_seconds() < 50)
    return {"other_name": name, "other_role": other_role, "other_tid": other_tid,
            "other_online": online,
            "other_last_seen": (last.strftime("%d %b, %I:%M %p") if last else None),
            "other_typing": _mc_is_typing(m.id, other_role)}


async def _post_message(db, m, sender_role, sender_id, message, files):
    from category_models import MaterialMessage, MaterialAttachment
    msg = MaterialMessage(submission_id=m.id, sender_user_id=sender_id,
                          sender_role=sender_role, message=(message or "").strip() or None,
                          read_by_teacher=(sender_role == "teacher"),
                          read_by_admin=(sender_role == "admin"))
    db.add(msg)
    db.flush()
    r2 = __import__("r2_storage")
    for f in (files or []):
        if not f:
            continue
        raw = await f.read()
        if not raw:
            continue
        ct = f.content_type or "application/octet-stream"
        ref = r2.store_file_value(r2.new_key("mat-chat", f.filename or "file"), raw, ct)
        db.add(MaterialAttachment(submission_id=m.id, message_id=msg.id,
                                  kind=("image" if ct.startswith("image/") else "file"),
                                  url=ref, filename=f.filename or "file", mime=ct,
                                  uploader_user_id=sender_id))
    _log_event(db, m.category_id, m.teacher_id, m.id, sender_id, sender_role,
               "message", (message or "")[:120] or "attachment")
    db.commit()
    return msg


@router.get("/api/teacher/material-submissions/{sid}/messages")
def teacher_list_messages(sid: int, db: Session = Depends(get_db), me=Depends(get_teacher)):
    m = _get_submission_for(db, sid, False, me)
    return _material_thread(db, m, "teacher")


def _material_thread(db, m, role):
    """Load attachment metadata once, before commit expires loaded messages."""
    from category_models import MaterialMessage
    sid = m.id
    msgs = db.query(MaterialMessage).filter(MaterialMessage.submission_id == sid).order_by(
        MaterialMessage.created_at, MaterialMessage.id).all()
    changed = False
    for x in msgs:
        if role == "teacher" and x.sender_role == "admin" and not x.read_by_teacher:
            x.read_by_teacher = True
            changed = True
        elif role == "admin" and x.sender_role == "teacher" and not x.read_by_admin:
            x.read_by_admin = True
            changed = True
    from collections import defaultdict
    from category_models import MaterialAttachment as A
    attachments = defaultdict(list)
    if msgs:
        for item in db.query(A.message_id, A.id, A.kind, A.filename, A.mime).filter(
                A.submission_id == sid, A.message_id.isnot(None)).order_by(A.id):
            attachments[item.message_id].append(_att_dict(item))
    out = [_msg_dict(db, x, attachments) for x in msgs]
    status = _mc_chat_status(db, m, role)
    if changed:
        db.commit()
    return {"messages": out, "status": status}


@router.post("/api/teacher/material-submissions/{sid}/typing")
def teacher_typing(sid: int, db: Session = Depends(get_db), me=Depends(get_teacher)):
    _get_submission_for(db, sid, False, me)
    _mc_set_typing(sid, "teacher")
    return {"ok": True}


@router.post("/api/teacher/material-submissions/{sid}/messages")
async def teacher_post_message(sid: int, message: str = Form(""),
                               files: list[UploadFile] = File(default=[]),
                               db: Session = Depends(get_db), me=Depends(get_teacher)):
    m = _get_submission_for(db, sid, False, me)
    if not (message or "").strip() and not files:
        raise HTTPException(status_code=400, detail="Empty message.")
    msg = await _post_message(db, m, "teacher", me.id, message, files)
    return {"ok": True, "message": _msg_dict(db, msg)}


@router.get("/api/admin/material-submissions/{sid}/messages")
def admin_list_messages(sid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    m = _get_submission_for(db, sid, True, None)
    return _material_thread(db, m, "admin")


@router.post("/api/admin/material-submissions/{sid}/typing")
def admin_typing(sid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    _get_submission_for(db, sid, True, None)
    _mc_set_typing(sid, "admin")
    return {"ok": True}


@router.get("/api/admin/r2-health")
def admin_r2_health(_=Depends(admin_guard)):
    """R2 storage self-test — batata hai upload/read (authenticated + public) chal rahe ya nahi,
    saath me abhi bucket par set CORS rules bhi."""
    try:
        R2 = __import__("r2_storage")
        out = R2.r2_selftest()
        try:
            out["cors"] = R2.get_cors()
        except Exception:
            pass
        return out
    except Exception as e:
        return {"error": str(e)[:300]}


@router.post("/api/admin/r2-cors")
def admin_r2_cors_apply(_=Depends(admin_guard)):
    """Bucket par CORS policy ABHI apply karo (deploy par bhi apne-aap lagti hai). Verify ke liye
    apply + current rules dono return karta hai."""
    try:
        R2 = __import__("r2_storage")
        applied = R2.ensure_cors()
        return {"applied": applied, "current": R2.get_cors()}
    except Exception as e:
        return {"error": str(e)[:300]}


@router.post("/api/admin/material-submissions/{sid}/delete")
def admin_delete_submission(sid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    """Permanently delete a material submission and all its versions, messages and attachments."""
    from category_models import (MaterialSubmission, MaterialVersion,
                                  MaterialMessage, MaterialAttachment)
    m = db.query(MaterialSubmission).filter(MaterialSubmission.id == sid).first()
    if not m:
        raise HTTPException(status_code=404, detail="Submission not found.")
    db.query(MaterialAttachment).filter(MaterialAttachment.submission_id == sid).delete(synchronize_session=False)
    db.query(MaterialMessage).filter(MaterialMessage.submission_id == sid).delete(synchronize_session=False)
    db.query(MaterialVersion).filter(MaterialVersion.submission_id == sid).delete(synchronize_session=False)
    db.delete(m)
    db.commit()
    return {"ok": True, "message": "Submission deleted."}


@router.post("/api/admin/material-submissions/{sid}/messages")
async def admin_post_message(sid: int, message: str = Form(""),
                             files: list[UploadFile] = File(default=[]),
                             db: Session = Depends(get_db), me=Depends(admin_guard)):
    m = _get_submission_for(db, sid, True, None)
    if not (message or "").strip() and not files:
        raise HTTPException(status_code=400, detail="Empty message.")
    msg = await _post_message(db, m, "admin", me.id, message, files)
    return {"ok": True, "message": _msg_dict(db, msg)}


def _attachment_response(db, aid, is_admin, user, download):
    from category_models import MaterialAttachment
    a = db.query(MaterialAttachment).filter(MaterialAttachment.id == aid).first()
    if not a:
        raise HTTPException(status_code=404, detail="Attachment not found.")
    _get_submission_for(db, a.submission_id, is_admin, user)   # authorizes
    r2 = __import__("r2_storage")
    return r2.proxy_response(a.url, a.mime or "application/octet-stream",
                             _hsafe(a.filename or "file"), download, sniff=True)


@router.get("/api/admin/material-attachments/{aid}/view")
def admin_view_attachment(aid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    return _attachment_response(db, aid, True, None, False)


@router.get("/api/admin/material-attachments/{aid}/download")
def admin_download_attachment(aid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    return _attachment_response(db, aid, True, None, True)


@router.get("/api/teacher/material-attachments/{aid}/view")
def teacher_view_attachment(aid: int, db: Session = Depends(get_db), me=Depends(get_teacher)):
    return _attachment_response(db, aid, False, me, False)


@router.get("/api/teacher/material-attachments/{aid}/download")
def teacher_download_attachment(aid: int, db: Session = Depends(get_db), me=Depends(get_teacher)):
    return _attachment_response(db, aid, False, me, True)


# ===========================================================================
# MATERIAL CHECKER (Phase 12A) — submissions, versions, status, review
# ===========================================================================
_MS_ACTIVE = ["submitted", "under_review", "changes_required", "resubmitted"]
_MS_DECISIONS = {"under_review", "changes_required", "approved", "rejected"}


def _parse_deadline(v):
    if not v:
        return None
    try:
        from datetime import datetime as _dt
        return _dt.fromisoformat(str(v).replace("Z", "").strip()[:19])
    except Exception:
        return None


def _log_event(db, category_id, teacher_id, submission_id, actor_id, actor_role,
               action, detail=None):
    from category_models import CategoryEvent
    try:
        db.add(CategoryEvent(category_id=category_id, teacher_id=teacher_id,
                             submission_id=submission_id, actor_user_id=actor_id,
                             actor_role=actor_role, action=action, detail=detail))
    except Exception:
        pass


def _sub_dict(db, m, with_versions=False, teacher_name=None, subject_names=None):
    from category_models import MaterialVersion, CategorySubject
    subj = None
    if subject_names is not None:
        subj = subject_names.get(m.category_subject_id)
    elif m.category_subject_id:
        s = db.query(CategorySubject).filter(CategorySubject.id == m.category_subject_id).first()
        subj = s.name if s else None
    d = {"id": m.id, "title": m.title, "material_type": m.material_type or "",
         "description": m.description or "", "reference": m.reference or "",
         "status": m.status, "priority": m.priority or "normal",
         "deadline": str(m.deadline or "")[:19] or None,
         "current_version": m.current_version or 0,
         "category_id": m.category_id, "subject_id": m.category_subject_id,
         "subject": subj or "", "teacher_id": m.teacher_id,
         "created_at": str(m.created_at or "")[:19],
         "updated_at": str(m.updated_at or "")[:19]}
    if teacher_name is not None:
        d["teacher"] = teacher_name
    if with_versions:
        vs = db.query(MaterialVersion).filter(MaterialVersion.submission_id == m.id) \
            .order_by(MaterialVersion.version_no).all()
        d["versions"] = [{"id": v.id, "version_no": v.version_no,
                          "filename": v.filename or "", "file_size": v.file_size or 0,
                          "status_at": v.status_at or "", "remarks": v.remarks or "",
                          "created_at": str(v.created_at or "")[:19]} for v in vs]
    return d


def _mc_auto_under_review(db, m, admin_user=None):
    """Admin ne 'submitted'/'resubmitted' material ko VIEW ya DOWNLOAD kiya -> status
    apne aap 'under_review' + teacher ko notification. changes_required/approved/rejected
    ko haath nahi lagate (woh admin manually set karta hai)."""
    try:
        if m and (m.status or "") in ("submitted", "resubmitted"):
            from category_models import MaterialSubmission as S
            # An open/download request must never override a concurrent decision or resubmission.
            changed = db.query(S).filter(S.id == m.id, S.status == m.status,
                                          S.current_version == m.current_version).update(
                {S.status: "under_review"}, synchronize_session=False)
            if not changed:
                return
            db.refresh(m)
            try:
                _log_event(db, m.category_id, m.teacher_id, m.id,
                           getattr(admin_user, "id", None), "admin", "under_review", None)
            except Exception:
                pass
            _mc_notify_teacher(db, m, "under_review", "")
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _mc_notify_teacher(db, m, decision, remarks=""):
    """Status change (approve/changes/reject/review) pe teacher ko notification."""
    try:
        from admin_routes import notify
        from models import TeacherProfile
        tp = db.query(TeacherProfile).filter(TeacherProfile.id == m.teacher_id).first()
        if not (tp and tp.user_id):
            return
        lbl = {"approved": "\U0001F389 Material Approved!",
               "changes_required": "\u270F\uFE0F Changes Required on your Material",
               "rejected": "\u274C Material Rejected",
               "under_review": "\U0001F440 Material Under Review"}.get(decision, "Material Update")
        if decision == "approved":
            msg = 'Congratulations! \U0001F389 Your submission "%s" has been approved. Great work!' % m.title
        else:
            msg = 'Your submission "%s" is now %s.' % (m.title, decision.replace("_", " "))
        if remarks:
            msg += " Remarks: " + remarks
        notify(db, tp.user_id, lbl, msg, "material_review")
    except Exception:
        pass


def _mc_notify_admins(db, m, teacher_name="", action="submitted"):
    """Teacher submit/resubmit pe Material Checker section wale admins ko notification
    (full admins + jin sub-admins ko 'matcheck' section allowed hai — jaise Zoya)."""
    try:
        from admin_routes import notify_section_admins
        title = "\U0001F4C4 Material Submitted for Checking" if action == "submitted" else "\U0001F504 Material Resubmitted"
        msg = '%s submitted "%s" for checking.' % (teacher_name or "A teacher", m.title)
        notify_section_admins(db, "matcheck", title, msg, "material_submit")
    except Exception:
        pass


def _add_version_raw(db, submission, raw, filename, mime, uploader_id, status_at, remarks=None):
    from category_models import MaterialVersion
    r2 = __import__("r2_storage")
    ref = r2.store_file_value(r2.new_key("mat-versions", filename or "file"),
                              raw, mime or "application/octet-stream")
    vno = (submission.current_version or 0) + 1
    v = MaterialVersion(submission_id=submission.id, version_no=vno,
                        uploader_user_id=uploader_id, file_url=ref,
                        filename=filename or "file", file_size=len(raw),
                        mime=mime or "", status_at=status_at, remarks=remarks)
    db.add(v)
    submission.current_version = vno
    return v


def _add_version(db, submission, raw, file, uploader_id, status_at, remarks=None):
    return _add_version_raw(db, submission, raw, getattr(file, "filename", None),
                            getattr(file, "content_type", None), uploader_id, status_at, remarks)


# ---- Teacher ----
@router.post("/api/teacher/material-submissions")
async def teacher_submit_material(file: UploadFile = File(...),
                                  category_id: str = Form(...), title: str = Form(...),
                                  subject_id: str = Form(""), material_type: str = Form("resource"),
                                  description: str = Form(""), reference: str = Form(""),
                                  db: Session = Depends(get_db), me=Depends(get_teacher)):
    from category_models import MaterialSubmission
    tid = CS.teacher_id_for_user(db, me)
    if not tid:
        raise HTTPException(status_code=403, detail="No teacher profile.")
    cid = int(category_id) if str(category_id).isdigit() else 0
    CS.assert_teacher_category(db, tid, cid)
    sid = None
    if str(subject_id).strip().isdigit():
        sid = int(subject_id)
        CS.assert_teacher_subject(db, tid, sid)
    m = MaterialSubmission(category_id=cid, category_subject_id=sid, teacher_id=tid,
                           title=str(title).strip() or (file.filename or "Material"),
                           material_type=material_type, description=str(description).strip() or None,
                           reference=str(reference).strip() or None, status="submitted",
                           priority="normal", current_version=0)
    db.add(m)
    db.flush()
    raw = await file.read()
    _add_version(db, m, raw, file, me.id, "submitted")
    _log_event(db, cid, tid, m.id, me.id, "teacher", "submitted", m.title)
    _mc_notify_admins(db, m, getattr(me, "name", ""), "submitted")
    db.commit()
    return {"ok": True, "id": m.id}


@router.get("/api/teacher/material-submissions")
def teacher_list_submissions(category_id: int, db: Session = Depends(get_db),
                             me=Depends(get_teacher)):
    from category_models import MaterialSubmission
    tid = CS.teacher_id_for_user(db, me)
    if not tid:
        return {"submissions": []}
    CS.assert_teacher_category(db, tid, category_id)
    subs = db.query(MaterialSubmission).filter(
        MaterialSubmission.teacher_id == tid,
        MaterialSubmission.category_id == category_id
    ).order_by(MaterialSubmission.updated_at.desc()).all()
    from category_models import CategorySubject
    names = dict(db.query(CategorySubject.id, CategorySubject.name).filter(
        CategorySubject.category_id == category_id).all()) if subs else {}
    return {"submissions": [_sub_dict(db, m, subject_names=names) for m in subs]}


@router.get("/api/teacher/material-submissions/{sid}")
def teacher_submission_detail(sid: int, db: Session = Depends(get_db),
                              me=Depends(get_teacher)):
    from category_models import MaterialSubmission
    tid = CS.teacher_id_for_user(db, me)
    m = db.query(MaterialSubmission).filter(MaterialSubmission.id == sid).first()
    if not m or m.teacher_id != tid:
        raise HTTPException(status_code=404, detail="Submission not found.")
    return {"submission": _sub_dict(db, m, with_versions=True)}


@router.post("/api/teacher/material-submissions/{sid}/resubmit")
async def teacher_resubmit(sid: int, file: UploadFile = File(...),
                           remarks: str = Form(""), db: Session = Depends(get_db),
                           me=Depends(get_teacher)):
    from category_models import MaterialSubmission
    tid = CS.teacher_id_for_user(db, me)
    m = db.query(MaterialSubmission).filter(MaterialSubmission.id == sid).with_for_update().first()
    if not m or m.teacher_id != tid:
        raise HTTPException(status_code=404, detail="Submission not found.")
    if m.status in ("approved", "rejected"):
        raise HTTPException(status_code=409, detail="This submission is closed.")
    raw = await file.read()
    _add_version(db, m, raw, file, me.id, "resubmitted", str(remarks).strip() or None)
    m.status = "resubmitted"
    _log_event(db, m.category_id, tid, m.id, me.id, "teacher", "resubmitted", m.title)
    _mc_notify_admins(db, m, getattr(me, "name", ""), "resubmitted")
    db.commit()
    return {"ok": True, "version": m.current_version}


def _decode_b64(raw):
    import base64 as _b64
    if "," in (raw or "")[:80]:
        raw = raw.split(",", 1)[1]
    try:
        return _b64.b64decode(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="File data corrupt hai — dobara try karo.")


@router.post("/api/teacher/material-submissions-json")
def teacher_submit_material_json(data: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_teacher)):
    """JSON base64 submission — multipart block ho tab bhi chalta hai (compressed upload + progress)."""
    from category_models import MaterialSubmission
    tid = CS.teacher_id_for_user(db, me)
    if not tid:
        raise HTTPException(status_code=403, detail="No teacher profile.")
    d = data or {}
    cid = int(d.get("category_id")) if str(d.get("category_id") or "").isdigit() else 0
    CS.assert_teacher_category(db, tid, cid)
    sid = None
    if str(d.get("subject_id") or "").strip().isdigit():
        sid = int(d.get("subject_id"))
        CS.assert_teacher_subject(db, tid, sid)
    raw = _decode_b64(d.get("file_b64") or "")
    if not raw:
        raise HTTPException(status_code=400, detail="File is empty")
    if len(raw) > 40 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File bahut badi hai (40MB se zyada).")
    fname = (d.get("filename") or "Material").strip()
    m = MaterialSubmission(category_id=cid, category_subject_id=sid, teacher_id=tid,
                           title=(str(d.get("title") or "").strip() or fname),
                           material_type=d.get("material_type") or "resource",
                           description=(str(d.get("description") or "").strip() or None),
                           reference=(str(d.get("reference") or "").strip() or None),
                           status="submitted", priority="normal", current_version=0)
    db.add(m); db.flush()
    _add_version_raw(db, m, raw, fname, d.get("mime") or "application/octet-stream", me.id, "submitted")
    _log_event(db, cid, tid, m.id, me.id, "teacher", "submitted", m.title)
    _mc_notify_admins(db, m, getattr(me, "name", ""), "submitted")
    db.commit()
    return {"ok": True, "id": m.id}


@router.post("/api/teacher/material-submissions/{sid}/resubmit-json")
def teacher_resubmit_json(sid: int, data: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_teacher)):
    from category_models import MaterialSubmission
    tid = CS.teacher_id_for_user(db, me)
    m = db.query(MaterialSubmission).filter(MaterialSubmission.id == sid).with_for_update().first()
    if not m or m.teacher_id != tid:
        raise HTTPException(status_code=404, detail="Submission not found.")
    if m.status in ("approved", "rejected"):
        raise HTTPException(status_code=409, detail="This submission is closed.")
    d = data or {}
    raw = _decode_b64(d.get("file_b64") or "")
    if not raw:
        raise HTTPException(status_code=400, detail="File is empty")
    _add_version_raw(db, m, raw, (d.get("filename") or "file").strip(),
                     d.get("mime") or "application/octet-stream", me.id, "resubmitted",
                     str(d.get("remarks") or "").strip() or None)
    m.status = "resubmitted"
    _log_event(db, m.category_id, tid, m.id, me.id, "teacher", "resubmitted", m.title)
    _mc_notify_admins(db, m, getattr(me, "name", ""), "resubmitted")
    db.commit()
    return {"ok": True, "version": m.current_version}


# ---- Admin ----
@router.get("/api/admin/material-submissions")
def admin_review_queue(category_id: int = 0, status: str = "",
                       db: Session = Depends(get_db), _=Depends(admin_guard), badge: bool = False):
    from category_models import MaterialSubmission, CategorySubject
    from models import TeacherProfile, User
    q = db.query(MaterialSubmission)
    if category_id:
        q = q.filter(MaterialSubmission.category_id == category_id)
    if status:
        q = q.filter(MaterialSubmission.status == status)
    pending = MaterialSubmission.status.in_(("submitted", "resubmitted", "under_review", "changes_required"))
    if badge:
        return {"pending": q.filter(pending).count()}
    # Keep the recent history window, but never omit an older open review.
    order = (MaterialSubmission.updated_at.desc(), MaterialSubmission.id.desc())
    recent = [row[0] for row in q.with_entities(MaterialSubmission.id).order_by(*order).limit(301)]
    subs = q.filter(pending | MaterialSubmission.id.in_(recent[:300])).order_by(*order).all()
    subject_ids = {m.category_subject_id for m in subs if m.category_subject_id}
    subjects = dict(db.query(CategorySubject.id, CategorySubject.name).filter(
        CategorySubject.id.in_(subject_ids)).all()) if subject_ids else {}
    # teacher names
    tids = list({m.teacher_id for m in subs})
    names = {}
    if tids:
        rows = db.query(TeacherProfile.id, User.name).join(
            User, User.id == TeacherProfile.user_id).filter(
            TeacherProfile.id.in_(tids)).all()
        names = {r[0]: r[1] for r in rows}
    # Material reviewers need filter labels, not category configuration access.
    labels = [{"id": row.id, "display_name": row.display_name} for row in
              db.query(Category.id, Category.display_name).order_by(Category.display_name, Category.id)]
    return {"categories": labels, "history_limited": len(recent) > 300,
            "submissions": [_sub_dict(db, m, teacher_name=names.get(m.teacher_id, ""), subject_names=subjects)
                            for m in subs]}


@router.get("/api/admin/material-submissions/{sid}")
def admin_submission_detail(sid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import MaterialSubmission
    from models import TeacherProfile, User
    m = db.query(MaterialSubmission).filter(MaterialSubmission.id == sid).first()
    if not m:
        raise HTTPException(status_code=404, detail="Submission not found.")
    row = db.query(User.name).join(TeacherProfile, TeacherProfile.user_id == User.id) \
        .filter(TeacherProfile.id == m.teacher_id).first()
    return {"submission": _sub_dict(db, m, with_versions=True,
                                    teacher_name=(row[0] if row else ""))}


@router.post("/api/admin/material-submissions/{sid}/review")
def admin_review_submission(sid: int, payload: dict = Body(...),
                            db: Session = Depends(get_db), me=Depends(admin_guard)):
    from category_models import MaterialSubmission, MaterialVersion
    m = db.query(MaterialSubmission).filter(MaterialSubmission.id == sid).with_for_update().first()
    if not m:
        raise HTTPException(status_code=404, detail="Submission not found.")
    expected = (payload or {}).get("expected_version")
    if expected is not None and str(expected) != str(m.current_version or 0):
        raise HTTPException(status_code=409, detail="The file has changed. Reopen the latest version to review it.")
    prior = payload.get("expected_status")
    auto_review = prior in ("submitted", "resubmitted") and m.status == "under_review"
    if prior and prior != m.status and not auto_review:
        raise HTTPException(status_code=409, detail="Another reviewer updated this submission. Reopen the latest review.")
    decision = str((payload or {}).get("decision") or "").strip()
    if decision and decision not in _MS_DECISIONS:
        raise HTTPException(status_code=400, detail="Invalid decision.")
    if decision:
        m.status = decision
        # P20: pehli baar approve hone par IMMUTABLE approved_at set (earnings month/rate isi se).
        if decision == "approved" and getattr(m, "approved_at", None) is None:
            from datetime import datetime as _dtAp
            m.approved_at = _dtAp.utcnow()
    if "priority" in payload and str(payload["priority"]) in ("low", "normal", "high"):
        m.priority = str(payload["priority"])
    if "deadline" in payload:
        m.deadline = _parse_deadline(payload.get("deadline"))
    remarks = str((payload or {}).get("remarks") or "").strip()
    if remarks:
        cur = db.query(MaterialVersion).filter(
            MaterialVersion.submission_id == m.id).order_by(
            MaterialVersion.version_no.desc()).first()
        if cur:
            cur.remarks = ((cur.remarks + "\n") if cur.remarks else "") + remarks
    _log_event(db, m.category_id, m.teacher_id, m.id, me.id, "admin",
               decision or "reviewed", remarks or None)
    if decision:
        _mc_notify_teacher(db, m, decision, remarks)
    db.commit()
    return {"ok": True, "status": m.status}


# ---- version download (both roles, authorized) ----
def _download_version(db, vid, is_admin, user, inline=False):
    from category_models import MaterialVersion, MaterialSubmission
    v = db.query(MaterialVersion).filter(MaterialVersion.id == vid).first()
    if not v:
        raise HTTPException(status_code=404, detail="Version not found.")
    m = db.query(MaterialSubmission).filter(MaterialSubmission.id == v.submission_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Submission not found.")
    if not is_admin:
        tid = CS.teacher_id_for_user(db, user)
        if not tid or m.teacher_id != tid:
            raise HTTPException(status_code=403, detail="Not your submission.")
    else:
        # Admin ne kholte/download karte hi -> auto Under Review + teacher notify
        if m.current_version == v.version_no:
            _mc_auto_under_review(db, m, user)
    r2 = __import__("r2_storage")
    return r2.proxy_response(v.file_url, v.mime or "application/octet-stream",
                             _hsafe(v.filename or "file"), (not inline), sniff=True)


@router.get("/api/admin/material-versions/{vid}/download")
def admin_download_version(vid: int, db: Session = Depends(get_db), me=Depends(admin_guard)):
    return _download_version(db, vid, True, me)


@router.get("/api/admin/material-versions/{vid}/view")
def admin_view_version(vid: int, db: Session = Depends(get_db), me=Depends(admin_guard)):
    return _download_version(db, vid, True, me, inline=True)


@router.get("/api/teacher/material-versions/{vid}/download")
def teacher_download_version(vid: int, db: Session = Depends(get_db), me=Depends(get_teacher)):
    return _download_version(db, vid, False, me)


@router.get("/api/teacher/material-versions/{vid}/view")
def teacher_view_version(vid: int, db: Session = Depends(get_db), me=Depends(get_teacher)):
    return _download_version(db, vid, False, me, inline=True)


# ===========================================================================
# SUBJECT MATERIALS (Phase 11) — admin upload, teacher secure view
# ===========================================================================
_MAT_TYPES = {"notes", "book", "pdf", "ppt", "qbank", "reference", "resource"}


def _mat_dict(m, subj_name=None):
    return {"id": m.id, "title": m.title, "material_type": m.material_type or "resource",
            "description": m.description or "", "filename": m.filename or "",
            "file_size": m.file_size or 0, "mime": m.mime or "",
            "version": m.version or 1, "subject_id": m.category_subject_id,
            "subject": subj_name or "", "is_active": bool(m.is_active),
            "created_at": str(m.created_at or "")[:19]}


@router.post("/api/admin/categories/{cid}/materials")
async def admin_upload_material(cid: int, file: UploadFile = File(...),
                                title: str = Form(...), material_type: str = Form("resource"),
                                subject_id: str = Form(""), description: str = Form(""),
                                db: Session = Depends(get_db), me=Depends(admin_guard)):
    from category_models import CategoryMaterial, CategorySubject
    cat = db.query(Category).filter(Category.id == cid).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    sid = None
    if str(subject_id).strip().isdigit():
        sid = int(subject_id)
        s = db.query(CategorySubject).filter(CategorySubject.id == sid,
                                             CategorySubject.category_id == cid).first()
        if not s:
            raise HTTPException(status_code=400, detail="Subject not in this category.")
    mtype = material_type if material_type in _MAT_TYPES else "resource"
    raw = await file.read()
    r2 = __import__("r2_storage")
    ref = r2.store_file_value(r2.new_key("cat-materials", file.filename or "file"),
                              raw, file.content_type or "application/octet-stream")
    m = CategoryMaterial(category_id=cid, category_subject_id=sid,
                         title=str(title).strip() or (file.filename or "Material"),
                         material_type=mtype, description=str(description).strip() or None,
                         filename=file.filename or "file", file_ref=ref,
                         file_size=len(raw), mime=file.content_type or "",
                         uploaded_by=me.id, is_active=True)
    db.add(m)
    db.commit()
    return {"ok": True, "id": m.id}


@router.get("/api/admin/categories/{cid}/materials")
def admin_list_materials(cid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import CategoryMaterial, CategorySubject
    subj_name = {s.id: s.name for s in db.query(CategorySubject).filter(
        CategorySubject.category_id == cid).all()}
    mats = db.query(CategoryMaterial).filter(CategoryMaterial.category_id == cid) \
        .order_by(CategoryMaterial.created_at.desc()).all()
    return {"materials": [_mat_dict(m, subj_name.get(m.category_subject_id)) for m in mats]}


@router.patch("/api/admin/category-materials/{mid}")
def admin_edit_material(mid: int, payload: dict = Body(...),
                        db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import CategoryMaterial
    m = db.query(CategoryMaterial).filter(CategoryMaterial.id == mid).first()
    if not m:
        raise HTTPException(status_code=404, detail="Material not found.")
    if "title" in payload and str(payload["title"]).strip():
        m.title = str(payload["title"]).strip()
    if "description" in payload:
        m.description = str(payload["description"]).strip() or None
    if "is_active" in payload:
        m.is_active = bool(payload["is_active"])
    db.commit()
    return {"ok": True}


@router.get("/api/admin/category-materials/{mid}/download")
def admin_download_material(mid: int, db: Session = Depends(get_db), _=Depends(admin_guard)):
    from category_models import CategoryMaterial
    m = db.query(CategoryMaterial).filter(CategoryMaterial.id == mid).first()
    if not m:
        raise HTTPException(status_code=404, detail="Material not found.")
    r2 = __import__("r2_storage")
    return r2.proxy_response(m.file_ref, m.mime or "application/octet-stream",
                            _hsafe(m.filename or "file"), True)


@router.get("/api/teacher/materials")
def teacher_list_materials(category_id: int, subject_id: int = 0,
                           db: Session = Depends(get_db), me=Depends(get_teacher)):
    from category_models import CategoryMaterial as M, CategorySubject as S
    from sqlalchemy.orm import defer
    from sqlalchemy import or_, and_
    tid = CS.teacher_id_for_user(db, me)
    if not tid:
        return {"materials": []}
    CS.assert_teacher_category(db, tid, category_id)
    my_subs = set(CS.teacher_subject_ids(db, tid, category_id))
    q = (db.query(M, S.name).options(defer(M.file_ref))
         .outerjoin(S, and_(S.id == M.category_subject_id, S.category_id == category_id))
         .filter(M.category_id == category_id, M.is_active == True))
    if subject_id:
        if subject_id not in my_subs:
            raise HTTPException(status_code=403, detail="Not your subject.")
        q = q.filter(M.category_subject_id == subject_id)
    else:
        q = q.filter(or_(M.category_subject_id == None, M.category_subject_id.in_(my_subs)))
    rows = q.order_by(M.created_at.desc()).all()
    return {"materials": [_mat_dict(m, name) for m, name in rows]}


@router.get("/api/teacher/category-materials/{mid}/download")
def teacher_download_material(mid: int, db: Session = Depends(get_db), me=Depends(get_teacher)):
    from category_models import CategoryMaterial
    tid = CS.teacher_id_for_user(db, me)
    if not tid:
        raise HTTPException(status_code=403, detail="No teacher profile.")
    m = db.query(CategoryMaterial).filter(CategoryMaterial.id == mid,
                                          CategoryMaterial.is_active == True).first()  # noqa: E712
    if not m:
        raise HTTPException(status_code=404, detail="Material not found.")
    # secure authorization: teacher must be in the category, and if the material is
    # subject-scoped, must be assigned that subject
    CS.assert_teacher_category(db, tid, m.category_id)
    if m.category_subject_id is not None:
        if m.category_subject_id not in set(CS.teacher_subject_ids(db, tid, m.category_id)):
            raise HTTPException(status_code=403, detail="Not your subject.")
    r2 = __import__("r2_storage")
    return r2.proxy_response(m.file_ref, m.mime or "application/octet-stream",
                            _hsafe(m.filename or "file"), True)


# ===========================================================================
# TEACHER — category workspace dashboard (Phase 10)
# ===========================================================================
@router.get("/api/teacher/category-dashboard")
def teacher_category_dashboard(category_id: int, db: Session = Depends(get_db),
                               me=Depends(get_teacher)):
    from category_models import (Category, CategorySubject, TeacherCategorySubject,
                                 MaterialSubmission, CategoryEvent)
    tid = CS.teacher_id_for_user(db, me)
    if not tid:
        raise HTTPException(status_code=404, detail="Teacher profile not found.")
    cat = CS.assert_teacher_category(db, tid, category_id)   # 403 if not assigned

    sub_ids = [x.category_subject_id for x in db.query(TeacherCategorySubject).filter(
        TeacherCategorySubject.teacher_id == tid,
        TeacherCategorySubject.category_id == category_id).all()]
    subs = []
    if sub_ids:
        subs = db.query(CategorySubject).filter(
            CategorySubject.id.in_(sub_ids), CategorySubject.status == "active"
        ).order_by(CategorySubject.display_order, CategorySubject.name).all()

    totals, by_subject = _teacher_submission_counts(db, tid, category_id)
    materials, approved = sum(totals.values()), totals["approved"]
    pending, changes = _pending_materials(totals, include_changes=False), totals["changes_required"]
    subj_out = []
    for s in subs:
        row = by_subject[s.id]
        subj_out.append({"id": s.id, "name": s.name, "code": s.code or "",
                         "materials": sum(row.values()), "approved": row["approved"],
                         "pending": _pending_materials(row)})

    recent = []
    for ev in db.query(CategoryEvent).filter(
            CategoryEvent.category_id == category_id,
            CategoryEvent.teacher_id == tid
    ).order_by(CategoryEvent.created_at.desc()).limit(8).all():
        recent.append({"action": ev.action or "", "detail": ev.detail or "",
                       "at": str(ev.created_at or "")[:19]})

    return {
        "category": {"id": cat.id, "internal_key": cat.internal_key,
                     "display_name": cat.display_name},
        "kpis": {"active_tasks": pending + changes, "materials": materials,
                 "pending_reviews": pending + changes, "approved": approved},
        "subjects": subj_out,
        "recent": recent,
    }


# ===========================================================================
# TEACHER — my categories (for the header switcher)
# ===========================================================================
@router.get("/api/teacher/categories")
def teacher_my_categories(db: Session = Depends(get_db), me=Depends(get_teacher)):
    from models import TeacherProfile
    tp = db.query(TeacherProfile.id, TeacherProfile.feature_overrides).filter(
        TeacherProfile.user_id == me.id).first()
    return _teacher_workspace_menu(db, tp)


def _teacher_workspace_menu(db, tp):
    from category_models import CategoryFeature
    import json
    if not tp:
        return {"categories": [], "multi": False}
    cats = CS.teacher_categories(db, tp.id)
    features = {}
    if cats:
        for cid, key in db.query(CategoryFeature.category_id, CategoryFeature.feature_key).filter(
                CategoryFeature.category_id.in_([c.id for c in cats]), CategoryFeature.enabled == True):
            features.setdefault(cid, set()).add(key)
    try:
        _ov = json.loads(tp.feature_overrides or "{}")
        if not isinstance(_ov, dict):
            _ov = None
    except (TypeError, ValueError):
        _ov = None
    # BOSSE = curated video-tasks workspace — features ko force karo (chahe purani
    # category DU-SOL defaults se bani ho). Single "Performance" (video) dikhta hai.
    _BOSSE_FEATS = {"dashboard", "my_subjects", "my_tasks", "material_checker",
                    "performance", "notifications", "profile"}
    out = []
    for c in cats:
        d = CS.category_dict(db, c, with_counts=False)
        if (c.internal_key or "") == "bosse":
            feats = set(_BOSSE_FEATS)
        else:
            feats = features.get(c.id, set())
        if _ov:
            for k, v in _ov.items():
                if v:
                    feats.add(k)
                else:
                    feats.discard(k)
        d["features"] = sorted(feats)
        out.append(d)
    return {"categories": out, "multi": len(out) > 1}
