"""
Exam app models.

Migration shim: re-exports exam-domain models from sms.models, plus defines
exam-specific models that belong in this app.

Shared academic models (EduSession, GradeLevel, SchoolGrade, Section, Subject)
continue to import from sms.models directly in the views.
"""

from django.contrib.auth.models import User
from django.db import models
from nepali_datetime_field.models import NepaliDateField
from sms.models import (
    SchoolBranch,
    EduSession,
    SchoolGrade,
    Section,
    Subject,
    GradeFullMarks,
    LiveResult,
    ResultManagement,
    SchoolResultType,
    SchoolTerm,
    SchoolTermStatus,
    SchoolTerminology,
    WeightedResultManagement,
)


class GradeResultConfig(models.Model):
    """
    Per-grade result configuration for one academic session.

    Keyed by (school, year, grade) so:
    - Changing settings next year (new year row) does NOT alter how
      previous years' results are displayed.
    - Class 7 can use CAS while Class 8-10 use Exam in the same session.
    - When no row exists for a grade/session, the system falls back to
      the school-wide LiveResult / SchoolResultType defaults (old way).
    """

    SOURCE_CHOICES = [
        ("exam", "Exam"),
        ("cas", "CAS"),
    ]

    GRADING_TYPE_CHOICES = [
        (0, "LEGACY"),
        (1, "NON GRADE SYSTEM"),
        (2, "NEW GRADING SYSTEM"),
    ]

    LEDGER_TYPE_CHOICES = [
        (1, "MARKS"),
        (2, "GRADE"),
    ]

    CALCULATION_TYPE_CHOICES = [
        ("legacy", "LEGACY"),
        ("weighted", "WEIGHTED"),
    ]

    school = models.ForeignKey(SchoolBranch, on_delete=models.CASCADE)
    year = models.ForeignKey(EduSession, on_delete=models.CASCADE)
    grade = models.ForeignKey(SchoolGrade, on_delete=models.CASCADE)

    assessment_source = models.CharField(
        max_length=10,
        choices=SOURCE_CHOICES,
        default="exam",
        help_text="Which system produces the result for this grade.",
    )
    grading_type = models.IntegerField(
        choices=GRADING_TYPE_CHOICES,
        default=0,
        help_text="0=LEGACY, 1=NON GRADE SYSTEM, 2=NEW GRADING SYSTEM",
    )
    ledger_type = models.IntegerField(
        choices=LEDGER_TYPE_CHOICES,
        default=1,
        help_text="1=MARKS, 2=GRADE",
    )
    calculation_type = models.CharField(
        max_length=20,
        choices=CALCULATION_TYPE_CHOICES,
        default="legacy",
        help_text="legacy | weighted",
    )
    
    # Separate pass logic for Theory and Practical
    PASS_TYPE_CHOICES = [
        ("percentage", "Percentage"),
        ("gpa", "GPA"),
        ("marks", "Absolute Marks"),
    ]
    
    th_pass_type = models.CharField(
        max_length=15,
        choices=PASS_TYPE_CHOICES,
        default="percentage",
        help_text="Pass logic type for Theory",
    )
    th_pass_value = models.DecimalField(
        max_digits=5, decimal_places=2, default=35.00,
        help_text="Pass threshold for Theory (35% = 35.00, GPA 1.6 = 1.60, marks = absolute)"
    )
    
    pr_pass_type = models.CharField(
        max_length=15,
        choices=PASS_TYPE_CHOICES,
        default="percentage",
        help_text="Pass logic type for Practical",
    )
    pr_pass_value = models.DecimalField(
        max_digits=5, decimal_places=2, default=35.00,
        help_text="Pass threshold for Practical"
    )
    
    is_published = models.BooleanField(default=False)

    class Meta:
        unique_together = (("school", "year", "grade"),)
        verbose_name = "Grade Result Config"
        verbose_name_plural = "Grade Result Configs"

    def __str__(self):
        return f"{self.school.name} · {self.year.year} · {self.grade} · {self.assessment_source}"


class ExamRoutine(models.Model):
    """A named exam schedule for one school/session (e.g. "First Terminal 2083").

    Holds the date range and publish flag; the actual per-day, per-grade papers
    live in :class:`ExamRoutineSlot`. Surfaced read-only on the school calendar.
    """

    school = models.ForeignKey(
        SchoolBranch, on_delete=models.CASCADE, related_name="exam_routines"
    )
    session = models.ForeignKey(
        EduSession, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="exam_routines"
    )
    term = models.ForeignKey(
        SchoolTerm, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="exam_routines"
    )
    name = models.CharField(max_length=200)

    date_from = models.DateField()
    date_to = models.DateField()
    nepali_date_from = NepaliDateField(blank=True, null=True)
    nepali_date_to = NepaliDateField(blank=True, null=True)

    is_published = models.BooleanField(
        default=False,
        help_text="Visible to parents/students once published.",
    )

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, blank=True, null=True,
        related_name="exam_routines_created"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date_from", "name"]
        verbose_name = "Exam Routine"
        verbose_name_plural = "Exam Routines"

    def __str__(self):
        return self.name


class ExamRoutineSlot(models.Model):
    """One subject paper for a grade/section on one day at a given time.

    Different grades can sit the same paper at different times simply by using
    separate slot rows (e.g. Grade 9 & 10 at 08:00, the rest at 10:00).
    ``subject_name`` is free text so schools can type a paper even before their
    Subject list is configured.
    """

    routine = models.ForeignKey(
        ExamRoutine, on_delete=models.CASCADE, related_name="slots"
    )
    grade = models.ForeignKey(
        SchoolGrade, on_delete=models.CASCADE, related_name="exam_routine_slots"
    )
    section = models.ForeignKey(
        Section, on_delete=models.CASCADE, blank=True, null=True,
        related_name="exam_routine_slots"
    )
    subject_name = models.CharField(max_length=200)

    exam_date = models.DateField()
    nepali_exam_date = NepaliDateField(blank=True, null=True)
    start_time = models.TimeField()
    end_time = models.TimeField(blank=True, null=True)
    room = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ["exam_date", "start_time", "grade__grade_weight"]
        verbose_name = "Exam Routine Slot"
        verbose_name_plural = "Exam Routine Slots"

    def __str__(self):
        return f"{self.grade} · {self.subject_name} · {self.exam_date}"

    @property
    def class_label(self):
        label = f"Grade {self.grade.grade_name}"
        if self.section_id:
            label += f" - {self.section.section}"
        return label

    @property
    def time_label(self):
        label = self.start_time.strftime('%I:%M %p').lstrip('0')
        if self.end_time:
            label += ' – ' + self.end_time.strftime('%I:%M %p').lstrip('0')
        return label


# Re-export SMS models so existing exam.views imports keep working.
__all__ = [
    "GradeResultConfig",
    "ExamRoutine",
    "ExamRoutineSlot",
    "GradeFullMarks",
    "LiveResult",
    "ResultManagement",
    "SchoolResultType",
    "SchoolTerm",
    "SchoolTermStatus",
    "SchoolTerminology",
    "WeightedResultManagement",
]
