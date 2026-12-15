from django.db import migrations


# The HRMS app (staff registry, documents, staff attendance) was added after the
# module subscription system shipped, so migration 0028 never granted it to
# existing schools. Grant it here (mirroring 0036_grant_timetable_module) so it
# shows up in each school's "My Apps" switcher.
GRANTED_MODULE = 'hrms'


def grant_hrms_to_existing_schools(apps, schema_editor):
    SchoolBranch = apps.get_model('sms', 'SchoolBranch')
    SchoolModuleSubscription = apps.get_model('sms', 'SchoolModuleSubscription')

    rows = [
        SchoolModuleSubscription(school_id=school.id, module_key=GRANTED_MODULE, active=True)
        for school in SchoolBranch.objects.all()
    ]
    SchoolModuleSubscription.objects.bulk_create(rows, ignore_conflicts=True)


def remove_hrms_grant(apps, schema_editor):
    SchoolModuleSubscription = apps.get_model('sms', 'SchoolModuleSubscription')
    SchoolModuleSubscription.objects.filter(module_key=GRANTED_MODULE).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('sms', '0036_grant_timetable_module'),
    ]

    operations = [
        migrations.RunPython(grant_hrms_to_existing_schools, remove_hrms_grant),
    ]
