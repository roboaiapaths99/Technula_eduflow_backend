"""
Real-time WebSocket & Server-Sent Events (SSE) API.
Enables instant chat message delivery, live attendance pulses, and dashboard KPI streaming.
"""
from __future__ import annotations
import asyncio
import json
import logging
from typing import Optional
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query, Depends, HTTPException
from fastapi.responses import StreamingResponse
from jose import jwt, JWTError

from core.config import settings
from db.session import get_db, SessionLocal
from models.user_db import UserDB
from services.websocket_manager import manager
from auth.dependencies import get_current_user, require_role, require_school_match

logger = logging.getLogger("realtime_api")

router = APIRouter(prefix="/realtime", tags=["Realtime & WebSockets"])


def _authenticate_ws_token(token: str) -> Optional[dict]:
    """Decode JWT token for WebSocket connection authentication."""
    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
        return payload
    except JWTError:
        return None


@router.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    token: Optional[str] = Query(None),
):
    """
    WebSocket endpoint for authenticated users.
    Supports first-message {"type": "auth", "token": "<JWT>"} (preferred) or ?token=<JWT>.
    """
    already_accepted = False
    if not token:
        await websocket.accept()
        already_accepted = True
        try:
            raw_auth = await asyncio.wait_for(websocket.receive_text(), timeout=5.0)
            auth_msg = json.loads(raw_auth)
            if isinstance(auth_msg, dict) and auth_msg.get("type") == "auth":
                token = auth_msg.get("token")
        except Exception:
            await websocket.close(code=4001, reason="Missing authentication token")
            return
    if not token:
        await websocket.close(code=4001, reason="Missing authentication token")
        return

    payload = _authenticate_ws_token(token)
    if not payload:
        await websocket.close(code=4003, reason="Invalid or expired token")
        return

    raw_uid = payload.get("sub") or payload.get("id")
    if not raw_uid:
        await websocket.close(code=4003, reason="Invalid token payload")
        return
    user_id = str(raw_uid)
    school_id = str(payload.get("school_id") or "")
    extra_school_ids = []

    db = SessionLocal()
    try:
        from models.school import SchoolDB
        from models.parent_student_db import ParentStudentDB
        from models.student_db import StudentDB
        from auth.auth_service import compute_password_version
        user = db.query(UserDB).filter(UserDB.id == user_id).first()
        if not user or not getattr(user, "is_active", True) or getattr(user, "deleted_at", None) is not None:
            await websocket.close(code=4003, reason="User inactive or deleted")
            return
        token_pwd_v = payload.get("pwd_v")
        if token_pwd_v and token_pwd_v != compute_password_version(user.password_hash):
            await websocket.close(code=4003, reason="Token revoked")
            return
        if school_id:
            sch = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
            if sch and getattr(sch, "is_suspended", False):
                await websocket.close(code=4003, reason="School account suspended")
                return
        if (getattr(user, "role", "") or "").strip().lower() == "parent":
            child_schools = (
                db.query(StudentDB.school_id)
                .join(ParentStudentDB, ParentStudentDB.student_id == StudentDB.id)
                .filter(
                    ParentStudentDB.parent_user_id == user.id,
                    ParentStudentDB.is_verified == True,
                    ParentStudentDB.status == "approved",
                    StudentDB.is_active == True,
                )
                .distinct()
                .all()
            )
            extra_school_ids = [str(row[0]) for row in child_schools if row and row[0]]
    finally:
        db.close()

    await manager.connect(websocket, user_id=user_id, school_id=school_id, accept=not already_accepted, school_ids=extra_school_ids)
    try:
        # Send initial connection handshake
        await websocket.send_text(json.dumps({
            "type": "connection_established",
            "user_id": user_id,
            "school_id": school_id,
            "timestamp": asyncio.get_event_loop().time()
        }))

        while True:
            raw_data = await websocket.receive_text()
            try:
                msg = json.loads(raw_data)
                msg_type = msg.get("type")

                if msg_type == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))

                elif msg_type == "subscribe_chat":
                    conv_id = msg.get("conversation_id")
                    if conv_id:
                        parts = str(conv_id).split("_")
                        authorized = len(parts) == 2 and user_id in parts
                        if authorized:
                            other_id = parts[1] if parts[0] == user_id else parts[0]
                            import uuid as _uuid
                            try:
                                _uuid.UUID(str(other_id))
                            except ValueError:
                                authorized = False
                        if authorized:
                            db = SessionLocal()
                            try:
                                other_user = db.query(UserDB).filter(UserDB.id == other_id).first()
                                if not other_user or (school_id and str(other_user.school_id) != school_id):
                                    authorized = False
                            finally:
                                db.close()
                        if not authorized:
                            await websocket.send_text(json.dumps({
                                "type": "error",
                                "detail": "Forbidden: not a participant in this conversation"
                            }))
                            continue
                        await manager.subscribe_conversation(websocket, conv_id)
                        await websocket.send_text(json.dumps({
                            "type": "subscribed",
                            "conversation_id": conv_id
                        }))

                elif msg_type == "unsubscribe_chat":
                    conv_id = msg.get("conversation_id")
                    if conv_id:
                        await manager.unsubscribe_conversation(websocket, conv_id)
                        await websocket.send_text(json.dumps({
                            "type": "unsubscribed",
                            "conversation_id": conv_id
                        }))

            except json.JSONDecodeError:
                pass

    except WebSocketDisconnect:
        await manager.disconnect(websocket, user_id=user_id, school_id=school_id, school_ids=extra_school_ids)
    except Exception as e:
        logger.warning(f"WebSocket error for user {user_id}: {e}")
        await manager.disconnect(websocket, user_id=user_id, school_id=school_id, school_ids=extra_school_ids)


@router.get("/sse/kpis")
async def sse_dashboard_kpis(
    school_id: Optional[str] = None,
    user=Depends(get_current_user),
):
    """
    Server-Sent Events (SSE) endpoint for live dashboard KPI refresh.
    Pushes periodic KPI heartbeat pulses to connected browsers.
    """
    target_school = str(school_id or user.school_id or "")
    if target_school:
        require_school_match(user, target_school)

    async def event_generator():
        try:
            for iteration in range(60):  # Stream up to 5-10 minutes per connection
                pulse_data = {
                    "event": "kpi_pulse",
                    "school_id": target_school,
                    "iteration": iteration,
                    "status": "healthy"
                }
                yield f"data: {json.dumps(pulse_data)}\n\n"
                await asyncio.sleep(10)  # Pulse every 10 seconds
        except asyncio.CancelledError:
            pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Content-Type": "text/event-stream",
            "X-Accel-Buffering": "no",
        }
    )


@router.post("/pulse")
async def trigger_realtime_pulse(
    event_type: str,
    target_school_id: Optional[str] = None,
    target_user_id: Optional[str] = None,
    data: Optional[dict] = None,
    user=Depends(require_role(["Admin", "Teacher"])),
    db=Depends(get_db),
):
    """Admin/Teacher endpoint to broadcast an instant real-time event to school or user."""
    if target_school_id:
        require_school_match(user, target_school_id)
    if target_user_id and (user.role or "").strip().lower() != "superadmin":
        target_user = db.query(UserDB).filter(UserDB.id == target_user_id).first()
        if not target_user or str(target_user.school_id) != str(user.school_id):
            raise HTTPException(status_code=403, detail="Cannot dispatch pulse to user outside your school")
    payload = {
        "type": event_type,
        "sender": str(user.id),
        "data": data or {}
    }
    if target_user_id:
        await manager.send_to_user(target_user_id, payload)
    elif target_school_id:
        await manager.broadcast_to_school(target_school_id, payload)
    elif user.school_id:
        await manager.broadcast_to_school(str(user.school_id), payload)

    return {"status": "dispatched", "type": event_type}
