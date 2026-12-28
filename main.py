import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

from database import engine, Base
from sqlalchemy import text
import models  # triggers model registration
import category_models  # category workspace tables (additive, Phase 3)
import support_models   # complaints & feedback tables (additive)
import support_routes   # complaints & feedback API (additive)
import auth_routes
import teacher_routes
import admin_routes
import student_routes
# Register the additive faculty tables before create_all. A partial file upload
# must leave login and the existing teacher directory available.
try:
    import faculty_routes
except ModuleNotFoundError as exc:
    if exc.name != "faculty_routes":
        raise
    faculty_routes = None
    print("Faculty messaging disabled: faculty_routes.py is missing.")
import ext_materials
import syllabus_routes
import video_tasks
# Production ecosystem (v-prod)
import production_routes
import editor_routes
import youtuber_routes
import graphics_routes
import public_routes   # public shareable MCQ tests (Google-Form style)
import translation_routes
import category_routes  # category workspace API (Phase 4)
import homework_models  # Homework Checker tables (register before create_all)
import homework_routes  # Homework Checker (student <-> teacher)
import service_chat_models  # MVS Services Chat tables (register before create_all)
import service_chat_routes  # MVS Services Chat (student <-> admin)
import push_models  # Web Push subscription table (register before create_all)
import push_routes  # Web Push subscribe/unsubscribe
import sales_models  # Sales Intelligence tables (register before create_all)
import sales_routes  # Sales Intelligence (Admin-only sales analytics/import)

load_dotenv()

# ===== CREATE TABLES (startup-resilient) =====
# v166: agar DB ek pal ke liye busy/slow ho (pool pressure), create_all startup ko
# crash NAHI karega — warna Railway healthcheck fail ho jaata hai aur naya deploy hi
# live nahi ho paata. Tables pehle se bani hain, isliye fail hone par bhi app start
# hone do; DB free hote hi normal chalega.
import time as _boot_time
_faculty_ready = False
for _boot_try in range(3):
    try:
        Base.metadata.create_all(bind=engine)
        _faculty_ready = bool(faculty_routes and hasattr(student_routes, "faculty_api")
                              and hasattr(admin_routes, "faculty_api"))
        break
    except Exception as _boot_err:
        try:
            print("create_all attempt", _boot_try + 1, "failed:", str(_boot_err)[:200])
        except Exception:
            pass
        if _boot_try < 2:
            _boot_time.sleep(3)

# ===== LIGHTWEIGHT MIGRATIONS (add new columns to existing tables) =====
def ensure_columns():
    stmts = [
        # "Logout all devices": per-user token version; bumping invalidates every existing token
        "ALTER TABLE users ADD COLUMN token_version INT DEFAULT 0",
        # Same-time grouped report: sister batch-entries ko primary ka mirror mark karne ke liye
        "ALTER TABLE timetable_entries ADD COLUMN mirror_of_id INTEGER NULL",
        # Batch Restart (archive generations): content ko hide/restore karne ke liye archive_gen_id
        "ALTER TABLE timetable_entries ADD COLUMN archive_gen_id INTEGER NULL",
        # Live events ko ek specific batch ke students ko target karne ke liye (optional)
        "ALTER TABLE live_events ADD COLUMN target_batch_id INTEGER NULL",
        "ALTER TABLE dpp_packs ADD COLUMN archive_gen_id INTEGER NULL",
        "ALTER TABLE materials ADD COLUMN archive_gen_id INTEGER NULL",
        "ALTER TABLE exams ADD COLUMN archive_gen_id INTEGER NULL",
        "CREATE INDEX ix_tt_archgen ON timetable_entries (archive_gen_id)",
        "CREATE INDEX ix_dpp_archgen ON dpp_packs (archive_gen_id)",
        "CREATE INDEX ix_mat_archgen ON materials (archive_gen_id)",
        "CREATE INDEX ix_exam_archgen ON exams (archive_gen_id)",
        # doubt thread replies me optional image/file attachment (admin/teacher/student)
        "ALTER TABLE doubt_responses ADD COLUMN attach_key TEXT",
        "ALTER TABLE doubt_responses ADD COLUMN attach_mime VARCHAR(100)",
        "ALTER TABLE doubt_responses ADD COLUMN attach_name VARCHAR(255)",
        # crash-course multi-chapter (" | " join) VARCHAR(200) me fit nahi hota -> TEXT
        "ALTER TABLE timetable_entries MODIFY COLUMN chapter TEXT",
        "ALTER TABLE timetable_entries MODIFY COLUMN topic_covered TEXT",
        # SAME fix for materials: teacher crash-course report me chapter/part multi-topic
        # (" | " join) VARCHAR(200) overflow -> error 1406 -> report submit fail. Widen to TEXT.
        "ALTER TABLE materials MODIFY COLUMN chapter TEXT",
        "ALTER TABLE materials MODIFY COLUMN part TEXT",
        "ALTER TABLE materials MODIFY COLUMN title VARCHAR(400)",
        "ALTER TABLE materials MODIFY COLUMN filename VARCHAR(400)",
        # exam draft auto-save: bilingual 200-MCQ draft JSON (Hindi = 3 bytes/char) 64KB TEXT
        # me fit nahi hota -> error 1406 "Data too long for column 'data'". LONGTEXT karo.
        "ALTER TABLE exam_drafts MODIFY COLUMN data LONGTEXT",
        "ALTER TABLE student_profiles ADD COLUMN plain_password VARCHAR(255)",
        "ALTER TABLE teacher_profiles ADD COLUMN plain_password VARCHAR(255)",
        "ALTER TABLE teacher_profiles ADD COLUMN payout_passcode VARCHAR(255)",
        "ALTER TABLE teacher_profiles ADD COLUMN letter_accept_version INTEGER DEFAULT 0",
        "ALTER TABLE teacher_profiles ADD COLUMN passcode_reset_pending BOOLEAN DEFAULT FALSE",
        "ALTER TABLE teacher_profiles ADD COLUMN letter_remark TEXT",
        "ALTER TABLE teacher_profiles ADD COLUMN letter_remark_status VARCHAR(20)",
        "ALTER TABLE teacher_profiles ADD COLUMN letter_remark_reply TEXT",
        "ALTER TABLE teacher_profiles ADD COLUMN letter_remark_at DATETIME",
        "ALTER TABLE teacher_profiles ADD COLUMN feature_overrides TEXT",
        "ALTER TABLE video_task_chapters ADD COLUMN changed_at DATETIME",
        "ALTER TABLE video_tasks ADD COLUMN deadline_req DATETIME",
        "ALTER TABLE video_tasks ADD COLUMN deadline_req_reason VARCHAR(400)",
        "ALTER TABLE video_tasks ADD COLUMN deadline_req_status VARCHAR(20)",
        "ALTER TABLE video_tasks ADD COLUMN quality_rating INTEGER",
        "ALTER TABLE video_tasks ADD COLUMN quality_note VARCHAR(400)",
        "ALTER TABLE video_tasks ADD COLUMN remarks_audience VARCHAR(10)",
        "ALTER TABLE production_staff_profiles ADD COLUMN rank1_since DATETIME",
        "ALTER TABLE production_staff_profiles ADD COLUMN rank_appreciated_at DATETIME",
        "ALTER TABLE graphics_tasks ADD COLUMN drive_link VARCHAR(600)",
        "ALTER TABLE graphics_tasks ADD COLUMN deadline DATETIME",
        "ALTER TABLE graphics_tasks ADD COLUMN priority VARCHAR(12)",
        "ALTER TABLE graphics_tasks ADD COLUMN quality_rating INTEGER",
        "ALTER TABLE graphics_tasks ADD COLUMN quality_note VARCHAR(400)",
        "ALTER TABLE video_tasks ADD COLUMN quality_dims TEXT",
        "ALTER TABLE video_tasks ADD COLUMN ontime_appreciated BOOLEAN DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN description TEXT",
        "ALTER TABLE video_tasks ADD COLUMN thumbnail_required BOOLEAN DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN no_resubmit BOOLEAN DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN reference_video TEXT",
        "ALTER TABLE student_profiles ADD COLUMN class_level VARCHAR(5)",
        "ALTER TABLE timetable_entries ADD COLUMN time_text VARCHAR(40)",
        "ALTER TABLE timetable_entries ADD COLUMN entry_type VARCHAR(20)",
        "ALTER TABLE teacher_profiles ADD COLUMN gender VARCHAR(10)",
        "ALTER TABLE teacher_profiles ADD COLUMN subject_classes JSON",
        "ALTER TABLE materials ADD COLUMN category VARCHAR(60)",
        "ALTER TABLE materials ADD COLUMN marks VARCHAR(20)",
        "ALTER TABLE timetable_entries ADD COLUMN status VARCHAR(20)",
        "ALTER TABLE doubts ADD COLUMN image_b64 LONGTEXT",
        "ALTER TABLE teacher_profiles ADD COLUMN phone VARCHAR(15)",
        "ALTER TABLE teacher_profiles ADD COLUMN photo_b64 LONGTEXT",
        "ALTER TABLE student_profiles ADD COLUMN photo_b64 LONGTEXT",
        "ALTER TABLE student_profiles ADD COLUMN batch_name VARCHAR(160)",
        "ALTER TABLE student_profiles ADD COLUMN email VARCHAR(160)",
        "ALTER TABLE materials ADD COLUMN medium VARCHAR(20)",
        "ALTER TABLE materials ADD COLUMN is_global BOOLEAN DEFAULT 0",
        "ALTER TABLE materials ADD COLUMN external_link VARCHAR(500)",
        "ALTER TABLE timetable_entries ADD COLUMN completed BOOLEAN DEFAULT 0",
        "ALTER TABLE timetable_entries ADD COLUMN completed_at DATETIME",
        "ALTER TABLE timetable_entries ADD COLUMN topic_covered VARCHAR(300)",
        "ALTER TABLE timetable_entries ADD COLUMN start_time VARCHAR(20)",
        "ALTER TABLE timetable_entries ADD COLUMN end_time VARCHAR(20)",
        "ALTER TABLE timetable_entries ADD COLUMN homework TEXT",
        "ALTER TABLE timetable_entries ADD COLUMN dpp_given BOOLEAN DEFAULT 0",
        "ALTER TABLE timetable_entries ADD COLUMN remarks TEXT",
        "ALTER TABLE materials ADD COLUMN approval_status VARCHAR(20) DEFAULT 'approved'",
        "ALTER TABLE student_profiles ADD COLUMN last_seen DATETIME",
        "ALTER TABLE student_profiles ADD COLUMN session_start DATETIME",
        "ALTER TABLE exam_questions ADD COLUMN image_b64 LONGTEXT",
        "ALTER TABLE exam_questions MODIFY COLUMN correct_option VARCHAR(255)",
        "ALTER TABLE exams ADD COLUMN medium VARCHAR(20)",
        "ALTER TABLE exam_questions ADD COLUMN question_text_hi TEXT",
        "ALTER TABLE video_task_chapters ADD COLUMN edit_status VARCHAR(20) DEFAULT ''",
        "ALTER TABLE exam_questions ADD COLUMN model_answer_hi TEXT",
        "ALTER TABLE exam_questions ADD COLUMN options_hi JSON",
        "ALTER TABLE exam_questions ADD COLUMN model_answer_image LONGTEXT",
        "ALTER TABLE exam_questions ADD COLUMN explanation TEXT",
        "ALTER TABLE exam_questions ADD COLUMN explanation_hi TEXT",
        "ALTER TABLE materials ADD COLUMN part VARCHAR(200)",
        "ALTER TABLE available_subjects ADD COLUMN mode VARCHAR(12) DEFAULT 'live'",
        "ALTER TABLE notifications ADD COLUMN link VARCHAR(500)",
        "ALTER TABLE video_tasks MODIFY thumbnail_b64 MEDIUMTEXT",  # MySQL only; SQLite pe skip
        "ALTER TABLE doubts MODIFY topic TEXT",  # v: long student doubt topics overflowed VARCHAR(200)
        # KEY/VALUE settings: live app_settings.value was created long ago as a small VARCHAR
        # (model is Text now, but SQLAlchemy never alters existing columns). Long values like
        # teacher_students_ids (comma-joined ids) / doubt_rate_cfg JSON overflowed it -> MySQL
        # error 1406 "Data too long for column 'value'". Widen so no setting value can overflow.
        "ALTER TABLE app_settings MODIFY value LONGTEXT",
        "ALTER TABLE translation_settings MODIFY value TEXT",
        "ALTER TABLE video_tasks ADD COLUMN video_type VARCHAR(120) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN kind VARCHAR(20) DEFAULT 'normal'",
        "ALTER TABLE video_tasks ADD COLUMN subject VARCHAR(160) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN status_history TEXT",
        "ALTER TABLE video_tasks ADD COLUMN last_link_at DATETIME",
        "ALTER TABLE video_tasks ADD COLUMN admin_seen_at DATETIME",
        "ALTER TABLE video_tasks ADD COLUMN weekly_quota INTEGER DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN weekly_day VARCHAR(12) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN item_source VARCHAR(12) DEFAULT ''",
        "ALTER TABLE student_profiles ADD COLUMN medium VARCHAR(12)",
        "ALTER TABLE doubts ADD COLUMN attach_mime VARCHAR(100)",
        "ALTER TABLE doubts ADD COLUMN attach_name VARCHAR(255)",
        "ALTER TABLE doubts ADD COLUMN audio_b64 LONGTEXT",
        "ALTER TABLE doubts ADD COLUMN answer_audio_b64 LONGTEXT",
        "ALTER TABLE doubts ADD COLUMN answer_attach_b64 LONGTEXT",
        "ALTER TABLE doubts ADD COLUMN answer_attach_mime VARCHAR(100)",
        "ALTER TABLE doubts ADD COLUMN answer_attach_name VARCHAR(255)",
        "ALTER TABLE student_profiles ADD COLUMN source VARCHAR(20) DEFAULT 'mvs_app'",
        "ALTER TABLE student_profiles ADD COLUMN welcome_sent_at DATETIME",
        "ALTER TABLE student_profiles ADD COLUMN login_reminder_at DATETIME",
        "ALTER TABLE student_profiles ADD COLUMN created_at DATETIME",
        "ALTER TABLE exams ADD COLUMN q_pdf LONGTEXT",
        "ALTER TABLE exams ADD COLUMN s_pdf LONGTEXT",
        "ALTER TABLE exams ADD COLUMN q_count INT DEFAULT 0",
        # ---- PERFORMANCE INDEXES (data badhne par queries fast rahein; dobara run par duplicate ignore) ----
        "CREATE INDEX ix_notif_user_read ON notifications (user_id, is_read)",
        "CREATE INDEX ix_notif_user_id2 ON notifications (user_id, id)",
        # Community 'delete for everyone' + broadcast seen-sync: batch_key (cp_<pid>) pe delete/update
        # pehle poori notifications table scan karta tha (40-50s). Index -> turant.
        "CREATE INDEX ix_notif_batch_key ON notifications (batch_key)",
        "CREATE INDEX ix_cpvote_post ON community_poll_votes (post_id)",
        "CREATE INDEX ix_catt_post ON community_attachments (post_id)",
        "CREATE INDEX ix_doubts_teacher_status ON doubts (teacher_id, status)",
        "CREATE INDEX ix_doubts_student ON doubts (student_id)",
        "CREATE INDEX ix_doubts_subject_status ON doubts (subject, status)",
        "CREATE INDEX ix_dresp_doubt ON doubt_responses (doubt_id)",
        "CREATE INDEX ix_sp_lastseen ON student_profiles (last_seen)",
        "CREATE INDEX ix_sp_token ON student_profiles (active_session_token)",
        "CREATE INDEX ix_usess_user_seen ON user_sessions (user_id, last_seen)",
        "CREATE INDEX ix_sbatch_student ON student_batches (student_id)",
        "CREATE INDEX ix_sbatch_batch ON student_batches (batch_id)",
        "CREATE INDEX ix_materials_batch ON materials (batch_id)",
        "CREATE INDEX ix_materials_subject ON materials (subject)",
        "ALTER TABLE timetable_entries ADD COLUMN shift_plan TEXT",
        # ===== Explicit test<->timetable link (teacher connects test to its timetable slot) =====
        "ALTER TABLE timetable_entries ADD COLUMN linked_test_id INTEGER NULL",
        "CREATE INDEX ix_tt_linked_test ON timetable_entries (linked_test_id)",
        # ===== NIOS Syllabus Tracker =====
        "ALTER TABLE student_profiles ADD COLUMN exam_session VARCHAR(30)",
        "ALTER TABLE student_profiles ADD COLUMN study_target VARCHAR(10)",
        "ALTER TABLE student_profiles ADD COLUMN exam_date VARCHAR(20)",
        "ALTER TABLE student_profiles ADD COLUMN exam_stream VARCHAR(4)",
        # ===== v93: doubt threads + reassignment + notification views =====
        "ALTER TABLE doubts ADD COLUMN assigned_by_teacher_id INTEGER",
        "ALTER TABLE doubts ADD COLUMN assigned_by_name VARCHAR(160)",
        "ALTER TABLE doubts ADD COLUMN assigned_at DATETIME",
        "ALTER TABLE doubts ADD COLUMN assigned_to_admin BOOLEAN DEFAULT 0",
        "ALTER TABLE notifications ADD COLUMN sender_id INTEGER",
        "ALTER TABLE notifications ADD COLUMN sender_role VARCHAR(20)",
        "ALTER TABLE notifications ADD COLUMN batch_key VARCHAR(40)",
        "ALTER TABLE notifications ADD COLUMN batch_label VARCHAR(160)",
        "ALTER TABLE notifications ADD COLUMN read_at DATETIME",
        "ALTER TABLE notifications ADD COLUMN clicked_at DATETIME",
        "ALTER TABLE user_sessions ADD COLUMN last_active DATETIME",
        ("CREATE TABLE IF NOT EXISTS production_attendance ("
         "id INT AUTO_INCREMENT PRIMARY KEY, staff_id INT, day VARCHAR(10), "
         "status VARCHAR(12) DEFAULT 'present', remark VARCHAR(400) DEFAULT '', "
         "set_by INT NULL, updated_at DATETIME NULL, "
         "INDEX ix_prodattn_staff (staff_id), INDEX ix_prodattn_day (day))"),
        # Community: batch groups + broadcast + popups with read tracking
        ("CREATE TABLE IF NOT EXISTS community_groups ("
         "id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(160) DEFAULT '', "
         "description VARCHAR(600) DEFAULT '', batch_id INT NULL, icon_color VARCHAR(16) DEFAULT '', "
         "created_by INT NULL, is_active BOOLEAN DEFAULT 1, created_at DATETIME NULL, "
         "source VARCHAR(12) DEFAULT 'batch', session_key VARCHAR(60) NULL, "
         "INDEX ix_cgrp_batch (batch_id))"),
        # Community v2 (idempotent for already-created table)
        "ALTER TABLE community_groups ADD COLUMN source VARCHAR(12) DEFAULT 'batch'",
        "ALTER TABLE community_groups ADD COLUMN session_key VARCHAR(60) NULL",
        "ALTER TABLE community_posts ADD COLUMN is_pinned BOOLEAN DEFAULT 0",
        ("CREATE TABLE IF NOT EXISTS community_group_members ("
         "id INT AUTO_INCREMENT PRIMARY KEY, group_id INT, user_id INT, created_at DATETIME NULL, "
         "INDEX ix_cgm_grp (group_id), INDEX ix_cgm_user (user_id))"),
        ("CREATE TABLE IF NOT EXISTS community_posts ("
         "id INT AUTO_INCREMENT PRIMARY KEY, kind VARCHAR(16) DEFAULT 'group', group_id INT NULL, "
         "title VARCHAR(240) DEFAULT '', body MEDIUMTEXT, link VARCHAR(600) DEFAULT '', "
         "popup_style VARCHAR(16) DEFAULT 'info', sender_id INT NULL, sender_name VARCHAR(120) DEFAULT '', "
         "target_label VARCHAR(200) DEFAULT '', target_count INT DEFAULT 0, is_active BOOLEAN DEFAULT 1, "
         "created_at DATETIME NULL, INDEX ix_cpost_kind (kind), INDEX ix_cpost_grp (group_id), "
         "INDEX ix_cpost_created (created_at))"),
        ("CREATE TABLE IF NOT EXISTS community_attachments ("
         "id INT AUTO_INCREMENT PRIMARY KEY, post_id INT, url MEDIUMTEXT, mime VARCHAR(80) DEFAULT '', "
         "name VARCHAR(240) DEFAULT '', kind VARCHAR(12) DEFAULT 'image', created_at DATETIME NULL, "
         "INDEX ix_catt_post (post_id))"),
        ("CREATE TABLE IF NOT EXISTS community_reads ("
         "id INT AUTO_INCREMENT PRIMARY KEY, post_id INT, user_id INT, seen_at DATETIME NULL, "
         "clicked_at DATETIME NULL, created_at DATETIME NULL, "
         "INDEX ix_cread_post (post_id), INDEX ix_cread_user (user_id))"),
        # Data integrity: a student can be in a batch only ONCE. Remove any duplicate
        # (student_id,batch_id) rows (keep the lowest id), THEN enforce it at the DB level
        # so counts can never inflate again. Order matters: dedup first, unique index after.
        ("DELETE sb1 FROM student_batches sb1 JOIN student_batches sb2 "
         "ON sb1.student_id = sb2.student_id AND sb1.batch_id = sb2.batch_id AND sb1.id > sb2.id"),
        "ALTER TABLE student_batches ADD UNIQUE INDEX uq_student_batch (student_id, batch_id)",
        # v94: restricted sub-admin sections
        "ALTER TABLE users ADD COLUMN allowed_sections JSON",
        # single-session (all roles): active session-id per user
        "ALTER TABLE users ADD COLUMN active_session_token VARCHAR(64)",
        "CREATE INDEX ix_users_sess ON users (active_session_token)",
        # students only: 1 mobile + 1 computer slot -> {"m":sid,"d":sid}
        "ALTER TABLE users ADD COLUMN active_sessions TEXT",
        # result language = student's chosen attempt language (en|hi|hg)
        "ALTER TABLE exam_attempts ADD COLUMN view_lang VARCHAR(8)",
        # fresh copy of a test -> its own card (separate attempts) instead of merging by signature
        "ALTER TABLE exams ADD COLUMN copy_group VARCHAR(40)",
        # same for DPP: fresh copy -> its own card
        "ALTER TABLE dpp_packs ADD COLUMN copy_group VARCHAR(40)",
        # multi-batch student: server-side current batch (har device pe same tests)
        "ALTER TABLE student_profiles ADD COLUMN active_batch_id INT",
        # v95: editable monthly target labels + custom targets
        "ALTER TABLE teacher_pay_configs ADD COLUMN target_labels JSON",
        "ALTER TABLE teacher_pay_configs ADD COLUMN custom_targets JSON",
        # v98: studio report — actual timing + class notes upload
        "ALTER TABLE studio_reports ADD COLUMN start_time VARCHAR(20)",
        "ALTER TABLE studio_reports ADD COLUMN end_time VARCHAR(20)",
        "ALTER TABLE studio_reports ADD COLUMN notes_file_b64 LONGTEXT",
        "ALTER TABLE studio_reports ADD COLUMN notes_file_name VARCHAR(255)",
        "ALTER TABLE studio_reports ADD COLUMN notes_file_mime VARCHAR(100)",
        # v101: per-teacher attendance disable (target-only mode)
        "ALTER TABLE teacher_work_policies ADD COLUMN disabled BOOLEAN DEFAULT 0",
        # v111: permanent fix for class-report upload 500s — lectures.class_level was
        # VARCHAR(5), so any non-digit class name ('Class 10' = 8 chars) made MySQL
        # strict mode reject the whole save (error 1406 -> bare 500 -> browser showed
        # "Could not reach the server"). Widened so no class value can ever overflow;
        # the endpoints still normalise to the canonical '10'/'12' before saving.
        "ALTER TABLE lectures MODIFY COLUMN class_level VARCHAR(20)",
        # Payout salary lifecycle (Phase 5): finalized -> in_progress -> credited -> receipt_confirmed
        "ALTER TABLE payout_months ADD COLUMN in_progress_at DATETIME",
        "ALTER TABLE payout_months ADD COLUMN receipt_confirmed_at DATETIME",
        "ALTER TABLE payout_months ADD COLUMN pay_ref VARCHAR(120)",
        # Payout biometric (WebAuthn) fallback
        "ALTER TABLE payout_access ADD COLUMN webauthn_creds TEXT",
        "ALTER TABLE payout_access ADD COLUMN reg_challenge VARCHAR(255)",
        "ALTER TABLE payout_access ADD COLUMN auth_challenge VARCHAR(255)",
        # ---- Production ecosystem (v-prod) ----
        # Extend the users.role ENUM to allow the new production roles (keeps existing values).
        "ALTER TABLE users MODIFY COLUMN role ENUM('admin','teacher','student','production_manager','editor','youtuber','graphics') NOT NULL",
        # Widen the role column that stores the role name as text so 'production_manager' (18 chars) fits.
        "ALTER TABLE user_sessions MODIFY COLUMN role VARCHAR(30)",
        # logout marker: closes a session so re-login starts a FRESH duration (no reuse of old started_at).
        "ALTER TABLE user_sessions ADD COLUMN ended_at DATETIME NULL",
        # New VideoTask lifecycle / creator columns (new tables are auto-created by create_all).
        "ALTER TABLE video_tasks ADD COLUMN ref_code VARCHAR(30) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN creator_type VARCHAR(20) DEFAULT 'teacher'",
        "ALTER TABLE video_tasks ADD COLUMN youtuber_id INTEGER NULL",
        "ALTER TABLE video_tasks ADD COLUMN approval_required BOOLEAN NULL",
        "ALTER TABLE video_tasks ADD COLUMN lifecycle VARCHAR(30) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN priority VARCHAR(10) DEFAULT 'normal'",
        "ALTER TABLE video_tasks ADD COLUMN editor_id INTEGER NULL",
        "ALTER TABLE video_tasks ADD COLUMN graphics_id INTEGER NULL",
        "ALTER TABLE video_tasks ADD COLUMN editing_progress INTEGER DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN editing_started_at DATETIME NULL",
        "ALTER TABLE video_tasks ADD COLUMN editing_done_at DATETIME NULL",
        "ALTER TABLE video_tasks ADD COLUMN editing_seconds INTEGER DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN edited_link VARCHAR(600) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN qc_status VARCHAR(20) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN revision_count INTEGER DEFAULT 0",
        # teacher (creator/collab) review of the edited video before PM approves
        "ALTER TABLE video_tasks ADD COLUMN teacher_review_status VARCHAR(20) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN teacher_review_note TEXT",
        "ALTER TABLE video_tasks ADD COLUMN teacher_reviewed_at DATETIME NULL",
        "ALTER TABLE video_tasks ADD COLUMN teacher_reviewed_by INTEGER",
        "ALTER TABLE video_tasks ADD COLUMN teacher_reviewer_name VARCHAR(120) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN teacher_review_rating INTEGER",
        "ALTER TABLE video_tasks ADD COLUMN on_hold BOOLEAN DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN cancelled BOOLEAN DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN published_at DATETIME NULL",
        # per-role editor fields: PM ka editor ke liye alag deadline + instructions +
        # reference, aur editor collab (2 editors on urgent video)
        "ALTER TABLE video_tasks ADD COLUMN editor_deadline DATETIME NULL",
        "ALTER TABLE video_tasks ADD COLUMN editor_instructions TEXT",
        "ALTER TABLE video_tasks ADD COLUMN editor_reference TEXT",
        "ALTER TABLE video_tasks ADD COLUMN collab_editor_ids TEXT",
        "ALTER TABLE video_tasks ADD COLUMN upload_date DATETIME NULL",
        "ALTER TABLE video_tasks ADD COLUMN upload_remarks TEXT",
        # Urgent pause-request (PM se editor ko pause + new deadline)
        "ALTER TABLE video_tasks ADD COLUMN pause_req BOOLEAN DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN pause_req_deadline DATETIME NULL",
        "ALTER TABLE video_tasks ADD COLUMN pause_req_by VARCHAR(120) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN pause_req_urgent_id INTEGER NULL",
        "ALTER TABLE video_tasks ADD COLUMN pause_req_at DATETIME NULL",
        # Competitive scoring (Phase 1): public tests me +4/-1/0 JEE-style. Default NORMAL = koi change nahi.
        "ALTER TABLE exams ADD COLUMN exam_mode VARCHAR(16) DEFAULT 'NORMAL'",
        "ALTER TABLE exams ADD COLUMN mark_correct FLOAT DEFAULT 1.0",
        "ALTER TABLE exams ADD COLUMN mark_wrong FLOAT DEFAULT 0.0",
        "ALTER TABLE exams ADD COLUMN mark_unanswered FLOAT DEFAULT 0.0",
        "ALTER TABLE public_exam_attempts ADD COLUMN wrong_count INTEGER DEFAULT 0",
        "ALTER TABLE public_exam_attempts ADD COLUMN unanswered_count INTEGER DEFAULT 0",
        # Integrity / Secure mode (Phase 3). Default OFF = koi monitoring nahi, purane tests same.
        "ALTER TABLE exams ADD COLUMN integrity_mode VARCHAR(16) DEFAULT 'OFF'",
        "ALTER TABLE exams ADD COLUMN max_violations INTEGER DEFAULT 3",
        "ALTER TABLE exams ADD COLUMN ranking_mode VARCHAR(16) DEFAULT 'auto'",
        "ALTER TABLE exams ADD COLUMN ranking_declared BOOLEAN DEFAULT 0",
        # Scholarship result mode
        "ALTER TABLE exams ADD COLUMN result_type VARCHAR(20) DEFAULT 'ranking'",
        "ALTER TABLE exams ADD COLUMN scholarship_declared BOOLEAN DEFAULT 0",
        "ALTER TABLE exams ADD COLUMN discount_batches TEXT",
        "ALTER TABLE exams ADD COLUMN discount_banner MEDIUMTEXT",
        # base64 thumbnails fit karne ke liye discount_batches ko MEDIUMTEXT (TEXT=64KB chhota hai)
        "ALTER TABLE exams MODIFY COLUMN discount_batches MEDIUMTEXT",
        # public_test_clicks: student details columns (agar table pehle bina inke bana ho)
        "ALTER TABLE public_test_clicks ADD COLUMN name VARCHAR(160)",
        "ALTER TABLE public_test_clicks ADD COLUMN student_class VARCHAR(60)",
        "ALTER TABLE public_test_clicks ADD COLUMN test_title VARCHAR(220)",
        "ALTER TABLE public_exam_attempts ADD COLUMN violations INTEGER DEFAULT 0",
        "ALTER TABLE public_exam_attempts ADD COLUMN flagged BOOLEAN DEFAULT 0",
        "ALTER TABLE public_exam_attempts ADD COLUMN integrity_log JSON",
        # public_exam_sessions table Phase 2 me ban chuka ho sakta hai -> naye columns ALTER se
        "ALTER TABLE public_exam_sessions ADD COLUMN violations INTEGER DEFAULT 0",
        "ALTER TABLE public_exam_sessions ADD COLUMN integrity_log JSON",
        # Randomization (Phase 4)
        "ALTER TABLE exams ADD COLUMN randomize_questions BOOLEAN DEFAULT 0",
        "ALTER TABLE exams ADD COLUMN randomize_options BOOLEAN DEFAULT 0",
        # (Phase 5 ab automatic hai — ranking visibility scheduling se tay hoti hai, koi column nahi.)
        # Doubt on-time/late: forward-only SLA snapshot per doubt
        "ALTER TABLE doubts ADD COLUMN sla_snapshot FLOAT",
        # DPP question arrangement: NULL/auto = type-wise auto arrange, manual = teacher ka order
        "ALTER TABLE dpp_packs ADD COLUMN arrange VARCHAR(10) NULL",
        # Feedback -> testimonial: admin ON kare tab app home pe testimonial dikhega
        "ALTER TABLE feedback ADD COLUMN show_as_testimonial BOOLEAN DEFAULT 0",
        # Community message edit: admin bheja hua message edit kare to timestamp
        "ALTER TABLE community_posts ADD COLUMN edited_at DATETIME NULL",
        # Community poll: options list (JSON) -> post ek poll hai; votes alag table me
        "ALTER TABLE community_posts ADD COLUMN poll_options JSON NULL",
        # Community link preview: {title,image,description,site,is_video} (link bhejne par)
        "ALTER TABLE community_posts ADD COLUMN link_preview JSON NULL",
        # Class-start push notifications dedup (scheduler): har class ki soon/live push ek baar.
        "ALTER TABLE timetable_entries ADD COLUMN notif_soon_at DATETIME NULL",
        "ALTER TABLE timetable_entries ADD COLUMN notif_live_at DATETIME NULL",
        # Batch admission class (10/12) — profile-setup batch dropdown class-wise filter ke liye.
        "ALTER TABLE batches ADD COLUMN class_level VARCHAR(5) NULL",
        # Project chapter COLLAB editors — ek project video 2 editors ko (collab) de sakein, single-video jaisa.
        "ALTER TABLE video_task_chapters ADD COLUMN collab_editor_ids TEXT",
        # Student account deactivation / block — admin login band kar sake with a reason.
        "ALTER TABLE student_profiles ADD COLUMN blocked BOOLEAN DEFAULT 0",
        "ALTER TABLE student_profiles ADD COLUMN block_reason VARCHAR(500) NULL",
        "ALTER TABLE student_profiles ADD COLUMN blocked_at DATETIME NULL",
        "ALTER TABLE student_profiles ADD COLUMN blocked_by VARCHAR(120) NULL",
    ]
    for s in stmts:
        try:
            with engine.connect() as conn:
                conn.execute(text(s))
                conn.commit()
        except Exception:
            pass  # column already exists — safe to ignore
ensure_columns()


# ===== R2 CORS auto-setup (deploy par apne-aap) =====
# Bucket par CORS laga do taaki browser fetch() CDN se bhi file padh sake -> "Could not load PDF"
# / corrupt-download jaisa cross-origin error hamesha ke liye khatam. Idempotent, best-effort;
# fail ho to startup kabhi na ruke (force_proxy proxy path waise bhi reliable hai).
try:
    _r2cors = __import__("r2_storage").ensure_cors()
    print("[r2-cors]", _r2cors)
except Exception as _e:
    print("[r2-cors] skipped:", str(_e)[:160])


# ===== DOUBT SLA SNAPSHOT BACKFILL (forward-only freeze) =====
# Existing resolved doubts ko current SLA par freeze karo (sla_snapshot NULL -> current SLA)
# taaki aage SLA badalne par purane doubts ka on-time/late status na badle. Idempotent.
def backfill_doubt_sla_snapshot():
    try:
        from database import SessionLocal
        import doubt_metrics as _dm
        db = SessionLocal()
        try:
            sla = _dm.sla_hours(db)
        finally:
            db.close()
        with engine.connect() as conn:
            conn.execute(text("UPDATE doubts SET sla_snapshot = :s "
                              "WHERE sla_snapshot IS NULL AND resolved_at IS NOT NULL"),
                         {"s": sla})
            conn.commit()
    except Exception as _bf_err:
        try:
            print("doubt sla backfill skipped:", str(_bf_err)[:200])
        except Exception:
            pass
backfill_doubt_sla_snapshot()


def run_academic_calendar_reminders_boot():
    """Fire any due tentative-date reminders once at startup (idempotent)."""
    try:
        from database import SessionLocal
        import academic_calendar as _ac
        db = SessionLocal()
        try:
            _ac.run_calendar_reminders(db, force=True)
        finally:
            db.close()
    except Exception as _ac_err:
        try:
            print("academic calendar reminders skipped:", str(_ac_err)[:200])
        except Exception:
            pass
run_academic_calendar_reminders_boot()

# ===== ONE-TIME LEGACY STATE REPAIR (makes GET /api/production/tasks read-only) =====
# The Tasks list used to self-heal legacy admin state (approved/uploaded/youtuber) on EVERY
# request. That healing now runs once here at startup so the read path writes nothing.
try:
    import production_core as _pc_boot
    _pc_boot.repair_legacy_production_state()
except Exception as _repair_err:
    try:
        print("legacy production repair skipped:", str(_repair_err)[:200])
    except Exception:
        pass

# ===== STUDENT PROFILE DEDUPE (ek student ko har device pe SAME tests dikhein) =====
# Bug: ek user ke multiple StudentProfile rows (user_id ka UNIQUE index kabhi miss tha) ki wajah se
# `.first()` har session pe alag profile uthata tha -> same student ko alag-alag device pe alag test
# count (22/10/7/3) dikhta tha. Ye duplicates ko ek canonical profile me merge karta hai + UNIQUE
# index lagata hai taaki dubara kabhi na ho. Idempotent; agar koi dup nahi to turant return.
try:
    from student_routes import dedupe_student_profiles as _dedupe_sp
    _dedupe_sp()
except Exception as _dedupe_err:
    try:
        print("student profile dedupe skipped:", str(_dedupe_err)[:200])
    except Exception:
        pass


def ensure_fk_cascade():
    """Make child tables that FK to video_tasks use ON DELETE CASCADE, so deleting a
    video task never fails with MySQL 1451. Fully idempotent and never breaks startup:
    the actual constraint name is looked up from information_schema (auto-generated
    names like `video_task_comments_ibfk_1` differ across environments)."""
    targets = [
        # (child table, fk column)
        ("video_task_comments", "task_id"),
    ]
    for tbl, col in targets:
        try:
            with engine.connect() as conn:
                # find the current FK constraint name for this column -> video_tasks(id)
                row = conn.execute(text(
                    "SELECT CONSTRAINT_NAME FROM information_schema.KEY_COLUMN_USAGE "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t "
                    "AND COLUMN_NAME = :c AND REFERENCED_TABLE_NAME = 'video_tasks' LIMIT 1"
                ), {"t": tbl, "c": col}).fetchone()
                # check whether it is already ON DELETE CASCADE
                rule = conn.execute(text(
                    "SELECT DELETE_RULE FROM information_schema.REFERENTIAL_CONSTRAINTS "
                    "WHERE CONSTRAINT_SCHEMA = DATABASE() AND TABLE_NAME = :t LIMIT 1"
                ), {"t": tbl}).fetchone()
                if row and (not rule or (rule[0] or "").upper() != "CASCADE"):
                    cname = row[0]
                    conn.execute(text("ALTER TABLE %s DROP FOREIGN KEY %s" % (tbl, cname)))
                    conn.execute(text(
                        "ALTER TABLE %s ADD CONSTRAINT %s_cascade FOREIGN KEY (%s) "
                        "REFERENCES video_tasks(id) ON DELETE CASCADE" % (tbl, tbl, col)))
                    conn.commit()
        except Exception:
            pass  # if anything is off, the app-level purge still cleans children safely
ensure_fk_cascade()

# ===== PERFORMANCE INDEXES (scale ke liye — 4500 se lakhs students) =====
# Hot filter/join columns pe indexes. Bina index ke MySQL poora table scan karta hai
# (4500 pe theek, par lakhs pe bahut slow). Index lookups table bade hone par bhi fast
# rehte hain — isliye students badhne / bulk upload / zyada live users pe performance
# girti nahi. ensure_columns wale hi safe pattern me: index pehle se ho to MySQL error
# deta hai jo yahan silently ignore ho jaata hai (idempotent).
def ensure_indexes():
    idx = [
        # Students — list filters + counts + portal sync ke hot columns
        "CREATE INDEX ix_sp_class_level ON student_profiles (class_level)",
        "CREATE INDEX ix_sp_source ON student_profiles (source)",
        "CREATE INDEX ix_sp_exam_session ON student_profiles (exam_session)",
        "CREATE INDEX ix_sp_medium ON student_profiles (medium)",
        "CREATE INDEX ix_sp_batch_name ON student_profiles (batch_name)",
        "CREATE INDEX ix_sp_last_seen ON student_profiles (last_seen)",
        "CREATE INDEX ix_sp_nios_ref ON student_profiles (nios_ref)",
        "CREATE INDEX ix_sp_src_cls ON student_profiles (source, class_level)",
        # Doubts — teacher/admin dashboards, status filters, sorting
        "CREATE INDEX ix_doubt_teacher ON doubts (teacher_id)",
        "CREATE INDEX ix_doubt_student ON doubts (student_id)",
        "CREATE INDEX ix_doubt_status ON doubts (status)",
        "CREATE INDEX ix_doubt_subject ON doubts (subject)",
        "CREATE INDEX ix_doubt_created ON doubts (created_at)",
        # Video tasks — Task Manager lists, proposals, per-teacher
        "CREATE INDEX ix_vt_teacher ON video_tasks (teacher_id)",
        "CREATE INDEX ix_vt_status ON video_tasks (status)",
        "CREATE INDEX ix_vt_proposal_ok ON video_tasks (proposal_ok)",
        "CREATE INDEX ix_vt_kind ON video_tasks (kind)",
        "CREATE INDEX ix_vt_created ON video_tasks (created_at)",
        # Lectures / materials — teacher reports + study material lookups
        "CREATE INDEX ix_lecture_created ON lectures (created_at)",
        "CREATE INDEX ix_material_teacher ON materials (teacher_id)",
        "CREATE INDEX ix_material_subject ON materials (subject)",
        "CREATE INDEX ix_material_type ON materials (material_type)",
        # --- v-perf: project-chapter + production state + notification hot paths ---
        # Editor/Graphics portal har load pe chapters ko editor_id/graphics_id se filter karte hain
        # (editor_project_videos, performance_core.get_editor_work_items). Ye plain INTEGER cols hain
        # (FK nahi) -> inpe koi index NAHI tha -> poore video_task_chapters ka table scan har baar.
        "CREATE INDEX ix_vtc_editor ON video_task_chapters (editor_id)",
        "CREATE INDEX ix_vtc_graphics ON video_task_chapters (graphics_id)",
        "CREATE INDEX ix_vtc_task ON video_task_chapters (task_id)",
        # Production/admin lists naye state-engine fields pe filter karte hain (status alag field hai)
        "CREATE INDEX ix_vt_lifecycle ON video_tasks (lifecycle)",
        "CREATE INDEX ix_vt_creator_type ON video_tasks (creator_type)",
        "CREATE INDEX ix_vt_project_editor ON video_tasks (project_editor_id)",
        # Notifications — HAR portal poll karta hai (bell + unread count). user_id FK pe to index hai,
        # par ye COMPOSITE unread-count (user_id,is_read) aur ordered-fetch (user_id,created_at) ko
        # cover karte hain -> poll fast + sort bina filesort.
        "CREATE INDEX ix_notif_user_read ON notifications (user_id, is_read)",
        "CREATE INDEX ix_notif_user_created ON notifications (user_id, created_at)",
        # R12.25: service delivery reports seek one scope and aggregate narrow
        # receipt rows before fetching the message bodies for the visible page.
        "CREATE INDEX ix_notif_scope_batch ON notifications "
        "(notif_type, sender_role, batch_key, id, is_read, clicked_at, read_at)",
    ]
    for s in idx:
        try:
            with engine.connect() as conn:
                conn.execute(text(s))
                conn.commit()
        except Exception:
            pass  # index already exists (ya column mismatch) — safe to ignore
ensure_indexes()

# ===== LIGHTWEIGHT DATA MIGRATIONS (one-time content fixes, idempotent) =====
# Doubt SLA policy update: purane contracts ki rules_text me "24 hours + din-wise
# Rs 100/300/600" wali doubt line ko naye "average 15 hours SLA (proportional)" se
# badal do. Sirf us line ko chhuata hai jo doubts ke baare me hai; baaki rules waise
# rehte hain. Idempotent — jis contract me 15 hours pehle se hai wo skip ho jaata hai.
def ensure_data_migrations():
    NEW_DOUBT_LINE = ("Portal ke student doubts average 15 hours ke andar resolve karna zaroori hai; "
                      "is 15 hours SLA se zyada delay par doubt resolution component ke payout me proportional kami hogi.")
    try:
        from models import TeacherContract
        from database import SessionLocal
        db = SessionLocal()
        try:
            rows = (db.query(TeacherContract)
                    .filter(TeacherContract.rules_text.like("%student doubts%"))
                    .all())
            changed = 0
            for c in rows:
                txt = c.rules_text or ""
                lines = txt.splitlines()
                new_lines = []
                touched = False
                for ln in lines:
                    s = ln.strip()
                    if s.lower().startswith("portal ke student doubts") and "15 hours" not in s:
                        new_lines.append(NEW_DOUBT_LINE)
                        touched = True
                    else:
                        new_lines.append(ln)
                if touched:
                    c.rules_text = "\n".join(new_lines)
                    changed += 1
            if changed:
                db.commit()
                try: print("data-migration: doubt SLA updated on", changed, "contract(s)")
                except Exception: pass
        finally:
            db.close()
    except Exception as _e:
        try: print("ensure_data_migrations skipped:", str(_e)[:160])
        except Exception: pass
ensure_data_migrations()


def heal_legacy_batch_inherit():
    """EMERGENCY ONE-TIME FIX (batch_standalone_heal_v1).
    Kuch legacy batches (jaise Lakshya Science 'October 2026' / 'April 2027') galti se
    STANDALONE ho gaye the — naye batches default standalone=True bante hain. Standalone
    batch SIRF apna content dikhata hai aur shared GLOBAL content (batch_id=NULL) inherit
    nahi karta. In legacy batches ka apna koi content nahi (sara content global hai),
    isliye students ko DPP / class notes / timetable KUCH nahi dikh raha tha (panic).

    Fix: har NON-crash batch jo standalone=True hai PAR jiska apna koi content (timetable/
    material/DPP/exam) nahi, use standalone=False (global-inherit) kar do -> purana shared
    content wapas dikhne lage. Crash courses (naam me 'crash') aur jinke paas apna content
    hai — unhe bilkul haath nahi lagate. app_settings flag se ye SIRF EK BAAR chalta hai,
    taaki baad me banaye gaye standalone batches par dobara na chale."""
    from database import SessionLocal
    db = SessionLocal()
    try:
        from models import (Batch, AppSetting, TimetableEntry, Material,
                            DppPack, Exam)
        FLAG = "batch_standalone_heal_v1"
        if db.query(AppSetting).filter(AppSetting.key == FLAG).first():
            return  # pehle chal chuka -> dobara nahi

        def _has_own(bid):
            for _model in (TimetableEntry, Material, DppPack, Exam):
                try:
                    if db.query(_model.id).filter(_model.batch_id == bid).first() is not None:
                        return True
                except Exception:
                    pass
            return False

        fixed = []
        for b in db.query(Batch).all():
            if "crash" in (b.name or "").lower():
                continue                      # crash course -> jaan-boojh ke standalone
            if b.standalone is not True:
                continue                      # sirf woh jo EXPLICITLY standalone ho gaye
            if _has_own(b.id):
                continue                      # sach me apna content hai -> chhod do
            b.standalone = False              # global-inherit ON -> purana content wapas
            fixed.append((b.id, (b.name or "")[:40]))

        db.add(AppSetting(key=FLAG, value=str(len(fixed))))
        db.commit()
        if fixed:
            try: print("batch-heal: global-inherit restored on batches:", fixed)
            except Exception: pass
    except Exception as _e:
        try: db.rollback()
        except Exception: pass
        try: print("heal_legacy_batch_inherit skipped:", str(_e)[:160])
        except Exception: pass
    finally:
        db.close()
heal_legacy_batch_inherit()

# ===== AUTO R2 MIGRATION — background me khud chale (Start dabane ki zaroorat nahi) =====
def _auto_migrate_loop():
    import time
    from database import SessionLocal
    try:
        import r2_migrate as RM
        import r2_storage as R2S
        if not R2S.is_configured():
            return
    except Exception:
        return
    kinds = ['photos_student', 'photos_teacher', 'materials', 'notes', 'lecture_pdf',
             'lecture_dpp', 'thumbnails', 'doubt_img', 'doubt_audio', 'doubt_ans_audio',
             'doubt_ans_file', 'dpp_answers',
             'exam_q_img', 'exam_q_ans_img', 'exam_q_alt_img', 'dpp_q_pdf', 'dpp_s_pdf',
             'exam_ans_img', 'lecture_q_img']
    import gc
    time.sleep(25)  # app ko boot hone do
    while True:
        migrated_any = False
        try:
            for kind in kinds:
                after_id = 0
                for _ in range(6000):  # safety cap per kind
                    db = SessionLocal()
                    try:
                        # Batch 20 ek saath 20 bade base64 blob (PDF/image) RAM me load karta tha
                        # -> RAM 11GB tak spike (Railway ka #1 cost Memory hai). Batch 8 rakho:
                        # DB utni hi jaldi khali hoti hai (sleep kam), par peak RAM ~2.5x kam.
                        res = RM.migrate_batch(db, kind, after_id, 8)
                        db.commit()
                    except Exception:
                        try: db.rollback()
                        except Exception: pass
                        res = None
                    finally:
                        db.close()
                        try: gc.collect()   # base64/decoded bytes turant free -> RAM neeche
                        except Exception: pass
                    if not res or res.get("error"):
                        break
                    if res.get("has_more"):
                        migrated_any = True
                        after_id = res.get("last_id", after_id)
                        time.sleep(0.35)  # gentle par tez — DB/R2 par load na aaye
                    else:
                        break
        except Exception:
            pass
        # Jab tak base64 bacha hai (migrated_any) tez chalte raho (30s). Sab R2 par aa gaya
        # to 12 min so jao — naya file aate hi agle cycle me migrate ho jaayega.
        time.sleep(30 if migrated_any else 720)

def _start_auto_migrate():
    import threading
    try:
        threading.Thread(target=_auto_migrate_loop, daemon=True).start()
    except Exception:
        pass

_start_auto_migrate()


# ===== AUTO WHATSAPP LOGIN-REMINDER — pending (never-logged-in) students ko X ghante baad =====
def _login_reminder_loop():
    """Backend me set kiye 'login_reminder_hours' ke hisaab se: jinhe welcome bheje hue X ghante
    ho gaye PAR abhi tak ek baar bhi login nahi kiya, unko apne-aap WhatsApp login-reminder.
    Ek student ko sirf EK baar auto-remind (login_reminder_at set). Hours=0 -> band."""
    import time
    from datetime import datetime as _dt, timedelta as _td
    from database import SessionLocal
    time.sleep(40)  # boot hone do
    while True:
        slept = 1800  # default 30 min
        db = SessionLocal()
        try:
            from models import AppSetting, StudentProfile as _SP
            import whatsapp as W
            row = db.query(AppSetting).filter(AppSetting.key == "login_reminder_hours").first()
            hours = 0
            try:
                hours = int((row.value if row else "0") or "0")
            except Exception:
                hours = 0
            enr = db.query(AppSetting).filter(AppSetting.key == "login_reminder_enabled").first()
            enabled = (enr.value if enr else "1") not in ("0", "false", "off", "")
            if hours > 0 and enabled and W.is_configured():
                cutoff = _dt.now() - _td(hours=hours)
                # Jo student ne EK BAAR bhi login nahi kiya (portal ho ya app), welcome bheja ho
                # ya na ho — join hue X ghante ho gaye to reminder. Purane students ka created_at
                # NULL ho sakta hai -> unhe turant eligible maano.
                students = (db.query(_SP).filter(
                    _SP.phone.isnot(None),
                    _SP.last_seen.is_(None),
                    _SP.active_session_token.is_(None),
                    _SP.login_reminder_at.is_(None),
                    ((_SP.created_at.is_(None)) | (_SP.created_at < cutoff)))
                    .order_by(_SP.id).limit(40).all())   # per cycle chhota batch (rate-limit safe)
                for sp in students:
                    try:
                        name = sp.user.name if sp.user else "Student"
                        msg = W.build_message(name, sp.batch_name or "", sp.phone)
                        ok, _d = W.send(sp.phone, text=msg, name=name, batch=sp.batch_name or "")
                        if ok:
                            sp.login_reminder_at = _dt.now()
                            db.commit()
                        time.sleep(1)
                    except Exception:
                        try: db.rollback()
                        except Exception: pass
                if students:
                    slept = 60  # aur pending ho to jaldi agla batch
        except Exception:
            try: db.rollback()
            except Exception: pass
        finally:
            db.close()
        time.sleep(slept)

def _start_login_reminder():
    import threading
    try:
        threading.Thread(target=_login_reminder_loop, daemon=True).start()
    except Exception:
        pass

_start_login_reminder()


# ===== AUTO CLASS-START PUSH — 30-min "soon" + "LIVE" notification (app band ho tab bhi) =====
def _class_notif_loop():
    """Har ~60s: aaj ki TimetableEntry (student ki Today's Classes ka source) me se jo class abhi
    SOON (0<delta<=30 min) ya LIVE (-15<=delta<=0) window me aayi hai, uske liye PUSH-subscribed
    students ko class-start notification + web-push bhejo — app BAND ho tab bhi phone par push
    pahunchti hai. Har class ki soon/live push sirf EK baar (TimetableEntry.notif_soon_at/
    notif_live_at marker se gate). Matching student_routes ke SAME helper se hoti hai -> notification
    bilkul un classes par jo student ko card me dikhti hain. Per-student batch_key dedup se
    /notifications (app-open) path ke saath kabhi double nahi hoti.

    Non-subscribed students ko closed-app push milti hi nahi (browser limitation) -> unhe app
    kholte hi /notifications self-heal se bell me notification mil jaati hai."""
    import time
    from datetime import datetime as _dt
    from database import SessionLocal
    time.sleep(45)   # boot hone do
    while True:
        slept = 60
        db = SessionLocal()
        try:
            from models import TimetableEntry, StudentProfile, ist_now, ist_today
            from push_models import PushSubscription
            import student_routes as _sr
            now = ist_now()
            today = ist_today()
            now_min = now.hour * 60 + now.minute
            # aaj ki saari entries (chhota set) -> Python me filter (NULL-safe)
            cand = db.query(TimetableEntry).filter(TimetableEntry.entry_date == today).all()
            hot = []   # (entry, kind) — jo abhi fire karni hain
            for e in cand:
                if (getattr(e, "entry_type", "") or "chapter") != "chapter":
                    continue
                if e.completed or getattr(e, "mirror_of_id", None) or getattr(e, "archive_gen_id", None):
                    continue
                if (getattr(e, "status", None) or "") == "pending":
                    continue
                stm = _sr._parse_tt_minutes(getattr(e, "time_text", None))
                if stm is None:
                    continue
                delta = stm - now_min
                if 0 < delta <= 30 and not e.notif_soon_at:
                    hot.append((e, "soon"))
                elif -15 <= delta <= 0 and not e.notif_live_at:
                    hot.append((e, "live"))
            if hot:
                # PUSH-subscribed user ids (students hi matter karte hain -> StudentProfile lookup
                # non-students ko apne-aap skip kar deta hai).
                uids = [r[0] for r in db.query(PushSubscription.user_id).distinct().all() if r[0]]
                for i in range(0, len(uids), 300):
                    chunk = uids[i:i + 300]
                    try:
                        sps = {s.user_id: s for s in db.query(StudentProfile).filter(
                            StudentProfile.user_id.in_(chunk)).all()}
                    except Exception:
                        sps = {}
                    for uid in chunk:
                        sp = sps.get(uid)
                        if not sp or not (sp.subjects or []):
                            continue
                        try:
                            _sr._emit_window_notifs_for_sp(db, uid, sp, now_min, today)
                        except Exception:
                            try: db.rollback()
                            except Exception: pass
                    try:
                        db.commit()
                    except Exception:
                        try: db.rollback()
                        except Exception: pass
                # markers set -> ye entries dobara heavy fan-out trigger na karein (ek class ek baar).
                for e, kind in hot:
                    try:
                        if kind == "soon":
                            e.notif_soon_at = _dt.utcnow()
                        else:
                            e.notif_live_at = _dt.utcnow()
                        db.add(e)
                    except Exception:
                        pass
                try:
                    db.commit()
                except Exception:
                    try: db.rollback()
                    except Exception: pass
        except Exception:
            try: db.rollback()
            except Exception: pass
        finally:
            db.close()
        time.sleep(slept)


def _start_class_notif_loop():
    import threading
    try:
        threading.Thread(target=_class_notif_loop, daemon=True).start()
    except Exception:
        pass

_start_class_notif_loop()

# ===== SEED AVAILABLE SUBJECTS (NIOS lists) — only if table empty =====
def seed_subjects():
    from database import SessionLocal
    from models import AvailableSubject
    db = SessionLocal()
    try:
        if db.query(AvailableSubject).count() > 0:
            return  # already seeded — don't re-add (preserves admin deletions)
        class10 = [
            ("Hindi","201"),("English","202"),("Mathematics","211"),
            ("Science and Technology","212"),("Social Science","213"),
            ("Economics","214"),("Business Studies","215"),("Home Science","216"),
            ("Psychology","222"),("Indian Culture and Heritage","223"),
            ("Accountancy","224"),("Painting","225"),("Data Entry Operations","229"),
        ]
        class12 = [
            ("Hindi","301"),("English","302"),("Sanskrit","309"),
            ("Mathematics","311"),("Physics","312"),("Chemistry","313"),
            ("Biology","314"),("History","315"),("Geography","316"),
            ("Political Science","317"),("Economics","318"),("Business Studies","319"),
            ("Accountancy","320"),("Home Science","321"),("Psychology","328"),
            ("Computer Science","330"),("Sociology","331"),("Painting","332"),
            ("Environmental Science","333"),("Mass Communication","335"),
            ("Data Entry Operations","336"),("Introduction to Law","338"),
            ("Library and Information Science","339"),
        ]
        for name, code in class10:
            db.add(AvailableSubject(class_level="10", name=name, code=code, is_active=True))
        for name, code in class12:
            db.add(AvailableSubject(class_level="12", name=name, code=code, is_active=True))
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()
seed_subjects()

# ===== CATEGORY WORKSPACE BACKFILL (additive, idempotent) =====
# Creates NIOS + DU SOL categories, default feature flags, assigns every existing
# teacher to NIOS and mirrors their subjects. Safe to run on every boot.
try:
    support_models.seed_complaint_categories()
except Exception:
    pass
try:
    category_models.backfill_categories()
except Exception as _cat_err:
    try:
        print("category backfill skipped:", str(_cat_err)[:200])
    except Exception:
        pass

# ===== APP =====
app = FastAPI(
    title="MVS Foundation CRM API",
    description="Teacher · Student · Admin Portal Backend",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# ===== GLOBAL ERROR SAFETY NET =====
# Unhandled exceptions must still return a JSON response from INSIDE the CORS
# middleware. Without this, a crashed request answers with a bare proxy/uvicorn
# 500 page (no Access-Control-Allow-Origin header), the browser blocks it, and
# the portal shows a misleading "Could not reach the server" network error even
# though the server is up. This handler converts every crash into a readable
# JSON error so the real message always reaches the user.
from fastapi.responses import JSONResponse
import logging as _logging

# Per-request access logs (har ping/200 OK) band -> Railway ka 500 logs/sec flood + CPU kam.
_logging.getLogger("uvicorn.access").setLevel(_logging.WARNING)
_mvs_log = _logging.getLogger("mvs")

try:
    from production_core import TransitionError as _TransitionError
    @app.exception_handler(_TransitionError)
    async def _transition_error_handler(request, exc):
        # Illegal production lifecycle move — controlled state machine rejected it.
        return JSONResponse(status_code=400, content={"detail": str(exc) or "That action is not allowed for this task right now."})
except Exception:
    pass

@app.exception_handler(Exception)
async def _unhandled_exception_handler(request, exc):
    # EK concise line — poora 30-line traceback NAHI (warna pool-timeout pe log flood ho jaata hai).
    try:
        _mvs_log.error("ReqError %s %s -> %s: %s", request.method,
                       request.url.path, type(exc).__name__, str(exc)[:200])
    except Exception:
        pass
    return JSONResponse(
        status_code=500,
        content={"detail": "Something went wrong on the server — please try again in a moment. If it keeps happening, contact support."},
    )

# ===== DB POOL HEALTH: pre-ping on checkout (database.py ke bina bhi kaam karta hai) =====
# Railway MySQL idle connections drop kar deta hai. Bina pre-ping, pool DEAD
# connections serve karta hai -> query hang -> "QueuePool limit reached, timeout"
# -> login/ping tak fail. Har checkout par SELECT 1: dead connection discard karke
# fresh deta hai -> pool hamesha healthy. (= pool_pre_ping=True ka effect.)
try:
    from sqlalchemy import event as _sa_event, exc as _sa_exc
    from database import engine as _db_engine

    import time as _pool_time

    @_sa_event.listens_for(_db_engine, "checkin")
    def _mvs_pool_checkin(dbapi_conn, conn_record):
        try:
            conn_record.info["mvs_returned_at"] = _pool_time.time()
        except Exception:
            pass

    @_sa_event.listens_for(_db_engine, "checkout")
    def _mvs_pool_checkout_ping(dbapi_conn, conn_record, conn_proxy):
        # v167: SELECT 1 SIRF tab jab connection 30s+ idle raha ho (MySQL ne tab drop
        # kiya ho sakta hai). Busy load me connections turant reuse hote hain -> ping SKIP
        # -> har request par extra query NAHI -> DB par kaafi kam load, pool jaldi free.
        try:
            _ret = conn_record.info.get("mvs_returned_at", 0)
            if (_pool_time.time() - _ret) < 30:
                return
        except Exception:
            pass
        try:
            cur = dbapi_conn.cursor()
            cur.execute("SELECT 1")
            cur.close()
        except Exception:
            # dead connection -> pool ko batao discard karke naya banaye
            raise _sa_exc.DisconnectionError("stale DB connection - reconnecting")
    _mvs_log.warning("DB pool pre-ping (idle-only) enabled")

    # v166/v167: har naye connection par query-time + socket cap. Pool/DB pressure me
    # koi SELECT 10s se zyada nahi chalti aur dead socket 15s me error deta hai -> connection
    # turant pool me wapas -> baaki requests chalti rehti hain (death spiral tuit jaata hai).
    @_sa_event.listens_for(_db_engine, "connect")
    def _mvs_conn_query_timeout(dbapi_conn, conn_record):
        try:
            conn_record.info["mvs_returned_at"] = _pool_time.time()
        except Exception:
            pass
        try:
            _sock = getattr(dbapi_conn, "_sock", None)
            if _sock is not None:
                _sock.settimeout(15)
        except Exception:
            pass
        try:
            cur = dbapi_conn.cursor()
            try:
                cur.execute("SET SESSION max_execution_time = 10000")   # 10s cap (MySQL, ms)
            except Exception:
                pass
            cur.close()
        except Exception:
            pass
except Exception as _e:
    try:
        _mvs_log.error("pool pre-ping setup failed: %s", _e)
    except Exception:
        pass

# ===== CORS =====
# allow_credentials must be False when using "*" so that local HTML files
# (file:// origin = "null") and any browser can connect without CORS errors.
frontend_url = os.getenv("FRONTEND_URL", "*")
if frontend_url == "*":
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[frontend_url],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# ===== GZIP: responses compress karo (HTML/JSON ~70-80% chhoti -> egress bill + speed) =====
from fastapi.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=500)

# ===== SECURITY HEADERS (defense-in-depth; safe for an inline-heavy app) =====
# No Content-Security-Policy here on purpose — a strict CSP would break the portal's inline
# scripts/CDN/R2 images. These headers are universally safe and block the common attacks:
# MIME-sniffing, clickjacking, referrer leakage, and force HTTPS (Railway is HTTPS-only).
@app.middleware("http")
async def _mvs_security_headers(request, call_next):
    resp = await call_next(request)
    try:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=()")
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        resp.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    except Exception:
        pass
    return resp

# ===== SECRET_KEY health check (the single most important admin-security control) =====
try:
    import security as _sec
    if getattr(_sec, "SECRET_IS_WEAK", False):
        _mvs_log.critical(
            "SECURITY: SECRET_KEY is weak/default — ANY admin token can be forged. "
            "Set a strong SECRET_KEY env var (32+ random chars) on the server NOW.")
except Exception:
    pass

# ===== ROUTERS =====
# The legacy registration handler accepts a role. Keep student onboarding
# intact, but apply the same staff provisioning boundary as the admin UI.
from fastapi import Depends, Request, HTTPException
from starlette.concurrency import run_in_threadpool


def _authorize_staff_registration(request, token, role):
    from database import SessionLocal
    from security import get_current_user
    with SessionLocal() as db:
        actor = get_current_user(request, token, db)
        if actor.role != models.UserRole.admin:
            raise HTTPException(403, "Administrator access required.")
        grants = actor.allowed_sections
        if grants is None:
            return
        if role == "teacher" and isinstance(grants, list) and "teachers" in grants:
            return
        raise HTTPException(403, "You do not have access to create this account.")


async def _guard_legacy_registration(request: Request):
    if getattr(request.scope.get("route"), "path", "") != "/api/auth/register":
        return
    # The request body has already been parsed and cached by FastAPI.
    from security import oauth2_scheme
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(422, "A registration form is required.")
    if isinstance(body, dict) and body.get("role") != "student":
        await run_in_threadpool(_authorize_staff_registration, request, await oauth2_scheme(request), body.get("role"))


app.include_router(auth_routes.router, dependencies=[Depends(_guard_legacy_registration)])
app.include_router(teacher_routes.router)
import exam_marks
app.include_router(exam_marks.router)
app.include_router(admin_routes.router)
app.include_router(student_routes.router)
if _faculty_ready:
    admin_routes.faculty_api = student_routes.faculty_api = faculty_routes
    app.include_router(faculty_routes.router)
app.include_router(ext_materials.router)
app.include_router(syllabus_routes.router)
app.include_router(video_tasks.router)
app.include_router(production_routes.router)
app.include_router(editor_routes.router)
app.include_router(youtuber_routes.router)
app.include_router(public_routes.router)
app.include_router(graphics_routes.router)
app.include_router(translation_routes.router)
app.include_router(category_routes.router)
app.include_router(homework_routes.router)
app.include_router(service_chat_routes.router)
app.include_router(push_routes.router)
app.include_router(sales_routes.router)
app.include_router(support_routes.router)
try:
    import app_content_routes   # App Tutorial / Live Classes video content (additive)
    app.include_router(app_content_routes.router)
except Exception as _e:
    print("app_content_routes not loaded:", _e)
import academic_calendar
app.include_router(academic_calendar.router)
try:
    import community_routes
    app.include_router(community_routes.router)
except Exception as _e:
    print("community_routes not loaded:", _e)

# ===== ROOT =====
# ===== ROOT: serve the portal =====
# If mvs_portal_connected.html sits next to this file in the repo, the portal
# opens directly at the Railway URL. If the file is missing, the old JSON
# status reply is returned so nothing ever breaks.
from fastapi.responses import FileResponse

_PORTAL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "mvs_portal_connected.html")

# Portal ka bada JS ab alag file me (browser ise CACHE karta hai -> refresh par
# 304, re-download nahi -> egress bahut kam + fast). FileResponse ETag/Last-Modified
# khud set karta hai, isliye update karne par browser naya le lega.
_APP_JS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mvs_app.js")

# --- True 304 handling: plain FileResponse route return NEVER honours If-None-Match,
# so har load par poora 3.1MB JS + 599KB HTML dobara jaata tha (bahut bada egress).
# Ye helper khud ETag check karke 304 (khaali body) return karta hai -> repeat load par
# egress ~0. Deploy par file badalti hai -> ETag badalta hai -> browser nayi copy le leta hai.
from fastapi import Request as _Request
from starlette.responses import Response as _Response

def _file_etag(path):
    try:
        st = os.stat(path)
        return 'W/"%x-%x"' % (int(st.st_mtime), st.st_size)
    except Exception:
        return None

def _cached_file(request, path, media_type, immutable=False):
    et = ('W/"' + _js_version() + '"') if path == _APP_JS_FILE else _file_etag(path)
    # immutable=True sirf VERSIONED url (?v=<hash>) ke liye: har deploy par url badalta hai, isliye
    # 1-saal immutable cache 100% safe hai -> CLOUDFLARE ise edge par cache kar leta hai -> har
    # fresh load/deploy par ye 3MB JS Railway se NAHI, Cloudflare se aata hai -> Railway EGRESS ~0.
    # (Pehle max-age=0,must-revalidate tha -> Cloudflare cache nahi karta tha -> har visitor/deploy
    #  par poora JS Railway se jaata tha = bada egress bill.)
    cc = ("public, max-age=31536000, immutable" if immutable
          else "public, max-age=0, must-revalidate")
    if et and (request.headers.get("if-none-match") == et):
        return _Response(status_code=304, headers={"ETag": et, "Cache-Control": cc, "Vary": "Accept-Encoding"})
    headers = {"Cache-Control": cc}
    if et:
        headers["ETag"] = et
    if path == _APP_JS_FILE:
        headers["Vary"] = "Accept-Encoding"
        encodings = {item.strip().lower() for item in request.headers.get("accept-encoding", "").split(",")}
        if "gzip" in encodings and "range" not in request.headers:
            headers["Content-Encoding"] = "gzip"
            return _Response(content=_compressed_app_script(et), media_type=media_type, headers=headers)
    return FileResponse(path, media_type=media_type, headers=headers)

@app.get("/mvs_app.js")
def _serve_app_js(request: _Request):
    if os.path.exists(_APP_JS_FILE):
        # ?v=<version> ke saath aaya (HTML hamesha versioned src deta hai) -> immutable long-cache
        # (Cloudflare cache -> egress ~0). Bina version wale bare hit par revalidate (safety: kabhi
        # stale JS na serve ho).
        _versioned = (request.query_params.get("v") == _js_version())
        return _cached_file(request, _APP_JS_FILE, "application/javascript", immutable=_versioned)
    return JSONResponse(status_code=404, content={"detail": "mvs_app.js not found"})


# ===== Web Push: service worker + manifest (same-origin, root scope) =====
_SERVICE_WORKER_JS = """/* MVS Foundation — push service worker */
self.addEventListener('install', function(e){ self.skipWaiting(); });
self.addEventListener('activate', function(e){ e.waitUntil(self.clients.claim()); });
self.addEventListener('push', function(e){
  var d = {};
  try { d = e.data ? e.data.json() : {}; } catch(err){ try { d = { title:'MVS Foundation', body:(e.data&&e.data.text())||'' }; } catch(_){ d = {}; } }
  var title = d.title || 'MVS Foundation';
  var opts = {
    body: d.body || '',
    icon: d.icon || '/push-icon.png',
    badge: '/push-badge.png',
    tag: d.tag || undefined,
    renotify: !!d.tag,
    data: { url: d.url || '/', portal: d.portal || '' },
    vibrate: [90, 40, 90]
  };
  // Ask visible student tabs to check their own authenticated inbox. No content or identifiers are broadcast.
  var refresh = Promise.resolve();
  if ((d.portal || _mvsPortalOf(d.url || '/')) === 'student') {
    refresh = self.clients.matchAll({ type:'window', includeUncontrolled:true }).then(function(tabs){
      tabs.forEach(function(tab){
        if (_mvsPortalOf(tab.url)==='student' && tab.visibilityState!=='hidden') {
          try{ tab.postMessage({type:'mvs_inbox_changed'}); }catch(_){}
        }
      });
    }).catch(function(){});
  }
  e.waitUntil(Promise.all([self.registration.showNotification(title, opts),refresh]));
});
function _mvsPortalOf(u){
  try{
    var p = new URL(u, self.location.origin).pathname.toLowerCase();
    var m = p.match(/^\\/(teacher|student|admin|production|editor|graphics|youtuber)(\\/|$)/);
    if (m) return m[1];
    // STUDENT portal sirf ROOT '/' par serve hoti hai (koi /student route nahi) -> root ko 'student' maano,
    // taaki student ka notification uske pehle se khule window ko focus kare, naya tab na khole.
    if (p === '/' || p === '') return 'student';
    return '';
  }catch(_){ return ''; }
}
self.addEventListener('notificationclick', function(e){
  e.notification.close();
  var data = e.notification.data || {};
  var url = data.url || '/';
  // Target app (portal) — backend payload me bhejta hai; warna url se nikaalo. Isse teacher ka
  // notification student app pe nahi khulega: sirf SAHI portal ka window focus karo.
  var portal = data.portal || _mvsPortalOf(url);
  e.waitUntil(clients.matchAll({ type:'window', includeUncontrolled:true }).then(function(cl){
    for (var i=0;i<cl.length;i++){
      if (cl[i].url.indexOf(self.location.origin) === 0 && 'focus' in cl[i]
          && (!portal || _mvsPortalOf(cl[i].url) === portal)){
        // App PEHLE SE khula hai -> focus karo. iOS PWA me navigate() bharosemand nahi, isliye
        // deep-link URL postMessage se bhi bhejo -> app bina reload SAHI section khol lega.
        cl[i].focus();
        try { cl[i].postMessage({ type:'mvs_deeplink', url:url }); } catch(_){}
        if (cl[i].navigate) { try { cl[i].navigate(url); } catch(_){} }
        return;
      }
    }
    if (clients.openWindow) return clients.openWindow(url);
  }));
});
// R12.38. Only top-level portal navigations get a self-contained recovery screen.
// No Cache Storage. API responses, documents, downloads, uploads and public tests pass through.
const etConnectionPage="<!doctype html><html lang=\\"en\\"><head><meta charset=\\"utf-8\\">\\n<meta name=\\"viewport\\" content=\\"width=device-width, initial-scale=1, viewport-fit=cover\\">\\n<meta name=\\"theme-color\\" content=\\"#0c263d\\"><meta name=\\"apple-mobile-web-app-capable\\" content=\\"yes\\">\\n<title>Exam Tutor · Reconnect</title><style>body{margin:0;background:#0c263d}</style></head>\\n<body><script>// R12.38. This screen is bundled with both startup paths. It never needs an API response or cached account.\\nwindow.etReconnect38 = function(resume){\\n  if(document.getElementById('et38-connection'))return;\\n  const root=document.createElement('dialog');\\n  root.id='et38-connection';\\n  root.setAttribute('aria-labelledby','et38-title');\\n  root.setAttribute('aria-describedby','et38-info');\\n  root.innerHTML=\\"<style>\\\\n#et38-connection {\\\\n  --ink:#102e44;--muted:#486575;--page:#f0f6f8;--paper:white;--line:#d8e6ea;--action:#007568;--on:#fff;\\\\n  position:fixed;inset:0;z-index:2147483647;margin:0;padding:0;border:0;max-width:none;max-height:none;\\\\n  width:100%;height:100%;height:100dvh;overflow:auto;overscroll-behavior:contain;\\\\n  color:var(--ink);background:var(--page);font:normal 16px/1.5 -apple-system,BlinkMacSystemFont,\\\\\\"Segoe UI\\\\\\",system-ui,sans-serif;\\\\n  text-align:center;-webkit-font-smoothing:antialiased;letter-spacing:normal;\\\\n}\\\\n#et38-connection[data-night] {\\\\n  color-scheme:dark;--ink:#f3f9fc;--muted:#b6cbd8;--page:#071826;--paper:#102b3e;\\\\n  --line:#234557;--action:#6ce4ca;--on:#092d35;\\\\n}\\\\n#et38-connection::backdrop{background:#0c263d}\\\\n#et38-connection *{box-sizing:border-box}\\\\n#et38-connection .et38-wrap {\\\\n  min-height:100%;display:flex;align-items:center;justify-content:center;\\\\n  padding:calc(20px + env(safe-area-inset-top,0px)) calc(16px + env(safe-area-inset-right,0px)) calc(20px + env(safe-area-inset-bottom,0px)) calc(16px + env(safe-area-inset-left,0px));\\\\n}\\\\n#et38-connection .et38-card {\\\\n  width:min(100%,396px);border:1px solid var(--line);border-radius:24px;overflow:hidden;\\\\n  background:var(--paper);box-shadow:0 18px 46px -20px #09354835;\\\\n}\\\\n#et38-connection .et38-brand {\\\\n  background:radial-gradient(circle at 85% 42%,#126868,transparent 54%),#0c283f;\\\\n  display:flex;gap:12px;align-items:center;text-align:left;padding:19px 23px;color:#fff\\\\n}\\\\n#et38-connection .et38-brand svg{flex:none}\\\\n#et38-connection .et38-name{font-size:20px;font-weight:750;letter-spacing:-.7px;line-height:1.2}\\\\n#et38-connection .et38-name span{color:#8ef1dc}\\\\n#et38-connection .et38-brand small{color:#cde4e9;font-size:13px;font-weight:500}\\\\n#et38-connection .et38-main{padding:24px}\\\\n#et38-connection .et38-hero{display:block;margin:0 auto 15px;max-width:100%}\\\\n#et38-connection h1{outline:none;font:inherit;font-weight:740;font-size:clamp(23px,5.8vw,27px);letter-spacing:-.7px;line-height:1.25;margin:0;color:inherit}\\\\n#et38-connection p{font:inherit;font-size:15px;line-height:1.6;color:var(--muted);margin:10px auto 22px;max-width:33ch}\\\\n#et38-connection button {\\\\n  font:inherit;font-weight:650;border:0;border-radius:13px;cursor:pointer;padding:13px 15px;\\\\n  background:var(--action);color:var(--on);width:100%;min-height:50px;display:flex;align-items:center;justify-content:center;gap:9px;\\\\n}\\\\n#et38-connection button:disabled{opacity:.76;cursor:wait}\\\\n#et38-connection button:focus-visible{outline:3px solid var(--action);outline-offset:4px}\\\\n#et38-connection button:active{filter:brightness(.92)}\\\\n#et38-connection .et38-hint{font-size:13px;color:var(--muted);font-weight:500;line-height:1.5;margin:14px auto 0}\\\\n@media (max-height:490px){#et38-connection .et38-hero{display:none}#et38-connection .et38-main{padding:18px 22px}}\\\\n@media (prefers-reduced-motion:no-preference){#et38-connection button:disabled svg{animation:et38-turn .85s linear infinite}@keyframes et38-turn{to{transform:rotate(360deg)}}}\\\\n</style>\\\\n<div class=\\\\\\"et38-wrap\\\\\\">\\\\n <div class=\\\\\\"et38-card\\\\\\">\\\\n  <div class=\\\\\\"et38-brand\\\\\\">\\\\n   <svg aria-hidden=\\\\\\"true\\\\\\" width=\\\\\\"40\\\\\\" height=\\\\\\"40\\\\\\" viewBox=\\\\\\"0 0 40 40\\\\\\" fill=\\\\\\"none\\\\\\">\\\\n    <rect x=\\\\\\"1\\\\\\" y=\\\\\\"1\\\\\\" width=\\\\\\"38\\\\\\" height=\\\\\\"38\\\\\\" rx=\\\\\\"12\\\\\\" fill=\\\\\\"#a1eee5\\\\\\" fill-opacity=\\\\\\".1\\\\\\" stroke=\\\\\\"#6fdacd\\\\\\" stroke-opacity=\\\\\\".42\\\\\\"/>\\\\n    <path d=\\\\\\"M20 14C17 11 13 11 9 11V27C13 27 17 27 20 30C23 27 27 27 31 27V11C27 11 23 11 20 14Z\\\\\\" stroke=\\\\\\"#f1fffc\\\\\\" stroke-width=\\\\\\"2\\\\\\" stroke-linejoin=\\\\\\"round\\\\\\"/>\\\\n    <path d=\\\\\\"M20 15V29\\\\\\" stroke=\\\\\\"#85f7db\\\\\\" stroke-width=\\\\\\"2\\\\\\"/>\\\\n   </svg>\\\\n   <div><div class=\\\\\\"et38-name\\\\\\">Exam<span>Tutor</span></div><small>MVS Foundation<span class=\\\\\\"et38-role\\\\\\"></span></small></div>\\\\n  </div>\\\\n  <div class=\\\\\\"et38-main\\\\\\">\\\\n   <svg class=\\\\\\"et38-hero\\\\\\" aria-hidden=\\\\\\"true\\\\\\" width=\\\\\\"178\\\\\\" height=\\\\\\"104\\\\\\" viewBox=\\\\\\"0 0 178 104\\\\\\" fill=\\\\\\"none\\\\\\">\\\\n    <circle cx=\\\\\\"89\\\\\\" cy=\\\\\\"52\\\\\\" r=\\\\\\"51\\\\\\" fill=\\\\\\"#2bc9a7\\\\\\" opacity=\\\\\\".09\\\\\\"/>\\\\n    <circle cx=\\\\\\"89\\\\\\" cy=\\\\\\"52\\\\\\" r=\\\\\\"40\\\\\\" fill=\\\\\\"#21bd9a\\\\\\" opacity=\\\\\\".12\\\\\\"/>\\\\n    <path d=\\\\\\"M35 31h-8m4-4v8m111 42h10m-5-5v10\\\\\\" stroke=\\\\\\"#37b79e\\\\\\" stroke-width=\\\\\\"2\\\\\\" stroke-linecap=\\\\\\"round\\\\\\"/>\\\\n    <circle cx=\\\\\\"41\\\\\\" cy=\\\\\\"77\\\\\\" r=\\\\\\"3\\\\\\" stroke=\\\\\\"#7b9eac\\\\\\" stroke-width=\\\\\\"2\\\\\\"/><circle cx=\\\\\\"143\\\\\\" cy=\\\\\\"25\\\\\\" r=\\\\\\"3\\\\\\" fill=\\\\\\"#56cbb4\\\\\\"/>\\\\n    <path d=\\\\\\"M63 44l1-1m13-8c14-5 29-2 38 9M73 55c3-3 5-4 8-5m13-1c4 1 8 3 11 6m-22 10c4-3 8-3 12 0M64 28l50 50\\\\\\" stroke=\\\\\\"var(--action)\\\\\\" stroke-width=\\\\\\"5\\\\\\" stroke-linejoin=\\\\\\"round\\\\\\" stroke-linecap=\\\\\\"round\\\\\\"/>\\\\n    <circle cx=\\\\\\"89\\\\\\" cy=\\\\\\"75\\\\\\" r=\\\\\\"3.2\\\\\\" fill=\\\\\\"var(--action)\\\\\\"/>\\\\n   </svg>\\\\n   <h1 id=\\\\\\"et38-title\\\\\\" tabindex=\\\\\\"-1\\\\\\" autofocus>You’re offline</h1>\\\\n   <p id=\\\\\\"et38-info\\\\\\">Connect to Wi-Fi or mobile data to open your workspace.</p>\\\\n   <button type=\\\\\\"button\\\\\\">\\\\n    <svg aria-hidden=\\\\\\"true\\\\\\" width=\\\\\\"20\\\\\\" height=\\\\\\"20\\\\\\" viewBox=\\\\\\"0 0 24 24\\\\\\" fill=\\\\\\"none\\\\\\" stroke=\\\\\\"currentColor\\\\\\" stroke-width=\\\\\\"2\\\\\\" stroke-linecap=\\\\\\"round\\\\\\" stroke-linejoin=\\\\\\"round\\\\\\"><path d=\\\\\\"M3 11a9 9 0 0 1 16-5l2 3m0-6v6h-6M21 13a9 9 0 0 1-16 5l-2-3m0 6v-6h6\\\\\\"/></svg>\\\\n    <span>Try again</span>\\\\n   </button>\\\\n   <div role=\\\\\\"status\\\\\\" aria-live=\\\\\\"polite\\\\\\" class=\\\\\\"et38-hint\\\\\\">We’ll retry when you’re back online.</div>\\\\n  </div>\\\\n </div>\\\\n</div>\\";\\n  const path=location.pathname.replace(/\\\\/+$/,'');\\n  const role=({'/teacher':'Teacher','/admin':'Admin','/production':'Production','/graphics':'Graphics',\\n    '/editor':'Editor','/youtuber':'Studio','/portal':'','/student':'Student','':'Student'})[path];\\n  if(role)root.querySelector('.et38-role').textContent=' · '+role;\\n  let theme;\\n  try{theme=localStorage.getItem(path==='/teacher'?'et_teacher_theme':path==='/admin'?'et_admin_theme':'et_login_theme');}catch(_){}\\n  if(theme==='dark'||(!theme&&window.matchMedia?.('(prefers-color-scheme:dark)').matches))root.setAttribute('data-night','');\\n  const button=root.querySelector('button'), label=button.querySelector('span'), hint=root.querySelector('.et38-hint');\\n  const title=root.querySelector('h1'), info=root.querySelector('p');\\n  function explain(){\\n    const offline=navigator.onLine===false;\\n    title.textContent=offline?'You’re offline':'Can’t reach Exam Tutor';\\n    info.textContent=offline?'Connect to Wi-Fi or mobile data to '+(resume?'continue where you left off.':'open your workspace.'):\\n      'Check your connection and try again in a moment.';\\n  }\\n  explain();\\n  root.addEventListener('cancel',e=>e.preventDefault());\\n  document.body.appendChild(root);\\n  if(root.showModal)root.showModal();\\n  else{root.setAttribute('open','');button.focus();}\\n  let busy=false, attempts=0, repeat;\\n  function stop(){\\n    clearTimeout(repeat);\\n    window.removeEventListener('online',reconnect);\\n    window.removeEventListener('offline',explain);\\n    document.removeEventListener('visibilitychange',visible);\\n    window.removeEventListener('pageshow',restored);\\n    if(!resume)navigator.serviceWorker?.removeEventListener('message',rememberLink,true);\\n    root.close?.();root.remove();\\n  }\\n  async function retry(){\\n    if(busy||!root.isConnected)return;\\n    clearTimeout(repeat);\\n    busy=button.disabled=true;\\n    label.textContent='Connecting…';hint.textContent='Checking the connection…';\\n    try{\\n      if(resume){await resume();stop();return;}\\n      // Avoid reloading into the same dead connection, including a captive portal.\\n      const ctrl=new AbortController();\\n      const limit=setTimeout(()=>ctrl.abort(),6500);\\n      try{\\n        const r=await fetch('/health',{cache:'no-store',credentials:'omit',redirect:'error',signal:ctrl.signal});\\n        if(!r.ok||(await r.json()).status!=='ok')throw Error();\\n      }finally{clearTimeout(limit);}\\n      location.reload(); // Keep the original portal, notification query and fragment.\\n    }catch(_){\\n      busy=button.disabled=false;label.textContent='Try again';explain();\\n      hint.textContent='Still disconnected. Please try again.';\\n      if(attempts>0&&attempts<4&&!document.hidden&&navigator.onLine!==false){\\n        repeat=setTimeout(reconnect,attempts*3000);\\n      }\\n    }\\n  }\\n  function reconnect(){if(!document.hidden){attempts++;retry();}}\\n  function visible(){if(navigator.onLine!==false)reconnect();}\\n  function restored(e){if(e.persisted)visible();}\\n  button.addEventListener('click',()=>{attempts=0;retry();});\\n  // An installed iOS window may only receive postMessage when a notification opens.\\n  // Remember only a link to this same portal. The normal router handles it after login.\\n  function rememberLink(event){\\n    if(!root.isConnected||!event.source||event.source!==navigator.serviceWorker.controller||\\n       event.data?.type!=='mvs_deeplink'||typeof event.data.url!=='string')return;\\n    try{\\n      const link=new URL(event.data.url,location.origin);\\n      const target=link.pathname.replace(/\\\\/+$/,'');\\n      if(link.origin!==location.origin||link.username||link.password||target!==path)return;\\n      history.replaceState(history.state,'',link.href);\\n      event.stopImmediatePropagation();\\n    }catch(_){}\\n  }\\n  if(!resume)navigator.serviceWorker?.addEventListener('message',rememberLink,true);\\n  window.addEventListener('online',reconnect);\\n  window.addEventListener('offline',explain);\\n  document.addEventListener('visibilitychange',visible);\\n  window.addEventListener('pageshow',restored);\\n};\\nwindow.etReconnect38();</script></body></html>";
self.addEventListener('fetch',function(event){
  const req=event.request;
  if(req.method!=='GET'||req.mode!=='navigate'||(req.destination&&req.destination!=='document'))return;
  const u=new URL(req.url);
  if(u.origin!==self.location.origin||!/^\\/(?:student|teacher|admin|production|editor|graphics|youtuber|portal)?\\/?$/.test(u.pathname))return;
  event.respondWith((async()=>{
    const ctrl=new AbortController();
    const limit=setTimeout(()=>ctrl.abort(),18000);
    try{
      // Revalidate the versioned shell ETag on every launch. Keep redirects and denials intact.
      const response=await fetch(req,{cache:'no-cache',signal:ctrl.signal});
      if(![502,503,504].includes(response.status))return response;
    }catch(_){}finally{clearTimeout(limit);}
    return new Response(etConnectionPage,{status:503,headers:{
      'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store',
      'Referrer-Policy':'no-referrer','X-Content-Type-Options':'nosniff',
      'Content-Security-Policy':"default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'self'; base-uri 'none'"
    }});
  })());
});
"""

_MANIFEST_JSON = """{
  "name": "MVS Foundation",
  "short_name": "MVS",
  "start_url": "/",
  "display": "standalone",
  "background_color": "#0c263d",
  "theme_color": "#14213d",
  "icons": [
    { "src": "/push-icon.png", "sizes": "192x192", "type": "image/png" },
    { "src": "/push-icon.png", "sizes": "512x512", "type": "image/png" }
  ]
}"""


@app.get("/service-worker.js")
def _serve_service_worker():
    from fastapi.responses import Response as _R
    return _R(content=_SERVICE_WORKER_JS, media_type="application/javascript",
              headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache, no-store, must-revalidate"})


_LOGO_PNG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.png")


_PUSH_ICON_CACHE = {"data": None}


def _build_push_icon():
    """512x512 app/notification icon — asli MVS logo centered on matching bg (maskable-safe)."""
    try:
        from PIL import Image
        import io
        src = Image.open(_LOGO_PNG_FILE).convert("RGBA")
        size = 512
        try:
            bg = src.getpixel((2, 2))
            if len(bg) == 4 and bg[3] < 20:
                bg = (20, 33, 61, 255)       # transparent corner -> brand navy
            else:
                bg = (bg[0], bg[1], bg[2], 255)
        except Exception:
            bg = (20, 33, 61, 255)
        canvas = Image.new("RGBA", (size, size), bg)
        inner = int(size * 0.80)             # 80% -> maskable safe zone
        logo = src.copy()
        logo.thumbnail((inner, inner), Image.LANCZOS)
        canvas.alpha_composite(logo, ((size - logo.width) // 2, (size - logo.height) // 2))
        out = io.BytesIO()
        canvas.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        try:
            with open(_LOGO_PNG_FILE, "rb") as f:
                return f.read()
        except Exception:
            return b""


@app.get("/push-icon.png")
def _serve_push_icon():
    from fastapi.responses import Response as _R
    if _PUSH_ICON_CACHE["data"] is None:
        _PUSH_ICON_CACHE["data"] = _build_push_icon()
    d = _PUSH_ICON_CACHE["data"]
    if not d:
        return JSONResponse(status_code=404, content={"detail": "icon not found"})
    return _R(content=d, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


# ===== Per-portal premium app icons (name likha hua) — icons/<portal>.png + <portal>_mask.png
_APP_ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
_APP_ICON_CACHE = {}


@app.get("/app-icon/{fname}")
def _serve_app_icon(fname: str):
    """Har portal ka alag premium icon.
       '<portal>.png'        -> 512 any
       '<portal>_mask.png'   -> 512 maskable
       '<portal>-192.png'    -> 192 any (backend downscale)
       '<portal>_mask-192.png' -> 192 maskable (downscale)
    File icons/ folder se aati hai; na mile to generic MVS push-icon fallback."""
    from fastapi.responses import Response as _R
    import re as _re
    name = (fname or "").strip()
    m = _re.match(r"^([a-z]+)(_mask)?(-192)?\.png$", name)
    if not m:
        return JSONResponse(status_code=404, content={"detail": "bad icon name"})
    portal = m.group(1)
    is_mask = bool(m.group(2))
    is_192 = bool(m.group(3))
    if portal not in {p[0] for p in _APP_PORTALS}:
        return JSONResponse(status_code=404, content={"detail": "unknown portal icon"})
    if name in _APP_ICON_CACHE:
        data = _APP_ICON_CACHE[name]
    else:
        src_name = portal + ("_mask" if is_mask else "") + ".png"
        fpath = os.path.join(_APP_ICON_DIR, src_name)
        data = None
        # Legacy student PNGs have the old title baked into the bitmap. For both
        # student purposes use the existing mask-safe MVS mark generated from logo.png.
        if portal != "student" and os.path.exists(fpath):
            try:
                with open(fpath, "rb") as f:
                    data = f.read()
            except Exception:
                data = None
        if data is None:  # fallback: generic MVS icon so manifest kabhi toote na
            if _PUSH_ICON_CACHE["data"] is None:
                _PUSH_ICON_CACHE["data"] = _build_push_icon()
            data = _PUSH_ICON_CACHE["data"]
        if is_192 and data:  # 512 source ko 192 me downscale (manifest size match)
            try:
                from PIL import Image
                import io as _io
                im = Image.open(_io.BytesIO(data)).convert("RGBA").resize((192, 192), Image.LANCZOS)
                _b = _io.BytesIO()
                im.save(_b, format="PNG")
                data = _b.getvalue()
            except Exception:
                pass
        _APP_ICON_CACHE[name] = data
    if not data:
        return JSONResponse(status_code=404, content={"detail": "icon not found"})
    return _R(content=data, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/manifest.webmanifest")
def _serve_manifest(start: str = "/"):
    """Dynamic manifest — start_url us portal ka jahan se install hua (teacher/admin/student).
    Isse har portal ka alag home-screen app apne hi portal par khulta hai."""
    from fastapi.responses import Response as _R
    import json as _json
    allowed = {"/", "/student", "/teacher", "/admin", "/production",
               "/editor", "/youtuber", "/graphics"}
    s = start if start in allowed else "/"
    names = {"/teacher": "Exam Tutor Teacher", "/admin": "MVS Admin", "/production": "MVS Production",
             "/editor": "MVS Editor", "/youtuber": "MVS Studio", "/graphics": "MVS Graphics"}
    nm = names.get(s, "Exam Tutor")
    # Har portal ka apna premium app-icon (name likha hua) — icons/<key>.png
    key = (s.strip("/") or "student")
    if key not in {p[0] for p in _APP_PORTALS}:
        key = "student"
    icon_any = "/app-icon/%s.png" % key
    icon_any192 = "/app-icon/%s-192.png" % key
    icon_mask = "/app-icon/%s_mask.png" % key
    icon_mask192 = "/app-icon/%s_mask-192.png" % key
    if key == "student":
        # Rotate icon URLs so installed web apps can drop the previous embedded name.
        icon_any, icon_any192, icon_mask, icon_mask192 = (
            url + "?v=et1" for url in (icon_any, icon_any192, icon_mask, icon_mask192)
        )
    man = {
        "name": nm,
        "short_name": nm,
        "description": "MVS Foundation — class updates, study material, tests and notices for NIOS students.",
        "id": (s if s != "/" else "/student"),
        "start_url": (s if s != "/" else "/"),
        "scope": "/",
        "lang": "en",
        "dir": "ltr",
        "categories": ["education"],
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#101d3c",
        "theme_color": "#14213d",
        "icons": [
            {"src": icon_any192, "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": icon_any, "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": icon_mask192, "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": icon_mask, "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    if s == "/teacher":
        # Stable application ID and start URL retain existing standalone installations.
        man.update({
            "short_name": "MVS Teacher",
            "description": "Exam Tutor for MVS teachers. Classes, assignments and student conversations.",
            "theme_color": "#0c263d",
            "background_color": "#0c263d",
            "shortcuts": [
                {"name": "My tasks", "url": "/teacher?tool=vtasks"},
                {"name": "Timetable", "url": "/teacher?tool=timetable"},
                {"name": "DPP practice", "url": "/teacher?tool=dpp"},
            ],
        })
    return _R(content=_json.dumps(man), media_type="application/manifest+json",
              headers={"Cache-Control": "public, max-age=600"})


# ===== Mobile Apps (APK) — har portal ka alag Android app =====
# Portal list: (key, Display name, 1-line description, accent color)
_APP_PORTALS = [
    ("student",    "Exam Tutor",     "Timetable, materials, tests & doubts", "#007968"),
    ("teacher",    "Teacher App",    "Classes, DPP, doubts & reports",       "#4f46e5"),
    ("admin",      "Admin App",      "Approvals, students & teachers",        "#2563eb"),
    ("production", "Production App", "Video pipeline, tasks & schedule",      "#059669"),
    ("editor",     "Editor App",     "Editing tasks & submissions",           "#7c3aed"),
    ("graphics",   "Graphics App",   "Thumbnail design tasks & delivery",     "#e11d48"),
    ("youtuber",   "YouTuber App",   "Upload schedule & publishing",          "#dc2626"),
]
_APP_KEYS = {p[0] for p in _APP_PORTALS}
_APK_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "apks")


def _find_apk(key):
    """'<key>.apk' ko case-insensitive dhoondo — Student.apk / student.apk / STUDENT.apk sab chalein
    (Linux case-sensitive hai, isliye GitHub pe jo bhi case ho match ho jaaye)."""
    exact = os.path.join(_APK_DIR, key + ".apk")
    if os.path.exists(exact):
        return exact
    target = (key + ".apk").lower()
    try:
        for fn in os.listdir(_APK_DIR):
            if fn.lower() == target:
                return os.path.join(_APK_DIR, fn)
    except Exception:
        pass
    return None


@app.get("/api/apps")
def _apps_list():
    """Har portal ke Android app (APK) ki availability.
    Source: repo ke 'apks/<portal>.apk' file (kisi bhi case me), YA env APK_<PORTAL>_URL.
    Landing page ka 'Download Apps' section isi se banta hai."""
    out = []
    for key, label, desc, color in _APP_PORTALS:
        env_url = (os.getenv("APK_%s_URL" % key.upper()) or "").strip()
        fpath = _find_apk(key)
        url = ""
        size = 0
        available = False
        if env_url:
            url = env_url
            available = True
        elif fpath:
            url = "/apps/%s.apk" % key
            available = True
            try:
                size = os.path.getsize(fpath)
            except Exception:
                size = 0
        out.append({
            "key": key, "label": label, "desc": desc, "color": color,
            "available": available, "url": url,
            "size_mb": (round(size / 1048576.0, 1) if size else 0),
        })
    return {"apps": out, "any": any(a["available"] for a in out)}


@app.get("/apps/{portal}.apk")
def _serve_apk(portal: str, request: _Request):
    """APK file download (repo apks/<portal>.apk). Agar env APK_<PORTAL>_URL set hai to
    seedha wahan redirect — bade files ke liye external hosting (R2/Drive) use kar sakte hain."""
    from fastapi import HTTPException as _HX
    portal = (portal or "").lower().strip()
    if portal not in _APP_KEYS:
        raise _HX(404, "App not found")
    env_url = (os.getenv("APK_%s_URL" % portal.upper()) or "").strip()
    if env_url:
        from fastapi.responses import RedirectResponse as _RR
        return _RR(env_url, status_code=302)
    fpath = _find_apk(portal)
    if not fpath:
        raise _HX(404, "APK not uploaded yet")
    from fastapi.responses import FileResponse as _FR
    return _FR(
        fpath,
        media_type="application/vnd.android.package-archive",
        filename="MVS-%s.apk" % portal,
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/.well-known/assetlinks.json")
def _assetlinks():
    """Android TWA/APP verification — har portal ka alag app (alag package name).
    Har app ka PWABuilder zip ek assetlinks.json deta hai; uska pura content us portal ke
    env var me daal do, ye route sabko merge karke ek list serve karta hai.
      Env (per-app, recommended): ANDROID_ASSETLINKS_STUDENT, _TEACHER, _ADMIN,
        _PRODUCTION, _EDITOR, _GRAPHICS, _YOUTUBER  (har ek = us app ki assetlinks.json)
      Env (override): ANDROID_ASSETLINKS (pura combined JSON list) — merge me jud jaata hai
      Env (single fallback): ANDROID_PACKAGE + ANDROID_CERT_SHA256 (comma-sep)"""
    from fastapi.responses import Response as _R
    import json as _json

    combined = []

    def _add(blob):
        blob = (blob or "").strip()
        if not blob:
            return
        try:
            v = _json.loads(blob)
        except Exception:
            return
        if isinstance(v, list):
            combined.extend([x for x in v if isinstance(x, dict)])
        elif isinstance(v, dict):
            combined.append(v)

    _add(os.getenv("ANDROID_ASSETLINKS"))
    for key in _APP_KEYS:
        _add(os.getenv("ANDROID_ASSETLINKS_%s" % key.upper()))

    # Fallback: single package + fingerprint(s)
    if not combined:
        fp = (os.getenv("ANDROID_CERT_SHA256") or "").strip()
        pkg = (os.getenv("ANDROID_PACKAGE") or "in.mvsfoundation.app").strip()
        if fp:
            prints = [x.strip() for x in fp.split(",") if x.strip()]
            combined.append({"relation": ["delegate_permission/common.handle_all_urls"],
                             "target": {"namespace": "android_app", "package_name": pkg,
                                        "sha256_cert_fingerprints": prints}})

    if not combined:
        return JSONResponse(status_code=404, content=[])

    # Dedupe by package_name (merge fingerprints of same package)
    merged = {}
    order = []
    for item in combined:
        try:
            tgt = item.get("target", {})
            pkg = tgt.get("package_name", "")
            if not pkg:
                continue
            if pkg not in merged:
                merged[pkg] = {
                    "relation": item.get("relation", ["delegate_permission/common.handle_all_urls"]),
                    "target": {"namespace": "android_app", "package_name": pkg,
                               "sha256_cert_fingerprints": []},
                }
                order.append(pkg)
            fps = merged[pkg]["target"]["sha256_cert_fingerprints"]
            for f in (tgt.get("sha256_cert_fingerprints") or []):
                if f and f not in fps:
                    fps.append(f)
        except Exception:
            continue

    data = [merged[p] for p in order]
    return _R(content=_json.dumps(data), media_type="application/json")


# ===== Public shareable test page (guest, no login) — /t/<token> =====
_PUBLIC_TEST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public_test.html")
_SCHOLARSHIP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scholarship.html")

@app.get("/t/{token}")
def _serve_public_test(token: str, request: _Request):
    """Standalone guest test page. The page itself reads the token from the URL and calls
    /api/public/exam/<token>. No portal login required.
    Scholarship test (result_type='scholarship') -> premium result portal page."""
    try:
        from database import SessionLocal
        from models import Exam
        _db = SessionLocal()
        try:
            _row = _db.query(Exam.result_type).filter(Exam.public_token == token).first()
            if _row and (_row[0] or "") == "scholarship" and os.path.exists(_SCHOLARSHIP_FILE):
                return _cached_file(request, _SCHOLARSHIP_FILE, "text/html; charset=utf-8")
        finally:
            _db.close()
    except Exception:
        pass
    if os.path.exists(_PUBLIC_TEST_FILE):
        return _cached_file(request, _PUBLIC_TEST_FILE, "text/html; charset=utf-8")
    from fastapi.responses import HTMLResponse as _H
    return _H(content="<h1>Test page not available</h1>", status_code=404)


# ===== CACHE-BUSTING portal HTML =====
# Problem: browser/proxy purani cached mvs_app.js serve kar deta tha -> deploy ke baad bhi
# purana UI dikhta (admin pe purane KPI, youtuber refresh pe purana layout). Fix: portal HTML
# ko serve karte waqt /mvs_app.js ko ?v=<js-version> ke saath stamp karo. Har deploy par JS ki
# content badalta hai -> ?v= badalta hai -> browser GUARANTEED nayi JS fetch karta hai.
# Per-portal page cache. 'base' = js-versioned HTML (shared), 'pages' = path -> head-injected HTML.
_PORTAL_HTML_CACHE = {"ver": None, "base": None, "pages": {}}

# Jin paths ka alag home-screen app ban sakta hai (PWABuilder/iOS). Har path ka apna
# manifest start_url + apple title -> har portal ka APK apne hi portal par khulta hai.
_PORTAL_PATHS = {"/", "/student", "/teacher", "/admin", "/production",
                 "/editor", "/youtuber", "/graphics"}
_PORTAL_APPLE_TITLES = {"/teacher": "Exam Tutor Teacher", "/admin": "MVS Admin",
                        "/production": "MVS Production", "/editor": "MVS Editor",
                        "/youtuber": "MVS Studio", "/graphics": "MVS Graphics"}

from functools import lru_cache as _lru_cache
import hashlib as _hashlib


@_lru_cache(maxsize=8)
def _asset_digest(path, mtime_ns, size, ctime_ns):
    # A repeat request only performs stat(). The content hash is shared across
    # workers even when build timestamps differ or two revisions have equal sizes.
    with open(path, "rb") as asset:
        return _hashlib.sha256(asset.read()).hexdigest()[:20]


def _asset_version(path):
    try:
        stat = os.stat(path)
        return _asset_digest(path, stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
    except OSError:
        return "0"


def _js_version():
    return _asset_version(_APP_JS_FILE)


@_lru_cache(maxsize=1)
def _compressed_app_script(etag):
    """Reuse compressed public application code across requests in this worker.
    The content-based ETag invalidates it on release. No student data enters this cache.
    """
    import gzip
    with open(_APP_JS_FILE, "rb") as file:
        return gzip.compress(file.read(), compresslevel=6, mtime=0)


def _portal_html_versioned(start="/"):
    """Portal HTML with cache-busted app-JS AND a PORTAL-SPECIFIC manifest link in the STATIC
    head. PWABuilder/iOS crawler JS nahi chalata — isliye jis portal URL se app banta hai,
    wahan served HTML me manifest ka start_url usi portal ka hona chahiye, warna har app
    student portal khol deta hai. Runtime par mvs_app.js bhi isi ko sync rakhta hai."""
    js_ver = _js_version()
    ver = js_ver + "-" + _asset_version(_PORTAL_FILE)
    c = _PORTAL_HTML_CACHE
    if c["ver"] != ver:
        c["ver"] = ver
        c["base"] = None
        c["pages"] = {}
    s = start if start in _PORTAL_PATHS else "/"
    if s in c["pages"]:
        return c["pages"][s], ver
    base = c["base"]
    if base is None:
        try:
            with open(_PORTAL_FILE, "r", encoding="utf-8") as f:
                base = f.read()
        except Exception:
            return None, ver
        base = base.replace('"/mvs_app.js"', '"/mvs_app.js?v=' + js_ver + '"')
        c["base"] = base
    # root/student -> plain manifest (start_url "/"); baaki har portal -> ?start=<path>
    man_href = "/manifest.webmanifest" if s in ("/", "/student") else ("/manifest.webmanifest?start=" + s)
    apple_title = _PORTAL_APPLE_TITLES.get(s, "Exam Tutor")
    _ikey = (s.strip("/") or "student")
    apple_icon = "/app-icon/%s.png" % _ikey + ("?v=et1" if _ikey == "student" else "")
    html = base if s in ("/", "/student") else base.replace(
        "<title>Exam Tutor | MVS Foundation</title>", "<title>" + apple_title + "</title>", 1
    )
    if "rel=\"manifest\"" not in html and "</head>" in html:
        _inj = ('<link rel="manifest" href="' + man_href + '">'
                '<meta name="theme-color" content="#14213d">'
                '<meta name="apple-mobile-web-app-capable" content="yes">'
                '<meta name="mobile-web-app-capable" content="yes">'
                '<meta name="apple-mobile-web-app-status-bar-style" content="default">'
                '<meta name="apple-mobile-web-app-title" content="' + apple_title + '">'
                '<link rel="apple-touch-icon" href="' + apple_icon + '">')
        if s == "/teacher":
            _inj = _inj.replace('content="#14213d"', 'content="#0c263d"')
        html = html.replace("</head>", _inj + "</head>", 1)
    c["pages"][s] = html
    return html, ver


@_lru_cache(maxsize=len(_PORTAL_PATHS))
def _compressed_portal_html(html):
    # Only the public static shell reaches this cache. Key on its final content,
    # including the portal-specific head and script digest. Compress once in
    # the sync route's worker instead of on the event loop on every response.
    import gzip
    return gzip.compress(html.encode("utf-8"), compresslevel=6, mtime=0)


def _cached_portal(request):
    """Serve the portal HTML with a cache-busted app-JS URL + portal-specific manifest. ETag
    combines the portal file, JS version AND the path, so each portal gets its own cached head
    and any deploy (HTML or JS) forces a fresh load — no stale UI, no wrong-portal manifest."""
    try:
        path = request.url.path or "/"
    except Exception:
        path = "/"
    html, ver = _portal_html_versioned(path)
    if html is None:
        return None
    pslug = path.replace("/", "_") or "root"
    try:
        pst = os.stat(_PORTAL_FILE)
        et = 'W/"p%x-%x-%s-%s"' % (int(pst.st_mtime), pst.st_size, ver, pslug)
    except Exception:
        et = 'W/"p-%s-%s"' % (ver, pslug)
    cc = "public, max-age=0, must-revalidate"
    if request.headers.get("if-none-match") == et:
        return _Response(status_code=304, headers={"ETag": et, "Cache-Control": cc, "Vary": "Accept-Encoding"})
    from fastapi.responses import HTMLResponse as _HTMLResp
    headers = {"ETag": et, "Cache-Control": cc, "Vary": "Accept-Encoding"}
    encodings = {item.strip().lower() for item in request.headers.get("accept-encoding", "").split(",")}
    if "gzip" in encodings:
        headers["Content-Encoding"] = "gzip"
        return _HTMLResp(content=_compressed_portal_html(html), headers=headers)
    return _HTMLResp(content=html, headers=headers)


# ===== Notification image serve (admin-attached image) — koi bhi logged-in user (jise
# notif mila) load kar sake, isliye admin router ke bahar app-level route. =====
@app.get("/api/notif-image")
def _serve_notif_image(k: str = ""):
    from fastapi import HTTPException as _HX
    if not k:
        raise _HX(404, "Not found")
    import urllib.parse as _up
    ref = _up.unquote(k)
    return __import__("r2_storage").file_response(ref, "image/jpeg", "notif.jpg", False)


# ===== R2 TEST (temporary — verify karne ke baad hata denge) =====
@app.get("/r2-test")
def _r2_test():
    try:
        import r2_storage as R2
        if not R2.is_configured():
            return {"ok": False, "detail": "R2 env vars set nahi hain (R2_ACCOUNT_ID/ACCESS_KEY/SECRET/BUCKET)."}
        url = R2.upload_bytes("test/hello.txt", b"MVS Exam Tutor -> R2 working!", "text/plain")
        return {"ok": True, "url": url,
                "message": "R2 upload OK. Upar wali 'url' browser me kholo -> text dikhna chahiye."}
    except Exception as e:
        return {"ok": False, "detail": str(e)[:400]}


# ===== R2 BULK MIGRATION (one-time — purane base64 -> R2) =====
def _r2_mig_secret():
    return (os.getenv("R2_ACCOUNT_ID") or "").strip()


@app.get("/r2-optimize")
def _r2_optimize(key: str = ""):
    """Migration ke baad MySQL me jo freed space (purana base64) bacha hai use reclaim karta hai
    (OPTIMIZE TABLE). Kam traffic me chalao. Browser: /r2-optimize?key=<R2_ACCOUNT_ID>"""
    if not _r2_mig_secret() or key != _r2_mig_secret():
        return JSONResponse(status_code=403, content={"error": "bad key — R2 Account ID daalo"})
    from database import SessionLocal
    from sqlalchemy import text as _t
    tables = ["student_profiles", "teacher_profiles", "materials", "video_tasks",
              "dpp_packs", "exam_questions", "doubts", "dpp_answers", "exam_attempts",
              "class_reports", "lectures"]
    done = {}
    db = SessionLocal()
    try:
        for tb in tables:
            try:
                db.execute(_t("OPTIMIZE TABLE %s" % tb))
                done[tb] = "ok"
            except Exception as e:
                done[tb] = "skip (%s)" % str(e)[:60]
        try: db.commit()
        except Exception: pass
    finally:
        db.close()
    return {"optimized": done, "note": "DB space reclaimed. Queries + RAM ab lighter."}


@app.get("/r2-diag")
def _r2_diag(key: str = "", url: str = "", attempt: int = 0):
    """Ek R2 file ki asli bytes check karo — valid image/pdf hai, corrupt hai, HTML error
    page hai, ya 404. Browser me kholo: /r2-diag?key=<R2_ACCOUNT_ID>&url=<r2 url>"""
    if not _r2_mig_secret() or key != _r2_mig_secret():
        return JSONResponse(status_code=403, content={"error": "bad key — R2 Account ID daalo"})
    import urllib.request, urllib.error
    val = url or ""
    if attempt and not val:
        from database import SessionLocal
        from models import ExamAttempt
        db = SessionLocal()
        try:
            a = db.query(ExamAttempt).filter(ExamAttempt.id == int(attempt)).first()
            val = (getattr(a, "answer_image_b64", "") if a else "") or ""
        finally:
            db.close()
    out = {"stored_is_url": isinstance(val, str) and val.startswith("http"),
           "value_len": len(val or ""), "value_head": (val or "")[:80]}
    if isinstance(val, str) and val.startswith("http"):
        out["url"] = val
        try:
            req = urllib.request.Request(val, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122 Safari/537.36"})
            with urllib.request.urlopen(req, timeout=20) as r:
                head = r.read(512)
                out["http_status"] = getattr(r, "status", None)
                out["content_type"] = r.headers.get("Content-Type")
                out["content_length_header"] = r.headers.get("Content-Length")
            out["first_bytes_hex"] = head[:16].hex()
            if head[:3] == b"\xff\xd8\xff":
                out["verdict"] = "VALID JPEG — file theek hai (dikkat serve/CORS me thi)"
            elif head[:8].startswith(b"\x89PNG"):
                out["verdict"] = "VALID PNG — file theek hai"
            elif head[:4] == b"%PDF":
                out["verdict"] = "VALID PDF — file theek hai"
            elif head.lstrip()[:1] == b"<":
                out["verdict"] = "HTML PAGE mila (Cloudflare challenge/error) — file block ho rahi ya nahi mili"
            else:
                out["verdict"] = "CORRUPT/UNKNOWN — valid image/pdf ke magic bytes nahi (migration me kharab hui)"
        except urllib.error.HTTPError as e:
            out["http_status"] = e.code
            out["verdict"] = "HTTP %s — file R2 par nahi mili / block (404 = object hi nahi hai)" % e.code
        except Exception as e:
            out["verdict"] = "FETCH FAILED"
            out["error"] = str(e)[:200]
    else:
        out["verdict"] = "abhi bhi base64 (R2 par nahi gaya)" if val else "khaali/None"
    return out


@app.get("/answer-check")
def _answer_check(attempt: str = "", student: str = "", exam: int = 0):
    """DEFINITIVE answer-sheet health check — NO key chahiye, koi content/PII leak nahi.
    Browser me kholo (teeno me se kuch bhi chalega):
      /answer-check?attempt=<attempt_id-number>
      /answer-check?attempt=<student-code like MVSS5744>
      /answer-check?student=<student-ka-naam>
    Batata hai: file R2 par hai ya DB base64, server bytes fetch kar paa raha ya nahi,
    file ka ASAL type (PDF/JPEG/PNG/CORRUPT), aur CDN kaun sa content-type bhej raha."""
    out = {}
    key = (attempt or student or "").strip()
    if not key:
        return {"error": "attempt ya student do. e.g. /answer-check?attempt=MVSS5744"}
    try:
        from database import SessionLocal
        from models import ExamAttempt, StudentProfile, User
        db = SessionLocal()
        try:
            a = None
            # 1) pure number -> attempt id
            if key.isdigit():
                a = db.query(ExamAttempt).filter(ExamAttempt.id == int(key)).first()
                if a:
                    out["matched_by"] = "attempt_id"
            # 2) student CODE (e.g. MVSS5744) -> uski latest answer-sheet attempt
            if a is None:
                u = db.query(User).filter(User.user_id == key).first()
                sp = db.query(StudentProfile).filter(StudentProfile.user_id == u.id).first() if u else None
                q = None
                if sp:
                    q = db.query(ExamAttempt).filter(ExamAttempt.student_id == sp.id,
                                                     ExamAttempt.answer_image_b64.isnot(None))
                    out["matched_by"] = "student_code"
                # 3) warna naam se
                if q is None:
                    q = db.query(ExamAttempt).filter(ExamAttempt.student_name.like("%" + key + "%"),
                                                     ExamAttempt.answer_image_b64.isnot(None))
                    out["matched_by"] = "student_name"
                if exam:
                    q = q.filter(ExamAttempt.exam_id == int(exam))
                a = q.order_by(ExamAttempt.submitted_at.desc()).first()
            if a is None:
                return {"error": "Is input se koi answer-sheet attempt nahi mila: %s" % key,
                        "tip": "Results modal me student ke naam pe click karke 'Student ID' (code) ya attempt number lo."}
            out["attempt_id"] = a.id
            out["student_name"] = a.student_name
            out["exam_id"] = a.exam_id
            out["status"] = a.status
            val = (getattr(a, "answer_image_b64", "") if a else "") or ""
        finally:
            db.close()
    except Exception as e:
        return {"error": str(e)[:200]}
    if not val:
        out["verdict"] = "NO answer sheet stored for this attempt (khaali)."
        return out
    out["stored_is_url"] = val.startswith("http")
    out["value_len"] = len(val)

    import r2_storage as R2
    # 1) Server kya bytes la paa raha (yehi force_proxy serve-path use karta hai)
    try:
        data = R2._resolve_bytes(val)
    except Exception as e:
        data = None
        out["resolve_error"] = str(e)[:160]
    if data:
        out["server_can_fetch"] = True
        out["bytes_len"] = len(data)
        out["first_hex"] = data[:8].hex()
        out["detected_type"] = R2._sniff_ct(data) or "UNKNOWN"
        if data[:4] == b"%PDF":
            out["bytes_verdict"] = "VALID PDF — bytes theek hain (dikkat sirf content-type/serve me)"
        elif data[:3] == b"\xff\xd8\xff":
            out["bytes_verdict"] = "VALID JPEG — bytes theek hain"
        elif data[:8].startswith(b"\x89PNG"):
            out["bytes_verdict"] = "VALID PNG — bytes theek hain"
        elif R2._looks_like_error(data):
            out["bytes_verdict"] = "ERROR PAGE (R2 access denied / HTML) — read-permission issue"
        else:
            out["bytes_verdict"] = "CORRUPT/UNKNOWN — magic bytes match nahi (bytes hi kharab hain)"
    else:
        out["server_can_fetch"] = False
        out["bytes_verdict"] = "Server bytes fetch NAHI kar paya (R2 read permission / URL galat)"

    # 2) CDN direct kya content-type bhej raha (purane redirect-path ki asli jad)
    if val.startswith("http"):
        try:
            import urllib.request
            req = urllib.request.Request(val, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                head = r.read(16)
                out["cdn_http_status"] = getattr(r, "status", None)
                out["cdn_content_type"] = r.headers.get("Content-Type")
            out["cdn_first_hex"] = head[:8].hex()
        except Exception as e:
            out["cdn_fetch"] = "failed: " + str(e)[:120]

    # 3) Saaf nateeja
    bt = out.get("detected_type")
    ct = (out.get("cdn_content_type") or "").lower()
    if out.get("server_can_fetch") and bt and bt != "UNKNOWN":
        if bt == "application/pdf" and "pdf" not in ct:
            out["FINAL"] = ("File ASAL me VALID %s hai, par CDN use '%s' bhej raha. "
                            "force_proxy serve-fix deploy karte hi khul jayegi."
                            % (bt, out.get("cdn_content_type")))
        else:
            out["FINAL"] = ("File VALID %s hai. Agar abhi bhi na khule to naya serve-code "
                            "deploy nahi hua — 4 backend files deploy karo." % bt)
    elif out.get("server_can_fetch") is False:
        out["FINAL"] = "R2 se bytes nahi aa rahe — R2 token ka READ permission check karo (/r2-test bhi chalao)."
    else:
        out["FINAL"] = "Bytes sach me CORRUPT hain — upload ke waqt kharab hui. Ye attempt re-upload karana padega; naye uploads ab theek honge."
    return out


@app.get("/r2-migrate-batch")
def _r2_migrate_batch(key: str = "", kind: str = "", after_id: int = 0, limit: int = 10):
    if not _r2_mig_secret() or key != _r2_mig_secret():
        return JSONResponse(status_code=403, content={"error": "bad key"})
    from database import SessionLocal
    import r2_migrate
    db = SessionLocal()
    try:
        # materials bade hote hain -> chhota batch (RAM safe)
        lim = min(int(limit or 10), 5 if kind == "materials" else 25)
        return r2_migrate.migrate_batch(db, kind, int(after_id or 0), lim)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)[:300]})
    finally:
        db.close()


@app.get("/r2-rewrite")
def _r2_rewrite(key: str = "", old: str = "", new: str = ""):
    """Stored R2 URLs ka host badlo (r2.dev -> cdn.mvsfoundation.in). Sirf string
    swap, koi file dobara upload nahi. Fast bulk UPDATE."""
    if not _r2_mig_secret() or key != _r2_mig_secret():
        return JSONResponse(status_code=403, content={"error": "bad key"})
    old = (old or "").strip().rstrip("/")
    new = (new or "").strip().rstrip("/")
    if not old or not new or not old.startswith("http") or not new.startswith("http"):
        return JSONResponse(status_code=400, content={"error": "old aur new dono full https URL do"})
    from database import SessionLocal
    from sqlalchemy import func, update
    db = SessionLocal()
    try:
        from models import (StudentProfile, TeacherProfile, Material, StudioReport,
                            Lecture, VideoTask, Doubt, DppAnswer)
        targets = [
            (StudentProfile, "photo_b64"), (TeacherProfile, "photo_b64"),
            (Material, "content_b64"), (StudioReport, "notes_file_b64"),
            (Lecture, "pdf_b64"), (Lecture, "dpp_b64"), (VideoTask, "thumbnail_b64"),
            (Doubt, "image_b64"), (Doubt, "audio_b64"),
            (Doubt, "answer_audio_b64"), (Doubt, "answer_attach_b64"),
            (DppAnswer, "answer_b64"),
        ]
        try:
            from models import ExamQuestion, DppPack, ExamAttempt, LectureQuestion
            targets += [(ExamQuestion, "image_b64"), (ExamQuestion, "model_answer_image"),
                        (ExamQuestion, "alt_image_b64"), (DppPack, "q_pdf"), (DppPack, "s_pdf"),
                        (ExamAttempt, "answer_image_b64"), (LectureQuestion, "image_b64")]
        except Exception:
            pass
        out = {}
        total = 0
        for Model, field in targets:
            col = getattr(Model, field)
            try:
                r = db.execute(update(Model).where(col.like(old + "%"))
                               .values({field: func.replace(col, old, new)}))
                out["%s.%s" % (Model.__name__, field)] = r.rowcount
                total += r.rowcount or 0
            except Exception as e:
                out["%s.%s" % (Model.__name__, field)] = "err: " + str(e)[:80]
        db.commit()
        return {"ok": True, "total_rewritten": total, "detail": out, "old": old, "new": new}
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": str(e)[:300]})
    finally:
        db.close()


@app.get("/r2-normalize")
def _r2_normalize(key: str = ""):
    """Har stored R2 URL ka host -> mvsdatabase.com (R2_PUBLIC_URL) bana do, path same
    rakhte hue. r2.dev / purane cdn / kisi bhi host waale URLs sab ek hi custom domain
    par aa jaayenge. Self-driving: ek hi call me saare fields. Jo pehle se
    mvsdatabase.com par hain unhe chhodta hai (idempotent). URL chhoti string hai isliye
    base64 blobs load nahi hote."""
    if not _r2_mig_secret() or key != _r2_mig_secret():
        return JSONResponse(status_code=403, content={"error": "bad key"})
    import r2_storage as R2
    pub = ""
    try:
        pub = (R2._cfg().get("public_url") or "").rstrip("/")
    except Exception:
        pub = ""
    if not pub or not pub.startswith("http"):
        return JSONResponse(status_code=400, content={"error": "R2_PUBLIC_URL set nahi hai"})
    from database import SessionLocal
    db = SessionLocal()
    try:
        from models import (StudentProfile, TeacherProfile, Material, StudioReport,
                            Lecture, VideoTask, Doubt, DppAnswer)
        targets = [
            (StudentProfile, "photo_b64"), (TeacherProfile, "photo_b64"),
            (Material, "content_b64"), (StudioReport, "notes_file_b64"),
            (Lecture, "pdf_b64"), (Lecture, "dpp_b64"), (VideoTask, "thumbnail_b64"),
            (Doubt, "image_b64"), (Doubt, "audio_b64"),
            (Doubt, "answer_audio_b64"), (Doubt, "answer_attach_b64"),
            (DppAnswer, "answer_b64"),
        ]
        try:
            from models import ExamQuestion, DppPack, ExamAttempt, LectureQuestion
            targets += [(ExamQuestion, "image_b64"), (ExamQuestion, "model_answer_image"),
                        (ExamQuestion, "alt_image_b64"), (DppPack, "q_pdf"), (DppPack, "s_pdf"),
                        (ExamAttempt, "answer_image_b64"), (LectureQuestion, "image_b64")]
        except Exception:
            pass
        out = {}
        total = 0
        for Model, field in targets:
            col = getattr(Model, field)
            changed = 0
            try:
                # sirf http URLs jo pehle se pub par NAHI hain — id + url load karo (chhoti)
                rows = db.query(Model.id, col).filter(
                    col.like("http%"), ~col.like(pub + "/%")).all()
                for rid, val in rows:
                    try:
                        parts = str(val).split("/", 3)
                        if len(parts) < 4 or not parts[3]:
                            continue
                        new_url = pub + "/" + parts[3]
                        db.query(Model).filter(Model.id == rid).update(
                            {field: new_url}, synchronize_session=False)
                        changed += 1
                    except Exception:
                        pass
                out["%s.%s" % (Model.__name__, field)] = changed
                total += changed
            except Exception as e:
                out["%s.%s" % (Model.__name__, field)] = "err: " + str(e)[:60]
        db.commit()
        return {"ok": True, "total_normalized": total, "target_host": pub, "detail": out}
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": str(e)[:300]})
    finally:
        db.close()


@app.get("/r2-cleanup-chunks")
def _r2_cleanup_chunks(key: str = "", hours: int = 12):
    """Adhoore/abandoned uploads ke orphan DPP chunks delete karo. Real upload minutes
    me assemble ho jaata hai (aur tabhi chunks delete ho jaate hain) — jo 'hours' se
    purane pade hain woh abandoned hain, dead weight. Ye base64 chunk data DB se hata
    ke size + RAM kam karega. Safe: sirf purane chunks, in-flight uploads ko haath nahi."""
    if not _r2_mig_secret() or key != _r2_mig_secret():
        return JSONResponse(status_code=403, content={"error": "bad key"})
    from database import SessionLocal
    from datetime import datetime, timedelta
    from sqlalchemy import func as _f
    db = SessionLocal()
    try:
        from models import DppChunk
        try:
            hrs = max(1, int(hours or 12))
        except Exception:
            hrs = 12
        cutoff = datetime.utcnow() - timedelta(hours=hrs)
        before = db.query(_f.count(DppChunk.id)).scalar() or 0
        deleted = db.query(DppChunk).filter(DppChunk.created_at < cutoff).delete(synchronize_session=False)
        db.commit()
        after = db.query(_f.count(DppChunk.id)).scalar() or 0
        return {"ok": True, "deleted_chunks": int(deleted or 0),
                "older_than_hours": hrs, "chunks_before": int(before),
                "chunks_left": int(after)}
    except Exception as e:
        db.rollback()
        return JSONResponse(status_code=500, content={"error": str(e)[:300]})
    finally:
        db.close()


@app.get("/r2-count")
def _r2_count(key: str = ""):
    if not _r2_mig_secret() or key != _r2_mig_secret():
        return JSONResponse(status_code=403, content={"error": "bad key — R2 Account ID daalo"})
    from database import SessionLocal
    from sqlalchemy import func, case
    db = SessionLocal()
    try:
        from models import StudentProfile, TeacherProfile, Material

        def ph(Model, col):
            b = db.query(func.count()).select_from(Model).filter(col.isnot(None), ~col.like("http%")).scalar() or 0
            r = db.query(func.count()).select_from(Model).filter(col.like("http%")).scalar() or 0
            return {"in_db_base64": int(b), "on_r2": int(r), "total": int(b) + int(r)}

        rows = db.query(
            Material.material_type,
            func.count().label("total"),
            func.sum(case((Material.content_b64.like("http%"), 1), else_=0)).label("on_r2"),
            func.sum(case((Material.content_b64.isnot(None) & ~Material.content_b64.like("http%"), 1), else_=0)).label("b64"),
        ).group_by(Material.material_type).all()
        LABEL = {"notes": "Class Notes", "dpp": "DPP", "test": "Tests",
                 "answer": "Student Answers", "other": "Question Bank / Study Material"}
        materials = []
        for mt, total, on_r2, b64 in rows:
            materials.append({"type": mt or "unknown", "label": LABEL.get(mt, mt or "unknown"),
                              "total": int(total or 0), "in_db_base64": int(b64 or 0), "on_r2": int(on_r2 or 0)})
        return {
            "student_photos": ph(StudentProfile, StudentProfile.photo_b64),
            "teacher_photos": ph(TeacherProfile, TeacherProfile.photo_b64),
            "materials_by_type": materials,
            "other_tables": _r2_count_all(db),
            "note": "in_db_base64 = abhi DB me (migrate hona baaki). on_r2 = R2 par ho gaye. Migration ke baad in_db_base64=0 aur on_r2 me sab. SAB in_db_base64=0 hone par hi OPTIMIZE TABLE chalao.",
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)[:300]})
    finally:
        db.close()


def _r2_count_all(db):
    """Har base64 column ka in_db_base64 vs on_r2 count — poori picture (OPTIMIZE se pehle
    confirm karne ke liye ki har table clear ho gaya)."""
    from sqlalchemy import func
    out = {}
    try:
        import models as M
        # (table_label, Model attr name, column attr name)
        targets = [
            ("lecture_pdf", "Lecture", "pdf_b64"),
            ("lecture_dpp", "Lecture", "dpp_b64"),
            ("dpp_answers", "DppAnswer", "answer_b64"),
            ("exam_attempt_answers", "ExamAttempt", "answer_image_b64"),
            ("exam_question_img", "ExamQuestion", "image_b64"),
            ("exam_question_alt_img", "ExamQuestion", "alt_image_b64"),
            ("lecture_question_img", "LectureQuestion", "image_b64"),
            ("doubt_img", "Doubt", "image_b64"),
            ("doubt_audio", "Doubt", "audio_b64"),
            ("doubt_answer_audio", "Doubt", "answer_audio_b64"),
            ("doubt_answer_attach", "Doubt", "answer_attach_b64"),
            ("video_task_thumbnail", "VideoTask", "thumbnail_b64"),
            ("studio_report_notes", "StudioReport", "notes_file_b64"),
            ("production_staff_photos", "ProductionStaffProfile", "photo_b64"),
            ("youtuber_photos", "YouTuberProfile", "photo_b64"),
        ]
        for label, model_name, col_name in targets:
            try:
                Model = getattr(M, model_name, None)
                if Model is None:
                    continue
                col = getattr(Model, col_name, None)
                if col is None:
                    continue
                b = db.query(func.count()).select_from(Model).filter(col.isnot(None), col != "", ~col.like("http%")).scalar() or 0
                r = db.query(func.count()).select_from(Model).filter(col.like("http%")).scalar() or 0
                out[label] = {"in_db_base64": int(b), "on_r2": int(r), "total": int(b) + int(r)}
            except Exception:
                pass
    except Exception:
        pass
    return out


@app.get("/r2-status")
def _r2_status(key: str = ""):
    """Verification: har blob field ke liye ginti — kitne abhi bhi base64 (DB me), kitne
    mvsdatabase.com par, kitne kisi aur host par (r2.dev/purana cdn). base64=0 aur
    other_host=0 -> sab migrate ho gaya aur sab custom domain par hai."""
    if not _r2_mig_secret() or key != _r2_mig_secret():
        return JSONResponse(status_code=403, content={"error": "bad key — R2 Account ID daalo"})
    import r2_storage as R2
    try:
        pub = (R2._cfg().get("public_url") or "").rstrip("/")
    except Exception:
        pub = ""
    from database import SessionLocal
    from sqlalchemy import func
    db = SessionLocal()
    try:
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
        detail = []
        t_b64 = t_ok = t_other = 0
        for Model, field, label in fields:
            col = getattr(Model, field)
            try:
                b64 = db.query(func.count()).select_from(Model).filter(
                    col.isnot(None), ~col.like("http%")).scalar() or 0
                http = db.query(func.count()).select_from(Model).filter(
                    col.like("http%")).scalar() or 0
                ok = 0
                if pub:
                    ok = db.query(func.count()).select_from(Model).filter(
                        col.like(pub + "/%")).scalar() or 0
                other = int(http) - int(ok)
                if (b64 or http):
                    detail.append({"item": label, "base64_left": int(b64),
                                   "on_mvsdatabase": int(ok), "other_host": int(other)})
                t_b64 += int(b64); t_ok += int(ok); t_other += int(other)
            except Exception as e:
                detail.append({"item": label, "error": str(e)[:60]})
        return {"ok": True, "target_host": pub,
                "totals": {"base64_left": t_b64, "on_mvsdatabase": t_ok, "other_host": t_other},
                "all_good": (t_b64 == 0 and t_other == 0),
                "detail": detail,
                "note": "base64_left=0 aur other_host=0 -> sab migrate + sab mvsdatabase.com par."}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)[:300]})
    finally:
        db.close()


@app.get("/r2-migrate")
def _r2_migrate_page():
    html = """<!doctype html><html><head><meta charset=utf-8><title>R2 Migration</title>
<style>body{font-family:system-ui;background:#0b0b0b;color:#ddd;padding:20px;max-width:820px;margin:auto}
h2{color:#e8b84b}.bar{height:14px;background:#222;border-radius:8px;overflow:hidden;margin:8px 0}
.fill{height:100%;background:linear-gradient(90deg,#b8941f,#e8b84b);width:0}
pre{background:#111;padding:12px;border-radius:8px;max-height:60vh;overflow:auto;font-size:12px;white-space:pre-wrap}
input{padding:8px;border-radius:6px;border:1px solid #333;background:#161616;color:#ddd;width:340px}
button{padding:9px 16px;border-radius:8px;border:none;background:#b8941f;color:#111;font-weight:800;cursor:pointer}</style></head>
<body><h2>R2 Bulk Migration (purane files -> R2)</h2>
<p>Apna <b>R2 Account ID</b> daal ke Start dabao. Page khula rehne do — apne aap
sab shift karega. Beech me ruk jaye to dobara Start (jaha se chhoda wahi se aage).</p>
<input id=k placeholder="R2 Account ID (secret)"> <button onclick="startMig()">Start</button> <button onclick="fixUrls()" style="background:#2b6cb0;color:#fff">Fix URLs &rarr; mvsdatabase.com</button> <button onclick="cleanChunks()" style="background:#8a5a1f;color:#fff">Clean orphan chunks</button> <button onclick="checkStatus()" style="background:#2f855a;color:#fff">Check status</button>
<div class=bar><div class=fill id=f></div></div>
<pre id=log></pre>
<script>
const kinds=[['photos_student',20],['photos_teacher',20],['materials',5],
             ['notes',5],['lecture_pdf',5],['lecture_dpp',5],['thumbnails',15],
             ['doubt_img',15],['doubt_audio',10],['doubt_ans_audio',10],
             ['doubt_ans_file',10],['dpp_answers',5],
             ['exam_q_img',10],['exam_q_ans_img',10],['exam_q_alt_img',10],
             ['dpp_q_pdf',5],['dpp_s_pdf',5],
             ['exam_ans_img',10],['lecture_q_img',10]];
let ki=0,afterId=0,totalMig=0,running=false;
const log=m=>{const l=document.getElementById('log');l.textContent+=m+"\\n";l.scrollTop=l.scrollHeight;};
function startMig(){ if(running)return; running=true; ki=0; afterId=0; totalMig=0;
  document.getElementById('log').textContent=''; log('Starting...'); run(); }
async function fixUrls(){
  const key=document.getElementById('k').value.trim();
  if(!key){ log('Pehle R2 Account ID daalo, phir Fix URLs dabao.'); return; }
  log('\\nFixing all URLs -> mvsdatabase.com ...');
  try{
    const r=await fetch(`/r2-normalize?key=${encodeURIComponent(key)}`);
    const d=await r.json();
    if(d.error){ log('ERROR: '+d.error+' (key sahi hai?)'); return; }
    log('\\u2705 Done. Total URLs fixed: '+(d.total_normalized||0)+' -> '+(d.target_host||''));
    for(const k in (d.detail||{})){ if(d.detail[k]) log('  '+k+': '+d.detail[k]); }
  }catch(e){ log('ERROR: '+e); }
}
async function cleanChunks(){
  const key=document.getElementById('k').value.trim();
  if(!key){ log('Pehle R2 Account ID daalo, phir Clean dabao.'); return; }
  log('\\nCleaning orphan DPP chunks (12h+ purane)...');
  try{
    const r=await fetch(`/r2-cleanup-chunks?key=${encodeURIComponent(key)}&hours=12`);
    const d=await r.json();
    if(d.error){ log('ERROR: '+d.error+' (key sahi hai?)'); return; }
    log('\\u2705 Deleted '+(d.deleted_chunks||0)+' orphan chunks. Left: '+(d.chunks_left||0));
  }catch(e){ log('ERROR: '+e); }
}
async function checkStatus(){
  const key=document.getElementById('k').value.trim();
  if(!key){ log('Pehle R2 Account ID daalo, phir Check dabao.'); return; }
  log('\\nChecking status...');
  try{
    const r=await fetch(`/r2-status?key=${encodeURIComponent(key)}`);
    const d=await r.json();
    if(d.error){ log('ERROR: '+d.error+' (key sahi hai?)'); return; }
    const t=d.totals||{};
    log('Target host: '+(d.target_host||'?'));
    (d.detail||[]).forEach(x=>{
      if(x.error){ log('  '+x.item+': err '+x.error); return; }
      const flag=(x.base64_left===0&&x.other_host===0)?'\\u2705':'\\u26a0\\ufe0f';
      log('  '+flag+' '+x.item+': base64='+x.base64_left+', mvsdatabase='+x.on_mvsdatabase+', other='+x.other_host);
    });
    log('\\nTOTAL -> base64 baaki: '+(t.base64_left||0)+' | mvsdatabase.com: '+(t.on_mvsdatabase||0)+' | doosre host: '+(t.other_host||0));
    log(d.all_good ? '\\u2705 SAB THIK: sab migrate ho gaya aur sab mvsdatabase.com par hai.'
                   : '\\u26a0\\ufe0f Abhi kuch baaki: base64 waale ke liye Start, doosre-host waale ke liye Fix URLs dabao.');
  }catch(e){ log('ERROR: '+e); }
}
async function run(){
  if(ki>=kinds.length){ log('\\n\u2705 ALL DONE. Total migrated: '+totalMig); document.getElementById('f').style.width='100%'; running=false; return; }
  const key=document.getElementById('k').value.trim();
  const [kind,limit]=kinds[ki];
  try{
    const r=await fetch(`/r2-migrate-batch?key=${encodeURIComponent(key)}&kind=${kind}&after_id=${afterId}&limit=${limit}`);
    const d=await r.json();
    if(d.error){ log('ERROR: '+d.error+' (key sahi hai?)'); running=false; return; }
    totalMig+=d.migrated||0;
    log(`${kind}: +${d.migrated} moved, ${d.skipped} skip  (id>${afterId})${d.total!=null?'  total~'+d.total:''}`);
    if(d.has_more){ afterId=d.last_id; }
    else { log('--- '+kind+' DONE ---'); ki++; afterId=0; }
    setTimeout(run, 250);
  }catch(e){ log('network error, retry 3s...'); setTimeout(run,3000); }
}
</script></body></html>"""
    from fastapi.responses import HTMLResponse
    return HTMLResponse(content=html)

@app.get("/")
def root(request: _Request):
    if os.path.exists(_PORTAL_FILE):
        return _cached_portal(request) or _cached_file(request, _PORTAL_FILE, "text/html")
    return {
        "app": "MVS Foundation CRM",
        "version": "1.0.0",
        "status": "running ✅",
        "docs": "/docs",
        "portals": ["teacher", "admin", "student"]
    }

@app.get("/portal")
def portal(request: _Request):
    if os.path.exists(_PORTAL_FILE):
        return _cached_portal(request) or _cached_file(request, _PORTAL_FILE, "text/html")
    return {"error": "portal file not deployed"}

# Exam Tutor student guide (shareable with the team & students) — app.mvsfoundation.in/guide
_GUIDE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guide.html")

@app.get("/guide")
def student_guide(request: _Request):
    if os.path.exists(_GUIDE_FILE):
        return _cached_file(request, _GUIDE_FILE, "text/html")
    return {"error": "guide file not deployed"}

# Path-based portal entry points — Teacher aur Admin ke liye alag URL. Dono same SPA serve
# karte hain; frontend path padh ke sahi portal khol deta hai. Student ka URL sirf root
# (app.mvsfoundation.in) hi rehta hai — uska flow bilkul waisa ka waisa (approved template).
@app.get("/teacher")
@app.get("/admin")
@app.get("/production")
@app.get("/editor")
@app.get("/youtuber")
@app.get("/graphics")
def portal_entry(request: _Request):
    if os.path.exists(_PORTAL_FILE):
        return _cached_portal(request) or _cached_file(request, _PORTAL_FILE, "text/html")
    return {"error": "portal file not deployed"}

# Student portal sirf root '/' par serve hoti hai (approved template). Lekin purane push
# notifications galti se '/student' URL ke saath pehle hi phones par pahunch chuke hain —
# unhe tap karne par 404 '{"detail":"Not Found"}' aata tha. Yahan '/student' ko root par
# redirect kar do (query/?n= deep-link preserve), taaki wo bhi sahi student app khole.
@app.get("/student")
def student_portal_redirect(request: _Request):
    from fastapi.responses import RedirectResponse as _RR
    try:
        q = request.url.query or ""
    except Exception:
        q = ""
    return _RR(url=(("/?" + q) if q else "/"), status_code=307)

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/syllabus")
def health_syllabus():
    """Which subjects are verified and usable by the tracker, and why not."""
    from database import SessionLocal
    db = SessionLocal()
    try:
        out = {}
        for cl in ("10", "12"):
            items = []
            for s in syllabus_routes.subject_list(db, cl, include_hidden=True):
                items.append({
                    "code": s["code"], "name": s["name"],
                    "status": s.get("status", "pending"),
                    "issues": s.get("issues", []),
                })
            out[cl] = {
                "ready": [i["code"] for i in items if i["status"] == "ready"],
                "needs_review": [{"code": i["code"], "name": i["name"], "issues": i["issues"]}
                                 for i in items if i["status"] == "needs_review"],
                "pending": len([i for i in items if i["status"] == "pending"]),
                "total": len(items),
            }
        return {"status": "ok", "syllabus": out}
    except Exception as exc:
        return {"status": "error", "detail": str(exc)[:300]}
    finally:
        db.close()
