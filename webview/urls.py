from django.urls import path
from . import views

urlpatterns = [
    path("api/auth-token/", views.generate_auth_token, name="generate_auth_token"),
    path("parent/homework/", views.parent_homework, name="parent_homework"),
    path("parent/result/", views.parent_result, name="parent_result"),
    path("parent/result/detail/", views.parent_result_detail, name="parent_result_detail"),
    path("parent/attendance/", views.parent_attendance, name="parent_attendance"),
    path("parent/calendar/", views.parent_calendar, name="parent_calendar"),
    path("parent/concerns/", views.parent_concerns, name="parent_concerns"),
    path("teacher/homework/", views.teacher_homework, name="teacher_homework"),
    path("teacher/marks/", views.teacher_marks, name="teacher_marks"),
    path("teacher/marks/entry/", views.teacher_marks_entry, name="teacher_marks_entry"),
    path("teacher/attendance/", views.teacher_attendance, name="teacher_attendance"),
    path("teacher/concerns/", views.teacher_concerns, name="teacher_concerns"),
]