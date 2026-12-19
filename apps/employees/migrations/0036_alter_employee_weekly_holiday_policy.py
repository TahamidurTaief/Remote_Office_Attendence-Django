from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('employees', '0035_alter_employee_payment_method'),
    ]

    operations = [
        migrations.AlterField(
            model_name='employee',
            name='weekly_holiday_policy',
            field=models.CharField(blank=True, default='', max_length=100),
        ),
    ]
