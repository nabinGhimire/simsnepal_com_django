from django.db import migrations


# Common designations seeded for every existing school so the custom-role
# picker isn't empty on day one. All of these are editable and deletable.
DEFAULT_ROLES = [
    'Class Teacher',
    'Subject Teacher',
    'Grade Coordinator',
    'Lab Assistant',
    'Librarian',
    'Warden',
    'Counselor',
]


def seed_default_roles(apps, schema_editor):
    SchoolBranch = apps.get_model('sms', 'SchoolBranch')
    StaffRole = apps.get_model('hrms', 'StaffRole')

    rows = [
        StaffRole(school_id=school.id, name=name, sort_order=index)
        for school in SchoolBranch.objects.all()
        for index, name in enumerate(DEFAULT_ROLES)
    ]
    StaffRole.objects.bulk_create(rows, ignore_conflicts=True)


def remove_seeded_roles(apps, schema_editor):
    StaffRole = apps.get_model('hrms', 'StaffRole')
    StaffRole.objects.filter(name__in=DEFAULT_ROLES).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('hrms', '0003_staffgroup_staffgroupmembership_staffrole_and_more'),
    ]

    operations = [
        migrations.RunPython(seed_default_roles, remove_seeded_roles),
    ]
