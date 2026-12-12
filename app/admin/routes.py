from __future__ import annotations

import secrets
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.models import ApiClient, BookingCenter, Device, IncomingMessage, MessageStatus, OutboundMessage
from app.services.api_clients import create_client, mask_api_key, regenerate_key
from app.services.diagnostics import collect_checks, enqueue_test_sms
from app.services.gateway_stale_cleanup import cancel_stale_gateway_pending
from app.services.booking_centers import (
    center_select_label,
    list_booking_centers,
    resolve_device_center_bind,
    sync_booking_centers,
)
from app.services.booking_routing import after_routing_changed, center_has_active_device
from app.services.send_routing import normalize_center_id

router = APIRouter(prefix='/admin', tags=['admin'])
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / 'templates'))
templates.env.globals['center_select_label'] = center_select_label

_UTC = timezone.utc
_LOCAL_TZ = ZoneInfo('Asia/Yekaterinburg')


def _current_month_start_utc() -> datetime:
    now_local = datetime.now(_LOCAL_TZ)
    start_local = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(_UTC)


def parse_sim_number(raw: str) -> int | None:
    value = raw.strip()
    if not value or value == 'auto':
        return None
    num = int(value)
    if num not in (1, 2):
        raise ValueError('sim_number must be 1, 2 or auto')
    return num


def require_admin(request: Request) -> None:
    if not request.session.get('admin'):
        raise HTTPException(status_code=302, headers={'Location': '/admin/login'})


@router.get('/login', response_class=HTMLResponse)
def login_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, 'login.html', {'error': None})


@router.post('/login')
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
) -> RedirectResponse:
    settings = get_settings()
    if secrets.compare_digest(username, settings.admin_user) and secrets.compare_digest(
        password, settings.admin_password
    ):
        request.session['admin'] = True
        return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request,
        'login.html',
        {'error': 'Неверный логин или пароль'},
        status_code=401,
    )


@router.get('/logout')
def logout(request: Request) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse('/admin/login', status.HTTP_303_SEE_OTHER)


@router.get('/', response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def dashboard(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    stats = {
        'queued': db.scalar(
            select(func.count()).select_from(OutboundMessage).where(
                OutboundMessage.status == MessageStatus.QUEUED
            )
        ),
        'sent_total': db.scalar(
            select(func.count()).select_from(OutboundMessage).where(
                OutboundMessage.status == MessageStatus.SENT
            )
        ),
        'failed_month': db.scalar(
            select(func.count()).select_from(OutboundMessage).where(
                OutboundMessage.status == MessageStatus.FAILED,
                OutboundMessage.created_at >= _current_month_start_utc(),
            )
        ),
        'incoming_new': db.scalar(
            select(func.count()).select_from(IncomingMessage).where(IncomingMessage.processed.is_(False))
        ),
    }
    sync_booking_centers(db)
    booking_centers = list_booking_centers(db)
    center_by_id = {c.center_id: c for c in booking_centers}
    devices = db.scalars(select(Device).order_by(Device.sort_order, Device.id)).all()
    device_error = request.session.pop('device_error', None)
    cleanup_flash = request.session.pop('gateway_cleanup_stats', None)
    return templates.TemplateResponse(
        request,
        'dashboard.html',
        {
            'stats': stats,
            'devices': devices,
            'booking_centers': booking_centers,
            'center_by_id': center_by_id,
            'settings': get_settings(),
            'device_error': device_error,
            'cleanup_flash': cleanup_flash,
        },
    )


@router.post('/gateway/cancel-stale', dependencies=[Depends(require_admin)])
async def gateway_cancel_stale(
    request: Request,
    db: Session = Depends(get_db),
    min_age_hours: float = Form(6.0),
    # Без галочки поле не приходит — default '0', иначе «сняли галочку», а фильтр остаётся.
    only_past_appointments: str = Form('0'),
    max_cancel: int = Form(200),
    dry_run: str = Form(''),
) -> RedirectResponse:
    stats = await cancel_stale_gateway_pending(
        db,
        min_age_hours=min_age_hours,
        only_past_appointments=only_past_appointments in ('1', 'on', 'true', 'yes'),
        max_cancel=max(1, min(max_cancel, 500)),
        dry_run=dry_run in ('1', 'on', 'true', 'yes'),
    )
    request.session['gateway_cleanup_stats'] = stats
    return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)


@router.post('/devices', dependencies=[Depends(require_admin)])
def add_device(
    request: Request,
    db: Session = Depends(get_db),
    name: str = Form(...),
    gateway_device_id: str = Form(...),
    gateway_username: str = Form(...),
    gateway_password: str = Form(...),
    phone_label: str = Form(''),
    phone_label_sim2: str = Form(''),
    name_sim2: str = Form(''),
    sort_order: int = Form(0),
    sim_slots: str = Form('1'),
    sim_number: str = Form('auto'),
    bind_center: str = Form(''),
) -> RedirectResponse:
    base_name = name.strip()
    gw_id = gateway_device_id.strip()
    gw_user = gateway_username.strip()
    gw_pass = gateway_password.strip()
    dual = sim_slots.strip() == '2'
    bind_cid, bind_lbl = resolve_device_center_bind(db, bind_center)

    if dual:
        second_name = name_sim2.strip() or f'{base_name}-sim2'
        db.add(
            Device(
                name=base_name,
                gateway_device_id=gw_id,
                gateway_username=gw_user,
                gateway_password=gw_pass,
                phone_label=phone_label.strip(),
                sort_order=sort_order,
                sim_number=1,
                bind_center_id=bind_cid,
                bind_center_label=bind_lbl,
            )
        )
        db.add(
            Device(
                name=second_name,
                gateway_device_id=gw_id,
                gateway_username=gw_user,
                gateway_password=gw_pass,
                phone_label=phone_label_sim2.strip(),
                sort_order=sort_order + 1,
                sim_number=2,
                bind_center_id=bind_cid,
                bind_center_label=bind_lbl,
            )
        )
    else:
        try:
            sim = parse_sim_number(sim_number)
        except ValueError:
            request.session['device_error'] = 'SIM: укажите auto, 1 или 2'
            return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)
        db.add(
            Device(
                name=base_name,
                gateway_device_id=gw_id,
                gateway_username=gw_user,
                gateway_password=gw_pass,
                phone_label=phone_label.strip(),
                sort_order=sort_order,
                sim_number=sim,
                bind_center_id=bind_cid,
                bind_center_label=bind_lbl,
            )
        )
    try:
        db.commit()
        after_routing_changed(db)
    except IntegrityError:
        db.rollback()
        request.session['device_error'] = 'Не удалось добавить: имя устройства уже занято'
    return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)


@router.post('/devices/{device_id}/update', dependencies=[Depends(require_admin)])
def update_device(
    request: Request,
    device_id: int,
    db: Session = Depends(get_db),
    name: str = Form(...),
    gateway_device_id: str = Form(...),
    gateway_username: str = Form(...),
    gateway_password: str = Form(''),
    phone_label: str = Form(''),
    sort_order: int = Form(0),
    sim_number: str = Form('auto'),
    bind_center: str = Form(''),
) -> RedirectResponse:
    device = db.get(Device, device_id)
    if not device:
        return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)
    try:
        sim = parse_sim_number(sim_number)
    except ValueError:
        request.session['device_error'] = 'SIM: укажите auto, 1 или 2'
        return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)
    device.name = name.strip()
    device.gateway_device_id = gateway_device_id.strip()
    device.gateway_username = gateway_username.strip()
    if gateway_password.strip():
        device.gateway_password = gateway_password.strip()
    device.phone_label = phone_label.strip()
    device.sort_order = sort_order
    device.sim_number = sim
    bind_cid, bind_lbl = resolve_device_center_bind(db, bind_center)
    device.bind_center_id = bind_cid
    device.bind_center_label = bind_lbl
    try:
        db.commit()
        after_routing_changed(db)
    except IntegrityError:
        db.rollback()
        request.session['device_error'] = (
            f'Не удалось сохранить «{name.strip()}»: имя уже занято'
        )
    return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)


@router.post('/devices/{device_id}/add-sibling-sim', dependencies=[Depends(require_admin)])
def add_sibling_sim(
    request: Request,
    device_id: int,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Вторая строка очереди для другого слота того же телефона (тот же Gateway ID)."""
    device = db.get(Device, device_id)
    if not device or device.sim_number not in (1, 2):
        request.session['device_error'] = (
            'Сначала укажите SIM 1 или 2 (не auto), затем добавьте пару.'
        )
        return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)
    other_sim = 2 if device.sim_number == 1 else 1
    exists = db.scalar(
        select(Device.id).where(
            Device.gateway_device_id == device.gateway_device_id,
            Device.sim_number == other_sim,
        )
    )
    if exists:
        request.session['device_error'] = f'Строка для SIM {other_sim} с этим Gateway ID уже есть'
        return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)
    base = device.name
    if base.endswith('-sim1') or base.endswith('-sim2'):
        base = base.rsplit('-sim', 1)[0]
    new_name = f'{base}-sim{other_sim}'
    if db.scalar(select(Device.id).where(Device.name == new_name)):
        new_name = f'{new_name}-{device.id}'
    db.add(
        Device(
            name=new_name,
            gateway_device_id=device.gateway_device_id,
            gateway_username=device.gateway_username,
            gateway_password=device.gateway_password,
            phone_label='',
            sort_order=device.sort_order + 1,
            sim_number=other_sim,
            enabled=False,
            bind_center_id=device.bind_center_id,
            bind_center_label=device.bind_center_label,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        request.session['device_error'] = 'Не удалось создать пару: имя занято'
    return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)


@router.post('/devices/{device_id}/toggle', dependencies=[Depends(require_admin)])
def toggle_device(device_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    device = db.get(Device, device_id)
    if device:
        device.enabled = not device.enabled
        db.commit()
        after_routing_changed(db)
    return RedirectResponse('/admin/', status.HTTP_303_SEE_OTHER)


@router.get('/centers', response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def centers_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    sync_flash = request.session.pop('centers_sync_flash', None)
    centers = list_booking_centers(db)
    devices = db.scalars(select(Device).order_by(Device.sort_order, Device.id)).all()
    devices_by_center: dict[str, list[Device]] = {}
    for d in devices:
        cid = (d.bind_center_id or '').strip()
        if cid:
            devices_by_center.setdefault(cid, []).append(d)
    rows = []
    for c in centers:
        cid = c.center_id
        rows.append(
            {
                'center': c,
                'devices': devices_by_center.get(cid, []),
                'has_device': center_has_active_device(db, cid),
                'gate_eligible': c.gate_enabled and center_has_active_device(db, cid),
            }
        )
    unbound = [d for d in devices if not (d.bind_center_id or '').strip()]
    return templates.TemplateResponse(
        request,
        'centers.html',
        {
            'rows': rows,
            'unbound_devices': unbound,
            'devices': devices,
            'sync_flash': sync_flash,
        },
    )


@router.post('/centers/sync', dependencies=[Depends(require_admin)])
def centers_sync(request: Request, db: Session = Depends(get_db)) -> RedirectResponse:
    updated, new_rows = sync_booking_centers(db)
    request.session['centers_sync_flash'] = f'Синхронизация: обновлено {updated}, новых {new_rows}'
    after_routing_changed(db)
    return RedirectResponse('/admin/centers', status.HTTP_303_SEE_OTHER)


@router.post('/centers/{center_id}/toggle-gate', dependencies=[Depends(require_admin)])
def centers_toggle_gate(center_id: str, db: Session = Depends(get_db)) -> RedirectResponse:
    cid = normalize_center_id(center_id) or ''
    if not cid:
        return RedirectResponse('/admin/centers', status.HTTP_303_SEE_OTHER)
    row = db.get(BookingCenter, cid)
    if row is None:
        row = BookingCenter(center_id=cid, gate_enabled=True)
        db.add(row)
    else:
        row.gate_enabled = not row.gate_enabled
    db.commit()
    after_routing_changed(db)
    return RedirectResponse('/admin/centers', status.HTTP_303_SEE_OTHER)


@router.post('/centers/{center_id}/bind-device', dependencies=[Depends(require_admin)])
def centers_bind_device(
    center_id: str,
    db: Session = Depends(get_db),
    device_id: int = Form(...),
) -> RedirectResponse:
    cid = normalize_center_id(center_id) or ''
    device = db.get(Device, device_id)
    if not cid or not device:
        return RedirectResponse('/admin/centers', status.HTTP_303_SEE_OTHER)
    center = db.get(BookingCenter, cid)
    label = ''
    if center:
        label = (center.name or center.address or '').strip()
    elif (device.bind_center_label or '').strip():
        label = device.bind_center_label.strip()
    device.bind_center_id = cid
    if label:
        device.bind_center_label = label
    if center is None:
        db.add(BookingCenter(center_id=cid, name=label, gate_enabled=True))
    db.commit()
    after_routing_changed(db)
    return RedirectResponse('/admin/centers', status.HTTP_303_SEE_OTHER)


@router.post('/centers/push-routing', dependencies=[Depends(require_admin)])
def centers_push_routing(db: Session = Depends(get_db)) -> RedirectResponse:
    after_routing_changed(db)
    return RedirectResponse('/admin/centers', status.HTTP_303_SEE_OTHER)


@router.get('/messages', response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def messages_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    rows = db.scalars(select(OutboundMessage).order_by(desc(OutboundMessage.created_at)).limit(200)).all()
    return templates.TemplateResponse(request, 'messages.html', {'messages': rows})


@router.get('/incoming', response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def incoming_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    rows = db.scalars(select(IncomingMessage).order_by(desc(IncomingMessage.created_at)).limit(200)).all()
    return templates.TemplateResponse(request, 'incoming.html', {'messages': rows})


@router.get('/clients', response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def clients_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    clients = db.scalars(select(ApiClient).order_by(ApiClient.name)).all()
    flash_key = request.session.pop('flash_api_key', None)
    flash_name = request.session.pop('flash_client_name', None)
    error = request.session.pop('clients_error', None)
    return templates.TemplateResponse(
        request,
        'clients.html',
        {
            'clients': clients,
            'flash_key': flash_key,
            'flash_name': flash_name,
            'error': error,
            'mask_api_key': mask_api_key,
        },
    )


@router.post('/clients', dependencies=[Depends(require_admin)])
def add_client(
    request: Request,
    db: Session = Depends(get_db),
    name: str = Form(...),
) -> RedirectResponse:
    try:
        client = create_client(db, name)
        request.session['flash_api_key'] = client.api_key
        request.session['flash_client_name'] = client.name
    except ValueError as e:
        request.session['clients_error'] = str(e)
    return RedirectResponse('/admin/clients', status.HTTP_303_SEE_OTHER)


@router.post('/clients/{client_id}/callback', dependencies=[Depends(require_admin)])
def update_client_callback(
    client_id: int,
    db: Session = Depends(get_db),
    callback_url: str = Form(''),
) -> RedirectResponse:
    client = db.get(ApiClient, client_id)
    if client:
        client.callback_url = callback_url.strip()
        db.commit()
    return RedirectResponse('/admin/clients', status.HTTP_303_SEE_OTHER)


@router.post('/clients/{client_id}/regenerate', dependencies=[Depends(require_admin)])
def regenerate_client_key(
    request: Request,
    client_id: int,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    client = regenerate_key(db, client_id)
    if client:
        request.session['flash_api_key'] = client.api_key
        request.session['flash_client_name'] = client.name
    return RedirectResponse('/admin/clients', status.HTTP_303_SEE_OTHER)


@router.post('/clients/{client_id}/toggle', dependencies=[Depends(require_admin)])
def toggle_client(client_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    client = db.get(ApiClient, client_id)
    if client:
        client.enabled = not client.enabled
        db.commit()
    return RedirectResponse('/admin/clients', status.HTTP_303_SEE_OTHER)


@router.get('/test', response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def test_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    checks = collect_checks(db)
    flash_msg_id = request.session.pop('test_message_id', None)
    error = request.session.pop('test_error', None)
    return templates.TemplateResponse(
        request,
        'test.html',
        {
            'checks': checks,
            'flash_msg_id': flash_msg_id,
            'error': error,
            'settings': get_settings(),
        },
    )


@router.post('/test', dependencies=[Depends(require_admin)])
def test_send(
    request: Request,
    db: Session = Depends(get_db),
    phone: str = Form(...),
    text: str = Form(...),
) -> RedirectResponse:
    try:
        msg = enqueue_test_sms(db, phone, text)
        request.session['test_message_id'] = msg.id
    except ValueError as e:
        request.session['test_error'] = str(e)
    return RedirectResponse('/admin/test', status.HTTP_303_SEE_OTHER)
