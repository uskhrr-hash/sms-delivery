from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from starlette.middleware.sessions import SessionMiddleware

from app.admin.routes import router as admin_router
from app.api.health import router as health_router
from app.api.messages import router as messages_router
from app.api.routing import router as routing_router
from app.api.webhooks import router as webhooks_router
from app.config import get_settings
from app.database import init_db
from app.database import SessionLocal
from app.services.api_clients import seed_clients_from_env
from app.services.booking_centers import bootstrap_centers_from_devices, sync_booking_centers
from app.services.booking_routing import push_routing_snapshot_to_booking
from app.services.gateway_delivery_sync import delivery_sync_loop
from app.services.gateway_webhooks import ensure_delivery_webhooks_registered
from app.worker import worker_loop

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')

_FAVICON_PATH = Path(__file__).resolve().parent / 'admin' / 'static' / 'favicon.svg'


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    db = SessionLocal()
    try:
        seed_clients_from_env(db)
        bootstrap_centers_from_devices(db)
        sync_booking_centers(db)
        push_routing_snapshot_to_booking(db)
        await ensure_delivery_webhooks_registered(db)
    finally:
        db.close()
    stop_event = asyncio.Event()
    task = asyncio.create_task(worker_loop(stop_event))
    sync = asyncio.create_task(delivery_sync_loop(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        await asyncio.gather(task, sync)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.add_middleware(SessionMiddleware, secret_key=settings.admin_password + '-session')
    app.include_router(health_router)
    app.include_router(messages_router)
    app.include_router(routing_router)
    app.include_router(webhooks_router)
    app.include_router(admin_router)

    @app.get('/favicon.ico', include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(_FAVICON_PATH, media_type='image/svg+xml')

    return app


app = create_app()
