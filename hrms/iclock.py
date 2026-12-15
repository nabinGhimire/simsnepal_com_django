"""hrms.iclock — ZKTeco ADMS/ICLock push endpoints.

The biometric terminal is configured with this server's address and calls
these URLs itself, so they are CSRF-exempt and require no login. Each request
is routed to a school by the device serial number (``SN``) registered in
:class:`~hrms.models.BiometricDevice`.

Flow (standard ZKTeco push / ADMS):

* ``GET  /hrms/iclock/cdata?SN=...&options=all``   → handshake, returns config.
* ``POST /hrms/iclock/cdata?SN=...&table=ATTLOG``  → attendance upload.
* ``GET  /hrms/iclock/getrequest?SN=...``          → server commands (none).
* ``GET  /hrms/iclock/ping?SN=...``                → keep-alive.
* ``GET  /hrms/iclock/devicecmd?SN=...``           → command result ack.
"""

from __future__ import annotations

import datetime

from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import services
from .models import BiometricDevice, StaffPunch

_TEXT = 'text/plain; charset=utf-8'

# ZKTeco punch status codes → our in/out classification.
_STATE_BY_CODE = {
    '0': StaffPunch.STATE_IN,
    '1': StaffPunch.STATE_OUT,
    '4': StaffPunch.STATE_IN,   # overtime-in
    '5': StaffPunch.STATE_OUT,  # overtime-out
}


def _device(request):
    """Resolve the requesting device (and its school) from the SN parameter."""
    sn = (request.GET.get('SN') or request.POST.get('SN') or '').strip()
    if not sn:
        return None
    return (
        BiometricDevice.objects
        .filter(serial_number=sn, active=True)
        .select_related('school')
        .first()
    )


def _parse_dt(raw):
    raw = (raw or '').strip()
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y/%m/%d %H:%M:%S'):
        try:
            return datetime.datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def cdata(request):
    device = _device(request)
    if device is None:
        # Unknown/unregistered device — keep the terminal happy, store nothing.
        return HttpResponse('OK', content_type=_TEXT)

    if request.method == 'GET':
        # Handshake — return the terminal's configuration block.
        device.last_seen_at = timezone.now()
        device.save(update_fields=['last_seen_at', 'updated_at'])
        body = '\r\n'.join([
            f'GET OPTION FROM: {device.serial_number}',
            'Stamp=9999',
            'OpStamp=9999',
            'ErrorDelay=60',
            'Delay=30',
            'TransTimes=00:00;14:05',
            'TransInterval=1',
            'TransFlag=TransData AttLog',
            'TimeZone=5.75',
            'Realtime=1',
            'Encrypt=0',
        ]) + '\r\n'
        return HttpResponse(body, content_type=_TEXT)

    # POST — attendance / operation log upload.
    text = request.body.decode('utf-8', errors='ignore')
    if not text.strip():
        return HttpResponse('OK', content_type=_TEXT)

    table = (request.GET.get('table') or '').upper()
    if table and table != 'ATTLOG':
        # Operation logs and other tables are acknowledged but not stored.
        return HttpResponse('OK: 0', content_type=_TEXT)

    created = 0
    dates = set()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split('\t')
        if len(parts) < 2:
            continue
        pin = parts[0].strip()
        when = _parse_dt(parts[1])
        if not pin or when is None:
            continue
        code = parts[2].strip() if len(parts) > 2 else ''
        _, was_created = services.record_punch(
            school=device.school,
            device=device,
            device_pin=pin,
            punch_time=when,
            punch_state=_STATE_BY_CODE.get(code, StaffPunch.STATE_UNKNOWN),
            raw=line[:255],
        )
        if was_created:
            created += 1
        dates.add(timezone.localtime(timezone.make_aware(when)).date())

    for punch_date in dates:
        services.recalc_attendance_for_date(device.school, punch_date)

    return HttpResponse(f'OK: {created}', content_type=_TEXT)


@csrf_exempt
@require_http_methods(['GET'])
def getrequest(request):
    # No server-initiated commands are queued.
    return HttpResponse('OK', content_type=_TEXT)


@csrf_exempt
@require_http_methods(['GET'])
def ping(request):
    device = _device(request)
    if device is not None:
        device.last_seen_at = timezone.now()
        device.save(update_fields=['last_seen_at', 'updated_at'])
    return HttpResponse('OK', content_type=_TEXT)


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def devicecmd(request):
    return HttpResponse('OK', content_type=_TEXT)
