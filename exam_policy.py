"""Schedule rules for Exam Tutor. All times here are IST wall times (like Exam.scheduled_at)."""
from datetime import timedelta, timezone
from math import ceil
from sqlalchemy import Column, DateTime, Integer, String
from fastapi import HTTPException
from database import Base

IST = timezone(timedelta(hours=5, minutes=30))

class SchedulePolicy(Base):
    __tablename__ = 'exam_schedule_policy'
    exam_id = Column(Integer, primary_key=True, autoincrement=False)
    mode = Column(String(20), nullable=False)

class SubmissionTiming(Base):
    __tablename__ = 'exam_submission_timing'
    attempt_id = Column(Integer, primary_key=True, autoincrement=False)
    exam_id = Column(Integer, index=True, nullable=False)
    student_id = Column(Integer, nullable=False)
    due_at = Column(DateTime, nullable=False)
    received_at = Column(DateTime, nullable=False)
    late_seconds = Column(Integer, nullable=False)

def policy(db, exam):
    return db.query(SchedulePolicy.mode).filter_by(exam_id=exam.id).scalar() or 'competitive'

def is_boards(db, exam):
    return policy(db, exam) == 'boards'

def board_ids(db, ids):
    return {i for i, in db.query(SchedulePolicy.exam_id).filter(
        SchedulePolicy.mode == 'boards', SchedulePolicy.exam_id.in_(list(ids)))}

def late_map(db, ids):
    return dict(db.query(SubmissionTiming.attempt_id, SubmissionTiming.late_seconds)
                .filter(SubmissionTiming.attempt_id.in_(list(ids))).all())

def set_mode(db, exam, value, new=False):
    from models import ExamAttempt, ExamSession, PublicExamSession, PublicExamAttempt
    old = 'competitive' if new else policy(db, exam)
    mode = value.strip().lower() if isinstance(value, str) and value.strip() else old
    if mode not in ('competitive', 'boards'):
        raise HTTPException(422, 'Choose Competitive or Boards.')
    if mode == 'boards' and (not exam.scheduled_at or not (exam.duration_min or 0) > 0):
        raise HTTPException(422, 'Boards requires a scheduled start (IST) and a positive duration.')
    if not new and mode != old:
        if any(db.query(table.id).filter(table.exam_id == exam.id).first()
               for table in (ExamAttempt, ExamSession, PublicExamSession, PublicExamAttempt)):
            raise HTTPException(409, 'This test has attempts or open sessions. Copy it as a new test to change mode.')
        if mode == 'boards':
            from models import ist_now
            from sqlalchemy import inspect
            prev = inspect(exam).attrs
            dates, mins = prev.scheduled_at.history.deleted, prev.duration_min.history.deleted
            start = dates[0] if dates else exam.scheduled_at
            if start and start + timedelta(minutes=(mins[0] if mins else exam.duration_min) or 60) <= ist_now():
                raise HTTPException(409, 'Solutions have already opened. Create a separate copy for Boards.')
    if mode != old:
        db.merge(SchedulePolicy(exam_id=exam.id, mode=mode))
    return mode

def due(exam):
    return exam.scheduled_at + timedelta(minutes=exam.duration_min or 60) if exam.scheduled_at else None

def delay(exam, now):
    end = due(exam)
    return max(0, ceil((now-end).total_seconds())) if end else 0

def record(db, exam, attempt, now, boards):
    if not boards:
        return 0
    seconds = delay(exam, now)
    db.add(SubmissionTiming(attempt_id=attempt.id, exam_id=exam.id,
                            student_id=attempt.student_id, due_at=due(exam),
                            received_at=now, late_seconds=seconds))
    return seconds

def ms(now):
    return int(now.replace(tzinfo=IST).timestamp()*1000)

def group(exam, boards):
    return ('|boards|' + str(exam.scheduled_at) + '|' + str(exam.duration_min)) if boards else ''

