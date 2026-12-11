"""One-time bulk migration: purane base64 photos/materials -> R2.

Sirf un rows ko chhuta hai jinme base64 hai (jo 'http' se shuru NAHI hote).
Upload fail ho to base64 waise ka waisa rehta hai (data loss nahi). Batch + cursor.
"""
import base64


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


def migrate_batch(db, kind, after_id=0, limit=10):
    import r2_storage as R2
    if not R2.is_configured():
        return {"error": "R2 not configured"}
    spec = _spec(kind)
    if not spec:
        return {"error": "bad kind"}
    Model, field, prefix, ctype, ext = spec
    col = getattr(Model, field)

    base_q = db.query(Model).filter(col.isnot(None), ~col.like("http%"))
    total = base_q.count() if after_id == 0 else None
    rows = base_q.filter(Model.id > after_id).order_by(Model.id).limit(limit).all()

    migrated = skipped = 0
    last_id = after_id
    for r in rows:
        last_id = r.id
        val = getattr(r, field)
        if not val or (isinstance(val, str) and val.startswith("http")):
            skipped += 1
            continue
        try:
            import base64 as _b64
            s = val.split(",")[-1]
            s = "".join(s.split())
            s += "=" * (-len(s) % 4)
            raw = _b64.b64decode(s)
            # image/pdf ho to magic check — galat decode par base64 hi rehne do (corrupt na ho)
            _ct = (ctype or "").lower()
            if raw and ("image" in _ct or "pdf" in _ct or "jpeg" in _ct or "png" in _ct):
                _head = raw[:1024]
                _ok = (raw[:3] == b"\xff\xd8\xff" or raw[:8].startswith(b"\x89PNG") or b"%PDF" in _head
                       or raw[:4] == b"RIFF" or raw[:6] in (b"GIF87a", b"GIF89a") or raw[:2] == b"BM"
                       or raw[:4] in (b"II*\x00", b"MM\x00*") or b"ftyp" in raw[:40])
                # magic na mile par bhi agar file substantial hai to migrate kar do
                # (serve sniff se sahi content-type mil jaata hai) — sirf tiny/garbage skip
                if not _ok and len(raw) < 300:
                    skipped += 1
                    continue
            # BULLETPROOF: file ke ASAL magic-bytes se content-type decide karo, caller ke
            # hard-coded ctype se nahi. (Pehle answer-sheet PDF ko bhi "image/jpeg" bol ke
            # migrate kar deta tha -> R2 par galat ContentType + .jpg key -> browser me PDF
            # "corrupt/encrypted" lagti thi. Ab har migrated file ka type sahi hoga.)
            try:
                _sniff = R2._sniff_ct(raw)
            except Exception:
                _sniff = None
            eff_ct = _sniff or ctype or "application/octet-stream"
            _extmap = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png",
                       "image/webp": ".webp", "image/gif": ".gif", "image/bmp": ".bmp",
                       "image/tiff": ".tiff", "video/mp4": ".mp4", "video/webm": ".webm",
                       "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a"}
            eff_ext = _extmap.get(eff_ct, ext)
            # key ka extension asal type se — new_key sirf extension padhta hai, isliye
            # "f"+ext dena safe hai (chahe original filename galat ext ka ho).
            url = R2.upload_bytes(R2.new_key(prefix, "f" + eff_ext), raw, eff_ct)
            setattr(r, field, url)
            migrated += 1
        except Exception:
            skipped += 1  # base64 waise ka waisa reh gaya
    db.commit()
    return {"kind": kind, "checked": len(rows), "migrated": migrated,
            "skipped": skipped, "last_id": last_id,
            "has_more": len(rows) == limit, "total": total}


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
    from sqlalchemy import func
    configured = R2.is_configured()
    try:
        pub = (R2._cfg().get("public_url") or "").rstrip("/")
    except Exception:
        pub = ""
    detail = []
    t_b64 = t_ok = t_other = 0
    for Model, field, label in _status_fields():
        try:
            col = getattr(Model, field)
            b64 = db.query(func.count()).select_from(Model).filter(
                col.isnot(None), ~col.like("http%")).scalar() or 0
            http = db.query(func.count()).select_from(Model).filter(col.like("http%")).scalar() or 0
            ok = 0
            if pub:
                ok = db.query(func.count()).select_from(Model).filter(col.like(pub + "/%")).scalar() or 0
            other = int(http) - int(ok)
            if (b64 or http):
                detail.append({"item": label, "base64_left": int(b64),
                               "on_cloud": int(ok), "other_host": int(other)})
            t_b64 += int(b64); t_ok += int(ok); t_other += int(other)
        except Exception as e:
            detail.append({"item": label, "error": str(e)[:60]})
    return {"configured": bool(configured), "target_host": pub,
            "totals": {"base64_left": t_b64, "on_cloud": t_ok, "other_host": t_other},
            "all_good": (bool(configured) and t_b64 == 0 and t_other == 0),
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
