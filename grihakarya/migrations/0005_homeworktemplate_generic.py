from django.db import migrations, models
import django.db.models.deletion


# The homework template was originally tied to a (grade, subject) pair, which made
# it impossible to reuse the same "Book Page / Question No" template everywhere.
# Templates are now school-wide, subject-agnostic fill-in forms: the admin writes
# a body with placeholders like ``{{page}}`` and the teacher fills the values.
class Migration(migrations.Migration):

    dependencies = [
        ('grihakarya', '0004_homework_entry_audit_log'),
        ('sms', '0037_grant_hrms_module'),
    ]

    operations = [
        migrations.DeleteModel(name='HomeworkTemplate'),
        migrations.CreateModel(
            name='HomeworkTemplate',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=255)),
                ('template_text', models.TextField()),
                ('is_active', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('school', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='hw_templates', to='sms.schoolbranch')),
            ],
            options={
                'ordering': ['name'],
            },
        ),
    ]
