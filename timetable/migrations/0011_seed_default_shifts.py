from django.db import migrations


# Standard starter shifts, mirroring the previous hardcoded morning/day/evening
# defaults. Schools can edit or delete any they don't use.
DEFAULT_SHIFTS = [
    # code,      name,       start,   end,     sort
    ('morning',  'Morning',  '06:00', '09:00', 1),
    ('day',      'Day',      '10:00', '15:20', 2),
    ('evening',  'Evening',  '17:00', '19:00', 3),
]


def seed_default_shifts(apps, schema_editor):
    SchoolBranch = apps.get_model('sms', 'SchoolBranch')
    Shift = apps.get_model('timetable', 'Shift')
    Settings = apps.get_model('timetable', 'TimetableSchoolSettings')

    settings_by_school = {
        s.school_id: s for s in Settings.objects.all()
    }

    rows = []
    for school in SchoolBranch.objects.all():
        cfg = settings_by_school.get(school.id)
        duration = cfg.default_period_duration if cfg else 40
        break_after = cfg.break_after_periods if cfg else 4
        break_dur = cfg.break_duration_minutes if cfg else 15

        for code, name, start, end, sort in DEFAULT_SHIFTS:
            rows.append(Shift(
                school_id=school.id,
                code=code,
                name=name,
                start_time=start,
                end_time=end,
                default_period_duration=duration,
                break_after_periods=break_after,
                break_duration_minutes=break_dur,
                sort_order=sort,
                is_active=True,
            ))

    Shift.objects.bulk_create(rows, ignore_conflicts=True)


def remove_default_shifts(apps, schema_editor):
    Shift = apps.get_model('timetable', 'Shift')
    Shift.objects.filter(code__in=[c for c, *_ in DEFAULT_SHIFTS]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('timetable', '0010_remove_timetableschoolsettings_shift_day_end_and_more'),
    ]

    operations = [
        migrations.RunPython(seed_default_shifts, remove_default_shifts),
    ]
