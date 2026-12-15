"""Move attendance holidays into the patro calendar and drop the old model.

``AttendanceHoliday`` rows become ``patro.CalendarEvent`` rows with
``affects_attendance=True``. A school-wide holiday (no grade/section) maps
to ``applies_to_all=True``; a grade/section-scoped holiday maps to an
``include`` scope row on the event.
"""

from django.db import migrations


def holidays_to_patro(apps, schema_editor):
    AttendanceHoliday = apps.get_model('attendance', 'AttendanceHoliday')
    CalendarEvent = apps.get_model('patro', 'CalendarEvent')
    CalendarEventScope = apps.get_model('patro', 'CalendarEventScope')

    for h in AttendanceHoliday.objects.all().iterator():
        applies_to_all = h.grade_id is None and h.section_id is None
        event = CalendarEvent.objects.create(
            school_id=h.school_id,
            session_id=None,
            event_type='holiday',
            title=h.reason or 'Holiday',
            description=None,
            date_from=h.date_from,
            date_to=h.date_to,
            nepali_date_from=h.nepali_date_from,
            nepali_date_to=h.nepali_date_to,
            days_of_week=127,
            applies_to_all=applies_to_all,
            affects_attendance=True,
            is_active=True,
            created_by_id=h.created_by_id,
        )
        if not applies_to_all:
            CalendarEventScope.objects.create(
                event_id=event.id,
                relation='include',
                grade_id=h.grade_id,
                section_id=h.section_id,
            )


def patro_to_holidays(apps, schema_editor):
    AttendanceHoliday = apps.get_model('attendance', 'AttendanceHoliday')
    CalendarEvent = apps.get_model('patro', 'CalendarEvent')

    for ev in CalendarEvent.objects.filter(affects_attendance=True).iterator():
        scope = ev.scopes.filter(relation='include').first()
        AttendanceHoliday.objects.create(
            school_id=ev.school_id,
            grade_id=scope.grade_id if scope else None,
            section_id=scope.section_id if scope else None,
            date_from=ev.date_from,
            date_to=ev.date_to,
            nepali_date_from=ev.nepali_date_from,
            nepali_date_to=ev.nepali_date_to,
            reason=ev.title,
            created_by_id=ev.created_by_id,
        )


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0004_attendanceholiday'),
        ('patro', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(holidays_to_patro, patro_to_holidays),
        migrations.DeleteModel(name='AttendanceHoliday'),
    ]
