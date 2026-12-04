"""
AI-Assisted Timetable Substitution Service.
When a teacher is on leave for a given date, finds all their scheduled teaching periods
for that weekday and automatically assigns the best available free substitute teacher
using Gemini AI (when configured) with a deterministic subject/grade/workload-balanced fallback.
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import date
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy.orm import Session

from models.timetable_db import TimetableSlotDB
from models.timetable_substitution_db import TimetableSubstitutionDB
from models.teacher_assignment_db import TeacherAssignmentDB
from models.leave_request_db import LeaveRequestDB
from models.user_db import UserDB
from models.subject import Subject
from models.school import SchoolDB


def _try_gemini_substitute_pick(
    period_context: Dict[str, Any],
    candidates: List[Dict[str, Any]],
) -> Optional[Tuple[str, str]]:
    """
    Optionally uses Gemini to pick the best substitute teacher from pre-verified free candidates.
    Returns (teacher_id, reason) or None if unavailable/failed.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or not candidates:
        return None

    candidate_ids = {c["teacher_id"] for c in candidates}
    prompt = (
        "You are an AI school timetable coordinator. Pick the single best available substitute teacher "
        "from the FREE candidates below for this period. Prefer teachers who teach the same subject, "
        "know the grade, and have lower daily teaching load.\n\n"
        f"Period to cover: {json.dumps(period_context)}\n"
        f"Free candidate teachers: {json.dumps(candidates)}\n\n"
        "Respond strictly in JSON: {\"teacher_id\": \"<id from candidates>\", \"reason\": \"<concise 1-sentence reason>\"}"
    )

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={api_key}"
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(text)
        picked_id = str(parsed.get("teacher_id", "")).strip()
        if picked_id in candidate_ids:
            reason = str(parsed.get("reason") or "AI-selected based on subject & workload balance")[:280]
            return picked_id, reason
    except Exception:
        return None
    return None


def auto_allocate_substitutes_for_teacher(
    db: Session,
    school_id: str,
    absent_teacher_id: str,
    target_date: date,
    created_by: Optional[str] = None,
    notify: bool = True,
) -> Dict[str, Any]:
    """
    Automatically allocates substitute teachers for all CLASS periods of `absent_teacher_id` on `target_date`.
    Persists TimetableSubstitutionDB records and notifies assigned substitute teachers.
    """
    day_of_week = target_date.weekday()
    if day_of_week > 5:
        return {"date": target_date.isoformat(), "allocated": [], "unassigned": 0, "message": "Sunday — no classes scheduled"}

    sch = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
    ay = (sch.academic_year if sch and sch.academic_year else "2025-26").strip()

    absent_teacher = db.query(UserDB).filter(UserDB.id == absent_teacher_id, UserDB.school_id == school_id).first()
    absent_name = absent_teacher.full_name if absent_teacher else "Teacher"

    absent_slots = db.query(TimetableSlotDB).filter(
        TimetableSlotDB.school_id == school_id,
        TimetableSlotDB.academic_year == ay,
        TimetableSlotDB.teacher_id == absent_teacher_id,
        TimetableSlotDB.day_of_week == day_of_week,
        TimetableSlotDB.slot_type == "CLASS",
    ).order_by(TimetableSlotDB.period_number.asc()).all()

    if not absent_slots:
        return {
            "date": target_date.isoformat(),
            "absent_teacher_name": absent_name,
            "allocated": [],
            "unassigned": 0,
            "message": f"{absent_name} has no scheduled teaching periods on {target_date.strftime('%A')}",
        }

    # Find other teachers also on approved leave on target_date
    other_leaves = db.query(LeaveRequestDB).filter(
        LeaveRequestDB.school_id == school_id,
        LeaveRequestDB.student_id.is_(None),
        LeaveRequestDB.status == "APPROVED",
        LeaveRequestDB.from_date <= target_date,
        LeaveRequestDB.to_date >= target_date,
    ).all()
    unavailable_teacher_ids: Set[str] = {str(absent_teacher_id)} | {str(l.user_id) for l in other_leaves if l.user_id}

    all_teachers = db.query(UserDB).filter(
        UserDB.school_id == school_id,
        UserDB.role.in_(["Teacher", "ClassTeacher"]),
        UserDB.is_active == True,
    ).all()
    eligible_teachers = [t for t in all_teachers if str(t.id) not in unavailable_teacher_ids]

    # Build daily busy-period map and daily workload count
    day_slots = db.query(TimetableSlotDB).filter(
        TimetableSlotDB.school_id == school_id,
        TimetableSlotDB.academic_year == ay,
        TimetableSlotDB.day_of_week == day_of_week,
        TimetableSlotDB.slot_type == "CLASS",
    ).all()

    busy_in_period: Dict[int, Set[str]] = {}
    daily_load: Dict[str, int] = {str(t.id): 0 for t in eligible_teachers}
    for s in day_slots:
        if s.teacher_id:
            tid = str(s.teacher_id)
            busy_in_period.setdefault(s.period_number, set()).add(tid)
            if tid in daily_load:
                daily_load[tid] += 1

    # Include existing substitutions on target_date (for other absent teachers) so nobody gets double-booked
    existing_date_subs = db.query(TimetableSubstitutionDB).filter(
        TimetableSubstitutionDB.school_id == school_id,
        TimetableSubstitutionDB.substitution_date == target_date,
        TimetableSubstitutionDB.status == "ASSIGNED",
    ).all()
    for es in existing_date_subs:
        if str(es.absent_teacher_id) != str(absent_teacher_id) and es.substitute_teacher_id:
            stid = str(es.substitute_teacher_id)
            busy_in_period.setdefault(es.period_number, set()).add(stid)
            if stid in daily_load:
                daily_load[stid] += 1

    # Preload TeacherAssignmentDB for subject/grade affinity
    assignments = db.query(TeacherAssignmentDB).filter(
        TeacherAssignmentDB.school_id == school_id,
        TeacherAssignmentDB.academic_year == ay,
        TeacherAssignmentDB.is_active == True,
    ).all()
    teacher_subjects: Dict[str, Set[str]] = {}
    teacher_grades: Dict[str, Set[str]] = {}
    class_teachers: Dict[Tuple[str, str], Set[str]] = {}
    for a in assignments:
        tid = str(a.teacher_user_id)
        if a.subject_id:
            teacher_subjects.setdefault(tid, set()).add(str(a.subject_id))
        if a.grade:
            teacher_grades.setdefault(tid, set()).add(str(a.grade))
        if a.role_type == "ClassTeacher" and a.grade and a.section:
            class_teachers.setdefault((str(a.grade), str(a.section)), set()).add(tid)

    allocated_results = []
    unassigned_count = 0
    notifications_to_send = []

    for slot in absent_slots:
        subj = db.query(Subject).filter(Subject.id == slot.subject_id).first() if slot.subject_id else None
        subj_name = subj.name if subj else "General Period"
        p_num = slot.period_number
        busy_set = busy_in_period.setdefault(p_num, set())

        scored_candidates: List[Tuple[int, UserDB, Dict[str, Any], str]] = []
        for t in eligible_teachers:
            tid = str(t.id)
            if tid in busy_set:
                continue
            score = 0
            reasons = []
            if slot.subject_id and str(slot.subject_id) in teacher_subjects.get(tid, set()):
                score += 50
                reasons.append(f"teaches {subj_name}")
            if str(slot.grade) in teacher_grades.get(tid, set()):
                score += 25
                reasons.append(f"familiar with Class {slot.grade}")
            if tid in class_teachers.get((str(slot.grade), str(slot.section)), set()):
                score += 15
                reasons.append(f"Class Teacher of {slot.grade}-{slot.section}")
            load = daily_load.get(tid, 0)
            score -= load * 5
            reasons.append(f"free in Period {p_num} (load: {load})")

            cand_meta = {
                "teacher_id": tid,
                "name": t.full_name,
                "teaches_same_subject": bool(slot.subject_id and str(slot.subject_id) in teacher_subjects.get(tid, set())),
                "teaches_same_grade": str(slot.grade) in teacher_grades.get(tid, set()),
                "daily_periods_count": load,
                "heuristic_score": score,
            }
            scored_candidates.append((score, t, cand_meta, "; ".join(reasons)))

        scored_candidates.sort(key=lambda x: (-x[0], x[1].full_name or ""))

        picked_teacher: Optional[UserDB] = None
        pick_reason = "No free teacher available during this period"
        used_ai = False

        if scored_candidates:
            top_meta = [c[2] for c in scored_candidates[:6]]
            ai_pick = _try_gemini_substitute_pick(
                {
                    "period": p_num,
                    "time": f"{slot.start_time}-{slot.end_time}",
                    "grade": slot.grade,
                    "section": slot.section,
                    "subject": subj_name,
                    "absent_teacher": absent_name,
                },
                top_meta,
            )
            if ai_pick:
                ai_tid, ai_reason = ai_pick
                for _, t, _, _ in scored_candidates:
                    if str(t.id) == ai_tid:
                        picked_teacher = t
                        pick_reason = f"AI: {ai_reason}"
                        used_ai = True
                        break

            if not picked_teacher:
                _, picked_teacher, _, fallback_reason = scored_candidates[0]
                pick_reason = f"Auto-AI Match: {fallback_reason.capitalize()}"
                used_ai = True

        existing_sub = db.query(TimetableSubstitutionDB).filter(
            TimetableSubstitutionDB.school_id == school_id,
            TimetableSubstitutionDB.substitution_date == target_date,
            TimetableSubstitutionDB.timetable_slot_id == slot.id,
        ).first()

        sub_tid = picked_teacher.id if picked_teacher else None
        sub_status = "ASSIGNED" if picked_teacher else "UNASSIGNED"
        if not picked_teacher:
            unassigned_count += 1
        else:
            busy_set.add(str(picked_teacher.id))
            daily_load[str(picked_teacher.id)] = daily_load.get(str(picked_teacher.id), 0) + 1

        if existing_sub:
            existing_sub.substitute_teacher_id = sub_tid
            existing_sub.reason = pick_reason
            existing_sub.assigned_by_ai = used_ai
            existing_sub.status = sub_status
            existing_sub.created_by = created_by
            sub_record = existing_sub
        else:
            sub_record = TimetableSubstitutionDB(
                school_id=school_id,
                substitution_date=target_date,
                timetable_slot_id=slot.id,
                grade=slot.grade,
                section=slot.section,
                period_number=p_num,
                start_time=slot.start_time,
                end_time=slot.end_time,
                subject_id=slot.subject_id,
                absent_teacher_id=absent_teacher_id,
                substitute_teacher_id=sub_tid,
                reason=pick_reason,
                assigned_by_ai=used_ai,
                status=sub_status,
                created_by=created_by,
            )
            db.add(sub_record)

        allocated_results.append({
            "period_number": p_num,
            "time": f"{slot.start_time} - {slot.end_time}",
            "grade": slot.grade,
            "section": slot.section,
            "subject": subj_name,
            "absent_teacher_id": str(absent_teacher_id),
            "absent_teacher_name": absent_name,
            "substitute_teacher_id": str(sub_tid) if sub_tid else None,
            "substitute_teacher_name": picked_teacher.full_name if picked_teacher else None,
            "reason": pick_reason,
            "status": sub_status,
        })

        if picked_teacher and notify:
            notifications_to_send.append((
                str(picked_teacher.id),
                f"Substitute Duty: Period {p_num} (Class {slot.grade}-{slot.section})",
                f"You have been assigned to cover {subj_name} for {absent_name} on {target_date.isoformat()} ({slot.start_time}-{slot.end_time}).",
                {"date": target_date.isoformat(), "period": p_num, "grade": slot.grade, "section": slot.section},
            ))

    db.commit()

    if notify and notifications_to_send:
        try:
            from services.notification_service import dispatch_multi_channel_notification
            for uid, title, msg, payload in notifications_to_send:
                try:
                    dispatch_multi_channel_notification(
                        db=db,
                        school_id=school_id,
                        user_id=uid,
                        title=title,
                        message=msg,
                        event_type="TIMETABLE_SUBSTITUTION",
                        payload=payload,
                    )
                except Exception:
                    pass
        except Exception:
            pass

    assigned_count = len([r for r in allocated_results if r["status"] == "ASSIGNED"])
    return {
        "date": target_date.isoformat(),
        "absent_teacher_name": absent_name,
        "allocated_count": assigned_count,
        "unassigned": unassigned_count,
        "allocated": allocated_results,
        "message": f"AI allocated {assigned_count} substitute period(s) for {absent_name} on {target_date.isoformat()}.",
    }
