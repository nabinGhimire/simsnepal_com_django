from django.db import migrations


OLD_DEFAULT_DAILY_MESSAGE = (
    "अदरणीय अभिभावक ज्यू,\n\n"
    "{{student_name}} आज विद्यालयमा अनुपस्थित छन्/छिन् ।\n\n"
    "धन्यवाद ।"
)
NEW_DEFAULT_DAILY_MESSAGE = (
    "अदरणीय अभिभावक ज्यू,\n\n"
    "{{student_name}} मिति {{attendance_date}} मा विद्यालयमा अनुपस्थित "
    "छन्/छिन् ।\n\n"
    "धन्यवाद ।"
)


def update_default_daily_template(apps, schema_editor):
    AttendanceMessageTemplate = apps.get_model(
        'attendance', 'AttendanceMessageTemplate',
    )
    database = schema_editor.connection.alias
    AttendanceMessageTemplate.objects.using(database).filter(
        name='Default daily absence alert',
        message_template=OLD_DEFAULT_DAILY_MESSAGE,
    ).update(message_template=NEW_DEFAULT_DAILY_MESSAGE)


def restore_default_daily_template(apps, schema_editor):
    AttendanceMessageTemplate = apps.get_model(
        'attendance', 'AttendanceMessageTemplate',
    )
    database = schema_editor.connection.alias
    AttendanceMessageTemplate.objects.using(database).filter(
        name='Default daily absence alert',
        message_template=NEW_DEFAULT_DAILY_MESSAGE,
    ).update(message_template=OLD_DEFAULT_DAILY_MESSAGE)


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0007_attendancemessagetemplate_template_type_and_more'),
    ]

    operations = [
        migrations.RunPython(
            update_default_daily_template,
            restore_default_daily_template,
        ),
    ]
