from types import SimpleNamespace

from django.test import SimpleTestCase

from .views import _is_parent_term_published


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
