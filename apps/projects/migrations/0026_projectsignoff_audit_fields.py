from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('projects', '0025_project_status_locked'),
    ]

    operations = [
        migrations.AddField(
            model_name='projectsignoff',
            name='client_representative_ip',
            field=models.GenericIPAddressField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='projectsignoff',
            name='consultant_ip',
            field=models.GenericIPAddressField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='projectsignoff',
            name='on_behalf',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='projectsignoff',
            name='signed_by',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='project_signoffs',
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
