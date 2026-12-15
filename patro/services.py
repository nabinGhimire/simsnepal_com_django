"""patro.services — pure resolver helpers for the school calendar.

These functions answer a single question for the rest of the system:
*is a given class on holiday on a given day?* They read ``CalendarEvent``
rows (only those with ``affects_attendance=True``) and apply the
include / exclude scope rule. No writes, no side effects.
"""

from __future__ import annotations

import datetime

from .models import CalendarEvent


def _scope_matches(scope_grade_id, scope_section_id, grade_id, section_id):
    """True when a scope row covers the (grade_id, section_id) class."""
    if scope_grade_id is not None and scope_grade_id != grade_id:
        return False
    if scope_section_id is not None and scope_section_id != section_id:
        return False
    return True


def _rule_from_event(event):
    """Return a compact rule dict for one event (scopes must be prefetched)."""
    includes, excludes = [], []
    for scope in event.scopes.all():
        target = excludes if scope.relation == 'exclude' else includes
        target.append((scope.grade_id, scope.section_id))
    return {
        'applies_to_all': event.applies_to_all,
        'includes': includes,
        'excludes': excludes,
    }


def _rule_is_holiday(rule, grade_id, section_id):
    for g, s in rule['excludes']:
        if _scope_matches(g, s, grade_id, section_id):
            return False
    if rule['applies_to_all']:
        return True
    return any(_scope_matches(g, s, grade_id, section_id) for g, s in rule['includes'])


def holiday_rules_on(school, ad_date):
    """Rules for attendance-affecting events active on ``ad_date``.

    The returned list can be reused to test many classes cheaply via
    :func:`scope_is_holiday`.
    """
    if not school:
        return []
    bit = 1 << ad_date.weekday()
    events = (
        CalendarEvent.objects
        .filter(
            school=school, is_active=True, affects_attendance=True,
            date_from__lte=ad_date, date_to__gte=ad_date,
        )
        .prefetch_related('scopes')
    )
    return [_rule_from_event(ev) for ev in events if ev.days_of_week & bit]


def scope_is_holiday(rules, grade_id, section_id):
    """True if any rule in ``rules`` puts the class on holiday."""
    return any(_rule_is_holiday(rule, grade_id, section_id) for rule in rules)


def holiday_for_class(school, ad_date, grade_id, section_id):
    """Convenience single-shot check for one class on one day."""
    return scope_is_holiday(holiday_rules_on(school, ad_date), grade_id, section_id)


def holiday_dates_for(school, grade_id, section_id, start_ad=None, end_ad=None):
    """Set of AD dates on which (grade_id, section_id) is on holiday.

    ``grade_id``/``section_id`` may be ``None`` for a school-wide aggregate,
    in which case only events that apply to everyone match.
    """
    if not school:
        return set()

    qs = CalendarEvent.objects.filter(school=school, is_active=True, affects_attendance=True)
    if start_ad is not None:
        qs = qs.filter(date_to__gte=start_ad)
    if end_ad is not None:
        qs = qs.filter(date_from__lte=end_ad)

    dates = set()
    for event in qs.prefetch_related('scopes'):
        rule = _rule_from_event(event)
        if not _rule_is_holiday(rule, grade_id, section_id):
            continue
        day = event.date_from
        end = event.date_to
        if start_ad is not None and day < start_ad:
            day = start_ad
        if end_ad is not None and end > end_ad:
            end = end_ad
        cur = day
        while cur <= end:
            if event.days_of_week & (1 << cur.weekday()):
                dates.add(cur)
            cur += datetime.timedelta(days=1)
    return dates
