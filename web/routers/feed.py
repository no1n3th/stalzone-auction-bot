"""Live feed: REST history + WebSocket broadcast for authenticated users."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from database.repositories.misc import NotificationsRepository
from utils import sessions as session_store
from web.deps import SessionDep, UserDep
from web.schemas import NotificationResponse

router = APIRouter(prefix="/api", tags=["feed"])


@router.get("/notifications", response_model=list[NotificationResponse])
async def list_notifications(
    limit: int = 50, event_type: str | None = None, _user: str = UserDep, session: Any = SessionDep
) -> Any:
    rows = await NotificationsRepository(session).recent(
        limit=max(1, min(limit, 200)), event_type=event_type
    )
    return [
        NotificationResponse(
            id=r.id,
            event_type=r.event_type,
            item_id=r.item_id,
            payload=json.loads(r.payload),
            created_at=r.created_at,
        )
        for r in rows
    ]


@router.websocket("/ws/feed")
async def ws_feed(websocket: WebSocket) -> None:
    container = websocket.app.state.container
    token = websocket.cookies.get(session_store.SESSION_COOKIE)
    username = session_store.get(token)
    if username is None:
        await websocket.accept()
        await websocket.close(code=4401)
        return
    await websocket.accept()
    queue = container.bus.ws_connect()
    container.metrics.set_gauge("ws_clients", container.bus.ws_clients_count)
    try:
        while True:
            payload = await queue.get()
            await websocket.send_text(json.dumps(payload, ensure_ascii=False))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        container.bus.ws_disconnect(queue)
        container.metrics.set_gauge("ws_clients", container.bus.ws_clients_count)
