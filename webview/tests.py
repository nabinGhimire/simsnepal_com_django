from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, SimpleTestCase

from sms.models import ResultManagement
from attendance.models import DEFAULT_DAILY_ABSENCE_TEMPLATE
from attendance.monthly_notifications import (
    count_school_days,
    monthly_report_month_for_date,
    render_monthly_attendance_message,
    summarize_attendance_records,
)
from attendance.views import attendance_settings as attendance_settings_view
from attendance.notifications import (
    _attendance_message,
    _should_notify,
    send_teacher_attendance_notifications,
    validate_absence_template,
)
from .views import (
    _is_parent_term_published,
    _parse_marks_input,
    parent_result_detail,
)


def make_attendance_settings(**overrides):
    values = {
        'notify_on_absent': False,
        'notify_on_late_absence': False,
        'notify_on_manual_change': False,
        'notify_consecutive_only': False,
        'consecutive_absence_threshold': 3,
        'notify_sms': False,
        'notify_class_group': False,
        'notify_push': False,
        'notify_student_channel': False,
        'notify_student_group': False,
        'daily_absence_template': None,
        'daily_absence_template_id': None,
        'consecutive_absence_template': None,
        'consecutive_absence_template_id': None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class AttendanceNotificationTests(SimpleTestCase):
    def setUp(self):
        self.attendance = SimpleNamespace(is_present=False)

    def test_initial_absence_uses_absent_trigger(self):
        self.assertTrue(_should_notify(
            make_attendance_settings(notify_on_absent=True),
            {'attendance': self.attendance, 'previous_status': None},
        ))

    def test_existing_absence_does_not_send_duplicate_alert(self):
        self.assertFalse(_should_notify(
            make_attendance_settings(notify_on_absent=True),
            {'attendance': self.attendance, 'previous_status': False},
        ))

    def test_present_to_absent_uses_late_absence_trigger(self):
        event = {'attendance': self.attendance, 'previous_status': True}
        self.assertFalse(_should_notify(make_attendance_settings(notify_on_absent=True), event))
        self.assertTrue(_should_notify(
            make_attendance_settings(notify_on_late_absence=True), event,
        ))

    def test_consecutive_template_substitutes_student_and_streak_length(self):
        settings_obj = make_attendance_settings(
            consecutive_absence_template=SimpleNamespace(
                template_type='consecutive_absence',
                message_template='{{students_name}}: {{absent_days}}',
            ),
        )
        attendance = SimpleNamespace(
            is_present=False,
            reg_no=SimpleNamespace(name='Student One'),
        )

        message = _attendance_message(
            attendance,
            SimpleNamespace(grade_name='Five'),
            SimpleNamespace(section='A'),
            '2083-01-01',
            settings_obj,
            4,
        )

        self.assertEqual(message, 'Student One: 4')

    def test_daily_template_is_used_for_informed_absence(self):
        settings_obj = make_attendance_settings(
            daily_absence_template=SimpleNamespace(
                template_type='daily_absence',
                message_template='{{student_name}} is absent',
            ),
            consecutive_absence_template=SimpleNamespace(
                template_type='consecutive_absence',
                message_template='{{students_name}}: {{absent_days}}',
            ),
        )
        attendance = SimpleNamespace(
            is_present=False,
            absent_informed=True,
            reg_no=SimpleNamespace(name='Student One'),
        )

        message = _attendance_message(
            attendance,
            SimpleNamespace(grade_name='Five'),
            SimpleNamespace(section='A'),
            '2083-01-01',
            settings_obj,
            4,
        )

        self.assertEqual(message, 'Student One is absent')

    def test_template_requires_supported_student_and_day_placeholders(self):
        self.assertIsNone(validate_absence_template(
            '{{student_name}} {{attendance_date}}',
            'daily_absence',
        ))
        self.assertIn(
            'must include',
            validate_absence_template('{{student_name}}', 'consecutive_absence'),
        )
        self.assertIn(
            'Unsupported',
            validate_absence_template(
                '{{student_name}} {{absent_days}} {{unknown}}',
                'consecutive_absence',
            ),
        )

    def test_daily_template_substitutes_name_and_bs_date(self):
        settings_obj = make_attendance_settings(
            daily_absence_template=SimpleNamespace(
                template_type='daily_absence',
                message_template='{{student_name}} absent on {{attendance_date}}',
            ),
        )
        attendance = SimpleNamespace(
            is_present=False,
            reg_no=SimpleNamespace(name='Student One'),
        )

        message = _attendance_message(
            attendance,
            SimpleNamespace(grade_name='Five'),
            SimpleNamespace(section='A'),
            '2083-01-01',
            settings_obj,
            1,
        )

        self.assertEqual(message, 'Student One absent on 2083-01-01')

    def test_default_daily_template_includes_bs_attendance_date(self):
        settings_obj = make_attendance_settings(
            daily_absence_template=SimpleNamespace(
                template_type='daily_absence',
                message_template=DEFAULT_DAILY_ABSENCE_TEMPLATE,
            ),
        )
        attendance = SimpleNamespace(
            is_present=False,
            reg_no=SimpleNamespace(name='Student One'),
        )

        message = _attendance_message(
            attendance,
            SimpleNamespace(grade_name='Five'),
            SimpleNamespace(section='A'),
            '2083-01-01',
            settings_obj,
            1,
        )

        self.assertIn('मिति 2083-01-01 मा', message)

    def test_monthly_template_renders_attendance_summary_placeholders(self):
        template = SimpleNamespace(
            message_template=(
                '{{student_name}} {{month_name}}: {{total_school_days}} / '
                '{{present_days}} / {{total_absent_days}} / {{unrecorded_days}} '
                '({{informed_absent_days}}, {{uninformed_absent_days}})'
            ),
        )

        message = render_monthly_attendance_message(
            template,
            {
                'student_name': 'Student One',
                'month_name': 'Baisakh 2083',
                'total_school_days': 22,
                'present_days': 18,
                'total_absent_days': 4,
                'unrecorded_days': 0,
                'informed_absent_days': 2,
                'uninformed_absent_days': 2,
            },
        )

        self.assertEqual(
            message,
            'Student One Baisakh 2083: 22 / 18 / 4 / 0 (2, 2)',
        )

    def test_monthly_template_requires_a_bs_month(self):
        template = SimpleNamespace(message_template='{{student_name}} report')
        with self.assertRaisesMessage(ValueError, 'must include {{month_name}}'):
            render_monthly_attendance_message(
                template,
                {'student_name': 'Student One'},
            )

    def test_monthly_summary_counts_absence_types_and_school_days(self):
        records = [
            SimpleNamespace(
                date='2026-04-14', subject_id=None,
                is_present=True, absent_informed=False,
            ),
            SimpleNamespace(
                date='2026-04-15', subject_id=None,
                is_present=False, absent_informed=True,
            ),
            SimpleNamespace(
                date='2026-04-16', subject_id=None,
                is_present=False, absent_informed=False,
            ),
            SimpleNamespace(
                date='2026-04-16', subject_id=1,
                is_present=False, absent_informed=False,
            ),
        ]

        self.assertEqual(count_school_days(records), 3)
        self.assertEqual(
            summarize_attendance_records(records, 'absent_wins'),
            {
                'present_days': 1,
                'total_absent_days': 2,
                'informed_absent_days': 1,
                'uninformed_absent_days': 1,
            },
        )

    def test_monthly_report_timing_supports_bs_month_end_and_start(self):
        import nepali_datetime
        from datetime import timedelta

        first_of_month = nepali_datetime.date(2083, 2, 1).to_datetime_date()
        last_of_previous_month = first_of_month - timedelta(days=1)

        self.assertEqual(
            monthly_report_month_for_date(last_of_previous_month, 'month_end'),
            (2083, 1),
        )
        self.assertIsNone(
            monthly_report_month_for_date(last_of_previous_month, 'next_month_start'),
        )
        self.assertEqual(
            monthly_report_month_for_date(first_of_month, 'next_month_start'),
            (2083, 1),
        )

    def test_class_group_setting_dispatches_and_logs_a_message(self):
        settings_obj = make_attendance_settings(
            notify_on_absent=True,
            notify_class_group=True,
        )
        school = SimpleNamespace(id=1)
        session = SimpleNamespace(id=2)
        grade = SimpleNamespace(grade_name='Five')
        section = SimpleNamespace(section='A')
        teacher = SimpleNamespace()
        student = SimpleNamespace(name='Student One')
        attendance = SimpleNamespace(is_present=False, reg_no=student)
        group = SimpleNamespace(external_id='group-123', name='Five-A')

        with patch(
            'attendance.models.AttendanceSettings.objects.filter'
        ) as settings_filter, patch(
            'attendance.notifications.Group.objects.filter'
        ) as group_filter, patch(
            'sms.hamro.send_message_to_thread', return_value='message-123'
        ) as send_message, patch(
            'attendance.notifications.BroadcastMessage.objects.create'
        ) as create_log:
            settings_filter.return_value.first.return_value = settings_obj
            group_filter.return_value.first.return_value = group

            result = send_teacher_attendance_notifications(
                school,
                session,
                grade,
                section,
                teacher,
                '2083-01-01',
                [{'attendance': attendance, 'previous_status': None}],
            )

        self.assertEqual(result['sent'], 1)
        self.assertEqual(result['failed'], 0)
        send_message.assert_called_once()
        create_log.assert_called_once()

    def test_push_setting_sends_to_the_student_parent_group(self):
        settings_obj = make_attendance_settings(
            notify_on_absent=True,
            notify_push=True,
            consecutive_absence_template=SimpleNamespace(
                message_template='{{students_name}} विगत {{absent_days}} दिनदेखि अनुपस्थित छन्/छिन् ।',
            ),
            consecutive_absence_template_id=1,
        )
        school = SimpleNamespace(id=1)
        session = SimpleNamespace(id=2)
        grade = SimpleNamespace(grade_name='Five')
        section = SimpleNamespace(section='A')
        teacher = SimpleNamespace()
        student = SimpleNamespace(
            pk=4,
            reg_no='1234',
            name='Student One',
        )
        attendance = SimpleNamespace(
            is_present=False,
            reg_no=student,
            reg_no_id=student.reg_no,
        )
        group = SimpleNamespace(external_id='parent-group-123', is_broadcast=False)

        with patch(
            'attendance.models.AttendanceSettings.objects.filter'
        ) as settings_filter, patch(
            'attendance.notifications._parent_platform_ids',
            return_value={student.pk: {'parent-user-123'}},
        ), patch(
            'attendance.notifications._consecutive_absence_days_for_events',
            return_value={student.reg_no: 5},
        ), patch(
            'attendance.notifications.StudentParentGroup.objects.select_related'
        ) as select_related, patch(
            'sms.hamro.ensure_student_parent_group', return_value=group,
        ) as ensure_group, patch(
            'sms.hamro.add_user_to_group', return_value=True,
        ) as add_user, patch(
            'sms.hamro.send_message_to_thread', return_value='message-123',
        ) as send_message, patch(
            'attendance.notifications.StudentParentGroup.objects.update_or_create'
        ) as create_group_link, patch(
            'attendance.notifications.ParentMessageLog.objects.create'
        ) as create_log:
            settings_filter.return_value.first.return_value = settings_obj
            select_related.return_value.filter.return_value.first.return_value = None

            result = send_teacher_attendance_notifications(
                school,
                session,
                grade,
                section,
                teacher,
                '2083-01-01',
                [{'attendance': attendance, 'previous_status': None}],
            )

        self.assertEqual(result['sent'], 1)
        self.assertEqual(result['failed'], 0)
        ensure_group.assert_called_once()
        create_group_link.assert_called_once()
        add_user.assert_called_once_with(
            'parent-user-123', 'parent-group-123', school=school,
        )
        send_message.assert_called_once()
        self.assertIn('Student One विगत 5 दिनदेखि अनुपस्थित छन्/छिन्', send_message.call_args.args[1])
        create_log.assert_called_once()


class AttendanceSettingsGroupTests(SimpleTestCase):
    def test_general_group_save_does_not_overwrite_other_settings(self):
        school = SimpleNamespace(id=1)
        settings_obj = SimpleNamespace(
            consecutive_absence_template_id=2,
            daily_absence_template_id=3,
            monthly_report_template_id=4,
            subject_conflict_rule='absent_wins',
            notify_sms=True,
            notify_on_absent=True,
            save=MagicMock(),
        )
        request = RequestFactory().post(
            '/attendance/settings/',
            {
                'settings_group': 'general',
                'subject_conflict_rule': 'present_wins',
            },
        )
        request.user = SimpleNamespace(is_authenticated=True)

        with patch(
            'attendance.views.get_current_school', return_value=school,
        ), patch(
            'attendance.views.SchoolGrade.objects.filter'
        ) as grade_filter, patch(
            'attendance.views.AttendanceSettings.objects.get_or_create',
            return_value=(settings_obj, False),
        ), patch(
            'attendance.views.AttendanceMessageTemplate.objects.get_or_create',
            return_value=(SimpleNamespace(pk=2), False),
        ), patch(
            'attendance.views.messages.success'
        ) as add_success:
            grades = grade_filter.return_value.select_related.return_value.order_by.return_value
            grades.values_list.return_value.distinct.return_value = []

            response = attendance_settings_view(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/attendance/settings/')
        self.assertEqual(settings_obj.subject_conflict_rule, 'present_wins')
        self.assertTrue(settings_obj.notify_sms)
        self.assertTrue(settings_obj.notify_on_absent)
        settings_obj.save.assert_called_once()
        add_success.assert_called_once()

    def test_monthly_report_group_saves_timing(self):
        school = SimpleNamespace(id=1)
        settings_obj = SimpleNamespace(
            consecutive_absence_template_id=2,
            daily_absence_template_id=3,
            monthly_report_template_id=4,
            send_monthly_report=False,
            monthly_report_send_timing='next_month_start',
            updated_by=None,
            save=MagicMock(),
        )
        request = RequestFactory().post(
            '/attendance/settings/',
            {
                'settings_group': 'reports',
                'send_monthly_report': 'on',
                'monthly_report_send_timing': 'month_end',
            },
        )
        request.user = SimpleNamespace(is_authenticated=True)

        with patch(
            'attendance.views.get_current_school', return_value=school,
        ), patch(
            'attendance.views.SchoolGrade.objects.filter'
        ) as grade_filter, patch(
            'attendance.views.AttendanceSettings.objects.get_or_create',
            return_value=(settings_obj, False),
        ), patch(
            'attendance.views.AttendanceMessageTemplate.objects.get_or_create',
            return_value=(SimpleNamespace(pk=5), False),
        ), patch(
            'attendance.views.messages.success',
        ):
            grades = grade_filter.return_value.select_related.return_value.order_by.return_value
            grades.values_list.return_value.distinct.return_value = []
            response = attendance_settings_view(request)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(settings_obj.send_monthly_report)
        self.assertEqual(settings_obj.monthly_report_send_timing, 'month_end')
        settings_obj.save.assert_called_once()


class TeacherMarksInputTests(SimpleTestCase):
    def test_accepts_blank_and_boundary_values(self):
        self.assertEqual(_parse_marks_input('', 100), (0, True, ''))
        self.assertEqual(_parse_marks_input('0', 100), (0, True, '0'))
        self.assertEqual(_parse_marks_input('100', 100), (100, True, '100'))

    def test_rejects_non_integer_and_out_of_range_values(self):
        for value in ('abc', '-1', '101'):
            with self.subTest(value=value):
                parsed, valid, raw = _parse_marks_input(value, 100)
                self.assertFalse(valid)
                self.assertEqual(raw, value)
                self.assertEqual(parsed, value if value == 'abc' else int(value))


class ParentResultPublicationTests(SimpleTestCase):
    def test_published_term_is_not_rejected_when_live_result_points_to_another_term(self):
        term = SimpleNamespace(id=7, status_id=3, active=True)
        live_result = SimpleNamespace(term=6, status=True)

        self.assertTrue(_is_parent_term_published(term, live_result, 12, [12]))

    def test_previous_exam_is_available_when_publishing_is_enabled(self):
        term = SimpleNamespace(id=5, status_id=2, active=True)
        live_result = SimpleNamespace(term=6, status=True)

        self.assertTrue(_is_parent_term_published(term, live_result, 12, [12]))

    def test_term_is_unavailable_when_grade_is_not_enabled(self):
        term = SimpleNamespace(id=7, status_id=3, active=True)
        live_result = SimpleNamespace(term=7, status=True)

        self.assertFalse(_is_parent_term_published(term, live_result, 12, [13]))

    def test_inactive_term_is_not_published_to_parents(self):
        term = SimpleNamespace(id=7, status_id=3, active=False)
        live_result = SimpleNamespace(term=7, status=True)

        self.assertFalse(_is_parent_term_published(term, live_result, 12, [12]))

    def test_new_grading_parent_result_uses_grade_sheet_calculation(self):
        school = SimpleNamespace(id=1)
        student = SimpleNamespace(
            reg_no='12345',
            school=school,
            fathers_phone=9876543210,
            mothers_phone=None,
            guardian_phone=None,
        )
        grade = SimpleNamespace(id=12, grade_name='FIVE')
        session = SimpleNamespace(id=2)
        term = SimpleNamespace(
            id=7,
            status_id=3,
            active=True,
            term_name='First Terminal',
            name_in_short='FT',
        )
        student_session = SimpleNamespace(
            grade=grade,
            section='A',
            roll_no=1,
        )
        subject = SimpleNamespace(id=34, subject='MATHEMATICS')
        calculation = {
            'subjects': [subject],
            'mo_dict': {
                subject.id: {
                    'th_fm': Decimal('100'),
                    'th_mo': Decimal('70'),
                    'pr_fm': Decimal('0'),
                    'pr_mo': Decimal('0'),
                    '_subject_mo': Decimal('70'),
                    '_subject_fm': Decimal('100'),
                    'total_grade': 'B+',
                    'total_symbol': '',
                    'total_point': Decimal('3.2'),
                    'th_fail': False,
                    'pr_fail': False,
                },
            },
            'fail_count': 0,
            'cgpa': Decimal('3.83'),
            'total_mo': Decimal('70'),
            'total_fm': Decimal('100'),
            'percentage': Decimal('70'),
        }
        subject_query = MagicMock()
        subject_query.order_by.return_value = [subject]

        with patch('webview.views.validate_webview_token', return_value='9876543210') as _, \
             patch('webview.views.get_current_session', return_value=session) as _, \
             patch('webview.views.Student.objects.select_related') as student_select, \
             patch('webview.views.SchoolTerm.objects.select_related') as term_select, \
             patch('sms.models.SchoolTerm.objects.get', return_value=term), \
             patch('sms.models.Subject.objects.filter', return_value=subject_query), \
             patch('webview.views.StudentSession.objects.filter') as enrollment_filter, \
             patch('webview.views.LiveResult.objects.filter') as live_result_filter, \
             patch('exam.models.GradeResultConfig.objects.filter') as config_filter, \
             patch(
                 'sms.models.ResultManagement.objects.get',
                 side_effect=ResultManagement.DoesNotExist,
             ), \
             patch('exam.func.calculate_student_result', return_value=calculation) as calculate_result, \
             patch('webview.views.MarkObtained.objects.filter', return_value=[]) as _, \
             patch('exam.models.SchoolTerminology.objects.filter') as terminology_filter, \
             patch('sms.models.Attendance.objects.filter') as attendance_filter, \
             patch('webview.views.render', return_value='rendered') as render_result:
            student_select.return_value.get.return_value = student
            term_select.return_value.get.return_value = term
            enrollment_filter.return_value.select_related.return_value.first.return_value = student_session
            live_result_filter.return_value.first.return_value = SimpleNamespace(
                status=True,
                grade_list='[12]',
            )
            config_filter.return_value.first.return_value = SimpleNamespace(
                grading_type=2,
                ledger_type=2,
                calculation_type='weighted',
                assessment_source='exam',
            )
            terminology_filter.return_value.first.return_value = None
            attendance_filter.return_value.first.return_value = None
            request = RequestFactory().get(
                '/webview/parent/result/detail/',
                {'student': student.reg_no, 'term': term.id},
            )
            request.user = AnonymousUser()

            response = parent_result_detail(request)

        self.assertEqual(response, 'rendered')
        self.assertEqual(
            render_result.call_args.args[1],
            'webview/parent_result_detail_grade.html',
        )
        self.assertEqual(render_result.call_args.args[2]['gpa'], 3.83)
        self.assertEqual(render_result.call_args.args[2]['grading_type'], 2)
        self.assertEqual(render_result.call_args.args[2]['ledger_type'], 2)
        self.assertEqual(calculate_result.call_args.args[5]['calculation_type'], 'weighted')
