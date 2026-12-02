from contextlib import ExitStack
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from exam.func import calculate_student_result, calculate_weighted_result
from exam.models import GradeResultConfig, WeightedResultManagement


class GradeSheetFailureTests(SimpleTestCase):
    def test_non_grade_component_with_zero_gp_fails_subject(self):
        for th_mo, pr_mo in ((80, 0), (0, 80)):
            with self.subTest(th_mo=th_mo, pr_mo=pr_mo):
                subject = SimpleNamespace(id=1, subject="Science", heavy_weight=True)
                subjects = MagicMock()
                subjects.order_by.return_value = subjects
                subjects.__iter__.return_value = iter([subject])
                marks = SimpleNamespace(th_mo=th_mo, pr_mo=pr_mo)
                full_marks = SimpleNamespace(th_fm=100, pr_fm=100, th_pm=35, pr_pm=40)

                with ExitStack() as stack:
                    stack.enter_context(patch("sms.models.Subject.objects.filter", return_value=subjects))
                    stack.enter_context(patch(
                        "exam.models.GradeResultConfig.objects.get",
                        side_effect=GradeResultConfig.DoesNotExist,
                    ))
                    stack.enter_context(patch(
                        "exam.models.WeightedResultManagement.objects.get",
                        side_effect=WeightedResultManagement.DoesNotExist,
                    ))
                    stack.enter_context(patch("sms.models.MarkObtained.objects.get", return_value=marks))
                    stack.enter_context(patch("sms.models.GradeFullMarks.objects.get", return_value=full_marks))
                    result = calculate_student_result(
                        SimpleNamespace(id=1),
                        SimpleNamespace(id=1),
                        SimpleNamespace(id=1),
                        SimpleNamespace(id=1),
                        SimpleNamespace(student=SimpleNamespace(id=1)),
                        {"grading_type": 1, "calculation_type": "legacy"},
                    )

                subject_result = result["mo_dict"][subject.id]
                self.assertEqual(subject_result["total_grade"], "NG")
                self.assertEqual(subject_result["total_point"], 0)
                self.assertEqual(result["cgpa"], Decimal("0"))
                self.assertEqual(result["overall_grade"], "NG")

    def _calculate_weighted_result(self, pr_fm):
        subject = SimpleNamespace(id=1, subject="Science")
        subjects = MagicMock()
        subjects.order_by.return_value = subjects
        subjects.values_list.return_value = [subject.id]
        subjects.__iter__.return_value = iter([subject])
        marks = MagicMock()
        marks.values.return_value = [
            {"term_id": 1, "subject_id": 1, "th_mo": 80, "pr_mo": 0}
        ]
        full_marks = MagicMock()
        full_marks.values.return_value = [
            {"term_id": 1, "subject_id": 1, "th_fm": 100, "pr_fm": pr_fm}
        ]
        weighted_config = SimpleNamespace(
            weight_config={"sources": {"1": {"th": {"th": 100}, "pr": {"pr": 100}}}}
        )
        grade_config = SimpleNamespace(
            th_pass_type="percentage",
            th_pass_value=0,
            pr_pass_type="percentage",
            pr_pass_value=0,
        )

        with ExitStack() as stack:
            stack.enter_context(patch("sms.models.Subject.objects.filter", return_value=subjects))
            stack.enter_context(patch("sms.models.MarkObtained.objects.filter", return_value=marks))
            stack.enter_context(patch("sms.models.GradeFullMarks.objects.filter", return_value=full_marks))
            stack.enter_context(patch(
                "exam.models.WeightedResultManagement.objects.get",
                return_value=weighted_config,
            ))
            result = calculate_weighted_result(
                SimpleNamespace(id=1),
                SimpleNamespace(id=1),
                SimpleNamespace(id=1),
                SimpleNamespace(id=1),
                SimpleNamespace(student=SimpleNamespace(id=1)),
                {},
                grade_config,
            )

        return result[subject.id]

    def test_weighted_zero_gp_fails_with_lower_pass_threshold(self):
        result = self._calculate_weighted_result(pr_fm=100)
        self.assertTrue(result["pr_fail"])

    def test_weighted_component_without_full_marks_is_not_failed(self):
        result = self._calculate_weighted_result(pr_fm=0)
        self.assertFalse(result["pr_fail"])

    def test_unassessed_weighted_component_is_not_displayed_as_ng(self):
        subject = SimpleNamespace(id=1, subject="Science", heavy_weight=True)
        subjects = MagicMock()
        subjects.order_by.return_value = subjects
        subjects.__iter__.return_value = iter([subject])
        weighted_result = {
            "weighted_th_mo": Decimal("80"),
            "weighted_pr_mo": Decimal("0"),
            "weighted_th_fm": Decimal("100"),
            "weighted_pr_fm": Decimal("0"),
            "weighted_th_mo_disp": Decimal("80"),
            "weighted_pr_mo_disp": Decimal("0"),
            "weighted_th_fm_disp": Decimal("100"),
            "weighted_pr_fm_disp": Decimal("100"),
            "th_percent": Decimal("80"),
            "pr_percent": Decimal("0"),
            "subject_mo": Decimal("80"),
            "subject_fm": Decimal("100"),
            "subject_percent": Decimal("80"),
            "th_fail": False,
            "pr_fail": False,
            "subject_grade": "A",
            "subject_symbol": "",
            "subject_gp": Decimal("3.6"),
            "th_percent_disp": Decimal("80"),
            "pr_percent_disp": Decimal("0"),
            "subject_mo_disp": Decimal("80"),
            "subject_fm_disp": Decimal("100"),
            "subject_percent_disp": Decimal("80"),
            "subject_gp_disp": Decimal("3.6"),
        }

        with ExitStack() as stack:
            stack.enter_context(patch("sms.models.Subject.objects.filter", return_value=subjects))
            stack.enter_context(patch(
                "exam.models.GradeResultConfig.objects.get",
                side_effect=GradeResultConfig.DoesNotExist,
            ))
            stack.enter_context(patch(
                "exam.models.WeightedResultManagement.objects.get",
                return_value=SimpleNamespace(weight_config={"sources": {"1": {}}}),
            ))
            stack.enter_context(patch(
                "exam.func.calculate_weighted_result",
                return_value={subject.id: weighted_result},
            ))
            result = calculate_student_result(
                SimpleNamespace(id=1),
                SimpleNamespace(id=1),
                SimpleNamespace(id=1),
                SimpleNamespace(id=1),
                SimpleNamespace(student=SimpleNamespace(id=1)),
                {"grading_type": 2, "calculation_type": "weighted"},
            )

        subject_result = result["mo_dict"][subject.id]
        self.assertEqual(subject_result["pr_grade"], "-")
        self.assertEqual(subject_result["pr_point"], "-")
        self.assertEqual(subject_result["total_grade"], "A")
        self.assertEqual(subject_result["total_point"], 3.6)
        self.assertEqual(result["cgpa"], Decimal("3.6"))

    def test_weighted_legacy_subject_with_failed_component_is_ng(self):
        subject = SimpleNamespace(id=1, subject="Science", heavy_weight=True)
        subjects = MagicMock()
        subjects.order_by.return_value = subjects
        subjects.__iter__.return_value = iter([subject])
        weighted_result = {
            "weighted_th_mo": Decimal("80"),
            "weighted_pr_mo": Decimal("0"),
            "weighted_th_fm": Decimal("100"),
            "weighted_pr_fm": Decimal("100"),
            "weighted_th_mo_disp": Decimal("80"),
            "weighted_pr_mo_disp": Decimal("0"),
            "weighted_th_fm_disp": Decimal("100"),
            "weighted_pr_fm_disp": Decimal("100"),
            "th_percent": Decimal("80"),
            "pr_percent": Decimal("0"),
            "subject_mo": Decimal("80"),
            "subject_fm": Decimal("200"),
            "subject_percent": Decimal("40"),
            "th_fail": False,
            "pr_fail": True,
            "subject_grade": "C",
            "subject_symbol": "",
            "subject_gp": Decimal("2"),
            "th_percent_disp": Decimal("80"),
            "pr_percent_disp": Decimal("0"),
            "subject_mo_disp": Decimal("80"),
            "subject_fm_disp": Decimal("200"),
            "subject_percent_disp": Decimal("40"),
            "subject_gp_disp": Decimal("2"),
        }

        with ExitStack() as stack:
            stack.enter_context(patch("sms.models.Subject.objects.filter", return_value=subjects))
            stack.enter_context(patch(
                "exam.models.GradeResultConfig.objects.get",
                side_effect=GradeResultConfig.DoesNotExist,
            ))
            stack.enter_context(patch(
                "exam.models.WeightedResultManagement.objects.get",
                return_value=SimpleNamespace(weight_config={"sources": {"1": {}}}),
            ))
            stack.enter_context(patch(
                "exam.func.calculate_weighted_result",
                return_value={subject.id: weighted_result},
            ))
            result = calculate_student_result(
                SimpleNamespace(id=1),
                SimpleNamespace(id=1),
                SimpleNamespace(id=1),
                SimpleNamespace(id=1),
                SimpleNamespace(student=SimpleNamespace(id=1)),
                {"grading_type": 0, "calculation_type": "weighted"},
            )

        subject_result = result["mo_dict"][subject.id]
        self.assertEqual(subject_result["total_grade"], "NG")
        self.assertEqual(subject_result["total_point"], 0)
        self.assertEqual(result["cgpa"], Decimal("0"))
