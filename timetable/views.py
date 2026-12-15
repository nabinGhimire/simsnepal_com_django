"""
timetable/views.py — Read-only timetable grid views.
"""

from __future__ import annotations

import datetime
from itertools import groupby

from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_time

from sms.models import Section, SchoolBranch, EduSession, Subject, TeacherSubjectAccess

from .models import (
    Shift, ScheduleProfile, ScheduleProfilePeriod, GradeScheduleProfile,
    TimetableVersion, TimetableEntry, TimetableException, TimetableSchoolSettings,
    Substitution,
)
from .services import resolve_week, generate_periods
from .resolver import resolve
from .clash import find_clash


def _user_branchuser(user):
    """Return the BranchUser for a Django user, following panel pattern."""
    if not user or not user.is_authenticated:
        return None
    try:
        from sms.models import BranchUser
        return BranchUser.objects.select_related('school').get(user=user)
    except BranchUser.DoesNotExist:
        return None
    except Exception:
        return None

def _user_sbu(user):
    """Return the SuperBranchUser for a Django user, or None."""
    if not user or not user.is_authenticated:
        return None
    try:
        from sms.models import SuperBranchUser
        return SuperBranchUser.objects.filter(user=user).first()
    except Exception:
        return None

def _is_school_admin(user, school) -> bool:
    """
    Return True if the user is an admin of the given school.

    Follows panel pattern: uses branchuser.admin_status for role management,
    not user.is_staff flag.

    Admin means:
      1. BranchUser.admin_status == True for this school
      2. SuperBranchUser owns the school (SchoolBranch.owner)
      3. SuperBranchUser added a BranchUser for that school (BranchUser.added_by)
    """
    if not user or not user.is_authenticated or school is None:
        return False
    try:
        from sms.models import BranchUser, SuperBranchUser

        # 1. BranchUser.admin_status for this school (panel pattern)
        bu = BranchUser.objects.filter(user=user, school=school).first()
        if bu and bu.admin_status:
            return True

        sbu = SuperBranchUser.objects.filter(user=user).first()

        # 2. SBU owns the school
        if sbu and school.owner_id == sbu.id:
            return True

        # 3. SBU added a BranchUser for this school
        if sbu and BranchUser.objects.filter(school=school, added_by=sbu).exists():
            return True
    except Exception:
        pass
    return False

def can_view_section(user, section_id: int) -> bool:
    """
    Permission helper for reading a section timetable.

    Follows panel pattern: uses branchuser.admin_status, not user.is_staff.
    """
    if not user or not user.is_authenticated:
        return False
    from sms.models import Section
    section = Section.objects.filter(pk=section_id).first()
    if not section:
        return False
    return _is_school_admin(user, section.school)


def can_view_section(user, section_id: int) -> bool:
    """
    Permission helper for reading a section timetable.

    Staff (is_staff) can view any section. Non-staff users can view sections
    in their own school — admin means the user's SuperBranchUser owns the
    school or added a BranchUser for it (i.e. the school was added by the user).
    """
    if not user or not user.is_authenticated:
        return False
    if user.is_staff:
        return True
    from sms.models import Section
    section = Section.objects.filter(pk=section_id).first()
    if not section:
        return False
    return _is_school_admin(user, section.school)


def _user_school_id(user) -> int | None:
    """Return the school_id associated with a user.

    Checks BranchUser first (staff/teacher), then falls back to
    SuperBranchUser school ownership (school owner/admin).
    """
    if not user or not user.is_authenticated:
        return None
    try:
        from sms.models import BranchUser, SchoolBranch, SuperBranchUser
        # 1. BranchUser association (staff / teacher)
        bu = BranchUser.objects.filter(user=user, status=True).first()
        if bu:
            return bu.school_id
        # 2. SuperBranchUser who owns a school (school owner / admin)
        sbu = SuperBranchUser.objects.filter(user=user).first()
        if sbu:
            owned = SchoolBranch.objects.filter(owner=sbu, status=True).first()
            if owned:
                return owned.id
    except Exception:
        pass
    return None


@login_required
def timetable_dashboard(request):
    """
    Timetable dashboard - entry point for the Timetable module.
    Shows a summary and links to section/teacher views.
    """
    user_school_id = _user_school_id(request.user)

    # Get school for display
    school = None
    if user_school_id:
        from sms.models import SchoolBranch
        school = SchoolBranch.objects.filter(pk=user_school_id).first()

    # Build base querysets scoped to the user's school
    version_qs = TimetableVersion.objects.all()
    entry_qs = TimetableEntry.objects.all()
    exception_qs = TimetableException.objects.all()
    if user_school_id:
        version_qs = version_qs.filter(school_id=user_school_id)
        entry_qs = entry_qs.filter(section__school_id=user_school_id)
        exception_qs = exception_qs.filter(school_id=user_school_id)

    version_count = version_qs.count()
    entry_count = entry_qs.count()
    exception_count = exception_qs.filter(archived_at__isnull=True).count()

    # All sections for the school (today's timetable); first 10 for quick access.
    all_sections = Section.objects.none()
    if user_school_id:
        all_sections = Section.objects.filter(
            school_id=user_school_id
        ).order_by('grade__grade_weight', 'section')
    sections = all_sections[:10]
    section_count = all_sections.count()

    # Teachers who have timetable entries (for quick access cards)
    from django.contrib.auth import get_user_model
    User = get_user_model()

    teachers_qs = User.objects.filter(
        timetable_entries__archived_at__isnull=True
    ).distinct()

    # Scope to teachers in the user's school
    if user_school_id:
        teachers_qs = teachers_qs.filter(
            timetable_entries__section__school_id=user_school_id
        )

    teachers = teachers_qs.order_by('username')[:10]

    # Day view — BS primary, AD secondary; shown first on the dashboard.
    # ?date=YYYY-MM-DD selects a day (defaults to today).
    import nepali_datetime

    today_ad = timezone.now().date()
    selected_ad = today_ad
    raw_date = request.GET.get('date')
    if raw_date:
        try:
            selected_ad = datetime.date.fromisoformat(raw_date)
        except ValueError:
            selected_ad = today_ad
    prev_ad = selected_ad - datetime.timedelta(days=1)
    next_ad = selected_ad + datetime.timedelta(days=1)
    is_today = selected_ad == today_ad
    selected_bs = nepali_datetime.date.from_datetime_date(selected_ad)
    day_bs_str = f"{selected_bs.year:04d}-{selected_bs.month:02d}-{selected_bs.day:02d}"
    day_weekday_name = selected_ad.strftime('%A')

    # Weekend rule comes from the school's timetable settings (bitmask).
    is_weekend = False
    if user_school_id:
        settings_obj = TimetableSchoolSettings.objects.filter(school_id=user_school_id).first()
        if settings_obj is not None:
            is_weekend = bool(settings_obj.weekend_days & (1 << selected_ad.weekday()))

    # ── Master sheets — one table per schedule template ──
    # A grade maps to one or more ScheduleProfiles: a primary full-day template
    # plus optional extras (Morning/Evening). One table is rendered per template
    # and a section appears under every template its grade runs.
    sheet_sections = []
    if user_school_id:
        sheet_sections = list(
            Section.objects.filter(school_id=user_school_id)
            .select_related('grade')
            .order_by('grade__grade_weight', 'section')
        )

    links_by_grade = {}
    active_profiles = []
    if user_school_id:
        for link in (GradeScheduleProfile.objects
                     .filter(school_id=user_school_id, profile__is_active=True)
                     .select_related('profile')):
            links_by_grade.setdefault(link.grade_id, []).append(link.profile)
        active_profiles = list(
            ScheduleProfile.objects.filter(school_id=user_school_id, is_active=True)
            .select_related('shift').order_by('shift__sort_order', 'name')
        )
    default_profile = active_profiles[0] if active_profiles else None

    grouped = {}
    for sec in sheet_sections:
        profiles = links_by_grade.get(sec.grade_id)
        if not profiles:
            profiles = [default_profile] if default_profile else [None]
        for profile in profiles:
            key = profile.id if profile is not None else None
            grouped.setdefault(key, {'profile': profile, 'sections': []})['sections'].append(sec)

    sheets = []
    for grp in grouped.values():
        profile = grp['profile']
        periods = (
            list(profile.periods.filter(period_type='class').order_by('sequence'))
            if profile is not None else []
        )
        rows = []
        for sec in grp['sections']:
            grid = resolve_week(sec.school_id, sec.id, selected_ad)['grid']
            row = {'section': sec, 'cells': []}
            for p in periods:
                cell = grid.get((p.id, selected_ad))
                row['cells'].append(dict(cell) if cell else None)
            rows.append(row)

        # Colspans for multi-period (lab) slots within each class row.
        for row in rows:
            i = 0
            while i < len(row['cells']):
                cell = row['cells'][i]
                if cell and not cell.get('is_span_continued'):
                    span, j = 1, i + 1
                    while j < len(row['cells']):
                        nxt = row['cells'][j]
                        if (nxt and nxt.get('is_span_continued')
                                and nxt.get('span_group_id') == cell.get('span_group_id')):
                            span += 1
                            j += 1
                        else:
                            break
                    cell['colspan'] = span
                i += 1

        sheets.append({
            'profile': profile,
            'shift': profile.shift if profile is not None else None,
            'periods': periods,
            'rows': rows,
            'has_any_cell': any(c for row in rows for c in row['cells']),
        })

    # Order tables: by shift sort order, then profile name (unmapped last).
    sheets.sort(key=lambda s: (
        s['shift'].sort_order if s['shift'] else 9999,
        s['profile'].name if s['profile'] else 'zzz',
    ))

    # Day navigation URLs.
    prev_url = '?date=' + prev_ad.isoformat()
    next_url = '?date=' + next_ad.isoformat()
    today_url = '?'

    has_any_cell = any(s['has_any_cell'] for s in sheets)

    # Absent staff for the selected day (from HRMS) — surfaced as a banner.
    absent_today = []
    if user_school_id:
        try:
            from hrms.models import StaffAttendance
            absent_today = list(
                StaffAttendance.objects
                .filter(school_id=user_school_id, date=selected_ad,
                        status__in=StaffAttendance.UNAVAILABLE_STATUSES)
                .select_related('staff')
                .order_by('staff__full_name')
            )
        except Exception:
            absent_today = []

    context = {
        'school': school,
        'school_id': user_school_id,
        'absent_today': absent_today,
        'absent_count': len(absent_today),
        'version_count': version_count,
        'entry_count': entry_count,
        'exception_count': exception_count,
        'sections': sections,
        'section_count': section_count,
        'teachers': teachers,
        'sheet_sections': sheet_sections,
        'sheets': sheets,
        'has_any_cell': has_any_cell,
        'is_weekend': is_weekend,
        'is_today': is_today,
        'day_bs_str': day_bs_str,
        'day_weekday_name': day_weekday_name,
        'day_ad': selected_ad.isoformat(),
        'prev_url': prev_url,
        'next_url': next_url,
        'today_url': today_url,
    }
    return render(request, 'timetable/dashboard.html', context)


@login_required
def section_list(request):
    """
    Sections for the user's school, grouped by grade level and grade (like the
    Attendance dashboard), with links to each section's weekly timetable grid.
    """
    user_school_id = _user_school_id(request.user)

    sections_qs = Section.objects.select_related('grade', 'grade__level', 'school')
    if user_school_id:
        sections_qs = sections_qs.filter(school_id=user_school_id)

    sections = list(
        sections_qs.order_by(
            'grade__level__id', 'grade__grade_weight', 'grade__grade_name', 'section'
        )
    )

    # Group into level → grade → [sections], mirroring the Attendance layout.
    groups = []
    for _level_id, level_sections in groupby(sections, key=lambda s: s.grade.level_id):
        level_sections = list(level_sections)
        grades = []
        for _grade_id, grade_sections in groupby(level_sections, key=lambda s: s.grade_id):
            grade_sections = list(grade_sections)
            grades.append({'grade': grade_sections[0].grade, 'sections': grade_sections})
        groups.append({
            'level': level_sections[0].grade.level,
            'grades': grades,
            'count': len(level_sections),
        })

    context = {
        'school_id': user_school_id,
        'sections': sections,
        'groups': groups,
    }
    return render(request, 'timetable/section_list.html', context)


@login_required
def teacher_list(request):
    """
    List of teachers in the user's school who can have timetable grids.

    Follows the same school-scoping pattern as panel/print_teachers:
    teachers are filtered by their BranchUser's school.
    """
    user_school_id = _user_school_id(request.user)

    from sms.models import Teacher, BranchUser

    # Get user IDs for this school's BranchUsers
    school_user_ids = BranchUser.objects.filter(
        school_id=user_school_id, status=True
    ).values_list('user_id', flat=True) if user_school_id else []

    teachers_qs = Teacher.objects.select_related('teacher', 'teacher__hamro_profile').filter(
        teacher_id__in=school_user_ids
    ) if school_user_ids else Teacher.objects.none()

    teachers = teachers_qs.order_by('teacher__username')

    context = {
        'school_id': user_school_id,
        'teachers': teachers,
    }
    return render(request, 'timetable/teacher_list.html', context)


def section_grid(request, section_id: int):
    """
    Week-view grid for a section.

    GET /timetable/section/<int:section_id/?week=YYYY-MM-DD (BS)
    """
    section = get_object_or_404(Section, pk=section_id)

    # Permission guard.
    if not can_view_section(request.user, section_id):
        raise PermissionDenied

    # Multi-tenant isolation: users cannot view sections outside their own school
    # (G8: return 404, not 403, to not leak existence).
    # Staff bypass school scoping; non-staff must be school admin of the section's school.
    if not request.user.is_staff and not _is_school_admin(request.user, section.school):
        raise Http404

    school_id = section.school_id

    # Determine week start (Monday) from ?week= param (BS string) or current week.
    week_start_ad = _resolve_week_start(request)

    result = resolve_week(school_id, section_id, week_start_ad)

    # Build per-period row data with cells first. A grade may run several
    # templates (primary Day plus Morning/Evening extras), so merge them all.
    profile = _get_profile(section)
    periods = _grade_periods(section)
    period_list = []
    weekend_days = _weekend_mask(school_id)
    days = _build_days(week_start_ad, weekend_days)
    day_offsets = [d['offset'] for d in days]
    for p in periods:
        row = {
            'period': p,
            'cells': [],
        }
        for d in days:
            day_ad = week_start_ad + datetime.timedelta(days=d['offset'])
            cell = result['grid'].get((p.id, day_ad))
            if cell:
                cell = dict(cell)  # copy to avoid mutating cached grid
                cell['day_ad'] = day_ad
            row['cells'].append(cell)
        period_list.append(row)

    # Compute rowspans for span_continued cells (template renders rowspan attr).
    span_rowspans = _compute_span_rowspans(period_list, day_offsets, week_start_ad)

    # Apply rowspans to cells.
    for row in period_list:
        period = row['period']
        for idx, d in enumerate(days):
            day_ad = week_start_ad + datetime.timedelta(days=d['offset'])
            cell = row['cells'][idx]
            if cell:
                cell['rowspan'] = span_rowspans.get((period.id, day_ad), 1)

    # Exceptions affecting this section this week (for "Changes this week" list).
    exceptions_in_week = _exceptions_in_week(school_id, section_id, week_start_ad)

    # Summary card counts
    base_count = 0
    exception_count = 0
    for row in period_list:
        for cell in row['cells']:
            if cell and not cell.get('is_span_continued'):
                if cell.get('source') == 'exception':
                    exception_count += 1
                elif cell.get('source') != 'cancelled':
                    base_count += 1
    exception_count = len(exceptions_in_week)

    context = {
        'section': section,
        'school_id': school_id,
        'profile': profile,
        'period_list': period_list,
        'span_rowspans': span_rowspans,
        'week_start_bs': result['week_start_bs'],
        'week_end_bs': result['week_end_bs'],
        'week_start_ad': result['week_start_ad'],
        'week_end_ad': result['week_end_ad'],
        'days': days,
        'prev_week_bs': _bs_offset(week_start_ad, -7),
        'next_week_bs': _bs_offset(week_start_ad, 7),
        'errors': result['errors'],
        'exceptions_in_week': exceptions_in_week,
        'base_count': base_count,
        'exception_count': exception_count,
    }
    return render(request, 'timetable/grid.html', context)


@login_required
def teacher_grid(request, teacher_id: int):
    """
    Week-view grid grouped by section for a teacher.

    GET /timetable/teacher/<int:teacher_id>/?week=YYYY-MM-DD (BS)

    ``teacher_id`` is the ``sms.Teacher`` primary key.
    """
    from sms.models import Teacher
    teacher_obj = get_object_or_404(Teacher, pk=teacher_id)
    teacher = teacher_obj.teacher  # the Django User

    # Find all sections this teacher appears in (via TimetableEntry).
    teacher_sections = Section.objects.filter(
        timetable_entries__teacher_id=teacher.id,
        timetable_entries__archived_at__isnull=True,
    ).distinct()

    # Permission: staff can view any teacher. Non-staff can view their own
    # grid, or school admins can view teachers in their school.
    if not request.user.is_staff and request.user.pk != teacher.id:
        # Get user's school for school-scoping check
        user_school_id = _user_school_id(request.user)
        teacher_school_ids = set(s.school_id for s in teacher_sections)
        
        # If teacher has no sections, no school data to leak — allow access.
        if not teacher_sections:
            pass
        else:
            # Allow if user is school admin of any section's school
            is_admin_of_section_school = any(
                _is_school_admin(request.user, s.school) for s in teacher_sections
            )
            
            # Allow if user's school matches any section's school (school-scoping)
            is_in_same_school = bool(
                user_school_id and user_school_id in teacher_school_ids
            )
            
            if not is_admin_of_section_school and not is_in_same_school:
                raise PermissionDenied

    week_start_ad = _resolve_week_start(request)

    sections = list(teacher_sections)

    # Working days come from the school's timetable settings (weekend bitmask).
    weekend_days = _weekend_mask(sections[0].school_id) if sections else 64
    days = _build_days(week_start_ad, weekend_days)
    day_offsets = [d['offset'] for d in days]

    # Merge every section this teacher appears in into ONE weekly grid.
    # A teacher cannot teach two classes in the same timeslot, so a single
    # table (rows = periods, columns = days) fully describes their week.
    slot_keys = []          # ordered canonical slot keys
    slots = {}              # key -> {label, start_time, end_time}
    grid = {}               # key -> {day_offset: cell}

    week_start_bs = ''
    week_end_bs = ''

    for section in sections:
        result = resolve_week(
            section.school_id, section_id=section.id, week_start_ad=week_start_ad
        )
        week_start_bs = result.get('week_start_bs', week_start_bs)
        week_end_bs = result.get('week_end_bs', week_end_bs)

        profile = _get_profile(section)
        if profile is None:
            continue

        periods = list(
            profile.periods.filter(period_type='class').order_by('sequence')
        )
        section_label = f"{section.grade.grade_name} {section.section}"

        for p in periods:
            key = (str(p.start_time), str(p.end_time), p.label)
            if key not in slots:
                slots[key] = {
                    'label': p.label,
                    'start_time': p.start_time,
                    'end_time': p.end_time,
                }
                slot_keys.append(key)
                grid[key] = {}

            for offset in day_offsets:
                day_ad = week_start_ad + datetime.timedelta(days=offset)
                cell = result['grid'].get((p.id, day_ad))
                # Teacher view: keep only this teacher's own periods.
                if not cell or cell.get('teacher_id') != teacher.id:
                    continue
                c = dict(cell)
                c['day_ad'] = day_ad
                c['section_label'] = section_label
                grid[key][offset] = c

    # Order rows chronologically by start time.
    slot_keys.sort(key=lambda k: (str(slots[k]['start_time']), str(slots[k]['label'])))

    period_list = []
    for key in slot_keys:
        row = {'period': slots[key], 'cells': []}
        for offset in day_offsets:
            row['cells'].append(grid[key].get(offset))
        period_list.append(row)

    # Rowspans for multi-period (lab) slots, per day column.
    for col, offset in enumerate(day_offsets):
        i = 0
        while i < len(period_list):
            cell = period_list[i]['cells'][col]
            if cell and not cell.get('is_span_continued'):
                span = 1
                j = i + 1
                while j < len(period_list):
                    nxt = period_list[j]['cells'][col]
                    if (
                        nxt
                        and nxt.get('is_span_continued')
                        and nxt.get('span_group_id') == cell.get('span_group_id')
                    ):
                        span += 1
                        j += 1
                    else:
                        break
                cell['rowspan'] = span
            i += 1

    context = {
        'teacher': teacher,
        'period_list': period_list,
        'week_start_bs': week_start_bs,
        'week_end_bs': week_end_bs,
        'days': days,
        'prev_week_bs': _bs_offset(week_start_ad, -7),
        'next_week_bs': _bs_offset(week_start_ad, 7),
        'errors': [],
    }
    return render(request, 'timetable/teacher_grid.html', context)


# ── Management views ──────────────────────────────────────────────────────────

def _require_school_admin(request):
    """Return the user's school_id if they are a school admin, else None.

    Follows panel pattern: uses branchuser.admin_status for role management.
    """
    if not request.user.is_authenticated:
        return None
    from sms.models import BranchUser, SuperBranchUser, SchoolBranch

    # Panel pattern: check branchuser.admin_status
    bu = BranchUser.objects.select_related('school').filter(user=request.user).first()
    if bu and bu.admin_status:
        return bu.school_id

    sbu = SuperBranchUser.objects.filter(user=request.user).first()
    if sbu:
        # SBU owns the school
        owned = SchoolBranch.objects.filter(owner=sbu, status=True).first()
        if owned:
            return owned.id
        # SBU added a BranchUser for this school
        bu2 = BranchUser.objects.filter(added_by=sbu).first()
        if bu2:
            return bu2.school_id
    return None


# Bitmask day values shared across the timetable app (Sun=64, Mon=1 … Sat=32).
# Ordered Sunday-first to match the Nepali week.
WEEKDAY_BITS = [
    ('Sun', 64), ('Mon', 1), ('Tue', 2), ('Wed', 4),
    ('Thu', 8), ('Fri', 16), ('Sat', 32),
]


def _weekday_options(selected):
    """Return [{name, value, checked}] for rendering weekday checkboxes."""
    selected = selected or 0
    return [
        {'name': name, 'value': value, 'checked': bool(selected & value)}
        for name, value in WEEKDAY_BITS
    ]


def _parse_bitmask(request, field):
    """OR together checked weekday bitmask values from a checkbox group."""
    total = 0
    for v in request.POST.getlist(field):
        try:
            total |= int(v)
        except (TypeError, ValueError):
            pass
    return total


@login_required
def timetable_management(request):
    """
    Timetable management dashboard — configure periods, versions, entries.
    """
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import SchoolBranch, EduSession
    school = SchoolBranch.objects.filter(pk=school_id).first()

    profiles = ScheduleProfile.objects.filter(school_id=school_id)
    versions = TimetableVersion.objects.filter(school_id=school_id).order_by('-version_no')
    sections = Section.objects.filter(school_id=school_id).order_by('grade__grade_name', 'section')[:20]
    current_session = EduSession.objects.filter(status=True).order_by('-year').first()

    context = {
        'school': school,
        'school_id': school_id,
        'profiles': profiles,
        'versions': versions,
        'sections': sections,
        'current_session': current_session,
    }
    return render(request, 'timetable/management.html', context)


@login_required
def profile_list(request):
    """List schedule profiles for the user's school."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    profiles = ScheduleProfile.objects.filter(school_id=school_id).prefetch_related('periods')
    context = {
        'school_id': school_id,
        'profiles': profiles,
    }
    return render(request, 'timetable/profile_list.html', context)


@login_required
def profile_add(request):
    """Create a schedule template (owns its window + period rules)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        shift_id = request.POST.get('shift') or None
        start_time = parse_time(request.POST.get('start_time') or '')
        end_time = parse_time(request.POST.get('end_time') or '')
        period_minutes = int(request.POST.get('period_minutes') or 40)
        break_minutes = int(request.POST.get('break_minutes') or 0)
        break_after = int(request.POST.get('break_after') or 0)

        if not name:
            messages.error(request, 'Template name is required.')
        else:
            shift = None
            if shift_id:
                shift = Shift.objects.filter(pk=shift_id, school_id=school_id).first()
            # Prefill the window from the shift when left blank.
            if shift is not None:
                start_time = start_time or shift.start_time
                end_time = end_time or shift.end_time
            profile = ScheduleProfile.objects.create(
                school_id=school_id, name=name, shift=shift, is_active=True,
                start_time=start_time, end_time=end_time,
                period_minutes=period_minutes,
                break_minutes=break_minutes, break_after=break_after,
            )
            made = generate_periods(profile)
            messages.success(
                request,
                f'Template "{name}" created — {made} period(s) generated.'
                + ('' if made else ' Add a start/end time and period length to auto-generate periods.'),
            )
            return redirect('timetable:profile_periods', profile_id=profile.id)

    context = {
        'school_id': school_id,
        'shifts': Shift.objects.filter(school_id=school_id, is_active=True).order_by('sort_order', 'id'),
        'selected_shift': request.POST.get('shift') if request.method == 'POST' else None,
    }
    return render(request, 'timetable/profile_add.html', context)


@login_required
def profile_edit(request, profile_id):
    """Edit a schedule template's window/rules, optionally regenerating periods."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    profile = get_object_or_404(ScheduleProfile, pk=profile_id, school_id=school_id)

    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        shift_id = request.POST.get('shift') or None
        if not name:
            messages.error(request, 'Template name is required.')
        else:
            profile.name = name
            profile.shift = (
                Shift.objects.filter(pk=shift_id, school_id=school_id).first()
                if shift_id else None
            )
            profile.start_time = parse_time(request.POST.get('start_time') or '')
            profile.end_time = parse_time(request.POST.get('end_time') or '')
            profile.period_minutes = int(request.POST.get('period_minutes') or 40)
            profile.break_minutes = int(request.POST.get('break_minutes') or 0)
            profile.break_after = int(request.POST.get('break_after') or 0)
            profile.is_active = request.POST.get('is_active') == 'on'
            profile.save()
            if request.POST.get('regenerate') == 'on':
                made = generate_periods(profile)
                messages.success(request, f'Template updated — {made} period(s) regenerated.')
            else:
                messages.success(request, 'Template updated.')
            return redirect('timetable:profile_periods', profile_id=profile.id)

    context = {
        'school_id': school_id,
        'profile': profile,
        'shifts': Shift.objects.filter(school_id=school_id, is_active=True).order_by('sort_order', 'id'),
    }
    return render(request, 'timetable/profile_edit.html', context)


@login_required
def grade_schedules(request):
    """
    Map each grade to the schedule template(s) it runs.

    A grade has one primary (full-day) template and may also run extra
    templates (e.g. Class 9/10 attend a Morning and an Evening shift). Saving
    replaces each grade's mapping: templates left unchecked are removed, one
    checked template is flagged primary, and a grade with nothing checked is
    cleared (it then falls back to the school's default template).
    """
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import SchoolGrade

    profiles = list(
        ScheduleProfile.objects.filter(school_id=school_id, is_active=True)
        .select_related('shift')
        .order_by('shift__sort_order', 'name')
    )
    grades = list(
        SchoolGrade.objects.filter(school_id=school_id, active=True)
        .select_related('level')
        .order_by('level__id', 'grade_weight', 'grade_name')
    )

    if request.method == 'POST':
        saved = 0
        for grade in grades:
            included = {
                int(v) for v in request.POST.getlist(f'sched_{grade.id}') if v.isdigit()
            }
            primary_raw = request.POST.get(f'primary_{grade.id}')
            primary_id = int(primary_raw) if (primary_raw or '').isdigit() else None
            if primary_id is not None:
                included.add(primary_id)  # a chosen primary is always included

            GradeScheduleProfile.objects.filter(
                school_id=school_id, grade=grade
            ).exclude(profile_id__in=included).delete()

            if not included:
                continue
            for profile in profiles:
                if profile.id not in included:
                    continue
                is_primary = (profile.id == primary_id) if primary_id is not None else True
                GradeScheduleProfile.objects.update_or_create(
                    school_id=school_id, grade=grade, profile=profile,
                    defaults={'is_primary': is_primary},
                )
            # Guarantee exactly one primary when none was explicitly chosen.
            if primary_id is None:
                links = GradeScheduleProfile.objects.filter(
                    school_id=school_id, grade=grade
                ).order_by('id')
                links.update(is_primary=False)
                first = links.first()
                if first:
                    GradeScheduleProfile.objects.filter(pk=first.pk).update(is_primary=True)
            saved += 1
        messages.success(request, f'Grade schedules saved — {saved} grade(s) mapped.')
        return redirect('timetable:grade_schedules')

    links = {}
    for link in GradeScheduleProfile.objects.filter(school_id=school_id):
        links.setdefault(link.grade_id, {})[link.profile_id] = link.is_primary

    rows = []
    for grade in grades:
        gmap = links.get(grade.id, {})
        rows.append({
            'grade': grade,
            'cells': [{'profile': p, 'checked': p.id in gmap} for p in profiles],
            'primary': next(
                (pid for pid, is_primary in gmap.items() if is_primary), None
            ),
        })

    context = {
        'school_id': school_id,
        'grades': grades,
        'rows': rows,
        'profiles': profiles,
    }
    return render(request, 'timetable/grade_schedules.html', context)


@login_required
def profile_periods(request, profile_id):
    """View and manage periods within a schedule profile."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    profile = get_object_or_404(ScheduleProfile, pk=profile_id, school_id=school_id)
    periods = profile.periods.order_by('sequence')

    context = {
        'school_id': school_id,
        'profile': profile,
        'periods': periods,
    }
    return render(request, 'timetable/profile_periods.html', context)


@login_required
def version_list(request):
    """List timetable versions for the user's school."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    versions = TimetableVersion.objects.filter(school_id=school_id).order_by('-version_no')
    context = {
        'school_id': school_id,
        'versions': versions,
    }
    return render(request, 'timetable/version_list.html', context)


@login_required
def version_add(request):
    """Create a new timetable version for the school."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import EduSession
    sessions = EduSession.objects.all().order_by('-year')

    if request.method == 'POST':
        version_no = request.POST.get('version_no')
        academic_year_id = request.POST.get('academic_year')
        effective_from = request.POST.get('effective_from')
        status = request.POST.get('status', 'draft')
        change_note = (request.POST.get('change_note') or '').strip()

        if not version_no or not academic_year_id or not effective_from:
            from django.contrib import messages
            messages.error(request, 'All required fields must be filled.')
        else:
            try:
                version_no = int(version_no)
                version = TimetableVersion(
                    school_id=school_id,
                    academic_year_id=academic_year_id,
                    version_no=version_no,
                    effective_from=effective_from,
                    status=status,
                    created_by=request.user,
                    change_note=change_note,
                )
                version.save()
                if status == 'published':
                    version.published_at = datetime.datetime.now()
                    version.published_by = request.user
                    version.save()
                from django.contrib import messages
                messages.success(request, f'Timetable version v{version_no} created.')
                return redirect('timetable:version_list')
            except (ValueError, Exception) as e:
                from django.contrib import messages
                messages.error(request, f'Error creating version: {e}')

    context = {
        'school_id': school_id,
        'sessions': sessions,
    }
    return render(request, 'timetable/version_add.html', context)


@login_required
def entry_list(request, section_id):
    """List timetable entries for a section."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    section = get_object_or_404(Section, pk=section_id)
    if section.school_id != school_id and not request.user.is_staff:
        return HttpResponse('Section not in your school. <a href="/">Home</a>')

    versions = TimetableVersion.objects.filter(school_id=school_id, status='published')
    entries = TimetableEntry.objects.filter(section=section, archived_at__isnull=True).select_related(
        'version', 'period', 'subject', 'teacher'
    ).order_by('-created_at')

    context = {
        'school_id': school_id,
        'section': section,
        'versions': versions,
        'entries': entries,
    }
    return render(request, 'timetable/entry_list.html', context)


@login_required
def entry_add(request, section_id):
    """Add a timetable entry for a section."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    section = get_object_or_404(Section, pk=section_id)
    if section.school_id != school_id and not request.user.is_staff:
        return HttpResponse('Section not in your school. <a href="/">Home</a>')

    from sms.models import Subject

    versions = TimetableVersion.objects.filter(school_id=school_id, status='published')
    profile = _get_profile(section)
    periods = _grade_periods(section)
    subjects = Subject.objects.filter(branch_id=school_id, grade=section.grade)

    if request.method == 'POST':
        version_id = request.POST.get('version')
        period_id = request.POST.get('period')
        subject_id = request.POST.get('subject')
        teacher_id = request.POST.get('teacher')
        recurrence = request.POST.get('recurrence', 'weekly')
        days_of_week = _parse_bitmask(request, 'days_of_week') or None
        period_span = int(request.POST.get('period_span', 1) or 1)
        room_id = request.POST.get('room_id') or None

        if not version_id or not period_id or not subject_id or not teacher_id:
            from django.contrib import messages
            messages.error(request, 'All required fields must be filled.')
        else:
            try:
                entry = TimetableEntry(
                    version_id=version_id,
                    section=section,
                    period_id=period_id,
                    subject_id=subject_id,
                    teacher_id=teacher_id,
                    recurrence=recurrence,
                    days_of_week=days_of_week,
                    period_span=period_span,
                    room_id=room_id,
                    created_by=request.user,
                )
                entry.save()
                from django.contrib import messages
                messages.success(request, 'Timetable entry created.')
                return redirect('timetable:entry_list', section_id=section_id)
            except Exception as e:
                from django.contrib import messages
                messages.error(request, f'Error creating entry: {e}')

    from sms.models import Teacher, BranchUser

    # Get user IDs for this school's BranchUsers
    school_user_ids = BranchUser.objects.filter(
        school_id=school_id, status=True
    ).values_list('user_id', flat=True)

    teachers_qs = Teacher.objects.select_related('teacher').filter(
        teacher_id__in=school_user_ids
    ) if school_user_ids else Teacher.objects.none()

    teachers = teachers_qs.order_by('teacher__username')[:50]

    context = {
        'school_id': school_id,
        'section': section,
        'versions': versions,
        'periods': periods,
        'subjects': subjects,
        'teachers': teachers,
        'profile': profile,
        'weekday_options': _weekday_options(None),
    }
    return render(request, 'timetable/entry_add.html', context)


@login_required
def timetable_builder(request):
    """
    Simple Timetable Builder — one class at a time.

    Pick a class, then choose a subject for each period × working day.
    Teachers are auto-derived from the school's /panel/ subject assignment
    (TeacherSubjectAccess); the grid is saved as weekly TimetableEntry rows
    against the school's published TimetableVersion (auto-created if absent).
    """
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    sections = (
        Section.objects
        .filter(school_id=school_id)
        .select_related('grade')
        .order_by('grade__grade_name', 'section')
    )

    section_id = request.POST.get('section') or request.GET.get('section')
    section = sections.filter(pk=section_id).first() if section_id else None
    if section is None:
        section = sections.first()

    # Working-day columns (weekend bits removed from the school's bitmask).
    weekend_days = _weekend_mask(school_id)
    day_columns = [
        {'name': name, 'bit': bit}
        for name, bit in WEEKDAY_BITS
        if not (weekend_days & bit)
    ]

    if section is None:
        return render(request, 'timetable/timetable_builder.html', {
            'sections': sections,
            'section': None,
            'day_columns': day_columns,
            'rows': [],
        })

    version, version_error = _get_or_create_published_version(school_id, request.user)

    # A grade may run several templates (primary Day plus Morning/Evening
    # extras); let the builder pick which one to fill for this section.
    grade_profiles = _grade_profiles(section)
    profile_id = request.POST.get('profile') or request.GET.get('profile')
    profile = next((p for p in grade_profiles if str(p.id) == profile_id), None)
    if profile is None:
        profile = grade_profiles[0] if grade_profiles else None
    periods = list(profile.periods.filter(period_type='class').order_by('sequence')) if profile else []

    subjects = list(
        Subject.objects.filter(branch_id=school_id, grade=section.grade).order_by('subject')
    )

    # Teacher suggestions from /panel/: (session, teacher, grade, section, subject).
    session = EduSession.objects.filter(status=True).order_by('-year').first()
    tsa_qs = TeacherSubjectAccess.objects.filter(
        status=True, grade=section.grade, subject__in=subjects,
    ).select_related('teacher')
    if session is not None:
        tsa_qs = tsa_qs.filter(session=session)

    subject_teacher_map = {}
    for row in sorted(tsa_qs, key=lambda r: 0 if r.section_id == section.id else 1):
        key = str(row.subject_id)
        if key in subject_teacher_map:
            continue  # section-specific (sorted first) wins
        subject_teacher_map[key] = {
            'id': row.teacher_id,
            'name': row.teacher.get_full_name() or row.teacher.username,
        }

    # ── Save ─────────────────────────────────────────────────────────────────
    if request.method == 'POST':
        if version is None:
            messages.error(request, version_error)
        elif not periods:
            messages.error(request, 'No class periods defined. Add a Schedule Template first (Advanced setup).')
        else:
            # Collect the posted cells first so a teacher clash can block the
            # whole save instead of leaving a half-written grid.
            proposed = []
            missing_teacher = set()
            for period in periods:
                for day in day_columns:
                    subject_id = request.POST.get(f'cell_{period.id}_{day["bit"]}')
                    if not subject_id:
                        continue
                    teacher_info = subject_teacher_map.get(subject_id)
                    if not teacher_info:
                        missing_teacher.add(subject_id)
                        continue
                    proposed.append((period, day, int(subject_id), teacher_info))

            # A teacher can only be in one place at a time: reject any cell that
            # would double-book a teacher already teaching elsewhere in this slot.
            conflicts = []
            for period, day, subject_id, teacher_info in proposed:
                clash = find_clash(
                    version,
                    teacher_id=teacher_info['id'],
                    period=period,
                    days_of_week=day['bit'],
                    period_span=1,
                    exclude_section_id=section.id,
                )
                if clash is not None:
                    conflicts.append((period, day, teacher_info, clash))

            if conflicts:
                for period, day, teacher_info, clash in conflicts:
                    messages.error(
                        request,
                        f"Clash on {day['name']} {period.start_time:%H:%M}–{period.end_time:%H:%M} — "
                        f"{teacher_info['name']} already teaches {clash.section} "
                        f"({clash.period.label or clash.period.sequence}).",
                    )
                messages.error(request, 'Timetable not saved — resolve the clashes above.')
            else:
                # The builder owns the weekly, single-period grid for this
                # section — clear the previous build, then write the posted
                # cells. Multi-period (lab) entries are left untouched.
                TimetableEntry.objects.filter(
                    version=version, section=section, archived_at__isnull=True,
                    days_of_week__isnull=False, period_span=1,
                ).update(archived_at=timezone.now())

                saved = 0
                for period, day, subject_id, teacher_info in proposed:
                    try:
                        TimetableEntry(
                            version=version,
                            section=section,
                            period=period,
                            subject_id=subject_id,
                            teacher_id=teacher_info['id'],
                            recurrence='weekly',
                            days_of_week=day['bit'],
                            period_span=1,
                            created_by=request.user,
                        ).save()
                        saved += 1
                    except Exception as e:
                        messages.error(request, f'Could not save {period.label or period.sequence} on {day["name"]}: {e}')

                messages.success(request, f'Saved timetable for {section} — {saved} period(s) set.')
                if missing_teacher:
                    names = ', '.join(
                        Subject.objects.filter(id__in=missing_teacher).values_list('subject', flat=True)
                    )
                    messages.warning(request, f'Skipped (no teacher assigned in /panel/): {names}.')

            target = f"{reverse('timetable:builder')}?section={section.id}"
            if profile is not None:
                target += f"&profile={profile.id}"
            return redirect(target)

    # ── Build the grid (existing entries → cells) ─────────────────────────────
    existing_map = {}
    if version is not None:
        for entry in TimetableEntry.objects.filter(
            version=version, section=section, archived_at__isnull=True,
            days_of_week__isnull=False,
        ):
            for _name, bit in WEEKDAY_BITS:
                if entry.days_of_week & bit:
                    existing_map[(entry.period_id, bit)] = entry.subject_id

    rows = []
    for period in periods:
        cells = []
        for day in day_columns:
            subject_id = existing_map.get((period.id, day['bit']))
            cells.append({
                'bit': day['bit'],
                'name': day['name'],
                'subject_id': subject_id,
                'teacher_name': subject_teacher_map.get(str(subject_id), {}).get('name', '') if subject_id else '',
            })
        rows.append({'period': period, 'cells': cells})

    context = {
        'school_id': school_id,
        'sections': sections,
        'section': section,
        'day_columns': day_columns,
        'rows': rows,
        'subjects': subjects,
        'subject_teacher_map': subject_teacher_map,
        'version': version,
        'version_error': version_error,
        'profile': profile,
        'grade_profiles': grade_profiles,
    }
    return render(request, 'timetable/timetable_builder.html', context)


@login_required
def exception_list(request):
    """List timetable exceptions for the user's school."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    exceptions = TimetableException.objects.filter(
        school_id=school_id, archived_at__isnull=True
    ).select_related('created_by').order_by('-created_at')

    context = {
        'school_id': school_id,
        'exceptions': exceptions,
    }
    return render(request, 'timetable/exception_list.html', context)


@login_required
def exception_add(request):
    """Create a timetable exception via a guided, plain-language form."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import SchoolGrade

    session = EduSession.objects.filter(status=True).order_by('-year').first()

    grades = list(
        SchoolGrade.objects.filter(school_id=school_id, active=True)
        .order_by('grade_weight', 'grade_name')
    )
    sections = list(
        Section.objects.filter(school_id=school_id)
        .select_related('grade')
        .order_by('grade__grade_weight', 'grade__grade_name', 'section')
    )

    # ── Dependent dropdown data, keyed by grade ──────────────────────────────
    subjects_by_grade = {}
    for subj in Subject.objects.filter(branch_id=school_id, status=True):
        subjects_by_grade.setdefault(subj.grade_id, []).append(
            {'id': subj.id, 'name': subj.subject}
        )

    tsa_qs = TeacherSubjectAccess.objects.filter(
        status=True, grade__school_id=school_id,
    ).select_related('teacher')
    if session is not None:
        tsa_qs = tsa_qs.filter(session=session)

    teachers_by_grade = {}
    subject_teacher = {}
    for row in tsa_qs:
        teachers_by_grade.setdefault(row.grade_id, {})[row.teacher_id] = {
            'id': row.teacher_id,
            'name': row.teacher.get_full_name() or row.teacher.username,
        }
        subject_teacher.setdefault(row.grade_id, {}).setdefault(
            str(row.subject_id), row.teacher_id
        )

    grade_data = {}
    for grade in grades:
        grade_data[str(grade.id)] = {
            'periods': [
                {
                    'id': p.id,
                    'label': p.label or f'Period {p.sequence}',
                    'time': f'{p.start_time:%H:%M}–{p.end_time:%H:%M}',
                }
                for p in _periods_for_grade(school_id, grade.id)
            ],
            'subjects': subjects_by_grade.get(grade.id, []),
            'teachers': list(teachers_by_grade.get(grade.id, {}).values()),
            'subject_teachers': subject_teacher.get(grade.id, {}),
        }

    if request.method == 'POST':
        kind = (request.POST.get('kind') or '').strip()
        scope = request.POST.get('scope', 'section')
        target = request.POST.get('scope_id') or None
        date_from = (request.POST.get('date_from') or '').strip()
        date_to = (request.POST.get('date_to') or '').strip() or date_from
        period_id = request.POST.get('period_id') or None
        subject_id = request.POST.get('subject_id') or None
        teacher_id = request.POST.get('teacher_id') or None
        room_id = request.POST.get('room_id') or None
        reason = (request.POST.get('reason') or '').strip()
        days_mask = _parse_bitmask(request, 'days')

        scope_id = school_id
        if scope != 'school' and (target or '').isdigit():
            scope_id = int(target)

        if not kind or not date_from or not reason:
            messages.error(request, 'Choose an action, a date, and give a reason.')
        elif kind != 'whole_day' and not period_id:
            messages.error(request, 'Choose the class period this exception applies to.')
        elif session is None:
            messages.error(request, 'No active academic session found.')
        else:
            try:
                TimetableException(
                    school_id=school_id,
                    academic_year_id=session.id,
                    date_from=date_from,
                    date_to=date_to,
                    kind=kind,
                    scope=scope,
                    scope_id=scope_id,
                    period_id=int(period_id) if period_id else None,
                    subject_id=int(subject_id) if subject_id else None,
                    teacher_id=int(teacher_id) if teacher_id else None,
                    room_id=int(room_id) if room_id else None,
                    reason=reason,
                    days_of_week=(days_mask or None),
                    created_by=request.user,
                ).save()
                messages.success(request, 'Exception created.')
                return redirect('timetable:exception_list')
            except Exception as e:
                messages.error(request, f'Error creating exception: {e}')

    context = {
        'school_id': school_id,
        'current_session': session,
        'grades': grades,
        'sections': sections,
        'weekday_options': _weekday_options(0),
        # JSON payloads consumed by the form's dependent dropdowns.
        'grades_json': [{'id': g.id, 'name': g.grade_name} for g in grades],
        'sections_json': [
            {'id': s.id, 'name': f'{s.grade.grade_name} · {s.section}', 'grade_id': s.grade_id}
            for s in sections
        ],
        'grade_data_json': grade_data,
    }
    return render(request, 'timetable/exception_add.html', context)


@login_required
def period_add(request, profile_id):
    """Add a period (time slot) to a schedule profile."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    profile = get_object_or_404(ScheduleProfile, pk=profile_id, school_id=school_id)

    if request.method == 'POST':
        label = (request.POST.get('label') or '').strip()
        sequence = int(request.POST.get('sequence') or 0)
        shift_id = request.POST.get('shift')
        start_time = request.POST.get('start_time')
        end_time = request.POST.get('end_time')
        period_type = request.POST.get('period_type', 'class')

        if not start_time or not end_time:
            messages.error(request, 'Start and end time are required.')
        else:
            try:
                # Shift is inherited from the template unless overridden.
                shift = profile.shift
                if shift_id:
                    shift = Shift.objects.filter(pk=shift_id, school_id=school_id).first()
                ScheduleProfilePeriod.objects.create(
                    profile=profile,
                    sequence=sequence,
                    shift=shift,
                    start_time=start_time,
                    end_time=end_time,
                    period_type=period_type,
                    label=label or f'Period {sequence}',
                )
                messages.success(request, f'Period "{label or sequence}" added to {profile.name}.')
                return redirect('timetable:profile_periods', profile_id=profile_id)
            except Exception as e:
                messages.error(request, f'Error creating period: {e}')

    context = {
        'school_id': school_id,
        'profile': profile,
        'shifts': Shift.objects.filter(school_id=school_id, is_active=True),
    }
    return render(request, 'timetable/period_add.html', context)


@login_required
def holiday_list(request):
    """List whole-day exceptions (holidays) for the user's school."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    holidays = TimetableException.objects.filter(
        school_id=school_id, kind='whole_day', archived_at__isnull=True
    ).select_related('created_by').order_by('-date_from')

    context = {
        'school_id': school_id,
        'holidays': holidays,
    }
    return render(request, 'timetable/holiday_list.html', context)


@login_required
def holiday_add(request):
    """Create a whole-day holiday exception for the school."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import EduSession

    current_session = EduSession.objects.filter(status=True).order_by('-year').first()

    if request.method == 'POST':
        date_from = request.POST.get('date_from')
        date_to = request.POST.get('date_to')
        reason = request.POST.get('reason', '').strip()
        scope = request.POST.get('scope', 'school')
        scope_id = request.POST.get('scope_id') or school_id

        if not date_from or not date_to or not reason:
            from django.contrib import messages
            messages.error(request, 'Date range and reason are required.')
        else:
            try:
                exc = TimetableException(
                    school_id=school_id,
                    academic_year_id=current_session.id if current_session else 1,
                    date_from=date_from,
                    date_to=date_to,
                    kind='whole_day',
                    scope=scope,
                    scope_id=int(scope_id),
                    reason=reason,
                    days_of_week=None,
                    created_by=request.user,
                )
                exc.save()
                from django.contrib import messages
                messages.success(request, f'Holiday "{reason}" created.')
                return redirect('timetable:holiday_list')
            except Exception as e:
                from django.contrib import messages
                messages.error(request, f'Error creating holiday: {e}')

    from sms.models import Section
    sections = Section.objects.filter(school_id=school_id)

    context = {
        'school_id': school_id,
        'sections': sections,
        'current_session': current_session,
    }
    return render(request, 'timetable/holiday_add.html', context)


@login_required
def substitutions(request):
    """Assign covering teachers to the classes of absent staff for a given day.

    Reads today's absences from the HRMS module, resolves which classes those
    teachers would have taught, and lists the teachers who are free ("leisure")
    at each of those time slots so an admin can assign a substitute.
    """
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    import nepali_datetime
    from sms.models import BranchUser
    from hrms.models import StaffAttendance

    session = EduSession.objects.filter(status=True).order_by('-year').first()

    # Selected day (AD).
    selected_ad = timezone.now().date()
    raw_date = request.GET.get('date') or request.POST.get('date')
    if raw_date:
        try:
            selected_ad = datetime.date.fromisoformat(raw_date)
        except ValueError:
            pass
    day_bs_date = nepali_datetime.date.from_datetime_date(selected_ad)
    day_bs_str = f"{day_bs_date.year:04d}-{day_bs_date.month:02d}-{day_bs_date.day:02d}"

    # Staff of the school (deduped).
    staff = {}
    for bu in (BranchUser.objects.filter(school_id=school_id, status=True)
               .select_related('user').order_by('user__first_name', 'user__username')):
        if bu.user_id and bu.user_id not in staff:
            staff[bu.user_id] = bu.user

    # Absent / on-leave staff for the day (source of truth: HRMS).
    # Only staff linked to a login account (teachers) can cover classes, so
    # non-teaching staff (user is NULL) are excluded.
    absent_ids = set(
        StaffAttendance.objects
        .filter(school_id=school_id, date=selected_ad,
                status__in=StaffAttendance.UNAVAILABLE_STATUSES,
                staff__user__isnull=False)
        .values_list('staff__user_id', flat=True)
    )
    absent_teachers = [staff[i] for i in absent_ids if i in staff]

    # ── Handle an assignment POST ─────────────────────────────────────────────
    if request.method == 'POST' and session is not None:
        section_id = request.POST.get('section_id')
        period_id = request.POST.get('period_id')
        absent_id = request.POST.get('absent_teacher_id')
        substitute_id = request.POST.get('substitute_teacher_id')
        subject_id = request.POST.get('subject_id') or None
        reason = (request.POST.get('reason') or '').strip()
        if not (section_id and period_id and absent_id and substitute_id):
            messages.error(request, 'Choose a covering teacher before saving.')
        elif absent_id == substitute_id:
            messages.error(request, 'The covering teacher must differ from the absent teacher.')
        else:
            try:
                Substitution.objects.update_or_create(
                    school_id=school_id, date=day_bs_str,
                    section_id=section_id, period_id=period_id,
                    defaults={
                        'academic_year': session,
                        'subject_id': subject_id,
                        'absent_teacher_id': absent_id,
                        'substitute_teacher_id': substitute_id,
                        'reason': reason,
                        'created_by': request.user,
                    },
                )
                messages.success(request, 'Substitution saved.')
            except Exception as e:
                messages.error(request, f'Could not save substitution: {e}')
        return redirect(f"{reverse('timetable:substitutions')}?date={selected_ad.isoformat()}")

    # ── Occupancy + the absent teachers' classes for the day ──────────────────
    occupancy = {}   # teacher_id -> [(start, end), ...]
    classes = []
    sections = list(Section.objects.filter(school_id=school_id).select_related('grade'))
    for sec in sections:
        try:
            periods, _errors = resolve(school_id, sec.id, day_bs_date)
        except Exception:
            periods = []
        for p in periods:
            if p.teacher_id:
                occupancy.setdefault(p.teacher_id, []).append((p.start_time, p.end_time))
            if p.teacher_id in absent_ids:
                classes.append({
                    'section': sec,
                    'section_label': f"{sec.grade.grade_name} · {sec.section}",
                    'period_id': p.period_id,
                    'subject_id': p.subject_id,
                    'subject_name': _subject_label(p.subject_id),
                    'start_time': p.start_time,
                    'end_time': p.end_time,
                    'absent_teacher': staff.get(p.teacher_id),
                    'absent_teacher_id': p.teacher_id,
                })

    # Existing substitutions for the day, keyed by (section_id, period_id).
    existing = {
        (s.section_id, s.period_id): s
        for s in Substitution.objects
        .filter(school_id=school_id, date_ad=selected_ad)
        .select_related('substitute_teacher')
    }

    def free_teachers(start, end, exclude_ids):
        """Teachers with no overlapping class in [start, end)."""
        out = []
        for uid, user in staff.items():
            if uid in exclude_ids:
                continue
            if not any(s < end and e > start for (s, e) in occupancy.get(uid, [])):
                out.append(user)
        return out

    for c in classes:
        exclude = set(absent_ids)
        exclude.add(c['absent_teacher_id'])
        c['free_teachers'] = free_teachers(c['start_time'], c['end_time'], exclude)
        c['existing'] = existing.get((c['section'].id, c['period_id']))

    classes.sort(key=lambda c: (c['start_time'], c['section_label']))

    context = {
        'school_id': school_id,
        'current_session': session,
        'day_ad': selected_ad.isoformat(),
        'day_bs_str': day_bs_str,
        'day_weekday_name': selected_ad.strftime('%A'),
        'is_today': selected_ad == timezone.now().date(),
        'prev_url': '?date=' + (selected_ad - datetime.timedelta(days=1)).isoformat(),
        'next_url': '?date=' + (selected_ad + datetime.timedelta(days=1)).isoformat(),
        'today_url': '?',
        'absent_teachers': absent_teachers,
        'classes': classes,
        'staff_total': len(staff),
    }
    return render(request, 'timetable/substitutions.html', context)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _subject_label(subject_id):
    """Return the subject's display name for a bare subject id."""
    if not subject_id:
        return ''
    return Subject.objects.filter(pk=subject_id).values_list('subject', flat=True).first() or ''


def _resolve_week_start(request) -> datetime.date:
    """Return the Sunday that starts the week for ?week= (BS 'YYYY-MM-DD').

    Falls back to the current week's Sunday if the param is missing or invalid.
    The Nepali week runs Sunday → Saturday.
    """
    week_bs = request.GET.get('week')
    if week_bs:
        try:
            import nepali_datetime
            y, m, d = (int(p) for p in week_bs.split('-'))
            bs_date = nepali_datetime.date(y, m, d)
            ad_date = bs_date.to_datetime_date()
            # Roll back to Sunday (weekday(): Mon=0 … Sun=6).
            return ad_date - datetime.timedelta(days=(ad_date.weekday() + 1) % 7)
        except (ValueError, TypeError):
            pass
    today = timezone.now().date()
    return today - datetime.timedelta(days=(today.weekday() + 1) % 7)


def _bs_offset(ad_date: datetime.date, days: int) -> str:
    """Return BS string for ad_date + days offset (for prev/next week links)."""
    import nepali_datetime
    target = ad_date + datetime.timedelta(days=days)
    bs = nepali_datetime.date.from_datetime_date(target)
    return f"{bs.year:04d}-{bs.month:02d}-{bs.day:02d}"


def _weekend_mask(school_id) -> int:
    """Weekend-day bitmask from the school's timetable settings (default Sunday)."""
    if not school_id:
        return 64
    obj = TimetableSchoolSettings.objects.filter(school_id=school_id).first()
    if obj is not None:
        return obj.weekend_days
    return 64


def _build_days(week_start_ad: datetime.date, weekend_days: int = 64) -> list:
    """
    Build day header info for the working days of the (Sunday-anchored) week.

    Days flagged as weekend in the school's bitmask are omitted, so the grid
    only shows teaching days. Each entry carries its `offset` from the week
    start so cells can be aligned with the resolved grid.
    """
    import nepali_datetime
    days = []
    for offset in range(7):  # Sun..Sat
        day_ad = week_start_ad + datetime.timedelta(days=offset)
        if weekend_days & (1 << day_ad.weekday()):
            continue
        bs = nepali_datetime.date.from_datetime_date(day_ad)
        days.append({
            'offset': offset,
            'ad': day_ad,
            'bs': f"{bs.year:04d}-{bs.month:02d}-{bs.day:02d}",
            'name': day_ad.strftime('%a'),
        })
    return days


def _grade_profiles(section: Section):
    """
    All schedule templates a section's grade runs.

    A grade maps to one or more ScheduleProfiles (GradeScheduleProfile): one
    ``is_primary`` (its full day) plus extras (e.g. Class 9/10 also attend a
    Morning and an Evening shift). Primary is listed first. When a grade has no
    mapping, the school's first active profile is returned as a fallback so the
    grid still renders. Returns [] when the school has no active profile.
    """
    links = list(
        GradeScheduleProfile.objects
        .filter(school_id=section.school_id, grade_id=section.grade_id,
                profile__is_active=True)
        .select_related('profile')
        .order_by('-is_primary', 'id')
    )
    profiles = [link.profile for link in links]
    if profiles:
        return profiles
    fallback = (
        ScheduleProfile.objects
        .filter(school_id=section.school_id, is_active=True)
        .order_by('id')
        .first()
    )
    return [fallback] if fallback else []


def _get_profile(section: Section):
    """Return a section's primary ScheduleProfile (its main full-day grid)."""
    profiles = _grade_profiles(section)
    return profiles[0] if profiles else None


def _grade_periods(section: Section) -> list:
    """
    Every class period a section follows, across all its templates, ordered
    chronologically (by start time). Lets the week views show a grade's extra
    Morning/Evening slots alongside its main Day schedule.
    """
    periods = []
    for profile in _grade_profiles(section):
        periods.extend(profile.periods.filter(period_type='class'))
    periods.sort(key=lambda p: (p.start_time, p.sequence))
    return periods


def _periods_for_grade(school_id: int, grade_id: int) -> list:
    """Class periods a grade follows (its primary template, else school default)."""
    link = (
        GradeScheduleProfile.objects
        .filter(school_id=school_id, grade_id=grade_id, profile__is_active=True)
        .select_related('profile')
        .order_by('-is_primary', 'id')
        .first()
    )
    profile = link.profile if link else (
        ScheduleProfile.objects
        .filter(school_id=school_id, is_active=True)
        .order_by('id')
        .first()
    )
    if profile is None:
        return []
    return list(profile.periods.filter(period_type='class').order_by('sequence'))


def _get_or_create_published_version(school_id: int, user):
    """
    Return the timetables' live published version, creating a published one if
    the school has none yet (so the Simple Builder can write entries immediately).

    Returns (version, error_message). version is None only when no active
    academic session exists to attach a version to.
    """
    version = (
        TimetableVersion.objects
        .filter(school_id=school_id, status='published')
        .order_by('-effective_from', '-version_no')
        .first()
    )
    if version is not None:
        return version, None

    session = EduSession.objects.filter(status=True).order_by('-year').first()
    if session is None:
        return None, 'No active academic session found — create one before building the timetable.'

    import nepali_datetime
    today = timezone.now().date()
    bs = nepali_datetime.date.from_datetime_date(today)
    bs_str = f"{bs.year:04d}-{bs.month:02d}-{bs.day:02d}"

    last = (
        TimetableVersion.objects
        .filter(school_id=school_id, academic_year=session)
        .order_by('-version_no')
        .first()
    )
    version = TimetableVersion(
        school_id=school_id,
        academic_year=session,
        version_no=(last.version_no + 1) if last else 1,
        effective_from=bs_str,
        status='published',
        published_at=timezone.now(),
        published_by=user,
        created_by=user,
        change_note='Auto-created by Simple Timetable Builder.',
    )
    version.save()
    return version, None


def _compute_span_rowspans(period_list: list, day_offsets: list, week_start_ad: datetime.date) -> dict:
    """
    Compute rowspan for span cells.

    Returns dict keyed by (period_id, date_ad) → rowspan int.
    For a span_group occupying consecutive periods on one day, only the
    first cell (is_span_start) gets the rowspan; continued cells are
    hidden by the template.
    """
    # Build index: (period_id, date_ad) -> cell
    cell_index: dict[tuple[int, datetime.date], dict] = {}
    for row in period_list:
        period = row['period']
        for idx, offset in enumerate(day_offsets):
            day_ad = week_start_ad + datetime.timedelta(days=offset)
            cell = row['cells'][idx]
            if cell:
                cell_index[(period.id, day_ad)] = cell

    rowspans: dict[tuple[int, datetime.date], int] = {}
    for (period_id, day_ad), cell in cell_index.items():
        if cell.get('is_span_start') and cell.get('span_group_id'):
            span_group_id = cell['span_group_id']
            rowspan = 1
            # Count continued cells with same span_group_id on the SAME day,
            # in subsequent period rows (periods are ordered by sequence).
            next_offset = None
            # Find this period's sequence position to know "next" periods.
            # Simpler: iterate all cells with same day_ad and higher period.
            for (pid, d_ad), c in cell_index.items():
                if d_ad == day_ad and c.get('is_span_continued') and c.get('span_group_id') == span_group_id:
                    rowspan += 1
            rowspans[(period_id, day_ad)] = rowspan
    return rowspans


def _exceptions_in_week(school_id: int, section_id: int, week_start_ad: datetime.date):
    """List exceptions affecting this section in the week, for 'Changes this week'."""
    from .services import _ad_to_bs
    week_start_bs = _ad_to_bs(week_start_ad)
    week_end_ad = week_start_ad + datetime.timedelta(days=6)
    week_end_bs = _ad_to_bs(week_end_ad)

    return list(
        TimetableException.objects
        .filter(
            school_id=school_id,
            archived_at__isnull=True,
            locked_at__isnull=True,
            date_from__lte=week_end_bs,
            date_to__gte=week_start_bs,
        )
        .filter(scope='section', scope_id=section_id)
        .select_related('created_by')
        .order_by('date_from', 'kind')
    )


# ── Shift views (school-defined shifts) ──────────────────────────────────────

@login_required
def shift_list(request):
    """List school-defined shifts."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import SchoolBranch
    school = SchoolBranch.objects.filter(pk=school_id).first()
    shifts = Shift.objects.filter(school_id=school_id).order_by('sort_order', 'id')

    context = {
        'school': school,
        'school_id': school_id,
        'shifts': shifts,
    }
    return render(request, 'timetable/shift_list.html', context)


@login_required
def shift_add(request):
    """Create a school-defined shift (Morning / Day / Evening / custom)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import SchoolBranch
    school = SchoolBranch.objects.filter(pk=school_id).first()

    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        code = (request.POST.get('code') or '').strip().lower()
        start_time = request.POST.get('start_time') or None
        end_time = request.POST.get('end_time') or None
        default_period_duration = int(request.POST.get('default_period_duration') or 40)
        break_after_periods = int(request.POST.get('break_after_periods') or 4)
        break_duration_minutes = int(request.POST.get('break_duration_minutes') or 15)
        sort_order = int(request.POST.get('sort_order') or 0)
        is_active = request.POST.get('is_active') == 'on'

        if not name or not code:
            messages.error(request, 'Shift name and code are required.')
        elif Shift.objects.filter(school_id=school_id, code=code).exists():
            messages.error(request, f'A shift with code "{code}" already exists.')
        else:
            try:
                Shift.objects.create(
                    school_id=school_id,
                    name=name,
                    code=code,
                    start_time=start_time,
                    end_time=end_time,
                    default_period_duration=default_period_duration,
                    break_after_periods=break_after_periods,
                    break_duration_minutes=break_duration_minutes,
                    sort_order=sort_order,
                    is_active=is_active,
                )
                messages.success(request, f'Shift "{name}" created.')
                return redirect('timetable:shift_list')
            except Exception as e:
                messages.error(request, f'Error creating shift: {e}')

    context = {
        'school': school,
        'school_id': school_id,
        'shift': None,
    }
    return render(request, 'timetable/shift_form.html', context)


@login_required
def shift_edit(request, shift_id):
    """Edit an existing school-defined shift."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import SchoolBranch
    school = SchoolBranch.objects.filter(pk=school_id).first()
    shift = get_object_or_404(Shift, pk=shift_id, school_id=school_id)

    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        code = (request.POST.get('code') or '').strip().lower()
        start_time = request.POST.get('start_time') or None
        end_time = request.POST.get('end_time') or None
        default_period_duration = int(request.POST.get('default_period_duration') or 40)
        break_after_periods = int(request.POST.get('break_after_periods') or 4)
        break_duration_minutes = int(request.POST.get('break_duration_minutes') or 15)
        sort_order = int(request.POST.get('sort_order') or 0)
        is_active = request.POST.get('is_active') == 'on'

        if not name or not code:
            messages.error(request, 'Shift name and code are required.')
        elif Shift.objects.filter(school_id=school_id, code=code).exclude(pk=shift.pk).exists():
            messages.error(request, f'A shift with code "{code}" already exists.')
        else:
            try:
                shift.name = name
                shift.code = code
                shift.start_time = start_time
                shift.end_time = end_time
                shift.default_period_duration = default_period_duration
                shift.break_after_periods = break_after_periods
                shift.break_duration_minutes = break_duration_minutes
                shift.sort_order = sort_order
                shift.is_active = is_active
                shift.save()
                messages.success(request, f'Shift "{name}" updated.')
                return redirect('timetable:shift_list')
            except Exception as e:
                messages.error(request, f'Error updating shift: {e}')

    context = {
        'school': school,
        'school_id': school_id,
        'shift': shift,
    }
    return render(request, 'timetable/shift_form.html', context)


@login_required
def shift_delete(request, shift_id):
    """Delete a shift (blocked if in use by structures or profile periods)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    shift = get_object_or_404(Shift, pk=shift_id, school_id=school_id)

    if request.method == 'POST':
        in_use = (
            ScheduleProfile.objects.filter(shift=shift).exists()
            or ScheduleProfilePeriod.objects.filter(shift=shift).exists()
        )
        if in_use:
            messages.error(
                request,
                f'Shift "{shift.name}" is in use by schedule templates or periods. '
                'Deactivate it instead of deleting.',
            )
        else:
            name = shift.name
            shift.delete()
            messages.success(request, f'Shift "{name}" deleted.')
    return redirect('timetable:shift_list')


# ── School-Level Timetable Settings Views ────────────────────────────────────

@login_required
def school_settings(request):
    """View school-level timetable settings (shifts, class times, etc.)."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import SchoolBranch
    school = SchoolBranch.objects.filter(pk=school_id).first()

    settings_obj, created = TimetableSchoolSettings.objects.get_or_create(
        school_id=school_id,
        defaults={
            'default_period_duration': 40,
            'break_after_periods': 4,
            'break_duration_minutes': 15,
            'weekend_days': 64,  # Sunday
        }
    )

    shifts = Shift.objects.filter(school_id=school_id).order_by('sort_order', 'id')

    context = {
        'school': school,
        'school_id': school_id,
        'settings': settings_obj,
        'shifts': shifts,
        'weekend_day_options': _weekday_options(settings_obj.weekend_days),
    }
    return render(request, 'timetable/school_settings.html', context)


@login_required
def school_settings_edit(request):
    """Edit school-level timetable settings."""
    school_id = _require_school_admin(request)
    if school_id is None:
        return HttpResponse('Admin access required. <a href="/">Home</a>')

    from sms.models import SchoolBranch
    school = SchoolBranch.objects.filter(pk=school_id).first()

    settings_obj, created = TimetableSchoolSettings.objects.get_or_create(
        school_id=school_id,
        defaults={
            'default_period_duration': 40,
            'break_after_periods': 4,
            'break_duration_minutes': 15,
            'weekend_days': 64,
        }
    )

    if request.method == 'POST':
        default_period_duration = int(request.POST.get('default_period_duration') or 40)
        break_after_periods = int(request.POST.get('break_after_periods') or 4)
        break_duration_minutes = int(request.POST.get('break_duration_minutes') or 15)
        weekend_days = _parse_bitmask(request, 'weekend_days')

        try:
            settings_obj.default_period_duration = default_period_duration
            settings_obj.break_after_periods = break_after_periods
            settings_obj.break_duration_minutes = break_duration_minutes
            settings_obj.weekend_days = weekend_days
            settings_obj.save()
            from django.contrib import messages
            messages.success(request, 'School timetable settings updated.')
            return redirect('timetable:school_settings')
        except Exception as e:
            from django.contrib import messages
            messages.error(request, f'Error updating settings: {e}')

    context = {
        'school': school,
        'school_id': school_id,
        'settings': settings_obj,
        'weekend_day_options': _weekday_options(settings_obj.weekend_days),
    }
    return render(request, 'timetable/school_settings_edit.html', context)
