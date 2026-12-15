"""patro.views — the school calendar (Nepali Patro).

The calendar is a server-rendered BS month grid. Events live in
``CalendarEvent`` (+ ``CalendarEventScope``); events flagged
``affects_attendance`` are the holidays the attendance module reads via
``patro.services``.
"""

from __future__ import annotations

import datetime as dt
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render

import nepali_datetime

from sms.models import BranchUser, EduSession, SchoolBranch, SchoolGrade, Section

from .models import (
    ALL_DAYS, CalendarEvent, CalendarEventAudience, CalendarEventScope,
)

# BS month names (1 = Baisakh).
NEPALI_MONTHS = [
    (1, "Baisakh", "वैशाख"),
    (2, "Jestha", "जेठ"),
    (3, "Asar", "असार"),
    (4, "Shrawan", "साउन"),
    (5, "Bhadra", "भदौ"),
    (6, "Ashwin", "असोज"),
    (7, "Kartik", "कात्तिक"),
    (8, "Mangsir", "मंसिर"),
    (9, "Poush", "पुस"),
    (10, "Magh", "माघ"),
    (11, "Falgun", "फागुन"),
    (12, "Chaitra", "चैत"),
]

# Sub-nav filters. ``type`` is the GET param; empty string means "everything".
# 'holiday' is special-cased to also cover 'festival'.
NAV_TYPES = [
    ('', 'Calendar', 'ti-calendar-event'),
    ('holiday', 'Holidays', 'ti-calendar-off'),
    ('exam', 'Exams', 'ti-clipboard-list'),
    ('meeting', 'Meetings', 'ti-users'),
    ('activity', 'Activities', 'ti-flag'),
]

EVENT_TYPE_KEYS = {value for value, _ in CalendarEvent.EVENT_TYPES}

# Contextual "add" button labels, keyed by the active sub-nav type.
ADD_LABELS = {
    '': 'Add Event / Holiday',
    'holiday': 'Add Holiday',
    'exam': 'Add Exam',
    'meeting': 'Add Meeting',
    'activity': 'Add Activity',
}

# Sunday-first weekday header (index == column).
WEEKDAY_HEADERS = [
    ("Sun", "आइत"),
    ("Mon", "सोम"),
    ("Tue", "मङ्गल"),
    ("Wed", "बुध"),
    ("Thu", "बिही"),
    ("Fri", "शुक्र"),
    ("Sat", "शनि"),
]


# ── small request helpers (kept local to avoid a circular import) ────────────

def _current_school(request):
    sso_business = request.session.get('sso_business', {})
    business_id = sso_business.get('id')
    if business_id:
        branch = SchoolBranch.objects.filter(shortcode=business_id).first()
        if branch:
            return branch
    branchuser = BranchUser.objects.filter(user=request.user).first()
    if branchuser:
        return branchuser.school
    return SchoolBranch.objects.first()


def _current_session(request):
    active_session_id = request.session.get('active_session_id')
    if active_session_id:
        sess = EduSession.objects.filter(id=active_session_id).first()
        if sess:
            return sess
    return EduSession.objects.filter(status=True).order_by('-year').first()


# ── date / calendar helpers ──────────────────────────────────────────────────

def _bs_today():
    return nepali_datetime.date.today()


def _bs_month_bounds(year_bs, month_bs):
    """Return (first_ad, num_days) for a BS month."""
    start = nepali_datetime.date(year_bs, month_bs, 1)
    if month_bs == 12:
        next_first = nepali_datetime.date(year_bs + 1, 1, 1)
    else:
        next_first = nepali_datetime.date(year_bs, month_bs + 1, 1)
    num_days = (next_first.to_datetime_date() - start.to_datetime_date()).days
    return start.to_datetime_date(), num_days


def _shift_month(year_bs, month_bs, delta):
    idx = (year_bs * 12 + (month_bs - 1)) + delta
    return idx // 12, idx % 12 + 1


def _parse_bs(value):
    """Parse a 'YYYY-MM-DD' BS string to (ad_date, bs_date) or (None, None)."""
    if not value:
        return None, None
    try:
        y, m, d = (int(p) for p in value.split('-'))
        bs = nepali_datetime.date(y, m, d)
        return bs.to_datetime_date(), bs
    except Exception:
        return None, None


def _parse_time(value):
    """Parse a 'HH:MM' string to a ``datetime.time`` or None."""
    value = (value or '').strip()
    if not value:
        return None
    try:
        return dt.time.fromisoformat(value)
    except ValueError:
        return None


def _event_applies_to_day(event, ad_date):
    return (
        event.date_from <= ad_date <= event.date_to
        and bool(event.days_of_week & (1 << ad_date.weekday()))
    )


def _safe_next(request, default='patro:calendar'):
    """Return a same-origin relative redirect target, else the default."""
    nxt = request.POST.get('next') or ''
    return nxt if nxt.startswith('/') else default


# ── views ─────────────────────────────────────────────────────────────────────

@login_required
def calendar(request):
    """Render the BS month grid with events, plus the month's event list."""
    school = _current_school(request)
    today_bs = _bs_today()
    if not school:
        messages.error(request, 'No school found for your account.')
        return render(request, 'patro/calendar.html', {'no_school': True})

    try:
        year_bs = int(request.GET.get('year') or today_bs.year)
        month_bs = int(request.GET.get('month') or today_bs.month)
    except (TypeError, ValueError):
        year_bs, month_bs = today_bs.year, today_bs.month
    if not (1 <= month_bs <= 12):
        month_bs = today_bs.month

    first_ad, num_days = _bs_month_bounds(year_bs, month_bs)
    last_ad = first_ad + timedelta(days=num_days - 1)

    # Sunday-first column index of the first day.
    leading = (first_ad.weekday() + 1) % 7
    total_cells = ((leading + num_days + 6) // 7) * 7

    # ── type filter (sub-nav) ────────────────────────────────────────────────
    type_param = (request.GET.get('type') or '').strip()
    events_qs = CalendarEvent.objects.filter(
        school=school, is_active=True, date_to__gte=first_ad, date_from__lte=last_ad
    )
    if type_param == 'holiday':
        events_qs = events_qs.filter(event_type__in=['holiday', 'festival'])
    elif type_param in EVENT_TYPE_KEYS:
        events_qs = events_qs.filter(event_type=type_param)
    else:
        type_param = ''

    events = list(
        events_qs
        .prefetch_related('scopes__grade', 'scopes__section', 'audiences')
        .order_by('date_from', 'title')
    )

    def events_on(ad_date):
        return [ev for ev in events if _event_applies_to_day(ev, ad_date)]

    # Exam routine slots (read-only) shown alongside events, unless filtering
    # to a non-exam category.
    slots_by_date = {}
    if type_param in ('', 'exam'):
        from exam.models import ExamRoutineSlot
        slot_rows = (
            ExamRoutineSlot.objects
            .filter(routine__school=school, exam_date__gte=first_ad, exam_date__lte=last_ad)
            .select_related('grade', 'section')
            .order_by('exam_date', 'start_time')
        )
        for s in slot_rows:
            slots_by_date.setdefault(s.exam_date, []).append(s)

    today_ad = dt.date.today()
    weeks = []
    cell = 0
    for _ in range(total_cells // 7):
        row = []
        for _ in range(7):
            day_number = cell - leading + 1
            ad_date = first_ad + timedelta(days=cell - leading)
            in_month = 1 <= day_number <= num_days
            row.append({
                'ad_date': ad_date,
                'day_number': day_number if in_month else None,
                'in_month': in_month,
                'is_today': ad_date == today_ad,
                'is_saturday': ad_date.weekday() == 5,
                'events': events_on(ad_date) if in_month else [],
                'slots': (slots_by_date.get(ad_date, []) if in_month else []),
            })
            cell += 1
        weeks.append(row)

    holiday_count = sum(1 for ev in events if ev.affects_attendance)

    prev_year, prev_month = _shift_month(year_bs, month_bs, -1)
    next_year, next_month = _shift_month(year_bs, month_bs, 1)

    month_name = NEPALI_MONTHS[month_bs - 1][1]
    month_name_np = NEPALI_MONTHS[month_bs - 1][2]

    context = {
        'school': school,
        'year_bs': year_bs,
        'month_bs': month_bs,
        'month_name': month_name,
        'month_name_np': month_name_np,
        'weeks': weeks,
        'weekday_headers': WEEKDAY_HEADERS,
        'events': events,
        'holiday_count': holiday_count,
        'event_count': len(events),
        'ad_range': (first_ad, last_ad),
        'today_bs': today_bs,
        'prev_year': prev_year,
        'prev_month': prev_month,
        'next_year': next_year,
        'next_month': next_month,
        'is_current_month': (year_bs == today_bs.year and month_bs == today_bs.month),
        'event_types': dict(CalendarEvent.EVENT_TYPES),
        'nav_types': NAV_TYPES,
        'active_type': type_param,
        'add_label': ADD_LABELS.get(type_param, 'Add Event / Holiday'),
        'slot_count': sum(len(v) for v in slots_by_date.values()),
    }
    return render(request, 'patro/calendar.html', context)


def _grades_context(school):
    """Grade rows with their sections, for the scope checkbox trees."""
    rows = []
    grades = (
        SchoolGrade.objects.filter(school=school, active=True)
        .select_related('level')
        .order_by('level__id', 'grade_weight', 'grade_name')
    )
    for g in grades:
        rows.append({
            'grade': g,
            'sections': list(Section.objects.filter(grade=g).order_by('section')),
        })
    return rows


def _selected_scopes(values, school):
    """Turn POST checkbox values ('<grade_id>_<section_id|0>') into objects."""
    out = []
    for value in values:
        try:
            gid, sid = (int(p) for p in value.split('_'))
        except (ValueError, TypeError):
            continue
        grade = SchoolGrade.objects.filter(id=gid, school=school).first()
        if not grade:
            continue
        section = Section.objects.filter(id=sid, grade=grade).first() if sid else None
        out.append((grade, section))
    return out


def _sync_scopes(event, include_pairs, exclude_pairs):
    event.scopes.all().delete()
    for grade, section in include_pairs:
        CalendarEventScope.objects.create(
            event=event, relation=CalendarEventScope.INCLUDE,
            grade=grade, section=section,
        )
    for grade, section in exclude_pairs:
        CalendarEventScope.objects.create(
            event=event, relation=CalendarEventScope.EXCLUDE,
            grade=grade, section=section,
        )


def _sync_audiences(event, values):
    """Replace the event's audience rows with the POSTed people groups."""
    valid = {key for key, _ in CalendarEventAudience.AUDIENCES}
    event.audiences.all().delete()
    for value in dict.fromkeys(values):  # de-duplicate, keep order
        if value in valid:
            CalendarEventAudience.objects.create(event=event, audience=value)


def _apply_event_form(request, event, school, session):
    """Read the POSTed form onto ``event``. Returns an error message or None."""
    title = (request.POST.get('title') or '').strip()
    if not title:
        return 'Please enter a title for the event.'

    date_from_ad, date_from_bs = _parse_bs(request.POST.get('date_from'))
    date_to_ad, date_to_bs = _parse_bs(request.POST.get('date_to') or request.POST.get('date_from'))
    if date_from_ad is None:
        return 'Please choose a valid start date.'
    if date_to_ad < date_from_ad:
        date_from_ad, date_to_ad = date_to_ad, date_from_ad
        date_from_bs, date_to_bs = date_to_bs, date_from_bs

    event.school = school
    event.session = session
    event.title = title
    event.event_type = request.POST.get('event_type') or 'holiday'
    event.description = (request.POST.get('description') or '').strip() or None
    event.date_from = date_from_ad
    event.date_to = date_to_ad
    event.nepali_date_from = date_from_bs
    event.nepali_date_to = date_to_bs
    event.start_time = _parse_time(request.POST.get('start_time'))
    event.end_time = _parse_time(request.POST.get('end_time'))
    event.applies_to_all = request.POST.get('applies_to') != 'selected'
    event.affects_attendance = bool(request.POST.get('affects_attendance'))
    event.save()

    include_pairs = _selected_scopes(request.POST.getlist('include_scope'), school)
    exclude_pairs = _selected_scopes(request.POST.getlist('exclude_scope'), school)
    _sync_scopes(event, include_pairs, exclude_pairs)
    _sync_audiences(event, request.POST.getlist('audience'))
    return None


@login_required
def event_add(request):
    school = _current_school(request)
    if not school:
        messages.error(request, 'No school found for your account.')
        return redirect('patro:calendar')

    grade_rows = _grades_context(school)

    # Preselect the event type from the active sub-nav tab (?type=...), or from
    # the re-submitted value when a POST fails validation.
    raw_type = (
        request.POST.get('event_type') if request.method == 'POST'
        else request.GET.get('type')
    ) or ''
    default_type = raw_type.strip() if raw_type.strip() in EVENT_TYPE_KEYS else 'holiday'

    if request.method == 'POST':
        event = CalendarEvent(created_by=request.user)
        error = _apply_event_form(request, event, school, _current_session(request))
        if error:
            messages.error(request, error)
        else:
            messages.success(request, f'Event "{event.title}" saved.')
            return redirect(_safe_next(request))

    default_from = request.GET.get('date') or ''
    context = {
        'school': school,
        'grade_rows': grade_rows,
        'is_edit': False,
        'event': None,
        'default_date': default_from,
        'default_type': default_type,
        'event_types': CalendarEvent.EVENT_TYPES,
        'audience_choices': CalendarEventAudience.AUDIENCES,
        'selected_audiences': set(),
        'include_grade_ids': set(),
        'include_section_ids': set(),
        'exclude_grade_ids': set(),
        'exclude_section_ids': set(),
        'next': request.get_full_path(),
    }
    return render(request, 'patro/event_form.html', context)


@login_required
def event_edit(request, pk):
    school = _current_school(request)
    if not school:
        messages.error(request, 'No school found for your account.')
        return redirect('patro:calendar')
    event = get_object_or_404(CalendarEvent, pk=pk, school=school)
    grade_rows = _grades_context(school)

    if request.method == 'POST':
        error = _apply_event_form(request, event, school, _current_session(request))
        if error:
            messages.error(request, error)
        else:
            messages.success(request, f'Event "{event.title}" updated.')
            return redirect('patro:calendar')

    include_grade_ids, include_section_ids = set(), set()
    for s in event.scopes.filter(relation='include'):
        (include_section_ids if s.section_id else include_grade_ids).add(
            s.section_id or s.grade_id)
    exclude_grade_ids, exclude_section_ids = set(), set()
    for s in event.scopes.filter(relation='exclude'):
        (exclude_section_ids if s.section_id else exclude_grade_ids).add(
            s.section_id or s.grade_id)
    context = {
        'school': school,
        'grade_rows': grade_rows,
        'is_edit': True,
        'event': event,
        'default_date': '',
        'event_types': CalendarEvent.EVENT_TYPES,
        'audience_choices': CalendarEventAudience.AUDIENCES,
        'selected_audiences': set(event.audiences.values_list('audience', flat=True)),
        'include_grade_ids': include_grade_ids,
        'include_section_ids': include_section_ids,
        'exclude_grade_ids': exclude_grade_ids,
        'exclude_section_ids': exclude_section_ids,
        'next': request.get_full_path(),
    }
    return render(request, 'patro/event_form.html', context)


@login_required
def event_delete(request, pk):
    school = _current_school(request)
    if request.method != 'POST':
        return redirect('patro:calendar')
    event = get_object_or_404(CalendarEvent, pk=pk, school=school)
    event.delete()
    messages.success(request, 'Event removed.')
    return redirect(_safe_next(request))
