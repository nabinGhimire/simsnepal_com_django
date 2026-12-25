"""
HRMS — Human Resource Management System.

Holds the school's staff registry (teaching *and* non-teaching), staff
documents, and daily staff attendance. The timetable module reads attendance
to surface absent teachers and suggest free ("leisure") teachers for
substitution.

Date convention: AD ``DateField``s are canonical for queries; BS (Bikram
Sambat) values are converted on entry and derived for display via
``nepali_datetime``.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone

import nepali_datetime

from sms.models import EduSession, SchoolBranch


class Staff(models.Model):
    """A school staff member — teacher or non-teaching (principal, accountant,
    security, support, ...).

    ``user`` links to an existing login account when the staff member is a
    teacher (teachers already have accounts). Non-teaching staff are
    profile-only records (``user`` is NULL).
    """

    ROLE_TEACHER = 'teacher'
    ROLE_PRINCIPAL = 'principal'
    ROLE_VICE_PRINCIPAL = 'vice_principal'
    ROLE_ACCOUNTANT = 'accountant'
    ROLE_ADMIN = 'admin'
    ROLE_SECURITY = 'security'
    ROLE_SUPPORT = 'support'
    ROLE_OTHER = 'other'

    ROLE_CHOICES = [
        (ROLE_TEACHER, 'Teacher'),
        (ROLE_PRINCIPAL, 'Principal'),
        (ROLE_VICE_PRINCIPAL, 'Vice Principal'),
        (ROLE_ACCOUNTANT, 'Accountant'),
        (ROLE_ADMIN, 'Administrative'),
        (ROLE_SECURITY, 'Security'),
        (ROLE_SUPPORT, 'Support Staff'),
        (ROLE_OTHER, 'Other'),
    ]

    # Roles that teach classes (used by the timetable substitution feature).
    TEACHING_ROLES = (ROLE_TEACHER,)

    # Salutation / title used to build Sir / Ma'am style addressing.
    SALUTATION_MR = 'mr'
    SALUTATION_MRS = 'mrs'
    SALUTATION_MISS = 'miss'
    SALUTATION_MS = 'ms'
    SALUTATION_DR = 'dr'
    SALUTATION_PROF = 'prof'
    SALUTATION_PROF_DR = 'prof_dr'

    SALUTATION_CHOICES = [
        ('', '— None —'),
        (SALUTATION_MR, 'Mr'),
        (SALUTATION_MRS, 'Mrs'),
        (SALUTATION_MISS, 'Miss'),
        (SALUTATION_MS, 'Ms'),
        (SALUTATION_DR, 'Dr'),
        (SALUTATION_PROF, 'Prof'),
        (SALUTATION_PROF_DR, 'Prof. Dr.'),
    ]

    # Salutations that do not reveal gender — gender must be chosen explicitly.
    GENDER_NEUTRAL_SALUTATIONS = (SALUTATION_DR, SALUTATION_PROF, SALUTATION_PROF_DR)

    GENDER_MALE = 'male'
    GENDER_FEMALE = 'female'
    GENDER_OTHER = 'other'

    GENDER_CHOICES = [
        ('', '— Not set —'),
        (GENDER_MALE, 'Male'),
        (GENDER_FEMALE, 'Female'),
        (GENDER_OTHER, 'Other'),
    ]

    school = models.ForeignKey(
        SchoolBranch, on_delete=models.CASCADE, db_column='school_id',
        related_name='staff',
    )
    # Login account (teachers). NULL for profile-only non-teaching staff.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        db_column='user_id', related_name='hrms_staff',
    )

    role = models.CharField(max_length=20, choices=ROLE_CHOICES,
                            default=ROLE_TEACHER, db_index=True)
    salutation = models.CharField(max_length=10, choices=SALUTATION_CHOICES, blank=True)
    gender = models.CharField(max_length=10, choices=GENDER_CHOICES, blank=True)
    # School-defined designation (free-form label). `role` stays a fixed category
    # that drives teaching/attendance logic; this is purely descriptive.
    custom_role = models.ForeignKey(
        'StaffRole', on_delete=models.SET_NULL, null=True, blank=True,
        db_column='custom_role_id', related_name='staff',
    )
    full_name = models.CharField(max_length=150)
    staff_code = models.CharField(max_length=30, blank=True)

    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.CharField(max_length=255, blank=True)
    dob = models.DateField(null=True, blank=True, help_text='AD date. BS derived for display.')
    joined_on = models.DateField(null=True, blank=True, help_text='Stored as AD; entered and displayed as BS.')
    left_on = models.DateField(null=True, blank=True, help_text='Stored as AD; entered and displayed as BS.')

    emergency_contact_name = models.CharField(max_length=150, blank=True)
    emergency_contact_phone = models.CharField(max_length=30, blank=True)
    emergency_contact_email = models.EmailField(blank=True)

    other_info = models.TextField(blank=True)
    status = models.BooleanField(default=True)  # active

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        db_column='created_by', related_name='created_staff',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'hrms_staff'
        ordering = ['role', 'full_name']
        constraints = [
            # NULLs are treated as distinct, so many profile-only staff (user
            # is NULL) are allowed while a login account maps to one staff row.
            models.UniqueConstraint(
                fields=['school', 'user'],
                name='hrms_staff_school_user_uniq',
            ),
        ]
        indexes = [
            models.Index(fields=['school', 'status'], name='hrms_staff_school_status_idx'),
            models.Index(fields=['school', 'role'], name='hrms_staff_school_role_idx'),
        ]

    def __str__(self):
        return f'{self.full_name} ({self.get_role_display()})'

    @property
    def is_teacher(self) -> bool:
        return self.role in self.TEACHING_ROLES

    @property
    def initials(self) -> str:
        parts = (self.full_name or '').split()
        if not parts:
            return '?'
        return (parts[0][:1] + (parts[-1][:1] if len(parts) > 1 else '')).upper()

    @staticmethod
    def gender_from_salutation(salutation) -> str:
        """Derive a gender key from a salutation, or '' when indeterminate.

        Mr → male; Mrs / Miss / Ms → female; Dr / Prof / Prof. Dr. → ''.
        """
        if salutation == Staff.SALUTATION_MR:
            return Staff.GENDER_MALE
        if salutation in (Staff.SALUTATION_MRS, Staff.SALUTATION_MISS, Staff.SALUTATION_MS):
            return Staff.GENDER_FEMALE
        return ''

    @property
    def honorific(self) -> str:
        """Respectful address derived from the salutation ('Sir' / "Ma'am").

        Dr / Prof / Prof. Dr. are gender-neutral titles, so the honorific falls
        back to the explicitly chosen gender for those.
        """
        if self.salutation == self.SALUTATION_MR:
            return 'Sir'
        if self.salutation in (self.SALUTATION_MRS, self.SALUTATION_MISS, self.SALUTATION_MS):
            return "Ma'am"
        if self.salutation in self.GENDER_NEUTRAL_SALUTATIONS:
            if self.gender == self.GENDER_MALE:
                return 'Sir'
            if self.gender == self.GENDER_FEMALE:
                return "Ma'am"
        return ''

    @property
    def display_name(self) -> str:
        """First name + honorific, e.g. 'Nabin Sir' / "Alisha Ma'am".

        Falls back to the full name when no salutation is set.
        """
        first = (self.full_name or '').split()[0] if self.full_name else ''
        if first and self.honorific:
            return f'{first} {self.honorific}'
        return self.full_name

    @property
    def formal_name(self) -> str:
        """Salutation + full name, e.g. 'Mr Nabin Thapa'."""
        label = dict(self.SALUTATION_CHOICES).get(self.salutation, '')
        if label and label != '— None —':
            return f'{label} {self.full_name}'.strip()
        return self.full_name

    @property
    def avatar_url(self):
        """Avatar from the linked SSO profile, when available."""
        if self.user_id:
            profile = getattr(self.user, 'hamro_profile', None)
            if profile and profile.avatar_url:
                return profile.avatar_url
        return ''

    @staticmethod
    def _bs(ad_date):
        if not ad_date:
            return ''
        bs = nepali_datetime.date.from_datetime_date(ad_date)
        return f'{bs.year:04d}-{bs.month:02d}-{bs.day:02d}'

    @property
    def bs_dob_display(self) -> str:
        return self._bs(self.dob)

    @property
    def bs_joined_display(self) -> str:
        return self._bs(self.joined_on)

    @property
    def bs_left_display(self) -> str:
        return self._bs(self.left_on)


class StaffDocument(models.Model):
    """A document attached to a staff member (National ID, Nagarikta,
    certificates, ...). A staff member may have many documents."""

    DOC_NATIONAL_ID = 'national_id'
    DOC_NAGARIKTA = 'nagarikta'
    DOC_CERTIFICATE = 'certificate'
    DOC_CITIZENSHIP = 'citizenship'
    DOC_EXPERIENCE = 'experience'
    DOC_OTHER = 'other'

    DOC_TYPE_CHOICES = [
        (DOC_NATIONAL_ID, 'National ID'),
        (DOC_NAGARIKTA, 'Nagarikta'),
        (DOC_CITIZENSHIP, 'Citizenship'),
        (DOC_CERTIFICATE, 'Certificate'),
        (DOC_EXPERIENCE, 'Experience Letter'),
        (DOC_OTHER, 'Other'),
    ]

    staff = models.ForeignKey(
        Staff, on_delete=models.CASCADE, db_column='staff_id', related_name='documents',
    )
    doc_type = models.CharField(max_length=20, choices=DOC_TYPE_CHOICES, default=DOC_OTHER)
    title = models.CharField(max_length=150, blank=True)
    number = models.CharField(max_length=80, blank=True)
    issued_date = models.DateField(null=True, blank=True, help_text='AD date (optional).')
    file = models.FileField(upload_to='hrms/documents/', blank=True)
    notes = models.TextField(blank=True)

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        db_column='uploaded_by', related_name='uploaded_staff_documents',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'hrms_staff_document'
        ordering = ['doc_type', '-uploaded_at']

    def __str__(self):
        return f'{self.get_doc_type_display()} — {self.staff.full_name}'

    @property
    def display_title(self) -> str:
        return self.title or self.get_doc_type_display()


class StaffAttendance(models.Model):
    """One staff member's attendance status for one day."""

    PRESENT = 'present'
    ABSENT = 'absent'
    LEAVE = 'leave'
    HALF_DAY = 'half_day'

    STATUS_CHOICES = [
        (PRESENT, 'Present'),
        (ABSENT, 'Absent'),
        (LEAVE, 'On Leave'),
        (HALF_DAY, 'Half Day'),
    ]

    # Statuses that mean the teacher/staff is not available.
    UNAVAILABLE_STATUSES = (ABSENT, LEAVE, HALF_DAY)

    school = models.ForeignKey(
        SchoolBranch, on_delete=models.CASCADE, db_column='school_id',
        related_name='staff_attendance',
    )
    session = models.ForeignKey(
        EduSession, on_delete=models.SET_NULL, null=True, blank=True,
        db_column='session_id', related_name='staff_attendance',
    )
    staff = models.ForeignKey(
        Staff, on_delete=models.CASCADE, db_column='staff_id', related_name='attendance',
    )

    # AD date is canonical for queries; BS is derived for display only.
    date = models.DateField(help_text='AD date (canonical). BS is derived for display.')

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PRESENT)
    remarks = models.CharField(max_length=255, blank=True)

    # Time-tracking — populated from biometric punches (or entered manually).
    first_in = models.TimeField(null=True, blank=True)
    last_out = models.TimeField(null=True, blank=True)
    worked_minutes = models.PositiveIntegerField(default=0)
    # Overtime: any work on a school holiday, or time beyond the expected shift.
    is_holiday = models.BooleanField(default=False)
    overtime_minutes = models.PositiveIntegerField(default=0)
    is_overtime = models.BooleanField(default=False)
    source = models.CharField(
        max_length=10,
        choices=[('manual', 'Manual'), ('device', 'Device')],
        default='manual',
    )

    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        db_column='recorded_by', related_name='staff_attendance_recorded',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'hrms_staff_attendance'
        ordering = ['-date', 'staff__full_name']
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'staff', 'date'],
                name='hrms_att_school_staff_date_uniq',
            ),
        ]
        indexes = [
            models.Index(fields=['school', 'date'], name='hrms_att_school_date_idx'),
        ]

    def __str__(self):
        return f'{self.staff_id} · {self.date} · {self.status}'

    @property
    def bs_date_display(self) -> str:
        """BS date as 'YYYY-MM-DD' (display only)."""
        bs = nepali_datetime.date.from_datetime_date(self.date)
        return f'{bs.year:04d}-{bs.month:02d}-{bs.day:02d}'

    @property
    def is_unavailable(self) -> bool:
        """True when the staff member cannot teach/work on this day."""
        return self.status in self.UNAVAILABLE_STATUSES

    @staticmethod
    def _hm(minutes) -> str:
        """Format a minute count as 'Xh Ym' (or '—' when zero)."""
        minutes = int(minutes or 0)
        if minutes <= 0:
            return '—'
        return f'{minutes // 60}h {minutes % 60:02d}m'

    @property
    def worked_display(self) -> str:
        return self._hm(self.worked_minutes)

    @property
    def overtime_display(self) -> str:
        return self._hm(self.overtime_minutes)


class StaffRole(models.Model):
    """A school-defined staff designation (e.g. 'Lab Assistant', 'Warden').

    Kept separate from ``Staff.role``, which is a fixed *category* driving
    teaching/attendance logic. This is a free-form, per-school label used for
    display and filtering.
    """

    school = models.ForeignKey(
        SchoolBranch, on_delete=models.CASCADE, db_column='school_id',
        related_name='staff_roles',
    )
    name = models.CharField(max_length=80)
    sort_order = models.PositiveSmallIntegerField(default=0)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'hrms_staff_role'
        ordering = ['sort_order', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'name'], name='hrms_role_school_name_uniq',
            ),
        ]

    def __str__(self):
        return self.name


class StaffGroup(models.Model):
    """A free-form team of staff (e.g. 'Junior Grade', 'Dance Group').

    Membership is curated manually; a group can have several managers (leads).
    """

    school = models.ForeignKey(
        SchoolBranch, on_delete=models.CASCADE, db_column='school_id',
        related_name='staff_groups',
    )
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=255, blank=True)
    color = models.CharField(max_length=20, blank=True)  # Tabler color name
    # Optional duty window for this group. When set, it defines the expected
    # shift used to compute outside-shift overtime for the group's members.
    work_start = models.TimeField(null=True, blank=True, help_text='Expected shift start.')
    work_end = models.TimeField(null=True, blank=True, help_text='Expected shift end.')
    active = models.BooleanField(default=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        db_column='created_by', related_name='created_staff_groups',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'hrms_staff_group'
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'name'], name='hrms_group_school_name_uniq',
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def member_count(self) -> int:
        return self.memberships.count()

    @property
    def manager_count(self) -> int:
        return self.memberships.filter(is_manager=True).count()


class StaffGroupMembership(models.Model):
    """Links a staff member to a group; ``is_manager`` marks a group lead."""

    group = models.ForeignKey(
        StaffGroup, on_delete=models.CASCADE, db_column='group_id',
        related_name='memberships',
    )
    staff = models.ForeignKey(
        Staff, on_delete=models.CASCADE, db_column='staff_id',
        related_name='group_memberships',
    )
    is_manager = models.BooleanField(default=False)

    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        db_column='added_by', related_name='added_staff_group_memberships',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'hrms_staff_group_membership'
        ordering = ['-is_manager', 'staff__full_name']
        constraints = [
            models.UniqueConstraint(
                fields=['group', 'staff'], name='hrms_gm_group_staff_uniq',
            ),
        ]

    def __str__(self):
        return f'{self.staff.full_name} in {self.group.name}'


class HRMSSettings(models.Model):
    """Per-school HRMS settings (one row per school).

    ``work_start`` / ``work_end`` define the default expected shift used to
    compute outside-shift overtime. A staff group's own ``work_start`` /
    ``work_end`` (see :class:`StaffGroup`) overrides this default for its
    members.
    """

    school = models.OneToOneField(
        SchoolBranch, on_delete=models.CASCADE, db_column='school_id',
        related_name='hrms_settings',
    )
    work_start = models.TimeField(null=True, blank=True, help_text='Default expected shift start.')
    work_end = models.TimeField(null=True, blank=True, help_text='Default expected shift end.')
    auto_sync_device = models.BooleanField(
        default=True,
        help_text='Auto-mark Present from device punches (manual leave/absent/half-day are kept).',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'hrms_settings'

    def __str__(self):
        return f'HRMS settings for school {self.school_id}'


class BiometricDevice(models.Model):
    """A ZKTeco (or compatible) biometric terminal registered to a school.

    Incoming device traffic is routed to a school by the terminal's serial
    number (``serial_number``), which the device sends as ``SN``.
    """

    school = models.ForeignKey(
        SchoolBranch, on_delete=models.CASCADE, db_column='school_id',
        related_name='biometric_devices',
    )
    serial_number = models.CharField(
        max_length=80, unique=True, help_text='Device SN sent by the terminal.',
    )
    name = models.CharField(max_length=120)
    location = models.CharField(max_length=120, blank=True)
    model_name = models.CharField(max_length=80, blank=True)
    active = models.BooleanField(default=True)

    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_punch_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'hrms_biometric_device'
        ordering = ['school', 'name']

    def __str__(self):
        return f'{self.name} ({self.serial_number})'


class StaffPunch(models.Model):
    """A raw attendance punch read from a biometric device.

    A staff member may punch many times a day (multiple check-ins/outs), so
    this stores one row per punch; :class:`StaffAttendance` holds the daily
    rollup.
    """

    STATE_IN = 'in'
    STATE_OUT = 'out'
    STATE_UNKNOWN = 'unknown'
    STATE_CHOICES = [
        (STATE_IN, 'Check-in'),
        (STATE_OUT, 'Check-out'),
        (STATE_UNKNOWN, 'Unknown'),
    ]

    SOURCE_PUSH = 'device_push'
    SOURCE_PULL = 'device_pull'
    SOURCE_MANUAL = 'manual'
    SOURCE_CHOICES = [
        (SOURCE_PUSH, 'Device (push)'),
        (SOURCE_PULL, 'Device (pull)'),
        (SOURCE_MANUAL, 'Manual'),
    ]

    school = models.ForeignKey(
        SchoolBranch, on_delete=models.CASCADE, db_column='school_id',
        related_name='staff_punches',
    )
    device = models.ForeignKey(
        BiometricDevice, on_delete=models.SET_NULL, null=True, blank=True,
        db_column='device_id', related_name='punches',
    )
    staff = models.ForeignKey(
        Staff, on_delete=models.SET_NULL, null=True, blank=True,
        db_column='staff_id', related_name='punches',
    )
    device_pin = models.CharField(max_length=40, help_text='PIN/ID as sent by the device.')
    punch_time = models.DateTimeField()
    punch_date = models.DateField(help_text='AD date of punch_time (denormalised for queries).')
    punch_state = models.CharField(max_length=10, choices=STATE_CHOICES, default=STATE_UNKNOWN)
    source = models.CharField(max_length=12, choices=SOURCE_CHOICES, default=SOURCE_PUSH)
    raw = models.CharField(max_length=255, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'hrms_staff_punch'
        ordering = ['-punch_time']
        constraints = [
            # Dedupe re-uploads from the same device. MySQL treats NULLs as
            # distinct, so manual/pull punches without a device are unaffected.
            models.UniqueConstraint(
                fields=['device', 'device_pin', 'punch_time'],
                name='hrms_punch_device_pin_time_uniq',
            ),
        ]
        indexes = [
            models.Index(fields=['school', 'punch_date'], name='hrms_punch_school_date_idx'),
            models.Index(fields=['staff', 'punch_date'], name='hrms_punch_staff_date_idx'),
        ]

    def __str__(self):
        return f'{self.device_pin} @ {self.punch_time}'

    def save(self, *args, **kwargs):
        if self.punch_time and timezone.is_naive(self.punch_time):
            self.punch_time = timezone.make_aware(self.punch_time)
        if self.punch_time:
            self.punch_date = timezone.localtime(self.punch_time).date()
        super().save(*args, **kwargs)

