from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth import verify_api_key
from app.database import get_db
from app.services.booking_routing import build_routing_snapshot

router = APIRouter(prefix='/api/v1', tags=['routing'])


@router.get('/routing/centers')
def get_routing_centers(
    db: Session = Depends(get_db),
    _client: str = Depends(verify_api_key),
) -> dict:
    """Снимок gate-маршрутизации для booking (редкий pull / после деплоя)."""
    return build_routing_snapshot(db)