"""One-time bulk migration: purane base64 photos/materials -> R2.

Sirf un rows ko chhuta hai jinme base64 hai (jo 'http' se shuru NAHI hote).
Upload fail ho to base64 waise ka waisa rehta hai (data loss nahi). Batch + cursor.
"""
import base64
import hashlib


def _spec(kind):
    from models import StudentProfile, TeacherProfile, Material
    if kind == "photos_student":
        return StudentProfile, "photo_b64", "photos/student", "image/jpeg", ".jpg"
    if kind == "photos_teacher":
        return TeacherProfile, "photo_b64", "photos/teacher", "image/jpeg", ".jpg"
    if kind == "materials":
        return Material, "content_b64", "materials", "application/pdf", ".pdf"
    # ---- extra fields (Phase 2d) ----
    try:
        from models import StudioReport
        if kind == "notes":
            return StudioReport, "notes_file_b64", "notes", "application/pdf", ".pdf"
    except Exception:
        pass
    try:
        from models import Lecture
        if kind == "lecture_pdf":
            return Lecture, "pdf_b64", "lectures", "application/pdf", ".pdf"
        if kind == "lecture_dpp":
            return Lecture, "dpp_b64", "lectures", "application/pdf", ".pdf"
    except Exception:
        pass
    try:
        from models import VideoTask
        if kind == "thumbnails":
            return VideoTask, "thumbnail_b64", "thumbnails", "image/jpeg", ".jpg"
    except Exception:
        pass
    try:
        from models import Doubt
        if kind == "doubt_img":
            return Doubt, "image_b64", "doubt-img", "image/jpeg", ".jpg"
        if kind == "doubt_audio":
            return Doubt, "audio_b64", "doubt-audio", "audio/webm", ".webm"
        if kind == "doubt_ans_audio":
            return Doubt, "answer_audio_b64", "doubt-audio", "audio/webm", ".webm"
        if kind == "doubt_ans_file":
            return Doubt, "answer_attach_b64", "doubt-attach", "application/octet-stream", ".bin"
    except Exception:
        pass
    try:
        from models import DppAnswer
        if kind == "dpp_answers":
            return DppAnswer, "answer_b64", "dpp-answers", "application/pdf", ".pdf"
    except Exception:
        pass
    # ---- Phase 3: exam question figures + DPP generated PDFs (Railway -> R2) ----
    try:
        from models import ExamQuestion
        if kind == "exam_q_img":
            return ExamQuestion, "image_b64", "exam-q", "image/jpeg", ".jpg"
        if kind == "exam_q_ans_img":
            return ExamQuestion, "model_answer_image", "exam-q", "image/jpeg", ".jpg"
        if kind == "exam_q_alt_img":
            return ExamQuestion, "alt_image_b64", "exam-q", "image/jpeg", ".jpg"
    except Exception:
        pass
    try:
        from models import DppPack
        if kind == "dpp_q_pdf":
            return DppPack, "q_pdf", "dpp-pdf", "application/pdf", ".pdf"
        if kind == "dpp_s_pdf":
            return DppPack, "s_pdf", "dpp-pdf", "application/pdf", ".pdf"
    except Exception:
        pass
    try:
        from models import ExamAttempt
        if kind == "exam_ans_img":
            return ExamAttempt, "answer_image_b64", "exam-answers", "image/jpeg", ".jpg"
    except Exception:
        pass
    try:
        from models import LectureQuestion
        if kind == "lecture_q_img":
            return LectureQuestion, "image_b64", "lecture-q", "image/jpeg", ".jpg"
    except Exception:
        pass
    return None


def _migrate_one(db, model, col, rid, prefix, ctype, ext):
    """Operate on just the candidate column. A concurrent edit or removal wins."""
    import r2_storage as R2
    from sqlalchemy import func
    value = db.query(col).filter(model.id == rid).scalar()
    # The migration owns its session. Don't hold a connection while decoding
    # or waiting on object storage, or keep hydrated ORM rows in memory.
    db.rollback()
    if not isinstance(value, str) or not value or value.startswith("http"):
        return False
    text = value.strip()
    if text.startswith("data:"):
        header, _, text = text.partition(",")
        if not header.lower().endswith(";base64"):
            return False
    text = "".join(text.split())
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
    except ValueError:
        return False
    if not raw:
        return False
    del text
    actual = R2._sniff_ct(raw)
    if not actual and b"%PDF" in raw[:1024]:
        actual = "application/pdf"
    if not actual and ("image" in ctype or "pdf" in ctype):
        # Don't replace an unrecognized document with a mislabelled URL.
        return False
    mime = actual or ctype
    ext = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png",
           "image/webp": ".webp", "image/gif": ".gif", "image/bmp": ".bmp",
           "image/tiff": ".tiff", "video/mp4": ".mp4", "video/webm": ".webm",
           "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a"}.get(mime, ext)
    key = R2.new_key(prefix, "f" + ext)
    try:
        url = R2.upload_bytes(key, raw, mime)
        if not url or url != R2.public_url(key):
            return False
    except Exception:
        R2._record_fallback("migration", "upload_failed", len(value))
        return False
    del raw
    # Avoid resending a potentially multi-megabyte payload to MySQL and avoid
    # case-insensitive comparisons of case-sensitive base64 under its collation.
    if db.get_bind().dialect.name in ("mysql", "mariadb"):
        same = func.sha2(col, 256) == hashlib.sha256(value.encode("ascii")).hexdigest()
    else:
        same = col == value
    changed = db.query(model).filter(model.id == rid, same).update({col: url}, synchronize_session=False)
    db.commit()
    return changed == 1


def migrate_batch(db, kind, after_id=0, limit=10):
    import r2_storage as R2
    if not R2.is_configured() or not R2._cfg()["public_url"].startswith(("https://", "http://")):
        return {"error": "R2 not configured"}
    spec = _spec(kind)
    if not spec:
        return {"error": "bad kind"}
    Model, field, prefix, ctype, ext = spec
    col = getattr(Model, field)

    limit = min(25, max(1, int(limit)))
    base_q = db.query(Model.id).filter(col.isnot(None), col != "", ~col.like("http%"))
    rows = base_q.filter(Model.id > after_id).order_by(Model.id).limit(limit + 1).all()
    more = len(rows) > limit
    total = (base_q.count() if more else len(rows)) if after_id == 0 else None

    migrated = skipped = 0
    last_id = after_id
    for (last_id,) in rows[:limit]:
        try:
            if _migrate_one(db, Model, col, last_id, prefix, ctype, ext):
                migrated += 1
            else:
                skipped += 1
        except Exception:
            db.rollback()
            skipped += 1
    return {"kind": kind, "checked": migrated + skipped, "migrated": migrated,
            "skipped": skipped, "last_id": last_id,
            "has_more": more, "total": total}


# ===== Admin-panel helpers (ek button se status / migrate / reclaim) =====
_ALL_KINDS = ['photos_student', 'photos_teacher', 'materials', 'notes', 'lecture_pdf',
              'lecture_dpp', 'thumbnails', 'doubt_img', 'doubt_audio', 'doubt_ans_audio',
              'doubt_ans_file', 'dpp_answers', 'exam_q_img', 'exam_q_ans_img',
              'exam_q_alt_img', 'dpp_q_pdf', 'dpp_s_pdf', 'exam_ans_img', 'lecture_q_img']

# OPTIMIZE ke liye tables — jahan blob fields the (space reclaim post-migration)
_OPT_TABLES = ["student_profiles", "teacher_profiles", "materials", "video_tasks",
               "dpp_packs", "exam_questions", "doubts", "dpp_answers", "exam_attempts",
               "class_reports", "lectures"]


def _status_fields():
    from models import (StudentProfile, TeacherProfile, Material, StudioReport,
                        Lecture, VideoTask, Doubt, DppAnswer)
    fields = [
        (StudentProfile, "photo_b64", "Student photos"),
        (TeacherProfile, "photo_b64", "Teacher photos"),
        (Material, "content_b64", "Study material / notes / QB"),
        (StudioReport, "notes_file_b64", "Class notes"),
        (Lecture, "pdf_b64", "Lecture PDF"), (Lecture, "dpp_b64", "Lecture DPP"),
        (VideoTask, "thumbnail_b64", "Video thumbnails"),
        (Doubt, "image_b64", "Doubt images"), (Doubt, "audio_b64", "Doubt audio"),
        (Doubt, "answer_audio_b64", "Doubt answer audio"),
        (Doubt, "answer_attach_b64", "Doubt answer files"),
        (DppAnswer, "answer_b64", "DPP answers"),
    ]
    try:
        from models import ExamQuestion, DppPack, ExamAttempt, LectureQuestion
        fields += [
            (ExamQuestion, "image_b64", "Exam question figures"),
            (ExamQuestion, "model_answer_image", "Exam answer figures"),
            (ExamQuestion, "alt_image_b64", "Exam OR-alt figures"),
            (DppPack, "q_pdf", "DPP question PDFs"), (DppPack, "s_pdf", "DPP solution PDFs"),
            (ExamAttempt, "answer_image_b64", "Exam answer sheets"),
            (LectureQuestion, "image_b64", "Lecture quiz images"),
        ]
    except Exception:
        pass
    return fields


def status_summary(db):
    """Per-field ginti: kitna base64 (DB me) vs kitna Cloudflare (R2) par. Admin panel ke liye."""
    import r2_storage as R2
    from sqlalchemy import case, func
    configured = R2.is_configured()
    try:
        pub = (R2._cfg().get("public_url") or "").rstrip("/")
    except Exception:
        pub = ""
    detail = []
    complete = True
    t_b64 = t_ok = t_other = 0
    for Model, field, label in _status_fields():
        try:
            col = getattr(Model, field)
            # One aggregate pass per field. Length is computed on the server;
            # never ship a file over the wire just to report storage totals.
            in_db = ~col.like("http%")
            count, b64, ok, size = db.query(
                func.count(), func.count(case((in_db, 1))),
                func.count(case((col.startswith(pub + "/", autoescape=True), 1))) if pub else func.count(None),
                func.sum(case((in_db, func.length(col)), else_=0)),
            ).select_from(Model).filter(col.isnot(None), col != "").one()
            if not pub:
                ok = 0
            http = count - b64
            other = int(http) - int(ok)
            if (b64 or http):
                detail.append({"item": label, "base64_left": int(b64),
                               "on_cloud": int(ok), "other_host": int(other), "encoded_bytes": int(size or 0)})
            t_b64 += int(b64); t_ok += int(ok); t_other += int(other)
        except Exception:
            complete = False
            detail.append({"item": label, "error": "Count unavailable"})
    # Estimates include indexes. No student data, file reads or row scans.
    largest = []
    try:
        if db.get_bind().dialect.name in ("mysql", "mariadb"):
            from sqlalchemy import text
            sizes = db.execute(text("""
                SELECT table_name, COALESCE(data_length,0) + COALESCE(index_length,0) AS allocation
                FROM information_schema.tables WHERE table_schema = DATABASE()
                AND table_type = 'BASE TABLE' ORDER BY allocation DESC LIMIT 5
            """))
            largest = [{"name": name, "bytes": int(size)} for name, size in sizes]
    except Exception:
        pass  # Size estimates can be unavailable to a restricted database user.
    return {"configured": bool(configured), "target_host": pub,
            "totals": {"base64_left": t_b64, "on_cloud": t_ok, "other_host": t_other,
                       "encoded_bytes": sum(item.get("encoded_bytes", 0) for item in detail)},
            "largest_tables": largest,
            "fallbacks_since_start": R2.fallback_stats(),
            "all_good": (bool(configured and pub) and complete and t_b64 == 0 and t_other == 0),
            "detail": detail}


def optimize_tables(db):
    """MySQL OPTIMIZE TABLE — migration ke baad freed space reclaim."""
    from sqlalchemy import text as _t
    done = {}
    for tb in _OPT_TABLES:
        try:
            db.execute(_t("OPTIMIZE TABLE %s" % tb)); done[tb] = "ok"
        except Exception as e:
            done[tb] = "skip (%s)" % str(e)[:60]
    try:
        db.commit()
    except Exception:
        pass
    return done


def force_migrate_all(db, cap=60):
    """Abhi turant jitna base64 bacha hai sab R2 par le jao (auto-loop ka wait na karo)."""
    import r2_storage as R2
    if not R2.is_configured():
        return {"error": "R2 not configured", "migrated": 0}
    total = 0
    for kind in _ALL_KINDS:
        after = 0
        for _ in range(cap):
            res = migrate_batch(db, kind, after, 8)
            if not res or res.get("error"):
                break
            total += int(res.get("migrated", 0) or 0)
            if res.get("has_more"):
                after = res.get("last_id", after)
            else:
                break
    return {"migrated": total}
