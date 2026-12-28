"""HRMS views — staff registry, staff documents, and daily staff attendance."""

from __future__ import annotations

import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

import nepali_datetime
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from sms.models import BranchUser, EduSession, SchoolBranch, SuperBranchUser

from . import services
from .models import (
    Staff, StaffAttendance, StaffDocument,
    StaffGroup, StaffGroupMembership, StaffRole,
    BiometricDevice, HRMSSettings, StaffPunch,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

# Tabler color names allowed on staff groups (validated to avoid stray values).
TABLER_COLORS = {
    'blue', 'azure', 'indigo', 'purple', 'pink', 'red', 'orange', 'yellow',
    'lime', 'green', 'teal', 'cyan', 'secondary',
}


def _parse_int(raw, default=0):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _clean_color(raw):
    """Return a valid Tabler color name, else ''."""
    raw = (raw or '').strip().lower()
    return raw if raw in TABLER_COLORS else ''


def _user_school_id(user):
    """Return the school_id for a user (staff/teacher, then owner/admin)."""
    if not user or not user.is_authenticated:
        return None
    bu = BranchUser.objects.filter(user=user, status=True).first()
    if bu:
        return bu.school_id
    sbu = SuperBranchUser.objects.filter(user=user).first()
    if sbu:
        owned = SchoolBranch.objects.filter(owner=sbu, status=True).first()
        if owned:
            return owned.id
    return None


def _require_school_admin(request):
    """Return school_id if the user is a school admin, else None."""
    if not request.user.is_authenticated:
        return None
    bu = BranchUser.objects.select_related('school').filter(user=request.user).first()
    if bu and bu.admin_status:
        return bu.school_id
    sbu = SuperBranchUser.objects.filter(user=request.user).first()
    if sbu:
        owned = SchoolBranch.objects.filter(owner=sbu, status=True).first()
        if owned:
            return owned.id
        bu2 = BranchUser.objects.filter(added_by=sbu).first()
        if bu2:
            return bu2.school_id
    return None


def _staff_qs(school_id, active_only=False):
    qs = Staff.objects.filter(school_id=school_id).select_related('user', 'custom_role')
    if active_only:
        qs = qs.filter(status=True)
    return qs.order_by('role', 'full_name')


def _resolve_ad_date(request):
    """Resolve the selected AD date from ?date=YYYY-MM-DD (default today)."""
    raw = request.GET.get('date')
    if raw:
        try:
            return datetime.date.fromisoformat(raw)
        except ValueError:
            pass
    return timezone.now().date()


def _day_nav(selected_ad):
    """Common day-navigation context (AD + BS labels and prev/next/today URLs)."""
    today_ad = timezone.now().date()
    bs = nepali_datetime.date.from_datetime_date(selected_ad)
    return {
        'day_ad': selected_ad.isoformat(),
        'day_bs_str': f'{bs.year:04d}-{bs.month:02d}-{bs.day:02d}',
        'day_weekday_name': selected_ad.strftime('%A'),
        'is_today': selected_ad == today_ad,
        'prev_url': '?date=' + (selected_ad - datetime.timedelta(days=1)).isoformat(),
        'next_url': '?date=' + (selected_ad + datetime.timedelta(days=1)).isoformat(),
        'today_url': '?',
    }


def _parse_ad_date(raw):
    """Parse an AD 'YYYY-MM-DD' value, returning a date or None."""
    if not raw:
        return None
    try:
        return datetime.date.fromisoformat(raw)
    except (ValueError, TypeError):
        return None


def _parse_bs_date(raw):
    """Parse a BS 'YYYY-MM-DD' value and return its equivalent AD date."""
    if not raw:
        return None
    try:
        year, month, day = (int(part) for part in raw.strip().split('-'))
        return nepali_datetime.date(year, month, day).to_datetime_date()
    except (ValueError, TypeError, OverflowError):
        return None


def _parse_time(raw):
    """Parse an 'HH:MM' (or 'HH:MM:SS') value into a time, or None."""
    raw = (raw or '').strip()
    if not raw:
        return None
    for fmt in ('%H:%M', '%H:%M:%S'):
        try:
            return datetime.datetime.strptime(raw, fmt).time()
        except ValueError:
            continue
    return None


# Attendance status → display chip (letter + CSS class) used by the report grids.
ATT_META = {
    StaffAttendance.PRESENT: {'letter': 'P', 'cls': 'hr-att-present', 'cal': 'hr-cal-present', 'label': 'Present'},
    StaffAttendance.ABSENT: {'letter': 'A', 'cls': 'hr-att-absent', 'cal': 'hr-cal-absent', 'label': 'Absent'},
    StaffAttendance.LEAVE: {'letter': 'L', 'cls': 'hr-att-leave', 'cal': 'hr-cal-leave', 'label': 'On Leave'},
    StaffAttendance.HALF_DAY: {'letter': 'H', 'cls': 'hr-att-half', 'cal': 'hr-cal-half', 'label': 'Half Day'},
}
ATT_STATUS_ORDER = [StaffAttendance.PRESENT, StaffAttendance.ABSENT,
                    StaffAttendance.LEAVE, StaffAttendance.HALF_DAY]


def _resolve_bs_month(request):
    """Resolve the selected BS month from ?month=YYYY-MM (default: current BS month)."""
    today_bs = nepali_datetime.date.from_datetime_date(timezone.now().date())
    raw = (request.GET.get('month') or '').strip()
    if raw:
        try:
            y_str, m_str = raw.split('-')
            year, month = int(y_str), int(m_str)
            if 1970 <= year <= 2200 and 1 <= month <= 12:
                return year, month
        except (ValueError, TypeError):
            pass
    return today_bs.year, today_bs.month


def _resolve_bs_year(request):
    """Resolve the selected BS year from ?year=YYYY (default: current BS year)."""
    today_bs = nepali_datetime.date.from_datetime_date(timezone.now().date())
    try:
        year = int(request.GET.get('year') or '')
        if 1970 <= year <= 2200:
            return year
    except (ValueError, TypeError):
        pass
    return today_bs.year


def _bs_month_nav(bs_year, bs_month):
    """BS-month navigation context: real BS calendar days mapped to AD dates.

    Day ``d`` of the BS month corresponds to the AD date ``first_ad + (d - 1)``,
    so attendance data is looked up by AD date while the UI shows BS days.
    """
    today = timezone.now().date()
    today_bs = nepali_datetime.date.from_datetime_date(today)
    start_bs = nepali_datetime.date(bs_year, bs_month, 1)
    total_days = nepali_datetime._days_in_month(bs_year, bs_month)
    first_ad = start_bs.to_datetime_date()
    last_ad = first_ad + datetime.timedelta(days=total_days - 1)
    end_bs = nepali_datetime.date(bs_year, bs_month, total_days)
    prev_y, prev_m = (bs_year - 1, 12) if bs_month == 1 else (bs_year, bs_month - 1)
    next_y, next_m = (bs_year + 1, 1) if bs_month == 12 else (bs_year, bs_month + 1)
    return {
        'bs_year': bs_year,
        'bs_month': bs_month,
        'bs_month_label': f'{start_bs.strftime("%B")} {bs_year}',
        'bs_range_label': f'{start_bs} → {end_bs}',
        'ad_range_label': f'{first_ad.strftime("%d %b")} – {last_ad.strftime("%d %b %Y")}',
        'total_days': total_days,
        'first_ad': first_ad,
        'last_ad': last_ad,
        'is_current_month': (bs_year, bs_month) == (today_bs.year, today_bs.month),
        'prev_month_url': f'?month={prev_y:04d}-{prev_m:02d}',
        'next_month_url': f'?month={next_y:04d}-{next_m:02d}',
        'this_month_url': f'?month={today_bs.year:04d}-{today_bs.month:02d}',
    }


def _bs_year_nav(bs_year):
    """BS-year navigation context: the 12 BS months with their AD date ranges."""
    today_bs = nepali_datetime.date.from_datetime_date(timezone.now().date())
    months = []
    for m in range(1, 13):
        start_bs = nepali_datetime.date(bs_year, m, 1)
        next_bs = (nepali_datetime.date(bs_year + 1, 1, 1) if m == 12
                   else nepali_datetime.date(bs_year, m + 1, 1))
        months.append({
            'num': m,
            'label': start_bs.strftime('%b'),
            'label_full': start_bs.strftime('%B'),
            'start_ad': start_bs.to_datetime_date(),
            'end_ad': next_bs.to_datetime_date() - datetime.timedelta(days=1),
        })
    y1, y2 = months[0]['start_ad'].year, months[-1]['end_ad'].year
    return {
        'bs_year': bs_year,
        'bs_year_label': str(bs_year),
        'ad_year_label': f'{y1}' if y1 == y2 else f'{y1}–{y2}',
        'months': months,
        'is_current_year': bs_year == today_bs.year,
        'prev_year_url': f'?year={bs_year - 1}',
        'next_year_url': f'?year={bs_year + 1}',
        'this_year_url': f'?year={today_bs.year}',
    }


def _rate_class(present, marked):
    """CSS class for an attendance rate cell (green / amber / red)."""
    if not marked:
        return ''
    rate = present / marked
    if rate >= 0.9:
        return 'hr-att-present'
    if rate >= 0.75:
        return 'hr-att-leave'
    return 'hr-att-absent'


def _build_calendar(first, ndays, att):
    """Build Sunday-first calendar weeks for a month.

    ``att`` maps day number → :class:`StaffAttendance`; each cell carries the
    status chip plus the device-derived first-in / last-out / worked / overtime.
    """
    lead = (first.weekday() + 1) % 7  # Nepali week starts on Sunday
    cells = [None] * lead
    for day in range(1, ndays + 1):
        rec = att.get(day)
        status = rec.status if rec is not None else ''
        meta = ATT_META.get(status)
        title_parts = []
        if meta:
            title_parts.append(meta['label'])
        if rec is not None:
            if rec.first_in:
                title_parts.append(f'in {rec.first_in.strftime("%H:%M")}')
            if rec.last_out:
                title_parts.append(f'out {rec.last_out.strftime("%H:%M")}')
            if rec.worked_minutes:
                title_parts.append(f'worked {rec.worked_display}')
            if rec.is_overtime:
                title_parts.append(f'OT {rec.overtime_display}')
        cells.append({
            'day': day,
            'status': status or '',
            'meta': meta,
            'title': ' · '.join(title_parts),
            'first_in': rec.first_in if rec is not None else None,
            'last_out': rec.last_out if rec is not None else None,
            'worked': rec.worked_display if rec is not None else '',
            'overtime': rec.overtime_display if rec is not None else '',
            'is_overtime': bool(rec is not None and rec.is_overtime),
        })
    while len(cells) % 7:
        cells.append(None)
    return [cells[i:i + 7] for i in range(0, len(cells), 7)]


def _build_month_matrix(school_id, nav):
    """Return ``(days, rows)`` for a BS month — shared by the page and its export.

    ``days`` are the BS day columns (1…N) mapped to their real AD date; ``rows``
    hold one entry per active staff member with per-day cells and month totals.
    """
    first_ad, last_ad, ndays = nav['first_ad'], nav['last_ad'], nav['total_days']
    staff = list(_staff_qs(school_id, active_only=True))
    rec_map = {
        (r.staff_id, r.date): r
        for r in StaffAttendance.objects.filter(
            school_id=school_id, date__gte=first_ad, date__lte=last_ad)
    }

    today = timezone.now().date()
    days = [
        {'day': i + 1, 'ad': ad, 'weekday': ad.strftime('%a')[:1], 'is_today': ad == today}
        for i, ad in enumerate(first_ad + datetime.timedelta(days=i) for i in range(ndays))
    ]

    rows = []
    for s in staff:
        cells, totals = [], {st: 0 for st in ATT_STATUS_ORDER}
        ot_days, ot_minutes = 0, 0
        for d in days:
            rec = rec_map.get((s.id, d['ad']))
            status = rec.status if rec is not None else None
            if status in totals:
                totals[status] += 1
            ot = bool(rec is not None and rec.is_overtime)
            if ot:
                ot_days += 1
                ot_minutes += rec.overtime_minutes
            meta = ATT_META.get(status)
            title = meta['label'] if meta else ''
            if ot:
                title = f'{title} · OT {rec.overtime_display}'.strip(' ·')
            cells.append({
                'status': status or '', 'meta': meta,
                'letter': meta['letter'] if meta else '', 'ot': ot, 'title': title,
            })
        rows.append({
            'staff': s, 'cells': cells, **totals, 'marked': sum(totals.values()),
            'ot_days': ot_days, 'ot_minutes': ot_minutes,
            'ot_display': StaffAttendance._hm(ot_minutes),
        })
    return days, rows


def _build_year_matrix(school_id, nav):
    """Return the yearly ``rows`` for a BS year — shared by the page and its export.

    Each row carries 12 BS-month cells (present / marked) plus year totals, so
    the on-screen grid and the Excel export report identical figures.
    """
    months = nav['months']
    staff = list(_staff_qs(school_id, active_only=True))

    first_ad, last_ad = months[0]['start_ad'], months[-1]['end_ad']
    # Map each AD date in the BS-year span to its BS month number (O(1) lookups).
    month_of = {}
    cur = first_ad
    while cur <= last_ad:
        month_of[cur] = nepali_datetime.date.from_datetime_date(cur).month
        cur += datetime.timedelta(days=1)

    agg = {}
    for staff_id, d, status in (StaffAttendance.objects
                                .filter(school_id=school_id,
                                        date__gte=first_ad, date__lte=last_ad)
                                .values_list('staff_id', 'date', 'status')):
        m = month_of.get(d)
        if m is None:
            continue
        agg.setdefault(staff_id, {}).setdefault(m, {})
        agg[staff_id][m][status] = agg[staff_id][m].get(status, 0) + 1

    rows = []
    for s in staff:
        by_month = agg.get(s.id, {})
        cells, year_totals = [], {st: 0 for st in ATT_STATUS_ORDER}
        for m in range(1, 13):
            counts = by_month.get(m, {})
            present = counts.get(StaffAttendance.PRESENT, 0)
            marked = sum(counts.values())
            for st in ATT_STATUS_ORDER:
                year_totals[st] += counts.get(st, 0)
            cells.append({
                'present': present, 'marked': marked,
                'cls': _rate_class(present, marked),
                'title': (f'{months[m - 1]["label_full"]}: Present {present} / {marked} marked'
                          if marked else f'{months[m - 1]["label_full"]}: no records'),
            })
        marked_total = sum(year_totals.values())
        rows.append({
            'staff': s, 'cells': cells, **year_totals, 'marked': marked_total,
            'rate': (round(year_totals[StaffAttendance.PRESENT] * 100 / marked_total)
                     if marked_total else None),
        })
    return rows


def _clean_salutation(raw):
    """Return a valid Staff salutation key, else ''."""
    raw = (raw or '').strip()
    return raw if raw in dict(Staff.SALUTATION_CHOICES) else ''


def _clean_gender(raw):
    """Return a valid Staff gender key, else ''."""
    raw = (raw or '').strip()
    return raw if raw in dict(Staff.GENDER_CHOICES) else ''


def _resolve_gender(raw, salutation):
    """Explicit gender wins; otherwise derive it from the salutation."""
    return _clean_gender(raw) or Staff.gender_from_salutation(salutation)


def _resolve_custom_role(request, school_id):
    """Return a school-scoped StaffRole from POST, else None."""
    role_id = _parse_int(request.POST.get('custom_role'), 0)
    if not role_id:
        return None
    return StaffRole.objects.filter(pk=role_id, school_id=school_id).first()


def _safe_next(request, default_name, **kwargs):
    """Return a same-site 'next' path from POST, else the default URL."""
    raw = request.POST.get('next') or ''
    if raw.startswith('/') and not raw.startswith('//'):
        return raw
    return reverse(default_name, kwargs=kwargs)


def _linkable_users(school_id, exclude_staff=None):
    """School users (login accounts) not yet linked to a Staff record."""
    linked = Staff.objects.filter(school_id=school_id, user__isnull=False)
    if exclude_staff is not None:
        linked = linked.exclude(pk=exclude_staff.pk)
    linked_ids = linked.values_list('user_id', flat=True)
    seen, users = set(), []
    for bu in (BranchUser.objects.filter(school_id=school_id, status=True)
               .select_related('user').order_by('user__first_name', 'user__username')):
        if bu.user_id and bu.user_id not in seen and bu.user_id not in set(linked_ids):
            seen.add(bu.user_id)
            users.append(bu.user)
    return users


# ── Views ─────────────────────────────────────────────────────────────────────

@login_required
def hrms_dashboard(request):
    """Today's staff attendance snapshot with the list of absent staff."""
    school_id = _user_school_id(request.user)
    if school_id is None:
        return HttpResponse('No school linked to your account. <a href="/">Home</a>')

    school = SchoolBranch.objects.filter(pk=school_id).first()

    selected_ad = _resolve_ad_date(request)
    staff = list(_staff_qs(school_id, active_only=True))
    records = {
        r.staff_id: r
        for r in StaffAttendance.objects.filter(school_id=school_id, date=selected_ad)
    }

    counts = {'present': 0, 'absent': 0, 'leave': 0, 'half_day': 0, 'unmarked': 0}
    absent_staff = []
    for s in staff:
        rec = records.get(s.id)
        if rec is None:
            counts['unmarked'] += 1
            continue
        counts[rec.status] = counts.get(rec.status, 0) + 1
        if rec.is_unavailable:
            absent_staff.append({'staff': s, 'record': rec})

    # Current-month aggregate for the dashboard tiles.
    real_today = timezone.now().date()
    month_first = real_today.replace(day=1)
    month_counts = {s: 0 for s in ATT_STATUS_ORDER}
    for status in (StaffAttendance.objects
                   .filter(school_id=school_id, date__gte=month_first, date__lte=real_today)
                   .values_list('status', flat=True)):
        if status in month_counts:
            month_counts[status] += 1
    month_marked = sum(month_counts.values())
    month_stats = {
        **month_counts,
        'marked': month_marked,
        'rate': round(month_counts[StaffAttendance.PRESENT] * 100 / month_marked)
        if month_marked else None,
    }

    # Overtime — all worked time on a holiday, or time beyond the expected shift.
    today_ot = StaffAttendance.objects.filter(
        school_id=school_id, date=selected_ad, is_overtime=True)
    month_ot = StaffAttendance.objects.filter(
        school_id=school_id, date__gte=month_first, date__lte=real_today, is_overtime=True)
    overtime = {
        'today_staff': today_ot.count(),
        'today_display': StaffAttendance._hm(
            today_ot.aggregate(m=Sum('overtime_minutes'))['m'] or 0),
        'month_days': month_ot.count(),
        'month_display': StaffAttendance._hm(
            month_ot.aggregate(m=Sum('overtime_minutes'))['m'] or 0),
    }

    context = {
        'school': school,
        'school_id': school_id,
        'staff_total': len(staff),
        'counts': counts,
        'absent_staff': absent_staff,
        'absent_count': len(absent_staff),
        'month_stats': month_stats,
        'overtime': overtime,
        'month_label_ad': month_first.strftime('%B %Y'),
        'month_bs_label': nepali_datetime.date.from_datetime_date(
            real_today).strftime('%B %Y'),
    }
    context.update(_day_nav(selected_ad))
    return render(request, 'hrms/dashboard.html', context)


@login_required
def attendance_monthly(request):
    """Monthly staff attendance grid — staff rows × days of the month."""
    school_id = _user_school_id(request.user)
    if school_id is None:
        return HttpResponse('No school linked to your account. <a href="/">Home</a>')

    bs_year, bs_month = _resolve_bs_month(request)
    nav = _bs_month_nav(bs_year, bs_month)
    days, rows = _build_month_matrix(school_id, nav)

    context = {
        'school_id': school_id,
        'days': days,
        'rows': rows,
        'staff_total': len(rows),
        'status_order': ATT_STATUS_ORDER,
    }
    context.update(nav)
    return render(request, 'hrms/attendance_monthly.html', context)


@login_required
def attendance_yearly(request):
    """Yearly staff attendance summary — staff rows × 12 BS months."""
    school_id = _user_school_id(request.user)
    if school_id is None:
        return HttpResponse('No school linked to your account. <a href="/">Home</a>')

    bs_year = _resolve_bs_year(request)
    nav = _bs_year_nav(bs_year)
    rows = _build_year_matrix(school_id, nav)

    context = {
        'school_id': school_id,
        'months': nav['months'],
        'rows': rows,
        'staff_total': len(rows),
        'status_order': ATT_STATUS_ORDER,
    }
    context.update(nav)
    return render(request, 'hrms/attendance_yearly.html', context)


# ── Excel exports ─────────────────────────────────────────────────────────────

XLSX_CONTENT_TYPE = ('application/vnd.openxmlformats-officedocument'
                     '.spreadsheetml.sheet')


def _xlsx_style():
    """Shared fonts / fills / border for the HRMS attendance Excel exports."""
    return {
        'title': Font(name='Segoe UI', size=14, bold=True, color='008877'),
        'meta': Font(name='Segoe UI', size=10, bold=True),
        'header': Font(name='Segoe UI', size=10, bold=True, color='FFFFFF'),
        'header_fill': PatternFill(start_color='008877', end_color='008877',
                                   fill_type='solid'),
        'border': Border(left=Side(style='thin', color='D0D0D0'),
                         right=Side(style='thin', color='D0D0D0'),
                         top=Side(style='thin', color='D0D0D0'),
                         bottom=Side(style='thin', color='D0D0D0')),
        'center': Alignment(horizontal='center', vertical='center'),
    }


def _school_name(school_id):
    school = SchoolBranch.objects.filter(pk=school_id).first()
    return school.name if school else 'SIMS School'


def _xlsx_sheet(title, school_id, subtitle):
    """Create a workbook + active sheet with the standard title/meta block."""
    st = _xlsx_style()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title[:31]
    ws.cell(row=1, column=1, value=_school_name(school_id)).font = st['title']
    ws.cell(row=2, column=1, value=subtitle).font = st['meta']
    return wb, ws, st


def _xlsx_header(ws, st, row, values):
    """Write a styled (filled, centered) header row."""
    for col, text in enumerate(values, 1):
        cell = ws.cell(row=row, column=col, value=text)
        cell.font, cell.fill = st['header'], st['header_fill']
        cell.alignment = st['center']


def _xlsx_body(ws, st, start_row, rows, center=None):
    """Write bordered body rows; ``center(col)`` decides which cells to center."""
    center = center or (lambda col: False)
    for i, values in enumerate(rows):
        row = start_row + i
        for col, value in enumerate(values, 1):
            cell = ws.cell(row=row, column=col, value=value)
            cell.border = st['border']
            if center(col):
                cell.alignment = st['center']


def _xlsx_widths(ws, widths):
    """Set column widths from a ``{1-based index: width}`` mapping."""
    for idx, width in widths.items():
        ws.column_dimensions[get_column_letter(idx)].width = width


def _xlsx_response(wb, filename):
    """Return a downloadable response for a saved workbook."""
    response = HttpResponse(content_type=XLSX_CONTENT_TYPE)
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    wb.save(response)
    return response


@login_required
def export_daily_excel(request):
    """Excel export of the daily staff-attendance snapshot (?date=YYYY-MM-DD)."""
    school_id = _user_school_id(request.user)
    if school_id is None:
        return HttpResponse('No school linked to your account. <a href="/">Home</a>')

    selected_ad = _resolve_ad_date(request)
    bs = nepali_datetime.date.from_datetime_date(selected_ad)
    bs_label = f'{bs.year:04d}-{bs.month:02d}-{bs.day:02d}'

    staff = list(_staff_qs(school_id, active_only=True))
    records = {r.staff_id: r for r in StaffAttendance.objects.filter(
        school_id=school_id, date=selected_ad)}

    headers = ['S.N.', 'Staff', 'Role', 'Status', 'First In', 'Last Out',
               'Worked', 'Overtime', 'Source', 'Remarks']
    body = []
    for i, s in enumerate(staff, 1):
        rec = records.get(s.id)
        body.append([
            i, s.display_name,
            s.custom_role.name if s.custom_role else s.get_role_display(),
            ATT_META.get(rec.status, {}).get('label', '') if rec else 'Unmarked',
            rec.first_in.strftime('%H:%M') if rec and rec.first_in else '',
            rec.last_out.strftime('%H:%M') if rec and rec.last_out else '',
            rec.worked_display if rec else '',
            rec.overtime_display if rec and rec.is_overtime else '',
            rec.get_source_display() if rec else '',
            rec.remarks if rec else '',
        ])

    wb, ws, st = _xlsx_sheet(
        f'Daily {bs_label}', school_id,
        f'DAILY STAFF ATTENDANCE - BS {bs_label} ({selected_ad.isoformat()})')
    _xlsx_header(ws, st, 4, headers)
    _xlsx_body(ws, st, 5, body, center=lambda c: c in (1, 3, 4, 5, 6, 9))
    _xlsx_widths(ws, {i: w for i, w in enumerate(
        [6, 26, 16, 12, 10, 10, 10, 10, 10, 30], 1)})

    return _xlsx_response(wb, f'HRMS_Daily_Attendance_{bs_label}.xlsx')


@login_required
def export_monthly_excel(request):
    """Excel export of the monthly matrix for a BS month (?month=BSYYYY-BSMM)."""
    school_id = _user_school_id(request.user)
    if school_id is None:
        return HttpResponse('No school linked to your account. <a href="/">Home</a>')

    bs_year, bs_month = _resolve_bs_month(request)
    nav = _bs_month_nav(bs_year, bs_month)
    days, rows = _build_month_matrix(school_id, nav)

    header1 = ['S.N.', 'Staff'] + [d['day'] for d in days] + ['P', 'A', 'L', 'H', 'OT']
    header2 = ['', ''] + [d['weekday'] for d in days] + [''] * 5
    body = [
        [i, r['staff'].display_name]
        + [c['letter'] for c in r['cells']]
        + [r['present'], r['absent'], r['leave'], r['half_day'],
           r['ot_display'] if r['ot_days'] else '']
        for i, r in enumerate(rows, 1)
    ]

    wb, ws, st = _xlsx_sheet(
        nav['bs_month_label'], school_id,
        f'MONTHLY STAFF ATTENDANCE - BS {nav["bs_month_label"]} '
        f'({nav["ad_range_label"]})')
    _xlsx_header(ws, st, 4, header1)
    _xlsx_header(ws, st, 5, header2)
    _xlsx_body(ws, st, 6, body, center=lambda c: c >= 3)

    widths = {1: 6, 2: 26}
    widths.update({3 + i: 4 for i in range(len(days))})
    widths.update({3 + len(days) + i: 6 for i in range(5)})
    _xlsx_widths(ws, widths)

    return _xlsx_response(wb, f'HRMS_Monthly_Attendance_{bs_year}-{bs_month:02d}.xlsx')


@login_required
def export_yearly_excel(request):
    """Excel export of the yearly matrix for a BS year (?year=BS)."""
    school_id = _user_school_id(request.user)
    if school_id is None:
        return HttpResponse('No school linked to your account. <a href="/">Home</a>')

    bs_year = _resolve_bs_year(request)
    nav = _bs_year_nav(bs_year)
    rows = _build_year_matrix(school_id, nav)

    headers = (['S.N.', 'Staff'] + [m['label'] for m in nav['months']]
               + ['P', 'A', 'L', 'H', 'Rate'])
    body = [
        [i, r['staff'].display_name]
        + [c['present'] if c['marked'] else '' for c in r['cells']]
        + [r['present'], r['absent'], r['leave'], r['half_day'],
           f'{r["rate"]}%' if r['rate'] is not None else '']
        for i, r in enumerate(rows, 1)
    ]

    wb, ws, st = _xlsx_sheet(
        f'Yearly {bs_year}', school_id,
        f'YEARLY STAFF ATTENDANCE - BS {bs_year} (AD {nav["ad_year_label"]})')
    _xlsx_header(ws, st, 4, headers)
    _xlsx_body(ws, st, 5, body, center=lambda c: c >= 3)

    widths = {1: 6, 2: 26}
    widths.update({3 + i: 7 for i in range(12)})
    widths.update({15 + i: 7 for i in range(5)})
    _xlsx_widths(ws, widths)

    return _xlsx_response(wb, f'HRMS_Yearly_Attendance_{bs_year}.xlsx')


@login_required
def staff_attendance(request):
    """Bulk-mark staff attendance for a day (school admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    session = EduSession.objects.filter(status=True).order_by('-year').first()
    valid_statuses = {key for key, _ in StaffAttendance.STATUS_CHOICES}

    # Date may arrive via POST (form submit) or GET (navigation).
    if request.method == 'POST':
        selected_ad = _parse_ad_date(request.POST.get('date')) or timezone.now().date()
    else:
        selected_ad = _resolve_ad_date(request)

    staff = list(_staff_qs(school_id, active_only=True))

    if request.method == 'POST':
        saved = 0
        for s in staff:
            status = request.POST.get(f'att_{s.id}')
            if status in valid_statuses:
                StaffAttendance.objects.update_or_create(
                    school_id=school_id, staff_id=s.id, date=selected_ad,
                    defaults={
                        'status': status,
                        'session': session,
                        'recorded_by': request.user,
                        'remarks': (request.POST.get(f'rem_{s.id}') or '').strip(),
                        'source': 'manual',
                    },
                )
                saved += 1
        messages.success(request, f'Saved attendance for {saved} staff member(s).')
        url = reverse('hrms:attendance') + '?date=' + selected_ad.isoformat()
        return redirect(url)

    records = {
        r.staff_id: r
        for r in StaffAttendance.objects.filter(school_id=school_id, date=selected_ad)
    }
    rows = [
        {
            'staff': s,
            'status': records[s.id].status if s.id in records else '',
            'remarks': records[s.id].remarks if s.id in records else '',
        }
        for s in staff
    ]

    context = {
        'school_id': school_id,
        'rows': rows,
        'status_choices': StaffAttendance.STATUS_CHOICES,
        'staff_total': len(staff),
    }
    context.update(_day_nav(selected_ad))
    return render(request, 'hrms/attendance.html', context)


@login_required
def staff_list(request):
    """Directory of all staff (teaching + non-teaching)."""
    school_id = _user_school_id(request.user)
    if school_id is None:
        return HttpResponse('No school linked to your account. <a href="/">Home</a>')

    qs = _staff_qs(school_id)
    role = request.GET.get('role') or ''
    custom_role = _parse_int(request.GET.get('custom_role'), 0)
    group_id = _parse_int(request.GET.get('group'), 0)
    q = (request.GET.get('q') or '').strip()

    if role in dict(Staff.ROLE_CHOICES):
        qs = qs.filter(role=role)
    if custom_role:
        qs = qs.filter(custom_role_id=custom_role)
    if group_id:
        qs = qs.filter(group_memberships__group_id=group_id).distinct()
    if q:
        qs = qs.filter(Q(full_name__icontains=q) | Q(phone__icontains=q) |
                       Q(email__icontains=q) | Q(staff_code__icontains=q))

    # Role distribution (over all active staff, not the filtered set).
    all_staff = list(_staff_qs(school_id, active_only=True))
    role_counts = {key: 0 for key, _ in Staff.ROLE_CHOICES}
    for s in all_staff:
        role_counts[s.role] = role_counts.get(s.role, 0) + 1
    role_summary = [
        {'key': key, 'label': label, 'count': role_counts.get(key, 0), 'active': role == key}
        for key, label in Staff.ROLE_CHOICES
        if role_counts.get(key, 0) or role == key
    ]

    custom_role_counts = {}
    for s in all_staff:
        if s.custom_role_id:
            custom_role_counts[s.custom_role_id] = custom_role_counts.get(s.custom_role_id, 0) + 1
    custom_roles = [
        {'id': r.id, 'name': r.name, 'count': custom_role_counts.get(r.id, 0),
         'active': custom_role == r.id}
        for r in StaffRole.objects.filter(school_id=school_id, active=True)
        if custom_role_counts.get(r.id, 0) or custom_role == r.id
    ]

    group_tiles = []
    for g in StaffGroup.objects.filter(school_id=school_id, active=True):
        group_tiles.append({
            'id': g.id, 'name': g.name, 'color': g.color,
            'member_count': g.member_count, 'active': group_id == g.id,
        })

    context = {
        'school_id': school_id,
        'staff': qs,
        'staff_total': len(all_staff),
        'role_summary': role_summary,
        'custom_roles': custom_roles,
        'group_tiles': group_tiles,
        'selected_role': role,
        'selected_custom_role': custom_role,
        'selected_group': group_id,
        'q': q,
        'is_admin': _require_school_admin(request) is not None,
    }
    return render(request, 'hrms/staff_list.html', context)


@login_required
def staff_add(request):
    """Create a staff record (school admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    if request.method == 'POST':
        full_name = (request.POST.get('full_name') or '').strip()
        role = request.POST.get('role') or Staff.ROLE_TEACHER
        salutation = _clean_salutation(request.POST.get('salutation'))
        user_id = request.POST.get('user') or None
        joined_raw = (request.POST.get('joined_on') or '').strip()
        left_raw = (request.POST.get('left_on') or '').strip()
        dob_raw = (request.POST.get('dob') or '').strip()
        joined_on = _parse_bs_date(joined_raw)
        left_on = _parse_bs_date(left_raw)
        dob = _parse_bs_date(dob_raw)

        if not full_name:
            messages.error(request, 'Full name is required.')
        elif role not in dict(Staff.ROLE_CHOICES):
            messages.error(request, 'Choose a valid role.')
        elif joined_raw and joined_on is None:
            messages.error(request, 'Enter a valid joined date in BS.')
        elif left_raw and left_on is None:
            messages.error(request, 'Enter a valid leaving date in BS.')
        elif dob_raw and dob is None:
            messages.error(request, 'Enter a valid date of birth in BS.')
        else:
            if user_id and Staff.objects.filter(school_id=school_id, user_id=user_id).exists():
                messages.error(request, 'That login account is already linked to a staff member.')
            else:
                staff = Staff.objects.create(
                    school_id=school_id,
                    user_id=user_id or None,
                    role=role,
                    salutation=salutation,
                    gender=_resolve_gender(request.POST.get('gender'), salutation),
                    custom_role=_resolve_custom_role(request, school_id),
                    full_name=full_name,
                    staff_code=(request.POST.get('staff_code') or '').strip(),
                    email=(request.POST.get('email') or '').strip(),
                    phone=(request.POST.get('phone') or '').strip(),
                    address=(request.POST.get('address') or '').strip(),
                    dob=dob,
                    joined_on=joined_on,
                    left_on=left_on,
                    emergency_contact_name=(request.POST.get('emergency_contact_name') or '').strip(),
                    emergency_contact_phone=(request.POST.get('emergency_contact_phone') or '').strip(),
                    emergency_contact_email=(request.POST.get('emergency_contact_email') or '').strip(),
                    other_info=(request.POST.get('other_info') or '').strip(),
                    status=left_on is None or left_on > timezone.localdate(),
                    created_by=request.user,
                )
                if role == Staff.ROLE_TEACHER and staff.user_id:
                    school = get_object_or_404(SchoolBranch, pk=school_id)
                    services.ensure_teacher_registry(school, staff.user, request.user)
                messages.success(request, f'Staff "{full_name}" added.')
                return redirect('hrms:staff_list')

    context = {
        'school_id': school_id,
        'role_choices': Staff.ROLE_CHOICES,
        'salutation_choices': Staff.SALUTATION_CHOICES,
        'gender_choices': Staff.GENDER_CHOICES,
        'custom_role_choices': StaffRole.objects.filter(school_id=school_id, active=True),
        'linkable_users': _linkable_users(school_id),
        'form': request.POST if request.method == 'POST' else {},
        'mode': 'add',
    }
    return render(request, 'hrms/staff_form.html', context)


@login_required
def staff_edit(request, staff_id):
    """Edit a staff record (school admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    staff = get_object_or_404(Staff, pk=staff_id, school_id=school_id)

    if request.method == 'POST':
        full_name = (request.POST.get('full_name') or '').strip()
        role = request.POST.get('role') or staff.role
        user_id = request.POST.get('user') or None
        joined_raw = (request.POST.get('joined_on') or '').strip()
        left_raw = (request.POST.get('left_on') or '').strip()
        dob_raw = (request.POST.get('dob') or '').strip()
        joined_on = _parse_bs_date(joined_raw)
        left_on = _parse_bs_date(left_raw)
        dob = _parse_bs_date(dob_raw)

        if not full_name:
            messages.error(request, 'Full name is required.')
        elif role not in dict(Staff.ROLE_CHOICES):
            messages.error(request, 'Choose a valid role.')
        elif joined_raw and joined_on is None:
            messages.error(request, 'Enter a valid joined date in BS.')
        elif left_raw and left_on is None:
            messages.error(request, 'Enter a valid leaving date in BS.')
        elif dob_raw and dob is None:
            messages.error(request, 'Enter a valid date of birth in BS.')
        elif (user_id and Staff.objects.filter(school_id=school_id, user_id=user_id)
              .exclude(pk=staff.pk).exists()):
            messages.error(request, 'That login account is already linked to a staff member.')
        else:
            staff.user_id = user_id or None
            staff.role = role
            staff.salutation = _clean_salutation(request.POST.get('salutation'))
            staff.gender = _resolve_gender(request.POST.get('gender'), staff.salutation)
            staff.custom_role = _resolve_custom_role(request, school_id)
            staff.full_name = full_name
            staff.staff_code = (request.POST.get('staff_code') or '').strip()
            staff.email = (request.POST.get('email') or '').strip()
            staff.phone = (request.POST.get('phone') or '').strip()
            staff.address = (request.POST.get('address') or '').strip()
            staff.dob = dob
            staff.joined_on = joined_on
            staff.left_on = left_on
            staff.emergency_contact_name = (request.POST.get('emergency_contact_name') or '').strip()
            staff.emergency_contact_phone = (request.POST.get('emergency_contact_phone') or '').strip()
            staff.emergency_contact_email = (request.POST.get('emergency_contact_email') or '').strip()
            staff.other_info = (request.POST.get('other_info') or '').strip()
            staff.status = (
                (request.POST.get('status') == 'on' or request.POST.get('status') == 'true')
                and (left_on is None or left_on > timezone.localdate())
            )
            staff.save()
            if role == Staff.ROLE_TEACHER and staff.user_id:
                school = get_object_or_404(SchoolBranch, pk=school_id)
                services.ensure_teacher_registry(school, staff.user, request.user)
            messages.success(request, 'Staff details updated.')
            return redirect('hrms:staff_detail', staff_id=staff.pk)

    context = {
        'school_id': school_id,
        'role_choices': Staff.ROLE_CHOICES,
        'salutation_choices': Staff.SALUTATION_CHOICES,
        'gender_choices': Staff.GENDER_CHOICES,
        'custom_role_choices': StaffRole.objects.filter(school_id=school_id, active=True),
        'linkable_users': _linkable_users(school_id, exclude_staff=staff),
        'staff': staff,
        'documents': staff.documents.all(),
        'doc_type_choices': StaffDocument.DOC_TYPE_CHOICES,
        'form': request.POST if request.method == 'POST' else {},
        'mode': 'edit',
    }
    return render(request, 'hrms/staff_form.html', context)


@login_required
def staff_detail(request, staff_id):
    """Staff profile with contact, emergency info, and documents."""
    school_id = _user_school_id(request.user)
    if school_id is None:
        return HttpResponse('No school linked to your account. <a href="/">Home</a>')

    staff = get_object_or_404(Staff, pk=staff_id, school_id=school_id)

    # Per-staff attendance calendar for the selected BS month (default: current).
    bs_year, bs_month = _resolve_bs_month(request)
    nav = _bs_month_nav(bs_year, bs_month)
    first_ad, last_ad, ndays = nav['first_ad'], nav['last_ad'], nav['total_days']
    att_records = {}
    for r in StaffAttendance.objects.filter(
            school_id=school_id, staff=staff, date__gte=first_ad, date__lte=last_ad):
        att_records[(r.date - first_ad).days + 1] = r
    cal_totals = {st: 0 for st in ATT_STATUS_ORDER}
    ot_days, ot_minutes = 0, 0
    for rec in att_records.values():
        if rec.status in cal_totals:
            cal_totals[rec.status] += 1
        if rec.is_overtime:
            ot_days += 1
            ot_minutes += rec.overtime_minutes

    context = {
        'school_id': school_id,
        'staff': staff,
        'documents': staff.documents.all(),
        'doc_type_choices': StaffDocument.DOC_TYPE_CHOICES,
        'memberships': staff.group_memberships.select_related('group'),
        'is_admin': _require_school_admin(request) is not None,
        'cal_weeks': _build_calendar(first_ad, ndays, att_records),
        'cal_totals': cal_totals,
        'ot_days': ot_days,
        'ot_display': StaffAttendance._hm(ot_minutes),
        'status_order': ATT_STATUS_ORDER,
    }
    context.update(nav)
    return render(request, 'hrms/staff_detail.html', context)


@login_required
def staff_document_add(request, staff_id):
    """Upload a document for a staff member (school admins only)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    staff = get_object_or_404(Staff, pk=staff_id, school_id=school_id)
    doc_type = request.POST.get('doc_type') or StaffDocument.DOC_OTHER
    if doc_type not in dict(StaffDocument.DOC_TYPE_CHOICES):
        doc_type = StaffDocument.DOC_OTHER

    StaffDocument.objects.create(
        staff=staff,
        doc_type=doc_type,
        title=(request.POST.get('title') or '').strip(),
        number=(request.POST.get('number') or '').strip(),
        issued_date=_parse_ad_date(request.POST.get('issued_date')),
        file=request.FILES.get('file') or '',
        notes=(request.POST.get('notes') or '').strip(),
        uploaded_by=request.user,
    )
    messages.success(request, 'Document uploaded.')
    return redirect(_safe_next(request, 'hrms:staff_detail', staff_id=staff.pk))


@login_required
def staff_document_delete(request, staff_id, doc_id):
    """Delete a staff document (school admins only)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    staff = get_object_or_404(Staff, pk=staff_id, school_id=school_id)
    doc = get_object_or_404(StaffDocument, pk=doc_id, staff=staff)
    if doc.file:
        doc.file.delete(save=False)
    doc.delete()
    messages.success(request, 'Document removed.')
    return redirect(_safe_next(request, 'hrms:staff_detail', staff_id=staff.pk))


# ── Custom roles ──────────────────────────────────────────────────────────────

@login_required
def staff_roles(request):
    """Manage the school's custom staff roles (admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        if not name:
            messages.error(request, 'Role name is required.')
        elif StaffRole.objects.filter(school_id=school_id, name__iexact=name).exists():
            messages.error(request, f'Role "{name}" already exists.')
        else:
            StaffRole.objects.create(
                school_id=school_id, name=name,
                sort_order=_parse_int(request.POST.get('sort_order'), 0),
            )
            messages.success(request, f'Role "{name}" added.')
        return redirect('hrms:staff_roles')

    roles = list(StaffRole.objects.filter(school_id=school_id))
    context = {
        'school_id': school_id,
        'roles': [{'role': r, 'staff_count': r.staff.count()} for r in roles],
    }
    return render(request, 'hrms/staff_roles.html', context)


@login_required
def staff_role_edit(request, role_id):
    """Rename / reorder / toggle a custom role (admins only)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    role = get_object_or_404(StaffRole, pk=role_id, school_id=school_id)
    name = (request.POST.get('name') or '').strip()
    if not name:
        messages.error(request, 'Role name is required.')
    elif (StaffRole.objects.filter(school_id=school_id, name__iexact=name)
          .exclude(pk=role.pk).exists()):
        messages.error(request, f'Role "{name}" already exists.')
    else:
        role.name = name
        role.sort_order = _parse_int(request.POST.get('sort_order'), role.sort_order)
        role.active = request.POST.get('active') == 'on'
        role.save()
        messages.success(request, 'Role updated.')
    return redirect('hrms:staff_roles')


@login_required
def staff_role_delete(request, role_id):
    """Delete a custom role; linked staff simply lose the designation."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    role = get_object_or_404(StaffRole, pk=role_id, school_id=school_id)
    name = role.name
    role.delete()
    messages.success(request, f'Role "{name}" removed.')
    return redirect('hrms:staff_roles')


# ── Staff groups ──────────────────────────────────────────────────────────────

@login_required
def staff_groups(request):
    """List and create free-form staff groups (admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        if not name:
            messages.error(request, 'Group name is required.')
        elif StaffGroup.objects.filter(school_id=school_id, name__iexact=name).exists():
            messages.error(request, f'Group "{name}" already exists.')
        else:
            group = StaffGroup.objects.create(
                school_id=school_id, name=name,
                description=(request.POST.get('description') or '').strip(),
                color=_clean_color(request.POST.get('color')),
                work_start=_parse_time(request.POST.get('work_start')),
                work_end=_parse_time(request.POST.get('work_end')),
                created_by=request.user,
            )
            messages.success(request, f'Group "{name}" created.')
            return redirect('hrms:staff_group_detail', group_id=group.pk)
        return redirect('hrms:staff_groups')

    groups = StaffGroup.objects.filter(school_id=school_id).prefetch_related('memberships')
    context = {
        'school_id': school_id,
        'groups': [
            {'group': g, 'member_count': g.member_count, 'manager_count': g.manager_count}
            for g in groups
        ],
        'color_choices': sorted(TABLER_COLORS),
        'group_total': groups.count(),
    }
    return render(request, 'hrms/staff_groups.html', context)


@login_required
def staff_group_detail(request, group_id):
    """A group's members, managers, and edit controls (admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    group = get_object_or_404(StaffGroup, pk=group_id, school_id=school_id)

    if request.method == 'POST':
        action = request.POST.get('action') or ''

        if action == 'add_member':
            staff = Staff.objects.filter(
                pk=_parse_int(request.POST.get('staff_id'), 0), school_id=school_id,
            ).first()
            if staff is None:
                messages.error(request, 'Select a valid staff member.')
            else:
                _, created = StaffGroupMembership.objects.get_or_create(
                    group=group, staff=staff, defaults={'added_by': request.user},
                )
                if created:
                    messages.success(request, f'{staff.full_name} added to {group.name}.')
                else:
                    messages.info(request, f'{staff.full_name} is already in {group.name}.')

        elif action == 'remove_member':
            StaffGroupMembership.objects.filter(
                group=group, pk=_parse_int(request.POST.get('membership_id'), 0),
            ).delete()
            messages.success(request, 'Member removed.')

        elif action == 'toggle_manager':
            m = StaffGroupMembership.objects.filter(
                group=group, pk=_parse_int(request.POST.get('membership_id'), 0),
            ).select_related('staff').first()
            if m:
                m.is_manager = not m.is_manager
                m.save(update_fields=['is_manager'])
                label = 'a manager' if m.is_manager else 'a member'
                messages.success(request, f'{m.staff.full_name} is now {label}.')

        elif action == 'update_group':
            name = (request.POST.get('name') or '').strip()
            if not name:
                messages.error(request, 'Group name is required.')
            elif (StaffGroup.objects.filter(school_id=school_id, name__iexact=name)
                  .exclude(pk=group.pk).exists()):
                messages.error(request, f'Group "{name}" already exists.')
            else:
                group.name = name
                group.description = (request.POST.get('description') or '').strip()
                group.color = _clean_color(request.POST.get('color'))
                group.work_start = _parse_time(request.POST.get('work_start'))
                group.work_end = _parse_time(request.POST.get('work_end'))
                group.active = request.POST.get('active') == 'on'
                group.save()
                messages.success(request, 'Group updated.')

        return redirect('hrms:staff_group_detail', group_id=group.pk)

    memberships = list(group.memberships.select_related('staff', 'staff__custom_role'))
    member_ids = {m.staff_id for m in memberships}
    available_staff = (Staff.objects.filter(school_id=school_id, status=True)
                       .exclude(pk__in=member_ids).select_related('custom_role')
                       .order_by('role', 'full_name'))

    context = {
        'school_id': school_id,
        'group': group,
        'memberships': memberships,
        'manager_count': sum(1 for m in memberships if m.is_manager),
        'available_staff': available_staff,
        'color_choices': sorted(TABLER_COLORS),
    }
    return render(request, 'hrms/staff_group_detail.html', context)


@login_required
def staff_group_delete(request, group_id):
    """Delete a staff group and all its memberships (admins only)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    group = get_object_or_404(StaffGroup, pk=group_id, school_id=school_id)
    name = group.name
    group.delete()
    messages.success(request, f'Group "{name}" deleted.')
    return redirect('hrms:staff_groups')


# ── Biometric devices ─────────────────────────────────────────────────────────

def _device_form_fields(request):
    """Read the shared device form fields from POST."""
    return {
        'serial_number': (request.POST.get('serial_number') or '').strip(),
        'name': (request.POST.get('name') or '').strip(),
        'location': (request.POST.get('location') or '').strip(),
        'model_name': (request.POST.get('model_name') or '').strip(),
        'active': request.POST.get('active', 'on') == 'on',
    }


@login_required
def devices(request):
    """List the school's biometric devices (admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    device_list = list(
        BiometricDevice.objects
        .filter(school_id=school_id)
        .annotate(punch_count=Count('punches'))
    )
    context = {
        'school_id': school_id,
        'devices': device_list,
        'device_total': len(device_list),
    }
    return render(request, 'hrms/devices.html', context)


@login_required
def device_add(request):
    """Register a new biometric device (admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    if request.method == 'POST':
        fields = _device_form_fields(request)
        if not fields['serial_number'] or not fields['name']:
            messages.error(request, 'Serial number and name are required.')
        elif BiometricDevice.objects.filter(serial_number=fields['serial_number']).exists():
            messages.error(request, f'A device with SN "{fields["serial_number"]}" already exists.')
        else:
            BiometricDevice.objects.create(school_id=school_id, **fields)
            messages.success(request, f'Device "{fields["name"]}" registered.')
            return redirect('hrms:devices')

    return render(request, 'hrms/device_form.html', {'school_id': school_id, 'device': None})


@login_required
def device_edit(request, device_id):
    """Edit an existing biometric device (admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    device = get_object_or_404(BiometricDevice, pk=device_id, school_id=school_id)

    if request.method == 'POST':
        fields = _device_form_fields(request)
        if not fields['serial_number'] or not fields['name']:
            messages.error(request, 'Serial number and name are required.')
        elif (BiometricDevice.objects.filter(serial_number=fields['serial_number'])
              .exclude(pk=device.pk).exists()):
            messages.error(request, f'A device with SN "{fields["serial_number"]}" already exists.')
        else:
            for key, value in fields.items():
                setattr(device, key, value)
            device.save()
            messages.success(request, 'Device updated.')
            return redirect('hrms:devices')

    return render(request, 'hrms/device_form.html', {'school_id': school_id, 'device': device})


@login_required
def device_delete(request, device_id):
    """Delete a biometric device (admins only)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    device = get_object_or_404(BiometricDevice, pk=device_id, school_id=school_id)
    name = device.name
    device.delete()
    messages.success(request, f'Device "{name}" deleted.')
    return redirect('hrms:devices')


# ── Punches ───────────────────────────────────────────────────────────────────

@login_required
def punches(request):
    """Browse raw device punches and resolve unmapped PINs (admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    selected_ad = _resolve_ad_date(request)
    device_id = _parse_int(request.GET.get('device'), 0)

    rows_qs = (
        StaffPunch.objects
        .filter(school_id=school_id, punch_date=selected_ad)
        .select_related('staff', 'device')
        .order_by('punch_time')
    )
    if device_id:
        rows_qs = rows_qs.filter(device_id=device_id)

    unmapped = list(
        StaffPunch.objects
        .filter(school_id=school_id, staff__isnull=True)
        .values('device_pin')
        .annotate(count=Count('id'))
        .order_by('-count', 'device_pin')
    )

    context = {
        'school_id': school_id,
        'punch_rows': list(rows_qs),
        'unmapped': unmapped,
        'staff': _staff_qs(school_id, active_only=True),
        'devices': BiometricDevice.objects.filter(school_id=school_id),
        'device_id': device_id,
    }
    context.update(_day_nav(selected_ad))
    return render(request, 'hrms/punches.html', context)


@login_required
def punch_map(request):
    """Map a device PIN to a staff member (admins only)."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    pin = (request.POST.get('pin') or '').strip()
    staff = Staff.objects.filter(
        pk=_parse_int(request.POST.get('staff_id'), 0), school_id=school_id,
    ).first()
    if not pin or staff is None:
        messages.error(request, 'Choose both a PIN and a staff member.')
    else:
        services.map_pin(school_id, pin, staff)
        messages.success(request, f'PIN {pin} mapped to {staff.full_name}.')

    next_url = request.POST.get('next') or reverse('hrms:punches')
    return redirect(next_url)


# ── Settings ──────────────────────────────────────────────────────────────────

@login_required
def hrms_settings(request):
    """School-wide HRMS settings (admins only)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    settings_obj = services.get_settings(school_id)

    if request.method == 'POST':
        settings_obj.work_start = _parse_time(request.POST.get('work_start'))
        settings_obj.work_end = _parse_time(request.POST.get('work_end'))
        settings_obj.auto_sync_device = request.POST.get('auto_sync_device') == 'on'
        settings_obj.save()
        messages.success(request, 'HRMS settings saved.')
        return redirect('hrms:settings')

    return render(request, 'hrms/settings.html', {
        'school_id': school_id,
        'settings': settings_obj,
    })
