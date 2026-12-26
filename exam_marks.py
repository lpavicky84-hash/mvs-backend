"""Shared paper rules and atomic publishing for manual and workbook grading."""
import hashlib
import io
import logging
import re
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter as col
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy.orm import Session, defer

from database import get_db
import exam_policy as ep
from models import (Batch, Exam, ExamAttempt, ExamQuestion, ExamResult, Notification,
                    StudentProfile, User)
from security import get_teacher
from teacher_routes import get_teacher_profile, _blabel_from, _exam_sig, _exam_verdict_t

router = APIRouter(prefix="/api/teacher/exam-marks", tags=["Teacher"])
log = logging.getLogger(__name__)
MAX_FILE, MAX_ROWS, MAX_Q, MAX_CELLS = 5 * 1024**2, 3000, 500, 220000
FIRST_Q = 10
HEADERS = ["Student", "Student code", "Batch", "Submission", "Test ID", "Submitted (UTC)",
           "Total", "Feedback (optional)"]
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def invalid(message):
    raise HTTPException(422, message)


def _read(q, lock):
    return (q.with_for_update() if lock else q).all()


def _copies(db, teacher, ids, lock=False, *, manual=False):
    """Only server-side questions and the teacher's own active copies are authoritative."""
    if not isinstance(ids, str) or not re.fullmatch(r"[1-9]\d{0,9}(?:,[1-9]\d{0,9}){0,249}", ids):
        invalid("Select the test again in Results.")
    chosen = sorted(set(map(int, ids.split(","))))
    # SQLite ignores SELECT FOR UPDATE. Reserve the writer before re-reading
    # the paper and submission so two tabs cannot both publish a stale grade.
    if lock and db.get_bind().dialect.name == "sqlite":
        connection = db.connection()
        if not connection.connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    exams = _read(db.query(
        Exam.id, Exam.teacher_name, Exam.batch_id, Exam.title, Exam.subject, Exam.chapter,
        Exam.class_name, Exam.copy_group, Exam.test_type, Exam.total_marks, Exam.q_count,
        Exam.scheduled_at, Exam.duration_min,
        (Exam.q_pdf != "").label("pdf")).filter(
        Exam.id.in_(chosen), Exam.teacher_id == teacher.id, Exam.is_active.is_(True),
        Exam.archive_gen_id.is_(None),
        Exam.test_type.in_(["subjective", "mcq"] if manual else ["subjective"])
    ).order_by(Exam.id), lock)
    if len(exams) != len(chosen):
        raise HTTPException(404, "Select one of your active tests.")
    boards = ep.board_ids(db, chosen)
    if len({(_exam_sig(e), e.test_type, e.total_marks, ep.group(e, e.id in boards)) for e in exams}) != 1:
        invalid("Select copies of the same test.")
    return exams


def _paper(db, exams, count=0, lock=False, *, manual=False):
    """A PDF stores one instruction, not one question. Never infer marks from it,
    the number of pages, or the student's attempted/skipped lists."""
    ex = exams[0]
    if not ex.total_marks or ex.total_marks < 1:
        invalid("Set a positive test total first.")
    copies = {e.id for e in exams}
    if any(bool(e.pdf) != bool(ex.pdf) for e in exams):
        invalid("These copies use different papers. Choose a single test.")
    limits = []
    if ex.pdf:
        counts = {e.q_count for e in exams if e.q_count}
        if len(counts) > 1:
            invalid("These copies have different question counts. Choose a single test.")
        # Lock the same exams in ascending order before either publishing path
        # reads this rubric. Inspect one marked script per copy, skipping old
        # paper-wide grades. Only a single numbered question 1 is ambiguous.
        saved = _read(db.query(ExamAttempt.exam_id, ExamAttempt.id)
                      .join(ExamResult, ExamResult.attempt_id == ExamAttempt.id)
                      .filter(ExamAttempt.exam_id.in_(copies), ExamAttempt.status == "graded",
                              ExamResult.q_no == 2)
                      .order_by(ExamAttempt.exam_id, ExamAttempt.id), lock)
        first = {}
        for eid, aid in saved:
            first.setdefault(eid, aid)
        if first:
            rows = _read(db.query(ExamResult.attempt_id, ExamResult.q_no, ExamResult.max_marks)
                         .filter(ExamResult.attempt_id.in_(list(first.values())))
                         .order_by(ExamResult.attempt_id, ExamResult.q_no), lock)
            by_attempt = defaultdict(list)
            for row in rows:
                by_attempt[row.attempt_id].append((row.q_no, row.max_marks))
            limits = [mx for _, mx in by_attempt[next(iter(first.values()))]]
            if any(data != list(enumerate(limits, 1)) for data in by_attempt.values()):
                invalid("Existing PDF grades use different marks or question numbers. Check the selected copies.")
        n = next(iter(counts), 0) or len(limits) or count
        if not n:
            if manual:
                return 0, []
            raise HTTPException(409, "Enter the number of questions on this PDF before downloading.")
        if n == 1 and not limits:
            limits = [ex.total_marks]
    else:
        data = defaultdict(list)
        qs = _read(db.query(ExamQuestion.exam_id, ExamQuestion.q_no, ExamQuestion.max_marks)
                   .filter(ExamQuestion.exam_id.in_(copies))
                   .order_by(ExamQuestion.exam_id, ExamQuestion.q_no), lock)
        for q in qs:
            data[q.exam_id].append((q.q_no, q.max_marks))
        limits = [mx for _, mx in data[ex.id]]
        n = len(limits)
        if any(data[e.id] != list(enumerate(limits, 1)) for e in exams):
            invalid("Question numbers or marks differ across papers. Choose a single batch.")
    if manual and not ex.pdf:
        if not n or any(not v or v < 1 for v in limits):
            invalid("Review the marks for the test questions first.")
        return n, limits
    if n < 1 or n > MAX_Q or n > ex.total_marks:
        invalid("Check the question count and test total. Use 1–500 questions with whole-number maximum marks.")
    if limits and (len(limits) != n or any(not v or v < 1 for v in limits)
                   or sum(limits) != ex.total_marks):
        invalid("The question maximums do not match this test. Check the paper and total marks.")
    return n, limits


def _save_count(db, exams, n):
    # A previously unknown question count becomes authoritative only after
    # successful publication. This update rolls back with marks and notifications.
    missing = [e.id for e in exams if e.pdf and not e.q_count]
    if missing:
        changed = db.query(Exam).filter(Exam.id.in_(missing),
            (Exam.q_count.is_(None) | (Exam.q_count == 0))).update(
                {Exam.q_count: n}, synchronize_session=False)
        if changed != len(missing):
            raise HTTPException(409, "The question count changed. Review the paper again.")


def _scope(db, teacher, ids, batch, count, lock=False):
    group = exams = _copies(db, teacher, ids, lock)
    # Results combines copies with the same displayed batch and session.
    # Limit label lookup to the teacher's already authorised copies. A missing
    # batch must never inherit the fallback "All students" label as its scope.
    assigned = {e.batch_id for e in exams if e.batch_id}
    bmap = {b.id: (b.name or "", b.session or "") for b in db.query(
        Batch.id, Batch.name, Batch.session).filter(Batch.id.in_(assigned))}
    if batch == -1:
        exams = [e for e in exams if not e.batch_id]
    elif batch:
        if batch not in assigned:
            invalid("This test is not assigned to the selected batch.")
        exams = [e for e in exams if e.batch_id == batch or (
            batch in bmap and e.batch_id in bmap and
            _blabel_from(e.batch_id, bmap) == _blabel_from(batch, bmap))]
    if not exams:
        invalid("This test is not assigned to the selected batch.")
    ex = exams[0]
    copies = {e.id: e for e in exams}
    # Use marked sibling copies for batch-filtered workbooks too. Keep the
    # roster and any changes restricted to the selected batch.
    shared = (ex.pdf and all(e.pdf for e in group)
              and len({e.q_count for e in group if e.q_count}) <= 1)
    n, limits = _paper(db, group if shared else exams, count, lock)
    # Match the same submission the student sees. Never publish a stale or replaced attempt.
    rows = _read(db.query(ExamAttempt.id, ExamAttempt.student_id, ExamAttempt.exam_id,
                          ExamAttempt.student_name, ExamAttempt.submitted_at, ExamAttempt.status,
                          ExamAttempt.reupload_allowed, (ExamAttempt.answer_image_b64 != "").label("sheet"),
                          User.id.label("recipient"), User.user_id.label("code"), User.name)
                 .join(StudentProfile, StudentProfile.id == ExamAttempt.student_id)
                 .join(User, User.id == StudentProfile.user_id)
                 .filter(ExamAttempt.exam_id.in_(copies))
                 .order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()), lock)
    roster, seen = {}, set()
    for a in rows:
        key = (a.exam_id, a.student_id)
        if key in seen:
            continue
        seen.add(key)
        if (a.status not in ("pending", "grading", "marking") or a.reupload_allowed
                or not a.sheet or not a.submitted_at):
            continue
        label = _blabel_from(copies[a.exam_id].batch_id, bmap)
        identity = [a.student_name or a.name, a.code, label, a.id, a.exam_id,
                    a.submitted_at.isoformat()]
        roster[a.id] = (identity, a)
    tag = "ET21 / " + ",".join(str(i) for i in copies) + f" / {n} questions / {ex.total_marks} marks"
    return copies, roster, limits or [None] * n, tag


def _template(exam, roster, limits, tag):
    book = Workbook()
    s = book.active
    s.title = "Marks"
    s.sheet_view.showGridLines = False
    s.freeze_panes = "D9"
    end = col(FIRST_Q + len(limits) - 1)
    caps = bool(limits[0])
    navy, teal, blue = "112E44", "08796D", "1A5197"
    for i, w in enumerate([3, 28, 17, 33, 14, 11, 29, 12, 33] + [8]*len(limits), 1):
        s.column_dimensions[col(i)].width = w
    for row in range(1, 9 + len(roster)):
        s.row_dimensions[row].height = 19

    def cell(row, c, v, bg=None, color=navy, bold=False, size=10, num=False, formula=False):
        x = s.cell(row, c)
        x.value = v
        if isinstance(v, str) and not formula:
            x.data_type = "s"  # student names, titles, etc. are never executable spreadsheet formulas
        x.font = Font(name="Helvetica Neue", size=size, color=color, bold=bold)
        x.alignment = Alignment(horizontal="right" if num else "left", vertical="center", indent=1)
        if bg:
            x.fill = PatternFill("solid", fgColor=bg)
        if num:
            x.number_format = "0.00" if row > 8 and c >= 8 else "0"

    s.row_dimensions[2].height = 25
    cell(2, 2, f"Exam Tutor   /   {exam.title or exam.subject}", bold=True, size=14)
    note = "Question limits are fixed." if caps else f"Enter whole-number limits in row 8 totalling {exam.total_marks}."
    cell(3, 2, f"{note}   Fill every mark for each student you grade. Use 0 for no credit.", color=teal, bold=True)
    cell(5, 2, "Skip a student by leaving all their marks and feedback blank. Keep the roster, headers and test reference unchanged.")
    cell(6, 2, tag, color="54697F")
    for i, name in enumerate(HEADERS + [f"Q{i}" for i in range(1, len(limits)+1)], 2):
        cell(7, i, name, navy, "FFFFFF", True, num=i in (5, 6, 8) or i >= FIRST_Q)
    for c in range(2, FIRST_Q):
        cell(8, c, {2: "Max marks", 7: len(limits), 8: f"=SUM(J8:{end}8)"}.get(c),
             "DCF5EF", teal, True, num=c in (7, 8), formula=c == 8)
    for c, mx in enumerate(limits, FIRST_Q):
        cell(8, c, mx, "DCF5EF" if caps else "FFE3AC", teal if caps else blue, True, num=True)
    for row, (identity, _) in enumerate(roster.values(), 9):
        for c, v in enumerate(identity, 2):
            cell(row, c, v, "F2F6FA" if row % 2 == 0 else "FFFFFF", num=c in (5, 6))
        area = f"J{row}:{end}{row}"
        cell(row, 8, f'=IF(COUNT({area})={len(limits)},SUM({area}),"")',
             "E3F6F0", teal, True, num=True, formula=True)
        for c in range(9, FIRST_Q + len(limits)):
            cell(row, c, None, "FFF4D9" if row % 2 else "FFEFCA", blue, num=c >= FIRST_Q)
    dv = DataValidation(type="decimal", operator="between", formula1="0", formula2="J$8", allow_blank=True)
    dv.showErrorMessage = True
    dv.error = "Enter a score from 0 to the question maximum in row 8."
    s.add_data_validation(dv)
    dv.add(f"J9:{end}{8+len(roster)}")
    if not caps:
        cap = DataValidation(type="whole", operator="between", formula1="1",
                             formula2=str(exam.total_marks), allow_blank=True)
        cap.showErrorMessage = True
        cap.error = "Enter a positive whole-number maximum."
        s.add_data_validation(cap)
        cap.add(f"J8:{end}8")
    s.print_title_rows = "1:8"
    s.print_title_cols = "A:C"
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


@router.get("/template")
def template(ids: str, batch: int = 0, count: int = 0, db: Session = Depends(get_db),
             current_user=Depends(get_teacher)):
    teacher = get_teacher_profile(current_user, db)
    exams, roster, limits, tag = _scope(db, teacher, ids, batch, count)
    if not roster:
        raise HTTPException(400, "No ungraded answer sheets here. Open re-upload requests are excluded.")
    if len(roster) > MAX_ROWS or (len(roster)+8)*(len(limits)+9) > MAX_CELLS:
        invalid("Too many cells. Choose one batch in Results and try again.")
    ex = next(iter(exams.values()))
    return Response(_template(ex, roster, limits, tag), media_type=MIME, headers={
        "Content-Disposition": f'attachment; filename="Exam-{ex.id}-marks.xlsx"',
        "Cache-Control": "private, no-store", "X-Question-Limits": "known" if limits[0] else "needed"})


def _rows(raw):
    """Bound the uncompressed workbook before parsing. Do not evaluate formula values."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            entries = z.infolist()
            if len(entries) > 100 or sum(e.file_size for e in entries) > 24 * 1024**2:
                invalid("The workbook is too large. Use the original template for one batch.")
            for e in entries:
                name = e.filename.lower()
                if (e.flag_bits & 1 or "vbaproject" in name or "externallinks/" in name
                        or "embeddings/" in name or name.endswith(".bin")):
                    invalid("Use an unencrypted .xlsx with no macros, objects or external workbooks.")
                if not name.endswith((".xml", ".rels")):
                    continue
                xml = z.read(e)
                if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper() or b"\0" in xml:
                    invalid("Unsupported workbook format. Use the original .xlsx template.")
                if name.startswith("xl/worksheets/") and re.search(rb'\bhidden\s*=\s*["\'](?:1|true)["\']', xml):
                    invalid("Show all hidden rows and columns before uploading marks.")
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        try:
            if wb.sheetnames != ["Marks"] or wb.active.sheet_state != "visible":
                invalid("Use the original workbook with one visible sheet named Marks.")
            s = wb["Marks"]
            s.reset_dimensions()
            rows = []
            used = 0
            for i, record in enumerate(s.iter_rows(), 1):
                used += len(record)
                if i > MAX_ROWS + 8 or len(record) > MAX_Q + 9 or used > MAX_CELLS:
                    invalid("Check for extra rows or columns, or import one batch at a time.")
                if i >= 6:
                    for j, x in enumerate(record, 1):
                        if x.data_type in ("f", "e") and not (j == 8 and i >= 8):
                            invalid(f"{col(j)}{i} must contain a plain value, not a formula or error.")
                rows.append([x.value for x in record])
            if len(rows) < 9 or len(rows[7]) < FIRST_Q:
                invalid("Use the template from this test and fill at least one student row.")
            return rows
        finally:
            wb.close()
    except HTTPException:
        raise
    except Exception:
        invalid("Cannot read this workbook. Download a fresh template and save as .xlsx.")


def _number(v, mx, integer=False):
    if type(v) not in (int, float, str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", str(v).strip()):
        return None
    d = Decimal(str(v).strip())
    if d > mx or d < 0 or (integer and (d < 1 or d != int(d))):
        return None
    return int(d) if integer else d


def _manual_context(db, teacher, attempt_id, ids, lock=False):
    """Read the actual submission, never the first test on a grouped results card."""
    target = db.query(ExamAttempt.exam_id, ExamAttempt.student_id).join(
        Exam, Exam.id == ExamAttempt.exam_id).filter(
        ExamAttempt.id == attempt_id, Exam.teacher_id == teacher.id).first()
    if not target:
        raise HTTPException(404, "Submission not found in your tests.")
    group = _copies(db, teacher, str(target.exam_id) if ids == "" else ids, lock, manual=True)
    ex = next((e for e in group if e.id == target.exam_id), None)
    if ex is None:
        invalid("This submission is not in the selected test.")
    n, limits = _paper(db, group if ex.pdf else [ex], lock=lock, manual=True)
    current = _read(db.query(ExamAttempt, (ExamAttempt.answer_image_b64 != "").label("sheet"))
                    .options(defer(ExamAttempt.answer_image_b64), defer(ExamAttempt.mcq_answers))
                    .filter(ExamAttempt.exam_id == ex.id, ExamAttempt.student_id == target.student_id)
                    .order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()).limit(1), lock)
    if not current or current[0][0].id != attempt_id:
        raise HTTPException(409, "A newer submission is available. Refresh Results.")
    att, has_sheet = current[0]
    if (not att.submitted_at or att.status not in ("pending", "grading", "marking", "graded")
            or (ex.pdf and not has_sheet)):
        raise HTTPException(409, "This submission is not ready for grading.")
    saved = _read(db.query(ExamResult.q_no, ExamResult.marks_awarded,
                           ExamResult.max_marks, ExamResult.remark)
                  .filter(ExamResult.attempt_id == att.id).order_by(ExamResult.q_no), lock)
    legacy = bool(ex.pdf and n != 1 and len(saved) <= 1 and (saved or att.status == "graded"))
    if ex.pdf and saved and not legacy and [(r.q_no, r.max_marks) for r in saved] != list(enumerate(limits, 1)):
        raise HTTPException(409, "This student's saved marks do not match the paper. Check the test first.")
    # Opening the preview changes grading -> marking. That alone does not
    # invalidate a sheet. A different rubric, grade, re-upload or test does.
    state = (teacher.id, tuple(tuple(e) for e in group), att.id, att.student_id,
             att.submitted_at, att.graded_at, bool(att.reupload_allowed),
             att.status == "graded", att.total_awarded, att.verdict, att.overall_feedback,
             n, limits, [tuple(row) for row in saved])
    revision = hashlib.sha256(repr(state).encode()).hexdigest()
    sheet = {
        "attempt_id": att.id, "exam_id": ex.id, "is_pdf": bool(ex.pdf),
        "q_count": n, "total_marks": ex.total_marks, "limits": limits,
        "results": [] if legacy else [
            {"q_no": r.q_no, "marks": r.marks_awarded, "max": r.max_marks,
             "remark": r.remark or ""} for r in saved],
        "legacy_total": att.total_awarded if legacy else None,
        "legacy_remark": (saved[0].remark or "") if legacy and saved else "",
        "total_awarded": att.total_awarded, "feedback": att.overall_feedback or "",
        "verdict": att.verdict or "", "status": att.status, "revision": revision,
        "reupload_allowed": bool(att.reupload_allowed),
    }
    return sheet, ex, att, group


def grading_sheet(db, teacher, attempt_id, ids):
    return _manual_context(db, teacher, attempt_id, ids)[0]


def _plain(value, field, size):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > size or "\x00" in value:
        invalid(f"Enter plain text of up to {size} characters for {field}.")
    return value.strip()


def publish_manual(db, teacher, attempt_id, payload):
    from teacher_routes import _notify_exam_result_t
    sheet, ex, att, group = _manual_context(db, teacher, attempt_id, payload.get("ids", ""), lock=True)
    if sheet["reupload_allowed"]:
        raise HTTPException(409, "A new upload was requested. Wait for the replacement sheet.")
    if (ex.pdf or "revision" in payload) and payload.get("revision") != sheet["revision"]:
        raise HTTPException(409, "The paper or marks changed. Reopen Results before saving.")
    rows = payload.get("results")
    if not isinstance(rows, list) or not rows or (ex.pdf and len(rows) > MAX_Q):
        invalid("Complete all questions before saving. PDF tests support 1–500 questions.")
    n = sheet["q_count"] or len(rows)
    if len(rows) != n:
        invalid(f"Enter marks for all {n} questions. Use 0 for no credit.")
    entries, total, maximum = {}, Decimal(0), 0
    for row in rows:
        i = _number(row.get("q_no"), n, integer=True) if isinstance(row, dict) else None
        if i is None or i in entries:
            invalid(f"Include each question from 1 to {n} exactly once.")
        fixed = sheet["limits"][i-1] if sheet["limits"] else None
        mx = _number(row.get("max", fixed), ex.total_marks, integer=True)
        if mx is None or (fixed is not None and mx != fixed):
            invalid(f"Check the maximum for Q{i}. " + (
                f"The saved maximum is {fixed}." if fixed else "Enter a positive whole number."))
        score = _number(row.get("marks"), mx)
        if score is None:
            invalid(f"Enter 0–{mx} marks for Q{i}, with up to two decimal places.")
        maximum += mx
        total += score
        entries[i] = dict(attempt_id=att.id, q_no=i, max_marks=mx, marks_awarded=float(score),
                          remark=_plain(row.get("remark"), f"Q{i} feedback", 4000))
    if ex.pdf and maximum != ex.total_marks:
        invalid(f"Question maximums add up to {maximum}. This paper requires {ex.total_marks} marks.")
    feedback = _plain(payload.get("feedback"), "overall feedback", 10000)
    verdict = _plain(payload.get("verdict"), "verdict", 40) or _exam_verdict_t(total, ex.total_marks)
    student = att.student_id
    try:
        if ex.pdf:
            _save_count(db, group, n)
        db.query(ExamResult).filter(ExamResult.attempt_id == att.id).delete(synchronize_session=False)
        db.bulk_insert_mappings(ExamResult, [entries[i] for i in range(1, n+1)])
        att.total_awarded = float(total)
        att.status = "graded"
        att.graded_at = datetime.now(timezone.utc).replace(tzinfo=None)
        att.verdict = verdict
        att.overall_feedback = feedback or f"Checked by {ex.teacher_name or 'your teacher'}."
        _notify_exam_result_t(db, att, ex)
        db.commit()
    except Exception:
        db.rollback()
        raise
    try:
        from student_routes import _expire_exam_progress
        _expire_exam_progress(student)
    except Exception:
        log.exception("Could not invalidate cached progress after manual grading")
    return {"status": "graded", "total_awarded": float(total), "verdict": verdict, "q_count": n}


def _plan(rows, exams, roster, limits, tag):
    exam = next(iter(exams.values()))
    n = len(limits)
    if len(rows[5]) < 2 or rows[5][1] != tag:
        invalid("This file belongs to another test or batch selection. Download its current template.")
    if rows[6][1:] != HEADERS + [f"Q{i}" for i in range(1, n+1)]:
        invalid("The row 7 headers changed. Keep the exact question order in the downloaded file.")
    if rows[7][6] != n or len(rows[7]) > n + 9:
        invalid("The question count has changed. Download the template again.")
    maxima = []
    for i, fixed in enumerate(limits):
        j = i + FIRST_Q
        v = rows[7][j-1] if j <= len(rows[7]) else None
        mx = _number(v, exam.total_marks, integer=True)
        if fixed and mx != fixed:
            invalid(f"{col(j)}8 must stay at {fixed}, the saved maximum for Q{i+1}.")
        if mx is None:
            invalid(f"{col(j)}8 needs a positive whole-number maximum for Q{i+1}. Fill row 8 first.")
        maxima.append(mx)
    if sum(maxima) != exam.total_marks:
        invalid(f"Row 8 adds up to {sum(maxima)}. The paper requires {exam.total_marks} marks.")
    seen, errors, plan = set(), [], []
    for number, cells in enumerate(rows[8:], 9):
        if len(errors) >= 25:
            break
        if len(cells) > n + 9 or (cells and cells[0] is not None):
            errors.append(f"Row {number} has cells outside the template.")
            continue
        cells += [None] * (n + 9 - len(cells))
        identity = cells[1:7]
        remark, scores = cells[8], cells[9:]
        attempt_id = cells[4]
        if type(attempt_id) is int:
            if attempt_id in seen:
                errors.append(f"Row {number} repeats submission {attempt_id}. Keep one row per submission.")
                continue
            seen.add(attempt_id)
        if all(v is None or v == "" for v in scores) and remark in (None, ""):
            continue
        if type(attempt_id) is not int or attempt_id not in roster:
            errors.append(f"Row {number} is not pending in this selection. Refresh Results and get a new template.")
            continue
        expected, att = roster[attempt_id]
        if identity != expected:
            errors.append(f"Row {number} has a changed student, batch or submission. Restore columns B–G.")
            continue
        if remark is not None and (not isinstance(remark, str) or len(remark) > 1000):
            errors.append(f"I{number} requires plain feedback up to 1,000 characters.")
            continue
        points = []
        for i, (v, mx) in enumerate(zip(scores, maxima)):
            d = _number(v, mx)
            if d is None:
                errors.append(f"{col(i+FIRST_Q)}{number} · {identity[0]} · Q{i+1} needs 0–{mx} marks, up to two decimals. Enter 0 for no credit.")
                break
            points.append(d)
        else:
            plan.append((att, {"row": number, "student": identity[0], "code": identity[1],
                               "batch": identity[2], "attempt_id": att.id,
                               "total": float(sum(points)), "scores": list(map(float, points)),
                               "feedback": (remark or "").strip()}))
    if errors:
        invalid({"message": "Correct the highlighted rows and upload again. Nothing was saved.",
                 "errors": errors})
    if not plan:
        invalid("Enter marks for at least one student. Include 0 for every unanswered question.")
    return maxima, plan


@router.post("/import")
def import_marks(ids: str, batch: int = 0, file: UploadFile = File(...), confirm: str = Form(""),
                 db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    teacher = get_teacher_profile(current_user, db)
    if not (file.filename or "").lower().endswith(".xlsx"):
        invalid("Choose an Excel .xlsx file downloaded from this test.")
    raw = file.file.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        invalid("Workbooks must be 5 MB or smaller.")
    rows = _rows(raw)
    count = _number(rows[7][6], MAX_Q, integer=True) or 0
    exams, roster, limits, tag = _scope(db, teacher, ids, batch, count, lock=bool(confirm))
    maxima, plan = _plan(rows, exams, roster, limits, tag)
    # Bind the second upload to the reviewed file, audience and current submissions.
    receipt = hashlib.sha256(raw + repr((teacher.id, tag, maxima,
        [(a.id, a.student_id, a.recipient, a.submitted_at) for a, _ in plan])).encode()).hexdigest()
    if not confirm:
        return {"preview": receipt, "title": next(iter(exams.values())).title,
                "total_marks": sum(maxima), "maxima": maxima, "rows": [d for _, d in plan]}
    if confirm != receipt:
        raise HTTPException(409, "The file or audience changed. Review the workbook again.")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        _save_count(db, exams.values(), len(maxima))
        for a, d in plan:
            ex = exams[a.exam_id]
            score = d["total"]
            changed = db.query(ExamAttempt).filter(
                ExamAttempt.id == a.id, ExamAttempt.exam_id == ex.id,
                # The locked selection and receipt already bind submitted_at. Rebinding
                # it here would fail on SQLite's second-precision server timestamps.
                ExamAttempt.student_id == a.student_id,
                ExamAttempt.status.in_(["pending", "grading", "marking"]), ExamAttempt.reupload_allowed.isnot(True)
            ).update(dict(graded_at=now, status="graded", total_awarded=score,
                          verdict=_exam_verdict_t(score, ex.total_marks),
                          overall_feedback=d["feedback"] or f"Checked by {ex.teacher_name or 'your teacher'}."),
                     synchronize_session=False)
            if changed != 1:
                raise HTTPException(409, "A submission changed. Refresh Results and review again.")
            db.query(ExamResult).filter(ExamResult.attempt_id == a.id).delete(synchronize_session=False)
            db.bulk_insert_mappings(ExamResult, [
                dict(attempt_id=a.id, q_no=i, marks_awarded=mk, max_marks=mx, remark="")
                for i, (mk, mx) in enumerate(zip(d["scores"], maxima), 1)])
            db.add(Notification(user_id=a.recipient, title=f"Result ready: {ex.title or 'Test'}"[:200],
                                message=f"You scored {score:g}/{ex.total_marks}. Open Tests for your question-wise marks and feedback.",
                                notif_type="exam_result"))
        db.commit()
    except Exception:
        db.rollback()
        raise
    try:
        from student_routes import _expire_exam_progress
        for a, _ in plan:
            _expire_exam_progress(a.student_id)
    except Exception:
        log.exception("Could not invalidate cached progress after grading")
    return {"published": len(plan), "attempt_ids": [a.id for a, _ in plan]}

