from django.urls import path

from . import iclock, views

app_name = 'hrms'

urlpatterns = [
    path('', views.hrms_dashboard, name='dashboard'),
    path('attendance/', views.staff_attendance, name='attendance'),
    path('attendance/monthly/', views.attendance_monthly, name='attendance_monthly'),
    path('attendance/yearly/', views.attendance_yearly, name='attendance_yearly'),
    path('attendance/export/daily/', views.export_daily_excel, name='export_daily'),
    path('attendance/export/monthly/', views.export_monthly_excel, name='export_monthly'),
    path('attendance/export/yearly/', views.export_yearly_excel, name='export_yearly'),
    path('staff/', views.staff_list, name='staff_list'),
    path('staff/add/', views.staff_add, name='staff_add'),
    path('staff/<int:staff_id>/', views.staff_detail, name='staff_detail'),
    path('staff/<int:staff_id>/edit/', views.staff_edit, name='staff_edit'),
    path('staff/<int:staff_id>/documents/add/', views.staff_document_add, name='staff_document_add'),
    path('staff/<int:staff_id>/documents/<int:doc_id>/delete/',
         views.staff_document_delete, name='staff_document_delete'),

    # Custom roles
    path('roles/', views.staff_roles, name='staff_roles'),
    path('roles/<int:role_id>/edit/', views.staff_role_edit, name='staff_role_edit'),
    path('roles/<int:role_id>/delete/', views.staff_role_delete, name='staff_role_delete'),

    # Staff groups
    path('groups/', views.staff_groups, name='staff_groups'),
    path('groups/<int:group_id>/', views.staff_group_detail, name='staff_group_detail'),
    path('groups/<int:group_id>/delete/', views.staff_group_delete, name='staff_group_delete'),

    # Biometric devices & punches
    path('devices/', views.devices, name='devices'),
    path('devices/add/', views.device_add, name='device_add'),
    path('devices/<int:device_id>/edit/', views.device_edit, name='device_edit'),
    path('devices/<int:device_id>/delete/', views.device_delete, name='device_delete'),
    path('punches/', views.punches, name='punches'),
    path('punches/map/', views.punch_map, name='punch_map'),
    path('settings/', views.hrms_settings, name='settings'),

    # ZKTeco ADMS/ICLock push endpoints (called by the device itself)
    path('iclock/cdata', iclock.cdata, name='iclock_cdata'),
    path('iclock/getrequest', iclock.getrequest, name='iclock_getrequest'),
    path('iclock/ping', iclock.ping, name='iclock_ping'),
    path('iclock/devicecmd', iclock.devicecmd, name='iclock_devicecmd'),
]
