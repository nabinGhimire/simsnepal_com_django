"""Import existing teachers into the HRMS staff registry.

Creates a ``Staff`` record (role=teacher) for every school user who is an
existing teacher — i.e. a ``sms.BranchUser`` of the school whose account also
appears in ``sms.Teacher`` (or has active ``TeacherSubjectAccess``). The command
is idempotent: staff already linked to a user are skipped.

Usage:
    python manage.py import_teachers_as_staff
    python manage.py import_teachers_as_staff --school 3
    python manage.py import_teachers_as_staff --school MYSHORTCODE --dry-run
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from sms.models import BranchUser, SchoolBranch, Teacher, TeacherSubjectAccess
from hrms.models import Staff


def _profile_mobile(user):
    """Phone number from the user's SSO profile, if any (else '')."""
    profile = getattr(user, 'hamro_profile', None)
    mobile = getattr(profile, 'mobile_number', '') if profile else ''
    return (mobile or '').strip()[:30]


class Command(BaseCommand):
    help = 'Import existing teachers into the HRMS staff registry as role=teacher.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--school', default=None,
            help='Limit to a single school by id or shortcode (default: all schools).',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report what would be created without writing to the database.',
        )
        parser.add_argument(
            '--update-existing', action='store_true',
            help='Also fill missing phone/email on already-imported staff from the SSO profile.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        school_arg = options['school']
        update_existing = options['update_existing']

        if school_arg:
            school = None
            if str(school_arg).isdigit():
                school = SchoolBranch.objects.filter(pk=int(school_arg)).first()
            if school is None:
                school = SchoolBranch.objects.filter(shortcode=school_arg).first()
            if school is None:
                self.stderr.write(self.style.ERROR(f'School not found: {school_arg}'))
                return
            schools = [school]
        else:
            schools = list(SchoolBranch.objects.all())

        created_total = skipped_total = 0

        for school in schools:
            # User ids who are teachers of this school.
            teacher_ids = set(
                Teacher.objects.values_list('teacher_id', flat=True)
            ) | set(
                TeacherSubjectAccess.objects.filter(status=True)
                .values_list('teacher_id', flat=True)
            )

            # Candidate users = school members that are teachers.
            seen = set()
            candidates = []
            for bu in (BranchUser.objects.filter(school=school)
                       .select_related('user').order_by('user__first_name', 'user__username')):
                uid = bu.user_id
                if not uid or uid in seen:
                    continue
                seen.add(uid)
                if uid in teacher_ids:
                    candidates.append(bu.user)

            existing_user_ids = set(
                Staff.objects.filter(school=school, user__isnull=False)
                .values_list('user_id', flat=True)
            )

            created = skipped = updated = 0
            for user in candidates:
                if user.id in existing_user_ids:
                    skipped += 1
                    continue
                full_name = (user.get_full_name() or '').strip() or user.username
                if not dry_run:
                    with transaction.atomic():
                        Staff.objects.create(
                            school=school, user=user, role=Staff.ROLE_TEACHER,
                            full_name=full_name, email=user.email or '',
                            phone=_profile_mobile(user),
                        )
                created += 1

            # Fill missing contact details on already-imported staff from the
            # SSO profile (only when the staff value is blank — never overwrite).
            if update_existing:
                for staff in (Staff.objects.filter(school=school, user__isnull=False)
                              .select_related('user')):
                    fields = []
                    mobile = _profile_mobile(staff.user)
                    if not staff.phone and mobile:
                        staff.phone = mobile
                        fields.append('phone')
                    if not staff.email and staff.user.email:
                        staff.email = staff.user.email
                        fields.append('email')
                    if fields:
                        if not dry_run:
                            staff.save(update_fields=fields)
                        updated += 1

            created_total += created
            skipped_total += skipped
            self.stdout.write(
                f'{school.name} (#{school.id}): {created} teachers '
                f'{"would be imported" if dry_run else "imported"}, {skipped} already present'
                f'{f", {updated} contact details backfilled" if update_existing else ""}.'
            )

        prefix = '[dry-run] ' if dry_run else ''
        self.stdout.write(self.style.SUCCESS(
            f'{prefix}Done. {created_total} created, {skipped_total} skipped.'
        ))
