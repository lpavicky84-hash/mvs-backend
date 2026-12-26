"""Exam rankings for portal students and staff. No answer keys or answer-sheet blobs."""
from datetime import timedelta
from fastapi import HTTPException
from sqlalchemy.orm import load_only

from exam_policy import board_ids, group, is_boards
from models import Batch, Exam, ExamAttempt, StudentProfile, User, ist_now


def _active(db):
    return db.query(Exam).options(load_only(
        Exam.id, Exam.teacher_id, Exam.subject, Exam.class_name, Exam.title,
        Exam.chapter, Exam.test_type, Exam.total_marks, Exam.batch_id,
        Exam.scheduled_at, Exam.duration_min, Exam.copy_group, Exam.archive_gen_id,
        Exam.ranking_declared, Exam.ranking_mode
    )).filter(Exam.is_active.is_(True))


def _details(e):
    return {k: getattr(e, k) for k in
            ("id", "title", "subject", "class_name", "chapter", "total_marks", "test_type")}


def _key(e, signature):
    return (e.teacher_id, e.archive_gen_id, signature(e), e.test_type, e.total_marks)


def _labels(db, exams):
    bids = {e.batch_id for e in exams if e.batch_id}
    labels = {}
    if bids:
        for bid, name, session in db.query(Batch.id, Batch.name, Batch.session).filter(Batch.id.in_(bids)):
            title = (name or "").strip() or f"Batch {bid}"
            if session and session.lower() not in title.lower():
                title += " — " + session
            labels[bid] = title
    return {e.id: labels.get(e.batch_id, f"Batch {e.batch_id}" if e.batch_id else "All students")
            for e in exams}


def _attempt_count(a):
    if isinstance(a.attempted, list) and a.attempted:
        return len(a.attempted)
    if isinstance(a.mcq_answers, dict):
        return sum(v not in (None, "", []) for v in a.mcq_answers.values())
    return None


def _rank(db, labels, *, student=None, all_students=False):
    # Keep only the latest upload per student and copy. The newest submission
    # may still await grading. A stale grade must not leak into that student's rank.
    attempts = (db.query(ExamAttempt.id, ExamAttempt.exam_id, ExamAttempt.student_id,
                         ExamAttempt.student_name, ExamAttempt.status, ExamAttempt.total_awarded,
                         ExamAttempt.attempted, ExamAttempt.mcq_answers, User.name)
                .outerjoin(StudentProfile, StudentProfile.id == ExamAttempt.student_id)
                .outerjoin(User, User.id == StudentProfile.user_id)
                .filter(ExamAttempt.exam_id.in_(list(labels)), ExamAttempt.student_id.isnot(None))
                .order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()))
    best, seen = {}, set()
    for a in attempts.yield_per(400):
        pair = (a.exam_id, a.student_id)
        if pair in seen:
            continue
        seen.add(pair)
        if a.status != "graded" or a.total_awarded is None:
            continue
        score = round(float(a.total_awarded), 2)
        if a.student_id in best and best[a.student_id]["marks"] >= score:
            continue
        name = (a.student_name or "").strip() or (a.name or "").strip() or "Student"
        row = dict(name=name, marks=score, attempted=_attempt_count(a))
        if student is None or all_students:
            row["batch"] = labels[a.exam_id]
        if student is not None:
            row["me"] = a.student_id == student
        if not all_students:
            row["student_id"] = a.student_id
        best[a.student_id] = row
    ordered = sorted(best, key=lambda sid: (-best[sid]["marks"], best[sid]["name"].casefold(), sid))
    return [dict(best[sid], rank=rank) for rank, sid in enumerate(ordered, 1)]


def staff(db, ids, batch=0, *, teacher=None, admin=False):
    from teacher_routes import _exam_sig
    try:
        parts = str(ids).split(",")
        keys = {int(i) for i in parts}
        if not keys or min(keys) <= 0 or max(keys) > 2147483647 or len(keys) > 1000:
            raise ValueError()
    except (TypeError, ValueError):
        raise HTTPException(400, "Select a valid test.")
    query = _active(db).filter(Exam.id.in_(keys))
    if not admin:
        if not teacher:
            raise HTTPException(403, "Teacher access required.")
        query = query.filter(Exam.teacher_id == teacher)
    exams = query.order_by(Exam.id.asc()).all()
    if len(exams) != len(keys):
        raise HTTPException(404, "Test not found. Refresh the test list.")
    boards = board_ids(db, keys)
    if len({(_key(e, _exam_sig), group(e, e.id in boards)) for e in exams}) != 1:
        raise HTTPException(400, "Use copies of the same test for a shared ranking.")
    labels = _labels(db, exams)
    # The UI's batch pills collapse duplicate records bearing the same name and
    # session. Never interpret an invalid id as "all". -1 selects global copies.
    selected = None
    batches = {}
    visibility = []
    for e in exams:
        label = labels[e.id]
        bid = e.batch_id or -1
        if batch == bid:
            selected = label
        batches.setdefault(label, dict(label=label, batch_id=bid, exam_id=e.id))
        if admin:
            visibility.append(dict(exam_id=e.id, label=label, ranking_mode=e.ranking_mode or "auto",
                                   ranking_declared=bool(e.ranking_declared)))
    if batch and selected is None:
        raise HTTPException(400, "That batch is not part of this test.")
    subset = {eid: label for eid, label in labels.items() if selected is None or label == selected}
    rows = _rank(db, subset)
    out = dict(exam=_details(exams[0]), rows=rows, graded=len(rows), me_id=None,
               batches=list(batches.values()), selected_batch=selected or "")
    if admin:
        out.update(visibility=[v for v in visibility if v["exam_id"] in subset],
                   ranking_mode=exams[0].ranking_mode or "auto",
                   ranking_declared=bool(exams[0].ranking_declared))
    return out


def student(db, exam_id, sp, scope):
    from student_routes import (_class_digits, _exam_ranking_locked, _exam_sig_local,
                                _exam_visible_filter)
    exam = _active(db).filter(Exam.id == exam_id).first()
    if exam and exam.archive_gen_id:
        from student_routes import _apply_archive_gen
        _apply_archive_gen(db, sp, exam.archive_gen_id, exam.batch_id)
    if not exam or not db.query(Exam.id).filter(
            Exam.id == exam.id, _exam_visible_filter(db, sp)).first():
        raise HTTPException(404, "Test not found")
    mine = _class_digits(getattr(sp, "class_level", None)) or _class_digits(sp.class_name)
    if mine and _class_digits(exam.class_name) not in ("", mine):
        raise HTTPException(404, "Test not found")
    all_students = (scope or "class").lower() == "all"
    locked, mode = _exam_ranking_locked(exam)
    result = dict(exam=_details(exam), scope="all" if all_students else "class",
                  mode=mode, me_id=sp.id, rows=[], graded=0)
    if locked:
        return dict(result, locked=True)
    now = ist_now()
    boards = is_boards(db, exam)

    def waiting(e):
        if not e.scheduled_at:
            return False
        return now < e.scheduled_at + timedelta(minutes=0 if boards else (e.duration_min or 60))

    if waiting(exam):
        return dict(result, locked=True, mode="scheduled")
    if boards:
        submitted = (db.query(ExamAttempt.status)
                     .filter(ExamAttempt.student_id == sp.id, ExamAttempt.exam_id == exam.id)
                     .order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()).first())
        if not submitted or submitted.status not in ("graded", "pending", "grading", "marking", "submitted"):
            return dict(result, locked=True, mode="submission")
    exams = [exam]
    if all_students:
        siblings = _active(db).filter(
            Exam.teacher_id == exam.teacher_id, Exam.archive_gen_id == exam.archive_gen_id,
            Exam.copy_group == exam.copy_group if exam.copy_group else Exam.title == exam.title)
        siblings = siblings.all()
        board_set = board_ids(db, [e.id for e in siblings])
        identity = _key(exam, _exam_sig_local)
        exams.extend(e for e in siblings if e.id != exam.id and
                     _key(e, _exam_sig_local) == identity and not _exam_ranking_locked(e)[0]
                     and not waiting(e) and group(e, e.id in board_set) == group(exam, boards))
    labels = _labels(db, exams) if all_students else {exam.id: ""}
    rows = _rank(db, labels, student=sp.id, all_students=all_students)
    return dict(result, rows=rows, graded=len(rows), batches=len(set(labels.values())))

