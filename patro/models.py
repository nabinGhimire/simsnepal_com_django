"""patro (Nepali Patro / Calendar) models.

The calendar is the single source of truth for school events and holidays.

An event may be a plain calendar entry (a notice, an activity) or a
holiday that affects attendance. Whether a given class is on holiday is
decided by the event's *scope*:

  * ``applies_to_all=True`` — the event applies to every class, and any
    ``exclude`` scope rows subtract the listed classes (this is how
    "holiday for all but a few classes" is modelled).
  * ``applies_to_all=False`` — the event applies only to the ``include``
    scope rows; ``exclude`` rows still subtract.

A scope row is ``(grade, section)``: ``grade=None`` means every grade,
``section=None`` means every section of that grade. The precedence rule is
simply *exclude beats include*.

Attendance reads holidays from here via ``patro.services``.
"""

from django.contrib.auth.models import User
from django.db import models

from sms.models import EduSession, SchoolBranch, SchoolGrade, Section
from nepali_datetime_field.models import NepaliDateField

# Mon=1, Tue=2, Wed=4, Thu=8, Fri=16, Sat=32, Sun=64
ALL_DAYS = 127


class CalendarEvent(models.Model):
    EVENT_TYPES = [
        ('holiday', 'Holiday'),
        ('festival', 'Festival'),
        ('exam', 'Exam'),
        ('meeting', 'Meeting'),
        ('activity', 'Activity'),
        ('notice', 'Notice'),
        ('milestone', 'Academic Milestone'),
        ('other', 'Other'),
    ]

    school = models.ForeignKey(
        SchoolBranch, on_delete=models.CASCADE, related_name='calendar_events'
    )
    session = models.ForeignKey(
        EduSession, on_delete=models.SET_NULL, blank=True, null=True,
        related_name='calendar_events'
    )

    event_type = models.CharField(max_length=20, choices=EVENT_TYPES, default='holiday')
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)

    date_from = models.DateField()
    date_to = models.DateField()
    nepali_date_from = NepaliDateField(blank=True, null=True)
    nepali_date_to = NepaliDateField(blank=True, null=True)

    days_of_week = models.PositiveSmallIntegerField(
        default=ALL_DAYS,
        help_text='Bitmask Mon=1 … Sun=64. 127 = every day.',
    )

    start_time = models.TimeField(blank=True, null=True, help_text='Optional start time.')
    end_time = models.TimeField(blank=True, null=True, help_text='Optional end time.')

    applies_to_all = models.BooleanField(
        default=True,
        help_text='Applies to every class. Exclude scopes subtract listed classes.',
    )
    affects_attendance = models.BooleanField(
        default=False,
        help_text='Exclude these days from attendance counts (a holiday).',
    )

    is_active = models.BooleanField(default=True)

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, blank=True, null=True,
        related_name='calendar_events_created'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date_from', 'title']

    def __str__(self):
        return f"{self.title} ({self.date_from} – {self.date_to})"

    @property
    def day_count(self):
        return (self.date_to - self.date_from).days + 1

    def _scope_text(self, scope):
        if scope.grade_id:
            label = f"Grade {scope.grade.grade_name}"
            if scope.section_id:
                label += f" - {scope.section.section}"
            return label
        return 'All classes'

    @property
    def scope_label(self):
        scopes = list(self.scopes.all())
        if self.applies_to_all:
            base = 'All classes'
        else:
            includes = [s for s in scopes if s.relation == CalendarEventScope.INCLUDE]
            base = ', '.join(self._scope_text(s) for s in includes) if includes else 'No classes'
        excludes = [s for s in scopes if s.relation == CalendarEventScope.EXCLUDE]
        if excludes:
            base += ' · except ' + ', '.join(self._scope_text(s) for s in excludes)
        return base

    @property
    def time_label(self):
        if not self.start_time:
            return ''
        label = self.start_time.strftime('%I:%M %p').lstrip('0')
        if self.end_time:
            label += ' – ' + self.end_time.strftime('%I:%M %p').lstrip('0')
        return label

    @property
    def audience_label(self):
        return ', '.join(a.get_audience_display() for a in self.audiences.all())


class CalendarEventScope(models.Model):
    INCLUDE = 'include'
    EXCLUDE = 'exclude'
    RELATION_CHOICES = [
        (INCLUDE, 'Include'),
        (EXCLUDE, 'Exclude'),
    ]

    event = models.ForeignKey(
        CalendarEvent, on_delete=models.CASCADE, related_name='scopes'
    )
    relation = models.CharField(max_length=10, choices=RELATION_CHOICES, default=INCLUDE)
    grade = models.ForeignKey(
        SchoolGrade, on_delete=models.CASCADE, blank=True, null=True,
        related_name='calendar_scopes'
    )
    section = models.ForeignKey(
        Section, on_delete=models.CASCADE, blank=True, null=True,
        related_name='calendar_scopes'
    )

    class Meta:
        ordering = ['relation', 'grade_id', 'section_id']

    def __str__(self):
        return f"{self.relation} g={self.grade_id} s={self.section_id}"


class CalendarEventAudience(models.Model):
    """People-group audience for an event (mainly meetings and notices).

    Orthogonal to :class:`CalendarEventScope`, which targets student classes.
    A meeting can be for several groups at once ("All teachers" + "All
    parents"). Narrowing to specific classes is done with the event's class
    scope, so this only records *which people*. Reusable by HR later.
    """

    AUDIENCES = [
        ('all', 'Whole school'),
        ('teachers', 'All teachers'),
        ('staff', 'All staff'),
        ('students', 'All students'),
        ('parents', 'All parents'),
        ('management', 'Management'),
    ]

    event = models.ForeignKey(
        CalendarEvent, on_delete=models.CASCADE, related_name='audiences'
    )
    audience = models.CharField(max_length=20, choices=AUDIENCES, default='teachers')

    class Meta:
        ordering = ['audience']

    def __str__(self):
        return self.get_audience_display()
