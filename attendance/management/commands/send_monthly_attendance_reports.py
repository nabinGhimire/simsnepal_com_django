import nepali_datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from attendance.models import AttendanceSettings
from attendance.monthly_notifications import (
    monthly_report_month_for_date,
    send_monthly_attendance_reports,
)


class Command(BaseCommand):
    help = 'Send configured monthly attendance reports to student parent groups.'

    def add_arguments(self, parser):
        parser.add_argument('--year', type=int, help='BS year to report (manual run).')
        parser.add_argument('--month', type=int, help='BS month to report (1-12).')

    def handle(self, *args, **options):
        year = options['year']
        month = options['month']
        if (year is None) != (month is None):
            raise CommandError('Provide both --year and --month for a manual report run.')
        if month is not None:
            try:
                nepali_datetime.date(year, month, 1)
            except ValueError as error:
                raise CommandError(f'Invalid BS year/month: {error}') from error

        today_ad = timezone.localdate()
        totals = {'sent': 0, 'failed': 0, 'skipped': 0}
        warnings = []
        settings_rows = AttendanceSettings.objects.filter(
            send_monthly_report=True,
        ).select_related('school', 'monthly_report_template')

        for settings_obj in settings_rows:
            report_month = (
                (year, month)
                if year is not None
                else monthly_report_month_for_date(
                    today_ad, settings_obj.monthly_report_send_timing,
                )
            )
            if report_month is None:
                continue
            result = send_monthly_attendance_reports(
                settings_obj, report_month[0], report_month[1],
            )
            for key in totals:
                totals[key] += result[key]
            warnings.extend(result['warnings'])

        self.stdout.write(
            self.style.SUCCESS(
                'Monthly attendance reports: '
                f"{totals['sent']} sent, {totals['failed']} failed, "
                f"{totals['skipped']} already sent."
            )
        )
        for warning in warnings:
            self.stderr.write(self.style.WARNING(warning))
