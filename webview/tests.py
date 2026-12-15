from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, SimpleTestCase

from sms.models import ResultManagement
from .views import (
    _is_parent_term_published,
    _parse_marks_input,
    parent_result_detail,
)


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
