from collections import defaultdict
from datetime import timedelta
import re

from django.utils import timezone
import nepali_datetime

from .models import (
    AttendanceMonthlyReportDelivery,
    AttendanceMessageTemplate,
    DailyAttendance,
)
from .notifications import (
    _parent_platform_ids,
    _student_group,
    validate_absence_template,
)


def previous_nepali_month(year, month):
    return (year - 1, 12) if month == 1 else (year, month - 1)


def monthly_report_month_for_date(today_ad, timing):
    today_bs = nepali_datetime.date.from_datetime_date(today_ad)
    if timing == 'next_month_start':
        if today_bs.day != 1:
            return None
        return previous_nepali_month(today_bs.year, today_bs.month)

    tomorrow_bs = nepali_datetime.date.from_datetime_date(
        today_ad + timedelta(days=1),
    )
    if (tomorrow_bs.year, tomorrow_bs.month) == (today_bs.year, today_bs.month):
        return None
    return today_bs.year, today_bs.month


def summarize_attendance_records(records, conflict_rule):
    records_by_date = defaultdict(list)
    for record in records:
        records_by_date[record.date].append(record)

    present_days = informed_absent_days = uninformed_absent_days = 0
    for day_records in records_by_date.values():
        general_records = [
            record for record in day_records
            if getattr(record, 'subject_id', None) is None
        ]
        day_records = general_records or day_records
        if general_records:
            is_present = general_records[0].is_present
        elif conflict_rule == 'present_wins':
            is_present = any(record.is_present for record in day_records)
        else:
            is_present = all(record.is_present for record in day_records)

        if is_present:
            present_days += 1
        elif any(
            not record.is_present and record.absent_informed
            for record in day_records
        ):
            informed_absent_days += 1
        else:
            uninformed_absent_days += 1

    total_absent_days = informed_absent_days + uninformed_absent_days
    return {
        'present_days': present_days,
        'total_absent_days': total_absent_days,
        'informed_absent_days': informed_absent_days,
        'uninformed_absent_days': uninformed_absent_days,
    }


def count_school_days(records):
    return len({record.date for record in records})


def render_monthly_attendance_message(template, replacements):
    error = validate_absence_template(
        template.message_template,
        AttendanceMessageTemplate.MONTHLY_REPORT,
    )
    if error:
        raise ValueError(error)
    return re.sub(
        r'\{\{\s*([a-z_]+)\s*\}\}',
        lambda match: str(replacements[match.group(1)]),
        template.message_template,
    )


def _month_ad_range(year, month):
    start_bs = nepali_datetime.date(year, month, 1)
    if month == 12:
        next_start_bs = nepali_datetime.date(year + 1, 1, 1)
    else:
        next_start_bs = nepali_datetime.date(year, month + 1, 1)
    return start_bs.to_datetime_date(), next_start_bs.to_datetime_date() - timedelta(days=1)


def _monthly_replacements(settings_obj, student_session, month_name, year, school_days, summary):
    student = student_session.student
    grade = student_session.grade
    section = student_session.section
    percentage = round(summary['present_days'] / school_days * 100, 1) if school_days else 0
    student_name = student.name
    unrecorded_days = max(
        0,
        school_days - summary['present_days'] - summary['total_absent_days'],
    )
    return {
        'student_name': student_name,
        'students_name': student_name,
        'month_name': f'{month_name} {year}',
        'bs_year': str(year),
        'total_school_days': str(school_days),
        'present_days': str(summary['present_days']),
        'total_absent_days': str(summary['total_absent_days']),
        'absent_days': str(summary['total_absent_days']),
        'unrecorded_days': str(unrecorded_days),
        'informed_absent_days': str(summary['informed_absent_days']),
        'uninformed_absent_days': str(summary['uninformed_absent_days']),
        'attendance_percentage': str(percentage),
        'class_name': f'{grade.grade_name} - {section.section}',
        'school_name': str(settings_obj.school),
    }


def send_monthly_attendance_reports(settings_obj, year, month):
    from sms.models import EduSession, StudentSession
    from sms.hamro import add_user_to_group, send_message_to_thread

    result = {'sent': 0, 'failed': 0, 'skipped': 0, 'warnings': []}
    template = settings_obj.monthly_report_template
    if not template or template.template_type != AttendanceMessageTemplate.MONTHLY_REPORT:
        return {
            **result,
            'warnings': ['No valid monthly attendance message template is selected.'],
        }

    notify_push = settings_obj.notify_push
    notify_group = settings_obj.notify_student_group
    notify_channel = settings_obj.notify_student_channel
    if not (notify_push or notify_group or notify_channel):
        result['warnings'].append(
            'Monthly report is enabled, but no HamroApp parent notification channel is selected.',
        )
        return result

    start_ad, end_ad = _month_ad_range(year, month)
    from attendance.views import NEPALI_MONTHS

    month_name = dict(NEPALI_MONTHS).get(month)
    if not month_name:
        raise ValueError(f'Invalid BS month: {month}')

    sessions = EduSession.objects.filter(
        status=True,
        studentsession__student__school=settings_obj.school,
        studentsession__status=True,
    ).distinct()
    if not sessions.exists():
        result['warnings'].append(
            'No active student sessions are configured for monthly attendance reports.',
        )
        return result
    for session in sessions:
        student_sessions = list(
            StudentSession.objects.filter(
                session=session,
                student__school=settings_obj.school,
                student__status=True,
                status=True,
                grade__active=True,
            )
            .select_related('student', 'grade', 'section')
            .order_by('grade_id', 'section_id', 'student__name')
        )
        grouped_student_sessions = defaultdict(list)
        for student_session in student_sessions:
            grouped_student_sessions[
                (student_session.grade_id, student_session.section_id)
            ].append(student_session)

        students = [item.student for item in student_sessions]
        parent_ids = _parent_platform_ids(students, settings_obj.school)

        for (grade_id, section_id), class_students in grouped_student_sessions.items():
            records = list(
                DailyAttendance.objects.filter(
                    school=settings_obj.school,
                    session=session,
                    grade_id=grade_id,
                    section_id=section_id,
                    date__range=(start_ad, end_ad),
                ).select_related('reg_no', 'subject')
                .order_by('date', 'pk')
            )
            class_school_days = count_school_days(records)
            if not class_school_days:
                result['skipped'] += len(class_students)
                continue
            records_by_student = defaultdict(list)
            for record in records:
                records_by_student[record.reg_no_id].append(record)

            for student_session in class_students:
                student = student_session.student
                delivery, _ = AttendanceMonthlyReportDelivery.objects.get_or_create(
                    school=settings_obj.school,
                    student=student,
                    session=session,
                    report_year=year,
                    report_month=month,
                    defaults={'content': ''},
                )
                if delivery.status == AttendanceMonthlyReportDelivery.SENT:
                    result['skipped'] += 1
                    continue

                summary = summarize_attendance_records(
                    records_by_student.get(student.reg_no, []),
                    settings_obj.subject_conflict_rule,
                )
                replacements = _monthly_replacements(
                    settings_obj,
                    student_session,
                    month_name,
                    year,
                    class_school_days,
                    summary,
                )
                try:
                    body = render_monthly_attendance_message(template, replacements)
                except ValueError as error:
                    result['failed'] += 1
                    result['warnings'].append(
                        f'Invalid monthly template for {student.name}: {error}',
                    )
                    delivery.content = ''
                    delivery.status = AttendanceMonthlyReportDelivery.FAILED
                    delivery.save(update_fields=['content', 'status', 'updated_at'])
                    continue

                parent_ids_for_student = parent_ids.get(student.pk, set())
                if not parent_ids_for_student:
                    result['failed'] += 1
                    result['warnings'].append(
                        f'No registered HamroApp parent found for {student.name}.',
                    )
                    delivery.content = body
                    delivery.status = AttendanceMonthlyReportDelivery.FAILED
                    delivery.save(update_fields=['content', 'status', 'updated_at'])
                    continue

                group = _student_group(
                    student,
                    session,
                    settings_obj.school,
                    create=notify_push or notify_group,
                )
                if not group or not group.external_id:
                    result['failed'] += 1
                    result['warnings'].append(
                        f'No HamroApp parent group is available for {student.name}.',
                    )
                    delivery.content = body
                    delivery.status = AttendanceMonthlyReportDelivery.FAILED
                    delivery.save(update_fields=['content', 'status', 'updated_at'])
                    continue

                group_type_selected = (
                    (group.is_broadcast and notify_channel)
                    or (not group.is_broadcast and notify_group)
                )
                if not (notify_push or group_type_selected):
                    result['failed'] += 1
                    result['warnings'].append(
                        f'The configured group type does not match the selected monthly channel for {student.name}.',
                    )
                    delivery.content = body
                    delivery.status = AttendanceMonthlyReportDelivery.FAILED
                    delivery.save(update_fields=['content', 'status', 'updated_at'])
                    continue

                for parent_id in parent_ids_for_student:
                    if not add_user_to_group(
                        parent_id, group.external_id, school=settings_obj.school,
                    ):
                        result['warnings'].append(
                            f'Could not add parent {parent_id} to {student.name} monthly group.',
                        )

                message_id = send_message_to_thread(
                    group.external_id, body, school=settings_obj.school,
                )
                delivery.content = body
                delivery.hamro_message_id = message_id
                delivery.status = (
                    AttendanceMonthlyReportDelivery.SENT
                    if message_id else AttendanceMonthlyReportDelivery.FAILED
                )
                delivery.sent_at = timezone.now() if message_id else None
                delivery.save(
                    update_fields=[
                        'content', 'hamro_message_id', 'status', 'sent_at',
                        'updated_at',
                    ],
                )
                if message_id:
                    result['sent'] += 1
                else:
                    result['failed'] += 1
                    result['warnings'].append(
                        f'Could not send monthly attendance message for {student.name}.',
                    )
    return result
