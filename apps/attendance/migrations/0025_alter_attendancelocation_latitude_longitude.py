from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0024_unique_open_checkin_per_employee'),
    ]

    operations = [
        migrations.AlterField(
            model_name='attendancelocation',
            name='latitude',
            field=models.DecimalField(blank=True, decimal_places=6, max_digits=9, null=True),
        ),
        migrations.AlterField(
            model_name='attendancelocation',
            name='longitude',
            field=models.DecimalField(blank=True, decimal_places=6, max_digits=9, null=True),
        ),
    ]
