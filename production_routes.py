"""Production Manager API (/api/production).

The PM is the operational owner. Admin also has access (oversight). Every mutation
is authorised server-side and updates the shared state engine in production_core.
"""
from fastapi import APIRouter, Depends, HTTPException, Body, Response
import json
from sqlalchemy.orm import Session, defer
from sqlalchemy import func, or_, and_
from datetime import datetime, date, timedelta

from database import get_db
from security import get_pm_or_admin
from models import (
    User, UserRole, VideoTask, GraphicsTask, EditingSession, ProductionEvent,
    TaskReview, YouTuberProfile, ProductionStaffProfile, TeacherProfile, Notification,
    ist_now,
)
import production_core as pc
from graphics_routes import locked_thumbnail, thumbnail_review_token, check_thumbnail_review, reopen_thumbnail

router = APIRouter(prefix="/api/production", tags=["Production"])


def _task(db, tid):
    t = db.query(VideoTask).filter(VideoTask.id == int(tid)).first()
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    return t


def _apply_pause_request(db, urgent_task, editor_id, payload, me, urgent_title=None):
    """PM/admin ne urgent editor-task dete waqt editor ke ek ACTIVE task ko pause + naya deadline
    set kiya. Us active task par pause_req flag laga do + editor ko notify. assign-editor AUR
    edit-task DONO isko call karte hain — kahi se bhi editor assign karo, same premium behaviour.
    urgent_title: notification me dikhane wala naam (chapter assign me chapter ka title)."""
    try:
        _pause_tid = int(payload.get("pause_task_id") or 0)
    except Exception:
        _pause_tid = 0
    if not _pause_tid or not editor_id or _pause_tid == getattr(urgent_task, "id", 0):
        return
    _pt = db.query(VideoTask).filter(VideoTask.id == _pause_tid,
                                     VideoTask.editor_id == editor_id).first()
    if not _pt:
        return
    _pdl_raw = (payload.get("pause_deadline") or payload.get("pause_new_deadline") or "").strip()
    _pdl = None
    if _pdl_raw:
        try:
            _pdl = datetime.fromisoformat(_pdl_raw.replace("Z", ""))
        except Exception:
            _pdl = None
    _pt.pause_req = True
    _pt.pause_req_deadline = _pdl
    _pt.pause_req_by = (getattr(me, "name", "") or ("Admin" if getattr(me, "role", "") == "admin" else "Production Manager"))
    _pt.pause_req_urgent_id = urgent_task.id
    _pt.pause_req_at = datetime.utcnow()
    try:
        pc.log_event(db, _pt, me, "pause_requested", new_state=_pt.lifecycle,
                     meta={"note": "Pause requested for urgent task", "urgent_id": urgent_task.id,
                           "new_deadline": (_pdl.strftime("%d %b %Y, %I:%M %p") if _pdl else "")})
    except Exception:
        pass
    _ed = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == editor_id).first()
    if _ed and _ed.user_id:
        _dlmsg = (f' New deadline: {_pdl.strftime("%d %b %Y, %I:%M %p")}.' if _pdl else "")
        _utitle = (urgent_title or getattr(urgent_task, "title", "") or "the new task")
        pc.notify(db, _ed.user_id, "⚡ Urgent — pause your current task",
                  f'Please PAUSE "{_pt.title}" and start the urgent video "{_utitle}".{_dlmsg}',
                  "video_task", link=str(_pt.id))


def _apply_new_deadline(t, payload, require=False):
    """Set a new deadline while PRESERVING the old one (returned for the timeline).
    History is never overwritten — the previous deadline is recorded in the event meta."""
    from datetime import datetime as _dt
    old_dl = t.deadline.strftime("%d %b %Y, %I:%M %p") if t.deadline else ""
    raw = (payload.get("new_deadline") or payload.get("deadline") or "").strip()
    if not raw:
        if require:
            raise HTTPException(400, "A new deadline is required")
        return old_dl, ""
    try:
        nd = _dt.fromisoformat(raw.replace("Z", ""))
    except Exception:
        raise HTTPException(400, "Invalid new deadline")
    t.deadline = nd
    try:
        pc.recompute_on_time(t)   # deadline change ke saath on_time bhi refresh
    except Exception:
        pass
    return old_dl, nd.strftime("%d %b %Y, %I:%M %p")


# ============================================================ DASHBOARD
@router.get("/dashboard")
def pm_dashboard(db: Session = Depends(get_db), me=Depends(get_pm_or_admin),
                 badge: bool = False, compact: bool = False, with_presence: bool = False):
    from sqlalchemy import case
    now = datetime.utcnow()
    ref = ist_now()
    today = ref.date()
    month_start = datetime(now.year, now.month, 1)
    t, g, sp = VideoTask, GraphicsTask, ProductionStaffProfile
    def count(condition):
        return func.count(case((condition, 1)))
    waiting = t.lifecycle.in_(["creator_assigned", "creator_working", "changes_required"])
    legacy = and_(or_(t.lifecycle.is_(None), t.lifecycle == ""),
                  t.status.in_(["assigned", "reshoot", "rejected", "new", "in_progress"]))
    # Preserve the existing scope: single videos for pipeline metrics, all live tasks for graphics.
    totals = (db.query(
        count(and_(t.is_old == False, or_(waiting, legacy))).label("active"),
        count(and_(t.creator_type == "teacher", waiting)).label("teachers"),
        count(and_(t.creator_type == "youtuber", waiting)).label("creators"),
        count(or_(t.lifecycle.in_(["creator_submitted", "pm_review"]), t.status == "submitted")).label("review"),
        count(t.lifecycle.in_(["editing", "editing_paused", "editing_done"])).label("editing"),
        count(t.lifecycle == "qc_pending").label("qc"),
        count(t.lifecycle == "ready_for_youtube").label("ready"),
        count(pc.pm_deadline_filter("today", ref)).label("due"),
        count(pc.pm_deadline_filter("overdue", ref)).label("late"),
        count(t.created_at >= month_start).label("created"),
        count(t.published_at >= month_start).label("published"))
        .filter(t.cancelled == False, or_(t.kind.is_(None), t.kind.in_(["", "normal"]))).one())
    review, changes, graphics = (db.query(count(g.status == "submitted"), count(g.status == "changes"),
            count(g.status.in_(["in_progress", "submitted"])))
        .join(t, t.id == g.task_id).filter(t.cancelled == False).one())
    kpis = {"active": totals.active, "teacher_pending": totals.teachers,
            "youtuber_pending": totals.creators, "pm_review": totals.review,
            "thumb_review": review, "thumb_changes": changes, "editing": totals.editing,
            "graphics": graphics, "qc_pending": totals.qc, "ready_for_youtube": totals.ready,
            "due_today": totals.due, "overdue": totals.late}
    if badge:
        # The PM header asks for both sets of counts in a single periodic request.
        result = {"kpis": kpis}
        if with_presence:
            result["online"] = pm_live_team(db, me, badge=True)["counts"]["total"]
        return result
    editors, designers = db.query(count(sp.staff_role == "editor"), count(sp.staff_role == "graphics")).filter(
        sp.is_active == True).one()
    secondary = {"videos_this_month": totals.created, "completed_this_month": totals.published,
                 "active_editors": editors, "active_graphics": designers}
    # Bottleneck = biggest waiting bucket
    buckets = {"Creator": kpis["teacher_pending"] + kpis["youtuber_pending"],
               "PM Review": kpis["pm_review"], "Editing": kpis["editing"],
               "Graphics": kpis["graphics"], "QC": kpis["qc_pending"],
               "Ready for YouTube": kpis["ready_for_youtube"]}
    bottleneck = max(buckets, key=buckets.get) if any(buckets.values()) else "None"
    # ---- Pending YouTube links: scheduled upload time has passed but the link isn't posted yet.
    # upload_date is stored as IST-local (naive), so compare against IST "now", not UTC.
    now_ist = now + timedelta(hours=5, minutes=30)
    pending = (db.query(t).filter(t.cancelled == False, t.upload_date <= now_ist,
                       or_(t.youtube_url.is_(None), t.youtube_url == ""),
                       or_(t.lifecycle.in_(["ready_for_youtube", "uploaded", ""]), t.lifecycle.is_(None)))
               .order_by(t.upload_date.asc()))
    if compact:
        pending = pc.pm_creator_query(pending.with_entities(
            t.id, t.title, t.channel_name, t.upload_date, t.thumbnail_link,
            g.task_id.label("graphics_task"), g.status, g.thumbnail_url)
            .outerjoin(g, g.task_id == t.id))
        rows = pending.all()
        thumbs = pc.thumb_map_for(db, [r.id for r in rows if not r.graphics_task])
        pending_yt = [{"id": r.id, "title": r.title or "", "channel_name": r.channel_name or "",
                       "creator_name": r.creator_name, "upload_date_iso": r.upload_date.isoformat(timespec="seconds"),
                       "thumbnail": pc._resolve_thumb(r, r if r.graphics_task else None, thumbs)}
                      for r in rows]
    else:
        rows, urls = pc.pm_card_rows(pc.pm_card_query(pending).all())
        pending_yt = pc.pm_list_cards(db, rows, urls)
    return {"greeting_name": me.name, "date": today.isoformat(),
            "kpis": kpis, "secondary": secondary,
            "events": pc.active_events_for(db, "all"),
            "pending_yt": pending_yt,
            "bottleneck": bottleneck, "buckets": buckets}


# ============================================================ TASK LIST
def _yt_manager_scope(query, search, creator, channel, video_type, status, bucket):
    """Manager controls operate on the entire date selection, before pagination."""
    from sqlalchemy import case
    t = VideoTask
    scope = (query.outerjoin(YouTuberProfile, YouTuberProfile.id == t.youtuber_id)
             .outerjoin(User, User.id == YouTuberProfile.user_id))
    name = func.trim(func.coalesce(User.name, ""))
    kind = func.coalesce(func.nullif(func.trim(t.video_type), ""), "Uncategorized")
    lc = func.coalesce(t.lifecycle, "")
    done = lc.in_(["uploaded", "completed"])
    production = or_(lc.in_(["editor_assigned", "editing_soon", "editing", "editing_paused",
                             "editing_done", "qc_approved", "qc_changes", "ready_for_youtube"]),
                     and_(lc == "approved", t.editor_id != None))
    to_shoot = lc.in_(["creator_assigned", "creator_working"])
    review = lc == "qc_pending"
    due = case((lc.in_(sorted(pc._STAGE_NO_COUNTDOWN)), None),
               (lc.in_(sorted(pc._STAGE_EDITOR_ACTIVE)), t.editor_deadline),
               (lc.in_(sorted(pc._STAGE_UPLOAD)), t.upload_date), else_=t.deadline)
    checks = {"done": done, "prod": production, "toshoot": to_shoot, "editdone": review,
              "new": and_(~or_(done, production, to_shoot, review), func.coalesce(t.is_old, False) == False),
              "over": due < ist_now()}
    metrics = [func.count(t.id)] + [func.count(case((condition, 1))) for condition in checks.values()]
    totals = dict.fromkeys(["all", *checks], 0)
    creators = []
    for row in scope.with_entities(name, *metrics).group_by(name).all():
        counts = dict(zip(totals, row[1:]))
        for k in totals:
            totals[k] += counts[k]
        if row[0]:
            creators.append(dict(name=row[0], total=counts["all"], done=counts["done"], over=counts["over"]))
    types = dict(scope.with_entities(kind, func.count(t.id)).group_by(kind).all())
    if creator:
        scope = scope.filter(name == creator.strip())
    if channel:
        scope = scope.filter(func.trim(t.channel_name) == channel.strip())
    if video_type:
        scope = scope.filter(kind == video_type.strip())
    if status:
        stages = {"shoot_pending": ["created", "creator_assigned", "creator_working"],
                  "editing_soon": ["editor_assigned", "editing_soon"]}
        scope = scope.filter(lc.in_(stages.get(status, [status])))
    if bucket in checks:
        scope = scope.filter(checks[bucket])
    if search.strip():
        word = search.strip().lower()
        scope = scope.filter(or_(*(func.lower(col).contains(word, autoescape=True)
                                  for col in (name, t.title, t.ref_code, t.subject, t.series_name,
                                              t.channel_name, t.video_type))))
    return scope, dict(stats=totals, creators=creators, types=types), (name, metrics)


@router.get("/tasks")
def pm_tasks(status: str = "", creator_type: str = "", editor_id: int = 0,
             graphics_id: int = 0, priority: str = "", q: str = "",
             deadline: str = "", teacher_id: int = 0, channel: str = "",
             channel_id: int = 0, video_type: str = "", video_type_id: int = 0,
             date_field: str = "", date_range: str = "", date_from: str = "",
             date_to: str = "", thumb: str = "", page: int = 1, size: int = 40,
             db: Session = Depends(get_db), me=Depends(get_pm_or_admin),
             yt_manager: bool = False, yt_search: str = "", yt_creator: str = "",
             yt_channel: str = "", yt_type: str = "", yt_status: str = "", yt_bucket: str = "",
             board: bool = False):
    # READ-ONLY: this endpoint NEVER writes. Legacy admin->lifecycle healing runs once at
    # startup (production_core.repair_legacy_production_state), not here.
    #
    # Canonical filter contract — every UI filter maps to exactly one param below and is built
    # from the single-source-of-truth helpers in production_core (status/teacher/channel/
    # video_type/date). All conditions AND together; none resets another.
    # Pagination guard: default 40, hard max 100, page >= 1.
    try:
        size = max(1, min(100, int(size or 40)))
    except Exception:
        size = 40
    try:
        page = max(1, int(page or 1))
    except Exception:
        page = 1
    query = db.query(VideoTask).filter(VideoTask.cancelled == False)
    # Teacher/general list: single-video TASKS only — projects (one_shot / rapid_revision /
    # project) live in their own Projects section. BUT the YouTuber Tasks section has NO separate
    # projects area, so for creator_type=youtuber we show EVERY kind (warna youtuber ke
    # one-shot/rapid/project tasks kahin nahi dikhte).
    _ct = (creator_type or "").strip().lower()
    # Delayed / Due-Today drill = CROSS-CUTTING view: youtuber ke delayed videos bhi dikhne
    # chahiye (dashboard KPI unhe ginta hai). Isliye in drills me youtuber ko exclude MAT karo,
    # sirf normal-kind rakho (dashboard se exactly match). Baaki har general list me youtuber
    # apni "YouTuber Tasks" section me hi rehta hai.
    _deadline_drill = deadline in ("overdue", "today")
    if _ct == "youtuber":
        pass  # YouTuber section: har kind dikhao
    elif _deadline_drill:
        # normal-kind only, par youtuber included (id.in_ filter neeche exact match dega)
        query = query.filter(or_(VideoTask.kind == None, VideoTask.kind == "",
                                 VideoTask.kind == "normal"))
    else:
        # YouTuber tasks live in their own "YouTuber Tasks" section — never in the general list.
        # youtuber_id set ho to bhi general list se bahar rakho (creator_type kharab ho tab bhi).
        query = query.filter(or_(VideoTask.creator_type == None,
                                 VideoTask.creator_type != "youtuber"))
        query = query.filter(VideoTask.youtuber_id == None)
        # Projects / one-shot / rapid-revision ki apni "Projects" section hai — general Tasks
        # list (PM Review, Editing, Uploaded, sab) me kabhi na dikhein. Pehle sirf no-status
        # view me hide hote the, isliye PM Review filter par project bhi aa jaata tha.
        query = query.filter(or_(VideoTask.kind == None, VideoTask.kind == "",
                                 VideoTask.kind == "normal"))
    if teacher_id:
        # Primary teacher OR any collaborator — boundary-safe (id 1 never matches 11),
        # spacing-independent. Single source of truth: production_core.teacher_filter.
        _tf = pc.teacher_filter(teacher_id)
        if _tf is not None:
            query = query.filter(_tf)
    # Channel: prefer VideoChannel id, fall back to normalised legacy channel_name string.
    _chf = pc.channel_filter(db, channel_id=channel_id, channel=channel)
    if _chf is not None:
        query = query.filter(_chf)
    # Video type: prefer VideoType id (resolved to name), normalised legacy string fallback.
    _vtf = pc.video_type_filter(db, video_type_id=video_type_id, video_type=video_type)
    if _vtf is not None:
        query = query.filter(_vtf)
    # Thumbnail state filter (independent of the lifecycle status filter): pending / assigned /
    # review / changes / done. "Has a thumbnail" matches the card logic EXACTLY — a thumbnail can
    # live in VideoTask.thumbnail_b64 (PM uploaded directly), VideoTask.thumbnail_link, OR an
    # approved GraphicsTask.thumbnail_url. Pending = genuinely nothing yet.
    _tb = (thumb or "").strip().lower()
    if _tb:
        _THUMB_STAGE = ["approved", "editor_assigned", "editing", "editing_paused",
                        "editing_done", "qc_pending", "qc_changes", "ready_for_youtube"]
        # task HAS a usable thumbnail already (any source)
        _has_b64  = and_(VideoTask.thumbnail_b64 != None, VideoTask.thumbnail_b64 != "")   # noqa: E711
        _has_link = and_(VideoTask.thumbnail_link != None, VideoTask.thumbnail_link != "")  # noqa: E711
        _gfx_done_sub = db.query(GraphicsTask.task_id).filter(GraphicsTask.status == "approved")
        _has_thumb = or_(_has_b64, _has_link, VideoTask.id.in_(_gfx_done_sub))
        # any graphics activity at all (assigned to a designer OR a row past 'new')
        _gfx_any_sub = db.query(GraphicsTask.task_id).filter(
            or_(GraphicsTask.graphics_id != None,                                          # noqa: E711
                GraphicsTask.status.in_(["in_progress", "submitted", "changes", "approved"])))
        if _tb == "pending":
            # thumbnail-stage video, NO thumbnail yet, NO graphics assigned/started
            query = query.filter(
                or_(VideoTask.lifecycle.in_(_THUMB_STAGE),
                    and_(or_(VideoTask.lifecycle == None, VideoTask.lifecycle == ""),      # noqa: E711
                         VideoTask.status == "approved")),
                ~_has_thumb,
                ~VideoTask.id.in_(_gfx_any_sub))
        elif _tb == "assigned":
            _sub = db.query(GraphicsTask.task_id).filter(
                GraphicsTask.graphics_id != None,                                          # noqa: E711
                GraphicsTask.status.in_(["new", "in_progress"]))
            query = query.filter(VideoTask.id.in_(_sub), ~_has_thumb)
        elif _tb == "review":
            _sub = db.query(GraphicsTask.task_id).filter(GraphicsTask.status == "submitted")
            query = query.filter(VideoTask.id.in_(_sub))
        elif _tb == "changes":
            _sub = db.query(GraphicsTask.task_id).filter(GraphicsTask.status == "changes")
            query = query.filter(VideoTask.id.in_(_sub))
        elif _tb == "done":
            query = query.filter(_has_thumb)
    # "All Status" now means ALL — including uploaded/completed (the count bar + total make the
    # full pipeline navigable). Earlier this view hid uploaded/completed, so selecting a teacher
    # on All Status dropped their published videos; that exclusion is removed.
    if status == "thumb_changes":
        # Thumbnail Changes section — jin thumbnails ko PM ne changes ke liye wapas bheja.
        _csub = db.query(GraphicsTask.task_id).filter(GraphicsTask.status == "changes")
        query = query.filter(VideoTask.id.in_(_csub))
        status = ""
    if status == "thumb_review":
        # Thumbnail Review section — jin tasks ke thumbnail graphics designer ne submit kiye,
        # wo PM ke review ke liye. (Graphics status = submitted.)
        _tsub = db.query(GraphicsTask.task_id).filter(GraphicsTask.status == "submitted")
        query = query.filter(VideoTask.id.in_(_tsub))
        status = ""
    # NOTE: the selected status is applied AFTER every other (non-status) filter below, so the
    # per-status count bar can be computed from the same fully-filtered base.
    if creator_type:
        if creator_type == "youtuber":
            # Bulletproof: creator_type ya youtuber_id — dono me se koi bhi youtuber ho to YouTuber
            # Tasks section me dikhe (kisi task ka creator_type kharab ho tab bhi gayab na ho).
            query = query.filter(or_(VideoTask.creator_type == "youtuber",
                                     VideoTask.youtuber_id != None))
        else:
            query = query.filter(VideoTask.creator_type == creator_type,
                                 VideoTask.youtuber_id == None)
    if editor_id:
        query = query.filter(VideoTask.editor_id == editor_id)
    if graphics_id:
        query = query.filter(VideoTask.graphics_id == graphics_id)
    if priority:
        query = query.filter(VideoTask.priority == priority)
    if q:
        # Expanded search: title / ref / subject / channel / type / series, PLUS people by
        # name — teacher (primary + collaborator), editor and graphics. Name->id resolved via
        # small subqueries; all OR-combined into one clause.
        qq = q.strip()
        like = "%" + qq + "%"
        conds = [VideoTask.title.like(like), VideoTask.ref_code.like(like),
                 VideoTask.subject.like(like), VideoTask.channel_name.like(like),
                 VideoTask.video_type.like(like), VideoTask.series_name.like(like)]
        try:
            _tp_ids = [r[0] for r in db.query(TeacherProfile.id)
                       .join(User, User.id == TeacherProfile.user_id)
                       .filter(User.name.like(like)).limit(30).all()]
            for _tid in _tp_ids:
                _tf2 = pc.teacher_filter(_tid)      # primary + collaborator, boundary-safe
                if _tf2 is not None:
                    conds.append(_tf2)
        except Exception:
            pass
        try:
            _ps_ids = [r[0] for r in db.query(ProductionStaffProfile.id)
                       .join(User, User.id == ProductionStaffProfile.user_id)
                       .filter(User.name.like(like)).limit(30).all()]
            if _ps_ids:
                conds.append(VideoTask.editor_id.in_(_ps_ids))
                conds.append(VideoTask.graphics_id.in_(_ps_ids))
        except Exception:
            pass
        query = query.filter(or_(*conds))
    if deadline in ("overdue", "today", "week", "none"):
        query = query.filter(pc.pm_deadline_filter(deadline, ist_now()))
    # Date-wise master filter (Created / Deadline / Upload / Editing Done) × (Today / Yesterday
    # / Weekly / Monthly / Custom). IST-correct per column storage. Independent of deadline-state.
    for _dc in pc.date_range_clauses(date_field, date_range, date_from, date_to):
        query = query.filter(_dc)
    manager = None
    if yt_manager and creator_type == "youtuber":
        query, manager, series_meta = _yt_manager_scope(
            query, yt_search, yt_creator, yt_channel, yt_type, yt_status, yt_bucket)
    # One aggregate snapshot for all counts. A process cache used to mix thumbnail
    # review/changes with the main list and show stale totals after edits.
    from sqlalchemy import case
    keys = ["shoot_pending", "pm_review", "approved", "editor_assigned", "editing",
            "qc_pending", "ready_for_youtube", "uploaded", "changes_required"]
    counts = [func.count(case((pc.stage_filter(k), 1))) for k in keys]
    snapshot = query.with_entities(func.count(VideoTask.id), *counts).one()
    _counts_total, _counts = snapshot[0], dict(zip(keys, snapshot[1:]))
    _sf = pc.stage_filter(status)
    total = _counts_total
    if _sf is not None:
        query = query.filter(_sf)
        total = _counts[status] if status in _counts else query.with_entities(func.count(VideoTask.id)).scalar()
    page_query = (query.order_by(VideoTask.updated_at.desc(), VideoTask.id.desc())
                  .offset((page-1)*size).limit(size))
    if board:
        from sqlalchemy.orm import load_only
        t = VideoTask
        page_query = page_query.options(load_only(t.id, t.title, t.ref_code, t.created_at, t.lifecycle,
            t.creator_type, t.youtube_url, t.thumbnail_link, t.thumbnail_required, t.series_name))
    rows, urls = pc.pm_card_rows(pc.pm_card_query(page_query).all())
    ids = [t.id for t in rows]
    if manager is not None:
        names = {(t.series_name or "").strip() for t in rows} - {""}
        manager["series"] = []
        if names:
            creator_name, metrics = series_meta
            series = func.trim(VideoTask.series_name)
            grouped = (query.with_entities(series, creator_name, metrics[0], metrics[1], metrics[-1])
                       .filter(series.in_(names)).group_by(series, creator_name).all())
            manager["series"] = [dict(name=s, creator=c, total=n, done=d, over=o)
                                 for s, c, n, d, o in grouped]
    if board:
        g, sp = GraphicsTask, ProductionStaffProfile
        designs = {r.task_id: r for r in db.query(g.task_id, g.graphics_id, g.status, g.thumbnail_url,
                   g.reference_image, g.thumbnail_candidates, g.quality_rating, User.name)
                   .outerjoin(sp, sp.id == g.graphics_id).outerjoin(User, User.id == sp.user_id)
                   .filter(g.task_id.in_(ids))} if ids else {}
        _outs = []
        for t in rows:
            design = designs.get(t.id)
            _outs.append({"id": t.id, "title": t.title or "", "ref_code": t.ref_code or pc.ensure_ref_code(t),
                          "lifecycle": t.lifecycle or "", "creator_type": t.creator_type or "teacher",
                          "thumbnail": pc._resolve_thumb(t, design, urls), "youtube_url": t.youtube_url or "",
                          "thumbnail_required": bool(t.thumbnail_required),
                          "graphics": {"graphics_id": design.graphics_id if design else None,
                                       "graphics_name": (design.name or "") if design else "",
                                       "status": design.status if design else "new",
                                       "thumbnail_url": design.thumbnail_url if design else "",
                                       "reference_image": design.reference_image if design else "",
                                       "thumbnail_candidates": pc._json_list(design.thumbnail_candidates) if design else [],
                                       "quality_rating": design.quality_rating if design else None}})
    else:
        _outs = pc.pm_list_cards(db, rows, urls, viewer_id=getattr(me, "id", 0))
    _has_more = (page * size) < total
    return {"total": total, "page": page, "size": size, "page_size": size,
            "has_more": _has_more, "returned": len(_outs), "tasks": _outs,
            "counts": _counts, "counts_total": _counts_total,
            **({"yt_manager": manager} if manager is not None else {})}


@router.get("/tasks/{tid}/comments")
def pm_task_comments(tid: int, audience: str = "", db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from video_tasks import _vtc_list_v, _vtc_mark_read, _chat_touch, _chat_other_presence
    _aud = (audience or "creator")
    _vtc_mark_read(db, me, tid, _aud)
    _chat_touch(db, me, tid, _aud)
    return {"comments": _vtc_list_v(db, tid, (audience or None), getattr(me, "id", None)),
            "presence": _chat_other_presence(db, getattr(me, "id", None), tid, _aud)}

@router.get("/tasks/{tid}/party-tasks")
def pm_party_tasks(tid: int, audience: str = "", db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from video_tasks import _chat_party_tasks
    return {"tasks": _chat_party_tasks(db, tid, (audience or "creator"))}


@router.get("/review-alerts")
def pm_review_alerts(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Edited videos where a TEACHER requested changes — drives the PM/Admin dashboard popup."""
    rows = (db.query(VideoTask.id, VideoTask.title, VideoTask.teacher_reviewer_name, User.name)
            .outerjoin(ProductionStaffProfile, ProductionStaffProfile.id == VideoTask.editor_id)
            .outerjoin(User, User.id == ProductionStaffProfile.user_id).filter(
        VideoTask.cancelled == False,
        VideoTask.teacher_review_status == "changes",
        VideoTask.lifecycle.in_(["qc_pending", "qc_changes"])).all())
    out = [{"id": t.id, "title": t.title or "",
            "teacher_reviewer_name": (getattr(t, "teacher_reviewer_name", "") or ""),
            "editor_name": t.name or ""} for t in rows]
    return {"alerts": out}


@router.post("/heartbeat")
def pm_heartbeat(payload: dict = Body(default={}), db: Session = Depends(get_db),
                 me=Depends(get_pm_or_admin)):
    pc.touch_session(db, me, (payload or {}).get("page"), bool((payload or {}).get("active")))
    from video_tasks import _chat_touch_global
    _chat_touch_global(db, me)
    return {"ok": True}


@router.get("/chat/inbox")
def pm_chat_inbox(db: Session = Depends(get_db), me=Depends(get_pm_or_admin), compact: bool = False):
    """Manager oversight inbox — every task chat thread (teacher/editor/graphics)."""
    from video_tasks import _chat_inbox, _chat_touch_global
    _chat_touch_global(db, me)
    return {"conversations": _chat_inbox(db, me, "manager", pm_summary=compact)}


@router.post("/tasks/{tid}/chat-ping")
def pm_chat_ping(tid: int, audience: str = "", payload: dict = Body(default={}), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from video_tasks import _chat_touch, _chat_other_presence
    _aud = (audience or (payload or {}).get("audience") or "creator")
    _chat_touch(db, me, tid, _aud, typing=bool((payload or {}).get("typing")))
    return {"presence": _chat_other_presence(db, getattr(me, "id", None), tid, _aud)}


@router.post("/tasks/{tid}/comments")
def pm_task_comment_add(tid: int, payload: dict = Body(...),
                        db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from video_tasks import _vtc_add, _vtc_out
    t = _task(db, tid)
    _att = ""
    _url_att = (payload.get("attachment_url") or "").strip()
    if _url_att:
        _att = _url_att  # already-hosted image (e.g. an existing thumbnail) — no re-upload
    _imgs = [] if _att else (payload.get("images") or ([payload.get("attachment")] if payload.get("attachment") else []))
    if _imgs:
        try:
            urls = pc.save_images(db, t, _imgs[:1], "chat", None, me, return_urls=True) or []
            if urls:
                _att = urls[0]
        except Exception:
            _att = ""
    _aud = (payload.get("audience") or "creator").strip().lower()
    if _aud not in ("creator", "internal", "editor", "te_ed", "te_gf", "ed_gf", "review"):
        _aud = "creator"
    _crole = "admin" if getattr(me, "role", "") == "admin" else "production_manager"
    c = _vtc_add(db, tid, me, payload.get("message"), _crole, _att, _aud, ref_task_id=payload.get("ref_task_id"))
    from video_tasks import _chat_touch as _ct0
    try: _ct0(db, me, tid, _aud, typing=False)
    except Exception: pass
    if not c:
        raise HTTPException(400, "Message cannot be empty")
    if _aud in ("te_ed", "te_gf", "ed_gf"):
        # Manager stepping into a direct-pair thread (oversight) — notify both pair members.
        try:
            from video_tasks import _pair_members
            for oid in _pair_members(db, tid, _aud, getattr(me, "id", None)):
                pc.notify(db, oid, "Manager messaged on a video",
                          f'{getattr(me, "name", "Manager")} on "{t.title}": {c.message[:110]}',
                          "pair_chat", link=str(tid))
        except Exception:
            pass
        db.commit()
        return {"ok": True, "comment": _vtc_out(db, c)}
    if _aud == "editor":
        # PM <-> Editor thread — notify the assigned editor.
        try:
            from models import ProductionStaffProfile
            if t.editor_id:
                sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
                if sp and sp.user_id:
                    pc.notify(db, sp.user_id, "PM messaged you on a video",
                              f'{getattr(me, "name", "PM")} on "{t.title}": {c.message[:110]}',
                              "editor_chat", link=str(tid))
        except Exception:
            pass
        db.commit()
        return {"ok": True, "comment": _vtc_out(db, c)}
    if _aud == "review":
        # Teacher <-> Editor review thread (PM/admin oversight) — notify editor AND teachers.
        try:
            from models import ProductionStaffProfile, TeacherProfile as _TP
            from video_tasks import _collab_all_ids as _cai
            if t.editor_id:
                sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
                if sp and sp.user_id:
                    pc.notify(db, sp.user_id, "Message on video review",
                              f'{getattr(me, "name", "PM")} on "{t.title}": {c.message[:110]}',
                              "video_review", link=str(tid))
            for teach_id in _cai(t):
                tp = db.query(_TP).filter(_TP.id == teach_id).first()
                if tp and tp.user_id:
                    pc.notify(db, tp.user_id, "Message on your video review",
                              f'{getattr(me, "name", "PM")} on "{t.title}": {c.message[:110]}',
                              "video_review", link=str(tid))
        except Exception:
            pass
        db.commit()
        return {"ok": True, "comment": _vtc_out(db, c)}
    if _aud == "internal":
        # Internal thumbnail chat — notify the graphics designer, NOT the teacher.
        try:
            from models import GraphicsTask, ProductionStaffProfile
            g = db.query(GraphicsTask).filter(GraphicsTask.task_id == tid).first()
            if g and g.graphics_id:
                sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == g.graphics_id).first()
                if sp and sp.user_id:
                    pc.notify(db, sp.user_id, "PM replied on thumbnail",
                              f'{getattr(me, "name", "PM")} on "{t.title}": {c.message[:110]}',
                              "gfx_chat", link=str(tid))
        except Exception:
            pass
        db.commit()
        return {"ok": True, "comment": _vtc_out(db, c)}
    # creator thread → notify the creator (and collaborators)
    try:
        from video_tasks import _collab_all_ids as _cai
        from models import TeacherProfile as _TP
        for teach_id in _cai(t):
            tp = db.query(_TP).filter(_TP.id == teach_id).first()
            if tp and tp.user_id:
                pc.notify(db, tp.user_id, "Manager replied on your video task",
                          f'Message on "{t.title}": {c.message[:120]}', "video_task", link=str(tid))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "comment": _vtc_out(db, c)}


@router.post("/tasks/{tid}/submit-link")
def pm_submit_link(tid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                   me=Depends(get_pm_or_admin)):
    """PM/Admin urgent case me creator (teacher/youtuber) ka drive link khud submit kar sakta hai
    (jab WhatsApp pe link aa jaata hai). Attribution card pe dikhta hai."""
    t = _task(db, tid)
    link = (payload.get("drive_link") or payload.get("link") or "").strip()
    if not link:
        raise HTTPException(400, "A Drive link is required")
    lc = (t.lifecycle or ""); stt = (t.status or "")
    awaiting = (lc in ("creator_assigned", "creator_working", "changes_required", "reshoot_required")) \
        or ((not lc) and stt in ("assigned", "reshoot", "rejected", ""))
    if not awaiting:
        raise HTTPException(400, "This video is not awaiting submission anymore.")
    role = "admin" if getattr(me, "role", "") == "admin" else "production_manager"
    pc.submit_creator_link(db, t, link, actor_name=(getattr(me, "name", "") or role), actor_role=role)
    # OPTIONAL creative brief authored BY the PM/Admin (clearly attributed; never faked as the teacher)
    try:
        _cbp = payload.get("creative_brief")
        if _cbp:
            pc.attach_creative_brief(db, "task", t.id, None, me, role, _cbp, task_for_timeline=t,
                                     editor_started=pc.creative_editor_started_task(t),
                                     editor_staff_id=getattr(t, "editor_id", None), title=(t.title or ""))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "on_time": t.on_time, "lifecycle": t.lifecycle,
            "submitted_by_name": t.submitted_by_name or "", "submitted_by_role": t.submitted_by_role or ""}


@router.get("/tasks/{tid}")
def pm_task_detail(tid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    pair = pc.pm_card_query(db.query(VideoTask).filter(VideoTask.id == tid), light=False).first()
    if not pair:
        raise HTTPException(status_code=404, detail="Task not found")
    rows, urls = pc.pm_card_rows([pair])
    t = rows[0]
    cards = pc.prefetch_task_cards(db, rows, detail=True)
    g = cards["graphics"].get(t.id)
    out = pc.task_out(db, t, g=g, timeline=True, thumb_map=urls, prefetch=cards,
                      comment_count=pc.comment_count_map(db, [tid]).get(tid, 0))
    out["review_token"] = thumbnail_review_token(g)
    # single-item view: attach the editor's photo so the recording-feedback modal shows the avatar
    try:
        if out.get("recording_feedback"):
            pc.recording_feedback_enrich_editor(db, out["recording_feedback"])
    except Exception:
        pass
    # collab info for the edit modal (pre-checks collaborators)
    try:
        from video_tasks import (_collab_all_ids as _cai, _collab_vmap as _cvm,
                                  _collab_extra_ids as _cei)
        allids = _cai(t)
        vmap = _cvm(t)
        out["is_collab"] = len(allids) > 1
        out["collab_teacher_ids"] = _cei(t)
        out["collaborators"] = [{"id": i, "name": cards["teacher"].get(i, ""),
                                 "verified": bool(vmap.get(str(i))),
                                 "primary": (i == t.teacher_id)} for i in allids]
    except Exception:
        pass
    out["thumbnail_required"] = bool(getattr(t, "thumbnail_required", False))
    out["graphics_id"] = getattr(t, "graphics_id", None)
    out["editor_id"] = getattr(t, "editor_id", None)
    # creator ids so the edit wizard can pre-select the teacher / youtuber
    out["teacher_id"] = getattr(t, "teacher_id", None)
    out["youtuber_id"] = getattr(t, "youtuber_id", None)
    return out


# ============================================================ CREATE TASK
@router.get("/youtuber-targets")
def prod_youtuber_targets(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Per-youtuber monthly target + is-mahine kitne publish hue (progress)."""
    now = datetime.utcnow()
    month_start = datetime(now.year, now.month, 1)
    out = []
    from sqlalchemy import case
    V, Y = VideoTask, YouTuberProfile
    # Published and active deliberately use different cancellation rules.
    counts = db.query(
        V.youtuber_id,
        func.count(case((V.published_at >= month_start, 1))).label("done"),
        func.count(case((and_(~V.lifecycle.in_(["uploaded", "completed"]),
                              V.cancelled == False), 1))).label("active")
    ).filter(V.creator_type == "youtuber").group_by(V.youtuber_id).subquery()
    for yp in (db.query(Y.id, Y.monthly_target, User.name, counts.c.done, counts.c.active)
               .outerjoin(User, User.id == Y.user_id)
               .outerjoin(counts, counts.c.youtuber_id == Y.id).filter(Y.is_active == True)):
        done, active = yp.done or 0, yp.active or 0
        tgt = int(getattr(yp, "monthly_target", 0) or 0)
        pct = round(100.0 * done / tgt) if tgt else 0
        out.append({"id": yp.id, "name": yp.name or "",
                    "target": tgt, "done_this_month": done, "active": active,
                    "pct": pct, "met": bool(tgt and done >= tgt)})
    out.sort(key=lambda x: (-(x["target"] > 0), -x["pct"], -x["done_this_month"]))
    return {"month": month_start.strftime("%B %Y"), "youtubers": out}


@router.post("/youtuber-target")
def prod_set_youtuber_target(payload: dict = Body(...), db: Session = Depends(get_db),
                             me=Depends(get_pm_or_admin)):
    yid = int(payload.get("youtuber_id") or 0)
    yp = db.query(YouTuberProfile).filter(YouTuberProfile.id == yid).first()
    if not yp:
        raise HTTPException(404, "YouTuber not found")
    try:
        tgt = max(0, min(500, int(payload.get("target") or 0)))
    except Exception:
        tgt = 0
    yp.monthly_target = tgt
    db.commit()
    return {"ok": True, "youtuber_id": yid, "target": tgt}


@router.post("/youtuber-series")
def prod_create_youtuber_series(payload: dict = Body(...), db: Session = Depends(get_db),
                                me=Depends(get_pm_or_admin)):
    """Assign a SERIES/BATCH of videos to one youtuber. Each video becomes a normal
    single-video task (apna lifecycle), sabhi ek shared series_name ke andar group hote hain.
    YouTuber ke liye chapters nahi — bas series."""
    import re as _re
    series = (payload.get("series_name") or "").strip()
    if not series:
        raise HTTPException(400, "A series name is required")
    yid = int(payload.get("youtuber_id") or 0)
    yp = db.query(YouTuberProfile).filter(YouTuberProfile.id == yid).first()
    if not yp:
        raise HTTPException(400, "Valid youtuber_id required")
    vids, seen = [], set()
    for it in (payload.get("videos") or []):
        s = _re.sub(r"\s+", " ", str(it or "")).strip()
        if s and s.lower() not in seen:
            seen.add(s.lower()); vids.append(s[:300])
        if len(vids) >= 50:
            break
    if not vids:
        raise HTTPException(400, "Add at least one video title")
    channel = (payload.get("channel_name") or "").strip()
    vtype = (payload.get("video_type") or "").strip()
    streaming = (payload.get("streaming") or "").strip()
    priority = (payload.get("priority") or "normal").strip()
    remarks = (payload.get("remarks") or "").strip()
    reference = (payload.get("reference") or "").strip()
    appr = payload.get("approval_required")
    deadline = None
    dls = (payload.get("deadline") or "").strip()
    if dls:
        try:
            deadline = datetime.fromisoformat(dls.replace("Z", ""))
        except Exception:
            deadline = None
    created = []
    for title in vids:
        t = VideoTask(title=title, creator_type="youtuber", youtuber_id=yid,
                      series_name=series, channel_name=channel, video_type=vtype,
                      streaming=streaming, priority=priority, remarks=remarks,
                      reference=reference, proposed_by="admin", status="assigned",
                      deadline=deadline)
        if appr is not None:
            t.approval_required = bool(appr)
        db.add(t); db.flush()
        try:
            pc.ensure_ref_code(t)
        except Exception:
            pass
        pc.set_state(db, t, "creator_assigned", actor=me, event="task_created")
        pc.log_event(db, t, me, "creator_assigned", new_state="creator_assigned")
        created.append(t.id)
    try:
        if yp.user_id:
            pc.notify(db, yp.user_id, "New Series — %s" % series,
                      'You have been assigned a new series: "%s" (%d videos). Check My Tasks.'
                      % (series, len(created)), "video_task")
    except Exception:
        pass
    db.commit()
    return {"ok": True, "series": series, "count": len(created), "ids": created}


def _apply_upload_done(db, t, payload, me):
    """Assign Work / Edit Task ke 'Upload' section ka handler.
    Agar video already edit + YouTube pe live hai (video_status=='done') to seedha publish:
    lifecycle -> uploaded, live views fetch, aur jis editor ne edit kiya usko credit + rating.
    Returns True agar upload-done apply hua (warna normal flow chalta rahe)."""
    vs = (payload.get("video_status") or "").strip().lower()
    if vs != "done":
        return False
    url = (payload.get("youtube_url") or "").strip()
    if not url:
        return False
    from video_tasks import _yt_extract_id, _yt_get_key, _yt_fetch_views
    vid = _yt_extract_id(url)
    if not vid:
        raise HTTPException(400, "Could not read a valid YouTube video id from that URL")
    # editor who actually edited this video (credit) — optional, overrides assigned editor
    try:
        ueid = int(payload.get("upload_editor_id") or 0)
    except Exception:
        ueid = 0
    if ueid:
        ep = db.query(ProductionStaffProfile).filter(
            ProductionStaffProfile.id == ueid,
            ProductionStaffProfile.staff_role == "editor").first()
        if ep:
            t.editor_id = ueid
    # IDEMPOTENCY: har edit par video_status='done' + wahi prefilled URL dubara aata hai.
    # Agar video pehle se isi URL par LIVE hai to publish ke side-effects (timeline event,
    # editor/creator notification, views re-fetch) DOBARA mat chalao -> warna har unrelated
    # edit par editor ko "your video is live" spam jaata aur timeline me duplicate events bante.
    _url_changed = ((t.youtube_url or "").strip() != url)
    _was_live = ((t.lifecycle or "") in ("uploaded", "completed")) and bool((t.youtube_url or "").strip())
    _fresh_publish = _url_changed or not _was_live
    # editor rating (optional) — idempotent assignment, safe to re-apply
    try:
        rt = int(payload.get("upload_rating") or 0)
    except Exception:
        rt = 0
    if rt and 1 <= rt <= 5:
        t.quality_rating = rt
    t.youtube_url = url
    t.yt_video_id = vid
    if not _fresh_publish:
        # already live on the same link — lifecycle ensure karo, baaki kuch mat chhedo
        if (t.lifecycle or "") not in ("uploaded", "completed"):
            pc.set_state(db, t, "uploaded", actor=me, event="youtube_link_added", force=True)
        return True
    # ---- genuine publish (naya link ya pehli baar) ----
    t.published_at = datetime.utcnow()
    # Uploaded video ka "upload date" = actual publish date (IST-local), automatic. PM ko ab
    # manually set karne ki zaroorat nahi — jo publish hua wahi upload date.
    t.upload_date = t.published_at + timedelta(hours=5, minutes=30)
    pc.set_state(db, t, "uploaded", actor=me, event="youtube_link_added", force=True)
    pc.log_event(db, t, me, "uploaded", new_state="uploaded")
    # notify editor + (youtuber) creator that it's live
    try:
        if t.editor_id:
            ed = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
            if ed and ed.user_id:
                _msg = f'"{t.title}" you edited is now live on YouTube.'
                if rt:
                    _msg += " Rated %d/5." % rt
                pc.notify(db, ed.user_id, "Your video is live", _msg,
                          "appreciation" if (rt or 0) >= 4 else "video_task", link=str(t.id))
        if (t.creator_type or "") == "youtuber" and t.youtuber_id:
            yp = db.query(YouTuberProfile).filter(YouTuberProfile.id == t.youtuber_id).first()
            if yp and yp.user_id:
                pc.notify(db, yp.user_id, "Your video is live",
                          f'"{t.title}" was uploaded to YouTube.', "video_request", link=str(t.id))
    except Exception:
        pass
    # AUTO: teacher ke sabhi students ko published YouTube link turant bhej do (sirf ek baar)
    try:
        if not bool(getattr(t, "students_notified", False)):
            _n = auto_notify_students_video(db, t.teacher_id, t.youtube_url, t.title,
                                            t.channel_name or "", actor_id=getattr(me, "id", None))
            t.students_notified = True
            try:
                pc.log_event(db, t, me, "auto_sent_to_students",
                             meta={"note": "Auto-sent to %d student%s" % (_n, "" if _n == 1 else "s")})
            except Exception:
                pass
    except Exception:
        pass
    # initial live views (best-effort)
    try:
        key = _yt_get_key(db)
        got = _yt_fetch_views([vid], key)
        if vid in got:
            t.yt_views = got[vid]
            t.yt_views_at = datetime.utcnow()
    except Exception:
        pass
    return True


def _apply_editing_done(db, t, payload, me):
    """Assign Work ka 'Editor' section: agar video PEHLE SE edit ho chuki hai
    (editing_status=='done') to poora editor flow (start/submit/QC) skip karke seedha
    READY FOR YOUTUBE. Edited video ka link store hota hai, jis editor ne edit kiya (optional)
    usko credit + rating milti hai, aur usko notify hota hai. Editor ke portal par ye video
    Ready-for-YouTube me dikhti hai — koi 'Start Editing' button NAHI. Teacher/graphics ko bhi
    kuch nahi karna (ye stage unke action se aage hai).
    Returns True agar editing-done apply hua (warna normal flow chalta rahe)."""
    # Upload-done (already live) alag path hai aur wo jeetta hai.
    if (payload.get("video_status") or "").strip().lower() == "done":
        return False
    es = (payload.get("editing_status") or "").strip().lower()
    if es != "done":
        return False
    link = (payload.get("edited_link") or payload.get("edited_video_url") or "").strip()
    if not link:
        raise HTTPException(400, "Paste the edited video link (or switch to 'Editing pending')")
    # jis editor ne edit kiya — optional credit (editor step ka editor_id, ya alag field)
    try:
        eid = int(payload.get("editor_id") or payload.get("edit_editor_id") or 0)
    except Exception:
        eid = 0
    if eid:
        ep = db.query(ProductionStaffProfile).filter(
            ProductionStaffProfile.id == eid,
            ProductionStaffProfile.staff_role == "editor").first()
        if ep:
            t.editor_id = eid
    t.edited_link = link
    try:
        t.edited_direct = True
        t.editor_credited_by = _actor_name(me)
    except Exception:
        pass
    _now = datetime.utcnow()
    try:
        if not t.editing_started_at:
            t.editing_started_at = _now
        t.editing_done_at = _now
    except Exception:
        pass
    # optional editor rating
    try:
        rt = int(payload.get("editor_rating") or payload.get("upload_rating") or 0)
    except Exception:
        rt = 0
    if rt and 1 <= rt <= 5:
        t.quality_rating = rt
    # editing + QC satisfied (PM ne already-edited video di) -> seedha ready for youtube
    pc.set_state(db, t, "ready_for_youtube", actor=me, event="editor_credited", force=True)
    try:
        pc.log_event(db, t, me, "edited_direct", new_state="ready_for_youtube",
                     meta={"note": "Already-edited video credited directly by production manager"
                           + ((" (rated %d/5)" % rt) if rt else "")})
    except Exception:
        pass
    # credited editor ko notify — Ready-for-YouTube me dikhega, start button nahi, rating mil jaayegi
    try:
        if t.editor_id:
            ed = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
            if ed and ed.user_id:
                _m = f'"{t.title}" is marked already edited and is now Ready for YouTube.'
                if rt:
                    _m += " Rated %d/5." % rt
                pc.notify(db, ed.user_id, "Edit credited",
                          _m, "appreciation" if (rt or 0) >= 4 else "editor_task", link=str(t.id))
    except Exception:
        pass
    return True


@router.post("/tasks")
def pm_create_task(payload: dict = Body(...), db: Session = Depends(get_db),
                   me=Depends(get_pm_or_admin)):
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "A title is required")
    ctype = (payload.get("creator_type") or "teacher").strip().lower()
    if ctype not in ("teacher", "youtuber", "editor"):
        raise HTTPException(400, "creator_type must be teacher, youtuber or editor")
    # Already-edited video? (Editor step -> "Editing done"). Tab creator/editor ko "naya task"
    # notify mat karo — video to pehle se ban chuki hai; _apply_editing_done seedha ready_for_youtube
    # pe le jaata hai aur credited editor ko apni alag (rating wali) notification bhejta hai.
    _editing_done = ((payload.get("editing_status") or "").strip().lower() == "done"
                     and (payload.get("video_status") or "").strip().lower() != "done")
    t = VideoTask(title=title, creator_type=ctype,
                  subject=(payload.get("subject") or "").strip(),
                  video_type=(payload.get("video_type") or "").strip(),
                  channel_name=(payload.get("channel_name") or "").strip(),
                  streaming=(payload.get("streaming") or "").strip(),
                  reference=(payload.get("reference") or "").strip(),
                  reference_video=(payload.get("reference_video") or "").strip(),
                  remarks=(payload.get("remarks") or "").strip(),
                  priority=(payload.get("priority") or "normal").strip(),
                  proposed_by="admin", status="assigned")
    if payload.get("approval_required") is not None:
        t.approval_required = bool(payload.get("approval_required"))
    # deadline
    dl = (payload.get("deadline") or "").strip()
    if dl:
        try:
            t.deadline = datetime.fromisoformat(dl.replace("Z", ""))
        except Exception:
            pass
    # creator
    if ctype == "teacher":
        tid = int(payload.get("teacher_id") or 0)
        if not tid or not db.query(TeacherProfile).filter(TeacherProfile.id == tid).first():
            raise HTTPException(400, "Valid teacher_id required")
        t.teacher_id = tid
        # optional collaborators (multi-teacher video)
        import json as _jc
        collab = []
        for x in (payload.get("collab_teacher_ids") or []):
            try:
                xi = int(x)
            except Exception:
                continue
            if xi and xi != tid and xi not in collab and db.query(TeacherProfile).filter(TeacherProfile.id == xi).first():
                collab.append(xi)
        if collab:
            try:
                t.collab_teacher_ids = _jc.dumps(collab)
            except Exception:
                pass
    elif ctype == "editor":
        # Direct-to-editor task (trailer etc.) — NO shooting. The chosen editor is the "creator";
        # it starts at editor_assigned so the editor can Start Editing right away.
        _eid = int(payload.get("editor_id") or 0)
        _ep = db.query(ProductionStaffProfile).filter(
            ProductionStaffProfile.id == _eid,
            ProductionStaffProfile.staff_role == "editor").first()
        if not _ep:
            raise HTTPException(400, "Valid editor_id required for a direct editing task")
        t.editor_id = _eid
    else:
        yid = int(payload.get("youtuber_id") or 0)
        yp = db.query(YouTuberProfile).filter(YouTuberProfile.id == yid).first()
        if not yp:
            raise HTTPException(400, "Valid youtuber_id required")
        t.youtuber_id = yid
    db.add(t)
    db.flush()
    pc.ensure_ref_code(t)
    # thumbnail requirement + optional pre-assignment of graphics designer and editor
    t.thumbnail_required = bool(payload.get("thumbnail_required"))
    try:
        gid = int(payload.get("graphics_id") or 0)
    except Exception:
        gid = 0
    if t.thumbnail_required and gid:
        gp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == gid,
                                                     ProductionStaffProfile.staff_role == "graphics").first()
        if gp:
            g = GraphicsTask(task_id=None, graphics_id=gid, status="new",
                             priority=(payload.get("priority") or "normal"))
            # will be linked after flush; set fk once task has id
            t.graphics_id = gid
    try:
        eid = int(payload.get("editor_id") or 0)
    except Exception:
        eid = 0
    if eid:
        ep = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == eid,
                                                     ProductionStaffProfile.staff_role == "editor").first()
        if ep:
            t.editor_id = eid
    # collab editors (2 editors on an urgent video) — additional editor ids beyond the primary
    import json as _jce
    _ced = []
    for x in (payload.get("collab_editor_ids") or []):
        try:
            xi = int(x)
        except Exception:
            continue
        if xi and xi != t.editor_id and xi not in _ced and db.query(ProductionStaffProfile).filter(
                ProductionStaffProfile.id == xi, ProductionStaffProfile.staff_role == "editor").first():
            _ced.append(xi)
    if _ced:
        try:
            t.collab_editor_ids = _jce.dumps(_ced)
        except Exception:
            pass
    # editor ke liye alag deadline + instructions + reference (Assign Work "Editor" section)
    _edl = (payload.get("editor_deadline") or "").strip()
    if _edl:
        try:
            t.editor_deadline = datetime.fromisoformat(_edl.replace("Z", ""))
        except Exception:
            pass
    _ein = (payload.get("editor_instructions") or "").strip()
    if _ein:
        t.editor_instructions = _ein
    _eref = (payload.get("editor_reference") or "").strip()
    if _eref:
        t.editor_reference = _eref
    if ctype == "editor" and not _editing_done:
        # Direct editing task: koi shoot / creator-review nahi — editor abhi se edit shuru kar sakta hai.
        pc.set_state(db, t, "editor_assigned", actor=me, event="editor_assigned", force=True)
        pc.log_event(db, t, me, "editor_assigned", new_state="editor_assigned")
    else:
        pc.set_state(db, t, "creator_assigned", actor=me, event="task_created")
        pc.log_event(db, t, me, "creator_assigned", new_state="creator_assigned")
    db.flush()
    # create the graphics sub-task now that the task has an id, and notify the designer
    if t.thumbnail_required and t.graphics_id:
        gp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.graphics_id).first()
        existing = db.query(GraphicsTask).filter(GraphicsTask.task_id == t.id).first()
        if not existing:
            g = GraphicsTask(task_id=t.id, graphics_id=t.graphics_id, status="new",
                             priority=(payload.get("priority") or "normal"),
                             instructions=(payload.get("graphics_instructions") or payload.get("graphics_notes") or "").strip())
            # Reference thumbnails: PM ki TYPED link(s) AUR clipboard/upload ki images -> DONO ko
            # ek hi reference_images array me merge karo. Pehle uploads typed link ko overwrite kar
            # deti thi -> graphics portal (jo reference_images padhta hai) ko link dikhta hi nahi tha.
            import json as _json
            _ref_urls = []
            # typed Drive/image link(s) — single field, but split on newline in case of multiple
            _typed = (payload.get("graphics_reference") or payload.get("reference_image") or "").strip()
            if _typed:
                for _ln in _typed.replace(",", "\n").split("\n"):
                    _ln = _ln.strip()
                    if _ln and _ln not in _ref_urls:
                        _ref_urls.append(_ln)
            # pasted / uploaded reference images -> R2
            _refups = payload.get("graphics_reference_uploads")
            if not _refups:
                _one = payload.get("graphics_reference_upload")
                _refups = [_one] if _one else []
            if _refups:
                try:
                    _rurls = pc.save_images(db, t, list(_refups), "reference", None, me, return_urls=True) or []
                    for _u in _rurls:
                        if _u and _u not in _ref_urls:
                            _ref_urls.append(_u)
                except Exception:
                    pass
            if _ref_urls:
                g.reference_image = _ref_urls[0]
                g.reference_images = _json.dumps(_ref_urls[:8])
            gdl = (payload.get("graphics_deadline") or payload.get("deadline") or "").strip()
            if gdl:
                try:
                    g.deadline = datetime.fromisoformat(gdl.replace("Z", ""))
                except Exception:
                    pass
            db.add(g)
            db.flush()
        else:
            g = existing
        # PM already has the finished thumbnail -> upload now, auto-approve, optional rating
        _upload = payload.get("thumbnail_upload")
        if _upload:
            try:
                urls = pc.save_images(db, t, [_upload], "thumbnail", None, me, return_urls=True) or []
                if urls:
                    g.thumbnail_url = urls[0]
                    t.thumbnail_link = urls[0]
            except Exception:
                pass
            g.status = "approved"
            try:
                g.submitted_at = datetime.utcnow()
            except Exception:
                pass
            _rating = payload.get("thumbnail_rating")
            if _rating:
                try:
                    g.quality_rating = int(_rating)
                except Exception:
                    pass
            pc.log_event(db, t, me, "thumbnail_approved", new_state=t.lifecycle,
                         meta={"note": "Thumbnail uploaded and auto-approved by production manager"
                               + ((" (rated %s/5)" % int(_rating)) if _rating else "")})
        if gp and gp.user_id:
            if _upload:
                pc.notify(db, gp.user_id, "Thumbnail recorded",
                          f'Your thumbnail for "{title}" was uploaded and approved.', "graphics_task", link=str(t.id))
            else:
                pc.notify(db, gp.user_id, "New Thumbnail Task",
                          f'A thumbnail has been requested for "{title}".', "graphics_task", link=str(t.id))
    if t.editor_id and not _editing_done:
        ep = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
        if ep and ep.user_id:
            if ctype == "editor":
                # direct editing task — editor abhi se edit shuru kar sakta hai
                pc.notify(db, ep.user_id, "New editing task",
                          f'"{title}" has been assigned to you to edit. Tap Start Editing to begin.',
                          "editor_task", link=str(t.id))
            else:
                pc.notify(db, ep.user_id, "You are the editor for an upcoming video",
                          f'You have been pre-assigned to edit "{title}" once it is ready.', "video_task", link=str(t.id))
    for _cei in (pc.collab_editor_ids(t) if not _editing_done else []):
        _cep = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == _cei).first()
        if _cep and _cep.user_id:
            pc.notify(db, _cep.user_id, "You are a co-editor for an upcoming video",
                      f'You have been added as a co-editor on "{title}".', "video_task", link=str(t.id))
    # notify creator (already-edited video pe creator ko "naya task" notify karne ka matlab nahi)
    if not _editing_done:
        if ctype == "teacher":
            tp = db.query(TeacherProfile).filter(TeacherProfile.id == t.teacher_id).first()
            if tp and tp.user_id:
                pc.notify(db, tp.user_id, "New Video Task", f'You have been assigned: "{title}".',
                          "video_task", link=str(t.id))
        elif ctype == "youtuber":
            yp = db.query(YouTuberProfile).filter(YouTuberProfile.id == t.youtuber_id).first()
            if yp and yp.user_id:
                pc.notify(db, yp.user_id, "New Video Request", f'A new video has been requested: "{title}".',
                          "video_request", link=str(t.id))
        # ctype == "editor": creator hi editor hai — uski "New editing task" notification upar ja chuki.
    # Upload section: agar PM/admin ne "Upload done" chuna (video already edited + live) to
    # seedha publish + editor credit/rating (editor-assign flow skip).
    try:
        _apply_upload_done(db, t, payload, me)
    except HTTPException:
        raise
    except Exception:
        pass
    # Editor section: agar "Editing done" chuna (video already edited, abhi upload nahi hui) to
    # seedha Ready for YouTube + editor credit/rating. (upload-done ho to ye no-op.)
    try:
        _apply_editing_done(db, t, payload, me)
    except HTTPException:
        raise
    except Exception:
        pass
    db.commit()
    return {"ok": True, "id": t.id, "ref_code": t.ref_code}


# ============================================================ CREATOR REVIEW
@router.post("/tasks/{tid}/approve-creator")
def approve_creator(tid: int, payload: dict = Body(default={}),
                    db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    # Legacy / admin-assigned tasks ka production lifecycle blank ho sakta hai jabki status
    # 'submitted' hota hai (card badge bhi "PM REVIEW" isi status se dikhata hai). Unhe bhi
    # approve karne do — warna production portal se approve nahi ho paate the.
    _legacy_submitted = ((t.lifecycle or "") in ("", "created", "creator_assigned", "creator_working")
                         and (t.status or "") == "submitted")
    if t.lifecycle not in ("creator_submitted", "pm_review") and not _legacy_submitted:
        raise HTTPException(400, "Task is not awaiting creator approval")
    db.add(TaskReview(task_id=t.id, kind="creator", reviewer_user_id=me.id,
                      decision="approved", remarks=(payload.get("remarks") or "")))
    pc.set_state(db, t, "approved", actor=me, event="approved")
    # editor pehle se assign hai to seedha editor_assigned — warna editor ko task dikhega hi nahi
    if t.editor_id:
        try:
            pc.set_state(db, t, "editor_assigned", actor=me, event="editor_assigned", force=True)
            ep = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
            if ep and ep.user_id:
                pc.notify(db, ep.user_id, "New editing task",
                          f'"{t.title}" is approved and ready for you to edit.', "editor_task", link=str(t.id))
        except Exception:
            pass
    _notify_creator(db, t, "Video Approved", "Your video has been approved and entered production.")
    pc.graphics_task(db, t, create=True)   # graphics can begin in parallel
    db.commit()
    return {"ok": True, "lifecycle": t.lifecycle}


@router.post("/tasks/{tid}/request-creator-changes")
def request_creator_changes(tid: int, payload: dict = Body(...),
                            db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    remarks = (payload.get("remarks") or "").strip()
    if not remarks:
        raise HTTPException(400, "Remarks are required for changes")
    t = _task(db, tid)
    old_dl, new_dl_str = _apply_new_deadline(t, payload, require=True)
    rv = TaskReview(task_id=t.id, kind="creator", reviewer_user_id=me.id,
                    decision="changes", remarks=remarks)
    db.add(rv); db.flush()
    pc.save_images(db, t, payload.get("images"), "creator", rv.id, me)
    pc.set_state(db, t, "changes_required", actor=me, event="changes_requested",
                 meta={"note": remarks[:200], "old_deadline": old_dl, "new_deadline": new_dl_str})
    _notify_creator(db, t, "Resubmit Required",
                    (remarks[:160] + " — new deadline: " + new_dl_str) if new_dl_str else remarks[:180])
    db.commit()
    return {"ok": True, "lifecycle": t.lifecycle}


@router.post("/tasks/{tid}/reject-creator")
def reject_creator(tid: int, payload: dict = Body(...),
                   db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    remarks = (payload.get("remarks") or "").strip()
    if not remarks:
        raise HTTPException(400, "Remarks are required for rejection")
    t = _task(db, tid)
    # If a new deadline is given (or resubmit requested), send it back for re-submission
    # instead of a final reject.
    want_resubmit = bool(payload.get("allow_resubmit")) or bool((payload.get("new_deadline") or "").strip())
    db.add(TaskReview(task_id=t.id, kind="creator", reviewer_user_id=me.id,
                      decision="rejected", remarks=remarks))
    if want_resubmit:
        old_dl, new_dl_str = _apply_new_deadline(t, payload, require=True)
        try:
            t.no_resubmit = False
        except Exception:
            pass
        pc.set_state(db, t, "changes_required", actor=me, event="changes_requested",
                     meta={"note": remarks[:200], "old_deadline": old_dl, "new_deadline": new_dl_str})
        _notify_creator(db, t, "Resubmit Required",
                        (remarks[:160] + " — new deadline: " + new_dl_str) if new_dl_str else remarks[:180])
    else:
        try:
            t.no_resubmit = True
        except Exception:
            pass
        pc.set_state(db, t, "rejected", actor=me, event="rejected")
        _notify_creator(db, t, "Rejected — no re-submission",
                        remarks[:180] + " No re-submission is required.")
    db.commit()
    return {"ok": True, "lifecycle": t.lifecycle}


@router.post("/tasks/{tid}/reshoot-creator")
def reshoot_creator(tid: int, payload: dict = Body(...),
                    db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Distinct from reject: the video must be re-shot (not discarded). Keeps the task
    and its history; the creator re-shoots and resubmits."""
    remarks = (payload.get("remarks") or "").strip()
    if not remarks:
        raise HTTPException(400, "Remarks are required for a reshoot")
    t = _task(db, tid)
    old_dl, new_dl_str = _apply_new_deadline(t, payload, require=True)
    db.add(TaskReview(task_id=t.id, kind="creator", reviewer_user_id=me.id,
                      decision="reshoot", remarks=remarks))
    pc.set_state(db, t, "reshoot_required", actor=me, event="reshoot_required",
                 meta={"note": remarks[:200], "old_deadline": old_dl, "new_deadline": new_dl_str})
    _notify_creator(db, t, "Reshoot Required",
                    (remarks[:160] + " — new deadline: " + new_dl_str) if new_dl_str else remarks[:180])
    db.commit()
    return {"ok": True, "lifecycle": t.lifecycle}


# ============================================================ EDITOR ASSIGN
@router.get("/editors/{eid}/active-tasks")
def editor_active_tasks(eid: int, exclude: int = 0,
                        db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Ek editor ke abhi active editing tasks + unke editor-deadline — PM/admin ko assign karte
    waqt dikhta hai (kis task ko pause karna hai decide karne ke liye). Sirf editing-stage tasks."""
    _active_lc = ["editor_assigned", "editing_soon", "editing", "editing_paused",
                  "editing_done", "qc_changes"]
    rows = (db.query(VideoTask)
            .options(defer(VideoTask.thumbnail_b64))
            .filter(VideoTask.editor_id == eid, VideoTask.cancelled == False,   # noqa: E712
                    VideoTask.lifecycle.in_(_active_lc))
            .order_by(VideoTask.editor_deadline.asc()).all())
    out = []
    for t in rows:
        if exclude and t.id == exclude:
            continue
        _edl = getattr(t, "editor_deadline", None)
        out.append({
            "id": t.id, "title": t.title or "", "ref_code": t.ref_code or "",
            "lifecycle": t.lifecycle or "", "channel": t.channel_name or "",
            "editor_deadline": (_edl.strftime("%d %b %Y, %I:%M %p") if _edl else ""),
            "editor_deadline_iso": (_edl.strftime("%Y-%m-%dT%H:%M") if _edl else ""),
            "progress": (t.editing_progress or 0),
            "pause_req": bool(getattr(t, "pause_req", False)),
            "deadline_flag": (lambda f: {"kind": f[0], "label": f[1]})(pc.deadline_flag(t, deadline=_edl)),
        })
    return {"tasks": out}


@router.post("/tasks/{tid}/assign-editor")
def assign_editor(tid: int, payload: dict = Body(...),
                  db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    eid = int(payload.get("editor_id") or 0)
    ed = db.query(ProductionStaffProfile).filter(
        ProductionStaffProfile.id == eid,
        ProductionStaffProfile.staff_role == "editor").first()
    if not ed:
        raise HTTPException(400, "Valid editor_id required")
    t.editor_id = eid
    # optional: admin/PM editor ko brief/instruction + reference de sakta hai (editor portal
    # isse "PM Brief" me dekhta hai) + optional editor deadline. Ye editor-specific fields hain
    # -> teacher ka reference/deadline chhedte NAHI. Blank ho to overwrite nahi karte.
    _eins = (payload.get("instructions") or payload.get("editor_instructions") or "").strip()
    if _eins:
        t.editor_instructions = _eins
    _eref = (payload.get("editor_reference") or payload.get("reference") or "").strip()
    if _eref:
        t.editor_reference = _eref
    _edl = (payload.get("editor_deadline") or payload.get("deadline") or "").strip()
    if _edl:
        try:
            from datetime import datetime as _dte
            t.editor_deadline = _dte.fromisoformat(_edl.replace("Z", ""))
        except Exception:
            pass
    # PM manually assigned an editor. Internal state stays 'editor_assigned' (what the
    # editor portal reads); it is DISPLAYED as "Editing Soon". Normal path from Approved
    # is validated; a late re-assignment from a deeper state is a PM oversight action.
    _prev = t.lifecycle or ""
    _ename = ed.user.name if ed.user else "editor"
    # PM/admin assign (ya re-assign) hamesha allow — chahe task kisi bhi state me ho
    # (approved / blank legacy / deeper state). force=True se invalid-transition error nahi aayega.
    pc.set_state(db, t, "editor_assigned", actor=me, event="editor_assigned",
                 meta={"note": "Assigned to " + _ename}, force=True)
    if _prev == "editor_assigned":
        # state didn't change -> set_state skipped the timeline event; log it so the
        # (re)assignment always shows up in the timeline.
        pc.log_event(db, t, me, "editor_assigned", new_state="editor_assigned",
                     meta={"note": "Editor changed to " + _ename})
    if ed.user_id:
        pc.notify(db, ed.user_id, "New Editing Task",
                  f'You have been assigned to edit: "{t.title}".', "video_task", link=str(t.id))
        # if a creative editing brief is attached, point the newly-assigned editor straight to it
        try:
            if pc.get_active_creative_brief(db, video_task_id=t.id) is not None:
                pc.notify(db, ed.user_id, "Creative Editing Brief available",
                          f'Creative editing brief is available for "{t.title}".', "creative_brief", link=str(t.id))
        except Exception:
            pass
    # teacher sees updated status
    _notify_task_teacher(db, t, "Editor Assigned",
                         f'Your video "{t.title}" was approved and assigned to an editor.', link=str(t.id))
    # ---- URGENT PAUSE-REQUEST (shared helper): editor ke ek active task ko pause + new deadline ----
    _apply_pause_request(db, t, eid, payload, me)
    db.commit()
    return {"ok": True, "editor": ed.user.name if ed.user else "", "lifecycle": t.lifecycle}


# ============================================================ GRAPHICS ASSIGN
@router.post("/tasks/{tid}/thumbnail")
def pm_set_thumbnail(tid: int, payload: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """PM/admin uploads (or replaces) the thumbnail directly — auto-approves it."""
    t = _task(db, tid)
    _up = payload.get("thumbnail") or payload.get("thumbnail_upload") or payload.get("images")
    if not _up:
        raise HTTPException(400, "A thumbnail image is required")
    up = _up[0] if isinstance(_up, list) else _up
    urls = pc.save_images(db, t, [up], "thumbnail", None, me, return_urls=True) or []
    g = pc.graphics_task(db, t, create=True)
    if urls:
        g.thumbnail_url = urls[0]
        t.thumbnail_link = urls[0]
    g.status = "approved"
    try:
        g.submitted_at = datetime.utcnow()
    except Exception:
        pass
    pc.log_event(db, t, me, "thumbnail_uploaded", new_state=t.lifecycle)
    db.commit()
    return {"ok": True, "thumbnail": t.thumbnail_link or ""}


@router.delete("/tasks/{tid}/thumbnail")
def pm_del_thumbnail(tid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    t.thumbnail_link = ""
    g = pc.graphics_task(db, t, create=False)
    if g:
        g.thumbnail_url = ""
        if g.status == "approved":
            g.status = "new"
    pc.log_event(db, t, me, "thumbnail_removed", new_state=t.lifecycle)
    db.commit()
    return {"ok": True}


@router.post("/tasks/{tid}/credit-thumbnail")
def pm_credit_thumbnail(tid: int, payload: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Thumbnail already made (by youtuber/PM) -> credit a designer + rate, auto-approve.
    Designer does NOT need to re-upload for review — goes straight to their completed."""
    from models import ProductionStaffProfile
    t = _task(db, tid)
    gid = int(payload.get("graphics_id") or 0)
    gr = db.query(ProductionStaffProfile).filter(
        ProductionStaffProfile.id == gid, ProductionStaffProfile.staff_role == "graphics").first()
    if not gr:
        raise HTTPException(400, "Valid graphics designer required")
    g = pc.graphics_task(db, t, create=True)
    g.graphics_id = gid
    t.graphics_id = gid
    _up = payload.get("thumbnail")
    if _up:
        try:
            urls = pc.save_images(db, t, [_up[0] if isinstance(_up, list) else _up],
                                  "thumbnail", None, me, return_urls=True) or []
            if urls:
                g.thumbnail_url = urls[0]
                t.thumbnail_link = urls[0]
        except Exception:
            pass
    g.status = "approved"
    try:
        g.submitted_at = datetime.utcnow()
    except Exception:
        pass
    try:
        rating = int(payload.get("rating") or 0)
        if rating:
            g.quality_rating = rating
    except Exception:
        pass
    pc.log_event(db, t, me, "thumbnail_credited", new_state=t.lifecycle)
    if gr.user_id:
        _rt = int(payload.get("rating") or 0)
        pc.notify(db, gr.user_id, "Thumbnail credited",
                  f'Your thumbnail for "{t.title}" was approved' + (f" ({_rt}\u2605)" if _rt else "") + ".",
                  "video_task", link=str(t.id))
    db.commit()
    return {"ok": True}


@router.post("/tasks/{tid}/assign-graphics")
def assign_graphics(tid: int, payload: dict = Body(...),
                    db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    gid = int(payload.get("graphics_id") or 0)
    gr = db.query(ProductionStaffProfile).filter(
        ProductionStaffProfile.id == gid,
        ProductionStaffProfile.staff_role == "graphics").first()
    if not gr:
        raise HTTPException(400, "Valid graphics_id required")
    g = pc.graphics_task(db, t, create=True)
    g.graphics_id = gid
    g.status = "new"
    g.instructions = (payload.get("instructions") or payload.get("notes") or g.instructions or "")
    g.reference_image = (payload.get("reference_image") or payload.get("reference") or g.reference_image or "")
    g.priority = (payload.get("priority") or g.priority or "normal")
    _gdl = (payload.get("deadline") or "").strip()
    if _gdl:
        try:
            from datetime import datetime as _dtg
            g.deadline = _dtg.fromisoformat(_gdl.replace("Z", ""))
        except Exception:
            pass
    t.graphics_id = gid
    pc.log_event(db, t, me, "graphics_assigned", new_state=t.lifecycle,
                 meta={"note": "Assigned to graphics" + (" (urgent)" if g.priority == "urgent" else "")})
    if gr.user_id:
        pc.notify(db, gr.user_id, "New Thumbnail Task",
                  f'You have a thumbnail to design for: "{t.title}".', "video_task", link=str(t.id))
    # teacher sees THUMBNAIL PENDING
    _notify_task_teacher(db, t, "Thumbnail Pending",
                         f'A thumbnail is being prepared for "{t.title}".', link=str(t.id))
    db.commit()
    return {"ok": True, "graphics": gr.user.name if gr.user else ""}


# ============================================================ THUMBNAIL QC
@router.post("/tasks/{tid}/thumbnail-approve")
def thumbnail_approve(tid: int, payload: dict = Body(default={}),
                      db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t, g = locked_thumbnail(db, tid)
    check_thumbnail_review(g, payload, "approve")
    # VALIDATE first (rating + mandatory remark) — never half-mutate the row then reject.
    try:
        _rt0 = int(payload.get("quality_rating") or 0)
    except Exception:
        _rt0 = 0
    if not (1 <= _rt0 <= 5):
        raise HTTPException(400, "A 1–5 star rating is required to approve the thumbnail")
    _gnote0 = (payload.get("quality_note") or payload.get("remarks") or payload.get("note") or "").strip()
    if not _gnote0:
        raise HTTPException(400, "Please write a short remark explaining this rating (the designer will see it).")
    g.status = "approved"
    g.approved_at = datetime.utcnow()
    # PM may pick ONE of several submitted thumbnails as the final — that becomes the approved one
    # (and the only one the teacher/students see).
    _sel = (payload.get("selected_thumbnail") or "").strip()
    if _sel:
        g.thumbnail_url = _sel
    t.thumbnail_link = g.thumbnail_url or t.thumbnail_link
    # PM must rate the designer to approve — no rating, no approval.
    try:
        rt = int(payload.get("quality_rating") or 0)
    except Exception:
        rt = 0
    if not (1 <= rt <= 5):
        raise HTTPException(400, "A 1\u20135 star rating is required to approve the thumbnail")
    _gnote = (payload.get("quality_note") or payload.get("remarks") or payload.get("note") or "").strip()
    if not _gnote:
        raise HTTPException(400, "Please write a short remark explaining this rating (the designer will see it).")
    g.quality_rating = rt
    g.quality_note = _gnote[:400]
    # per-dimension sub-ratings (concept/design/text/colors/brief)
    try:
        import json as _jgd
        _GD = ["concept", "design", "text", "colors", "brief"]
        _src = payload.get("dimensions") or payload.get("dims") or payload.get("quality_dims") or {}
        _gd = {}
        if isinstance(_src, dict):
            for _k in _GD:
                try:
                    _v = int(_src.get(_k) or 0)
                    if 1 <= _v <= 5:
                        _gd[_k] = _v
                except Exception:
                    pass
        g.quality_dims = _jgd.dumps(_gd) if _gd else ""
    except Exception:
        pass
    db.add(TaskReview(task_id=t.id, kind="thumbnail", reviewer_user_id=me.id,
                      decision="approved", remarks=g.quality_note or "",
                      revision_no=g.revision_count or 0))
    pc.log_event(db, t, me, "thumbnail_approved", new_state=t.lifecycle,
                 meta={"note": (("Rated %d/5. " % g.quality_rating) if g.quality_rating else "") + (g.quality_note or "")})
    if g.graphics_id:
        sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == g.graphics_id).first()
        if sp and sp.user_id:
            _msg = f'Your thumbnail for "{t.title}" was approved.'
            if g.quality_rating:
                _msg += " Rated %d/5." % g.quality_rating
            pc.notify(db, sp.user_id, "Thumbnail Approved", _msg,
                      "appreciation" if (g.quality_rating or 0) >= 4 else "video_task", link=str(t.id))
    # teacher sees the approved thumbnail
    _notify_task_teacher(db, t, "Thumbnail Approved",
                         f'The thumbnail for "{t.title}" is approved and ready.', link=str(t.id))
    db.commit()
    return {"ok": True}


@router.post("/tasks/{tid}/thumbnail-changes")
def thumbnail_changes(tid: int, payload: dict = Body(...),
                      db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    remarks = (payload.get("remarks") or "").strip()
    if not remarks:
        raise HTTPException(400, "Remarks are required")
    t, g = locked_thumbnail(db, tid)
    if g.status == "changes" and g.remarks == remarks and not (
            payload.get("images") or payload.get("reference") or payload.get("reference_image")):
        return {"ok": True}
    check_thumbnail_review(g, payload, "changes")
    reopen_thumbnail(t, g)
    if g.status != "changes":
        g.revision_count = (g.revision_count or 0) + 1
    g.status = "changes"
    g.remarks = remarks
    # optional additional reference from the PM
    _ref = (payload.get("reference") or payload.get("reference_image") or "").strip()
    if _ref:
        g.reference_image = _ref
    rv = TaskReview(task_id=t.id, kind="thumbnail", reviewer_user_id=me.id,
                    decision="changes", remarks=remarks, revision_no=g.revision_count)
    db.add(rv); db.flush()
    # PM screenshots / clipboard attachments (previous thumbnail_url is preserved, not overwritten)
    pc.save_images(db, t, payload.get("images"), "thumbnail", rv.id, me)
    pc.log_event(db, t, me, "thumbnail_changes_requested", new_state=t.lifecycle,
                 meta={"note": remarks[:200]})
    if g.graphics_id:
        sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == g.graphics_id).first()
        if sp and sp.user_id:
            pc.notify(db, sp.user_id, "Thumbnail Changes Requested", remarks[:180], "video_task", link=str(t.id))
    db.commit()
    return {"ok": True}


@router.post("/tasks/{tid}/thumbnail-reject")
def thumbnail_reject(tid: int, payload: dict = Body(...),
                     db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Reject the thumbnail entirely — the designer must redo it from scratch.
    Distinct from 'changes' (which tweaks the existing submission). Previous submission
    is preserved as history via TaskReview/attachments; the working thumbnail is cleared."""
    remarks = (payload.get("remarks") or "").strip()
    if not remarks:
        raise HTTPException(400, "Remarks are required for rejection")
    t, g = locked_thumbnail(db, tid)
    check_thumbnail_review(g, payload, "reject")
    reopen_thumbnail(t, g)
    g.revision_count = (g.revision_count or 0) + 1
    rv = TaskReview(task_id=t.id, kind="thumbnail", reviewer_user_id=me.id,
                    decision="rejected", remarks=remarks, revision_no=g.revision_count)
    db.add(rv); db.flush()
    pc.save_images(db, t, payload.get("images"), "thumbnail", rv.id, me)
    g.status = "new"            # back to the start of the thumbnail sub-flow
    g.remarks = remarks
    g.thumbnail_url = ""        # clear working thumbnail (history kept in attachments)
    g.thumbnail_candidates = ""
    g.drive_link = ""
    pc.log_event(db, t, me, "thumbnail_rejected", new_state=t.lifecycle, meta={"note": remarks[:200]})
    if g.graphics_id:
        sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == g.graphics_id).first()
        if sp and sp.user_id:
            pc.notify(db, sp.user_id, "Thumbnail Rejected — Redo Required", remarks[:180], "video_task", link=str(t.id))
    db.commit()
    return {"ok": True}


# ============================================================ QC (edited video)
@router.post("/tasks/{tid}/qc-approve")
def qc_approve(tid: int, payload: dict = Body(default={}), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    if t.lifecycle != "qc_pending":
        raise HTTPException(400, "Task is not in QC")
    # NOTE: teacher review is informational only — PM/Admin can approve at any time.
    # (The teacher's approval + note is surfaced in the QC modal, but never blocks the PM.)
    t.qc_status = "approved"
    db.add(TaskReview(task_id=t.id, kind="edit", reviewer_user_id=me.id, decision="approved",
                      revision_no=t.revision_count or 0))
    pc.set_state(db, t, "ready_for_youtube", actor=me, event="qc_approved")
    # approve ke saath hi tentative upload date + remarks set ho jaaye (smooth transition)
    _ud = (payload.get("upload_date") or "").strip()
    if _ud:
        try:
            t.upload_date = datetime.fromisoformat(_ud.replace("Z", ""))
        except Exception:
            pass
    if "upload_remarks" in payload:
        t.upload_remarks = (payload.get("upload_remarks") or "").strip()
    if t.editor_id:
        ed = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
        if ed and ed.user_id:
            pc.notify(db, ed.user_id, "QC Approved", f'Your edit of "{t.title}" passed QC.', "video_task", link=str(t.id))
    # youtuber ko tentative upload date bata do
    try:
        if (t.creator_type or "") == "youtuber" and t.youtuber_id and t.upload_date:
            yp = db.query(YouTuberProfile).filter(YouTuberProfile.id == t.youtuber_id).first()
            if yp and yp.user_id:
                pc.notify(db, yp.user_id, "Upload scheduled",
                          f'"{t.title}" is scheduled to upload on {t.upload_date.strftime("%d %b %Y, %I:%M %p")}.', "video_request", link=str(t.id))
    except Exception:
        pass
    db.commit()
    # QC technical acceptance -> project-based editor ki earning ko technical_ok (best-effort)
    try:
        import editor_finance as _ef
        _ef.mark_technical_ok(db, "NORMAL_TASK", t.id)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    return {"ok": True, "lifecycle": t.lifecycle}


@router.post("/tasks/{tid}/request-edit-changes")
def request_edit_changes(tid: int, payload: dict = Body(...),
                         db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    remarks = (payload.get("remarks") or "").strip()
    _note = remarks or "Changes requested — details in chat with editor."
    t = _task(db, tid)
    if t.lifecycle != "qc_pending":
        raise HTTPException(400, "Task is not in QC")
    # a fresh deadline for the editor to finish the changes (mandatory from the new flow)
    _new_dl = None
    _dl_raw = (payload.get("editor_deadline") or payload.get("new_deadline") or "").strip()
    if _dl_raw:
        try:
            _new_dl = datetime.fromisoformat(_dl_raw.replace("Z", ""))
        except Exception:
            _new_dl = None
    t.qc_status = "changes"
    t.revision_count = (t.revision_count or 0) + 1
    if _new_dl:
        t.editor_deadline = _new_dl
    rv = TaskReview(task_id=t.id, kind="edit", reviewer_user_id=me.id, decision="changes",
                    remarks=_note, revision_no=t.revision_count)
    db.add(rv); db.flush()
    pc.save_images(db, t, payload.get("images"), "edit", rv.id, me)
    _refs = (payload.get("references") or payload.get("reference") or "").strip()
    pc.set_state(db, t, "qc_changes", actor=me, event="changes_requested",
                 meta={"note": _note[:200], "references": _refs,
                       "new_deadline": (_new_dl.strftime("%d %b %Y, %I:%M %p") if _new_dl else "")})
    # post the change details (+ new deadline) into the editor chat so there's a clear record
    try:
        from video_tasks import _vtc_add
        _dl_line = ("\nNew deadline: " + _new_dl.strftime("%d %b %Y, %I:%M %p")) if _new_dl else ""
        _crole = "admin" if getattr(me, "role", "") == "admin" else "production_manager"
        _vtc_add(db, t.id, me, "Changes required in this video. Details below:\n" + _note + _dl_line,
                 _crole, "", "editor")
    except Exception:
        pass
    if t.editor_id:
        ed = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
        if ed and ed.user_id:
            _msg = _note[:160]
            if _new_dl:
                _msg += " — New deadline: " + _new_dl.strftime("%d %b %Y, %I:%M %p")
            pc.notify(db, ed.user_id, "Changes Required", _msg, "video_task", link=str(t.id))
    db.commit()
    return {"ok": True, "lifecycle": t.lifecycle, "revision": t.revision_count,
            "editor_deadline": (t.editor_deadline.strftime("%d %b %Y, %I:%M %p") if t.editor_deadline else "")}


@router.post("/tasks/{tid}/qc-reject")
def qc_reject(tid: int, payload: dict = Body(...),
              db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Reject the edit outright (redo). Distinct from 'changes' — the edit must be redone.
    Never creates a new task; full revision history is preserved."""
    remarks = (payload.get("remarks") or "").strip()
    # remarks optional \u2014 PM chat me redo samjhata hai
    _note = remarks or "Rejected \u2014 redo. Details in chat with editor."
    t = _task(db, tid)
    if t.lifecycle != "qc_pending":
        raise HTTPException(400, "Task is not in QC")
    t.qc_status = "changes"
    t.revision_count = (t.revision_count or 0) + 1
    rv = TaskReview(task_id=t.id, kind="edit", reviewer_user_id=me.id, decision="rejected",
                    remarks=_note, revision_no=t.revision_count)
    db.add(rv); db.flush()
    pc.save_images(db, t, payload.get("images"), "edit", rv.id, me)
    pc.set_state(db, t, "qc_changes", actor=me, event="changes_requested",
                 meta={"note": ("Rejected \u2014 redo. " + _note[:180])})
    if t.editor_id:
        ed = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
        if ed and ed.user_id:
            pc.notify(db, ed.user_id, "Edit Rejected \u2014 Redo Required", _note[:180], "video_task", link=str(t.id))
    db.commit()
    return {"ok": True, "lifecycle": t.lifecycle, "revision": t.revision_count}


# ============================================================ YOUTUBE PUBLISH
@router.post("/tasks/{tid}/youtube")
def add_youtube(tid: int, payload: dict = Body(...),
                db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Adding a valid YouTube URL is the trigger — state becomes UPLOADED automatically."""
    from video_tasks import _yt_extract_id, _yt_get_key, _yt_fetch_views
    url = (payload.get("youtube_url") or "").strip()
    if not url:
        raise HTTPException(400, "youtube_url required")
    if not (url.lower().startswith("http://") or url.lower().startswith("https://")):
        url = "https://" + url.lstrip("/")
    vid = _yt_extract_id(url)
    if not vid:
        raise HTTPException(400, "Could not read a valid YouTube video id from that URL")
    t = _task(db, tid)
    t.youtube_url = url
    t.yt_video_id = vid
    t.published_at = datetime.utcnow()
    # upload date = actual publish date (IST-local), set automatically on publish.
    t.upload_date = t.published_at + timedelta(hours=5, minutes=30)
    pc.set_state(db, t, "uploaded", actor=me, event="youtube_link_added")
    pc.log_event(db, t, me, "uploaded", new_state="uploaded")
    # notify the editor + (if applicable) the youtuber creator that their video is live
    try:
        if t.editor_id:
            ed = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
            if ed and ed.user_id:
                pc.notify(db, ed.user_id, "Your video is live",
                          f'"{t.title}" you edited was uploaded to YouTube.', "appreciation", link=str(t.id))
        if (t.creator_type or "") == "youtuber" and t.youtuber_id:
            yp = db.query(YouTuberProfile).filter(YouTuberProfile.id == t.youtuber_id).first()
            if yp and yp.user_id:
                pc.notify(db, yp.user_id, "Your video is live",
                          f'"{t.title}" was uploaded to YouTube.', "video_request", link=str(t.id))
    except Exception:
        pass
    # AUTO: teacher ke sabhi students ko published YouTube link turant bhej do (sirf ek baar)
    try:
        if not bool(getattr(t, "students_notified", False)):
            _n = auto_notify_students_video(db, t.teacher_id, t.youtube_url, t.title,
                                            t.channel_name or "", actor_id=getattr(me, "id", None))
            t.students_notified = True
            try:
                pc.log_event(db, t, me, "auto_sent_to_students",
                             meta={"note": "Auto-sent to %d student%s" % (_n, "" if _n == 1 else "s")})
            except Exception:
                pass
    except Exception:
        pass
    # fetch initial metrics (best-effort) — reuses the shared YouTube views system
    try:
        key = _yt_get_key(db)
        got = _yt_fetch_views([vid], key)
        if vid in got:
            t.yt_views = got[vid]
            t.yt_views_at = datetime.utcnow()
            pc.log_event(db, t, me, "youtube_metrics_updated", new_state="uploaded",
                         meta={"views": got[vid]})
    except Exception:
        pass
    db.commit()
    return {"ok": True, "video_id": vid, "views": t.yt_views, "lifecycle": t.lifecycle}


# ============================================================ UPLOAD SCHEDULE
@router.post("/tasks/{tid}/upload-schedule")
def pm_set_upload_schedule(tid: int, payload: dict = Body(...),
                           db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """PM/admin sets a tentative YouTube upload date + remarks (editable anytime)."""
    t = _task(db, tid)
    if "upload_date" in payload:
        _ud = (payload.get("upload_date") or "").strip()
        if _ud:
            try:
                t.upload_date = datetime.fromisoformat(_ud.replace("Z", ""))
            except Exception:
                pass
        else:
            t.upload_date = None
    if "upload_remarks" in payload:
        t.upload_remarks = (payload.get("upload_remarks") or "").strip()
    try:
        pc.log_event(db, t, me, "upload_scheduled", new_state=t.lifecycle,
                     meta={"date": (t.upload_date.strftime("%Y-%m-%d %H:%M") if t.upload_date else ""),
                           "remarks": (t.upload_remarks or "")[:160]})
    except Exception:
        pass
    # notify the youtuber creator about their upload schedule
    try:
        if (t.creator_type or "") == "youtuber" and t.youtuber_id:
            yp = db.query(YouTuberProfile).filter(YouTuberProfile.id == t.youtuber_id).first()
            if yp and yp.user_id:
                _when = t.upload_date.strftime("%d %b %Y, %I:%M %p") if t.upload_date else "TBD"
                pc.notify(db, yp.user_id, "Upload schedule set",
                          f'"{t.title}" is scheduled to upload on {_when}.', "video_request", link=str(t.id))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "upload_date": (t.upload_date.strftime("%d %b %Y, %I:%M %p") if t.upload_date else ""),
            "upload_remarks": t.upload_remarks or ""}


def _pm_creator_names(db):
    """Resolve teacher, YouTuber and direct editor names for one PM read."""
    def names(profile):
        return {pid: name or "" for pid, name in
                db.query(profile.id, User.name).join(User, User.id == profile.user_id)}

    teachers = names(TeacherProfile)
    channels = names(YouTuberProfile)
    staff = names(ProductionStaffProfile)

    def resolve(t):
        if t.creator_type == "youtuber":
            return channels.get(t.youtuber_id, ""), "YOUTUBER"
        if t.creator_type == "editor":
            return staff.get(t.editor_id, ""), "EDITOR"
        return teachers.get(t.teacher_id, ""), "TEACHER"
    resolve.teachers = teachers
    return resolve


@router.get("/upload-schedule")
def pm_upload_schedule(db: Session = Depends(get_db), me=Depends(get_pm_or_admin), compact: bool = False):
    """All tasks that have an upload date OR are ready/uploaded — for the weekly/monthly calendar."""
    V = VideoTask
    q = db.query(V).filter(V.cancelled == False,
        or_(V.upload_date != None, V.lifecycle.in_(["ready_for_youtube", "uploaded"])))
    if compact:
        q = q.with_entities(V.id, V.creator_type, V.teacher_id, V.editor_id, V.youtuber_id,
                            V.title, V.channel_name, V.video_type, V.lifecycle,
                            V.upload_date, V.upload_remarks, V.youtube_url)
    else:
        q = q.options(defer(V.thumbnail_b64))
    rows = q.order_by(V.upload_date.asc()).all()
    creators = _pm_creator_names(db)
    if compact:
        out = [{"id": t.id, "title": t.title or "", "creator_name": creators(t)[0],
                "channel_name": t.channel_name or "", "video_type": t.video_type or "",
                "lifecycle": t.lifecycle or "", "upload_date": pc._dt_raw(t.upload_date),
                "upload_date_iso": t.upload_date.strftime("%Y-%m-%dT%H:%M:%S") if t.upload_date else "",
                "upload_remarks": t.upload_remarks or "", "youtube_url": t.youtube_url or ""}
               for t in rows]
    else:
        ids = [t.id for t in rows]
        thumbs = pc.thumb_map_for(db, ids)
        comments = pc.comment_count_map(db, ids)
        data = pc.prefetch_task_cards(db, rows)
        out = [pc.task_out(db, t, light=True, thumb_map=thumbs, prefetch=data,
                           comment_count=comments.get(t.id, 0)) for t in rows]
    # ---- PROJECT CHAPTERS are uploads too: one chapter = one upload ----
    if _PROJECT_OK:
        import video_tasks as _vt
        C = _PVChapter
        chs = (db.query(C.id, C.task_id, C.title, C.lifecycle, C.upload_date, C.upload_remarks,
                        C.youtube_url, C.thumbnail_link, C.qc_status, C.link, C.review_status, C.edit_state,
                        C.edit_status, C.published_at, C.editor_id, C.graphics_id, C.thumb_refs,
                        C.thumb_instructions, C.thumb_candidates, C.gfx_state, C.thumb_direct,
                        C.thumb_credited_by, C.thumb_approved_at)
               .filter(or_(_PVChapter.upload_date != None,                       # noqa: E711
                           _PVChapter.lifecycle.in_(["ready_for_youtube", "uploaded", "completed"])))
               .order_by(_PVChapter.upload_date.asc()).all())
        if chs:
            pmap = {t.id: t for t in db.query(
                V.id, V.title, V.subject, V.channel_name, V.video_type, V.creator_type,
                V.teacher_id, V.youtuber_id, V.editor_id).filter(
                    V.id.in_({c.task_id for c in chs}), V.cancelled == False)}
            for c in chs:
                t = pmap.get(c.task_id)
                if not t:
                    continue
                proj = (t.title or t.subject or "Project")
                out.append({
                    "work_type": "project_chapter",
                    "id": c.id, "chapter_id": c.id, "task_id": t.id, "parent_project_id": t.id,
                    "title": proj + " · " + (c.title or "Chapter"),
                    "channel_name": t.channel_name or "",
                    "creator_name": creators(t)[0],
                    "video_type": t.video_type or "",
                    "lifecycle": _vt._chapter_lifecycle(c),
                    "upload_date": (c.upload_date.strftime("%d %b %Y, %I:%M %p") if getattr(c, "upload_date", None) else ""),
                    "upload_date_iso": (c.upload_date.strftime("%Y-%m-%dT%H:%M:%S") if getattr(c, "upload_date", None) else ""),
                    "upload_remarks": getattr(c, "upload_remarks", "") or "",
                    "youtube_url": getattr(c, "youtube_url", "") or "",
                    **({} if compact else {"thumbnail": c.thumbnail_link or ""}),
                })
    return {"tasks": out}


# ============================================================ DAILY / WEEKLY / MONTHLY REPORT
@router.get("/report")
def pm_report(period: str = "daily", date: str = "",
              db: Session = Depends(get_db), me=Depends(get_pm_or_admin), cached_views: bool = False):
    """Editor/graphics/production ka daily/weekly/monthly report data — portal se
    hi image/PDF banane ke liye. Sab IST day boundaries pe compute hota hai."""
    from models import ProductionStaffProfile as _SP
    IST = timedelta(hours=5, minutes=30)
    try:
        anchor = datetime.fromisoformat(date) if date else (datetime.utcnow() + IST)
    except Exception:
        anchor = datetime.utcnow() + IST
    anchor = anchor.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "weekly":
        start_ist = anchor - timedelta(days=6)
        end_ist = anchor + timedelta(days=1)
        range_label = start_ist.strftime("%d %b") + " – " + anchor.strftime("%d %b %Y")
    elif period == "monthly":
        start_ist = anchor.replace(day=1)
        end_ist = (start_ist.replace(year=start_ist.year + 1, month=1) if start_ist.month == 12
                   else start_ist.replace(month=start_ist.month + 1))
        range_label = start_ist.strftime("%B %Y")
    else:
        period = "daily"
        start_ist = anchor
        end_ist = anchor + timedelta(days=1)
        range_label = anchor.strftime("%d %b %Y")
    s = start_ist - IST   # UTC bounds (DB stores UTC)
    e = end_ist - IST

    from models import ProductionAttendance as _ATT
    day_str = anchor.strftime("%Y-%m-%d")
    is_daily = (period == "daily")

    def _ch(t):
        return ((t.channel_name if t else "") or "").strip() or "No channel"

    def _vt(t):
        """Normalized short video-type label (Long / Short / One Shot / Strategy / ...)."""
        raw = ((getattr(t, "video_type", "") if t else "") or "").strip()
        if not raw:
            return "Other"
        low = raw.lower()
        if "one" in low and "shot" in low:
            return "One Shot"
        if "short" in low:
            return "Short"
        if "long" in low:
            return "Long"
        if "strateg" in low:
            return "Strategy"
        # keep it compact for the report chips
        return raw[:18]

    # active staff (name kept even with zero work) + attendance overrides (daily)
    from collections import defaultdict
    from models import VideoTaskChapter as C
    V, G, E = VideoTask, GraphicsTask, ProductionEvent
    staff = db.query(_SP.id, _SP.user_id, _SP.staff_role, User.name).outerjoin(
        User, User.id == _SP.user_id).filter(_SP.staff_role.in_(["editor", "graphics"]),
                                           _SP.is_active == True).all()
    ed_rows = [sp for sp in staff if sp.staff_role == "editor"]
    gf_rows = [sp for sp in staff if sp.staff_role == "graphics"]
    att = {}
    if is_daily:
        for a in db.query(_ATT).filter(_ATT.day == day_str).all():
            att[a.staff_id] = {"status": (a.status or "present"), "remark": (a.remark or "")}

    def _status_for(sid, has_work):
        """Daily attendance status when a staff member has no work in the period."""
        if not is_daily or has_work:
            return ("active", "")
        o = att.get(sid)
        if o and o.get("status") == "present":
            return ("present", o.get("remark") or "")
        if o and o.get("status") == "leave":
            return ("leave", o.get("remark") or "")
        return ("leave", "")   # no work + no override -> Leave (default)

    # One read per source. The staff loop below performs no database calls.
    completed_by, working_by = defaultdict(list), defaultdict(list)
    chapters_by, done_by, pending_by = defaultdict(list), defaultdict(list), defaultdict(list)
    now_editing = now_paused = 0
    for t in db.query(V.title, V.channel_name, V.video_type, V.editor_id, V.collab_editor_ids,
                      V.editing_done_at, V.editing_started_at, V.editor_deadline, V.deadline,
                      V.lifecycle, V.editing_progress).filter(
            V.cancelled.isnot(True), or_(V.lifecycle.in_(["editing", "editing_paused"]),
                                          and_(V.editing_done_at >= s, V.editing_done_at < e))):
        now_editing += t.lifecycle == "editing"
        now_paused += t.lifecycle == "editing_paused"
        # Match complete IDs, e.g. a collaboration with 17 does not include 7.
        for eid in pc.all_editor_ids(t):
            if t.editing_done_at and s <= t.editing_done_at < e:
                completed_by[eid].append(t)
            if t.lifecycle in ("editing", "editing_paused"):
                working_by[eid].append(t)
    editor_activity, graphics_uids, graphics_names = set(), set(), set()
    if is_daily:
        editor_activity.update(x for x, in db.query(EditingSession.editor_id).filter(
            EditingSession.started_at >= s, EditingSession.started_at < e).distinct())
        for uid, name in db.query(E.actor_user_id, E.actor_name).filter(
                E.event == "thumbnail_submitted", E.created_at >= s, E.created_at < e):
            if uid:
                graphics_uids.add(uid)
            if name:
                graphics_names.add(name)
    for c in db.query(C.editor_id, C.title, C.edit_state, C.editing_progress, C.edited_at,
                      V.title.label("parent_title"), V.subject, V.channel_name, V.cancelled
                      ).outerjoin(V, V.id == C.task_id).filter(
            C.editor_id != None, or_(C.edit_state.in_(["editing", "paused"]),
                                     and_(C.edited_at >= s, C.edited_at < e),
                                     and_(C.editing_started_at >= s, C.editing_started_at < e))):
        editor_activity.add(c.editor_id)
        if not c.cancelled:
            chapters_by[c.editor_id].append(c)
    for g in db.query(G.task_id, G.graphics_id, G.status, V.title, V.channel_name, V.cancelled
                      ).outerjoin(V, V.id == G.task_id).filter(
            G.graphics_id != None, or_(G.status.in_(["new", "in_progress", "changes"]),
                and_(G.status.in_(["submitted", "approved"]), G.submitted_at >= s, G.submitted_at < e))):
        if g.status in ("submitted", "approved"):
            if not g.cancelled:
                done_by[g.graphics_id].append(g)
        else:
            pending_by[g.graphics_id].append(g)

    # ---- editors: completed (period, with channel+title) + current working (snapshot) ----
    editors = []
    tot_completed = 0
    for sp in ed_rows:
        eid = sp.id
        enm = sp.name or ("#" + str(eid))
        comp_rows = completed_by[eid]
        completed = [{"title": (t.title or "Untitled")[:90], "channel": _ch(t),
                      "type": _vt(t)} for t in comp_rows]
        working = working_by[eid]
        wl = [{"title": (t.title or "Untitled")[:90], "channel": _ch(t),
               "type": _vt(t),
               "pct": int(t.editing_progress or 0),
               "paused": (t.lifecycle == "editing_paused")} for t in working]
        # ---- project videos (chapters) this editor is editing / finished in the window ----
        # (Jannat etc. edit project videos via start/pause — these must show, not read as Leave.)
        for c in chapters_by[eid]:
            ptitle = c.parent_title or c.subject or "Project"
            lbl = (ptitle + (" — " + c.title if c.title else "")).strip()[:90]
            pch = _ch(c)
            est = (c.edit_state or "")
            if est in ("editing", "paused"):
                wl.append({"title": lbl, "channel": pch, "type": "Project",
                           "pct": int(getattr(c, "editing_progress", 0) or 0),
                           "paused": (est == "paused")})
            elif getattr(c, "edited_at", None) and s <= c.edited_at < e:
                completed.append({"title": lbl, "channel": pch, "type": "Project"})
        # smart metrics: on-time % (editor deadline) + avg turnaround (start -> done) for the period
        _ot = 0
        _dl = 0
        _turn = []
        for t in comp_rows:
            _edl = getattr(t, "editor_deadline", None) or t.deadline
            if _edl:
                _dl += 1
                if t.editing_done_at and t.editing_done_at <= _edl:
                    _ot += 1
            if t.editing_started_at and t.editing_done_at and t.editing_done_at >= t.editing_started_at:
                _turn.append((t.editing_done_at - t.editing_started_at).total_seconds() / 3600.0)
        ontime_pct = int(round(_ot * 100.0 / _dl)) if _dl else None
        avg_hours = round(sum(_turn) / len(_turn), 1) if _turn else None
        tot_completed += len(completed)
        # Own-portal work today (editing sessions / project edits / completions) decides Leave —
        # PM actions never count. If nothing, _status_for falls back to the attendance override.
        has_work = bool(completed or wl) or eid in editor_activity
        st, rem = _status_for(eid, has_work)
        editors.append({"name": enm, "staff_id": eid, "completed_count": len(completed),
                        "completed": completed, "working": wl, "status": st, "remark": rem,
                        "ontime_pct": ontime_pct, "avg_hours": avg_hours, "top": False})
    editors.sort(key=lambda x: (0 if x["status"] in ("active",) else 1,
                                -x["completed_count"], -len(x["working"]), x["name"].lower()))
    # top performer = most completed in the period (only if >0)
    _best = max((x["completed_count"] for x in editors), default=0)
    if _best > 0:
        for x in editors:
            if x["completed_count"] == _best and x["status"] == "active":
                x["top"] = True
                break

    # ---- graphics: thumbnails produced (period, with channel) + pending (snapshot, per channel) ----
    graphics = []
    for sp in gf_rows:
        gid = sp.id
        gnm = sp.name or ("#" + str(gid))
        done = []
        seen = set()
        for g in done_by[gid]:
            if g.task_id not in seen:
                done.append({"title": (g.title or "Untitled")[:90], "channel": _ch(g)})
                seen.add(g.task_id)
        pend_rows = pending_by[gid]
        pend_by_ch = {}
        for g in pend_rows:
            c = _ch(g)
            pend_by_ch[c] = pend_by_ch.get(c, 0) + 1
        # Leave is decided ONLY by the designer's OWN-portal work today (a thumbnail they
        # submitted themselves). Pending tasks or PM-credited thumbnails do NOT count as present.
        has_work = sp.user_id in graphics_uids or sp.name in graphics_names
        st, rem = _status_for(gid, has_work)
        graphics.append({"name": gnm, "staff_id": gid, "done_count": len(done), "done": done,
                         "pending": len(pend_rows),
                         "pending_by_channel": sorted(({"channel": k, "count": v} for k, v in pend_by_ch.items()),
                                                      key=lambda x: -x["count"]),
                         "status": st, "remark": rem})
    graphics.sort(key=lambda x: (0 if x["status"] == "active" else 1,
                                 -x["done_count"], -x["pending"], x["name"].lower()))

    # ---- production manager: assigned (period) + uploaded per channel (period, with titles) ----
    assigned = db.query(func.count(E.id)).filter(
        E.event == "editor_assigned", E.created_at >= s, E.created_at < e).scalar()
    # The PM screen can display saved view totals immediately. Default clients
    # and manual refresh keep the original five-minute live refresh guard.
    uploads = db.query(E.task_id).filter(
        E.event == "youtube_link_added", E.created_at >= s, E.created_at < e)
    try:
        if not cached_views:
            from video_tasks import _yt_get_key, _yt_fetch_views
            from sqlalchemy.orm import load_only
            _now_utc = datetime.utcnow()
            _vid_map = {}   # yt_video_id -> task
            for _t in db.query(V).options(load_only(V.id, V.yt_video_id, V.yt_views_at)).filter(
                    V.id.in_(uploads), V.yt_video_id != ""):
                _vid = (getattr(_t, "yt_video_id", "") or "").strip()
                if not _vid:
                    continue
                _va = getattr(_t, "yt_views_at", None)
                if _va and (_now_utc - _va).total_seconds() < 300:
                    continue   # refreshed very recently
                _vid_map[_vid] = _t
            if _vid_map:
                _key = _yt_get_key(db)
                _got = _yt_fetch_views(list(_vid_map.keys()), _key)
                for _vid, _views in _got.items():
                    _tt = _vid_map.get(_vid)
                    if _tt is not None:
                        _tt.yt_views = _views
                        _tt.yt_views_at = _now_utc
                db.commit()
    except Exception:
        db.rollback()
    up_by_channel = {}
    tot_uploaded = 0
    tot_views = 0
    all_vids = []
    _seen_up = set()
    for uev in uploads.add_columns(V.channel_name, V.title, V.yt_views).outerjoin(V, V.id == E.task_id):
        if uev.task_id in _seen_up:   # a video can get the "added" event more than once
            continue
        _seen_up.add(uev.task_id)
        t = uev
        ch = _ch(t)
        title = ((t.title if t else "") or "Untitled")[:90]
        views = int(getattr(t, "yt_views", 0) or 0) if t else 0
        d = up_by_channel.setdefault(ch, {"channel": ch, "count": 0, "views": 0, "videos": []})
        d["count"] += 1
        d["views"] += views
        d["videos"].append({"title": title, "views": views})
        all_vids.append({"title": title, "channel": ch, "views": views})
        tot_uploaded += 1
        tot_views += views
    for d in up_by_channel.values():
        d["videos"].sort(key=lambda v: -v["views"])
    uploaded = sorted(up_by_channel.values(), key=lambda x: (-x["views"], -x["count"]))
    top_videos = sorted(all_vids, key=lambda v: -v["views"])[:(10 if period == "monthly" else 5)]

    # ---- graphics channel-wise totals (thumbnails done + pending per channel) ----
    gfx_ch = {}
    for g in graphics:
        for d in g.get("done", []):
            c = d.get("channel") or "No channel"
            gfx_ch.setdefault(c, {"channel": c, "done": 0, "pending": 0})["done"] += 1
        for p in g.get("pending_by_channel", []):
            c = p.get("channel") or "No channel"
            gfx_ch.setdefault(c, {"channel": c, "done": 0, "pending": 0})["pending"] += p.get("count", 0)
    graphics_channels = sorted(gfx_ch.values(), key=lambda x: (-(x["done"] + x["pending"]), x["channel"]))
    tot_thumbs = sum(g.get("done_count", 0) for g in graphics)

    return {
        "period": period, "range_label": range_label, "date": day_str, "is_daily": is_daily,
        "generated_at": (datetime.utcnow() + IST).strftime("%d %b %Y, %I:%M %p"),
        "editors": editors, "graphics": graphics, "graphics_channels": graphics_channels,
        "production": {"assigned": assigned, "uploaded": uploaded,
                       "total_uploaded": tot_uploaded, "total_views": tot_views,
                       "top_videos": top_videos},
        "totals": {"completed": tot_completed, "assigned": assigned,
                   "uploaded": tot_uploaded, "editing": now_editing, "paused": now_paused,
                   "views": tot_views, "thumbnails": tot_thumbs},
    }


@router.get("/report/attendance")
def pm_report_attendance(date: str = "", db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """All active editors + graphics with their attendance override for a given IST day (for the PM control)."""
    from models import ProductionStaffProfile as _SP, ProductionAttendance as _ATT
    IST = timedelta(hours=5, minutes=30)
    try:
        anchor = datetime.fromisoformat(date) if date else (datetime.utcnow() + IST)
    except Exception:
        anchor = datetime.utcnow() + IST
    day_str = anchor.strftime("%Y-%m-%d")
    att = {a.staff_id: a for a in db.query(_ATT).filter(_ATT.day == day_str).all()}
    out = []
    for sp in db.query(_SP.id, _SP.staff_role, User.name).outerjoin(User, User.id == _SP.user_id).filter(
            _SP.staff_role.in_(["editor", "graphics"]), _SP.is_active == True):
        a = att.get(sp.id)
        out.append({"staff_id": sp.id, "name": (sp.name or "#" + str(sp.id)),
                    "role": sp.staff_role,
                    "status": (a.status if a else ""), "remark": (a.remark if a else "")})
    out.sort(key=lambda x: (x["role"], x["name"].lower()))
    return {"date": day_str, "staff": out}


@router.post("/report/attendance")
def pm_set_attendance(payload: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """PM marks a staff member present (+remark) or on leave for a day; '' clears the override."""
    from models import ProductionAttendance as _ATT
    IST = timedelta(hours=5, minutes=30)
    sid = int(payload.get("staff_id") or 0)
    if not sid:
        raise HTTPException(400, "staff_id required")
    day_str = (payload.get("date") or "").strip() or (datetime.utcnow() + IST).strftime("%Y-%m-%d")
    status = (payload.get("status") or "").strip().lower()
    remark = (payload.get("remark") or "").strip()[:400]
    row = db.query(_ATT).filter(_ATT.staff_id == sid, _ATT.day == day_str).first()
    if status not in ("present", "leave"):
        # clear override
        if row:
            db.delete(row)
            db.commit()
        return {"ok": True, "cleared": True}
    if not row:
        row = _ATT(staff_id=sid, day=day_str)
        db.add(row)
    row.status = status
    row.remark = remark
    row.set_by = getattr(me, "id", None)
    row.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "status": status, "remark": remark}


@router.post("/tasks/{tid}/complete")
def mark_completed(tid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    if t.lifecycle != "uploaded":
        raise HTTPException(400, "Only uploaded tasks can be completed")
    pc.set_state(db, t, "completed", actor=me, event="uploaded")
    db.commit()
    return {"ok": True, "lifecycle": t.lifecycle}


# ============================================================ TEAM / WORKLOAD
# ---- Production Team management (PM-accessible; reuses the admin logic) ----
# ===== PM team-user management — SECURITY (spec §4, A10/A11) =====
# PM in endpoints ko Admin functions se re-use karta hai, par:
#  - PM ko kabhi kisi editor ka PASSWORD/credential nahi dikhta (list/detail scrub).
#  - PM ek PROJECT_BASED editor ka account manage / password-reset / delete NAHI kar sakta.
#  - PM compensation_type (SALARIED/PROJECT_BASED) set/change NAHI kar sakta — wo Admin-only.
# Admin ke apne /api/admin/* endpoints alag hain (full access), ye sirf PM-namespace lock karta hai.
def _pm_is_pm(me):
    return str(getattr(getattr(me, "role", None), "value", getattr(me, "role", ""))) == "production_manager"


def _pm_user_comp(db, uid):
    from models import ProductionStaffProfile
    sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.user_id == int(uid or 0)).first()
    return (getattr(sp, "compensation_type", "") or "SALARIED").strip().upper() if sp else "SALARIED"


def _pm_scrub_credentials(rows):
    """PM credentials sirf PROJECT_BASED editors ke liye hide hote hain (wo Admin-managed hain —
    finance privacy ke liye PM unka password/reset/impersonate nahi kar sakta). Baaki sab —
    salaried editors, PM, graphics, YouTubers — ke credentials PM dekh sakta hai (existing behavior)."""
    out = []
    for r in (rows or []):
        if isinstance(r, dict):
            comp = (str(r.get("compensation_type") or "")).strip().upper()
            if comp == "PROJECT_BASED":
                r = dict(r)
                r.pop("password", None)
                r.pop("plain_password", None)
        out.append(r)
    return out


def _pm_guard_project_editor(db, me, uid):
    """PM ek PROJECT_BASED editor ka account touch nahi kar sakta (compensation/credentials Admin-only)."""
    if _pm_is_pm(me) and _pm_user_comp(db, uid) == "PROJECT_BASED":
        raise HTTPException(403, "This editor is managed by Admin (project-based). PM cannot change their account, password or compensation.")


@router.get("/team-users")
def pm_team_users(role: str = "", db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    import admin_routes as _ar
    rows = _ar.list_production_users(role=role, db=db, _=None)
    if _pm_is_pm(me):
        rows = _pm_scrub_credentials(rows)   # PM ko kisi ka password nahi
    return rows


@router.post("/team-users")
def pm_team_users_create(payload: dict = Body(...), db: Session = Depends(get_db),
                         me=Depends(get_pm_or_admin)):
    import admin_routes as _ar
    if _pm_is_pm(me):
        payload = dict(payload or {})
        payload.pop("compensation_type", None)   # PM project-based editor create nahi kar sakta
    out = _ar.create_production_user(payload=payload, db=db, _=None)
    if _pm_is_pm(me) and isinstance(out, dict):
        out = _pm_scrub_credentials([out])[0]
    return out


@router.patch("/team-users/{uid}")
def pm_team_users_update(uid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                         me=Depends(get_pm_or_admin)):
    import admin_routes as _ar
    _pm_guard_project_editor(db, me, uid)
    if _pm_is_pm(me):
        payload = dict(payload or {})
        payload.pop("compensation_type", None)   # PM compensation change nahi kar sakta
    out = _ar.update_production_user(uid=uid, payload=payload, db=db, _=None)
    if _pm_is_pm(me) and isinstance(out, dict):
        out = _pm_scrub_credentials([out])[0]
    return out


@router.delete("/team-users/{uid}")
def pm_team_users_delete(uid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    import admin_routes as _ar
    _pm_guard_project_editor(db, me, uid)
    return _ar.delete_production_user(uid=uid, db=db, _=None)


@router.post("/team-users/{uid}/reset-password")
def pm_team_users_reset(uid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    import admin_routes as _ar
    _pm_guard_project_editor(db, me, uid)   # PM project-editor ka password reset nahi kar sakta
    return _ar.reset_production_password(uid=uid, payload=None, db=db, _=None)


@router.get("/live-team")
def pm_live_team(db: Session = Depends(get_db), me=Depends(get_pm_or_admin), badge: bool = False):
    """Who on the production team is online right now — editors, graphics, YouTubers and PMs.
    Light: only recent sessions + the matching users (no full-table scan)."""
    from models import UserSession, User, UserRole
    now = datetime.now()
    cutoff = now - timedelta(minutes=3)
    # "Live" is judged on last_active (tab focused + interacting), NOT just an open tab.
    # An idle/backgrounded portal, or an old client that never reports activity, is not counted.
    S = UserSession
    roles = {UserRole.editor: "editors", UserRole.graphics: "graphics",
             UserRole.youtuber: "youtubers", UserRole.production_manager: "pms"}
    active = (S.last_active >= cutoff, S.ended_at == None, User.role.in_(list(roles)))
    if badge:
        # Only the header badge needs this. Do not fetch identities or return session details.
        counts = dict.fromkeys(roles.values(), 0)
        for role, n in db.query(User.role, func.count(func.distinct(User.id))).join(
                S, S.user_id == User.id).filter(*active).group_by(User.role):
            counts[roles[role]] = n
        counts["total"] = sum(counts.values())
        return {"counts": counts}
    people = []
    # Restrict by production role before grouping. Keep the same per-user aggregates.
    for uid, name, code, role, last, page, started in db.query(
            User.id, User.name, User.user_id, User.role, func.max(S.last_active),
            func.max(S.current_page), func.max(S.started_at)).join(
            S, S.user_id == User.id).filter(*active).group_by(
            User.id, User.name, User.user_id, User.role).order_by(User.id):
        people.append({"user_id": uid, "name": name or "", "code": code or "",
                       "role": getattr(role, "value", str(role)), "page": page or "—",
                       "duration_min": max(0, int((now - (started or last or now)).total_seconds() // 60))})
    people.sort(key=lambda x: -x["duration_min"])
    counts = {"editors": sum(1 for p in people if p["role"] == "editor"),
              "graphics": sum(1 for p in people if p["role"] == "graphics"),
              "youtubers": sum(1 for p in people if p["role"] == "youtuber"),
              "pms": sum(1 for p in people if p["role"] == "production_manager"),
              "total": len(people)}
    return {"people": people, "counts": counts}


def _admin_team_snapshot(db):
    """Return the standard team fields using grouped reads for the Admin directory."""
    from sqlalchemy import case
    def n(condition):
        return func.count(case((condition, 1)))
    V, G, S, Y = VideoTask, GraphicsTask, ProductionStaffProfile, YouTuberProfile
    now, today = datetime.utcnow(), date.today()
    done = ["ready_for_youtube", "uploaded", "completed"]
    editing = ["editor_assigned", "editing", "editing_paused", "editing_done", "qc_pending", "qc_changes"]
    es = {r[0]: r[1:] for r in db.query(V.editor_id, n(V.lifecycle.in_(editing)), n(V.lifecycle.in_(done)),
          n(and_(V.editor_deadline < now, ~V.lifecycle.in_(done))),
          n(func.date(V.editor_deadline) == today)).filter(V.cancelled == False).group_by(V.editor_id)}
    gs = {r[0]: (r[1], r[2], 0, 0) for r in db.query(G.graphics_id,
          n(G.status.in_(["new", "in_progress", "changes"])), n(G.status == "approved"))
          .join(V, V.id == G.task_id).filter(V.cancelled == False).group_by(G.graphics_id)}
    ys = {r[0]: r[1:] for r in db.query(V.youtuber_id,
          n(V.lifecycle.in_(["creator_assigned", "creator_working", "changes_required"])),
          n(V.lifecycle.in_(["creator_submitted", "pm_review"])),
          n(V.lifecycle.in_(["approved", *editing, "ready_for_youtube"])),
          n(V.lifecycle.in_(["uploaded", "completed"]))).filter(
          V.creator_type == "youtuber", V.cancelled == False).group_by(V.youtuber_id)}
    result = {"editors": [], "graphics": [], "youtubers": []}
    for sid, role, recommended, name in db.query(S.id, S.staff_role, S.recommended_load, User.name).outerjoin(
            User, User.id == S.user_id).filter(S.is_active == True, S.staff_role.in_(["editor", "graphics"])):
        active, completed, overdue, due = (es if role == "editor" else gs).get(sid, (0,0,0,0))
        result["editors" if role == "editor" else "graphics"].append({
            "id": sid, "name": name or "", "active": active, "recommended": recommended or 5,
            "completed": completed, "overdue": overdue, "due_today": due})
    for sid, approval, name in db.query(Y.id, Y.approval_required, User.name).outerjoin(
            User, User.id == Y.user_id).filter(Y.is_active == True):
        pending, submitted, in_progress, published = ys.get(sid, (0,0,0,0))
        result["youtubers"].append({"id": sid, "name": name or "", "approval_required": bool(approval),
            "pending": pending, "submitted": submitted, "in_production": in_progress, "published": published})
    return result


@router.get("/team")
def pm_team(db: Session = Depends(get_db), me=Depends(get_pm_or_admin), admin_compact: bool = False,
            pm_compact: bool = False):
    if ((admin_compact and getattr(me, "role", None) == UserRole.admin)
            or (pm_compact and _pm_is_pm(me))):
        return _admin_team_snapshot(db)
    now = datetime.utcnow()
    today = date.today()
    def staff_block(role):
        out = []
        for sp in db.query(ProductionStaffProfile).filter(
                ProductionStaffProfile.staff_role == role,
                ProductionStaffProfile.is_active == True).all():
            if role == "editor":
                base = db.query(VideoTask).filter(VideoTask.cancelled == False, VideoTask.editor_id == sp.id)
                active = base.filter(VideoTask.lifecycle.in_(
                    ["editor_assigned", "editing", "editing_paused", "editing_done", "qc_pending", "qc_changes"])).count()
                completed = base.filter(VideoTask.lifecycle.in_(["ready_for_youtube", "uploaded", "completed"])).count()
                # editor judged on the editor's own deadline, not the teacher deadline
                overdue = base.filter(VideoTask.editor_deadline != None, VideoTask.editor_deadline < now,
                                      ~VideoTask.lifecycle.in_(["uploaded", "completed", "ready_for_youtube"])).count()
                due_today = base.filter(VideoTask.editor_deadline != None, func.date(VideoTask.editor_deadline) == today).count()
            else:
                gbase = db.query(GraphicsTask).filter(GraphicsTask.graphics_id == sp.id, GraphicsTask.task_id.in_(db.query(VideoTask.id).filter(VideoTask.cancelled == False)))
                active = gbase.filter(GraphicsTask.status.in_(["new", "in_progress", "changes"])).count()
                completed = gbase.filter(GraphicsTask.status == "approved").count()
                overdue = 0
                due_today = 0
            out.append({"id": sp.id, "name": sp.user.name if sp.user else "",
                        "active": active, "recommended": sp.recommended_load or 5,
                        "completed": completed, "overdue": overdue, "due_today": due_today})
        return out

    yts = []
    for yp in db.query(YouTuberProfile).filter(YouTuberProfile.is_active == True).all():
        base = db.query(VideoTask).filter(VideoTask.cancelled == False, VideoTask.creator_type == "youtuber",
                                          VideoTask.youtuber_id == yp.id)
        yts.append({
            "id": yp.id, "name": yp.user.name if yp.user else "",
            "approval_required": bool(yp.approval_required),
            "pending": base.filter(VideoTask.lifecycle.in_(["creator_assigned", "creator_working", "changes_required"])).count(),
            "submitted": base.filter(VideoTask.lifecycle.in_(["creator_submitted", "pm_review"])).count(),
            "in_production": base.filter(VideoTask.lifecycle.in_(
                ["approved", "editor_assigned", "editing", "editing_paused", "editing_done", "qc_pending", "qc_changes", "ready_for_youtube"])).count(),
            "published": base.filter(VideoTask.lifecycle.in_(["uploaded", "completed"])).count(),
        })
    return {"editors": staff_block("editor"), "graphics": staff_block("graphics"),
            "youtubers": yts}


@router.get("/team-tracker")
def pm_team_tracker(db: Session = Depends(get_db), me=Depends(get_pm_or_admin), admin_compact: bool = False,
                    pm_compact: bool = False):
    """Live snapshot of the whole team — current/paused/queued/completed per editor and
    graphics designer, with live active-editing time. Read-only."""
    compact = ((admin_compact and getattr(me, "role", None) == UserRole.admin)
               or (pm_compact and _pm_is_pm(me)))
    # The batched query uses window functions. Older MySQL installations retain the existing path.
    dialect = db.get_bind().dialect
    if compact and dialect.name in ("mysql", "mariadb"):
        version = dialect.server_version_info or ()
        minimum = (10, 2) if getattr(dialect, "is_mariadb", False) else (8, 0)
        if version and version < minimum:
            compact = False
    return pc.build_team_tracker(db, admin_compact=compact)


# ============================================================ PEOPLE (dropdowns)
def _pm_teacher_access(db, teacher_ids):
    """Batch the category rules in category_models.teacher_assigned_subjects.

    An inactive category with lingering subject assignments must suppress the
    legacy teacher subjects. Only teachers without assignments use the fallback.
    """
    from collections import defaultdict
    from category_models import Category as Cat, TeacherCategory as TC, CategorySubject as CS, TeacherCategorySubject as TCS
    out = {}
    if not teacher_ids:
        return out
    nios = db.query(Cat.id).filter(Cat.internal_key == "nios").scalar()
    for i in range(0, len(teacher_ids), 800):
        ids = teacher_ids[i:i+800]
        active = defaultdict(set)
        for tid, cid in db.query(TC.teacher_id, TC.category_id).filter(
                TC.teacher_id.in_(ids), TC.status == "active"):
            active[tid].add(cid)
        categories = {}
        for tid, cid, sid, subject, level, display, key in db.query(
                TCS.teacher_id, TCS.category_id, CS.id, CS.name, CS.class_level,
                Cat.display_name, Cat.internal_key).outerjoin(CS, CS.id == TCS.category_subject_id).outerjoin(
                Cat, Cat.id == TCS.category_id).filter(TCS.teacher_id.in_(ids)).order_by(TCS.id):
            info = out.setdefault(tid, {"has_any": True, "in_nios": bool(nios and nios in active[tid]),
                                        "nios": [], "cats": []})
            if cid not in active[tid] or sid is None:
                continue
            name = (subject or "").strip()
            if cid == nios:
                info["nios"].append((name, str(level or "").strip()))
            else:
                if (tid, cid) not in categories:
                    item = {"category": display or "College", "internal_key": key or "", "subjects": []}
                    categories[tid, cid] = item
                    info["cats"].append(item)
                if name:
                    categories[tid, cid]["subjects"].append(name)
    return out


def _pm_production_people(db, role):
    """Projected, grouped assignment options. The definition of active here includes editing_soon."""
    from sqlalchemy import case
    V, S, Y = VideoTask, ProductionStaffProfile, YouTuberProfile
    out = {}
    if role in ("", "editor"):
        def count_states(states):
            return func.count(case((V.lifecycle.in_(states), 1)))
        pending = ["editor_assigned", "editing_soon"]
        reviewed = ["editing_done", "qc_pending", "qc_changes"]
        active = pending + ["editing", "editing_paused"] + reviewed
        done = reviewed + ["ready_for_youtube", "uploaded", "completed"]
        totals = {r[0]:r[1:] for r in db.query(V.editor_id, count_states(active),
            count_states(pending), func.count(V.id), count_states(done)).filter(
            V.cancelled == False, V.editor_id.isnot(None)).group_by(V.editor_id)}
        out["editors"] = []
        for sid, name, load in db.query(S.id, User.name, S.recommended_load).outerjoin(
                User, S.user_id == User.id).filter(S.staff_role == "editor", S.is_active == True):
            a, p, t, d = totals.get(sid, (0, 0, 0, 0))
            out["editors"].append({"id": sid, "name": name or "", "recommended": load or 5,
                                   "active": a, "pending": p, "total": t, "done": d})
    if role in ("", "graphics"):
        out["graphics"] = [{"id": sid, "name": name or "", "recommended": load or 5}
            for sid, name, load in db.query(S.id, User.name, S.recommended_load).outerjoin(
                User, S.user_id == User.id).filter(S.staff_role == "graphics", S.is_active == True)]
    if role in ("", "youtuber"):
        out["youtubers"] = [{"id": sid, "name": name or "", "approval_required": bool(approval)}
            for sid, name, approval in db.query(Y.id, User.name, Y.approval_required).outerjoin(
                User, Y.user_id == User.id).filter(Y.is_active == True)]
    return out


@router.get("/people")
def pm_people(role: str = "", db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Light lists for assignment dropdowns: editors, graphics, youtubers, teachers."""
    compact = _pm_is_pm(me)
    if compact:
        out = _pm_production_people(db, role)
    else:
        out = {}
        if role in ("", "editor"):
            _ed_active = ["editor_assigned", "editing_soon", "editing", "editing_paused",
                          "editing_done", "qc_pending", "qc_changes"]
            eds = db.query(ProductionStaffProfile).filter(
                ProductionStaffProfile.staff_role == "editor",
                ProductionStaffProfile.is_active == True).all()
            out["editors"] = []
            _done_lc = ["editing_done", "qc_pending", "qc_changes", "ready_for_youtube", "uploaded", "completed"]
            for s in eds:
                active = db.query(VideoTask).filter(VideoTask.cancelled == False, VideoTask.editor_id == s.id,
                                                    VideoTask.lifecycle.in_(_ed_active)).count()
                pending = db.query(VideoTask).filter(VideoTask.cancelled == False, VideoTask.editor_id == s.id,
                                                     VideoTask.lifecycle.in_(["editor_assigned", "editing_soon"])).count()
                # total = har video jo kabhi is editor ko mili (filter dropdown me "kon kitni edit kar raha")
                total = db.query(VideoTask).filter(VideoTask.cancelled == False,
                                                   VideoTask.editor_id == s.id).count()
                # done = editing complete / aage badh chuki (actually edited count)
                done = db.query(VideoTask).filter(VideoTask.cancelled == False, VideoTask.editor_id == s.id,
                                                  VideoTask.lifecycle.in_(_done_lc)).count()
                out["editors"].append({"id": s.id, "name": s.user.name if s.user else "",
                                       "recommended": s.recommended_load or 5,
                                       "active": active, "pending": pending,
                                       "total": total, "done": done})
        if role in ("", "graphics"):
            out["graphics"] = [{"id": s.id, "name": s.user.name if s.user else "",
                               "recommended": s.recommended_load or 5}
                              for s in db.query(ProductionStaffProfile).filter(
                                  ProductionStaffProfile.staff_role == "graphics",
                                  ProductionStaffProfile.is_active == True).all()]
        if role in ("", "youtuber"):
            out["youtubers"] = [{"id": y.id, "name": y.user.name if y.user else "",
                                "approval_required": bool(y.approval_required)}
                               for y in db.query(YouTuberProfile).filter(
                                   YouTuberProfile.is_active == True).all()]
    if role in ("", "teacher"):
        if compact:
            T = TeacherProfile
            rows = db.query(T.id, T.subjects, T.subject_classes, User.name).join(
                User, T.user_id == User.id).filter(User.is_active == True).order_by(User.name.asc()).all()
            access = _pm_teacher_access(db, [t.id for t in rows])
        else:
            rows = (db.query(TeacherProfile).join(User, TeacherProfile.user_id == User.id)
                    .filter(User.is_active == True).order_by(User.name.asc()).all())
            try:
                from category_models import teacher_assigned_subjects as _tas
            except Exception:
                _tas = None
        teachers = []
        for t in rows:
            subs = []
            nios_subjects = []
            cats = []
            in_nios = True
            info = access.get(t.id) if compact else (_tas(db, t.id) if _tas else None)
            if info and info.get("has_any"):
                # AUTHORITATIVE: strictly Category Access (image: "Category Access").
                in_nios = bool(info.get("in_nios"))
                for nm, cl in info.get("nios", []):
                    if nm:
                        nios_subjects.append({"name": nm, "class": cl})
                        lbl = (nm + (" " + cl if cl else "")).strip()
                        if lbl not in subs:
                            subs.append(lbl)
                cats = info.get("cats", [])
                for c in cats:
                    for nm in c.get("subjects", []):
                        if nm and nm not in subs:
                            subs.append(nm)
            else:
                # legacy fallback — teacher has NO category rows (older/un-migrated)
                try:
                    for sc in (t.subject_classes or []):
                        nm = (sc.get("subject") or "").strip()
                        cl = str(sc.get("class") or "").strip()
                        label = (nm + (" " + cl if cl else "")).strip()
                        if label and label not in subs:
                            subs.append(label)
                            nios_subjects.append({"name": nm, "class": cl})
                except Exception:
                    pass
                if not subs:
                    try:
                        for nm in (t.subjects or []):
                            nm = (nm or "").strip()
                            if nm and nm not in subs:
                                subs.append(nm)
                                nios_subjects.append({"name": nm, "class": ""})
                    except Exception:
                        pass
            teachers.append({"id": t.id, "name": t.name if compact else (t.user.name if t.user else ""),
                             "subjects": subs, "nios_subjects": nios_subjects,
                             "categories": cats, "in_nios": in_nios})
        out["teachers"] = teachers
    return out


# ============================================================ CREATOR PERFORMANCE
@router.get("/creators")
def pm_creators(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    now = datetime.utcnow()
    try:
        from video_tasks import (VT_COMPLETED_STATUSES as _COMPLETED, _collab_all_ids as _cai,
                                 NOT_SPECIAL as _NS)
    except Exception:
        _COMPLETED = {"approved", "editing_soon", "editing_done", "uploaded"}
        _cai = None
        _NS = None

    def _is_completed(t):
        return (getattr(t, "status", "") or "") in _COMPLETED

    def _is_overdue(t):
        return bool(t.deadline and t.deadline < now and not _is_completed(t))

    # Teacher name map
    tname = {tid: name or "" for tid, name in db.query(TeacherProfile.id, User.name)
             .outerjoin(User, User.id == TeacherProfile.user_id)}
    # All eligible teacher tasks (mirror admin's teacher stats: normal kind, not a pending
    # proposal, not cancelled). Special/project tasks use chapter approval, not status.
    V = VideoTask
    tq = db.query(V.id, V.teacher_id, V.collab_teacher_ids, V.yt_views, V.status, V.deadline,
                  V.on_time, V.submitted_at).filter(VideoTask.creator_type == "teacher",
                                    VideoTask.cancelled.isnot(True),
                                    VideoTask.proposal_ok != "pending")
    if _NS is not None:
        tq = tq.filter(_NS)
    all_tasks = tq.all()

    def _blank(nm):
        return {"name": nm, "videos": 0, "completed": 0, "pending": 0, "overdue": 0,
                "solo_videos": 0, "individual_views": 0, "collab_views": 0, "collab_videos": 0,
                "_otd": 0, "_oth": 0}

    tstats = {}
    collab = {"name": "Collab", "is_collab": True, "videos": 0, "completed": 0,
              "pending": 0, "overdue": 0, "views": 0, "individual_views": 0,
              "collab_views": 0, "collab_videos": 0, "on_time_pct": None}
    collab_seen = set()
    _otd_c = 0
    _oth_c = 0

    for t in all_tasks:
        ids = _cai(t) if _cai else ([t.teacher_id] if t.teacher_id else [])
        is_collab = len(ids) > 1
        v = int(getattr(t, "yt_views", 0) or 0)
        comp = _is_completed(t)
        over = _is_overdue(t)
        if is_collab:
            # count the shared video ONCE in the Collab row
            if t.id not in collab_seen:
                collab_seen.add(t.id)
                collab["videos"] += 1
                collab["collab_videos"] += 1
                if comp:
                    collab["completed"] += 1
                else:
                    collab["pending"] += 1
                if over:
                    collab["overdue"] += 1
                collab["views"] += v
                collab["collab_views"] += v
                _otc = getattr(t, "on_time", None)
                if _otc is None and getattr(t, "submitted_at", None) and t.deadline:
                    _otc = (t.submitted_at <= t.deadline)
                if comp and _otc is not None:
                    _otd_c += 1
                    if _otc:
                        _oth_c += 1
            # each collaborator: the collab video counts toward THEIR totals too (same as views),
            # so a teacher who only does collab work still shows their completions.
            for tid in ids:
                s = tstats.setdefault(tid, _blank(tname.get(tid, "")))
                s["collab_videos"] += 1
                s["videos"] += 1
                s["collab_views"] += v
                if comp:
                    s["completed"] += 1
                else:
                    s["pending"] += 1
                if over:
                    s["overdue"] += 1
                _otm = getattr(t, "on_time", None)
                if _otm is None and getattr(t, "submitted_at", None) and t.deadline:
                    _otm = (t.submitted_at <= t.deadline)
                if comp and _otm is not None:
                    s["_otd"] += 1
                    if _otm:
                        s["_oth"] += 1
        else:
            tid = t.teacher_id
            if not tid:
                continue
            s = tstats.setdefault(tid, _blank(tname.get(tid, "")))
            s["videos"] += 1
            s["solo_videos"] += 1
            if comp:
                s["completed"] += 1
            else:
                s["pending"] += 1
            if over:
                s["overdue"] += 1
            s["individual_views"] += v
            _ot = getattr(t, "on_time", None)
            if _ot is None and getattr(t, "submitted_at", None) and t.deadline:
                _ot = (t.submitted_at <= t.deadline)
            if comp and _ot is not None:
                s["_otd"] += 1
                if _ot:
                    s["_oth"] += 1

    teachers = []
    for tid, s in tstats.items():
        s["id"] = tid
        s["views"] = s["individual_views"] + s["collab_views"]
        s["on_time_pct"] = round(100.0 * s["_oth"] / s["_otd"]) if s["_otd"] else None
        s.pop("_otd", None)
        s.pop("_oth", None)
        if s["videos"] or s["collab_videos"]:
            teachers.append(s)
    teachers.sort(key=lambda x: (x["videos"] + x["collab_videos"]), reverse=True)

    if _otd_c:
        collab["on_time_pct"] = round(100.0 * _oth_c / _otd_c)
    collab_out = [collab] if collab["videos"] else []

    youtubers = []
    from sqlalchemy import case
    Y = YouTuberProfile
    done = V.lifecycle.in_(["uploaded", "completed", "ready_for_youtube"])
    measurable = and_(done, V.published_at != None, V.deadline != None)
    def count_when(condition):
        return func.count(case((condition, 1)))
    stats = db.query(
        V.youtuber_id, func.count(V.id).label("videos"), count_when(done).label("completed"),
        func.sum(V.yt_views).label("views"), count_when(measurable).label("den"),
        count_when(and_(measurable, V.published_at <= V.deadline)).label("hit"),
        count_when(and_(V.deadline < now, ~done)).label("overdue"),
        count_when(V.lifecycle.in_(["uploaded", "completed"])).label("published")
    ).filter(V.cancelled == False, V.creator_type == "youtuber").group_by(V.youtuber_id).subquery()
    for yp in db.query(Y.id, User.name, stats).join(stats, stats.c.youtuber_id == Y.id).outerjoin(
            User, User.id == Y.user_id):
        youtubers.append({"videos": yp.videos, "completed": yp.completed,
                          "pending": yp.videos - yp.completed, "overdue": yp.overdue,
                          "views": int(yp.views or 0),
                          "on_time_pct": round(100.0 * yp.hit / yp.den) if yp.den else None,
                          "name": yp.name or "", "id": yp.id, "published": yp.published})
    youtubers.sort(key=lambda x: x["videos"], reverse=True)

    return {"teachers": teachers, "collab": collab_out, "youtubers": youtubers}


@router.get("/creator-videos")
def pm_creator_videos(teacher_id: int = 0, cat: str = "",
                      db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Drill-down for the Creator Performance chips — the videos behind a teacher's (or the
    Collab row's) Completed / Pending / Overdue count. teacher_id=0 => the Collab bucket."""
    now = datetime.utcnow()
    try:
        from video_tasks import (VT_COMPLETED_STATUSES as _COMPLETED, _collab_all_ids as _cai,
                                 NOT_SPECIAL as _NS)
    except Exception:
        _COMPLETED = {"approved", "editing_soon", "editing_done", "uploaded"}
        _cai = None
        _NS = None
    def _comp(t):
        return (getattr(t, "status", "") or "") in _COMPLETED
    def _over(t):
        return bool(t.deadline and t.deadline < now and not _comp(t))
    V = VideoTask
    tq = db.query(V.id, V.teacher_id, V.collab_teacher_ids, V.yt_views, V.status, V.deadline,
                  V.on_time, V.submitted_at, V.title, V.yt_video_id, V.youtube_url, V.subject).filter(VideoTask.creator_type == "teacher",
                                    VideoTask.cancelled.isnot(True),
                                    VideoTask.proposal_ok != "pending")
    if _NS is not None:
        tq = tq.filter(_NS)
    cat = (cat or "").strip().lower()
    out = []
    for t in tq.all():
        ids = _cai(t) if _cai else ([t.teacher_id] if t.teacher_id else [])
        is_collab = len(ids) > 1
        if teacher_id > 0:
            if teacher_id not in ids:
                continue
        else:
            if not is_collab:
                continue
        if cat == "completed" and not _comp(t):
            continue
        if cat == "pending" and _comp(t):
            continue
        if cat == "overdue" and not _over(t):
            continue
        st = "completed" if _comp(t) else ("overdue" if _over(t) else "pending")
        out.append({"id": t.id, "title": t.title or "Untitled", "state": st,
                    "status": (getattr(t, "status", "") or ""), "views": int(getattr(t, "yt_views", 0) or 0),
                    "on_youtube": bool((getattr(t, "yt_video_id", "") or "").strip() or (t.youtube_url or "").strip()),
                    "deadline": pc._dt(t.deadline), "subject": t.subject or "",
                    "is_collab": is_collab, "youtube_url": t.youtube_url or ""})
    out.sort(key=lambda x: x["views"], reverse=True)
    return {"videos": out, "count": len(out)}


# ============================================================ REAL-TIME VIEWS
@router.get("/views")
def pm_views(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    V = VideoTask
    vids = db.query(V.id, V.teacher_id, V.collab_teacher_ids, V.yt_views, V.creator_type,
                    V.editor_id, V.youtuber_id, V.title, V.ref_code, V.video_type, V.youtube_url,
                    V.published_at).filter(V.yt_video_id != None, V.yt_video_id != "").all()
    uploaded = len(vids)
    total_views = sum(int(t.yt_views or 0) for t in vids)
    pending_upload = db.query(func.count(V.id)).filter(V.lifecycle == "ready_for_youtube").scalar()
    creators_for = _pm_creator_names(db)
    try:
        from video_tasks import _collab_all_ids as _cai, _teacher_name as _ctn
    except Exception:
        _cai = _ctn = None
    by_creator = {}
    videos = []
    for t in vids:
        v = int(t.yt_views or 0)
        real_name, real_ctype = creators_for(t)
        is_collab = False
        team = []
        if _cai:
            try:
                _ids = _cai(t)
                is_collab = len(_ids) > 1
                if is_collab and _ctn:
                    team = sorted({creators_for.teachers[i] for i in _ids if creators_for.teachers.get(i)})
            except Exception:
                is_collab = False
        # collab video -> TEAM-specific bucket: same set of teachers merge into one "Collab"
        # row, a different set of teachers becomes its own separate "Collab" row (no mixing).
        if is_collab:
            gname = ("Collab: " + " + ".join(team)) if team else "Collab"
            gctype = "collab"
        else:
            gname, gctype = (real_name or "Unknown"), real_ctype
        key = (gname or "Unknown") + "|" + gctype
        c = by_creator.setdefault(key, {"name": gname or "Unknown", "creator_type": gctype.lower(),
                                        "views": 0, "videos": 0, "is_collab": is_collab,
                                        "collab_names": team})
        c["views"] += v; c["videos"] += 1
        videos.append({"id": t.id, "title": t.title or "Untitled", "ref_code": t.ref_code or "",
                       "creator": real_name or "Unknown", "creator_type": real_ctype.lower(),
                       "is_collab": is_collab, "collab_names": team,
                       "video_type": t.video_type or "", "views": v,
                       "youtube_url": t.youtube_url or "", "published_at": pc._dt(t.published_at)})
    creators = sorted(by_creator.values(), key=lambda x: x["views"], reverse=True)
    for c in creators:
        c["share"] = round(100.0 * c["views"] / total_views, 1) if total_views else 0
    videos.sort(key=lambda x: x["views"], reverse=True)
    highest = videos[0] if videos else None
    return {"total_views": total_views, "uploaded": uploaded, "pending_upload": pending_upload,
            "highest": highest, "by_creator": creators, "videos": videos[:50]}


# ============================================================ GLOBAL SEARCH
@router.get("/search")
def pm_search(q: str = "", db: Session = Depends(get_db), me=Depends(get_pm_or_admin), compact: bool = False):
    q = (q or "").strip()
    if len(q) < 2:
        return {"results": []}
    like = "%" + q + "%"
    ids = {}  # id -> matched-on label

    def add(rows, label):
        for t in rows:
            ids.setdefault(t.id, label)

    # direct fields on the task
    add(db.query(VideoTask.id).filter(or_(
        VideoTask.ref_code.like(like), VideoTask.title.like(like),
        VideoTask.yt_video_id.like(like), VideoTask.subject.like(like),
        VideoTask.channel_name.like(like))).limit(30).all(), "Task")

    # by teacher name
    tps = db.query(TeacherProfile.id).join(User, TeacherProfile.user_id == User.id).filter(User.name.like(like)).all()
    if tps:
        tids = [t.id for t in tps]
        add(db.query(VideoTask.id).filter(VideoTask.teacher_id.in_(tids)).limit(30).all(), "Teacher")

    # by youtuber name
    yps = db.query(YouTuberProfile.id).join(User, YouTuberProfile.user_id == User.id).filter(User.name.like(like)).all()
    if yps:
        yids = [y.id for y in yps]
        add(db.query(VideoTask.id).filter(VideoTask.creator_type == "youtuber", VideoTask.youtuber_id.in_(yids)).limit(30).all(), "YouTuber")

    # by editor / graphics name
    sps = db.query(ProductionStaffProfile.id, ProductionStaffProfile.staff_role).join(User, ProductionStaffProfile.user_id == User.id).filter(User.name.like(like)).all()
    eids = [s.id for s in sps if s.staff_role == "editor"]
    gids = [s.id for s in sps if s.staff_role == "graphics"]
    if eids:
        add(db.query(VideoTask.id).filter(VideoTask.cancelled == False, VideoTask.editor_id.in_(eids)).limit(30).all(), "Editor")
    if gids:
        add(db.query(VideoTask.id).filter(VideoTask.cancelled == False, VideoTask.graphics_id.in_(gids)).limit(30).all(), "Graphics")

    if not ids:
        return {"results": []}
    if compact:
        # Global search only needs four display values and the record ID.
        rows = (db.query(VideoTask.id, VideoTask.title, VideoTask.ref_code, VideoTask.creator_type,
                         VideoTask.youtuber_id, VideoTask.teacher_id, VideoTask.editor_id)
                .filter(VideoTask.id.in_(list(ids))).order_by(VideoTask.updated_at.desc()).limit(20).all())
        def names(model, field):
            keys = {getattr(t, field) for t in rows if getattr(t, field)}
            if not keys:
                return {}
            return dict(db.query(model.id, User.name).join(User, User.id == model.user_id)
                        .filter(model.id.in_(keys)).all())
        teachers = names(TeacherProfile, "teacher_id")
        staff = names(ProductionStaffProfile, "editor_id")
        creators = names(YouTuberProfile, "youtuber_id")
        def creator(t):
            if t.creator_type == "youtuber":
                return creators.get(t.youtuber_id)
            if t.creator_type == "editor":
                return staff.get(t.editor_id)
            return teachers.get(t.teacher_id)
        return {"results": [{"id": t.id, "title": t.title or "", "ref_code": t.ref_code or "",
                             "creator_name": creator(t) or "", "match": ids[t.id]} for t in rows]}
    tasks = db.query(VideoTask).filter(VideoTask.id.in_(list(ids.keys()))).order_by(VideoTask.updated_at.desc()).limit(20).all()
    out = []
    for t in tasks:
        o = pc.task_out(db, t, light=True)
        o["match"] = ids.get(t.id, "Task")
        out.append(o)
    return {"results": out}


# ============================================================ PERSON PROFILE
def _pm_person_tasks(db, kind, pid, now, month_start, done):
    """Only the fields needed by the staff detail panel. At most 80 rows."""
    V, G, E = VideoTask, GraphicsTask, EditingSession
    q = db.query(V.id, V.title, V.ref_code, V.lifecycle, V.deadline, V.updated_at).filter(V.cancelled == False)
    if kind == "editor":
        sessions = db.query(E.task_id, func.sum(E.duration_seconds).label("seconds")).filter(
            E.editor_id == pid).group_by(E.task_id).subquery()
        q = q.add_columns(sessions.c.seconds).outerjoin(sessions, sessions.c.task_id == V.id).filter(
            V.editor_id == pid).order_by(V.updated_at.desc())
    else:
        q = q.add_columns(G.status, G.approved_at).join(G, G.task_id == V.id).filter(
            G.graphics_id == pid).order_by(G.created_at.desc())
    tasks = []
    for row in q.limit(80):
        if kind == "editor":
            complete = row.lifecycle in done
            active = row.lifecycle in ("editor_assigned", "editing", "editing_paused", "editing_done", "qc_pending", "qc_changes")
            stamp = row.updated_at
        else:
            complete = row.status == "approved"
            active = row.status in ("new", "in_progress", "changes")
            stamp = row.approved_at
        tasks.append({"id": row.id, "title": row.title or "", "ref_code": row.ref_code or "",
                      "lifecycle": row.lifecycle or "", "deadline": pc._dt_raw(row.deadline) if row.deadline else "",
                      "editing_hours": round(float(row.seconds or 0) / 3600.0, 1) if kind == "editor" else None,
                      "active": active, "completed": complete,
                      "overdue": kind == "editor" and row.deadline is not None and row.deadline < now and not complete,
                      "this_month": bool(complete and stamp and stamp >= month_start)})
    return tasks


@router.get("/person/{kind}/{pid}")
def pm_person(kind: str, pid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin),
              tasks_only: bool = False):
    kind = (kind or "").lower()
    now = datetime.utcnow()
    month_start = datetime(now.year, now.month, 1)
    done = ["uploaded", "completed", "ready_for_youtube"]

    compact = _pm_is_pm(me)
    def recent_cards(tasks):
        batch = pc.prefetch_task_cards(db, tasks) if compact else None
        counts = pc.comment_count_map(db, [t.id for t in tasks]) if compact else {}
        return [pc.task_out(db, t, light=True, prefetch=batch,
                            comment_count=counts.get(t.id, 0) if compact else None) for t in tasks]

    if kind in ("editor", "graphics"):
        profile = db.query(ProductionStaffProfile).filter(
            ProductionStaffProfile.id == pid, ProductionStaffProfile.staff_role == kind)
        if compact and tasks_only:
            profile = profile.with_entities(ProductionStaffProfile.id)
        else:
            profile = profile.options(defer(ProductionStaffProfile.photo_b64))
        sp = profile.first()
        if not sp:
            raise HTTPException(404, "Not found")
        if compact:
            all_tasks = _pm_person_tasks(db, kind, pid, now, month_start, done)
            if tasks_only:
                return {"all_tasks": all_tasks}
        name = sp.user.name if sp.user else ""
        if kind == "editor":
            base = db.query(VideoTask).options(defer(VideoTask.thumbnail_b64)).filter(VideoTask.cancelled == False, VideoTask.editor_id == pid)
            active = base.filter(VideoTask.lifecycle.in_(["editor_assigned", "editing", "editing_paused", "editing_done", "qc_pending", "qc_changes"])).count()
            completed = base.filter(VideoTask.lifecycle.in_(done)).count()
            completed_m = base.filter(VideoTask.lifecycle.in_(done), VideoTask.updated_at >= month_start).count()
            overdue = base.filter(VideoTask.deadline != None, VideoTask.deadline < now, ~VideoTask.lifecycle.in_(done)).count()
            secs = db.query(func.coalesce(func.sum(EditingSession.duration_seconds), 0)).filter(EditingSession.editor_id == pid).scalar() or 0
            comp = base.filter(VideoTask.lifecycle.in_(done), VideoTask.published_at != None, VideoTask.deadline != None).all()
            ot_den = len(comp); ot_hit = sum(1 for t in comp if t.published_at <= t.deadline)
            stats = {"active": active, "completed": completed, "completed_this_month": completed_m,
                     "overdue": overdue, "active_hours": round(float(secs) / 3600.0, 1),
                     "on_time_pct": round(100.0 * ot_hit / ot_den) if ot_den else None,
                     "recommended_load": sp.recommended_load or 5}
            recent = base.order_by(VideoTask.updated_at.desc()).limit(8).all()
            _act = base.filter(VideoTask.lifecycle.in_(["editor_assigned", "editing", "editing_paused", "editing_done", "qc_pending", "qc_changes"])).order_by(VideoTask.updated_at.desc()).all()
            active_tasks = []
            totals = dict(db.query(EditingSession.task_id, func.sum(EditingSession.duration_seconds)).filter(
                EditingSession.editor_id == pid).group_by(EditingSession.task_id).all()) if compact and _act else {}
            for _t in _act:
                _ts = (totals.get(_t.id) if compact else db.query(func.coalesce(func.sum(EditingSession.duration_seconds), 0)).filter(
                    EditingSession.editor_id == pid, EditingSession.task_id == _t.id).scalar()) or 0
                active_tasks.append({
                    "id": _t.id, "title": _t.title or "", "ref_code": _t.ref_code or "",
                    "lifecycle": _t.lifecycle or "",
                    "deadline": pc._dt_raw(_t.deadline) if _t.deadline else "",
                    "editing_hours": round(float(_ts) / 3600.0, 1),
                    "editing_started": (pc._dt(_t.editing_started_at) if getattr(_t, "editing_started_at", None) else ""),
                })
            if not compact:
                _all = base.order_by(VideoTask.updated_at.desc()).limit(80).all()
                all_tasks = []
                for _t in _all:
                    _done2 = _t.lifecycle in done
                    _act2 = _t.lifecycle in ("editor_assigned", "editing", "editing_paused", "editing_done", "qc_pending", "qc_changes")
                    _ov2 = (_t.deadline is not None and _t.deadline < now and not _done2)
                    _ts2 = db.query(func.coalesce(func.sum(EditingSession.duration_seconds), 0)).filter(
                        EditingSession.editor_id == pid, EditingSession.task_id == _t.id).scalar() or 0
                    all_tasks.append({
                        "id": _t.id, "title": _t.title or "", "ref_code": _t.ref_code or "",
                        "lifecycle": _t.lifecycle or "",
                        "deadline": pc._dt_raw(_t.deadline) if _t.deadline else "",
                        "editing_hours": round(float(_ts2) / 3600.0, 1),
                        "active": _act2, "completed": _done2, "overdue": _ov2,
                        "this_month": bool(_done2 and _t.updated_at and _t.updated_at >= month_start),
                    })
        else:
            gbase = db.query(GraphicsTask).filter(GraphicsTask.graphics_id == pid, GraphicsTask.task_id.in_(db.query(VideoTask.id).filter(VideoTask.cancelled == False)))
            active = gbase.filter(GraphicsTask.status.in_(["new", "in_progress", "changes"])).count()
            completed = gbase.filter(GraphicsTask.status == "approved").count()
            completed_m = gbase.filter(GraphicsTask.status == "approved", GraphicsTask.approved_at != None, GraphicsTask.approved_at >= month_start).count()
            gts = gbase.filter(GraphicsTask.status == "approved", GraphicsTask.started_at != None, GraphicsTask.approved_at != None).all()
            hrs = [((g.approved_at - g.started_at).total_seconds() / 3600.0) for g in gts]
            stats = {"active": active, "completed": completed, "completed_this_month": completed_m,
                     "overdue": 0, "avg_hours": round(sum(hrs) / len(hrs), 1) if hrs else 0,
                     "on_time_pct": None, "recommended_load": sp.recommended_load or 5}
            task_ids = [g.task_id for g in gbase.order_by(GraphicsTask.created_at.desc()).limit(8).all()]
            recent = db.query(VideoTask).filter(VideoTask.id.in_(task_ids)).all() if task_ids else []
            active_tasks = [{"id": t.id, "title": t.title or "", "ref_code": t.ref_code or "",
                             "lifecycle": t.lifecycle or "", "editing_hours": None,
                             "deadline": pc._dt_raw(t.deadline) if t.deadline else "", "editing_started": ""}
                            for t in recent]
            if not compact:
                all_tasks = []
                for g in gbase.order_by(GraphicsTask.created_at.desc()).limit(80).all():
                    gt = db.query(VideoTask).filter(VideoTask.id == g.task_id).first()
                    if not gt:
                        continue
                    _doneg = (g.status == "approved")
                    all_tasks.append({
                        "id": gt.id, "title": gt.title or "", "ref_code": gt.ref_code or "",
                        "lifecycle": gt.lifecycle or "", "editing_hours": None,
                        "deadline": pc._dt_raw(gt.deadline) if gt.deadline else "",
                        "active": g.status in ("new", "in_progress", "changes"),
                        "completed": _doneg, "overdue": False,
                        "this_month": bool(_doneg and g.approved_at and g.approved_at >= month_start),
                    })
        return {"kind": kind, "name": name, "stats": stats,
                "active_tasks": active_tasks, "all_tasks": all_tasks,
                "recent": recent_cards(recent)}

    if kind == "youtuber":
        yp = db.query(YouTuberProfile).options(defer(YouTuberProfile.photo_b64)).filter(YouTuberProfile.id == pid).first()
        if not yp:
            raise HTTPException(404, "Not found")
        base = db.query(VideoTask).options(defer(VideoTask.thumbnail_b64)).filter(VideoTask.creator_type == "youtuber", VideoTask.youtuber_id == pid, VideoTask.cancelled == False)
        stats = {"pending": base.filter(VideoTask.lifecycle.in_(["creator_assigned", "creator_working", "changes_required"])).count(),
                 "submitted": base.filter(VideoTask.lifecycle.in_(["creator_submitted", "pm_review"])).count(),
                 "in_production": base.filter(VideoTask.lifecycle.in_(["approved", "editor_assigned", "editing", "editing_paused", "editing_done", "qc_pending", "qc_changes", "ready_for_youtube"])).count(),
                 "published": base.filter(VideoTask.lifecycle.in_(["uploaded", "completed"])).count(),
                 "total_views": db.query(func.coalesce(func.sum(VideoTask.yt_views), 0)).filter(VideoTask.creator_type == "youtuber", VideoTask.youtuber_id == pid).scalar() or 0,
                 "approval_required": bool(yp.approval_required)}
        recent = base.order_by(VideoTask.updated_at.desc()).limit(8).all()
        return {"kind": kind, "name": yp.user.name if yp.user else "", "stats": stats,
                "recent": recent_cards(recent)}

    raise HTTPException(400, "Invalid person kind")


# ============================================================ ANALYTICS
@router.get("/admin-analytics")
def admin_analytics(days: int = 30, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """System-level production analytics for Admin oversight. Real task data only —
    every metric is traceable to VideoTask / GraphicsTask / EditingSession rows."""
    now = datetime.utcnow()
    start = now - timedelta(days=max(1, min(365, days)))
    _done = ["uploaded", "completed"]
    _editing_states = ["editor_assigned", "editing", "editing_paused", "editing_done"]

    from collections import defaultdict
    from sqlalchemy import case
    V, G, S, Y = VideoTask, GraphicsTask, ProductionStaffProfile, YouTuberProfile
    all_active = db.query(V.id, V.creator_type, V.teacher_id, V.youtuber_id, V.editor_id, V.title,
        V.ref_code, V.lifecycle, V.deadline, V.submitted_at, V.editing_done_at, V.editing_started_at,
        V.quality_rating, V.youtube_url, V.yt_views).filter(V.cancelled == False).all()
    edits, videos, graphics = defaultdict(list), defaultdict(list), defaultdict(list)
    for task in all_active:
        edits[task.editor_id].append(task)
        if task.creator_type == "youtuber":
            videos[task.youtuber_id].append(task)
    for row in db.query(G.graphics_id, G.status, G.started_at, G.approved_at, G.quality_rating):
        graphics[row.graphics_id].append(row)
    staff = db.query(S.id, S.staff_role, User.name).outerjoin(User, User.id == S.user_id).filter(
        S.staff_role.in_(["graphics", "editor"])).all()

    def has(t, *st):
        return t.lifecycle in st

    # ---- TASK HEALTH (9 canonical buckets) ----
    task_health = {
        "assigned": sum(1 for t in all_active if t.lifecycle not in ("", "created")),
        "completed": sum(1 for t in all_active if has(t, "completed", "uploaded")),
        "pending": sum(1 for t in all_active if t.lifecycle not in _done and t.lifecycle not in ("", "created")),
        "overdue": sum(1 for t in all_active if t.deadline and t.deadline < now and t.lifecycle not in _done),
        "pm_review": sum(1 for t in all_active if has(t, "pm_review", "creator_submitted")),
        "editing": sum(1 for t in all_active if t.lifecycle in _editing_states),
        "qc_pending": sum(1 for t in all_active if has(t, "qc_pending")),
        "ready_for_youtube": sum(1 for t in all_active if has(t, "ready_for_youtube")),
        "uploaded": sum(1 for t in all_active if has(t, "uploaded", "completed")),
    }

    # ---- TEACHERS (assigned / submitted / approved / reshoot / overdue / output) ----
    teacher_tasks = [t for t in all_active if (t.creator_type or "teacher") == "teacher"]
    # BATCH teacher names for the DISTINCT teachers (was 1 query PER task = N+1)
    _atids = list({t.teacher_id for t in all_active if t.teacher_id})
    _aname = {}
    for offset in range(0, len(_atids), 800):
        for _tid, _nm in db.query(TeacherProfile.id, User.name).join(
                User, TeacherProfile.user_id == User.id).filter(TeacherProfile.id.in_(_atids[offset:offset + 800])):
            _aname[_tid] = _nm or ""
    tmap = {}
    for t in teacher_tasks:
        name = (_aname.get(t.teacher_id) or "Unassigned") if t.teacher_id else "Unassigned"
        d = tmap.setdefault(t.teacher_id or 0, {"name": name, "assigned": 0, "submitted": 0,
                                                "approved": 0, "reshoot": 0, "overdue": 0, "output": 0})
        d["assigned"] += 1
        if t.submitted_at or t.lifecycle not in ("", "created", "creator_assigned", "creator_working"):
            d["submitted"] += 1
        if t.lifecycle not in ("", "created", "creator_assigned", "creator_working", "pm_review", "changes_required", "reshoot_required"):
            d["approved"] += 1
        if t.lifecycle == "reshoot_required":
            d["reshoot"] += 1
        if t.deadline and t.deadline < now and t.lifecycle not in _done:
            d["overdue"] += 1
        if t.lifecycle in _done:
            d["output"] += 1
    teachers = sorted(tmap.values(), key=lambda x: -x["output"])
    teachers_total = {k: sum(r[k] for r in teachers) for k in ("assigned", "submitted", "approved", "reshoot", "overdue", "output")}

    # ---- GRAPHICS (assigned / completed / approval_pending / changes / rating / turnaround) ----
    gfx = [p for p in staff if p.staff_role == "graphics"]
    gfx_rows = []
    for sp in gfx:
        gts = graphics[sp.id]
        completed_g = [g for g in gts if g.status == "approved"]
        turns = [((g.approved_at - g.started_at).total_seconds() / 3600.0)
                 for g in completed_g if g.started_at and g.approved_at]
        ratings = [g.quality_rating for g in completed_g if g.quality_rating]
        gfx_rows.append({
            "name": sp.name or "",
            "assigned": len(gts),
            "completed": len(completed_g),
            "approval_pending": sum(1 for g in gts if g.status == "submitted"),
            "changes": sum(1 for g in gts if g.status == "changes"),
            "rating": round(sum(ratings) / len(ratings), 1) if ratings else 0,
            "turnaround": round(sum(turns) / len(turns), 1) if turns else 0,
        })
    gfx_rows.sort(key=lambda x: -x["completed"])
    gfx_total = {"assigned": sum(r["assigned"] for r in gfx_rows), "completed": sum(r["completed"] for r in gfx_rows),
                 "approval_pending": sum(r["approval_pending"] for r in gfx_rows), "changes": sum(r["changes"] for r in gfx_rows),
                 "rating": round(sum(r["rating"] for r in gfx_rows if r["rating"]) / max(1, sum(1 for r in gfx_rows if r["rating"])), 1) if any(r["rating"] for r in gfx_rows) else 0}

    # ---- EDITORS (assigned / active / completed / changes / overdue / quality / turnaround) ----
    eds = [p for p in staff if p.staff_role == "editor"]
    ed_rows = []
    for sp in eds:
        ets = edits[sp.id]
        completed_e = [t for t in ets if t.lifecycle in ["editing_done", "qc_pending", "ready_for_youtube", "uploaded", "completed"]]
        turns = [((t.editing_done_at - t.editing_started_at).total_seconds() / 3600.0)
                 for t in ets if t.editing_started_at and t.editing_done_at and t.editing_done_at >= t.editing_started_at]
        ratings = [t.quality_rating for t in ets if t.quality_rating]
        ed_rows.append({
            "name": sp.name or "",
            "assigned": len(ets),
            "active": sum(1 for t in ets if t.lifecycle in ["editing", "editing_paused"]),
            "completed": len(completed_e),
            "changes": sum(1 for t in ets if t.lifecycle == "qc_changes"),
            "overdue": sum(1 for t in ets if t.deadline and t.deadline < now and t.lifecycle not in _done),
            "quality": round(sum(ratings) / len(ratings), 1) if ratings else 0,
            "turnaround": round(sum(turns) / len(turns), 1) if turns else 0,
        })
    ed_rows.sort(key=lambda x: -x["completed"])
    ed_total = {k: sum(r[k] for r in ed_rows) for k in ("assigned", "active", "completed", "changes", "overdue")}
    ed_total["quality"] = round(sum(r["quality"] for r in ed_rows if r["quality"]) / max(1, sum(1 for r in ed_rows if r["quality"])), 1) if any(r["quality"] for r in ed_rows) else 0

    # ---- YOUTUBERS (proposed / assigned / active / completed / uploaded / views) ----
    yts = db.query(Y.id, User.name).outerjoin(User, Y.user_id == User.id).all()
    creator_names = {yp.id: yp.name or "" for yp in yts}
    yt_rows = []
    for yp in yts:
        yts_tasks = videos[yp.id]
        yt_rows.append({
            "name": yp.name or "",
            "proposed": sum(1 for t in yts_tasks if t.lifecycle in ["created", "pm_review"]),
            "assigned": len(yts_tasks),
            "active": sum(1 for t in yts_tasks if t.lifecycle in _editing_states + ["editing", "editing_paused", "qc_pending", "qc_changes"]),
            "completed": sum(1 for t in yts_tasks if t.lifecycle in _done),
            "uploaded": sum(1 for t in yts_tasks if t.lifecycle in _done and t.youtube_url),
            "views": sum(int(t.yt_views or 0) for t in yts_tasks),
        })
    yt_rows.sort(key=lambda x: -x["views"])
    yt_total = {k: sum(r[k] for r in yt_rows) for k in ("proposed", "assigned", "active", "completed", "uploaded", "views")}

    # ---- MAJOR DELAYS (most overdue active tasks) ----
    delays = []
    for t in all_active:
        if t.deadline and t.deadline < now and t.lifecycle not in _done:
            od_h = (now - t.deadline).total_seconds() / 3600.0
            cname = ""
            if (t.creator_type or "") == "youtuber" and t.youtuber_id:
                cname = creator_names.get(t.youtuber_id, "")
            elif t.teacher_id:
                cname = _aname.get(t.teacher_id, "")
            delays.append({"id": t.id, "title": t.title or "", "ref_code": t.ref_code or "",
                           "stage": pc.LC.get(t.lifecycle, t.lifecycle), "creator": cname,
                           "overdue_hours": round(od_h, 1)})
    delays.sort(key=lambda x: -x["overdue_hours"])
    delays = delays[:20]

    # ---- REVIEW QUEUES (pending decisions) ----
    review_queues = {
        "pm_review": sum(1 for t in all_active if t.lifecycle in ["pm_review", "creator_submitted"]),
        "thumbnail_review": db.query(GraphicsTask).filter(GraphicsTask.status == "submitted").count(),
        "qc_review": sum(1 for t in all_active if t.lifecycle == "qc_pending"),
        "proposals": sum(1 for t in all_active if t.lifecycle == "created" and (t.creator_type or "") == "youtuber"),
    }

    # ---- TREND (weekly created vs completed, last 8 weeks) ----
    trend = _pm_weekly_trend(db, now)

    return {
        "task_health": task_health,
        "teachers": {"total": teachers_total, "rows": teachers[:10]},
        "graphics": {"total": gfx_total, "rows": gfx_rows},
        "editors": {"total": ed_total, "rows": ed_rows},
        "youtubers": {"total": yt_total, "rows": yt_rows},
        "major_delays": delays,
        "review_queues": review_queues,
        "trend": trend,
    }


def _pm_weekly_trend(db, now):
    from sqlalchemy import case
    V = VideoTask
    # The original published metric includes cancelled videos, the created metric does not.
    windows = [(now - timedelta(days=(w + 1) * 7), now - timedelta(days=w * 7))
               for w in range(7, -1, -1)]
    cols = []
    for first, end in windows:
        cols.extend([func.count(case((and_(V.cancelled == False, V.created_at >= first, V.created_at < end), 1))),
                     func.count(case((and_(V.published_at >= first, V.published_at < end), 1)))])
    totals = db.query(*cols).filter(or_(V.created_at >= windows[0][0], V.published_at >= windows[0][0])).one()
    trend = [{"label": end.strftime("%d %b"), "created": totals[i*2], "completed": totals[i*2+1]}
             for i, (_, end) in enumerate(windows)]

    return trend


@router.get("/analytics")
def pm_analytics(days: int = 30, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    now = datetime.utcnow()
    start = now - timedelta(days=max(1, min(365, days)))
    done_states = ["uploaded", "completed"]

    # ---- pull a modest working set, compute in Python (dialect-safe) ----
    from sqlalchemy import case
    from collections import defaultdict
    V, G, S = VideoTask, GraphicsTask, ProductionStaffProfile
    completed = db.query(V.editor_id, V.video_type, V.created_at, V.published_at, V.deadline,
                         V.revision_count, V.editing_seconds).filter(
        V.cancelled == False, V.published_at >= start).all()
    def count_when(condition):
        return func.count(case((condition, 1)))
    created_ct, active_ct, overdue_ct = db.query(
        count_when(V.created_at >= start),
        count_when(~V.lifecycle.in_(done_states + [""])),
        count_when(and_(V.deadline < now, ~V.lifecycle.in_(done_states)))
    ).filter(V.cancelled == False).one()

    # overview aggregates
    prod_hours = []
    on_time_hit = on_time_den = 0
    first_pass = 0
    for t in completed:
        if t.created_at and t.published_at:
            prod_hours.append((t.published_at - t.created_at).total_seconds() / 3600.0)
        if t.deadline:
            on_time_den += 1
            if t.published_at <= t.deadline:
                on_time_hit += 1
        if (t.revision_count or 0) == 0:
            first_pass += 1
    n_done = len(completed)
    overview = {
        "created": created_ct,
        "completed": n_done,
        "pending": active_ct,
        "overdue": overdue_ct,
        "on_time_pct": round(100.0 * on_time_hit / on_time_den) if on_time_den else None,
        "avg_production_hours": round(sum(prod_hours) / len(prod_hours), 1) if prod_hours else None,
        "qc_first_pass_pct": round(100.0 * first_pass / n_done) if n_done else None,
    }

    # ---- long vs short classification (CANONICAL — same rule everywhere; rapid != short) ----
    import performance_core as _PC
    def _is_short(vt):
        return _PC.format_category(_PC.get_video_format(vt)) == "short"
    from models import VideoTaskChapter as C
    _ed_chaps, _gfx_chaps = defaultdict(list), defaultdict(list)
    _ed_done, _gfx_done = defaultdict(list), defaultdict(list)
    for v in completed:
        _ed_done[v.editor_id].append(v)
    for c in db.query(C.editor_id, C.graphics_id, C.edit_state, C.thumbnail_link,
                      C.editing_started_at, C.edited_at, C.deadline, C.qc_revision, V.video_type
                      ).outerjoin(V, V.id == C.task_id).filter(
            or_(and_(C.edit_state == "edited", C.editor_id != None),
                and_(C.graphics_id != None, C.thumbnail_link != ""))):
        if c.edit_state == "edited" and c.editor_id is not None:
            _ed_chaps[c.editor_id].append(c)
        if c.graphics_id is not None and (c.thumbnail_link or "").strip():
            _gfx_chaps[c.graphics_id].append(c)
    for g in db.query(G.graphics_id, G.started_at, G.approved_at, G.revision_count, V.video_type
                      ).outerjoin(V, V.id == G.task_id).filter(
            G.status == "approved", G.approved_at >= start):
        _gfx_done[g.graphics_id].append(g)
    staff = db.query(S.id, S.staff_role, User.name).outerjoin(User, S.user_id == User.id).filter(
        S.staff_role.in_(["editor", "graphics"])).all()

    def _secs_task(t):
        try:
            return int(getattr(t, "editing_seconds", 0) or 0)
        except Exception:
            return 0

    def _secs_chap(c):
        st = getattr(c, "editing_started_at", None); en = getattr(c, "edited_at", None)
        return int((en - st).total_seconds()) if (st and en and en > st) else 0

    editors = [sp for sp in staff if sp.staff_role == "editor"]

    def _ed_row(sp, cat):
        want_short = (cat == "short")
        etasks = [t for t in _ed_done[sp.id] if _is_short(t.video_type) == want_short]
        chaps = [c for c in _ed_chaps.get(sp.id, []) if _is_short(c.video_type or "") == want_short]
        vids = len(etasks) + len(chaps)
        if not vids:
            return None
        secs = sum(_secs_task(t) for t in etasks) + sum(_secs_chap(c) for c in chaps)
        ot_den = sum(1 for t in etasks if t.deadline) + sum(1 for c in chaps if getattr(c, "deadline", None))
        ot_hit = sum(1 for t in etasks if t.deadline and t.published_at and t.published_at <= t.deadline)
        ot_hit += sum(1 for c in chaps if getattr(c, "deadline", None) and getattr(c, "edited_at", None) and c.edited_at <= c.deadline)
        revs = sum((t.revision_count or 0) for t in etasks) + sum((getattr(c, "qc_revision", 0) or 0) for c in chaps)
        return {"name": sp.name or "", "videos": vids,
                "active_hours": round(secs / 3600.0, 1),
                "avg_hours": round((secs / 3600.0) / vids, 1) if vids else 0,
                "on_time_pct": round(100.0 * ot_hit / ot_den) if ot_den else None,
                "revisions": revs}

    editors_long, editors_short = [], []
    for sp in editors:
        rl = _ed_row(sp, "long"); rs = _ed_row(sp, "short")
        if rl:
            editors_long.append(rl)
        if rs:
            editors_short.append(rs)
    editors_long.sort(key=lambda x: -x["videos"])
    editors_short.sort(key=lambda x: -x["videos"])
    # combined list (backward compatible) — long + short merged per editor
    _ed_comb = {}
    for r in editors_long + editors_short:
        c = _ed_comb.setdefault(r["name"], {"name": r["name"], "videos": 0, "active_hours": 0.0,
                                            "revisions": 0, "_othit": 0, "_otden": 0})
        c["videos"] += r["videos"]; c["active_hours"] += r["active_hours"]; c["revisions"] += r["revisions"]
    ed_rows = sorted(_ed_comb.values(), key=lambda x: -x["videos"])
    for r in ed_rows:
        r["active_hours"] = round(r["active_hours"], 1)
        r["avg_hours"] = round(r["active_hours"] / r["videos"], 1) if r["videos"] else 0
        r.pop("_othit", None); r.pop("_otden", None)

    # ---- graphics performance (also split long vs short by the task's video_type) ----
    gfx = [sp for sp in staff if sp.staff_role == "graphics"]

    def _gfx_row(sp, cat, gts_all):
        want_short = (cat == "short")
        gts = [g for g in gts_all if _is_short(g.video_type or "") == want_short]
        chaps = [c for c in _gfx_chaps.get(sp.id, []) if _is_short(c.video_type or "") == want_short]
        cnt = len(gts) + len(chaps)
        if not cnt:
            return None
        design_h = [((g.approved_at - g.started_at).total_seconds() / 3600.0)
                    for g in gts if g.started_at and g.approved_at]
        revs = sum((g.revision_count or 0) for g in gts)
        return {"name": sp.name or "", "thumbnails": cnt,
                "avg_hours": round(sum(design_h) / len(design_h), 1) if design_h else 0,
                "revisions": revs}

    gfx_rows, gfx_long, gfx_short = [], [], []
    for sp in gfx:
        gts_all = _gfx_done[sp.id]
        rl = _gfx_row(sp, "long", gts_all); rs = _gfx_row(sp, "short", gts_all)
        if rl:
            gfx_long.append(rl)
        if rs:
            gfx_short.append(rs)
        tot = (len(gts_all) + len(_gfx_chaps.get(sp.id, [])))
        if tot:
            design_h = [((g.approved_at - g.started_at).total_seconds() / 3600.0)
                        for g in gts_all if g.started_at and g.approved_at]
            gfx_rows.append({"name": sp.name or "", "thumbnails": tot,
                             "avg_hours": round(sum(design_h) / len(design_h), 1) if design_h else 0,
                             "revisions": sum((g.revision_count or 0) for g in gts_all)})
    gfx_rows.sort(key=lambda x: -x["thumbnails"])
    gfx_long.sort(key=lambda x: -x["thumbnails"])
    gfx_short.sort(key=lambda x: -x["thumbnails"])

    # ---- content mix (by video_type) ----
    mix = {}
    for t in completed:
        k = (t.video_type or "Other").strip() or "Other"
        mix[k] = mix.get(k, 0) + 1
    content_mix = sorted([{"type": k, "count": v} for k, v in mix.items()],
                         key=lambda x: -x["count"])

    # ---- weekly trend (last 8 weeks): created vs completed ----
    trend = _pm_weekly_trend(db, now)

    return {"days": days, "overview": overview, "editors": ed_rows,
            "editors_long": editors_long, "editors_short": editors_short,
            "graphics": gfx_rows, "graphics_long": gfx_long, "graphics_short": gfx_short,
            "content_mix": content_mix, "trend": trend}


# ============================================================ UNIFIED PERFORMANCE (perf §35)
# Admin/PM see the SAME engine as the staff — one source of truth. Leaderboards + per-staff drilldown.
@router.get("/performance")
def pm_performance(period: str = "month", db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    import performance_core as PC
    from models import ProductionRankSnapshot as Snap
    now = datetime.utcnow()
    _, _, plabel = PC.period_bounds(period, now)
    batch = PC.pm_work_batch(db)

    def _boards(key):
        return (PC.compute_editor_leaderboard(db, PC.CAT_LONG, key, ref=now, batch=batch),
                PC.compute_editor_leaderboard(db, PC.CAT_SHORT, key, ref=now, batch=batch),
                PC.compute_graphics_leaderboard(db, key, ref=now, batch=batch))

    lb_long, lb_short, lb_gfx = _boards(period)
    previous = {}
    try:
        # A PM leaderboard only displays the last prior rank. Read these in
        # one pass. A first visit still snapshots *monthly* scores once daily.
        for row in db.query(Snap.staff_id, Snap.category, Snap.rank).filter(
                Snap.period == PC._period_key(now), Snap.snapshot_date < now.date()).order_by(
                    Snap.snapshot_date.asc()):
            previous[(row.staff_id, row.category)] = row.rank
        if not db.query(Snap.id).filter(Snap.snapshot_date == now.date()).first():
            month = (lb_long, lb_short, lb_gfx) if period == "month" else _boards("month")
            records = []
            for group, board in zip(("editor_long", "editor_short", "graphics"), month):
                for r in board:
                    records.append(dict(staff_id=r["staff_id"], staff_role=group.split("_")[0],
                                        category=group, period=PC._period_key(now), snapshot_date=now.date(),
                                        rank=r["rank"], score=r["score"] or 0,
                                        total_ranked=len(board), created_at=now))
            if records:
                db.execute(Snap.__table__.insert(), records)
            db.commit()
    except Exception:
        db.rollback()

    def _rows(lb, snapcat):
        out = []
        for r in lb:
            prior = previous.get((r["staff_id"], snapcat))
            out.append({"staff_id": r["staff_id"], "name": r["name"], "rank": r["rank"],
                        "score": r["score"], "edited": r["edited"], "approved": r["approved"],
                        "avg_quality": r["avg_quality"], "on_time_pct": r["on_time_pct"],
                        "first_pass_pct": r.get("first_pass_pct"), "provisional": r["provisional"],
                        "movement": prior - r["rank"] if prior is not None else 0, "previous_rank": prior})
        return out
    return {"period": plabel, "period_key": period,
            "editors_long": _rows(lb_long, "editor_long"),
            "editors_short": _rows(lb_short, "editor_short"),
            "graphics": _rows(lb_gfx, "graphics")}


@router.get("/performance/staff")
def pm_performance_staff(role: str, id: int, period: str = "month",
                         db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Full premium performance for ONE staff member (PM/Admin drilldown). Same engine."""
    import performance_core as PC
    batch = PC.pm_work_batch(db, staff_id=id, role="graphics" if role == "graphics" else "editor")
    sp = batch["people"].get(id)
    if not sp:
        raise HTTPException(404, "Staff not found")
    now = datetime.utcnow()
    name = sp.name or ""
    # A48 / §18: a PROJECT_BASED editor has NO comparative performance — and this holds even if the
    # caller spoofs the `role` param. Resolve by the stored profile, not the client-supplied role.
    if pc.is_project_based_editor(sp):
        items = PC.get_editor_work_items(db, sp.id, now=now, batch=batch)
        edited = sum(1 for it in items if it.get("edited"))
        approved = sum(1 for it in items if it.get("approved"))
        pending = sum(1 for it in items if it.get("pending"))
        return {"role": "editor", "name": name, "project_based": True, "comparative": False,
                "rank": None, "total_ranked": 0, "score": None, "score_breakdown": None,
                "operational": {"items": len(items), "edited": edited, "approved": approved, "pending": pending},
                "detail": "Project-based editor — comparative performance and ranking are not applicable. Operational progress and QC are tracked separately."}
    if role == "graphics":
        items = PC.get_graphics_work_items(db, sp.id, now=now, batch=batch)
        perf = PC.compute_graphics_performance(sp, items, period, ref=now)
        lb = PC.compute_graphics_leaderboard(db, period, ref=now, batch=batch)
        rank, total = PC.find_rank(lb, sp.id)
        return {"role": "graphics", "name": name, "period": perf["period"],
                "score": perf["score"], "score_breakdown": perf["score_breakdown"],
                "thumbnails": perf["thumbnails"], "approved": perf["approved"],
                "pending": perf["pending"], "overdue": perf["overdue"],
                "revisions": perf["revisions"], "avg_quality": perf["avg_quality"],
                "on_time_pct": perf["on_time_pct"], "first_pass_pct": perf["first_pass_pct"],
                "normal_work": perf["normal_work"], "project_work": perf["project_work"],
                "provisional": perf["provisional"], "rank": rank, "total_ranked": total,
                "rank_movement": PC.rank_movement(db, sp.id, "graphics", rank, ref=now),
                "badges": PC.graphics_badges(perf),
                "personal_bests": PC.personal_bests(db, sp.id, "graphics", ref=now)}
    # editor
    items = PC.get_editor_work_items(db, sp.id, now=now, batch=batch)
    perf = PC.compute_editor_performance(sp, items, period, ref=now)
    cat = perf["primary_category"]
    snapcat = "editor_long" if cat == PC.CAT_LONG else "editor_short"
    lb = PC.compute_editor_leaderboard(db, cat, period, ref=now, batch=batch)
    rank, total = PC.find_rank(lb, sp.id)
    return {"role": "editor", "name": name, "period": perf["period"],
            "specialization": perf["specialization"], "primary_category": cat,
            "overall": perf["overall"], "long": perf["long"], "short": perf["short"],
            "rank": rank, "total_ranked": total,
            "rank_movement": PC.rank_movement(db, sp.id, snapcat, rank, ref=now),
            "badges": PC.editor_badges(perf),
            "personal_bests": PC.personal_bests(db, sp.id, snapcat, ref=now)}


# ============================================================ helpers
def _notify_creator(db, t, title, msg):
    if (t.creator_type or "teacher") == "youtuber" and t.youtuber_id:
        yp = db.query(YouTuberProfile).filter(YouTuberProfile.id == t.youtuber_id).first()
        if yp and yp.user_id:
            pc.notify(db, yp.user_id, title, msg, "video_request", link=str(t.id))
    elif t.teacher_id:
        tp = db.query(TeacherProfile).filter(TeacherProfile.id == t.teacher_id).first()
        if tp and tp.user_id:
            pc.notify(db, tp.user_id, title, msg, "video_task", link=str(t.id))


def _notify_task_teacher(db, t, title, msg, link=None):
    """Notify the video's teacher (or youtuber creator) — used by the thumbnail flow."""
    _notify_creator(db, t, title, msg)


def _notify_teacher_by_profile(db, teacher_profile_id, title, msg, task_id=None):
    """Notify a teacher directly by their TeacherProfile id (used by collab edit)."""
    try:
        tp = db.query(TeacherProfile).filter(TeacherProfile.id == teacher_profile_id).first()
        if tp and tp.user_id:
            pc.notify(db, tp.user_id, title, msg, "video_task", link=(str(task_id) if task_id else None))
    except Exception:
        pass


# ============================================================ MY PROFILE (photo)
def _pm_staff(db, me):
    from models import ProductionStaffProfile
    return db.query(ProductionStaffProfile).filter(
        ProductionStaffProfile.user_id == getattr(me, "id", None)).first()


@router.post("/me/photo")
def pm_photo_set(payload: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    sp = _pm_staff(db, me)
    if not sp:
        raise HTTPException(400, "No production profile for this account")
    sp.photo_b64 = (payload.get("photo") or "").strip() or None
    db.commit()
    return {"ok": True, "has_photo": bool(sp.photo_b64)}


@router.get("/me/photo")
def pm_photo_get(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    sp = _pm_staff(db, me)
    return {"photo": (sp.photo_b64 if sp else "") or "", "name": getattr(me, "name", ""), "role": "production_manager"}


# ============================================================ NOTIFICATIONS
@router.get("/notifications")
def _pnotifs(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    return {"notifications": pc.notifications_out(db, me), "unread": pc.unread_count(db, me)}


@router.post("/notifications/{nid}/read")
def _pnotif_read(nid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    pc.mark_read(db, me, nid); db.commit(); return {"ok": True}


@router.post("/notifications/read-all")
def _pnotif_read_all(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    pc.mark_read(db, me); db.commit(); return {"ok": True}


# ============================================================ CHANNELS & VIDEO TYPES
# Slice 1 of Task-Manager parity: the PM can manage channels & video types and use them
# as real dropdowns in Assign Work (same underlying tables as the admin Task Manager).
from models import VideoChannel, VideoType
try:
    from video_tasks import _seed_channels as _vt_seed_channels, _seed_types as _vt_seed_types
except Exception:   # pragma: no cover
    def _vt_seed_channels(db): pass
    def _vt_seed_types(db): pass


@router.get("/channels")
def prod_list_channels(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    try:
        _vt_seed_channels(db)
    except Exception:
        pass
    rows = (db.query(VideoChannel).filter(VideoChannel.active == True)
            .order_by(VideoChannel.id.asc()).all())
    return {"channels": [{"id": c.id, "name": c.name} for c in rows]}


@router.post("/channels")
def prod_add_channel(payload: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    try:
        _vt_seed_channels(db)
    except Exception:
        pass
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Channel name is required")
    if db.query(VideoChannel).filter(VideoChannel.name == name).first():
        raise HTTPException(400, "This channel already exists")
    c = VideoChannel(name=name)
    db.add(c); db.commit()
    return {"ok": True, "id": c.id, "name": c.name}


@router.patch("/channels/{cid}")
def prod_rename_channel(cid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                        me=Depends(get_pm_or_admin)):
    c = db.query(VideoChannel).filter(VideoChannel.id == cid).first()
    if not c:
        raise HTTPException(404, "Channel not found")
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Channel name is required")
    if db.query(VideoChannel).filter(VideoChannel.name == name, VideoChannel.id != cid).first():
        raise HTTPException(400, "Another channel already has this name")
    c.name = name
    db.commit()
    return {"ok": True, "id": c.id, "name": c.name}


@router.delete("/channels/{cid}")
def prod_delete_channel(cid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    c = db.query(VideoChannel).filter(VideoChannel.id == cid).first()
    if not c:
        raise HTTPException(404, "Channel not found")
    c.active = False
    db.commit()
    return {"ok": True}


@router.get("/video-types")
def prod_list_types(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    try:
        _vt_seed_types(db)
    except Exception:
        pass
    rows = (db.query(VideoType).filter(VideoType.active == True)
            .order_by(VideoType.sort.asc(), VideoType.id.asc()).all())
    return {"types": [{"id": c.id, "name": c.name,
                       "streaming_scope": getattr(c, "streaming_scope", "both") or "both"} for c in rows]}


@router.post("/video-types")
def prod_add_type(payload: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    try:
        _vt_seed_types(db)
    except Exception:
        pass
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Type name is required")
    if db.query(VideoType).filter(VideoType.name == name).first():
        raise HTTPException(400, "This type already exists")
    mx = db.query(VideoType).order_by(VideoType.sort.desc()).first()
    scope = (payload.get("streaming_scope") or "both").strip().lower()
    if scope not in ("both", "live", "recorded"):
        scope = "both"
    c = VideoType(name=name, sort=(mx.sort + 1) if mx else 0, streaming_scope=scope)
    db.add(c); db.commit()
    return {"ok": True, "id": c.id, "name": c.name, "streaming_scope": scope}


@router.patch("/video-types/{tid}")
def prod_rename_type(tid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                     me=Depends(get_pm_or_admin)):
    c = db.query(VideoType).filter(VideoType.id == tid).first()
    if not c:
        raise HTTPException(404, "Video type not found")
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Type name is required")
    if db.query(VideoType).filter(VideoType.name == name, VideoType.id != tid).first():
        raise HTTPException(400, "Another type already has this name")
    c.name = name
    scope = (payload.get("streaming_scope") or "").strip().lower()
    if scope in ("both", "live", "recorded"):
        c.streaming_scope = scope
    db.commit()
    return {"ok": True, "id": c.id, "name": c.name}


@router.delete("/video-types/{tid}")
def prod_delete_type(tid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    c = db.query(VideoType).filter(VideoType.id == tid).first()
    if not c:
        raise HTTPException(404, "Video type not found")
    c.active = False
    db.commit()
    return {"ok": True}


# ============================================================ REAL-TIME VIEWS + NOTIFY STUDENTS
# Slice 3: PM can refresh live YouTube views and push a published video to students.
try:
    from video_tasks import _yt_get_key as _vt_yt_get_key, _yt_fetch_views as _vt_yt_fetch_views, _vt_notify as _vt_notify_fn
except Exception:   # pragma: no cover
    _vt_yt_get_key = lambda db: None
    _vt_yt_fetch_views = lambda ids, key: {}
    def _vt_notify_fn(db, user_id, title, message, ntype="video_task", link=None): pass


@router.post("/refresh-views")
def prod_refresh_views(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Pull live YouTube view counts for every published task (same source as admin)."""
    from models import VideoViewSnapshot
    key = _vt_yt_get_key(db)
    if not key:
        raise HTTPException(400, "No YouTube API key is set yet. Ask the admin to add it in the Task Manager settings.")
    tasks = db.query(VideoTask).filter(VideoTask.yt_video_id != "", VideoTask.yt_video_id != None).all()
    idmap = {}
    for t in tasks:
        idmap.setdefault(t.yt_video_id, []).append(t)
    if not idmap:
        return {"ok": True, "updated": 0, "fetched": 0, "total": 0}
    got = _vt_yt_fetch_views(list(idmap.keys()), key)
    now = datetime.utcnow(); n = 0
    for vid, views in got.items():
        for t in idmap.get(vid, []):
            t.yt_views = views; t.yt_views_at = now
            try:
                db.add(VideoViewSnapshot(task_id=t.id, views=views))
            except Exception:
                pass
            n += 1
    db.commit()
    return {"ok": True, "updated": n, "fetched": len(got), "total": len(idmap)}


def _prod_active_students(db):
    from models import StudentProfile as S
    # Never load profile photos, login data or unrelated student fields.
    return (db.query(S.id, S.user_id, S.class_level, S.subjects)
            .join(User, S.user_id == User.id)
            .filter(User.is_active.is_(True), User.role == "student", S.blocked.isnot(True))
            .yield_per(500))


def _teacher_students(db, teacher_id):
    """All active students of a teacher (same rule as the teacher's own notify: subject overlap;
    if the teacher has no subjects on file, fall back to all active students)."""
    from models import TeacherProfile
    tp = db.query(TeacherProfile).filter(TeacherProfile.id == teacher_id).first() if teacher_id else None
    if tp is not None:
        try:
            from teacher_routes import _my_students
            got = _my_students(db, tp)
            if got is not None:
                return got
        except Exception:
            pass
    return _prod_active_students(db)


def auto_notify_students_video(db, teacher_id, link, title, channel_name="", actor_id=None):
    """AUTO-send a PUBLISHED YouTube link to all of a teacher's students as a portal
    notification. Only the YouTube link is ever shared. Returns the number sent."""
    link = (link or "").strip()
    if not (teacher_id and link):
        return 0
    import uuid
    batch = uuid.uuid4().hex[:24]
    ntitle = "New Video: %s" % (title or "")
    msg = ('New video "%s" is now live%s. Tap to watch on YouTube.'
           % (title or "", (" on %s" % channel_name) if channel_name else ""))
    sent = 0
    for sp in _teacher_students(db, teacher_id):
        uid = getattr(sp, "user_id", None)
        if not uid:
            continue
        db.add(Notification(user_id=uid, title=ntitle, message=msg, notif_type="video_link",
                            link=link, image_url=None, sender_id=actor_id,
                            sender_role="production", batch_key=batch,
                            batch_label="Auto · Students notified on publish"))
        sent += 1
    return sent


def _prod_notify_task(db, tid):
    t = (db.query(VideoTask.id, VideoTask.youtube_url, VideoTask.title, VideoTask.channel_name)
         .filter(VideoTask.id == tid).first())
    if not t:
        raise HTTPException(404, "Task not found")
    return t


def _prod_subjects(sp):
    # JSON should contain a list. Never turn a malformed string into single-character subjects.
    if isinstance(sp.subjects, list):
        for name in sp.subjects:
            if isinstance(name, str) and name.strip():
                yield name.strip()


@router.get("/tasks/{tid}/notify-targets")
def prod_notify_targets(tid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Recipient options for 'Send to Students' with live counts."""
    _prod_notify_task(db, tid)
    students = _prod_active_students(db)
    cls_ids, subj, all_ids = {}, {}, set()
    for sp in students:
        if not sp.user_id:
            continue
        all_ids.add(sp.id)
        cl = str(getattr(sp, "class_level", "") or "").strip() or "?"
        cls_ids.setdefault(cl, set()).add(sp.id)
        for nm in _prod_subjects(sp):
            key = nm + "|" + cl
            d = subj.get(key)
            if not d:
                d = {"key": key, "name": nm, "class": cl, "ids": set()}
                subj[key] = d
            d["ids"].add(sp.id)
    classes = [{"class_level": c, "count": len(ids)} for c, ids in sorted(cls_ids.items())]
    subjects = [{"key": d["key"], "name": d["name"], "class": d["class"], "count": len(d["ids"])}
                for d in subj.values()]
    subjects.sort(key=lambda x: (-x["count"], x["name"], x["class"]))
    return {"classes": classes, "subjects": subjects, "all_count": len(all_ids)}


def _prod_audience(payload):
    # Only an explicit "all" can broadcast. Existing clients send singular
    # mode names with plural selection fields. Accept both spellings.
    mode = payload.get("mode")
    if not isinstance(mode, str):
        raise HTTPException(400, "Choose an audience.")
    mode = mode.strip().lower()
    mode = {"class": "classes", "subject": "subjects"}.get(mode, mode)
    fields = {"classes": "classes", "subjects": "subjects", "custom": "student_ids", "all": None}
    if mode not in fields or set(payload) - {"mode", "message", "classes", "subjects", "student_ids"}:
        raise HTTPException(400, "Invalid notification audience.")
    field = fields[mode]
    for key in ("classes", "subjects", "student_ids"):
        if key != field and payload.get(key) not in (None, []):
            raise HTTPException(400, "The selection does not match the audience.")
    if mode == "all":
        return mode, []
    values = payload.get(field)
    if not isinstance(values, list) or not values:
        raise HTTPException(400, "Select at least one recipient group or student.")
    selected = {}
    for value in values:
        if type(value) not in (int, str) or not str(value).strip():
            raise HTTPException(400, "Invalid recipient selection.")
        key = str(value).strip()
        if mode == "custom" and (len(key) > 19 or not key.isascii() or not key.isdigit() or int(key) < 1):
            raise HTTPException(400, "Invalid student selection.")
        selected[int(key) if mode == "custom" else key] = None
    return mode, list(selected)


@router.post("/tasks/{tid}/notify-students")
def prod_notify_students(tid: int, payload: dict = Body(default={}),
                         db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Send the published YouTube link to an explicit, verified audience."""
    import uuid
    mode, selected = _prod_audience(payload)
    if payload.get("message") is not None and not isinstance(payload["message"], str):
        raise HTTPException(400, "The message must be text.")
    t = _prod_notify_task(db, tid)
    link = (t.youtube_url or "").strip()
    if not link:
        raise HTTPException(400, "Publish the YouTube link before notifying students.")
    wanted, matched, picked = set(selected), set(), {}
    for sp in _prod_active_students(db):
        if not sp.user_id:
            continue
        cl = str(sp.class_level or "").strip() or "?"
        if mode == "all":
            picked[sp.user_id] = sp
            continue
        if mode == "classes":
            keys = {cl}
        elif mode == "subjects":
            keys = {name + "|" + cl for name in _prod_subjects(sp)}
        else:  # validated custom selection of student profile IDs
            keys = {sp.id}
        overlap = wanted.intersection(keys)
        if overlap:
            matched.update(overlap)
            picked[sp.user_id] = sp
    if not picked or matched != wanted:
        raise HTTPException(400, "Some recipients are unavailable. Refresh and check your selection.")
    if mode == "classes":
        label = "Class " + ", ".join(selected)
    elif mode == "subjects":
        names = list(dict.fromkeys(k.rsplit("|", 1)[0] for k in selected))
        label = ", ".join(names[:3]) + (" +%d more" % (len(names) - 3) if len(names) > 3 else "")
    elif mode == "custom":
        label = "%d selected student%s" % (len(picked), "" if len(picked) == 1 else "s")
    else:
        label = "All Students"
    label = label[:160]
    msg = (payload.get("message") or "").strip() or \
        ('New video "%s" is now live%s. Tap to watch on YouTube.' %
         (t.title or "", (" on %s" % t.channel_name) if t.channel_name else ""))
    batch = uuid.uuid4().hex[:24]
    title = "New Video: %s" % (t.title or "")
    is_admin = (getattr(me, "role", None) == UserRole.admin)
    sent = 0
    for sp in picked.values():
        if not sp.user_id:
            continue
        db.add(Notification(user_id=sp.user_id, title=title, message=msg, notif_type="video_link",
                            link=link, image_url=None, sender_id=me.id,
                            sender_role=("admin" if is_admin else "production"),
                            batch_key=batch, batch_label=label))
        sent += 1
    try:
        pc.log_event(db, t, me, "sent_to_students",
                     meta={"note": "Sent to %d student%s (%s)" % (sent, "" if sent == 1 else "s", label),
                           "batch": batch})
    except Exception:
        pass
    db.commit()
    return {"ok": True, "count": sent, "batch_key": batch, "label": label}


def _prod_video_campaigns(db, *scope):
    from sqlalchemy import case
    from models import _notif_clean, ist_iso
    n = Notification
    # Summarize per send first. Read the shared text once per batch, never per recipient.
    counts = (db.query(n.batch_key.label("batch_key"), func.max(n.id).label("sample_id"),
                       func.max(n.created_at).label("sent_at"), func.count().label("sent"),
                       func.count(case((n.is_read.is_(True), 1))).label("viewed"),
                       func.count(n.clicked_at).label("clicked"))
              .filter(n.notif_type == "video_link", n.batch_key.isnot(None), *scope)
              .group_by(n.batch_key).subquery())
    c = counts.c
    rows = (db.query(c.batch_key, c.sent, c.viewed, c.clicked, c.sent_at,
                     n.batch_label, n.title, n.message)
            .select_from(counts).join(n, n.id == c.sample_id)
            .order_by(c.sent_at.desc(), c.sample_id.desc()))
    return [
        {"batch_key": r.batch_key, "label": r.batch_label or "Students",
         "title": _notif_clean(r.title), "message": _notif_clean(r.message),
         "sent": r.sent, "viewed": r.viewed, "clicked": r.clicked,
         "created_at": ist_iso(r.sent_at), "has_link": True}
        for r in rows]


@router.get("/tasks/{tid}/notify-log")
def prod_notify_log(tid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """All 'Send to Students' batches for this task's published video."""
    t = _prod_notify_task(db, tid)
    link = (t.youtube_url or "").strip()
    return {"campaigns": _prod_video_campaigns(db, Notification.link == link) if link else []}


@router.get("/notify-log/{batch_key}")
def prod_notify_log_detail(batch_key: str, db: Session = Depends(get_db), me=Depends(get_pm_or_admin),
                           status: str = "", offset: int = 0, limit: int = 0):
    """Whole-batch counts and a filtered page. Older clients request the full recipient list."""
    from models import StudentProfile as S, ist_iso
    if offset < 0 or limit < 0:
        raise HTTPException(400, "Invalid page.")
    if status not in ("", "all", "viewed", "pending", "clicked"):
        raise HTTPException(400, "Unknown view status.")
    n = Notification
    campaigns = _prod_video_campaigns(db, n.batch_key == batch_key)
    if not campaigns:
        raise HTTPException(404, "Batch not found")
    result = campaigns[0]
    filters = [n.batch_key == batch_key, n.notif_type == "video_link"]
    if status == "viewed":
        filters.append(n.is_read.is_(True))
    elif status == "pending":
        filters.append(n.is_read.isnot(True))
    elif status == "clicked":
        filters.append(n.clicked_at.isnot(None))
    # Select IDs before joining. Pagination doesn't touch unrelated profile fields
    # or load every student's name to display one page of results.
    order = ((n.clicked_at.desc(), n.id.desc()) if status == "clicked" else
             (n.is_read.is_(True).desc(), n.read_at.desc(), n.id.desc()))
    page = db.query(n.id.label("nid")).filter(*filters)
    if limit or offset:
        page = page.order_by(*order).limit(min(limit or 100, 100)).offset(offset)
    page = page.subquery()
    rows = (db.query(User.name, S.class_level, n.is_read, n.read_at, n.clicked_at)
            .select_from(page).join(n, n.id == page.c.nid)
            .outerjoin(User, User.id == n.user_id)
            .outerjoin(S, S.user_id == n.user_id))
    if limit or offset:
        rows = rows.order_by(*order)
    out = [{"name": name or "Student", "class": str(level or ""), "role": "student",
            "read": bool(read), "read_at": ist_iso(read_at), "clicked": clicked_at is not None,
            "clicked_at": ist_iso(clicked_at)}
           for name, level, read, read_at, clicked_at in rows.yield_per(500)]
    if not limit and not offset:
        out.sort(key=lambda r: (r["clicked"], r["read"], r["name"].lower()), reverse=True)
    result["recipients"] = out
    return result


# ============================================================ PROPOSALS + URGENT QUEUE
# Slice 4: teacher-proposed videos (proposal_ok == "pending") and teacher-flagged urgent
# requests (kind == "urgent") — the PM can approve into the pipeline or decline.
@router.get("/queues")
def prod_queues(db: Session = Depends(get_db), me=Depends(get_pm_or_admin), compact: bool = False):
    t = VideoTask
    def items(condition):
        query = db.query(t).filter(condition).order_by(t.created_at.desc())
        if compact:
            rows = pc.pm_creator_query(query.with_entities(t.id, t.title, t.video_type, t.channel_name,
                                                         t.streaming, t.subject, t.deadline, t.created_at))
            return [{"id": r.id, "title": r.title or "", "video_type": r.video_type or "",
                     "channel_name": r.channel_name or "", "streaming": r.streaming or "",
                     "subject": r.subject or "", "creator_name": r.creator_name,
                     "deadline": pc._dt_raw(r.deadline), "created_at": pc._dt(r.created_at)}
                    for r in rows]
        rows, urls = pc.pm_card_rows(pc.pm_card_query(query).all())
        return pc.pm_list_cards(db, rows, urls)
    return {"proposals": items(t.proposal_ok == "pending"), "urgent": items(t.kind == "urgent")}


@router.post("/proposals/{tid}/approve")
def prod_approve_proposal(tid: int, payload: dict = Body(default={}),
                          db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = db.query(VideoTask).filter(VideoTask.id == int(tid),
                                   VideoTask.proposal_ok == "pending").first()
    if not t:
        raise HTTPException(404, "Proposal not found")
    dl = (payload.get("deadline") or "").strip()
    if dl:
        try:
            t.deadline = datetime.fromisoformat(dl.replace("Z", ""))
        except Exception:
            pass
    if (payload.get("title") or "").strip():
        t.title = payload["title"].strip()
    for f in ("channel_name", "video_type", "subject", "reference", "streaming",
              "reference_video", "remarks"):
        v = (payload.get(f) or "").strip()
        if v:
            setattr(t, f, v)
    _cl = (payload.get("class_level") or "").strip()
    if _cl:
        try:
            t.class_level = _cl
        except Exception:
            pass
    _treq = payload.get("thumbnail_required")
    if _treq is not None:
        try:
            t.thumbnail_required = bool(_treq)
        except Exception:
            pass
    # Final thumbnail: uploaded image or a drive link
    _thumb = payload.get("thumbnail")
    if _thumb:
        try:
            _tu = pc.save_images(db, t, _thumb if isinstance(_thumb, list) else [_thumb],
                                 "thumbnail", None, me, return_urls=True) or []
            if _tu:
                t.thumbnail_link = _tu[0]
        except Exception:
            pass
    _tlink = (payload.get("thumbnail_link") or "").strip()
    if _tlink:
        t.thumbnail_link = _tlink
    # Prepared thumbnail: record who made it + rating, so it shows in that designer's portal
    _mb = str(payload.get("thumbnail_made_by") or "").strip()
    if _mb:
        try:
            from models import ProductionStaffProfile as _PSP
            _mkr = db.query(_PSP).filter(_PSP.id == int(_mb), _PSP.staff_role == "graphics").first()
            if _mkr:
                g = pc.graphics_task(db, t, create=True)
                g.graphics_id = _mkr.id
                t.graphics_id = _mkr.id
                if t.thumbnail_link:
                    g.thumbnail_url = t.thumbnail_link
                g.status = "approved"
                g.approved_at = datetime.utcnow()
                try:
                    _rt = int(payload.get("thumbnail_rating") or 0)
                    if 1 <= _rt <= 5:
                        g.quality_rating = _rt
                except Exception:
                    pass
                pc.log_event(db, t, me, "thumbnail_approved", new_state=t.lifecycle,
                             meta={"note": "Prepared thumbnail credited to designer" + ((" (%d/5)" % g.quality_rating) if getattr(g, "quality_rating", 0) else "")})
                if _mkr.user_id:
                    pc.notify(db, _mkr.user_id, "Thumbnail Credited",
                              'Your thumbnail for "%s" was used.' % t.title,
                              "appreciation" if (getattr(g, "quality_rating", 0) or 0) >= 4 else "video_task", link=str(t.id))
        except Exception:
            pass
    # Assign to graphics (with multiple reference images) if the PM chose a designer
    _gid = str(payload.get("graphics_id") or "").strip()
    if _gid:
        try:
            from models import ProductionStaffProfile
            gr = db.query(ProductionStaffProfile).filter(
                ProductionStaffProfile.id == int(_gid),
                ProductionStaffProfile.staff_role == "graphics").first()
            if gr:
                g = pc.graphics_task(db, t, create=True)
                g.graphics_id = gr.id
                t.graphics_id = gr.id
                if (g.status or "") in ("", "new"):
                    g.status = "new"
                # teacher's reference is only a reference for the designer — it must NOT act as
                # the final thumbnail, so clear the task's thumbnail fields until graphics delivers.
                t.thumbnail_b64 = None
                t.thumbnail_link = ""
                _all_refs = []
                _refs = payload.get("reference_images")
                if _refs:
                    _ru = pc.save_images(db, t, _refs if isinstance(_refs, list) else [_refs],
                                         "reference", None, me, return_urls=True) or []
                    _all_refs.extend(_ru)
                # teacher's proposed reference thumbnail (from proposal time) -> designer ko auto mile
                # teacher's proposed reference thumbnails (multiple, from proposal) -> designer ko auto milein
                try:
                    import json as _jp
                    _pr = _jp.loads(getattr(t, "proposal_refs", "") or "[]")
                    if isinstance(_pr, list):
                        for _pu in _pr:
                            if _pu and _pu not in _all_refs:
                                _all_refs.append(_pu)
                except Exception:
                    pass
                _tlnk = (t.thumbnail_link or "").strip()
                if _tlnk and _tlnk.startswith("http") and _tlnk not in _all_refs:
                    _all_refs.append(_tlnk)
                _tb = getattr(t, "thumbnail_b64", "") or ""
                if _tb and isinstance(_tb, str) and _tb.startswith("data:"):
                    try:
                        _tu = pc.save_images(db, t, [_tb], "reference", None, me, return_urls=True) or []
                        for _u in _tu:
                            if _u not in _all_refs:
                                _all_refs.append(_u)
                    except Exception:
                        pass
                if _all_refs:
                    g.reference_image = _all_refs[0]
                    try:
                        import json as _jr
                        g.reference_images = _jr.dumps(_all_refs)
                    except Exception:
                        pass
                if gr.user_id:
                    pc.notify(db, gr.user_id, "New Thumbnail Task",
                              'You were assigned a thumbnail for "%s".' % t.title, "video_task", link=str(t.id))
        except Exception:
            pass
    # collab teachers (primary stays the proposer)
    raw = payload.get("collab_teacher_ids")
    if isinstance(raw, list):
        import json as _jc
        ids = []
        for x in raw:
            try:
                xi = int(x)
                if xi and xi != t.teacher_id and xi not in ids:
                    ids.append(xi)
            except Exception:
                pass
        t.collab_teacher_ids = _jc.dumps(ids) if ids else None
    t.proposal_ok = "approved"
    t.status = "assigned"
    pc.ensure_ref_code(t)
    pc.set_state(db, t, "creator_assigned", actor=me, event="proposal_approved")
    pc.log_event(db, t, me, "creator_assigned", new_state="creator_assigned")
    tp = db.query(TeacherProfile).filter(TeacherProfile.id == t.teacher_id).first()
    if tp and tp.user_id:
        pc.notify(db, tp.user_id, "Proposal Approved",
                  'Your video proposal "%s" has been approved. Check My Tasks.' % (t.title or ""),
                  "video_task", link=str(t.id))
    db.commit()
    return {"ok": True, "id": t.id}


@router.post("/proposals/{tid}/decline")
def prod_decline_proposal(tid: int, payload: dict = Body(default={}),
                          db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = db.query(VideoTask).filter(VideoTask.id == int(tid),
                                   VideoTask.proposal_ok == "pending").first()
    if not t:
        raise HTTPException(404, "Proposal not found")
    t.proposal_ok = "rejected"
    t.status = "rejected"
    rem = (payload.get("remarks") or "").strip()
    if hasattr(t, "review_remarks"):
        t.review_remarks = rem
    tp = db.query(TeacherProfile).filter(TeacherProfile.id == t.teacher_id).first()
    if tp and tp.user_id:
        pc.notify(db, tp.user_id, "Proposal Not Approved",
                  ('Your video proposal "%s" was not approved' % (t.title or "")) + ((": " + rem) if rem else "."),
                  "video_task", link=str(t.id))
    db.commit()
    return {"ok": True}


# ============================================================ TARGETS · RANKING · CSV REPORT
# Slice 5: teacher monthly targets, task-completion ranking, and a CSV export — the same
# numbers the admin Task Manager shows (shared VideoTask data).
@router.get("/teacher-targets")
def prod_teacher_targets(month: str = "", db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    try:
        from teacher_routes import _month_range
        from video_tasks import _vt_targets_for
    except Exception:
        return {"month": "", "teachers": []}
    start, end = _month_range(month)
    dt0 = datetime(start.year, start.month, start.day)
    dt1 = datetime(end.year, end.month, end.day)
    from models import TeacherPayConfig as C
    from teacher_routes import EARNINGS_DEFAULTS
    from video_tasks import _collab_all_ids
    T, V = TeacherProfile, VideoTask
    configs = {c.teacher_id: c for c in db.query(C.teacher_id, C.target_labels, C.custom_targets,
               C.tests_target, C.videos_target, C.live_target, C.shorts_target)}
    by_teacher = {}
    for t in db.query(V.teacher_id, V.collab_teacher_ids, V.kind, V.subject, V.video_type,
                      V.streaming, V.submitted_at, V.status).filter(
            V.created_at >= dt0, V.created_at < dt1, V.proposal_ok != "pending", V.status != "rejected"):
        for tid in _collab_all_ids(t):
            by_teacher.setdefault(tid, []).append(t)
    out = []
    defaults = C(**EARNINGS_DEFAULTS)
    for tp in db.query(T.id, T.user_id, T.subjects, User.name, User.id.label("uid")).outerjoin(
            User, User.id == T.user_id):
        try:
            row = _vt_targets_for(db, tp, dt0, dt1, prepared=(
                tp if tp.uid else None, configs.get(tp.id, defaults), by_teacher.get(tp.id, [])))
        except Exception:
            continue
        if any(r.get("target", 0) > 0 for r in row.get("rows", [])) or row.get("has_tasks"):
            out.append(row)
    out.sort(key=lambda x: (x.get("name") or "").lower())
    return {"month": "%04d-%02d" % (start.year, start.month), "teachers": out}


@router.get("/ranking")
def prod_ranking(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Per-teacher task completion ranking (done / assigned / on-time / delayed / rate)."""
    from sqlalchemy import or_ as _or
    NOT_SPECIAL = _or(VideoTask.kind == None, VideoTask.kind == "", VideoTask.kind == "normal")
    from sqlalchemy import case
    V = VideoTask
    def count_when(condition):
        return func.count(case((condition, 1)))
    agg = (db.query(V.teacher_id, func.count(V.id).label("assigned"),
                    func.count(V.submitted_at).label("done"),
                    count_when(and_(V.submitted_at != None, V.on_time == True)).label("ontime"),
                    count_when(and_(V.submitted_at != None, V.on_time == False)).label("delayed"),
                    func.min(V.id).label("first_id"))
           .filter(V.proposal_ok != "pending", NOT_SPECIAL, V.teacher_id != None)
           .group_by(V.teacher_id).subquery())
    rows = []
    for a in (db.query(agg, User.name).outerjoin(TeacherProfile, TeacherProfile.id == agg.c.teacher_id)
              .outerjoin(User, User.id == TeacherProfile.user_id).order_by(agg.c.first_id)):
        tid, nm = a.teacher_id, a.name
        a = a._mapping
        den = a["ontime"] + a["delayed"]
        rate = round(100.0 * a["ontime"] / den) if den else 0
        rows.append({"name": nm or ("Teacher #%s" % tid), "assigned": a["assigned"],
                     "done": a["done"], "ontime": a["ontime"], "delayed": a["delayed"], "rate": rate})
    rows.sort(key=lambda x: (x["rate"], x["done"]), reverse=True)
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return {"ranking": rows}


@router.get("/report.csv")
def prod_report_csv(creator_type: str = "", db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    import csv, io
    from sqlalchemy import or_ as _or
    NOT_SPECIAL = _or(VideoTask.kind == None, VideoTask.kind == "", VideoTask.kind == "normal")
    creator = _pm_creator_names(db)
    _is_yt = (creator_type or "").strip().lower() == "youtuber"
    V = VideoTask
    q = db.query(V.id, V.title, V.creator_type, V.teacher_id, V.youtuber_id, V.editor_id,
                 V.channel_name, V.video_type, V.lifecycle, V.deadline, V.submitted_at,
                 V.on_time, V.revision_count, V.yt_views, V.created_at).filter(VideoTask.proposal_ok != "pending")
    if not _is_yt:
        q = q.filter(NOT_SPECIAL)
    if (creator_type or "").strip().lower() in ("teacher", "youtuber"):
        q = q.filter(VideoTask.creator_type == creator_type.strip().lower())
    tasks = q.order_by(VideoTask.created_at.desc()).all()
    _fname = ("youtuber_report.csv" if _is_yt else "production_report.csv")
    buf = io.StringIO(); w = csv.writer(buf)
    w.writerow(["ID", "Title", "Creator", "Channel", "Type", "Stage", "Deadline",
                "Submitted At", "On Time", "Revisions", "YouTube Views", "Created"])
    for t in tasks:
        cname, _ct = creator(t)
        w.writerow([
            t.id, t.title or "", cname or "", t.channel_name or "", t.video_type or "",
            pc.lc_label(t.lifecycle) if hasattr(pc, "lc_label") else (t.lifecycle or ""),
            t.deadline.strftime("%d %b %Y %H:%M") if t.deadline else "",
            t.submitted_at.strftime("%d %b %Y %H:%M") if t.submitted_at else "",
            ("Yes" if t.on_time else ("No" if t.on_time is False else "")),
            t.revision_count or 0, (t.yt_views if t.yt_views is not None else ""),
            t.created_at.strftime("%d %b %Y") if t.created_at else "",
        ])
    return Response(content=buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=" + _fname})


# ============================================================ COLLAB (multi-teacher verify)
# Slice 6: show collaborators and verify each one. This ONLY sets the verification flags
# (collab_verified) exactly like the admin Task Manager — it does NOT compute or touch any
# payout/performance numbers (those are derived from these flags elsewhere, untouched).
try:
    from video_tasks import (_collab_all_ids as _c_all_ids, _collab_vmap as _c_vmap,
                             _teacher_name as _c_tname, _hist_add as _c_hist)
except Exception:   # pragma: no cover
    def _c_all_ids(t): return [t.teacher_id] if getattr(t, "teacher_id", None) else []
    def _c_vmap(t):
        import json
        try: return json.loads(t.collab_verified) if getattr(t, "collab_verified", "") else {}
        except Exception: return {}
    def _c_tname(db, tid): return ""
    def _c_hist(t, *a, **k): pass


@router.get("/tasks/{tid}/collab")
def prod_task_collab(tid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    ids = _c_all_ids(t)
    if len(ids) <= 1:
        return {"is_collab": False, "collaborators": []}
    vmap = _c_vmap(t)
    cols = [{"id": i, "name": _c_tname(db, i) or ("Teacher #%s" % i),
             "verified": bool(vmap.get(str(i)))} for i in ids]
    _sub = getattr(t, "submitted_by", None)
    return {"is_collab": True, "collaborators": cols,
            "submitted_by_name": (_c_tname(db, _sub) if _sub else "") or "",
            "all_verified": all(vmap.get(str(i)) for i in ids)}


@router.post("/tasks/{tid}/verify-teacher")
def prod_verify_teacher(tid: int, payload: dict = Body(...),
                        db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    teacher_id = int(payload.get("teacher_id") or 0)
    verified = payload.get("verified", True)
    ids = _c_all_ids(t)
    if teacher_id not in ids:
        raise HTTPException(400, "This teacher is not part of this task.")
    import json as _j
    vmap = _c_vmap(t)
    if verified:
        vmap[str(teacher_id)] = True
    else:
        vmap.pop(str(teacher_id), None)
    t.collab_verified = _j.dumps(vmap)     # flags only — payout logic reads these, unchanged
    all_ok = bool(ids) and all(vmap.get(str(i)) for i in ids)
    try:
        _c_hist(t, "verify", "%s %s by production manager" % (
            _c_tname(db, teacher_id), "verified" if verified else "verification removed"))
        if all_ok:
            _c_hist(t, "approved", "All collab teachers verified")
    except Exception:
        pass
    db.commit()
    return {"ok": True, "all_verified": all_ok,
            "collaborators": [{"id": i, "name": _c_tname(db, i) or ("Teacher #%s" % i),
                               "verified": bool(vmap.get(str(i)))} for i in ids]}


@router.post("/tasks/{tid}/edit-collab")
def prod_edit_collab(tid: int, payload: dict = Body(...),
                     db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Add or remove collaborating teachers on an existing task (PM/Admin).
    The primary teacher cannot be removed. Payout logic is untouched — this only
    edits the collaborator list and cleans per-teacher verify/not-completed flags."""
    import json as _j
    t = _task(db, tid)
    primary = t.teacher_id
    # desired ADDITIONAL collaborators (excluding primary)
    raw = payload.get("teacher_ids")
    if raw is None:
        raw = payload.get("collab_teacher_ids") or []
    new_ids = []
    for x in raw:
        try:
            xi = int(x)
        except Exception:
            continue
        if xi and xi != primary and xi not in new_ids:
            new_ids.append(xi)
    old_ids = []
    try:
        old_ids = [int(x) for x in (_j.loads(t.collab_teacher_ids) if t.collab_teacher_ids else [])]
    except Exception:
        old_ids = []
    added = [i for i in new_ids if i not in old_ids]
    removed = [i for i in old_ids if i not in new_ids]
    t.collab_teacher_ids = _j.dumps(new_ids)
    # clean verify / not-completed maps for removed teachers
    for field in ("collab_verified", "collab_not_completed"):
        try:
            m = _j.loads(getattr(t, field) or "{}")
        except Exception:
            m = {}
        for rid in removed:
            m.pop(str(rid), None)
        setattr(t, field, _j.dumps(m))
    # history + notifications
    for i in added:
        nm = _c_tname(db, i) or ("Teacher #%s" % i)
        try: _c_hist(t, "collab_added", "%s added to collaboration by production manager" % nm)
        except Exception: pass
        _notify_teacher_by_profile(db, i, "Added to a collaboration",
                                   'You have been added to "%s".' % (t.title or "a task"), t.id)
    for i in removed:
        nm = _c_tname(db, i) or ("Teacher #%s" % i)
        try: _c_hist(t, "collab_removed", "%s removed from collaboration by production manager" % nm)
        except Exception: pass
        _notify_teacher_by_profile(db, i, "Removed from a collaboration",
                                   'You are no longer part of "%s".' % (t.title or "a task"), t.id)
    db.commit()
    ids = _c_all_ids(t)
    vmap = _c_vmap(t)
    return {"ok": True, "added": len(added), "removed": len(removed),
            "collaborators": [{"id": i, "name": _c_tname(db, i) or ("Teacher #%s" % i),
                               "verified": bool(vmap.get(str(i))), "primary": (i == primary)} for i in ids]}


@router.get("/collab-teachers")
def prod_collab_teachers(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """All active teachers (id + name) for the collab add/remove picker."""
    out = []
    for tp in db.query(TeacherProfile).join(User, TeacherProfile.user_id == User.id).filter(User.is_active == True).all():
        out.append({"id": tp.id, "name": (tp.user.name if tp.user else ("Teacher #%s" % tp.id))})
    out.sort(key=lambda x: x["name"].lower())
    return {"teachers": out}


# ============================================================ VINTAGE (Old / New)
# Slice 7: mark a video as Old (pre-portal) so it does NOT count toward this month's
# performance, or New (default). This ONLY sets the is_old flag and busts the board cache
# exactly like the admin — it does NOT change any performance/payout calculation.
@router.post("/tasks/{tid}/mark-old")
def prod_mark_old(tid: int, payload: dict = Body(default={}),
                  db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    t.is_old = bool((payload or {}).get("is_old", True))
    db.commit()
    try:
        import perf_engine as _pe
        _pe.bust_board_cache()
    except Exception:
        pass
    return {"ok": True, "id": t.id, "is_old": bool(t.is_old)}


# ============================================================ PROJECT ASSIGN (syllabus)
# Slice 8: assign a whole subject's worth of videos as a PROJECT — items generated from the
# syllabus chapters (PE / TMA scope) or a custom list, with a weekly quota and final
# deadline. Reuses the admin Task Manager's exact helpers (no duplicate logic), so admin and
# production stay perfectly in sync.
try:
    from video_tasks import (_subject_teachers as _p_subject_teachers,
                             _chapters_for as _p_chapters_for,
                             _sync_chapters as _p_sync_chapters,
                             _stable_subject_display as _p_subj_display,
                             _parse_deadline as _p_parse_dl,
                             _teacher_profile as _p_teacher_profile,
                             _teacher_name as _p_teacher_name,
                             _hist_add as _p_hist, _vt_notify as _p_notify,
                             _ch_status as _p_ch_status,
                             WEEK_DAYS as _P_WEEK_DAYS,
                             CHAPTER_EDIT_STATUSES as _P_CH_STATUSES)
    from models import VideoTaskChapter as _PVChapter
    _PROJECT_OK = True
except Exception:   # pragma: no cover
    _PROJECT_OK = False


@router.get("/subjects")
def prod_subjects(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from models import AvailableSubject, TeacherProfile
    out = {"10": [], "12": [], "UG-PG": []}
    _catalog = set()   # NIOS 10/12 subject names (lowercased) — sab yahan aate hain
    for s in db.query(AvailableSubject).filter(AvailableSubject.is_active == True).all():
        out.setdefault(s.class_level, []).append(
            {"id": s.id, "name": s.name, "code": s.code, "mode": (s.mode or "live")})
        _catalog.add((s.name or "").strip().lower())
    # UG-PG (college) subjects — AUTHORITATIVE: Category Access ke non-NIOS categories
    # ke CategorySubject (du_sol / UG-PG papers). Wahi naam jo admin ne banaye hain.
    _seen = set()
    _ug = []
    try:
        from category_models import Category, CategorySubject
        noncat_ids = [c.id for c in db.query(Category).filter(
            Category.internal_key != "nios").all()]
        if noncat_ids:
            for cs in db.query(CategorySubject).filter(
                    CategorySubject.category_id.in_(noncat_ids)).all():
                _nm = (cs.name or "").strip()
                if _nm and _nm.lower() not in _seen:
                    _seen.add(_nm.lower()); _ug.append(_nm)
    except Exception:
        pass
    out["UG-PG"] = [{"id": 0, "name": n, "code": "", "mode": "recorded"} for n in sorted(_ug)]
    return out


@router.get("/project/subject-teachers")
def prod_project_subject_teachers(subject: str = "", class_level: str = "",
                                  db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    if not _PROJECT_OK:
        return {"teachers": []}
    return {"teachers": _p_subject_teachers(db, subject, class_level)}


@router.get("/project/chapters-preview")
def prod_project_chapters_preview(subject: str = "", class_level: str = "", scope: str = "",
                                  group: str = "", teacher_id: int = 0, db: Session = Depends(get_db),
                                  me=Depends(get_pm_or_admin)):
    if not _PROJECT_OK:
        return {"count": 0, "titles": [], "source": "none"}
    subject = (subject or "").strip()
    if not subject:
        return {"count": 0, "titles": [], "source": "none"}
    if class_level not in ("10", "12"):
        class_level = ""
    tp = _p_teacher_profile(db, teacher_id) if teacher_id else None
    titles, src = _p_chapters_for(db, tp.id if tp else 0, subject, class_level, scope, group)
    _catp, _ = _p_chapters_for(db, tp.id if tp else 0, subject, class_level, "", "categories")
    return {"count": len(titles), "titles": titles[:8], "source": src,
            "has_categories": len(_catp) > 0}


@router.post("/project")
def prod_create_project(payload: dict = Body(...), db: Session = Depends(get_db),
                        me=Depends(get_pm_or_admin)):
    if not _PROJECT_OK:
        raise HTTPException(400, "Project assignment is not available on this server build.")
    import json as _pj, re as _pre
    subject = (payload.get("subject") or "").strip()
    class_level = (payload.get("class_level") or "").strip()
    if class_level not in ("10", "12"):
        class_level = ""
    connect = bool(payload.get("connect"))
    final_dl = _p_parse_dl(payload.get("deadline"))
    if not final_dl:
        raise HTTPException(400, "Final deadline is required")
    tp = None
    tid = int(payload.get("teacher_id") or 0)
    if tid:
        tp = _p_teacher_profile(db, tid)
        if not tp:
            raise HTTPException(404, "Teacher not found")
    elif subject:
        matches = _p_subject_teachers(db, subject, class_level)
        if not matches:
            raise HTTPException(400, "No active teacher found for this subject — please select one manually.")
        tp = _p_teacher_profile(db, matches[0]["profile_id"])
    if not tp:
        raise HTTPException(400, "Select a teacher, or choose a subject for auto-fetch.")
    display = _p_subj_display(subject, class_level) if subject else ""
    title = (payload.get("title") or "").strip() or (("Project — %s" % display) if display else "")
    if not title:
        raise HTTPException(400, "A subject or a project title is required")
    try:
        weekly_quota = max(0, min(50, int(payload.get("weekly_quota") or 0)))
    except Exception:
        weekly_quota = 0
    weekly_day = (payload.get("weekly_day") or "").strip().lower()
    if weekly_day and weekly_day not in _P_WEEK_DAYS:
        raise HTTPException(400, "Invalid weekly day — use monday..sunday")
    scope = (payload.get("chapter_scope") or "").strip().lower()
    if scope not in ("pe", "tma"):
        scope = ""
    p_group = (payload.get("chapter_group") or "").strip().lower()
    if p_group not in ("chapters", "categories"):
        p_group = ""
    item_source, items = "custom", []
    if connect and subject:
        items, _src = _p_chapters_for(db, tp.id, subject, class_level, scope, p_group)
        item_source = "syllabus"
        if not items:
            raise HTTPException(400, "No chapters found for this scope in the syllabus manager — "
                                     "choose a different scope or enter video names manually (Connect: No).")
    else:
        seen = set()
        for it in (payload.get("items") or []):
            s2 = _pre.sub(r"\s+", " ", str(it or "")).strip()
            if s2 and s2.lower() not in seen:
                seen.add(s2.lower()); items.append(s2[:300])
            if len(items) >= 100:
                break
        if not items:
            raise HTTPException(400, "Add at least one video/item name (or turn on syllabus connect).")
    t = VideoTask(teacher_id=tp.id, title=title, kind="project", subject=display,
                  video_type="Project", status="assigned", proposed_by="admin",
                  proposal_ok="approved", deadline=final_dl,
                  remarks=(payload.get("remarks") or "").strip(),
                  reference=(payload.get("reference") or "").strip(),
                  weekly_quota=weekly_quota, weekly_day=weekly_day, item_source=item_source)
    db.add(t); db.flush()
    if items:
        _p_sync_chapters(db, t, items)
    try:
        pc.ensure_ref_code(t)
    except Exception:
        pass
    wk = []
    if weekly_quota:
        wk.append("%d videos/week" % weekly_quota)
    if weekly_day:
        wk.append("due every %s" % weekly_day.title())
    try:
        _p_hist(t, "assigned", "Project assigned — %d video items. Final deadline: %s" % (
            len(items), final_dl.strftime("%d %b %Y, %I:%M %p")))
    except Exception:
        pass
    if tp.user_id:
        try:
            _p_notify(db, tp.user_id, "New Project — %s" % title,
                      'You have been assigned a new project: "%s" (%d videos). Final deadline: %s.'
                      % (title, len(items), final_dl.strftime("%d %b %Y, %I:%M %p")))
        except Exception:
            pass
    db.commit()
    return {"ok": True, "id": t.id, "teacher": _p_teacher_name(db, tp.id), "total": len(items)}


@router.get("/tasks/{tid}/chapters")
def prod_task_chapters(tid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    if not _PROJECT_OK:
        return {"chapters": []}
    t = _task(db, tid)
    rows = (db.query(_PVChapter).filter(_PVChapter.task_id == t.id)
            .order_by(_PVChapter.sort.asc(), _PVChapter.id.asc()).all())
    # SELF-HEAL on read: any chapter whose QC passed AND whose thumbnail obligation is already
    # satisfied must not stay stuck at 'Waiting for Thumbnail'. Persist the publish-gate result so
    # the DB (not just the derived view) is corrected. Writes only when something actually changes.
    _healed = False
    for _c in rows:
        try:
            if (getattr(_c, "qc_status", "") or "") == "approved" \
                    and (getattr(_c, "lifecycle", "") or "") == "qc_pending" \
                    and not _chapter_publish_blocked(_c):
                _recompute_chapter_publish(db, _c, me, note="Auto-heal: thumbnail already final")
                _healed = True
        except Exception:
            pass
    if _healed:
        try:
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
    def _rv(c):
        rs = (getattr(c, "review_status", "") or "").strip()
        if rs in ("pending", "approved", "changes"):
            return rs
        return "approved" if (c.link or "").strip() else ""
    _pe = getattr(t, "project_editor_id", None)
    import video_tasks as _vt
    nm = _staff_name_map(db, [c.editor_id for c in rows] + [c.graphics_id for c in rows] + [_pe])
    return {"is_project": (getattr(t, "kind", "") == "project"),
            "project_editor_id": _pe, "project_editor_name": nm.get(_pe, ""),
            "chapters": [{"id": c.id, "title": c.title, "link": (c.link or ""),
                          "status": _p_ch_status(c),
                          "review": _rv(c),
                          "lifecycle": _vt._chapter_lifecycle(c),
                          "lifecycle_label": _vt._chapter_lifecycle_label(c),
                          "youtube_url": (getattr(c, "youtube_url", "") or ""),
                          "editor_inherited": bool(getattr(c, "editor_inherited", False)),
                          "review_note": (getattr(c, "review_note", "") or ""),
                          "editor_id": c.editor_id, "editor_name": nm.get(c.editor_id, ""),
                          "collab_editor_ids": pc.collab_editor_ids(c),
                          "collab_editor_names": [pc._name_for_staff(db, _ci) for _ci in pc.collab_editor_ids(c)],
                          "graphics_id": c.graphics_id, "graphics_name": nm.get(c.graphics_id, ""),
                          "edit_state": (getattr(c, "edit_state", "") or ""),
                          "edited_link": (getattr(c, "edited_link", "") or ""),
                          "edited_at": pc._dt(getattr(c, "edited_at", None)),   # stored UTC -> IST
                          "qc_status": (getattr(c, "qc_status", "") or ""),
                          "qc_note": (getattr(c, "qc_note", "") or ""),
                          "edit_review_status": (getattr(c, "edit_review_status", "") or ""),
                          "edit_review_note": (getattr(c, "edit_review_note", "") or ""),
                          "edit_reviewer_name": (getattr(c, "edit_reviewer_name", "") or ""),
                          "edit_review_rating": (getattr(c, "edit_review_rating", None)),
                          "quality_rating": (getattr(c, "quality_rating", None)),
                          "thumbnail_link": (getattr(c, "thumbnail_link", "") or ""),
                          "thumb_preview": _chap_thumb_preview(c),
                          "gfx_state": (getattr(c, "gfx_state", "") or ""),
                          "upload_date": (c.upload_date.strftime("%d %b %Y, %I:%M %p") if getattr(c, "upload_date", None) else ""),
                          "upload_date_iso": (c.upload_date.strftime("%Y-%m-%dT%H:%M:%S") if getattr(c, "upload_date", None) else ""),
                          "upload_remarks": (getattr(c, "upload_remarks", "") or ""),
                          "assigned": bool(c.editor_id or c.graphics_id)} for c in rows]}


@router.get("/board-chapters")
def pm_board_chapters(db: Session = Depends(get_db), me=Depends(get_pm_or_admin),
                      date_field: str = "", date_range: str = "", date_from: str = "", date_to: str = ""):
    """Phase 2b: submitted project CHAPTERS as board items, mapped to the board's lifecycle
    vocabulary so they slot into Editing / QC / Ready / Uploaded columns next to normal tasks.
    Shoot-pending chapters (no link) stay only in the Projects screen. Read-only, additive."""
    if not _PROJECT_OK:
        return {"chapters": []}
    import video_tasks as pc_vt
    t, ch = VideoTask, _PVChapter
    # _chapter_lifecycle also checks thumbnail obligations before advancing an approved edit.
    fields = [ch.id, ch.task_id, ch.title, ch.link, ch.review_status, ch.edit_state, ch.edit_status,
              ch.lifecycle, ch.qc_status, ch.youtube_url, ch.published_at, ch.edited_link, ch.thumbnail_link,
              ch.editor_id, ch.collab_editor_ids, ch.graphics_id, ch.qc_note, ch.edit_review_status,
              ch.edit_review_note, ch.deadline, ch.gfx_state, ch.thumb_direct, ch.thumb_credited_by,
              ch.thumb_approved_at, t.subject]
    # Only presence is needed. Keep reference and candidate lists on the detail endpoint.
    for field in (ch.thumb_refs, ch.thumb_candidates, ch.thumb_instructions):
        fields.append(func.substr(func.trim(field), 1, 1).label(field.key))
    query = pc.pm_creator_query(db.query(*fields).select_from(ch).join(t, ch.task_id == t.id)
                .filter(t.cancelled == False, t.kind.in_(["one_shot", "rapid_revision", "project"]),
                        ch.link != ""))
    # Chapters have no created_at. Created uses the parent, the other fields use chapter dates.
    field = (date_field or "").lower().strip()
    col, utc = {"deadline": (ch.deadline, False), "upload": (ch.upload_date, False),
                "editing_done": (ch.edited_at, True)}.get(field, (t.created_at, True))
    start, end = pc.date_window_ist(date_range, date_from, date_to)
    if start:
        query = query.filter(col >= (start - pc.IST_OFFSET if utc else start))
    if end:
        query = query.filter(col < (end - pc.IST_OFFSET if utc else end))
    chs = [c for c in query if (c.link or "").strip()]
    collaborators = {c.id: pc.collab_editor_ids(c) for c in chs}
    ids = {i for c in chs for i in (c.editor_id, c.graphics_id, *collaborators[c.id]) if i}
    sp = ProductionStaffProfile
    names = dict(db.query(sp.id, User.name).outerjoin(User, sp.user_id == User.id)
                 .filter(sp.id.in_(ids)).all()) if ids else {}
    nm = {sid: name or ("#%d" % sid) for sid, name in names.items()}
    out = []
    for c in chs:
        link = c.link.strip()
        rs = (c.review_status or "").strip()
        es = c.edit_state or ""
        est = c.edit_status or ""
        lc = pc_vt._chapter_lifecycle(c)
        out.append({
            "cid": c.id, "task_id": c.task_id, "title": c.title or "Chapter",
            "subject": c.subject, "teacher": c.creator_name, "ref_code": "PROJECT",
            "lifecycle": lc, "lifecycle_label": pc_vt.CHAPTER_STATE_LABELS.get(lc, ""), "link": link,
            "edited_link": (getattr(c, "edited_link", "") or ""),
            "thumbnail_link": (getattr(c, "thumbnail_link", "") or ""),
            "youtube_url": (getattr(c, "youtube_url", "") or ""),
            "editor_id": c.editor_id, "editor_name": nm.get(c.editor_id, ""),
            "collab_editor_ids": collaborators[c.id],
            "collab_editor_names": [names.get(i) or "" for i in collaborators[c.id]],
            "graphics_id": c.graphics_id, "graphics_name": nm.get(c.graphics_id, ""),
            "review_status": rs, "edit_state": es, "edit_status": est,
            "qc_status": (getattr(c, "qc_status", "") or ""),
            "qc_note": (getattr(c, "qc_note", "") or ""),
            "edit_review_status": (getattr(c, "edit_review_status", "") or ""),
            "edit_review_note": (getattr(c, "edit_review_note", "") or ""),
            "deadline": pc._dt(getattr(c, "deadline", None)),
        })
    return {"chapters": out}


@router.get("/chapters/{cid}/chat")
def pm_chapter_chat(cid: int, pair: str = "", db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    import video_tasks as _vt
    return _vt.chapter_chat_get(db, me, cid, pair=pair)


@router.post("/chapters/{cid}/chat")
def pm_chapter_chat_add(cid: int, pair: str = "", payload: dict = Body(...), db: Session = Depends(get_db),
                        me=Depends(get_pm_or_admin)):
    import video_tasks as _vt
    _role = "admin" if (getattr(me, "role", "") == "admin") else "production_manager"
    return _vt.chapter_chat_add(db, me, cid, payload, _role, pair=pair)


@router.post("/chapters/{cid}/chat-ping")
def pm_chapter_chat_ping(cid: int, pair: str = "", payload: dict = Body(default={}), db: Session = Depends(get_db),
                         me=Depends(get_pm_or_admin)):
    import video_tasks as _vt
    return _vt.chapter_chat_ping(db, me, cid, typing=bool((payload or {}).get("typing")), pair=pair)


@router.get("/chapters/{cid}/timeline")
def pm_chapter_timeline(cid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    import video_tasks as _vt
    return _vt.chapter_timeline(db, cid)


@router.post("/chapter-status")
def prod_chapter_status(payload: dict = Body(...), db: Session = Depends(get_db),
                        me=Depends(get_pm_or_admin)):
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    cid = int(payload.get("chapter_id") or 0)
    status = (payload.get("status") or "").strip()
    if status not in _P_CH_STATUSES:
        raise HTTPException(400, "Invalid status — use editing_soon / editing_done / uploaded")
    row = db.query(_PVChapter).filter(_PVChapter.id == cid).first()
    if not row:
        raise HTTPException(404, "Chapter not found")
    if not (row.link or "").strip():
        raise HTTPException(400, "Video link is not submitted yet — status can be set only after that.")
    t = db.query(VideoTask).filter(VideoTask.id == row.task_id).first()
    if not t or (getattr(t, "kind", "") or "") not in ("one_shot", "rapid_revision", "project"):
        raise HTTPException(404, "Project not found")
    row.edit_status = status
    try:
        _p_hist(t, "progress", '"%s" production status set to %s' % (row.title, status))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "chapter_id": cid, "status": status}


# ============================================================ PROJECTS LIST (premium section)
@router.post("/chapter-edit")
def prod_chapter_edit(payload: dict = Body(...), db: Session = Depends(get_db),
                      me=Depends(get_pm_or_admin)):
    """PM/Admin: edit a project chapter's own simple fields in ONE place (parity with task Edit) —
    title (rename), deadline, thumbnail link, and YouTube URL. Editor/graphics assignment keep their
    dedicated, side-effect-aware flows (the Edit drawer links to them), so nothing fragile is
    duplicated here. YouTube goes through _chapter_set_youtube for scheme + lifecycle consistency."""
    from models import VideoTaskChapter as _VC
    cid = int(payload.get("chapter_id") or 0)
    c = db.query(_VC).filter(_VC.id == cid).first()
    if not c:
        raise HTTPException(404, "Chapter not found")
    title = (payload.get("title") or "").strip()
    if title:
        c.title = title[:300]
    if "deadline" in payload:
        dl = (payload.get("deadline") or "").strip()
        if dl:
            try:
                c.deadline = datetime.fromisoformat(dl.replace("Z", ""))
            except Exception:
                pass
        else:
            c.deadline = None
    if "thumbnail_link" in payload:
        c.thumbnail_link = (payload.get("thumbnail_link") or "").strip()
    try:
        c.changed_at = datetime.utcnow()
    except Exception:
        pass
    db.commit()
    # YouTube last, via the shared helper (normalises scheme + flips lifecycle when live)
    if "youtube_url" in payload:
        yu = (payload.get("youtube_url") or "").strip()
        if yu:
            try:
                _chapter_set_youtube(db, me, cid, yu)
            except Exception:
                pass
    return {"ok": True}


# Projects = one_shot / rapid_revision / project. Each shows chapter progress so the PM can
# see, per subject, how many videos are done. Same VideoTask + VideoTaskChapter data as admin.
@router.post("/chapter-review")
def prod_chapter_review(payload: dict = Body(...), db: Session = Depends(get_db),
                        me=Depends(get_pm_or_admin)):
    """PM/admin approves or sends back a single project video (mirrors task approval)."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    return _vt._do_chapter_review(db, payload.get("chapter_id"), payload.get("action"),
                                  payload.get("note") or "")


@router.post("/chapter-qc")
def prod_chapter_qc(payload: dict = Body(...), db: Session = Depends(get_db),
                    me=Depends(get_pm_or_admin)):
    """PM/Admin QC on an editor's EDITED project video.
    approve -> QC passed (ready); changes -> sent back to the editor to redo."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    row = db.query(_PVChapter).filter(_PVChapter.id == int(payload.get("chapter_id") or 0)).first()
    if not row:
        raise HTTPException(404, "Video not found")
    # A chapter is "awaiting QC" exactly when the UI shows the Review-Edit button, i.e.
    # chapter_allowed_actions -> qc_approve: canonical lifecycle == 'qc_pending' and not yet
    # QC-approved. Earlier this gated on edit_state=='edited' alone, which drifts on legacy/
    # admin-reset/partial-write rows (lifecycle says qc_pending but edit_state is stale) — so the
    # button appeared yet the endpoint rejected it with "not submitted for QC yet". Key off the
    # canonical lifecycle (+ a present edited link) so the button and the endpoint never disagree.
    import video_tasks as _vt
    _lc = _vt._chapter_lifecycle(row)
    _qc = (getattr(row, "qc_status", "") or "")
    _has_edit = ((getattr(row, "edit_state", "") or "") == "edited") or bool((getattr(row, "edited_link", "") or "").strip())
    if not (_has_edit and _lc == "qc_pending" and _qc != "approved"):
        raise HTTPException(400, "This video is not submitted for QC yet")
    action = (payload.get("action") or "").strip()
    note = (payload.get("note") or "").strip()
    t = db.query(VideoTask).filter(VideoTask.id == row.task_id).first()
    _ed_uid = None
    if row.editor_id:
        _sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == row.editor_id).first()
        _ed_uid = _sp.user_id if _sp else None
    import video_tasks as _vt
    if action == "approve":
        # QC pass -> mark the edit QC-satisfied, then the CENTRAL gate decides ready_for_youtube.
        # If a required thumbnail is still missing, the gate HOLDS it (never jumps to the YouTuber).
        row.edit_state = "edited"
        row.qc_status = "approved"
        _vt._chap_event(row, "qc_approved", "Edit passed QC", actor=me)
        new_lc = _recompute_chapter_publish(db, row, me, note="QC approved")
        if _ed_uid:
            pc.notify(db, _ed_uid, "QC Approved",
                      f'Your edit of "{row.title}" passed QC.', "video_task", link=str(row.task_id))
        db.commit()
        # QC technical acceptance -> project-based editor ki chapter earning ko technical_ok
        try:
            import editor_finance as _ef
            _ef.mark_technical_ok(db, "PROJECT_CHAPTER", row.id)
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
        return {"ok": True, "qc_status": row.qc_status, "lifecycle": new_lc,
                "publish_blocked": _chapter_publish_blocked(row)}
    if action == "changes":
        if not note:
            raise HTTPException(400, "Please add a short note about the changes")
        try:
            row.qc_revision = int(getattr(row, "qc_revision", 0) or 0) + 1
        except Exception:
            row.qc_revision = 1
        _vt.set_chapter_state(db, row, "qc_changes", actor=me, note=note[:600], force=True)
        if _ed_uid:
            pc.notify(db, _ed_uid, "Changes Required in your edit",
                      f'"{row.title}": {note[:140]}', "video_task", link=str(row.task_id))
        # record the change note in the chapter chat so the editor sees details
        try:
            _crole = "admin" if getattr(me, "role", "") == "admin" else "production_manager"
            _vt._vtc_add(db, row.task_id, me, "Changes required in the edited video:\n" + note,
                         _crole, "", _vt._chap_aud(row.id))
        except Exception:
            pass
        db.commit()
        return {"ok": True, "qc_status": row.qc_status, "lifecycle": row.lifecycle}
    raise HTTPException(400, "Unknown action")


@router.post("/chapter-deadline")
def prod_chapter_deadline(payload: dict = Body(...), db: Session = Depends(get_db),
                          me=Depends(get_pm_or_admin)):
    """PM/Admin DIRECTLY sets/extends a chapter's EDITOR deadline (no request needed). Parity with
    the normal-task editor deadline edit. Old value kept in the chapter timeline."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    row = db.query(_PVChapter).filter(_PVChapter.id == int(payload.get("chapter_id") or 0)).first()
    if not row:
        raise HTTPException(404, "Video not found")
    raw = (payload.get("editor_deadline") or payload.get("deadline") or "").strip()
    if not raw:
        raise HTTPException(400, "Please choose the new editor deadline.")
    try:
        newdl = datetime.fromisoformat(raw.replace("Z", ""))
    except Exception:
        raise HTTPException(400, "Invalid date/time.")
    old = getattr(row, "editor_deadline", None)
    row.editor_deadline = newdl
    # agar koi pending request thi to use bhi resolve kar do (PM ne manually set kar diya)
    if (getattr(row, "deadline_req_status", "") or "") == "pending":
        row.deadline_req_status = "approved"
    _vt._chap_event(row, "deadline_extended",
                    "Editor deadline set: %s → %s" % (
                        (old.strftime("%d %b %Y, %I:%M %p") if old else "none"),
                        newdl.strftime("%d %b %Y, %I:%M %p")), actor=me)
    # editor ko notify karo
    try:
        if getattr(row, "editor_id", None):
            ep = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == row.editor_id).first()
            if ep and ep.user_id:
                pc.notify(db, ep.user_id, "Editor deadline updated",
                          'New deadline for "%s": %s.' % (row.title or "chapter",
                                                          newdl.strftime("%d %b %Y, %I:%M %p")),
                          "video_task", link=("chap:%d" % row.id))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "chapter_id": row.id,
            "editor_deadline": (newdl.strftime("%d %b %Y, %I:%M %p"))}


@router.post("/chapter-deadline-decision")
def prod_chapter_deadline_decision(payload: dict = Body(...), db: Session = Depends(get_db),
                                   me=Depends(get_pm_or_admin)):
    """PM/Admin approves or rejects an editor's deadline-extension request on a CHAPTER.
    approve -> editor_deadline = requested value; reject -> current deadline stands."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    row = db.query(_PVChapter).filter(_PVChapter.id == int(payload.get("chapter_id") or 0)).first()
    if not row:
        raise HTTPException(404, "Video not found")
    if (getattr(row, "deadline_req_status", "") or "") != "pending":
        raise HTTPException(400, "No pending deadline request on this chapter.")
    decision = (payload.get("decision") or "").strip().lower()
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "decision must be approve or reject")
    old = getattr(row, "editor_deadline", None)
    new = getattr(row, "deadline_req", None)
    if decision == "approve":
        if new:
            row.editor_deadline = new
        row.deadline_req_status = "approved"
        _vt._chap_event(row, "deadline_extended",
                        "Editor deadline extended: %s → %s" % (
                            (old.strftime("%d %b %Y, %I:%M %p") if old else "none"),
                            (new.strftime("%d %b %Y, %I:%M %p") if new else "none")), actor=me)
        _msg = 'Your deadline request for "%s" was approved. New deadline: %s.' % (
            row.title or "chapter", new.strftime("%d %b %Y, %I:%M %p") if new else "")
    else:
        row.deadline_req_status = "rejected"
        _vt._chap_event(row, "deadline_rejected", "Deadline extension rejected", actor=me)
        _msg = 'Your deadline request for "%s" was not approved. Current deadline stands.' % (row.title or "chapter")
    try:
        if getattr(row, "editor_id", None):
            ep = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == row.editor_id).first()
            if ep and ep.user_id:
                pc.notify(db, ep.user_id, "Deadline Request " + ("Approved" if decision == "approve" else "Rejected"),
                          _msg, "video_task", link=("chap:%d" % row.id))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "chapter_id": row.id, "decision": decision,
            "editor_deadline": (row.editor_deadline.strftime("%d %b %Y, %I:%M %p") if getattr(row, "editor_deadline", None) else "")}


@router.post("/chapter-upload-schedule")
def prod_chapter_upload_schedule(payload: dict = Body(...), db: Session = Depends(get_db),
                                 me=Depends(get_pm_or_admin)):
    """PM/Admin sets a tentative upload date + remarks for a QC-approved chapter."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    row = db.query(_PVChapter).filter(_PVChapter.id == int(payload.get("chapter_id") or 0)).first()
    if not row:
        raise HTTPException(404, "Video not found")
    _d = (payload.get("upload_date") or "").strip()
    if _d:
        try:
            row.upload_date = datetime.fromisoformat(_d.replace("Z", ""))
        except Exception:
            pass
    if "upload_remarks" in payload:
        row.upload_remarks = (payload.get("upload_remarks") or "").strip()[:600]
    db.commit()
    return {"ok": True, "chapter_id": row.id}


def _chapter_set_youtube(db, me, cid, url, youtuber_id=None):
    """Shared: a chapter's YouTube URL is posted -> uploaded -> completed. One chapter = one
    upload; stored at CHAPTER level (never the parent project's url). Used by PM/admin + YouTuber."""
    import video_tasks as _vt
    from video_tasks import _yt_extract_id, _yt_get_key, _yt_fetch_views
    row = db.query(_PVChapter).filter(_PVChapter.id == int(cid or 0)).first()
    if not row:
        raise HTTPException(404, "Video not found")
    lc = _vt._chapter_lifecycle(row)
    # UPDATE mode (task parity): agar chapter pehle se live/completed hai (ya URL set hai) to PM galat
    # YouTube link ko FIX kar sake — publish gate yahan apply na ho. Pehli baar publish ke liye hi gate.
    already_live = bool((getattr(row, "youtube_url", "") or "").strip()) or lc in ("uploaded", "completed")
    if (not already_live) and lc not in ("ready_for_youtube", "upload_scheduled", "uploaded"):
        raise HTTPException(400, "This video is not QC-approved / ready for YouTube yet")
    url = (url or "").strip()
    # scheme ensure karo — warna frontend window.open ise RELATIVE samajh ke app ke andar khol deta hai (404).
    if url and not (url.lower().startswith("http://") or url.lower().startswith("https://")):
        url = "https://" + url.lstrip("/")
    vid = _yt_extract_id(url)
    if not vid:
        raise HTTPException(400, "Could not read a valid YouTube video id from that URL")
    row.youtube_url = url
    row.yt_video_id = vid
    if youtuber_id:
        row.youtuber_id = youtuber_id
    if not already_live:
        row.uploaded_at = datetime.utcnow()
        _vt.set_chapter_state(db, row, "uploaded", actor=me, note="YouTube URL added", force=True)
        _vt.set_chapter_state(db, row, "completed", actor=me, note="Published", force=True)
    else:
        # sirf galat link theek ho raha hai — timeline me audit, par dobara notify/student-send nahi.
        _vt.set_chapter_state(db, row, "completed", actor=me, note="YouTube URL updated", force=True)
    t = db.query(VideoTask).filter(VideoTask.id == row.task_id).first()
    # notify editor + teacher(s) that the chapter is live — SIRF pehli baar publish par.
    if not already_live:
        try:
            if row.editor_id:
                ep = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == row.editor_id).first()
                if ep and ep.user_id:
                    pc.notify(db, ep.user_id, "Your video is live",
                              f'"{row.title}" you edited is now on YouTube.', "appreciation", link=str(row.task_id))
        except Exception:
            pass
        # AUTO: teacher ke sabhi students ko chapter ka published YouTube link bhej do (sirf ek baar)
        try:
            if t is not None and not bool(getattr(row, "students_notified", False)):
                auto_notify_students_video(db, t.teacher_id, row.youtube_url, row.title,
                                           getattr(t, "channel_name", "") or "", actor_id=getattr(me, "id", None))
                row.students_notified = True
        except Exception:
            pass
    db.commit()
    return {"ok": True, "chapter_id": row.id, "youtube_url": url, "yt_video_id": vid,
            "lifecycle": row.lifecycle}


@router.post("/chapter-youtube")
def prod_chapter_youtube(payload: dict = Body(...), db: Session = Depends(get_db),
                         me=Depends(get_pm_or_admin)):
    """PM/Admin posts the published YouTube URL for a ready chapter -> uploaded/completed."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    return _chapter_set_youtube(db, me, payload.get("chapter_id"), payload.get("youtube_url"))


# ============================================================================
# CHAPTER = FIRST-CLASS PRODUCTION TASK — parity actions (Phase 2/3)
# ----------------------------------------------------------------------------
# Shared helpers + the actions a normal VideoTask has that chapters were missing:
# submit-link (PM on behalf, audited), reshoot/reject with counts, rich editor
# assign, multi-candidate thumbnail submit + PM review/select-final/rate, PM
# direct thumbnail upload, credit-existing thumbnail/edit, link-existing YouTube
# reconciliation, and a separate PM editor quality rating. Every action is atomic,
# authorised (get_pm_or_admin), and records a timeline event via set_chapter_state /
# _chap_event. The business rules mirror the normal task; only the storage differs.
# ============================================================================
def _chap(db, cid):
    row = db.query(_PVChapter).filter(_PVChapter.id == int(cid or 0)).first()
    if not row:
        raise HTTPException(404, "Chapter not found")
    return row


def _actor_role(me):
    return "admin" if (getattr(me, "role", "") == "admin") else "production_manager"


def _actor_name(me):
    return (getattr(me, "name", "") or ("Admin" if getattr(me, "role", "") == "admin" else "Production Manager"))


def _chap_norm_images(imgs, bucket="thumbnails"):
    """Normalise a list of image inputs (data-URL / http URL) to stored URLs via R2.
    Mirrors the normal flow — never store raw base64 blobs in text columns."""
    out = []
    if not isinstance(imgs, list):
        return out
    r2 = None
    try:
        r2 = __import__("r2_storage")
    except Exception:
        r2 = None
    for im in imgs[:12]:
        s = (str(im or "")).strip()
        if not s:
            continue
        if s.startswith("http"):
            out.append(s); continue
        if r2 is not None and s.startswith("data:"):
            try:
                hint = s.split(",", 1)[0].split(":", 1)[1].split(";", 1)[0] or "image/jpeg"
                out.append(r2.normalize(s, bucket, hint)); continue
            except Exception:
                pass
        out.append(s)   # last resort: keep as-is (short URL / drive link)
    return out


def _chap_thumb_final(c):
    """A chapter HAS a final thumbnail if the PM uploaded/credited/approved one."""
    return bool((getattr(c, "thumbnail_link", "") or "").strip())


def _chap_thumb_preview(c):
    """Best available thumbnail IMAGE to paint on a chapter card: the final approved
    thumbnail if one exists, else the newest submitted candidate (so an approved OR
    just-submitted thumbnail shows up on the card like the task system — never a blank
    letter placeholder when an image is on file). Returns a URL string ('' if none)."""
    link = (getattr(c, "thumbnail_link", "") or "").strip()
    if link:
        return link
    cands = _chap_json_list(getattr(c, "thumb_candidates", ""))
    for v in reversed(cands):
        if isinstance(v, dict):
            u = (v.get("url") or v.get("link") or v.get("src") or "").strip()
        else:
            u = str(v or "").strip()
        if u:
            return u
    return ""


def _chap_lock(db, c):
    """Take a row lock on the chapter for the rest of the transaction (optimistic -> pessimistic
    at the moment of mutation). No-op on SQLite; serialises concurrent writers on MySQL/InnoDB."""
    try:
        db.refresh(c, with_for_update=True)
    except Exception:
        pass
    return c


def _chapter_thumb_ready(c):
    """The thumbnail obligation is SATISFIED: a final thumbnail exists AND it is approved /
    uploaded-direct / credited (i.e. the graphics side is genuinely done, not just a preview)."""
    if not _chap_thumb_final(c):
        return False
    gfx = (getattr(c, "gfx_state", "") or "")
    return bool(gfx in ("done", "approved") or getattr(c, "thumb_direct", False)
                or (getattr(c, "thumb_credited_by", "") or "") or getattr(c, "thumb_approved_at", None))


def _chapter_publish_blocked(c):
    """QC/edit is satisfied but a REQUIRED thumbnail is not final yet -> the chapter is held
    out of ready_for_youtube (shown as 'Waiting for Thumbnail')."""
    import video_tasks as _vt
    qc_ok = ((getattr(c, "qc_status", "") or "") == "approved")
    if not qc_ok:
        return False
    if _vt._chapter_lifecycle(c) in ("uploaded", "completed"):
        return False
    return _chap_thumb_required(c) and not _chapter_thumb_ready(c)


def _recompute_chapter_publish(db, c, me, note=""):
    """THE one canonical publishing gate. A chapter becomes ready_for_youtube ONLY when the
    EDIT/QC requirement is satisfied AND (a thumbnail isn't required OR a final thumbnail is
    ready). Otherwise it is HELD at qc_pending (labelled 'Waiting for Thumbnail') so it is never
    sent to the YouTuber early. Call this after QC approve, credit-edit, and every thumbnail
    finalisation — never force ready_for_youtube independently."""
    import video_tasks as _vt
    lc = _vt._chapter_lifecycle(c)
    if lc in ("uploaded", "completed"):
        return lc
    if (getattr(c, "qc_status", "") or "") != "approved":
        return lc
    if (not _chap_thumb_required(c)) or _chapter_thumb_ready(c):
        if lc != "ready_for_youtube":
            _vt.set_chapter_state(db, c, "ready_for_youtube", actor=me,
                                  note=(note or "QC passed & thumbnail ready"), force=True)
    else:
        # QC done but a required thumbnail is still pending -> HOLD at qc_pending.
        # (qc_status stays 'approved'; the work-item/live-progress relabel this 'Waiting for Thumbnail'.)
        c.edit_state = "edited"
        c.qc_status = "approved"
        c.lifecycle = "qc_pending"
        if hasattr(c, "changed_at"):
            c.changed_at = _vt._now_ist()
    return _vt._chapter_lifecycle(c)


def _chap_json_list(v):
    try:
        x = json.loads(v or "[]")
        return x if isinstance(x, list) else []
    except Exception:
        return []


def _chap_push_candidate_history(c, urls, note=""):
    hist = _chap_json_list(getattr(c, "thumb_candidate_history", ""))
    import video_tasks as _vt
    hist.append({"round": len(hist) + 1,
                 "at": _vt._now_ist().strftime("%d %b %Y, %I:%M %p"),
                 "urls": list(urls or []), "note": (note or "")[:200]})
    c.thumb_candidate_history = json.dumps(hist[-30:])


def chapter_allowed_actions(c, role="pm"):
    """ONE allowed-actions engine for a chapter work-item (parity with the normal task's
    next_action). Returns {action: bool} so the UI never shows an impossible button and
    JS never re-implements lifecycle rules. role: pm | admin | editor | graphics | teacher | youtuber."""
    import video_tasks as _vt
    lc = _vt._chapter_lifecycle(c)
    link = bool((getattr(c, "link", "") or "").strip())
    edited = bool((getattr(c, "edited_link", "") or "").strip())
    gfx = (getattr(c, "gfx_state", "") or "")
    has_final = _chap_thumb_final(c)
    cands = _chap_json_list(getattr(c, "thumb_candidates", ""))
    is_pm = role in ("pm", "admin", "production_manager")
    A = {k: False for k in (
        "submit_link", "update_link", "approve_creator", "request_changes", "reshoot",
        "assign_editor", "assign_graphics", "credit_edit", "credit_thumbnail",
        "upload_thumbnail", "thumbnail_review", "qc_approve", "request_edit_changes",
        "rate_editor", "schedule_upload", "post_youtube", "link_existing_youtube",
        "start_editing", "submit_edit", "teacher_review")}
    if is_pm:
        A["submit_link"] = (not link) or lc in ("awaiting_creator", "changes_required")
        A["update_link"] = link and lc not in ("uploaded", "completed")
        if lc == "pm_review":
            A["approve_creator"] = A["request_changes"] = A["reshoot"] = True
        if lc in ("approved", "editor_assigned", "editing", "editing_paused", "qc_changes"):
            A["assign_editor"] = True
        if lc in ("approved", "editor_assigned", "editing", "editing_paused",
                  "qc_pending", "qc_changes", "ready_for_youtube") and not has_final:
            A["assign_graphics"] = True
            A["upload_thumbnail"] = True
            A["credit_thumbnail"] = True
        # PM can review thumbnails ONLY once the designer has actually submitted a fresh set
        # (gfx_state == 'submitted'); 'changes' means it is back with the designer.
        if cands and gfx == "submitted" and not has_final:
            A["thumbnail_review"] = True
        # credit an off-portal edit when none has come through the pipeline
        if lc in ("approved", "editor_assigned") and not edited:
            A["credit_edit"] = True
        # offer QC only when the edit is genuinely awaiting review — not when it's already
        # QC-approved and merely HELD waiting for the thumbnail (publish gate).
        if lc == "qc_pending" and (getattr(c, "qc_status", "") or "") != "approved":
            A["qc_approve"] = A["request_edit_changes"] = True
        if edited and lc in ("qc_pending", "ready_for_youtube", "uploaded", "completed") and getattr(c, "editor_id", None):
            A["rate_editor"] = True
        if lc == "ready_for_youtube":
            A["schedule_upload"] = A["post_youtube"] = True
        if lc in ("uploaded",):
            A["post_youtube"] = True
        # reconcile an already-live video for any not-yet-published chapter
        if lc not in ("completed",) and not (getattr(c, "youtube_url", "") or "").strip():
            A["link_existing_youtube"] = True
        # already-live chapter ka GALAT YouTube link PM fix kar sake (task parity)
        if (getattr(c, "youtube_url", "") or "").strip():
            A["edit_youtube"] = True
    if role == "editor":
        if lc in ("editor_assigned",):
            A["start_editing"] = True
        if lc in ("editing", "editing_paused", "qc_changes"):
            A["submit_edit"] = True
    if role == "teacher":
        if edited and lc in ("qc_pending", "ready_for_youtube") and (getattr(c, "edit_review_status", "") or "") in ("", "pending"):
            A["teacher_review"] = True
    return A


def chapter_work_item(db, c, t=None, role="pm", name_map=None):
    """Normalised production work-item for a chapter (parity shape with a normal task), so the
    frontend and the live-progress dashboard render from ONE representation with no special cases."""
    import video_tasks as _vt
    if t is None:
        t = db.query(VideoTask).filter(VideoTask.id == c.task_id).first()
    nm = name_map if name_map is not None else _staff_name_map(
        db, [getattr(c, "editor_id", None), getattr(c, "graphics_id", None)])
    lc = _vt._chapter_lifecycle(c)
    teacher_name = ""
    teacher_id = None
    try:
        if t is not None:
            teacher_id = getattr(t, "teacher_id", None)
            teacher_name = pc.creator_info(db, t)[0] if hasattr(pc, "creator_info") else ""
    except Exception:
        teacher_name = ""
    _dt = lambda d: (d.strftime("%d %b %Y, %I:%M %p") if d else "")
    _blocked = _chapter_publish_blocked(c)
    _label = _vt.CHAPTER_STATE_LABELS.get(lc, lc)
    if _blocked:
        _label = "Waiting for Thumbnail"   # QC done, required thumbnail still pending (publish gate)
    try:
        _rfb_row = pc.get_active_recording_feedback(db, chapter_id=c.id)
    except Exception:
        _rfb_row = None
    try:
        _cb_row = pc.get_active_creative_brief(db, chapter_id=c.id)
    except Exception:
        _cb_row = None
    return {
        "work_type": "project_chapter",
        "id": c.id,
        "parent_project_id": c.task_id,
        "project_title": (getattr(t, "title", "") or getattr(t, "subject", "") or "Project") if t else "Project",
        "title": c.title or "",
        "subject": (getattr(t, "subject", "") or "") if t else "",
        "sort": getattr(c, "sort", 0) or 0,
        "lifecycle": lc,
        "lifecycle_label": _label,
        "publish_blocked": _blocked,
        "thumb_required": _chap_thumb_required(c),
        "teacher": teacher_name,
        "teacher_id": teacher_id,
        "channel": (getattr(t, "channel_name", "") or "") if t else "",
        "video_type": (getattr(t, "video_type", "") or "") if t else "",
        "source_video": c.link or "",
        "submitted_by_name": getattr(c, "submitted_by_name", "") or "",
        "submitted_by_role": getattr(c, "submitted_by_role", "") or "",
        "submitted_at": pc._dt(getattr(c, "submitted_at", None)),   # stored UTC -> IST
        "on_time": getattr(c, "on_time", None),
        "review_status": getattr(c, "review_status", "") or "",
        "review_note": getattr(c, "review_note", "") or "",
        "reject_count": getattr(c, "reject_count", 0) or 0,
        "editor_id": getattr(c, "editor_id", None),
        "editor": nm.get(getattr(c, "editor_id", None), ""),
        "editor_name": nm.get(getattr(c, "editor_id", None), ""),
        "collab_editor_ids": pc.collab_editor_ids(c),
        "collab_editor_names": [pc._name_for_staff(db, _ci) for _ci in pc.collab_editor_ids(c)],
        "editor_deadline": _dt(getattr(c, "editor_deadline", None)),
        "editor_deadline_iso": (c.editor_deadline.strftime("%Y-%m-%dT%H:%M:%S") if getattr(c, "editor_deadline", None) else ""),
        "editor_assigned_at": pc._dt(getattr(c, "editor_assigned_at", None) or getattr(c, "assigned_at", None)),   # UTC -> IST
        # editor ki deadline-extension request (pending ho to PM ko approve/reject dikhega)
        "deadline_req_status": getattr(c, "deadline_req_status", "") or "",
        "deadline_req": _dt(getattr(c, "deadline_req", None)),
        "deadline_req_reason": getattr(c, "deadline_req_reason", "") or "",
        "editor_instructions": getattr(c, "editor_instructions", "") or "",
        "editor_reference": getattr(c, "editor_reference", "") or "",
        "editing_progress": getattr(c, "editing_progress", 0) or 0,
        "edited_link": getattr(c, "edited_link", "") or "",
        "edited_direct": bool(getattr(c, "edited_direct", False)),
        "qc_status": getattr(c, "qc_status", "") or "",
        "qc_note": getattr(c, "qc_note", "") or "",
        "teacher_review_status": getattr(c, "edit_review_status", "") or "",
        "teacher_review_note": getattr(c, "edit_review_note", "") or "",
        "revision_count": getattr(c, "revision_count", 0) or getattr(c, "qc_revision", 0) or 0,
        "graphics_id": getattr(c, "graphics_id", None),
        "graphics": nm.get(getattr(c, "graphics_id", None), ""),
        "graphics_state": getattr(c, "gfx_state", "") or "",
        "graphics_deadline": _dt(getattr(c, "graphics_deadline", None) or getattr(c, "deadline", None)),
        "graphics_assigned_at": pc._dt(getattr(c, "graphics_assigned_at", None) or getattr(c, "assigned_at", None)),   # UTC -> IST
        "thumbnail": getattr(c, "thumbnail_link", "") or "",
        "thumb_refs": _chap_json_list(getattr(c, "thumb_refs", "")),
        "thumb_candidates": _chap_json_list(getattr(c, "thumb_candidates", "")),
        "thumb_candidate_history": _chap_json_list(getattr(c, "thumb_candidate_history", "")),
        # monotonic submission version (how many sets the designer has submitted) — the PM's review
        # modal passes it back on approve; a mismatch means the designer resubmitted meanwhile.
        "thumb_submission_version": len(_chap_json_list(getattr(c, "thumb_candidate_history", ""))) + 1,
        "thumb_change_note": getattr(c, "thumb_change_note", "") or "",
        "thumb_revision": int(getattr(c, "thumb_revision", 0) or 0),
        "thumb_instructions": getattr(c, "thumb_instructions", "") or "",
        "thumb_quality": getattr(c, "thumb_quality", None),
        "thumb_direct": bool(getattr(c, "thumb_direct", False)),
        "priority": getattr(c, "priority", "") or "normal",
        "upload_date": _dt(getattr(c, "upload_date", None)),
        "upload_remarks": getattr(c, "upload_remarks", "") or "",
        "youtube_url": getattr(c, "youtube_url", "") or "",
        "published_at": _dt(getattr(c, "published_at", None)),
        "reconciled": bool(getattr(c, "reconciled", False)),
        "deadline": _dt(getattr(c, "deadline", None)),
        "deadline_iso": (c.deadline.strftime("%Y-%m-%dT%H:%M:%S") if getattr(c, "deadline", None) else ""),
        "ratings": {"pm_editor": getattr(c, "quality_rating", None),
                    "teacher_edit": getattr(c, "edit_review_rating", None),
                    "pm_thumbnail": getattr(c, "thumb_quality", None),
                    "pm_editor_note": getattr(c, "quality_note", "") or "",
                    "pm_editor_dims": pc._dims_out(getattr(c, "quality_dims", "")),
                    "teacher_edit_note": getattr(c, "edit_review_note", "") or "",
                    "pm_thumbnail_note": getattr(c, "thumb_quality_note", "") or "",
                    "pm_thumbnail_dims": pc._dims_out(getattr(c, "thumb_quality_dims", ""))},
        "allowed_actions": chapter_allowed_actions(c, role),
        "recording_feedback": pc.recording_feedback_enrich_editor(db, pc.recording_feedback_out(db, _rfb_row)),
        "recording_feedback_summary": pc.recording_feedback_summary(db, _rfb_row),
        "creative_brief": pc.creative_brief_out(db, _cb_row),
        "creative_brief_summary": pc.creative_brief_summary(db, _cb_row),
        "updated_at": _dt(getattr(c, "changed_at", None)),
    }


@router.get("/chapters/{cid}/work-item")
def pm_chapter_work_item(cid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Full normalised work-item for one chapter (fetch-by-id) — powers the chapter drawer and
    deep-links (Project -> Chapter) from notifications / upload schedule / live progress."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    c = _chap(db, cid)
    return chapter_work_item(db, c, role=_actor_role(me))


@router.post("/chapter-submit-link")
def prod_chapter_submit_link(payload: dict = Body(...), db: Session = Depends(get_db),
                             me=Depends(get_pm_or_admin)):
    """PM/Admin submits (or updates) a chapter's source video link ON BEHALF of the teacher.
    Records the real audit identity — never pretends the teacher submitted it."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    c = _chap(db, payload.get("chapter_id"))
    link = (payload.get("link") or payload.get("url") or "").strip()
    if not link:
        raise HTTPException(400, "Video link is required")
    _pre = _vt._chapter_lifecycle(c)   # BEFORE mutating the link
    _was = bool((c.link or "").strip())
    c.link = link
    c.submitted_at = datetime.utcnow()
    c.submitted_by_role = _actor_role(me)
    c.submitted_by_name = _actor_name(me)
    if hasattr(c, "changed_at"):
        c.changed_at = _vt._now_ist()
    # on-time vs the chapter deadline (IST-local), if a deadline exists
    try:
        _dl = getattr(c, "deadline", None)
        if _dl:
            c.on_time = (_vt._now_ist() <= _dl)
    except Exception:
        pass
    # fresh submission -> PM review (keep it state-safe; only forward from pre-review states).
    # Don't pre-set review_status here: set_chapter_state derives the current state, flips it to
    # pm_review and logs the timeline event (pre-setting would make cur==target and skip the event).
    if _pre in ("awaiting_creator", "changes_required", "pm_review"):
        _vt.set_chapter_state(db, c, "pm_review", actor=me,
                              note=("Video link %s by %s · %s" % (
                                  "updated" if _was else "submitted",
                                  _actor_name(me),
                                  "Admin" if _actor_role(me) == "admin" else "Production Manager")),
                              force=True)
    else:
        _vt._chap_event(c, "link_updated",
                        "Video link updated by %s · %s" % (_actor_name(me),
                        "Admin" if _actor_role(me) == "admin" else "Production Manager"))
    # OPTIONAL per-chapter creative brief authored by the PM/Admin (attributed, not faked as teacher)
    try:
        _cbp = payload.get("creative_brief")
        if _cbp:
            _t = db.query(VideoTask).filter(VideoTask.id == c.task_id).first()
            pc.attach_creative_brief(db, "project_chapter", c.task_id, c.id, me, _actor_role(me), _cbp,
                                     task_for_timeline=_t, editor_started=pc.creative_editor_started_chapter(c),
                                     editor_staff_id=getattr(c, "editor_id", None),
                                     title=(c.title or (_t.title if _t else "") or ""))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "chapter_id": c.id, "lifecycle": c.lifecycle}


@router.post("/creative-brief")
def pm_save_creative_brief(payload: dict = Body(...), db: Session = Depends(get_db),
                           me=Depends(get_pm_or_admin)):
    """PM/Admin authors or updates the creative brief for a task OR chapter (clearly attributed).
    Versions after the editor has started and notifies the assigned editor."""
    role = "admin" if getattr(me, "role", "") == "admin" else "production_manager"
    cid = int(payload.get("chapter_id") or 0)
    tid = int(payload.get("task_id") or 0)
    if cid:
        if not _PROJECT_OK:
            raise HTTPException(400, "Not available on this server build.")
        c = _chap(db, cid)
        t = db.query(VideoTask).filter(VideoTask.id == c.task_id).first()
        row, changed = pc.attach_creative_brief(
            db, "project_chapter", c.task_id, c.id, me, role, payload, task_for_timeline=t,
            editor_started=pc.creative_editor_started_chapter(c), editor_staff_id=getattr(c, "editor_id", None),
            title=(c.title or (t.title if t else "") or ""))
    else:
        t = _task(db, tid)
        row, changed = pc.attach_creative_brief(
            db, "task", t.id, None, me, role, payload, task_for_timeline=t,
            editor_started=pc.creative_editor_started_task(t), editor_staff_id=getattr(t, "editor_id", None),
            title=(t.title or ""))
    db.commit()
    return {"ok": True, "changed": bool(changed), "brief": pc.creative_brief_out(db, row)}


@router.post("/chapter-reshoot")
def prod_chapter_reshoot(payload: dict = Body(...), db: Session = Depends(get_db),
                         me=Depends(get_pm_or_admin)):
    """Reject / reshoot the SOURCE video (parity with reshoot-creator). Optional new deadline +
    reason; increments reject_count; sends the chapter back for a fresh recording."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    c = _chap(db, payload.get("chapter_id"))
    if _vt._chapter_lifecycle(c) != "pm_review":
        raise HTTPException(400, "This video is not in PM review")
    reason = (payload.get("reason") or payload.get("note") or "").strip()
    _dl = (payload.get("deadline") or payload.get("new_deadline") or "").strip()
    if _dl:
        try:
            c.deadline = datetime.fromisoformat(_dl.replace("Z", ""))
        except Exception:
            pass
    c.reject_count = int(getattr(c, "reject_count", 0) or 0) + 1
    if bool(payload.get("no_resubmit")):
        c.no_resubmit = True
    # reshoot: clear the old link so the teacher re-records; send to changes_required
    c.link = ""
    c.review_status = "changes"
    _vt.set_chapter_state(db, c, "changes_required", actor=me,
                          note=("Reshoot requested" + ((" — " + reason) if reason else "")), force=True)
    db.commit()
    return {"ok": True, "chapter_id": c.id, "lifecycle": c.lifecycle, "reject_count": c.reject_count}


@router.post("/chapter-thumbnail-review")
def prod_chapter_thumbnail_review(payload: dict = Body(...), db: Session = Depends(get_db),
                                  me=Depends(get_pm_or_admin)):
    """PM reviews the designer's submitted thumbnail candidates: select ONE as final + a
    mandatory 1-5 rating (approve), OR request changes, OR reject. Mirrors thumbnail-approve."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    c = _chap(db, payload.get("chapter_id"))
    _chap_lock(db, c)   # serialise against a concurrent designer (re)submission on the same row
    action = (payload.get("action") or "approve").strip()
    note = (payload.get("note") or "").strip()
    cands = _chap_json_list(getattr(c, "thumb_candidates", ""))
    gid_uid = None
    if getattr(c, "graphics_id", None):
        sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == c.graphics_id).first()
        gid_uid = sp.user_id if sp else None
    if action == "approve":
        # RACE GUARD: only a set that is currently 'submitted' can be approved. If the designer
        # resubmitted (or it was already finalised / sent back) the PM's view is stale -> reject.
        if (getattr(c, "gfx_state", "") or "") != "submitted":
            raise HTTPException(409, "This thumbnail is no longer awaiting review (it may have been resubmitted or already finalised). Please reload the chapter.")
        # SUBMISSION-VERSION CHECK: the PM's modal captured a version; if the designer submitted a
        # newer set since, versions differ -> reject so the PM reviews the latest (even if a URL
        # happens to repeat). Optional/back-compatible: skipped when the client doesn't send it.
        _ev = payload.get("expected_version")
        if _ev not in (None, "", 0):
            _curv = len(_chap_json_list(getattr(c, "thumb_candidate_history", ""))) + 1
            try:
                _ev = int(_ev)
            except Exception:
                _ev = -1
            if _ev != _curv:
                raise HTTPException(409, "The designer submitted a newer set while you were reviewing. Reload and review the latest submission before approving.")
        final = (payload.get("selected_thumbnail") or payload.get("final") or "").strip()
        if not final and cands:
            final = cands[0]
        if not final:
            raise HTTPException(400, "Select a thumbnail to approve")
        # the chosen option must belong to the CURRENT submitted set (not a stale/removed one)
        if cands and final not in cands:
            raise HTTPException(409, "That option is no longer among the submitted thumbnails (the set changed). Please reload and pick again.")
        try:
            rating = int(payload.get("quality_rating") or payload.get("rating") or 0)
        except Exception:
            rating = 0
        if not (1 <= rating <= 5):
            raise HTTPException(400, "A 1-5 quality rating is required to approve a thumbnail")
        _tn = (payload.get("quality_note") or payload.get("note") or "").strip()
        if not _tn:
            raise HTTPException(400, "Please write a short remark explaining this rating (the designer will see it).")
        c.thumbnail_link = final
        c.thumb_quality = rating
        c.thumb_quality_note = _tn[:400]
        # per-dimension sub-ratings for the thumbnail
        try:
            _tsrc = payload.get("dimensions") or payload.get("dims") or payload.get("quality_dims") or {}
            _td = {}
            if isinstance(_tsrc, dict):
                for _k in ("concept", "design", "text", "colors", "brief"):
                    try:
                        _v = int(_tsrc.get(_k) or 0)
                        if 1 <= _v <= 5:
                            _td[_k] = _v
                    except Exception:
                        pass
            c.thumb_quality_dims = json.dumps(_td) if _td else ""
        except Exception:
            pass
        c.thumb_approved_at = datetime.utcnow()
        c.gfx_state = "done"
        c.thumb_change_note = ""   # obligation satisfied — clear any pending change note
        _vt._chap_event(c, "thumbnail_approved",
                        "Thumbnail selected as final & approved (%d★)" % rating, actor=me)
        if gid_uid:
            pc.notify(db, gid_uid, "Thumbnail Approved",
                      f'Your thumbnail for "{c.title}" was approved ({rating}★).', "video_task", link=str(c.task_id))
        # thumbnail now final -> if the edit was already QC-approved, the gate promotes to ready
        new_lc = _recompute_chapter_publish(db, c, me, note="Final thumbnail approved")
        db.commit()
        return {"ok": True, "chapter_id": c.id, "thumbnail": c.thumbnail_link,
                "thumb_quality": rating, "lifecycle": new_lc}
    if action == "changes":
        if not note:
            raise HTTPException(400, "Please add a short note about the thumbnail changes")
        c.thumb_revision = int(getattr(c, "thumb_revision", 0) or 0) + 1
        c.gfx_state = "changes"            # CANONICAL: distinct from a fresh 'assigned' (history preserved)
        c.thumb_change_note = note[:600]   # designer sees the exact requested change immediately
        _vt._chap_event(c, "thumbnail_changes", "Thumbnail changes requested: " + note[:200], actor=me)
        if gid_uid:
            pc.notify(db, gid_uid, "Thumbnail Changes Requested",
                      f'"{c.title}": {note[:140]}', "video_task", link=str(c.task_id))
        db.commit()
        return {"ok": True, "chapter_id": c.id, "thumb_revision": c.thumb_revision, "gfx_state": c.gfx_state}
    if action == "reject":
        c.gfx_state = "changes"
        if note:
            c.thumb_change_note = ("Rejected — " + note)[:600]
        _vt._chap_event(c, "thumbnail_rejected", "Thumbnail rejected" + ((" — " + note) if note else ""), actor=me)
        if gid_uid:
            pc.notify(db, gid_uid, "Thumbnail Rejected", (note or "Please redo the thumbnail.")[:160],
                      "video_task", link=str(c.task_id))
        db.commit()
        return {"ok": True, "chapter_id": c.id, "gfx_state": c.gfx_state}
    raise HTTPException(400, "Unknown action")


@router.post("/chapter-thumbnail-upload")
def prod_chapter_thumbnail_upload(payload: dict = Body(...), db: Session = Depends(get_db),
                                  me=Depends(get_pm_or_admin)):
    """PM uploads a thumbnail DIRECTLY (already made) -> becomes the final approved thumbnail
    with no graphics review loop. Mirrors the normal task's pm_set_thumbnail."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    c = _chap(db, payload.get("chapter_id"))
    img = (payload.get("thumbnail") or payload.get("image") or payload.get("url") or "").strip()
    urls = _chap_norm_images([img]) if img else []
    if not urls:
        raise HTTPException(400, "A thumbnail image or URL is required")
    c.thumbnail_link = urls[0]
    c.thumb_direct = True
    c.thumb_approved_at = datetime.utcnow()
    c.gfx_state = "done"
    c.thumb_change_note = ""
    _vt._chap_event(c, "thumbnail_uploaded", "Thumbnail uploaded directly", actor=me)
    new_lc = _recompute_chapter_publish(db, c, me, note="Thumbnail uploaded directly")
    db.commit()
    return {"ok": True, "chapter_id": c.id, "thumbnail": c.thumbnail_link, "lifecycle": new_lc}


@router.post("/chapter-credit-thumbnail")
def prod_chapter_credit_thumbnail(payload: dict = Body(...), db: Session = Depends(get_db),
                                  me=Depends(get_pm_or_admin)):
    """Credit a designer for a pre-made (off-portal) thumbnail: set final thumbnail + designer +
    1-5 rating, no assignment/submission/review loop. Mirrors credit-thumbnail. Counts once."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    c = _chap(db, payload.get("chapter_id"))
    gid = _valid_staff(db, payload.get("graphics_id"), "graphics")
    if not gid:
        raise HTTPException(400, "Select the graphics designer to credit")
    img = (payload.get("thumbnail") or payload.get("image") or payload.get("url") or "").strip()
    urls = _chap_norm_images([img]) if img else []
    if not urls:
        raise HTTPException(400, "A thumbnail image or URL is required")
    try:
        rating = int(payload.get("quality_rating") or payload.get("rating") or 0)
    except Exception:
        rating = 0
    c.graphics_id = gid
    c.thumbnail_link = urls[0]
    c.thumb_direct = True
    c.thumb_credited_by = _actor_name(me)
    c.thumb_approved_at = datetime.utcnow()
    c.gfx_state = "done"
    if 1 <= rating <= 5:
        c.thumb_quality = rating
    if "quality_note" in payload:
        c.thumb_quality_note = (payload.get("quality_note") or "")[:400]
    c.thumb_change_note = ""
    nm = _staff_name_map(db, [gid]).get(gid, "")
    _vt._chap_event(c, "thumbnail_credited",
                    "Existing thumbnail credited to %s%s" % (nm,
                    (" (%d★)" % rating) if 1 <= rating <= 5 else ""), actor=me)
    new_lc = _recompute_chapter_publish(db, c, me, note="Existing thumbnail credited")
    db.commit()
    return {"ok": True, "chapter_id": c.id, "graphics_id": gid, "thumbnail": c.thumbnail_link, "lifecycle": new_lc}


@router.post("/chapter-credit-edit")
def prod_chapter_credit_edit(payload: dict = Body(...), db: Session = Depends(get_db),
                             me=Depends(get_pm_or_admin)):
    """Credit an editor for an already-made (off-portal) edit: set editor + edited link + PM
    rating, skipping Assign->Start->Progress->Submit->QC. Chapter moves to Ready for YouTube."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    c = _chap(db, payload.get("chapter_id"))
    eid = _valid_staff(db, payload.get("editor_id"), "editor")
    if not eid:
        raise HTTPException(400, "Select the editor to credit")
    link = (payload.get("edited_link") or payload.get("link") or "").strip()
    if not link:
        raise HTTPException(400, "The edited video link is required")
    try:
        rating = int(payload.get("quality_rating") or payload.get("rating") or 0)
    except Exception:
        rating = 0
    c.editor_id = eid
    c.editor_inherited = False
    c.edited_link = link
    c.edited_direct = True
    c.editor_credited_by = _actor_name(me)
    c.edit_state = "edited"
    _done = (payload.get("completion_date") or payload.get("edited_at") or "").strip()
    if _done:
        try:
            c.edited_at = datetime.fromisoformat(_done.replace("Z", ""))
        except Exception:
            c.edited_at = datetime.utcnow()
    elif not getattr(c, "edited_at", None):
        c.edited_at = datetime.utcnow()
    if 1 <= rating <= 5:
        c.quality_rating = rating
    if "quality_note" in payload:
        c.quality_note = (payload.get("quality_note") or "")[:400]
    nm = _staff_name_map(db, [eid]).get(eid, "")
    # PM-credited edit is QC-satisfied by definition. BUT the central gate still decides
    # ready_for_youtube: if a thumbnail is required and not final yet, the chapter is HELD
    # ('Waiting for Thumbnail') instead of jumping to the YouTuber.
    c.qc_status = "approved"
    _vt._chap_event(c, "edit_credited",
                    "Existing edit credited to %s by %s%s" % (
                        nm, _actor_name(me), (" (%d★)" % rating) if 1 <= rating <= 5 else ""),
                    actor=me)
    new_lc = _recompute_chapter_publish(db, c, me, note="Existing edit credited")
    db.commit()
    return {"ok": True, "chapter_id": c.id, "editor_id": eid, "lifecycle": new_lc,
            "publish_blocked": _chapter_publish_blocked(c)}


@router.post("/chapter-link-youtube")
def prod_chapter_link_youtube(payload: dict = Body(...), db: Session = Depends(get_db),
                              me=Depends(get_pm_or_admin)):
    """Administrative reconciliation: attach an ALREADY-LIVE YouTube URL to a chapter that
    skipped the pipeline. Validates the URL, optionally credits editor/graphics, marks the
    chapter reconciled+completed. Never invents missing historical timestamps."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    from video_tasks import _yt_extract_id
    c = _chap(db, payload.get("chapter_id"))
    url = (payload.get("youtube_url") or "").strip()
    vid = _yt_extract_id(url)
    if not vid:
        raise HTTPException(400, "Could not read a valid YouTube video id from that URL")
    c.youtube_url = url
    c.yt_video_id = vid
    c.reconciled = True
    c.reconciled_by = _actor_name(me)
    # optional credit (counts once via the credited staff id)
    eid = _valid_staff(db, payload.get("editor_id"), "editor")
    gid = _valid_staff(db, payload.get("graphics_id"), "graphics")
    if eid:
        c.editor_id = eid; c.editor_inherited = False
        try:
            er = int(payload.get("editor_rating") or 0)
            if 1 <= er <= 5:
                c.quality_rating = er
        except Exception:
            pass
    if gid:
        c.graphics_id = gid
        try:
            gr = int(payload.get("graphics_rating") or 0)
            if 1 <= gr <= 5:
                c.thumb_quality = gr
        except Exception:
            pass
    _vt.set_chapter_state(db, c, "completed", actor=me,
                          note="Existing YouTube video linked by %s (reconciliation)" % _actor_name(me),
                          force=True)
    db.commit()
    return {"ok": True, "chapter_id": c.id, "youtube_url": url, "lifecycle": c.lifecycle, "reconciled": True}


@router.post("/chapter-rate")
def prod_chapter_rate(payload: dict = Body(...), db: Session = Depends(get_db),
                      me=Depends(get_pm_or_admin)):
    """PM editor QUALITY rating for a chapter (SEPARATE from the teacher's edit rating).
    1-5 + optional note + optional per-dimension quality_dims. rating=0 clears it."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    c = _chap(db, payload.get("chapter_id"))
    try:
        rating = int(payload.get("quality_rating") or payload.get("rating") or 0)
    except Exception:
        rating = 0
    if rating and not (1 <= rating <= 5):
        raise HTTPException(400, "Rating must be 1-5")
    _note = (payload.get("quality_note") or payload.get("note") or "").strip()
    if rating and not _note:
        raise HTTPException(400, "Please write a short remark explaining this rating (the editor will see it).")
    c.quality_rating = (rating or None)
    if rating:
        c.quality_note = _note[:400]
    elif "quality_note" in payload:
        c.quality_note = _note[:400]
    dims = payload.get("quality_dims") or payload.get("dimensions") or payload.get("dims")
    if isinstance(dims, dict):
        _d = {}
        for k, v in dims.items():
            try:
                v = int(v)
                if 1 <= v <= 5:
                    _d[str(k)] = v
            except Exception:
                pass
        c.quality_dims = json.dumps(_d) if _d else ""
    if rating:
        _vt._chap_event(c, "editor_rated", "PM rated the edit %d★ — %s" % (rating, _note[:120]), actor=me)
    db.commit()
    return {"ok": True, "chapter_id": c.id, "quality_rating": c.quality_rating}


# ============================================================================
# PROJECT LIVE PROGRESS — one efficient endpoint powering the command center.
# ============================================================================
# Weighted production progress per chapter (centralised; thumbnail weight is
# redistributed when a thumbnail isn't part of this chapter's pipeline).
_PROGRESS_WEIGHTS = {"submitted": 15, "approved": 15, "thumbnail": 15,
                     "editing": 25, "qc": 15, "published": 15}
# pipeline bucket a chapter's main lifecycle falls into
_PIPE_OF = {
    "awaiting_creator": "recording", "changes_required": "recording",
    "pm_review": "pm_review", "approved": "approved",
    "editor_assigned": "editing", "editing": "editing", "editing_paused": "editing",
    "qc_pending": "qc", "qc_changes": "qc",
    "ready_for_youtube": "ready", "uploaded": "published", "completed": "published",
}
_PIPE_ORDER = ["recording", "pm_review", "approved", "editing", "qc", "ready", "published"]


def _chap_thumb_required(c):
    """A chapter's pipeline includes a thumbnail when any graphics involvement exists
    (assigned designer, references, instructions, or a thumbnail already present)."""
    return bool(getattr(c, "graphics_id", None) or _chap_thumb_final(c)
                or (getattr(c, "thumb_refs", "") or "").strip()
                or (getattr(c, "thumb_instructions", "") or "").strip()
                or (getattr(c, "thumb_candidates", "") or "").strip())


def _chapter_production_progress(c):
    """TOTAL production progress 0-100 (not just published/total, not editing_progress alone).
    Weighted milestones; thumbnail weight redistributed if thumbnail isn't in this pipeline."""
    import video_tasks as _vt
    lc = _vt._chapter_lifecycle(c)
    rank = {s: i for i, s in enumerate(_vt.CHAPTER_STATES)}
    r = rank.get(lc, 0)
    thumb_req = _chap_thumb_required(c)
    w = dict(_PROGRESS_WEIGHTS)
    if not thumb_req:
        # redistribute the thumbnail weight across the other five milestones
        share = w.pop("thumbnail") / 5.0
        for k in list(w.keys()):
            w[k] += share
    done = {
        "submitted": bool((getattr(c, "link", "") or "").strip()) or r >= rank["pm_review"],
        "approved": r >= rank["approved"],
        "thumbnail": _chap_thumb_final(c),
        "editing": bool((getattr(c, "edited_link", "") or "").strip()) or r >= rank["ready_for_youtube"],
        "qc": r >= rank["ready_for_youtube"],
        "published": lc in ("uploaded", "completed"),
    }
    total = 0.0
    for k, wt in w.items():
        if done.get(k):
            total += wt
    return int(round(min(100.0, total)))


def _chap_stage_deadline(c):
    """The deadline in force for a chapter's current stage (editor_deadline while editing,
    upload_date while ready, else the chapter deadline). Mirrors the task stage-deadline idea."""
    import video_tasks as _vt
    lc = _vt._chapter_lifecycle(c)
    if lc in ("editor_assigned", "editing", "editing_paused", "qc_changes"):
        return getattr(c, "editor_deadline", None) or getattr(c, "deadline", None)
    if lc in ("ready_for_youtube",):
        return getattr(c, "upload_date", None) or getattr(c, "deadline", None)
    if lc in ("uploaded", "completed"):
        return None
    return getattr(c, "deadline", None)


def _chapter_health(c, now_ist):
    """Operational status derived from lifecycle + deadline (never stored)."""
    import video_tasks as _vt
    lc = _vt._chapter_lifecycle(c)
    if lc in ("uploaded", "completed"):
        return "published"
    dl = _chap_stage_deadline(c)
    if dl:
        try:
            if dl < now_ist:
                return "overdue"
            if dl.date() == now_ist.date():
                return "due_today"
            if dl <= now_ist + timedelta(hours=24):
                return "due_soon"
        except Exception:
            pass
    base = {"awaiting_creator": "waiting_teacher", "changes_required": "waiting_teacher",
            "pm_review": "waiting_pm_review", "approved": "waiting_editor",
            "editor_assigned": "waiting_editor", "editing": "editing", "editing_paused": "editing",
            "qc_pending": "waiting_qc", "qc_changes": "editing", "ready_for_youtube": "waiting_upload"}
    return base.get(lc, "on_track")


@router.get("/projects/{project_id}/live-progress")
def pm_project_live_progress(project_id: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """ONE request -> everything the Live Progress command center needs: project summary,
    weighted overall progress, pipeline counts, attention + bottleneck, team load, and every
    chapter row (with its own progress, health and allowed_actions). No N+1."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    import video_tasks as _vt
    t = db.query(VideoTask).filter(VideoTask.id == int(project_id)).first()
    if not t or (getattr(t, "kind", "") or "") not in ("one_shot", "rapid_revision", "project"):
        raise HTTPException(404, "Project not found")
    chs = (db.query(_PVChapter).filter(_PVChapter.task_id == t.id)
           .order_by(_PVChapter.sort.asc(), _PVChapter.id.asc()).all())
    # bulk-load staff names (no N+1)
    sids = set()
    for c in chs:
        if getattr(c, "editor_id", None):
            sids.add(c.editor_id)
        if getattr(c, "graphics_id", None):
            sids.add(c.graphics_id)
    nm = _staff_name_map(db, list(sids))
    now_ist = _vt._now_ist()
    role = _actor_role(me)
    # project teacher — ONE lookup, reused on every row (no N+1); all chapters share the project
    teacher_name = ""
    teacher_id = getattr(t, "teacher_id", None)
    try:
        teacher_name = pc.creator_info(db, t)[0] if hasattr(pc, "creator_info") else ""
    except Exception:
        teacher_name = ""
    pipeline = {k: 0 for k in _PIPE_ORDER}
    attention = {"overdue": 0, "waiting_pm_review": 0, "waiting_qc": 0, "upload_due_today": 0,
                 "upload_overdue": 0, "waiting_graphics": 0, "graphics_in_progress": 0,
                 "graphics_changes": 0, "graphics_overdue": 0, "editor_overdue": 0,
                 "waiting_editor": 0, "waiting_teacher": 0}
    team_ed, team_gf = {}, {}
    rows = []
    prog_sum = 0
    completed = 0
    overdue = 0
    comp_week = 0
    comp_30 = 0
    # stage-ages for a smarter bottleneck (count + overdue + how stale)
    _stage_overdue = {k: 0 for k in _PIPE_ORDER}
    week_ago = now_ist - timedelta(days=7)
    mon_ago = now_ist - timedelta(days=30)
    today = now_ist.date()
    for c in chs:
        lc = _vt._chapter_lifecycle(c)
        prog = _chapter_production_progress(c)
        health = _chapter_health(c, now_ist)
        blocked = _chapter_publish_blocked(c)
        prog_sum += prog
        _pipe = _PIPE_OF.get(lc, "recording")
        pipeline[_pipe] = pipeline.get(_pipe, 0) + 1
        if lc in ("uploaded", "completed"):
            completed += 1
            _pub = getattr(c, "published_at", None) or getattr(c, "uploaded_at", None)
            if _pub and _pub >= week_ago:
                comp_week += 1
            if _pub and _pub >= mon_ago:
                comp_30 += 1
        if health == "overdue":
            overdue += 1; attention["overdue"] += 1; _stage_overdue[_pipe] = _stage_overdue.get(_pipe, 0) + 1
        if lc == "pm_review":
            attention["waiting_pm_review"] += 1
        if lc == "qc_pending" and not blocked:
            attention["waiting_qc"] += 1
        if lc in ("awaiting_creator", "changes_required"):
            attention["waiting_teacher"] += 1
        if lc == "approved":
            attention["waiting_editor"] += 1
        # EDITOR stage overdue (editor_deadline specific)
        if lc in ("editor_assigned", "editing", "editing_paused", "qc_changes"):
            _edl = getattr(c, "editor_deadline", None) or getattr(c, "deadline", None)
            if _edl and _edl < now_ist:
                attention["editor_overdue"] += 1
        # ---- GRAPHICS is a PARALLEL track (not the same linear stage as editing) ----
        _gfx = (getattr(c, "gfx_state", "") or "")
        if not _chap_thumb_final(c) and _chap_thumb_required(c):
            if _gfx == "submitted":
                attention["waiting_graphics"] += 1          # Thumbnail Review
            elif _gfx == "in_progress":
                attention["graphics_in_progress"] += 1
            elif _gfx == "changes":
                attention["graphics_changes"] += 1
            # graphics overdue uses the SEPARATE graphics_deadline
            _gdl = getattr(c, "graphics_deadline", None) or getattr(c, "deadline", None)
            if _gdl and _gdl < now_ist and _gfx in ("assigned", "in_progress", "changes", "submitted"):
                attention["graphics_overdue"] += 1
        # UPLOAD due today / overdue — compare the scheduled upload date to TODAY in IST.
        # Per-row flags drive the frontend filter so the clicked list == the displayed count.
        _row_due_today = False
        _row_up_overdue = False
        if lc == "ready_for_youtube":
            _ud = getattr(c, "upload_date", None)
            if _ud:
                if _ud.date() == today:
                    attention["upload_due_today"] += 1; _row_due_today = True
                elif _ud.date() < today:
                    attention["upload_overdue"] += 1; _row_up_overdue = True
        # team load (active, not published)
        if getattr(c, "editor_id", None) and lc not in ("uploaded", "completed"):
            team_ed[c.editor_id] = team_ed.get(c.editor_id, 0) + 1
        if getattr(c, "graphics_id", None) and _gfx not in ("done",):
            team_gf[c.graphics_id] = team_gf.get(c.graphics_id, 0) + 1
        rows.append({
            "id": c.id, "title": c.title or "", "sort": getattr(c, "sort", 0) or 0,
            "lifecycle": lc, "lifecycle_label": ("Waiting for Thumbnail" if blocked else _vt.CHAPTER_STATE_LABELS.get(lc, lc)),
            "publish_blocked": blocked,
            "production_progress": prog, "health": health,
            "teacher": teacher_name, "teacher_id": teacher_id,
            "editor": nm.get(getattr(c, "editor_id", None), ""),
            "graphics": nm.get(getattr(c, "graphics_id", None), ""),
            "graphics_state": _gfx,
            "thumbnail": getattr(c, "thumbnail_link", "") or "",
            "deadline": (_chap_stage_deadline(c).strftime("%d %b %Y, %I:%M %p") if _chap_stage_deadline(c) else ""),
            "graphics_deadline": ((getattr(c, "graphics_deadline", None) or getattr(c, "deadline", None)).strftime("%d %b %Y, %I:%M %p") if (getattr(c, "graphics_deadline", None) or getattr(c, "deadline", None)) else ""),
            "upload_date": (c.upload_date.strftime("%d %b %Y, %I:%M %p") if getattr(c, "upload_date", None) else ""),
            "upload_due_today": _row_due_today, "upload_overdue": _row_up_overdue,
            "youtube_url": getattr(c, "youtube_url", "") or "",
            "priority": getattr(c, "priority", "") or "normal",
            "allowed_actions": chapter_allowed_actions(c, role),
        })
    total_ch = len(chs)
    overall = int(round(prog_sum / total_ch)) if total_ch else 0
    # bottleneck = the most URGENT waiting bucket (count + overdue weight), not just the biggest.
    # score = pending count + 3x overdue items in that stage -> deterministic & explainable.
    _bn_pool = {k: pipeline.get(k, 0) for k in ("recording", "pm_review", "approved", "editing", "qc", "ready")}
    _bn_score = {k: _bn_pool.get(k, 0) + 3 * _stage_overdue.get(k, 0) for k in _bn_pool}
    bn_stage = max(_bn_score, key=lambda k: (_bn_score[k], _bn_pool[k])) if any(_bn_score.values()) else ""
    bottleneck = ({"stage": bn_stage, "count": _bn_pool.get(bn_stage, 0),
                   "overdue": _stage_overdue.get(bn_stage, 0)}
                  if bn_stage and _bn_score[bn_stage] else {"stage": "", "count": 0, "overdue": 0})
    # project health (aggregate)
    if total_ch == 0:
        phealth = "not_started"
    elif completed == total_ch:
        phealth = "completed"
    elif overdue > 0:
        phealth = "at_risk"
    elif pipeline.get("ready", 0) + pipeline.get("published", 0) >= max(1, total_ch // 2):
        phealth = "publishing"
    elif completed == 0 and (pipeline.get("recording", 0) == total_ch):
        phealth = "not_started"
    else:
        phealth = "in_production"
    # analytics (deterministic; no fake predictions). Velocity uses RECENT publishing events
    # (last 7 / 30 days) rather than completed-over-project-age, which goes stale.
    remaining = total_ch - completed
    recent_weekly = round(comp_30 / (30.0 / 7.0), 1) if comp_30 else (float(comp_week) if comp_week else None)
    # only predict when there is genuine recent throughput
    _rate_per_day = (comp_30 / 30.0) if comp_30 >= 3 else ((comp_week / 7.0) if comp_week >= 2 else 0.0)
    est_completion = "Not enough data"
    if remaining == 0 and total_ch:
        est_completion = "Completed"
    elif _rate_per_day > 0 and remaining > 0:
        try:
            eta = now_ist + timedelta(days=int(round(remaining / _rate_per_day)))
            est_completion = eta.strftime("%d %b %Y")
        except Exception:
            est_completion = "Not enough data"
    avg_per_week = recent_weekly
    # deterministic summary line
    _parts = ["%s has %d chapter%s" % (t.title or t.subject or "This project", total_ch, "s" if total_ch != 1 else "")]
    if completed:
        _parts.append("%d published" % completed)
    if pipeline.get("editing"):
        _parts.append("%d in editing" % pipeline["editing"])
    if pipeline.get("qc"):
        _parts.append("%d waiting for QC" % pipeline["qc"])
    if overdue:
        _parts.append("%d overdue" % overdue)
    summary = ". ".join([_parts[0], ", ".join(_parts[1:])]).strip().rstrip(",") + "." if len(_parts) > 1 else (_parts[0] + ".")
    _lblmap = _staff_name_map(db, list(team_ed.keys()) + list(team_gf.keys()))
    return {
        "project": {"id": t.id, "title": t.title or t.subject or "Project", "subject": t.subject or "",
                    "kind": t.kind or "project", "total_chapters": total_ch, "overall_progress": overall,
                    "health": phealth, "completed": completed, "overdue": overdue},
        "pipeline": pipeline,
        "attention": attention,
        "bottleneck": bottleneck,
        "team_load": {"editors": [{"id": k, "name": _lblmap.get(k, "#%d" % k), "count": v} for k, v in sorted(team_ed.items(), key=lambda x: -x[1])],
                      "graphics": [{"id": k, "name": _lblmap.get(k, "#%d" % k), "count": v} for k, v in sorted(team_gf.items(), key=lambda x: -x[1])]},
        "analytics": {"published_this_week": comp_week, "completed_this_week": comp_week,
                      "published_last_7_days": comp_week, "published_last_30_days": comp_30,
                      "recent_weekly_velocity": recent_weekly,
                      "remaining": remaining, "avg_per_week": avg_per_week, "est_completion": est_completion},
        "summary": summary,
        "chapters": rows,
    }


# ============================================================ PROJECT VIDEO ASSIGNMENT (Phase 3)
# Two modes: (a) assign a single approved project-video to an editor (+ optional graphics),
# (b) assign a whole project to one editor with a deadline. Names show on the card; PM/admin
# get counts + a filter of which project's which chapter is in editing / edited.
def _staff_name_map(db, ids=None):
    from models import ProductionStaffProfile as _SP
    q = db.query(_SP)
    if ids:
        q = q.filter(_SP.id.in_([i for i in ids if i]))
    m = {}
    for s in q.all():
        m[s.id] = (s.user.name if s.user else "") or ("#%d" % s.id)
    return m


def _valid_staff(db, sid, role):
    from models import ProductionStaffProfile as _SP
    if not sid:
        return None
    try:
        s = db.query(_SP).filter(_SP.id == int(sid), _SP.staff_role == role).first()
    except Exception:
        return None
    return s.id if s else None


@router.post("/assign-project-video")
def pm_assign_project_video(payload: dict = Body(...), db: Session = Depends(get_db),
                            me=Depends(get_pm_or_admin)):
    """Assign ONE approved project video to an editor (and optionally a graphics designer)."""
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    row = db.query(_PVChapter).filter(_PVChapter.id == int(payload.get("chapter_id") or 0)).first()
    if not row:
        raise HTTPException(404, "Video not found")
    rs = (getattr(row, "review_status", "") or "").strip()
    approved = (rs == "approved") or (rs == "" and (row.link or "").strip())
    if not approved:
        raise HTTPException(400, "Approve this video first, then assign it for editing")
    eid = _valid_staff(db, payload.get("editor_id"), "editor")
    gid = _valid_staff(db, payload.get("graphics_id"), "graphics")
    if not eid and not gid:
        raise HTTPException(400, "Choose an editor and/or a graphics designer")
    t = db.query(VideoTask).filter(VideoTask.id == row.task_id).first()
    proj = (t.title or t.subject or "project") if t else "project"
    import video_tasks as _vt
    if eid:
        _was_ed = getattr(row, "editor_id", None)
        row.editor_id = eid
        row.editor_inherited = False   # EXPLICIT per-chapter pick — project-sync must never steal it
        if _was_ed != eid or not getattr(row, "editor_assigned_at", None):
            row.editor_assigned_at = datetime.utcnow()   # SEPARATE from graphics (turnaround/perf)
        # move to editor_assigned only if the chapter hasn't started editing yet
        if _vt._chapter_lifecycle(row) in ("approved", "editor_assigned"):
            _vt.set_chapter_state(db, row, "editor_assigned", actor=me,
                                  note="Editor assigned", force=True)
    # COLLAB editors (parity with single-video): additional editor ids who SHARE this edit. Primary
    # editor assign ke saath hi set/replace hota hai — "Single editor" chunne par list clear ho jaati
    # hai. Collab editors ko bhi assignment notification + unke portal me ye video dikhti hai.
    _collab_new = []
    if eid:
        import json as _jce
        for x in (payload.get("collab_editor_ids") or []):
            _cx = _valid_staff(db, x, "editor")
            if _cx and _cx != eid and _cx not in _collab_new:
                _collab_new.append(_cx)
        row.collab_editor_ids = _jce.dumps(_collab_new) if _collab_new else ""
    # rich editor-assignment fields (parity with the normal task's assign-editor)
    if eid:
        if "editor_instructions" in payload:
            row.editor_instructions = (payload.get("editor_instructions") or "")[:4000]
        if "editor_reference" in payload:
            row.editor_reference = (payload.get("editor_reference") or "")[:1000]
        _edl = (payload.get("editor_deadline") or "").strip()
        if _edl:
            try:
                row.editor_deadline = datetime.fromisoformat(_edl.replace("Z", ""))
            except Exception:
                pass
    _pri = (payload.get("priority") or "").strip().lower()
    if _pri in ("normal", "urgent"):
        row.priority = _pri
    if gid:
        _was_gf = getattr(row, "graphics_id", None)
        row.graphics_id = gid
        if _was_gf != gid or not getattr(row, "graphics_assigned_at", None):
            row.graphics_assigned_at = datetime.utcnow()   # SEPARATE timestamp from the editor's
        if (getattr(row, "gfx_state", "") or "") in ("", "assigned"):
            row.gfx_state = "assigned"
        if "thumb_instructions" in payload:
            row.thumb_instructions = (payload.get("thumb_instructions") or "")[:4000]
        # SEPARATE graphics deadline (independent of the editor deadline)
        _gdl = (payload.get("graphics_deadline") or "").strip()
        if _gdl:
            try:
                row.graphics_deadline = datetime.fromisoformat(_gdl.replace("Z", ""))
            except Exception:
                pass
    refs = payload.get("thumb_refs")
    if isinstance(refs, list):
        import json as _json
        # accept data-URLs too (store in R2) so PM can PASTE/upload multiple references
        row.thumb_refs = _json.dumps(_chap_norm_images(refs)[:10])
    # per-video deadline (editor/graphics ko is date tak submit karna hoga)
    _dl = (payload.get("deadline") or "").strip()
    if _dl:
        try:
            row.deadline = datetime.fromisoformat(_dl.replace("Z", ""))
        except Exception:
            pass
    row.assigned_at = datetime.utcnow()
    from models import ProductionStaffProfile as _SP
    try:
        if eid:
            ep = db.query(_SP).filter(_SP.id == eid).first()
            if ep and ep.user_id:
                # link=chap:<cid> -> editor ke notification click se SEEDHA us chapter ka detail
                # khule (pehle parent task_id tha isliye editor portal pe us video pe redirect nahi
                # hota tha — normal task ki tarah ab chapter bhi deep-link hota hai).
                pc.notify(db, ep.user_id, "Project video assigned for editing",
                          f'"{row.title}" from "{proj}" has been assigned to you for editing.',
                          "video_task", link=("chap:%d" % row.id))
                try:
                    if pc.get_active_creative_brief(db, chapter_id=row.id) is not None:
                        pc.notify(db, ep.user_id, "Creative Editing Brief available",
                                  f'Creative editing brief is available for "{row.title}" ({proj}).',
                                  "creative_brief", link=("%d:%d" % (row.task_id, row.id)))
                except Exception:
                    pass
            # COLLAB editors — notify each additional editor (same deep-link to the chapter).
            for _cx in _collab_new:
                cp = db.query(_SP).filter(_SP.id == _cx).first()
                if cp and cp.user_id:
                    pc.notify(db, cp.user_id, "Collab video assigned for editing",
                              f'"{row.title}" from "{proj}" has been assigned to you as a collab edit.',
                              "video_task", link=("chap:%d" % row.id))
        if gid:
            gp = db.query(_SP).filter(_SP.id == gid).first()
            if gp and gp.user_id:
                pc.notify(db, gp.user_id, "Project thumbnail assigned",
                          f'A thumbnail for "{row.title}" from "{proj}" has been assigned to you.',
                          "graphics_task", link=("chap:%d" % row.id))
    except Exception:
        pass
    # ---- URGENT PAUSE-REQUEST parity: PM ne editor ke ek active task ko pause + new deadline
    # chuna (chapter assign me bhi wahi premium flow). urgent_task = parent project task; display
    # title chapter ka. editor ko turant notify ho jaata hai.
    if eid and t:
        try:
            _apply_pause_request(db, t, eid, payload, me, urgent_title=(row.title or proj))
        except Exception:
            pass
    db.commit()
    _cids = pc.collab_editor_ids(row)
    nm = _staff_name_map(db, [row.editor_id, row.graphics_id] + _cids)
    return {"ok": True, "chapter_id": row.id,
            "editor_id": row.editor_id, "editor_name": nm.get(row.editor_id, ""),
            "collab_editor_ids": _cids,
            "collab_editor_names": [nm.get(_i, "") for _i in _cids],
            "graphics_id": row.graphics_id, "graphics_name": nm.get(row.graphics_id, ""),
            "edit_state": (getattr(row, "edit_state", "") or "")}


@router.post("/unassign-project-video")
def pm_unassign_project_video(payload: dict = Body(...), db: Session = Depends(get_db),
                              me=Depends(get_pm_or_admin)):
    if not _PROJECT_OK:
        raise HTTPException(400, "Not available on this server build.")
    row = db.query(_PVChapter).filter(_PVChapter.id == int(payload.get("chapter_id") or 0)).first()
    if not row:
        raise HTTPException(404, "Video not found")
    which = (payload.get("which") or "both").strip().lower()
    if which in ("editor", "both"):
        row.editor_id = None
        row.edit_state = ""
    if which in ("graphics", "both"):
        row.graphics_id = None
    if not row.editor_id and not row.graphics_id:
        row.assigned_at = None
    db.commit()
    return {"ok": True, "chapter_id": row.id}


@router.post("/assign-project")
def pm_assign_project(payload: dict = Body(...), db: Session = Depends(get_db),
                      me=Depends(get_pm_or_admin)):
    """Assign a WHOLE project to one editor (they will work each video in their Projects section)."""
    t = db.query(VideoTask).filter(VideoTask.id == int(payload.get("task_id") or 0)).first()
    if not t or (getattr(t, "kind", "") or "") not in ("one_shot", "rapid_revision", "project"):
        raise HTTPException(404, "Project not found")
    eid = _valid_staff(db, payload.get("editor_id"), "editor")
    if not eid:
        raise HTTPException(400, "Choose an editor")
    t.project_editor_id = eid
    dl = (payload.get("deadline") or "").strip()
    if dl:
        try:
            t.deadline = datetime.fromisoformat(dl.replace("Z", ""))
        except Exception:
            pass
    # CRITICAL FIX: whole-project assignment now actually makes the approved chapters
    # actionable for this editor (inherit editor_id + lifecycle editor_assigned), without
    # ever overwriting a chapter that was explicitly assigned to someone else.
    import video_tasks as _vt
    _applied = _vt._sync_project_editor(db, t)
    from models import ProductionStaffProfile as _SP
    try:
        ep = db.query(_SP).filter(_SP.id == eid).first()
        if ep and ep.user_id:
            pc.notify(db, ep.user_id, "Whole project assigned to you",
                      f'The project "{t.title or t.subject}" has been assigned to you. '
                      f'{_applied} ready video(s) are in your tasks now; new ones appear as they are approved.',
                      "video_task", link=str(t.id))
    except Exception:
        pass
    try:
        pc.log_event(db, t, me, t.lifecycle, note="Whole project assigned to an editor")
    except Exception:
        pass
    db.commit()
    nm = _staff_name_map(db, [eid])
    return {"ok": True, "task_id": t.id, "project_editor_id": eid,
            "editor_name": nm.get(eid, ""), "chapters_assigned": _applied}


@router.post("/unassign-project")
def pm_unassign_project(payload: dict = Body(...), db: Session = Depends(get_db),
                        me=Depends(get_pm_or_admin)):
    t = db.query(VideoTask).filter(VideoTask.id == int(payload.get("task_id") or 0)).first()
    if not t:
        raise HTTPException(404, "Project not found")
    t.project_editor_id = None
    db.commit()
    return {"ok": True, "task_id": t.id}


@router.get("/project-videos")
def pm_project_videos(state: str = "", project_id: int = 0,
                      db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Every assigned project video across projects — for the PM/admin 'in editing / edited'
    view with a filter (which project's which chapter is where)."""
    if not _PROJECT_OK:
        return {"videos": [], "summary": {"assigned": 0, "editing": 0, "edited": 0}}
    projq = db.query(VideoTask).filter(VideoTask.cancelled == False,
                                       VideoTask.kind.in_(["one_shot", "rapid_revision", "project"]))
    projs = {t.id: t for t in projq.all()}
    if not projs:
        return {"videos": [], "summary": {"assigned": 0, "editing": 0, "edited": 0}}
    rows = (db.query(_PVChapter)
            .filter(_PVChapter.task_id.in_(list(projs.keys())),
                    _PVChapter.editor_id.isnot(None)).all())
    nm = _staff_name_map(db)
    summary = {"assigned": 0, "editing": 0, "edited": 0}
    out = []
    for c in rows:
        st = (getattr(c, "edit_state", "") or "") or "assigned"
        bucket = "editing" if st == "editing" else ("edited" if st == "edited" else "assigned")
        summary[bucket] = summary.get(bucket, 0) + 1
        if state and bucket != state:
            continue
        if project_id and c.task_id != project_id:
            continue
        t = projs.get(c.task_id)
        out.append({
            "chapter_id": c.id, "chapter_title": c.title,
            "project_id": c.task_id, "project_title": (t.title or t.subject or "Project") if t else "Project",
            "kind": (t.kind if t else ""), "subject": (t.subject if t else ""),
            "editor_id": c.editor_id, "editor_name": nm.get(c.editor_id, ""),
            "graphics_id": c.graphics_id, "graphics_name": nm.get(c.graphics_id, ""),
            "edit_state": bucket, "link": (c.link or ""),
            "edited_link": (getattr(c, "edited_link", "") or ""),
        })
    return {"videos": out, "summary": summary}


@router.get("/projects/{pid}/chat")
def pm_project_chat(pid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from video_tasks import project_chat_get
    return project_chat_get(db, me, pid)


@router.post("/projects/{pid}/chat")
def pm_project_chat_add(pid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                        me=Depends(get_pm_or_admin)):
    from video_tasks import project_chat_add
    role = "admin" if getattr(me, "role", "") == "admin" else "production_manager"
    return project_chat_add(db, me, pid, payload, role)


@router.post("/projects/{pid}/chat-ping")
def pm_project_chat_ping(pid: int, payload: dict = Body(default={}), db: Session = Depends(get_db),
                         me=Depends(get_pm_or_admin)):
    from video_tasks import project_chat_ping
    return project_chat_ping(db, me, pid, typing=bool((payload or {}).get("typing")))


@router.get("/projects")
def pm_projects(kind: str = "", class_level: str = "", subject: str = "", q: str = "",
                db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from sqlalchemy import or_ as _or
    query = db.query(VideoTask).filter(VideoTask.cancelled == False,
                                       VideoTask.kind.in_(["one_shot", "rapid_revision", "project"]))
    if kind in ("one_shot", "rapid_revision", "project"):
        query = query.filter(VideoTask.kind == kind)
    if subject:
        query = query.filter(VideoTask.subject == subject)
    if q:
        like = "%" + q.strip() + "%"
        query = query.filter(_or(VideoTask.title.like(like), VideoTask.subject.like(like)))
    rows = query.order_by(VideoTask.created_at.desc()).all()
    # chapter progress per project (single grouped query)
    prog = {}
    _now = datetime.utcnow()
    _dl_map = {t.id: getattr(t, "deadline", None) for t in rows}
    import video_tasks as pc_vt
    # canonical lifecycle -> aggregate production-stage bucket (section 7/8)
    _STAGE_OF = {
        "awaiting_creator": "recording_pending", "changes_required": "recording_pending",
        "pm_review": "pm_review", "approved": "approved",
        "editor_assigned": "editing", "editing": "editing", "editing_paused": "editing",
        "qc_pending": "qc", "qc_changes": "qc", "ready_for_youtube": "ready",
        "uploaded": "published", "completed": "published",
    }
    try:
        from models import VideoTaskChapter as _VC
        ids = [t.id for t in rows]
        if ids:
            for c in db.query(_VC).filter(_VC.task_id.in_(ids)).all():
                p = prog.setdefault(c.task_id, {"total": 0, "done": 0, "pending": 0,
                                                "shoot_pending": 0, "delayed": 0,
                                                "assigned": 0, "editing": 0, "edited": 0, "uploaded": 0,
                                                "st_recording_pending": 0, "st_pm_review": 0,
                                                "st_approved": 0, "st_editing": 0, "st_qc": 0,
                                                "st_ready": 0, "st_published": 0})
                p["total"] += 1
                try:
                    _stg = _STAGE_OF.get(pc_vt._chapter_lifecycle(c), "recording_pending")
                    p["st_" + _stg] += 1
                except Exception:
                    pass
                rs = (getattr(c, "review_status", "") or "").strip()
                _link = (c.link or "").strip()
                _done = (rs == "approved" or (rs == "" and _link))
                if _done:
                    p["done"] += 1
                elif rs == "pending":
                    p["pending"] += 1          # waiting for PM review
                else:
                    p["shoot_pending"] += 1    # no video uploaded yet (shoot pending)
                # delayed: video not done and its deadline (chapter or project) has passed
                _dl = getattr(c, "deadline", None) or _dl_map.get(c.task_id)
                if (not _done) and _dl and _dl < _now:
                    p["delayed"] += 1
                # editing pipeline buckets (per-chapter, pre-migration granularity)
                _es2 = (getattr(c, "edit_status", "") or "").strip()
                if _es2 == "uploaded":
                    p["uploaded"] += 1
                if getattr(c, "editor_id", None):
                    est = (getattr(c, "edit_state", "") or "") or "assigned"
                    p[("editing" if est == "editing" else ("edited" if est == "edited" else "assigned"))] += 1
    except Exception:
        pass
    _pe_ids = [getattr(t, "project_editor_id", None) for t in rows]
    _pe_nm = _staff_name_map(db, [i for i in _pe_ids if i])
    out = []
    counts = {"one_shot": 0, "rapid_revision": 0, "project": 0}
    subjects = set()
    for t in rows:
        counts[t.kind] = counts.get(t.kind, 0) + 1
        if t.subject:
            subjects.add(t.subject)
        p = prog.get(t.id, {"total": 0, "done": 0, "pending": 0, "shoot_pending": 0, "delayed": 0, "assigned": 0, "editing": 0, "edited": 0, "uploaded": 0, "st_recording_pending": 0, "st_pm_review": 0, "st_approved": 0, "st_editing": 0, "st_qc": 0, "st_ready": 0, "st_published": 0})
        cname = ""
        try:
            cname, _ = pc.creator_info(db, t)
        except Exception:
            pass
        pct = round(100.0 * p["done"] / p["total"]) if p["total"] else 0
        _pe = getattr(t, "project_editor_id", None)
        out.append({
            "id": t.id, "kind": t.kind, "title": t.title or "Untitled",
            "subject": t.subject or "", "creator": cname,
            "teacher_id": getattr(t, "teacher_id", None),
            "class_level": ("12" if "12" in (t.subject or "") else ("10" if "10" in (t.subject or "") else "")),
            "deadline": pc._dt(t.deadline), "updated": pc._dt(t.updated_at),
            "weekly_quota": getattr(t, "weekly_quota", 0) or 0,
            "chapters_total": p["total"], "chapters_done": p["done"],
            "chapters_pending": p.get("pending", 0),
            "chapters_shoot_pending": p.get("shoot_pending", 0),
            "chapters_delayed": p.get("delayed", 0),
            "vids_assigned": p.get("assigned", 0), "vids_editing": p.get("editing", 0),
            "vids_edited": p.get("edited", 0), "vids_uploaded": p.get("uploaded", 0),
            # ---- canonical production-stage aggregate (section 7/8) ----
            "stage_recording_pending": p.get("st_recording_pending", 0),
            "stage_pm_review": p.get("st_pm_review", 0),
            "stage_approved": p.get("st_approved", 0),
            "stage_editing": p.get("st_editing", 0),
            "stage_qc": p.get("st_qc", 0),
            "stage_ready": p.get("st_ready", 0),
            "stage_published": p.get("st_published", 0),
            "published_count": p.get("st_published", 0),
            "recording_complete": bool(p["total"] and (p.get("st_recording_pending", 0) + p.get("st_pm_review", 0)) == 0),
            "production_complete": bool(p["total"] and p.get("st_published", 0) == p["total"]),
            "prod_pct": (round(100.0 * p.get("st_published", 0) / p["total"]) if p["total"] else 0),
            "project_editor_id": _pe, "project_editor_name": _pe_nm.get(_pe, ""),
            "pct": pct, "is_old": bool(getattr(t, "is_old", False)),
        })
    # teacher facet (distinct creators that have projects) for the master Teacher filter
    _teachers = sorted({(o.get("creator") or "").strip() for o in out if (o.get("creator") or "").strip()})
    return {"projects": out, "counts": counts,
            "subjects": sorted(subjects),
            "teachers": _teachers,
            "total": len(out)}


# ============================================================ EDIT / DELETE (tasks & projects)
@router.post("/tasks/{tid}/edit")
def pm_edit_task(tid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                 me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    # remember old deadline so a change can be recorded in the timeline
    _old_dl_dt = t.deadline
    _old_dl_str = t.deadline.strftime("%d %b %Y, %I:%M %p") if t.deadline else ""
    _dl_changed = False
    _new_dl_str = ""
    if (payload.get("title") or "").strip():
        t.title = payload["title"].strip()
    dl = (payload.get("deadline") or "").strip()
    if dl:
        try:
            _nd = datetime.fromisoformat(dl.replace("Z", ""))
            if _nd != _old_dl_dt:
                _dl_changed = True
                _new_dl_str = _nd.strftime("%d %b %Y, %I:%M %p")
            t.deadline = _nd
            # submission ke baad deadline change -> on_time dobara compute (delayed auto-hat jaaye)
            pc.recompute_on_time(t)
        except Exception:
            pass
    for f in ("subject", "video_type", "channel_name", "reference", "reference_video", "remarks", "streaming", "thumbnail_link"):
        if f in payload:
            setattr(t, f, (payload.get(f) or "").strip())
    if "priority" in payload:
        _pr = (payload.get("priority") or "normal").strip() or "normal"
        t.priority = _pr
    # thumbnail requirement + graphics designer (create/assign the sub-task if needed)
    if "thumbnail_required" in payload:
        t.thumbnail_required = bool(payload.get("thumbnail_required"))
    if "graphics_id" in payload:
        try:
            gid = int(payload.get("graphics_id") or 0)
        except Exception:
            gid = 0
        if gid:
            gp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == gid,
                                                         ProductionStaffProfile.staff_role == "graphics").first()
            if gp:
                t.graphics_id = gid
                g = db.query(GraphicsTask).filter(GraphicsTask.task_id == t.id).first()
                if not g:
                    g = GraphicsTask(task_id=t.id, graphics_id=gid, status="pending",
                                     priority=(t.priority or "normal"))
                    db.add(g)
                else:
                    g.graphics_id = gid
                import json as _jr
                _gstatus = (payload.get("graphics_status") or "").strip().lower()
                _gi = (payload.get("graphics_instructions") or payload.get("instructions") or "")
                _gd = (payload.get("graphics_deadline") or "").strip()

                def _merge_refs(existing):
                    refs = list(existing or [])
                    # wizard se aayi "kept" existing references (jo PM ne hataayi nahi) — preserve
                    for _ke in (payload.get("graphics_reference_existing") or []):
                        _ke = str(_ke or "").strip()
                        if _ke and _ke not in refs:
                            refs.append(_ke)
                    _typed = (payload.get("graphics_reference") or payload.get("reference_image") or "").strip()
                    if _typed:
                        for _ln in _typed.replace(",", "\n").split("\n"):
                            _ln = _ln.strip()
                            if _ln and _ln not in refs:
                                refs.append(_ln)
                    _refups = payload.get("graphics_reference_uploads") or []
                    if not _refups and payload.get("graphics_reference_upload"):
                        _refups = [payload.get("graphics_reference_upload")]
                    if _refups:
                        try:
                            _ru = pc.save_images(db, t, list(_refups), "reference", None, me, return_urls=True) or []
                            for _u in _ru:
                                if _u and _u not in refs:
                                    refs.append(_u)
                        except Exception:
                            pass
                    return refs

                if _gstatus == "pending":
                    # PM ne thumbnail DUBARA banwane ke liye pending kiya -> purana submitted
                    # thumbnail + rating + candidates SAB clear, fresh reference + brief set.
                    g.thumbnail_url = ""
                    for _f in ("thumbnail_candidates", "quality_note"):
                        try:
                            setattr(g, _f, "")
                        except Exception:
                            pass
                    try:
                        g.quality_rating = None
                    except Exception:
                        pass
                    try:
                        g.submitted_at = None
                    except Exception:
                        pass
                    g.status = "new"
                    t.thumbnail_link = ""
                    g.instructions = _gi.strip()
                    _refs = _merge_refs([])
                    g.reference_image = _refs[0] if _refs else ""
                    try:
                        g.reference_images = _jr.dumps(_refs[:8]) if _refs else ""
                    except Exception:
                        pass
                    if _gd:
                        try:
                            g.deadline = datetime.fromisoformat(_gd.replace("Z", ""))
                        except Exception:
                            pass
                    if gp.user_id:
                        pc.notify(db, gp.user_id, "New Thumbnail Task",
                                  f'A fresh thumbnail is needed for "{t.title}".', "graphics_task", link=str(t.id))
                else:
                    if _gi.strip():
                        g.instructions = _gi.strip()
                    _existing = []
                    if getattr(g, "reference_images", ""):
                        try:
                            _existing = _jr.loads(g.reference_images) or []
                        except Exception:
                            _existing = []
                    _refs2 = _merge_refs(_existing)
                    if _refs2:
                        g.reference_image = _refs2[0]
                        try:
                            g.reference_images = _jr.dumps(_refs2[:8])
                        except Exception:
                            pass
                    if _gd:
                        try:
                            g.deadline = datetime.fromisoformat(_gd.replace("Z", ""))
                        except Exception:
                            pass
                    # edit-mode "Thumbnail done": PM ne naya final thumbnail upload kiya -> auto-approve + rating
                    _upl = payload.get("thumbnail_upload")
                    if _upl:
                        try:
                            _uu = pc.save_images(db, t, [_upl], "thumbnail", None, me, return_urls=True) or []
                            if _uu:
                                g.thumbnail_url = _uu[0]
                                t.thumbnail_link = _uu[0]
                                g.status = "approved"
                                try:
                                    g.submitted_at = datetime.utcnow()
                                except Exception:
                                    pass
                        except Exception:
                            pass
                    _rt = payload.get("thumbnail_rating")
                    if _rt:
                        try:
                            g.quality_rating = int(_rt)
                        except Exception:
                            pass
                    if gp.user_id:
                        pc.notify(db, gp.user_id, "Thumbnail task assigned",
                                  f'You have been assigned the thumbnail for "{t.title}".', "graphics_task", link=str(t.id))
        else:
            # gid == 0 -> thumbnail NOT needed. Earlier this only cleared t.graphics_id, leaving the
            # GraphicsTask row behind -> the video kept showing in the designer's portal & thumbnail
            # board. Now we fully UNASSIGN: drop the sub-task so it disappears everywhere for the
            # designer, and notify them. (Only runs on an explicit graphics_id=0 from the editor.)
            _prev_gid = getattr(t, "graphics_id", None)
            t.graphics_id = None
            _g = db.query(GraphicsTask).filter(GraphicsTask.task_id == t.id).first()
            _g_gid = (_g.graphics_id if _g else None) or _prev_gid
            if _g is not None:
                try:
                    db.delete(_g)
                except Exception:
                    pass
            try:
                if _g_gid:
                    _gp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == _g_gid).first()
                    if _gp and _gp.user_id:
                        pc.notify(db, _gp.user_id, "Thumbnail task removed",
                                  f'The thumbnail for "{t.title}" is no longer needed — it has been removed from your list.',
                                  "graphics_task", link=str(t.id))
            except Exception:
                pass
    if "editor_id" in payload:
        try:
            eid = int(payload.get("editor_id") or 0)
        except Exception:
            eid = 0
        if eid:
            ep = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == eid,
                                                         ProductionStaffProfile.staff_role == "editor").first()
            if ep:
                prev = t.editor_id
                t.editor_id = eid
                if ep.user_id and prev != eid:
                    pc.notify(db, ep.user_id, "You are the editor for a video",
                              f'You have been assigned to edit "{t.title}".', "video_task", link=str(t.id))
        else:
            t.editor_id = None
    # editor deadline / instructions / reference (Assign Work "Editor" section)
    if "editor_deadline" in payload:
        _edl = (payload.get("editor_deadline") or "").strip()
        if _edl:
            try:
                t.editor_deadline = datetime.fromisoformat(_edl.replace("Z", ""))
            except Exception:
                pass
        else:
            t.editor_deadline = None
    if "editor_instructions" in payload:
        t.editor_instructions = (payload.get("editor_instructions") or "").strip()
    if "editor_reference" in payload:
        t.editor_reference = (payload.get("editor_reference") or "").strip()
    if "collab_editor_ids" in payload:
        import json as _jce2
        _ced2 = []
        for x in (payload.get("collab_editor_ids") or []):
            try:
                xi = int(x)
            except Exception:
                continue
            if xi and xi != t.editor_id and xi not in _ced2 and db.query(ProductionStaffProfile).filter(
                    ProductionStaffProfile.id == xi, ProductionStaffProfile.staff_role == "editor").first():
                _ced2.append(xi)
        try:
            t.collab_editor_ids = _jce2.dumps(_ced2) if _ced2 else ""
        except Exception:
            pass
    # chapter edit (projects / One Shot / Rapid Revision) — remove unticked chapters and
    # remember the removals in chapter_excludes so the syllabus auto-sync never re-adds
    # them (this is what makes a PM's chapter removal actually stick after refresh).
    sel = payload.get("chapters")
    if isinstance(sel, list) and _PROJECT_OK:
        def _pnorm_ch(s):
            return " ".join(str(s or "").split()).lower()
        keep, seen_k = [], set()
        for x in sel:
            s2 = " ".join(str(x or "").split())[:300]
            if s2 and s2.lower() not in seen_k:
                seen_k.add(s2.lower())
                keep.append(s2)
        if keep:
            try:
                excl = set(y for y in json.loads(getattr(t, "chapter_excludes", "") or "[]") if isinstance(y, str))
            except Exception:
                excl = set()
            rows = db.query(_PVChapter).filter(_PVChapter.task_id == t.id).all()
            existing_norm = set()
            for crow in rows:
                cn = _pnorm_ch(crow.title)
                if cn not in seen_k:
                    excl.add(cn)
                    db.delete(crow)
                else:
                    existing_norm.add(cn)
            sort = max([getattr(crow, "sort", 0) or 0 for crow in rows] + [-1]) + 1
            for s2 in keep:
                cn = _pnorm_ch(s2)
                if cn not in existing_norm:
                    db.add(_PVChapter(task_id=t.id, title=s2, sort=sort))
                    sort += 1
                excl.discard(cn)
            try:
                t.chapter_excludes = json.dumps(sorted(excl))
            except Exception:
                pass
    try:
        if _dl_changed:
            # deadline badla -> timeline me old -> new clearly dikhe
            _dnote = ("Deadline: " + (_old_dl_str or "not set") + "  →  " + (_new_dl_str or "not set"))
            pc.log_event(db, t, me, "deadline_changed", new_state=t.lifecycle,
                         meta={"note": _dnote, "old_deadline": _old_dl_str, "new_deadline": _new_dl_str})
        else:
            pc.log_event(db, t, me, "task_edited", new_state=t.lifecycle,
                         meta={"note": "Edited by " + (getattr(me, "name", "") or "production manager")})
    except Exception:
        pass
    # ---- URGENT PAUSE-REQUEST: Edit Task flow se bhi editor ke active task ko pause + new deadline ----
    _apply_pause_request(db, t, (t.editor_id or 0), payload, me)
    # ---- EDITOR section: "Editing done" (video pehle se edited) -> seedha Ready for YouTube + credit.
    # Ye create-path me tha par edit-path me call hi nahi hota tha -> isi liye edit karke "done" karne
    # pe video approved pe hi atki rehti thi. Upload-done (already live) isse upar hai (wo guard karta hai).
    try:
        _apply_editing_done(db, t, payload, me)
    except HTTPException:
        raise
    except Exception:
        pass
    # ---- UPLOAD section: video already edited + live -> publish + editor credit/rating ----
    try:
        _apply_upload_done(db, t, payload, me)
    except HTTPException:
        raise
    except Exception:
        pass
    db.commit()
    return {"ok": True, "id": t.id}


_MOVE_STAGES = {
    "pm_review": "PM Review",
    "editor_assigned": "Editor Assignment",
    "editing": "Editing",
    "qc_pending": "QC",
    "ready_for_youtube": "Ready for YouTube",
    "uploaded": "Uploaded",
    "completed": "Completed",
}


@router.get("/move-stages")
def pm_move_stages(me=Depends(get_pm_or_admin)):
    """Board stages jinpe koi bhi video move ki ja sakti hai (admin/PM)."""
    return {"stages": [{"key": k, "label": v} for k, v in _MOVE_STAGES.items()]}


@router.post("/tasks/{tid}/move-stage")
def pm_move_stage(tid: int, payload: dict = Body(...),
                  db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Kisi bhi video ko kisi bhi board/stage par bhejo — process wahi se firse start.
    Data destroy NAHI hota (links/history preserve); sirf lifecycle set + re-activate."""
    t = _task(db, tid)
    stage = (payload.get("stage") or "").strip()
    if stage not in _MOVE_STAGES:
        raise HTTPException(status_code=400, detail="Invalid stage")
    t.cancelled = False
    try:
        t.on_hold = False
    except Exception:
        pass
    # jab wapas (PM/editing) le jaate hain to QC ka purana verdict clear -> dobara QC hoga
    if stage in ("pm_review", "editor_assigned", "editing"):
        try:
            t.qc_status = ""
        except Exception:
            pass
    t.lifecycle = stage
    db.commit()
    return {"ok": True, "lifecycle": stage, "label": _MOVE_STAGES[stage]}


@router.delete("/tasks/{tid}")
def pm_delete_task(tid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    # Soft delete (reversible): removed from every list but data is preserved.
    t = _task(db, tid)
    t.cancelled = True
    # Associated thumbnail/graphics task ko bhi active se hata do — warna graphics portal/count
    # me deleted task ka thumbnail dikhta reh jaata tha. (Approved rehne do — history.)
    try:
        for g in db.query(GraphicsTask).filter(GraphicsTask.task_id == tid,
                                               GraphicsTask.status != "approved").all():
            g.status = "cancelled"
    except Exception:
        pass
    db.commit()
    return {"ok": True}


# ============================================================ DEADLINE EXTENSION (PM side)
# Phase A: editors/youtubers request a new deadline; the PM approves or rejects. The old
# deadline is preserved in the timeline — nothing is overwritten silently.
@router.get("/deadline-requests")
def pm_deadline_requests(db: Session = Depends(get_db), me=Depends(get_pm_or_admin), compact: bool = False):
    t, sp = VideoTask, ProductionStaffProfile
    query = (db.query(t).filter(t.deadline_req_status == "pending", t.cancelled == False)
             .order_by(t.updated_at.desc()))
    if compact:
        rows = (query.with_entities(t.id, t.title, t.video_type, t.editor_deadline, t.deadline,
                                   t.deadline_req, t.deadline_req_reason, User.name)
                .outerjoin(sp, sp.id == t.editor_id).outerjoin(User, User.id == sp.user_id).all())
        out = [{"id": r.id, "title": r.title or "", "video_type": r.video_type or "",
                "editor_name": r.name or ""} for r in rows]
    else:
        rows, urls = pc.pm_card_rows(pc.pm_card_query(query).all())
        out = pc.pm_list_cards(db, rows, urls)
    # The editor enters local IST deadlines. Keep the old full API contract for older clients.
    deadline_label = pc._dt_raw if compact else pc._dt
    for r, item in zip(rows, out):
        item.update(deadline_req=deadline_label(r.deadline_req), deadline_req_reason=r.deadline_req_reason or "",
                    deadline_prev=deadline_label(r.editor_deadline or r.deadline), requested_by=item["editor_name"])
    if _PROJECT_OK:
        ch = _PVChapter
        chapters = (db.query(ch.id, ch.task_id, ch.title, ch.editor_deadline, ch.deadline,
                     ch.deadline_req, ch.deadline_req_reason, t.id.label("parent"), t.subject,
                     t.title.label("project_title"), t.deadline.label("project_deadline"), User.name)
                    .select_from(ch).outerjoin(t, t.id == ch.task_id).outerjoin(sp, sp.id == ch.editor_id)
                    .outerjoin(User, User.id == sp.user_id).filter(ch.deadline_req_status == "pending"))
        for c in chapters:
            out.append({"id": c.task_id, "chapter_id": c.id, "is_chapter": True,
                        "title": c.title or "Chapter", "project_title": c.project_title or c.subject or "Project",
                        "subject": c.subject if c.parent is not None else "",
                        "deadline_req": pc._dt_raw(c.deadline_req),
                        "deadline_req_reason": c.deadline_req_reason or "",
                        "deadline_prev": pc._dt_raw(c.editor_deadline or c.deadline or c.project_deadline),
                        "requested_by": c.name or ""})
    return {"requests": out, "count": len(out)}


@router.post("/tasks/{tid}/deadline-decision")
def pm_deadline_decision(tid: int, payload: dict = Body(...),
                         db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    if (t.deadline_req_status or "") != "pending":
        raise HTTPException(400, "No pending deadline request on this task.")
    decision = (payload.get("decision") or "").strip().lower()
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "decision must be approve or reject")
    # the request comes from the editor, so it extends the EDITOR's deadline (not the teacher deadline)
    old = getattr(t, "editor_deadline", None) or t.deadline
    new = t.deadline_req
    if decision == "approve":
        t.editor_deadline = new
        t.deadline_req_status = "approved"
        pc.log_event(db, t, me, "deadline_extended", meta={"note": 'Editor deadline extended: %s \u2192 %s (old deadline kept in history)' % (
            (old.strftime("%d %b %Y, %I:%M %p") if old else "none"),
            (new.strftime("%d %b %Y, %I:%M %p") if new else "none"))})
        msg = 'Your deadline request for "%s" was approved. New deadline: %s.' % (
            t.title or "", new.strftime("%d %b %Y, %I:%M %p") if new else "")
    else:
        t.deadline_req_status = "rejected"
        pc.log_event(db, t, me, "deadline_rejected", meta={"note": 'Deadline extension rejected by production manager'})
        msg = 'Your deadline request for "%s" was not approved. Current deadline stands.' % (t.title or "")
    # notify the editor who owns the task
    try:
        if t.editor_id:
            ed = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
            if ed and ed.user_id:
                pc.notify(db, ed.user_id, "Deadline Request " + ("Approved" if decision == "approve" else "Rejected"),
                          msg, "production", link=str(t.id))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "decision": decision}


# ============================================================ QUALITY RATING (PM rates work)
# Phase B: after editing/graphics work is done, the PM can rate quality 1..5 with a note.
# Feeds the editor/graphics performance averages. Does NOT touch teacher payout logic.
@router.post("/tasks/{tid}/rate")
def pm_rate(tid: int, payload: dict = Body(...), db: Session = Depends(get_db),
            me=Depends(get_pm_or_admin)):
    t = _task(db, tid)
    try:
        rating = int(payload.get("rating") or 0)
    except Exception:
        rating = 0
    if rating == 0:
        # rating=0 -> remove/clear the quality rating entirely
        t.quality_rating = None
        t.quality_note = ""
        try:
            t.quality_dims = ""
        except Exception:
            pass
        pc.log_event(db, t, me, "quality_rating_removed", meta={"note": "Quality rating removed"})
        db.commit()
        return {"ok": True, "quality_rating": None, "cleared": True}
    if rating < 1 or rating > 5:
        raise HTTPException(400, "Rating must be between 1 and 5.")
    # REMARK IS MANDATORY — the editor must be able to see WHY they got this rating.
    _note = (payload.get("note") or payload.get("remarks") or "").strip()
    if not _note:
        raise HTTPException(400, "Please write a short remark explaining this rating (the editor will see it).")
    t.quality_rating = rating
    t.quality_note = _note[:400]
    # optional per-dimension sub-ratings (pacing, cuts, audio, graphics, captions, storytelling, technical)
    _DIMS = ["pacing", "cuts", "audio", "graphics", "captions", "storytelling", "technical"]
    dims = {}
    src = payload.get("dimensions") or payload.get("dims") or {}
    if isinstance(src, dict):
        for k in _DIMS:
            try:
                v = int(src.get(k) or 0)
                if 1 <= v <= 5:
                    dims[k] = v
            except Exception:
                pass
    t.quality_dims = json.dumps(dims) if dims else ""
    pc.log_event(db, t, me, "quality_rated",
                 meta={"note": "Quality rated %d/5%s" % (rating, (" \u2014 " + t.quality_note) if t.quality_note else ""),
                       "dims": dims})
    try:
        if t.editor_id:
            ed = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
            if ed and ed.user_id:
                if rating >= 5:
                    ttl = "Excellent work!"
                    msg = 'The PM rated "%s" a perfect 5/5. Outstanding!%s' % (t.title or "", (" " + t.quality_note) if t.quality_note else "")
                elif rating >= 4:
                    ttl = "Great work!"
                    msg = 'The PM rated "%s": %d/5.%s' % (t.title or "", rating, (" " + t.quality_note) if t.quality_note else "")
                else:
                    ttl = "Your work was rated"
                    msg = 'The PM rated "%s": %d/5.%s' % (t.title or "", rating, (" " + t.quality_note) if t.quality_note else "")
                pc.notify(db, ed.user_id, ttl, msg, "appreciation" if rating >= 4 else "production", link=str(t.id))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "rating": rating}


# ============================================================ ANNOUNCEMENTS + EVENTS (§35)
@router.get("/announce-targets")
def pm_announce_targets(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """People the PM can send an individual announcement to (user_id + name), by role."""
    out = {"teachers": [], "editors": [], "graphics": [], "youtubers": []}
    teacher, staff, creator = TeacherProfile, ProductionStaffProfile, YouTuberProfile
    for uid, name in (db.query(teacher.user_id, User.name).join(User, User.id == teacher.user_id)
                      .filter(User.is_active == True).order_by(teacher.id)):
        out["teachers"].append({"user_id": uid, "name": name or ""})
    for uid, kind, name in (db.query(staff.user_id, staff.staff_role, User.name)
                            .outerjoin(User, User.id == staff.user_id)
                            .filter(staff.is_active == True, staff.staff_role.in_(["editor", "graphics"]))
                            .order_by(staff.id)):
        if uid:
            out["editors" if kind == "editor" else "graphics"].append({"user_id": uid, "name": name or ""})
    for uid, name in (db.query(creator.user_id, User.name).outerjoin(User, User.id == creator.user_id)
                      .order_by(creator.id)):
        if uid:
            out["youtubers"].append({"user_id": uid, "name": name or ""})
    return out


@router.post("/announce")
def pm_announce(payload: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Send a notification to a whole group (or one person)."""
    title = (payload.get("title") or "").strip()
    message = (payload.get("message") or "").strip()
    if not title or not message:
        raise HTTPException(400, "Title and message are required.")
    image = (payload.get("image_url") or "").strip()
    one = payload.get("user_id")
    if one:
        ids = [int(one)]
    else:
        ids = pc.audience_user_ids(db, payload.get("audience") or "all")
    for uid in ids:
        try:
            n = Notification(user_id=uid, title=title, message=message, notif_type="announcement",
                             image_url=image or None, sender_id=getattr(me, "id", None),
                             sender_role="production_manager")
            db.add(n)
        except Exception:
            pass
    db.commit()
    return {"ok": True, "sent": len(ids)}


@router.get("/events")
def pm_events_list(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from models import PmEvent
    rows = db.query(PmEvent).filter(PmEvent.active == True).order_by(PmEvent.event_at.asc()).all()
    return {"events": [{"id": e.id, "title": e.title, "description": e.description,
                        "at": pc._dt(e.event_at), "image_url": e.image_url or "",
                        "audience": e.audience} for e in rows]}


@router.post("/events")
def pm_event_create(payload: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from models import PmEvent
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "Event title is required.")
    at = None
    raw = (payload.get("event_at") or "").strip()
    if raw:
        try:
            at = datetime.fromisoformat(raw.replace("Z", ""))
        except Exception:
            pass
    aud = (payload.get("audience") or "all").lower()
    if aud not in ("all", "teachers", "editors", "graphics", "youtubers"):
        raise HTTPException(400, "Select a valid event audience. Individual messages use Announcements.")
    e = PmEvent(title=title, description=(payload.get("description") or "").strip()[:1200],
                event_at=at, image_url=(payload.get("image_url") or "").strip(),
                audience=aud, created_by=getattr(me, "id", None), active=True)
    db.add(e); db.commit()
    # optional: notify the audience about the new event
    if payload.get("notify"):
        for uid in pc.audience_user_ids(db, aud):
            try:
                db.add(Notification(user_id=uid, title="New Event: " + title,
                                    message=(payload.get("description") or "")[:300],
                                    notif_type="event", image_url=(payload.get("image_url") or None),
                                    sender_id=getattr(me, "id", None), sender_role="production_manager"))
            except Exception:
                pass
        db.commit()
    return {"ok": True, "id": e.id}


@router.delete("/events/{eid}")
def pm_event_delete(eid: int, db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    from models import PmEvent
    e = db.query(PmEvent).filter(PmEvent.id == int(eid)).first()
    if e:
        e.active = False; db.commit()
    return {"ok": True}


@router.get("/my-events")
def pm_my_events(db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    return {"events": pc.active_events_for(db, "all")}


# ============================================================ TEAM MEMBER PHOTO
@router.get("/member-photo")
def pm_member_photo(role: str = "", profile_id: int = 0,
                    db: Session = Depends(get_db), me=Depends(get_pm_or_admin)):
    """Admin/PM: fetch a production team member's profile photo (data URL) by role +
    profile_id, so the Production Team cards show real photos instead of just initials.
    Returns {'photo': ''} when none — the UI then keeps the initials avatar."""
    photo = ""
    r = (role or "").strip()
    try:
        model = YouTuberProfile if r == "youtuber" else ProductionStaffProfile
        photo = db.query(model.photo_b64).filter(model.id == profile_id).scalar() or ""
    except Exception:
        photo = ""
    return {"photo": photo}
