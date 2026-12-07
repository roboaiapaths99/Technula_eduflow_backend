"""
Create all database tables.
"""
from db.base import Base
from db.session import engine

from sqlalchemy import text, inspect

# Import all models so SQLAlchemy registers them
import models  # noqa: F401


def run_migrations():
    """Ensure newly added columns exist in existing tables without dropping data."""
    try:
        with engine.connect() as conn:
            is_pg = conn.dialect.name == "postgresql"
            DT_TYPE = "TIMESTAMP WITH TIME ZONE" if is_pg else "DATETIME"
            UUID_TYPE = "UUID" if is_pg else "CHAR(36)"
            BOOL_FALSE = "FALSE" if is_pg else "0"
            BOOL_TRUE = "TRUE" if is_pg else "1"

            def _safe_exec(sql: str, params: dict | None = None, label: str = ""):
                try:
                    with conn.begin_nested():
                        conn.execute(text(sql), params or {})
                    if label:
                        print(label)
                except Exception as mig_ex:
                    print(f"[DB Migration] Notice ({label or sql[:40]}): {mig_ex}")

            inspector = inspect(conn)
            table_names = inspector.get_table_names()

            # Check schools table
            if "schools" in table_names:
                school_cols = {c["name"] for c in inspector.get_columns("schools")}
                new_school_cols = [
                    ("affiliation_no", "VARCHAR(100)"),
                    ("principal_name", "VARCHAR(150)"),
                    ("website", "VARCHAR(255)"),
                    ("academic_year", "VARCHAR(20) DEFAULT '2025-26'"),
                    ("stamp_url", "VARCHAR(500)"),
                    ("signature_url", "VARCHAR(500)"),
                    # SaaS multi-tenant fields
                    ("code", "VARCHAR(50)"),
                    ("is_suspended", f"BOOLEAN DEFAULT {BOOL_FALSE}"),
                    ("max_students", "INTEGER DEFAULT 500"),
                    ("max_teachers", "INTEGER DEFAULT 50"),
                    ("trial_ends_at", DT_TYPE),
                    ("subscription_plan", "VARCHAR(30) DEFAULT 'starter'"),
                    ("brand_color", "VARCHAR(30) DEFAULT '#635bff'"),
                    ("powered_by_text", "VARCHAR(100) DEFAULT 'Powered by Technula-Gaj'"),
                    ("parent_profile_approval_required", f"BOOLEAN DEFAULT {BOOL_FALSE}"),
                    ("birthday_template", "TEXT"),
                ]

                for col_name, col_type in new_school_cols:
                    if col_name not in school_cols:
                        _safe_exec(f"ALTER TABLE schools ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to schools table.")

                # Backfill schools that have NULL code
                rows = conn.execute(text("SELECT id, name FROM schools WHERE code IS NULL")).fetchall()
                for row in rows:
                    s_id, s_name = row[0], row[1] or "SCH"
                    # Generate 6-character code, e.g. TECH01 or DPS001
                    clean_name = "".join(c for c in s_name.upper() if c.isalnum())
                    prefix = clean_name[:4] if len(clean_name) >= 4 else clean_name.ljust(4, "X")
                    code_cand = f"{prefix}01"
                    _safe_exec("UPDATE schools SET code = :code WHERE id = :id", {"code": code_cand, "id": s_id}, label=f"[DB Migration] Generated school code {code_cand} for {s_name}")

            # Check users table
            if "users" in table_names:
                user_cols = {c["name"] for c in inspector.get_columns("users")}
                new_user_cols = [
                    ("allow_whatsapp", f"BOOLEAN DEFAULT {BOOL_TRUE}"),
                    ("allow_email", f"BOOLEAN DEFAULT {BOOL_TRUE}"),
                    ("allow_sms", f"BOOLEAN DEFAULT {BOOL_FALSE}"),
                    ("must_reset_password", f"BOOLEAN DEFAULT {BOOL_FALSE}"),
                    ("permissions_json", "TEXT"),
                    ("updated_at", DT_TYPE),
                    ("updated_by", UUID_TYPE),
                    ("deleted_at", DT_TYPE),
                ]
                for col_name, col_type in new_user_cols:
                    if col_name not in user_cols:
                        _safe_exec(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to users table.")

            # Check students table
            if "students" in table_names:
                student_cols = {c["name"] for c in inspector.get_columns("students")}
                new_student_cols = [
                    ("dob", "DATE"),
                    ("photo_url", "VARCHAR(500)"),
                    ("blood_group", "VARCHAR(10)"),
                    ("father_name", "VARCHAR(100)"),
                    ("father_phone", "VARCHAR(20)"),
                    ("mother_name", "VARCHAR(100)"),
                    ("mother_phone", "VARCHAR(20)"),
                    ("emergency_contact_name", "VARCHAR(100)"),
                    ("emergency_contact_phone", "VARCHAR(20)"),
                    ("address", "VARCHAR(500)"),
                    ("medical_notes", "VARCHAR(500)"),
                    ("previous_school", "VARCHAR(255)"),
                    ("stream", "VARCHAR(50)"),
                    ("elective_subject_ids_json", "TEXT"),
                    ("is_active", f"BOOLEAN DEFAULT {BOOL_TRUE}"),
                    ("updated_at", DT_TYPE),
                    ("updated_by", UUID_TYPE),
                    ("deleted_at", DT_TYPE),
                ]
                for col_name, col_type in new_student_cols:
                    if col_name not in student_cols:
                        _safe_exec(f"ALTER TABLE students ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to students table.")

            # Check attendance table
            if "attendance" in table_names:
                att_cols = {c["name"] for c in inspector.get_columns("attendance")}
                new_att_cols = [
                    ("updated_at", DT_TYPE),
                    ("updated_by", UUID_TYPE),
                ]
                for col_name, col_type in new_att_cols:
                    if col_name not in att_cols:
                        _safe_exec(f"ALTER TABLE attendance ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to attendance table.")

            # Check fee_payments table
            if "fee_payments" in table_names:
                fee_cols = {c["name"] for c in inspector.get_columns("fee_payments")}
                new_fee_cols = [
                    ("updated_at", DT_TYPE),
                    ("updated_by", UUID_TYPE),
                    ("academic_year", "VARCHAR(20)"),
                    ("fine_waiver", "FLOAT DEFAULT 0.0"),
                    ("waiver_reason", "TEXT"),
                    ("waived_by", UUID_TYPE),
                    ("waived_at", DT_TYPE),
                ]
                for col_name, col_type in new_fee_cols:
                    if col_name not in fee_cols:
                        _safe_exec(f"ALTER TABLE fee_payments ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to fee_payments table.")

            # Check fee_structures table
            if "fee_structures" in table_names:
                fs_cols = {c["name"] for c in inspector.get_columns("fee_structures")}
                if "max_fine" not in fs_cols:
                    _safe_exec("ALTER TABLE fee_structures ADD COLUMN max_fine FLOAT", label="[DB Migration] Added max_fine to fee_structures table.")

            # Check homework table
            if "homework" in table_names:
                hw_cols = {c["name"] for c in inspector.get_columns("homework")}
                new_hw_cols = [
                    ("updated_at", DT_TYPE),
                    ("updated_by", UUID_TYPE),
                    ("submission_mode", "VARCHAR(30) DEFAULT 'ONLINE_UPLOAD'"),
                ]
                for col_name, col_type in new_hw_cols:
                    if col_name not in hw_cols:
                        _safe_exec(f"ALTER TABLE homework ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to homework table.")

            # Check homework_submissions table
            if "homework_submissions" in table_names:
                sub_cols = {c["name"] for c in inspector.get_columns("homework_submissions")}
                new_sub_cols = [
                    ("submission_file_url", "VARCHAR(500)"),
                    ("submission_file_name", "VARCHAR(255)"),
                    ("is_approved", f"BOOLEAN DEFAULT {BOOL_FALSE}"),
                    ("approved_at", DT_TYPE),
                ]
                for col_name, col_type in new_sub_cols:
                    if col_name not in sub_cols:
                        _safe_exec(f"ALTER TABLE homework_submissions ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to homework_submissions table.")

            # Check timetable_slots table
            if "timetable_slots" in table_names:
                tt_cols = {c["name"] for c in inspector.get_columns("timetable_slots")}
                new_tt_cols = [
                    ("updated_at", DT_TYPE),
                    ("updated_by", UUID_TYPE),
                ]
                for col_name, col_type in new_tt_cols:
                    if col_name not in tt_cols:
                        _safe_exec(f"ALTER TABLE timetable_slots ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to timetable_slots table.")

            # Check school_payment_configs table
            if "school_payment_configs" in table_names:
                cfg_cols = {c["name"] for c in inspector.get_columns("school_payment_configs")}
                new_cfg_cols = [
                    ("bank_name", "VARCHAR(150)"),
                    ("bank_account_no", "VARCHAR(50)"),
                    ("bank_ifsc", "VARCHAR(20)"),
                    ("bank_account_holder", "VARCHAR(150)"),
                    ("qr_code_url", "TEXT"),
                    ("payment_instructions", "TEXT"),
                ]
                for col_name, col_type in new_cfg_cols:
                    if col_name not in cfg_cols:
                        _safe_exec(f"ALTER TABLE school_payment_configs ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to school_payment_configs table.")

            # Check subjects table (Phase 4 curriculum extensions)
            if "subjects" in table_names:
                subj_cols = {c["name"] for c in inspector.get_columns("subjects")}
                new_subj_cols = [
                    ("applicable_levels_json", "TEXT"),
                    ("applicable_grades_json", "TEXT"),
                    ("applicable_sections_json", "TEXT"),
                    ("applicable_streams_json", "TEXT"),
                    ("subject_type", "VARCHAR(20) DEFAULT 'core'"),
                    ("is_active", f"BOOLEAN DEFAULT {BOOL_TRUE}"),
                    ("creation_source", "VARCHAR(40) DEFAULT 'manual'"),
                    ("review_status", "VARCHAR(30) DEFAULT 'reviewed'"),
                    ("updated_at", DT_TYPE),
                ]
                for col_name, col_type in new_subj_cols:
                    if col_name not in subj_cols:
                        _safe_exec(f"ALTER TABLE subjects ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to subjects table.")
                _safe_exec("UPDATE subjects SET subject_type = 'core' WHERE subject_type IS NULL")
                _safe_exec(f"UPDATE subjects SET is_active = {BOOL_TRUE} WHERE is_active IS NULL")

            # Check teacher_assignments table (Phase 4 academic year & curriculum level extensions)
            if "teacher_assignments" in table_names:
                ta_cols = {c["name"] for c in inspector.get_columns("teacher_assignments")}
                new_ta_cols = [
                    ("academic_year", "VARCHAR(20) DEFAULT '2025-26'"),
                    ("curriculum_level_id", UUID_TYPE),
                    ("stream", "VARCHAR(50)"),
                    ("is_active", f"BOOLEAN DEFAULT {BOOL_TRUE}"),
                    ("updated_at", DT_TYPE),
                ]
                for col_name, col_type in new_ta_cols:
                    if col_name not in ta_cols:
                        _safe_exec(f"ALTER TABLE teacher_assignments ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to teacher_assignments table.")
                _safe_exec(
                    "UPDATE teacher_assignments SET academic_year = COALESCE("
                    "(SELECT academic_year FROM schools WHERE schools.id = teacher_assignments.school_id), '2025-26'"
                    ") WHERE academic_year IS NULL OR academic_year = ''"
                )
                _safe_exec(f"UPDATE teacher_assignments SET is_active = {BOOL_TRUE} WHERE is_active IS NULL")

            # Check exams table (Phase 6 hierarchy & lifecycle)
            if "exams" in table_names:
                ex_cols = {c["name"] for c in inspector.get_columns("exams")}
                new_ex_cols = [
                    ("academic_year", "VARCHAR(20) DEFAULT '2025-26'"),
                    ("exam_code", "VARCHAR(40)"),
                    ("applicable_levels_json", "TEXT"),
                    ("applicable_grades_json", "TEXT"),
                    ("applicable_sections_json", "TEXT"),
                    ("start_date", "DATE"),
                    ("end_date", "DATE"),
                    ("passing_percentage", "FLOAT DEFAULT 33.0"),
                    ("instructions", "TEXT"),
                    ("lifecycle_status", "VARCHAR(30) DEFAULT 'DRAFT'"),
                    ("schedule_published", f"BOOLEAN DEFAULT {BOOL_FALSE}"),
                    ("schedule_published_at", DT_TYPE),
                    ("results_published_at", DT_TYPE),
                    ("needs_review", f"BOOLEAN DEFAULT {BOOL_FALSE}"),
                    ("idempotency_key", "VARCHAR(100)"),
                    ("updated_at", DT_TYPE),
                ]
                for col_name, col_type in new_ex_cols:
                    if col_name not in ex_cols:
                        _safe_exec(f"ALTER TABLE exams ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to exams table.")
                _safe_exec(
                    "UPDATE exams SET academic_year = COALESCE("
                    "(SELECT academic_year FROM schools WHERE schools.id = exams.school_id), '2025-26'"
                    ") WHERE academic_year IS NULL OR academic_year = ''"
                )
                _safe_exec("UPDATE exams SET start_date = date WHERE start_date IS NULL")
                _safe_exec("UPDATE exams SET end_date = date WHERE end_date IS NULL")
                _safe_exec(
                    f"UPDATE exams SET lifecycle_status = CASE WHEN is_published = {BOOL_TRUE} THEN 'RESULTS_PUBLISHED' ELSE 'DRAFT' END "
                    "WHERE lifecycle_status IS NULL OR lifecycle_status = ''"
                )
                _safe_exec(
                    f"UPDATE exams SET needs_review = {BOOL_TRUE} WHERE needs_review IS NULL AND NOT EXISTS "
                    "(SELECT 1 FROM exam_papers WHERE exam_papers.exam_id = exams.id)"
                )

            # Check marks table (Phase 6 entry_status, review_status, paper_id)
            if "marks" in table_names:
                mk_cols = {c["name"] for c in inspector.get_columns("marks")}
                new_mk_cols = [
                    ("paper_id", UUID_TYPE),
                    ("theory_marks", "FLOAT"),
                    ("practical_marks", "FLOAT"),
                    ("entry_status", "VARCHAR(20) DEFAULT 'ENTERED'"),
                    ("review_status", "VARCHAR(20) DEFAULT 'DRAFT'"),
                    ("remarks", "VARCHAR(255)"),
                    ("updated_at", DT_TYPE),
                ]
                for col_name, col_type in new_mk_cols:
                    if col_name not in mk_cols:
                        _safe_exec(f"ALTER TABLE marks ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to marks table.")
                _safe_exec("UPDATE marks SET entry_status = 'ENTERED' WHERE entry_status IS NULL")
                _safe_exec(
                    "UPDATE marks SET review_status = CASE WHEN EXISTS "
                    f"(SELECT 1 FROM exams WHERE exams.id = marks.exam_id AND exams.is_published = {BOOL_TRUE}) "
                    "THEN 'PUBLISHED' ELSE 'DRAFT' END WHERE review_status IS NULL"
                )

            # Check datesheets table (Phase 6 exam_id & source_file_path)
            if "datesheets" in table_names:
                ds_cols = {c["name"] for c in inspector.get_columns("datesheets")}
                for col_name, col_type in [("exam_id", UUID_TYPE), ("source_file_path", "VARCHAR(500)")]:
                    if col_name not in ds_cols:
                        _safe_exec(f"ALTER TABLE datesheets ADD COLUMN {col_name} {col_type}", label=f"[DB Migration] Added {col_name} to datesheets table.")

            # Create high-performance compound indexes if not exist
            indexes_to_create = [
                ("ix_attendance_school_date_status", "CREATE INDEX IF NOT EXISTS ix_attendance_school_date_status ON attendance (school_id, date, status)"),
                ("ix_students_school_grade_sec", "CREATE INDEX IF NOT EXISTS ix_students_school_grade_sec ON students (school_id, grade, section)"),
                ("ix_fee_payments_school_date", "CREATE INDEX IF NOT EXISTS ix_fee_payments_school_date ON fee_payments (school_id, payment_date)"),
                ("ix_subjects_school_active", "CREATE INDEX IF NOT EXISTS ix_subjects_school_active ON subjects (school_id, is_active)"),
                ("ix_teacher_assign_school_year_active", "CREATE INDEX IF NOT EXISTS ix_teacher_assign_school_year_active ON teacher_assignments (school_id, academic_year, is_active)"),
                ("ix_exams_school_ay_status", "CREATE INDEX IF NOT EXISTS ix_exams_school_ay_status ON exams (school_id, academic_year, lifecycle_status)"),
                ("ix_exam_papers_school_exam_grade", "CREATE INDEX IF NOT EXISTS ix_exam_papers_school_exam_grade ON exam_papers (school_id, exam_id, grade, section)"),
                ("ix_marks_school_exam_paper", "CREATE INDEX IF NOT EXISTS ix_marks_school_exam_paper ON marks (school_id, exam_id, paper_id, entry_status)"),
            ]
            for tbl, col_def in [
                ("parent_link_codes", f"is_revoked BOOLEAN NOT NULL DEFAULT {BOOL_FALSE}"),
                ("parent_link_codes", "max_uses INTEGER NOT NULL DEFAULT 1"),
                ("parent_link_codes", "use_count INTEGER NOT NULL DEFAULT 0"),
                ("parent_link_codes", f"expires_at {DT_TYPE}"),
                ("parent_link_codes", f"revoked_at {DT_TYPE}"),
                ("parent_student_links", "status VARCHAR(30) NOT NULL DEFAULT 'approved'"),
                ("parent_student_links", "request_reason VARCHAR(400)"),
                ("parent_student_links", "rejection_reason VARCHAR(400)"),
                ("parent_student_links", f"reviewed_by {UUID_TYPE}"),
                ("parent_student_links", f"reviewed_at {DT_TYPE}"),
                ("fee_structures", "max_fine FLOAT"),
                ("fee_structures", "fee_code VARCHAR(60)"),
                ("fee_structures", "applicability_type VARCHAR(30) DEFAULT 'MANDATORY'"),
                ("fee_structures", "target_section VARCHAR(20)"),
                ("fee_structures", "service_group_identifier VARCHAR(100)"),
                ("fee_structures", "billing_frequency VARCHAR(30) DEFAULT 'QUARTERLY'"),
                ("fee_structures", f"clear_fine_on_base_pay BOOLEAN DEFAULT {BOOL_FALSE}"),
                ("fee_payments", "academic_year VARCHAR(20)"),
                ("fee_payments", "fine_waiver FLOAT DEFAULT 0.0"),
                ("fee_payments", "waiver_reason TEXT"),
                ("fee_payments", f"waived_by {UUID_TYPE}"),
                ("fee_payments", f"waived_at {DT_TYPE}"),
            ]:
                col_name = col_def.split()[0]
                try:
                    with conn.begin_nested():
                        from sqlalchemy import inspect as sa_inspect
                        existing_cols = {c["name"] for c in sa_inspect(conn).get_columns(tbl)}
                        if col_name not in existing_cols:
                            conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN {col_def}"))
                except Exception as col_ex:
                    print(f"[DB Migration] Column notice {tbl}.{col_name}: {col_ex}")
            for idx_name, idx_sql in indexes_to_create:
                try:
                    with conn.begin_nested():
                        conn.execute(text(idx_sql))
                        print(f"[DB Index] Verified index {idx_name}.")
                except Exception as ex:
                    print(f"[DB Index] Notice for {idx_name}: {ex}")

            # Sync applicability_type for any legacy optional fee_structures whose column defaulted to MANDATORY
            try:
                with conn.begin_nested():
                    conn.execute(text(
                        "UPDATE fee_structures SET applicability_type = 'OPTIONAL_SERVICE' "
                        f"WHERE is_optional = {BOOL_TRUE} AND (applicability_type IS NULL OR UPPER(applicability_type) = 'MANDATORY')"
                    ))
            except Exception:
                pass

            conn.commit()
    except Exception as e:
        print(f"[DB Migration] Notice: {e}")


def recover_imported_faculty_records():
    """
    Idempotent recovery for previously imported faculty records:
    - Normalizes teaching role casing/whitespace (e.g. 'class teacher' -> 'ClassTeacher')
    - Ensures active status for non-deleted records and backfills default permissions_json if empty
    Preserves all existing IDs, credentials, assignments, marks, and attendance records.
    """
    import json
    from db.session import SessionLocal
    from models.user_db import UserDB, DEFAULT_STAFF_PERMISSIONS

    role_norm = {
        "teacher": "Teacher",
        "classteacher": "ClassTeacher",
        "class teacher": "ClassTeacher",
        "class_teacher": "ClassTeacher",
        "subjectteacher": "SubjectTeacher",
        "subject teacher": "SubjectTeacher",
        "subject_teacher": "SubjectTeacher",
    }
    db = SessionLocal()
    try:
        fixed_roles = 0
        fixed_perms = 0
        users = db.query(UserDB).filter(UserDB.role != "Parent").all()
        for u in users:
            r_key = (u.role or "").strip().lower()
            if r_key in role_norm and u.role != role_norm[r_key]:
                u.role = role_norm[r_key]
                fixed_roles += 1
            if u.deleted_at is None and u.is_active is None:
                u.is_active = True
            if not u.permissions_json:
                if (u.role or "").strip().lower() == "admin":
                    u.permissions_json = json.dumps({k: True for k in DEFAULT_STAFF_PERMISSIONS})
                else:
                    u.permissions_json = json.dumps({**DEFAULT_STAFF_PERMISSIONS})
                fixed_perms += 1
        if fixed_roles or fixed_perms:
            db.commit()
            print(f"[DB Recovery] Normalized {fixed_roles} faculty role(s) and backfilled {fixed_perms} permission profile(s).")
    except Exception as e:
        db.rollback()
        print(f"[DB Recovery] Notice: {e}")
    finally:
        db.close()


def init_db():
    """Create all tables if they don't exist and run incremental column migrations."""
    from core.config import settings
    lock_conn = None
    is_tx_pooler = ":6543" in (settings.DATABASE_URL or "") or "pgbouncer=true" in (settings.DATABASE_URL or "").lower()
    try:
        if engine.dialect.name == "postgresql" and not is_tx_pooler:
            lock_conn = engine.connect()
            got_lock = lock_conn.execute(text("SELECT pg_try_advisory_lock(78451209)")).scalar()
            if not got_lock:
                print("[DB] Another worker is running init_db(); skipping.")
                return
        try:
            Base.metadata.create_all(bind=engine)
        except Exception as ce:
            print(f"[DB] Concurrent create_all notice: {ce}")
        run_migrations()
        recover_imported_faculty_records()
        print("[DB] All tables created/verified.")
    finally:
        if lock_conn is not None:
            try:
                lock_conn.execute(text("SELECT pg_advisory_unlock(78451209)"))
            except Exception:
                pass
            lock_conn.close()

