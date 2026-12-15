from django.contrib import admin

from .models import (
    Staff, StaffAttendance, StaffDocument,
    StaffGroup, StaffGroupMembership, StaffRole,
)

# panel/admin.py bulk-registers every model — unregister so we can re-register
# them with proper admin classes.
for _m in (Staff, StaffDocument, StaffAttendance, StaffRole, StaffGroup, StaffGroupMembership):
    try:
        admin.site.unregister(_m)
    except admin.NotRegistered:
        pass


class StaffDocumentInline(admin.TabularInline):
    model = StaffDocument
    extra = 0
    fields = ('doc_type', 'title', 'number', 'issued_date', 'file')


class StaffGroupMembershipInline(admin.TabularInline):
    model = StaffGroupMembership
    extra = 0
    fields = ('staff', 'is_manager')


@admin.register(Staff)
class StaffAdmin(admin.ModelAdmin):
    list_display = ('full_name', 'role', 'custom_role', 'school', 'phone', 'email', 'status')
    list_filter = ('role', 'status', 'school')
    search_fields = ('full_name', 'phone', 'email', 'staff_code')
    inlines = [StaffDocumentInline]


@admin.register(StaffDocument)
class StaffDocumentAdmin(admin.ModelAdmin):
    list_display = ('staff', 'doc_type', 'title', 'number', 'uploaded_at')
    list_filter = ('doc_type',)
    search_fields = ('staff__full_name', 'title', 'number')


@admin.register(StaffAttendance)
class StaffAttendanceAdmin(admin.ModelAdmin):
    list_display = ('staff', 'date', 'status', 'school')
    list_filter = ('status', 'date', 'school')
    search_fields = ('staff__full_name',)
    date_hierarchy = 'date'


@admin.register(StaffRole)
class StaffRoleAdmin(admin.ModelAdmin):
    list_display = ('name', 'school', 'sort_order', 'active')
    list_filter = ('active', 'school')
    search_fields = ('name',)


@admin.register(StaffGroup)
class StaffGroupAdmin(admin.ModelAdmin):
    list_display = ('name', 'school', 'color', 'active')
    list_filter = ('active', 'school')
    search_fields = ('name',)
    inlines = [StaffGroupMembershipInline]


@admin.register(StaffGroupMembership)
class StaffGroupMembershipAdmin(admin.ModelAdmin):
    list_display = ('group', 'staff', 'is_manager')
    list_filter = ('is_manager', 'group')
    search_fields = ('staff__full_name', 'group__name')
