from django.db import migrations


OLD_DEFAULT_TEMPLATE = (
    "अदरणीय अभिभावक ज्यू,\n\n"
    "{{month_name}} महिनाको उपस्थिति विवरण:\n"
    "विद्यार्थी: {{student_name}}\n"
    "विद्यालय खुलेका दिन: {{total_school_days}}\n"
    "उपस्थित दिन: {{present_days}}\n"
    "जम्मा अनुपस्थित दिन: {{total_absent_days}}\n"
    "जानकारीसहित अनुपस्थित: {{informed_absent_days}}\n"
    "बिना जानकारी अनुपस्थित: {{uninformed_absent_days}}\n\n"
    "धन्यवाद ।"
)
NEW_DEFAULT_TEMPLATE = (
    "अदरणीय अभिभावक ज्यू,\n\n"
    "{{month_name}} महिनाको उपस्थिति विवरण:\n"
    "विद्यार्थी: {{student_name}}\n"
    "विद्यालय खुलेका दिन: {{total_school_days}}\n"
    "उपस्थित दिन: {{present_days}}\n"
    "जम्मा अनुपस्थित दिन: {{total_absent_days}}\n"
    "उपस्थिति रेकर्ड नभएका दिन: {{unrecorded_days}}\n"
    "जानकारीसहित अनुपस्थित: {{informed_absent_days}}\n"
    "बिना जानकारी अनुपस्थित: {{uninformed_absent_days}}\n\n"
    "धन्यवाद ।"
)


def update_default_template(apps, schema_editor):
    AttendanceMessageTemplate = apps.get_model(
        'attendance', 'AttendanceMessageTemplate',
    )
    AttendanceMessageTemplate.objects.using(
        schema_editor.connection.alias,
    ).filter(
        name='Default monthly attendance report',
        message_template=OLD_DEFAULT_TEMPLATE,
    ).update(message_template=NEW_DEFAULT_TEMPLATE)


def restore_default_template(apps, schema_editor):
    AttendanceMessageTemplate = apps.get_model(
        'attendance', 'AttendanceMessageTemplate',
    )
    AttendanceMessageTemplate.objects.using(
        schema_editor.connection.alias,
    ).filter(
        name='Default monthly attendance report',
        message_template=NEW_DEFAULT_TEMPLATE,
    ).update(message_template=OLD_DEFAULT_TEMPLATE)


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0009_attendancesettings_monthly_report_send_timing_and_more'),
    ]

    operations = [
        migrations.RunPython(update_default_template, restore_default_template),
    ]
