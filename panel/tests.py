import datetime
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from hrms.models import Staff
from hrms.services import ensure_teacher_registry
from hrms.views import _parse_bs_date
from panel.platform_sync import sync_teachers_group
from sms.models import (
    BranchUser, EduSession, Group, SchoolBranch, SuperBranchUser, Teacher,
)
from sso.models import HamroUserProfile


class StaffBSDateTests(SimpleTestCase):
    def test_parse_bs_date_returns_ad_date(self):
        self.assertEqual(_parse_bs_date('2082-01-01'), datetime.date(2025, 4, 14))

    def test_parse_bs_date_rejects_invalid_dates(self):
        self.assertIsNone(_parse_bs_date('2082-13-01'))
        self.assertIsNone(_parse_bs_date('not-a-date'))


class TeacherRegistryTests(TestCase):
    def _create_school(self):
        owner = User.objects.create_user(username='school-owner')
        owner_branch = SuperBranchUser.objects.create(
            user=owner, range_start=1, range_end=100,
        )
        school = SchoolBranch.objects.create(
            name='Test School', location='Kathmandu', phone=1234567890,
            email='school@example.test', owner=owner_branch,
        )
        return owner_branch, school

    def test_teacher_account_is_linked_to_legacy_and_hrms_records(self):
        owner_branch, school = self._create_school()
        admin = User.objects.create_user(username='school-admin')
        teacher_user = User.objects.create_user(
            username='teacher-user', first_name='Test', last_name='Teacher',
        )
        HamroUserProfile.objects.create(user=teacher_user, hamro_uuid='hamro-teacher-id')

        staff = ensure_teacher_registry(school, teacher_user, admin)
        again = ensure_teacher_registry(school, teacher_user, admin)

        self.assertEqual(staff.pk, again.pk)
        self.assertEqual(Staff.objects.filter(school=school, user=teacher_user).count(), 1)
        self.assertTrue(BranchUser.objects.filter(
            school=school, user=teacher_user, status=True,
        ).exists())
        teacher = Teacher.objects.get(teacher=teacher_user)
        self.assertEqual(teacher.external_id, 'hamro-teacher-id')

    def test_adding_linked_teacher_in_hrms_creates_legacy_teacher(self):
        owner_branch, school = self._create_school()
        admin = User.objects.create_user(username='school-admin', password='test-password')
        teacher_user = User.objects.create_user(username='teacher-user')
        BranchUser.objects.create(
            school=school, user=admin, added_by=owner_branch, admin_status=True,
        )
        BranchUser.objects.create(
            school=school, user=teacher_user, added_by=owner_branch,
        )
        self.client.force_login(admin)

        form_response = self.client.get(reverse('hrms:staff_add'))
        self.assertContains(form_response, 'Joined On (BS)')
        self.assertContains(form_response, 'Left On (BS)')

        response = self.client.post(reverse('hrms:staff_add'), {
            'full_name': 'Test Teacher',
            'role': Staff.ROLE_TEACHER,
            'user': str(teacher_user.pk),
            'joined_on': '2082-01-01',
            'left_on': '',
        })

        self.assertEqual(response.status_code, 302)
        staff = Staff.objects.get(school=school, user=teacher_user)
        self.assertEqual(staff.joined_on, datetime.date(2025, 4, 14))
        self.assertTrue(Teacher.objects.filter(teacher=teacher_user).exists())


class TeachersGroupSyncTests(TestCase):
    def setUp(self):
        owner = User.objects.create_user(username='school-owner')
        self.owner_branch = SuperBranchUser.objects.create(
            user=owner, range_start=1, range_end=100,
        )
        self.school = SchoolBranch.objects.create(
            name='Test School', location='Kathmandu', phone=1234567890,
            email='school@example.test', owner=self.owner_branch,
        )
        self.session = EduSession.objects.create(year='2083')
        self.added_by = User.objects.create_user(username='school-admin')
        BranchUser.objects.create(
            school=self.school, user=self.added_by, added_by=self.owner_branch,
            admin_status=True, status=True,
        )

    def _add_teacher(self, username, external_id):
        user = User.objects.create_user(username=username, email=f'{username}@example.test')
        BranchUser.objects.create(
            school=self.school, user=user, added_by=self.owner_branch, status=True,
        )
        Teacher.objects.create(
            teacher=user, added_by=self.added_by, external_id=external_id,
        )
        return user

    def test_sync_includes_unassigned_active_teachers_and_renames_teacher_group(self):
        active = self._add_teacher('active-teacher', '')
        HamroUserProfile.objects.create(
            user=active, hamro_uuid='active-platform-id',
        )
        inactive = self._add_teacher('inactive-teacher', 'inactive-platform-id')
        left = self._add_teacher('left-teacher', 'left-platform-id')
        Staff.objects.create(
            school=self.school, user=inactive, role=Staff.ROLE_TEACHER,
            full_name='Inactive Teacher', status=False,
        )
        Staff.objects.create(
            school=self.school, user=left, role=Staff.ROLE_TEACHER,
            full_name='Left Teacher', left_on=timezone.localdate() - timedelta(days=1),
        )
        group = Group.objects.create(
            name='Student_11111821_Parents', session=self.session,
            school=self.school, group_type='teachers', external_id='teacher-thread',
        )

        with (
            patch('panel.platform_sync.update_thread', return_value=True) as update_thread,
            patch('panel.platform_sync.thread_exists', return_value=True),
            patch('panel.platform_sync.get_platform_users_map', return_value={}),
            patch('panel.platform_sync.get_owner_platform_id', return_value=None),
            patch('panel.platform_sync.sync_group_membership_cached') as sync_members,
        ):
            sync_teachers_group(self.school, self.session)

        group.refresh_from_db()
        self.assertEqual(group.name, 'Test School Teachers')
        update_thread.assert_called_once()
        self.assertEqual(sync_members.call_args.args[1], ['active-platform-id'])
        self.assertEqual(sync_members.call_args.args[2], {'active-platform-id'})
        self.assertEqual(
            Teacher.objects.get(teacher=active).external_id,
            'active-platform-id',
        )

    def test_legacy_teacher_add_creates_hrms_staff_record(self):
        self.client.force_login(self.added_by)

        response = self.client.post(reverse('panel:add_teacher'), {
            'action': 'create_manual',
            'username': 'new-teacher',
            'email': 'new-teacher@example.test',
            'first_name': 'New',
            'last_name': 'Teacher',
        })

        self.assertEqual(response.status_code, 200)
        teacher = User.objects.get(username='new-teacher')
        self.assertTrue(Teacher.objects.filter(teacher=teacher).exists())
        self.assertTrue(Staff.objects.filter(
            school=self.school, user=teacher, role=Staff.ROLE_TEACHER,
        ).exists())
