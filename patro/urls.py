from django.urls import path
from . import views

app_name = 'patro'

urlpatterns = [
    path('', views.calendar, name='calendar'),
    path('events/add/', views.event_add, name='event_add'),
    path('events/<int:pk>/edit/', views.event_edit, name='event_edit'),
    path('events/<int:pk>/delete/', views.event_delete, name='event_delete'),
]
