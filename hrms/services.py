"""hrms.services — staff attendance rollup and overtime computation.

Biometric devices record raw punches (many per day). These helpers:

* resolve a staff member's expected *shift* (from their staff group, else the
  school default in :class:`~hrms.models.HRMSSettings`);
* detect whether a day is a school holiday via :mod:`patro.services`;
* roll the day's punches up into one :class:`~hrms.models.StaffAttendance` row
  and compute overtime (all worked time on a holiday, otherwise time beyond
  the expected shift).
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from patro import services as patro_services
from sms.models import BranchUser, Teacher
from sso.models import HamroUserProfile

from .models import (
    HRMSSettings, Staff, StaffAttendance, StaffGroupMembership, StaffPunch,
)


def ensure_teacher_registry(school, user, added_by, branch_added_by=None):
    """Keep linked teacher accounts represented in both legacy and HRMS records."""
    profile = HamroUserProfile.objects.filter(user=user).first()
    platform_id = profile.hamro_uuid if profile else None

    teacher, _ = Teacher.objects.get_or_create(
        teacher=user,
        defaults={'added_by': added_by, 'external_id': platform_id},
    )
    if platform_id and not teacher.external_id:
        teacher.external_id = platform_id
        teacher.save(update_fields=['external_id'])

    BranchUser.objects.get_or_create(
        school=school,
        user=user,
        defaults={
            'admin_status': False,
            'status': True,
            'added_by': branch_added_by or school.owner,
        },
    )

    return Staff.objects.get_or_create(
        school=school,
        user=user,
        defaults={
            'role': Staff.ROLE_TEACHER,
            'full_name': (user.get_full_name() or user.username)[:150],
            'email': user.email or '',
            'phone': (profile.mobile_number or '') if profile else '',
            'created_by': added_by,
        },
    )[0]


# ── Shift resolution ──────────────────────────────────────────────────────────

def get_settings(school_id):
    """Return (creating if needed) the HRMSSettings row for a school."""
    obj, _ = HRMSSettings.objects.get_or_create(school_id=school_id)
    return obj


def shift_minutes(start, end):
    """Whole minutes between two ``datetime.time`` values (0 when invalid)."""
    if not start or not end:
        return 0
    start_m = start.hour * 60 + start.minute
    end_m = end.hour * 60 + end.minute
    if end_m <= start_m:
        return 0
    return end_m - start_m


def staff_shift(staff, settings_obj=None):
    """Return ``(work_start, work_end)`` for a staff member.

    Precedence: the first staff group (by name) that defines a duty window,
    otherwise the school default from ``HRMSSettings``.
    """
    memberships = (
        StaffGroupMembership.objects
        .filter(
            staff=staff,
            group__active=True,
            group__work_start__isnull=False,
            group__work_end__isnull=False,
        )
        .select_related('group')
        .order_by('group__name')
    )
    for membership in memberships:
        group = membership.group
        return group.work_start, group.work_end
    if settings_obj is None:
        settings_obj = get_settings(staff.school_id)
    return settings_obj.work_start, settings_obj.work_end


# ── Holiday detection ─────────────────────────────────────────────────────────

def school_is_holiday(school, ad_date):
    """True when the whole school is on holiday on ``ad_date`` (patro)."""
    if not school:
        return False
    return patro_services.holiday_for_class(school, ad_date, None, None)


# ── Punch ingest ──────────────────────────────────────────────────────────────

def record_punch(*, school, device, device_pin, punch_time,
                 punch_state=StaffPunch.STATE_UNKNOWN,
                 source=StaffPunch.SOURCE_PUSH, raw=''):
    """Store one punch (idempotent on device+pin+time).

    Returns ``(punch, created)``. The punch is linked to a staff member when
    their ``staff_code`` matches ``device_pin``.
    """
    if timezone.is_naive(punch_time):
        punch_time = timezone.make_aware(punch_time)
    staff = Staff.objects.filter(school=school, staff_code=device_pin).first()
    punch, created = StaffPunch.objects.get_or_create(
        device=device, device_pin=device_pin, punch_time=punch_time,
        defaults={
            'school': school,
            'staff': staff,
            'punch_state': punch_state,
            'source': source,
            'raw': raw,
        },
    )
    if device is not None:
        device.last_seen_at = timezone.now()
        if created:
            device.last_punch_at = punch_time
        device.save(update_fields=['last_seen_at', 'last_punch_at', 'updated_at'])
    return punch, created


def map_pin(school_id, pin, staff):
    """Assign a device PIN to a staff member and relink existing punches.

    Stores the mapping in ``Staff.staff_code`` (per project decision) and
    updates any unlinked punches carrying ``pin`` to point at ``staff``.
    """
    staff.staff_code = pin
    staff.save(update_fields=['staff_code', 'updated_at'])
    StaffPunch.objects.filter(
        school_id=school_id, device_pin=pin, staff__isnull=True,
    ).update(staff=staff)


# ── Daily rollup ──────────────────────────────────────────────────────────────

def _time_of(dt):
    return timezone.localtime(dt).time().replace(second=0, microsecond=0)


@transaction.atomic
def recalc_staff_day(staff, ad_date, *, settings_obj=None, is_holiday=None):
    """Recompute one staff member's :class:`StaffAttendance` for a day.

    Times and overtime are derived from the day's punches. An attendance row
    whose status was set manually to a non-present value (absent / leave /
    half-day) is preserved.
    """
    if settings_obj is None:
        settings_obj = get_settings(staff.school_id)
    if is_holiday is None:
        is_holiday = school_is_holiday(staff.school, ad_date)

    punches = list(
        StaffPunch.objects.filter(staff=staff, punch_date=ad_date).order_by('punch_time')
    )
    att = StaffAttendance.objects.filter(
        school_id=staff.school_id, staff=staff, date=ad_date,
    ).first()

    first_in = last_out = None
    worked = 0
    if punches:
        first_in = _time_of(punches[0].punch_time)
        last_out = _time_of(punches[-1].punch_time)
        worked = shift_minutes(first_in, last_out)

    work_start, work_end = staff_shift(staff, settings_obj)
    expected = shift_minutes(work_start, work_end)
    overtime = worked if is_holiday else max(0, worked - expected)

    auto_sync = settings_obj.auto_sync_device
    if att is None:
        # Without auto-sync we only ever update rows an admin already created.
        if not auto_sync:
            return None
        att = StaffAttendance(school_id=staff.school_id, staff=staff, date=ad_date)

    # A manual non-present status wins over the device; otherwise punches make
    # the day Present (when auto-sync is on).
    manual_override = (
        att.source == 'manual'
        and att.status in (
            StaffAttendance.ABSENT, StaffAttendance.LEAVE, StaffAttendance.HALF_DAY,
        )
    )
    if punches and auto_sync and not manual_override:
        att.status = StaffAttendance.PRESENT
        att.source = 'device'

    att.first_in = first_in
    att.last_out = last_out
    att.worked_minutes = worked
    att.is_holiday = is_holiday
    att.overtime_minutes = overtime
    att.is_overtime = overtime > 0
    att.save()
    return att


def recalc_attendance_for_date(school, ad_date):
    """Recompute the day's attendance for every affected staff member.

    Covers staff with punches and any staff who already have an attendance
    row, so holiday/overtime flags stay accurate. Returns the number of rows
    recomputed.
    """
    settings_obj = get_settings(school.id)
    is_holiday = school_is_holiday(school, ad_date)

    staff_ids = set(
        StaffPunch.objects
        .filter(school=school, punch_date=ad_date, staff__isnull=False)
        .values_list('staff_id', flat=True)
    )
    staff_ids |= set(
        StaffAttendance.objects
        .filter(school=school, date=ad_date)
        .values_list('staff_id', flat=True)
    )
    staff_map = {s.id: s for s in Staff.objects.filter(id__in=staff_ids)}
    for staff_id in staff_ids:
        staff = staff_map.get(staff_id)
        if staff is not None:
            recalc_staff_day(staff, ad_date, settings_obj=settings_obj, is_holiday=is_holiday)
    return len(staff_ids)
