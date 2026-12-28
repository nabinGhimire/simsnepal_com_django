import logging
import re

from sms.models import (
    BroadcastMessage, Group, ParentMessageLog, StudentParentGroup,
)

logger = logging.getLogger(__name__)
_PLACEHOLDER_PATTERN = re.compile(r'\{\{\s*([a-z_]+)\s*\}\}')
_SUPPORTED_PLACEHOLDERS_BY_TYPE = {
    'daily_absence': {
        'student_name', 'students_name', 'absent_days', 'attendance_date',
    },
    'consecutive_absence': {
        'student_name', 'students_name', 'absent_days', 'attendance_date',
    },
    'monthly_report': {
        'student_name', 'students_name', 'month_name', 'bs_year',
        'total_school_days', 'present_days', 'total_absent_days',
        'absent_days', 'unrecorded_days', 'informed_absent_days',
        'uninformed_absent_days',
        'attendance_percentage', 'class_name', 'school_name',
    },
}


def validate_absence_template(message_template, template_type):
    if not message_template or not message_template.strip():
        return 'Message template cannot be empty.'

    placeholders = _PLACEHOLDER_PATTERN.findall(message_template)
    unmatched_text = _PLACEHOLDER_PATTERN.sub('', message_template)
    if '{{' in unmatched_text or '}}' in unmatched_text:
        return 'Template contains an invalid placeholder.'
    supported_placeholders = _SUPPORTED_PLACEHOLDERS_BY_TYPE.get(template_type)
    if supported_placeholders is None:
        return 'Select a valid attendance message template type.'
    unsupported = set(placeholders) - supported_placeholders
    if unsupported:
        return f"Unsupported template placeholder(s): {', '.join(sorted(unsupported))}."
    if not {'student_name', 'students_name'}.intersection(placeholders):
        return 'Template must include {{student_name}}.'
    if (
        template_type == 'consecutive_absence'
        and 'absent_days' not in placeholders
    ):
        return 'Consecutive-absence templates must include {{absent_days}}.'
    if template_type == 'monthly_report' and 'month_name' not in placeholders:
        return 'Monthly-report templates must include {{month_name}}.'
    return None


def _consecutive_absence_days(attendance):
    from .models import DailyAttendance

    if attendance.is_present:
        return 0

    previous_records = DailyAttendance.objects.filter(
        reg_no_id=attendance.reg_no_id,
        school_id=attendance.school_id,
        session_id=attendance.session_id,
        subject__isnull=True,
        date__lt=attendance.date,
    )
    last_present_date = (
        previous_records
        .filter(is_present=True)
        .order_by('-date')
        .values_list('date', flat=True)
        .first()
    )
    previous_absences = previous_records.filter(is_present=False)
    if last_present_date:
        previous_absences = previous_absences.filter(date__gt=last_present_date)
    return previous_absences.count() + 1


def _consecutive_absence_days_for_events(events, school, session):
    from .models import DailyAttendance

    absent_events = [
        event for event in events
        if not event['attendance'].is_present
    ]
    if not absent_events:
        return {}

    attendance_date = absent_events[0]['attendance'].date
    reg_nos = {
        event['attendance'].reg_no_id
        for event in absent_events
    }
    counts = {reg_no: 1 for reg_no in reg_nos}
    ended_streaks = set()
    history = (
        DailyAttendance.objects.filter(
            reg_no_id__in=reg_nos,
            school=school,
            session=session,
            subject__isnull=True,
            date__lt=attendance_date,
        )
        .order_by('reg_no_id', '-date')
        .values_list('reg_no_id', 'is_present')
    )
    for reg_no, is_present in history:
        if reg_no in ended_streaks:
            continue
        if is_present:
            ended_streaks.add(reg_no)
        else:
            counts[reg_no] += 1
    return counts


def _should_notify(settings_obj, event):
    attendance = event['attendance']
    previous_status = event['previous_status']
    changed = previous_status is not None and previous_status != attendance.is_present
    is_absent = not attendance.is_present

    if not is_absent:
        return changed and settings_obj.notify_on_manual_change

    absence_trigger = settings_obj.notify_on_absent and previous_status is None
    late_absence_trigger = (
        settings_obj.notify_on_late_absence and previous_status is True
    )
    manual_change_trigger = changed and settings_obj.notify_on_manual_change
    if not (absence_trigger or late_absence_trigger or manual_change_trigger):
        return False

    if (absence_trigger or late_absence_trigger) and settings_obj.notify_consecutive_only:
        absent_days = event.get('consecutive_absence_days')
        if absent_days is None:
            absent_days = _consecutive_absence_days(attendance)
        if (
            absent_days < max(1, settings_obj.consecutive_absence_threshold)
            and not manual_change_trigger
        ):
            return False

    return True


def _attendance_message(
        attendance, grade, section, nepali_date, settings_obj, absent_days):
    if not attendance.is_present:
        daily_template = getattr(settings_obj, 'daily_absence_template', None)
        consecutive_template = getattr(
            settings_obj, 'consecutive_absence_template', None,
        )
        threshold = max(1, settings_obj.consecutive_absence_threshold)
        is_unreported = not getattr(attendance, 'absent_informed', False)
        template = (
            consecutive_template
            if is_unreported and absent_days >= threshold
            else daily_template
        )
        if template:
            template_type = getattr(
                template,
                'template_type',
                'consecutive_absence' if template is consecutive_template else 'daily_absence',
            )
            validation_error = validate_absence_template(
                template.message_template, template_type,
            )
            if validation_error:
                raise ValueError(validation_error)
            student_name = attendance.reg_no.name
            replacements = {
                'student_name': student_name,
                'students_name': student_name,
                'absent_days': str(absent_days),
                'attendance_date': nepali_date,
            }
            return _PLACEHOLDER_PATTERN.sub(
                lambda match: replacements[match.group(1)],
                template.message_template,
            )

    status = 'Absent' if not attendance.is_present else 'Present'
    return (
        f"Attendance update for {attendance.reg_no.name}\n"
        f"{grade.grade_name} - {section.section}, {nepali_date} BS\n"
        f"Status: {status}"
    )


def _student_group(student, session, school, *, create):
    link = (
        StudentParentGroup.objects
        .select_related('group')
        .filter(student=student, group__school=school)
        .first()
    )
    if link and link.group.external_id:
        return link.group
    if not create:
        return None

    from sms.hamro import ensure_student_parent_group

    group_name = f"{student.reg_no}_{student.name.replace(' ', '')}"
    group = ensure_student_parent_group(
        group_name,
        session.id,
        school=school,
        description=f"Parents group for {student.name}",
    )
    if group:
        StudentParentGroup.objects.update_or_create(
            student=student,
            defaults={
                'group': group,
                'description': f"Parents group for {student.name}",
            },
        )
    return group


def _parent_platform_ids(students, school):
    from panel.platform_sync import get_platform_users_map, normalize_lookup_key
    from sms.hamro import format_phone

    contacts_by_student = {}
    emails, phones = set(), set()
    for student in students:
        contacts = []
        for email in (student.fathers_email, student.mothers_email, student.guardian_email):
            if email:
                contacts.append(('email', email))
                emails.add(email)
        for phone in (student.fathers_phone, student.mothers_phone, student.guardian_phone):
            if phone:
                formatted = format_phone(str(phone))
                contacts.append(('phone', formatted))
                phones.add(formatted)
        contacts_by_student[student.pk] = contacts

    users_map = get_platform_users_map(list(emails), list(phones), school=school)
    parent_ids_by_student = {}
    for student_id, contacts in contacts_by_student.items():
        parent_ids_by_student[student_id] = {
            users_map[key]
            for kind, value in contacts
            if (key := normalize_lookup_key(value)) in users_map
        }
    return parent_ids_by_student


def send_teacher_attendance_notifications(
        school, session, grade, section, teacher, nepali_date, events):
    """Deliver enabled attendance alerts after the webview saves the records."""
    from .models import AttendanceSettings

    settings_obj = AttendanceSettings.objects.filter(school=school).first()
    if not settings_obj:
        return {'sent': 0, 'failed': 0, 'warnings': []}

    use_absence_count = (
        settings_obj.notify_consecutive_only
        or getattr(settings_obj, 'daily_absence_template_id', None)
        or getattr(settings_obj, 'daily_absence_template', None)
        or getattr(settings_obj, 'consecutive_absence_template_id', None)
        or getattr(settings_obj, 'consecutive_absence_template', None)
    )
    absent_days_by_student = (
        _consecutive_absence_days_for_events(events, school, session)
        if use_absence_count else {}
    )
    evaluated_events = []
    for event in events:
        attendance = event['attendance']
        if not attendance.is_present and use_absence_count:
            event = {
                **event,
                'consecutive_absence_days': absent_days_by_student.get(
                    attendance.reg_no_id, 1,
                ),
            }
        evaluated_events.append(event)

    notifications = [
        event for event in evaluated_events
        if _should_notify(settings_obj, event)
    ]
    if not notifications:
        return {'sent': 0, 'failed': 0, 'warnings': []}

    sent = 0
    failed = 0
    warnings = []

    if settings_obj.notify_sms:
        failed += 1
        warnings.append('SMS is enabled, but no SMS gateway is configured.')

    if settings_obj.notify_class_group:
        group = Group.objects.filter(
            school=school,
            session=session,
            grade=grade,
            section=section,
            group_type='class',
        ).first()
        if group and group.external_id:
            from sms.hamro import send_message_to_thread

            class_name = f"{grade.grade_name} - {section.section}"
            body = (
                f"Daily attendance has been recorded for {class_name} "
                f"on {nepali_date} BS. Please check SIMS Parent Attendance "
                f"for your child's details."
            )
            message_id = send_message_to_thread(
                group.external_id, body, school=school,
            )
            BroadcastMessage.objects.create(
                school=school,
                session=session,
                sender=teacher,
                recipient_type='section',
                recipient_name=group.name,
                body=body,
                platform_message_id=message_id,
                status='sent' if message_id else 'failed',
            )
            if message_id:
                sent += 1
            else:
                failed += 1
                warnings.append(f"Could not send attendance message to {group.name}.")
        else:
            failed += 1
            warnings.append('No synced HamroApp class group is configured for this class.')

    use_student_groups = (
        settings_obj.notify_push
        or settings_obj.notify_student_group
        or settings_obj.notify_student_channel
    )
    if use_student_groups:
        students = [event['attendance'].reg_no for event in notifications]
        parent_ids = _parent_platform_ids(students, school)
        from sms.hamro import add_user_to_group, send_message_to_thread

        for event in notifications:
            attendance = event['attendance']
            student = attendance.reg_no
            parent_ids_for_student = parent_ids.get(student.pk, set())
            if not parent_ids_for_student:
                failed += 1
                warnings.append(
                    f"No registered HamroApp parent found for {student.name}."
                )
                continue

            group = _student_group(
                student,
                session,
                school,
                create=settings_obj.notify_push or settings_obj.notify_student_group,
            )
            if not group or not group.external_id:
                failed += 1
                warnings.append(f"No HamroApp parent group is available for {student.name}.")
                continue

            group_type_selected = (
                (group.is_broadcast and settings_obj.notify_student_channel)
                or (not group.is_broadcast and settings_obj.notify_student_group)
            )
            if not (settings_obj.notify_push or group_type_selected):
                failed += 1
                warnings.append(
                    f"The configured student group type does not match the selected channel for {student.name}."
                )
                continue

            for parent_id in parent_ids_for_student:
                if not add_user_to_group(parent_id, group.external_id, school=school):
                    logger.warning(
                        "Could not ensure parent %s is in attendance group %s",
                        parent_id, group.external_id,
                    )

            try:
                absent_days = event.get('consecutive_absence_days')
                if (
                    absent_days is None
                    and not attendance.is_present
                    and (
                        getattr(settings_obj, 'daily_absence_template', None)
                        or getattr(settings_obj, 'consecutive_absence_template', None)
                    )
                ):
                    absent_days = _consecutive_absence_days_for_events(
                        [event], school, session,
                    ).get(attendance.reg_no_id, 1)
                body = _attendance_message(
                    attendance,
                    grade,
                    section,
                    nepali_date,
                    settings_obj,
                    absent_days or 0,
                )
            except ValueError as error:
                failed += 1
                warnings.append(
                    f"Invalid attendance message template for {student.name}: {error}"
                )
                continue
            message_id = send_message_to_thread(
                group.external_id, body, school=school,
            )
            ParentMessageLog.objects.create(
                sender=teacher,
                student=student,
                content=body,
                hamro_message_id=message_id,
                status='SENT' if message_id else 'FAILED',
            )
            if message_id:
                sent += 1
            else:
                failed += 1
                warnings.append(f"Could not send attendance message for {student.name}.")

    return {'sent': sent, 'failed': failed, 'warnings': warnings}
