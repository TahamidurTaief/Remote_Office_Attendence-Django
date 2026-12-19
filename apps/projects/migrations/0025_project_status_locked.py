from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('projects', '0024_gantt_import_batch'),
    ]

    operations = [
        migrations.AddField(
            model_name='project',
            name='status_locked',
            field=models.BooleanField(
                default=False,
                help_text='When enabled, manual project status is preserved instead of auto-updating from tasks.',
            ),
        ),
    ]
