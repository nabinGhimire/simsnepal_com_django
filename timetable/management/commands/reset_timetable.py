"""Reset timetable configuration data (destructive).

Wipes the timetable app back to a clean slate so a school can be configured
from scratch. Deletes, in FK-safe order:

    Substitution            (covering-teacher assignments)
    TimetableEntry          (period assignments)
    TimetableException      (date overrides / holidays)
    TimetableVersion        (published/draft snapshots)
    GradeScheduleProfile    (grade -> schedule template links)
    ScheduleProfilePeriod   (period slots)
    ScheduleProfile         (schedule templates)
    Shift                   (timing bands)
    TimetableSchoolSettings (school-wide defaults)

Usage:
    python manage.py reset_timetable --yes                 # all schools
    python manage.py reset_timetable --school 12 --yes     # one school only

Without --yes the command refuses to run.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from timetable.models import (
    GradeScheduleProfile,
    ScheduleProfile,
    ScheduleProfilePeriod,
    Shift,
    Substitution,
    TimetableEntry,
    TimetableException,
    TimetableSchoolSettings,
    TimetableVersion,
)


class Command(BaseCommand):
    help = 'Delete timetable configuration data (shifts, templates, versions, entries, exceptions).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--school', type=int, default=None,
            help='Limit the reset to a single school id (default: all schools).',
        )
        parser.add_argument(
            '--yes', action='store_true',
            help='Confirm the destructive reset.',
        )

    def handle(self, *args, **options):
        school = options['school']
        if not options['yes']:
            self.stderr.write(self.style.ERROR(
                'Refusing to run without --yes. '
                'This permanently deletes timetable data.'
            ))
            return

        def scoped(manager, field='school_id'):
            return manager.filter(**{field: school}) if school else manager

        # Order matters: children before parents (PROTECT FKs).
        steps = [
            ('Substitution', scoped(Substitution.objects.all())),
            ('TimetableEntry', scoped(TimetableEntry.objects.all(), 'section__school_id')),
            ('TimetableException', scoped(TimetableException.objects.all())),
            ('TimetableVersion', scoped(TimetableVersion.objects.all())),
            ('GradeScheduleProfile', scoped(GradeScheduleProfile.objects.all())),
            ('ScheduleProfilePeriod', scoped(ScheduleProfilePeriod.objects.all(), 'profile__school_id')),
            ('ScheduleProfile', scoped(ScheduleProfile.objects.all())),
            ('Shift', scoped(Shift.objects.all())),
            ('TimetableSchoolSettings', scoped(TimetableSchoolSettings.objects.all())),
        ]

        scope_label = f'school {school}' if school else 'ALL schools'
        self.stdout.write(f'Resetting timetable data for {scope_label}...')

        deleted_total = 0
        with transaction.atomic():
            for name, qs in steps:
                count = qs.count()
                qs.delete()
                deleted_total += count
                self.stdout.write(f'  deleted {count:>6}  {name}')

        self.stdout.write(self.style.SUCCESS(
            f'Done. {deleted_total} row(s) removed for {scope_label}.'
        ))
