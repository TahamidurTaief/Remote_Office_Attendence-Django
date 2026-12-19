from django.db import migrations, models


def mark_hvac_project_types(apps, schema_editor):
    ProjectType = apps.get_model('projects', 'ProjectType')
    ProjectType.objects.filter(name__icontains='hvac').update(requires_hvac_fields=True)


class Migration(migrations.Migration):

    dependencies = [
        ('projects', '0026_projectsignoff_audit_fields'),
    ]

    operations = [
        migrations.AddField(
            model_name='projecttype',
            name='requires_hvac_fields',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='projectmaterial',
            name='last_alert_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddIndex(
            model_name='project',
            index=models.Index(fields=['status', 'branch'], name='projects_pr_status_f29d18_idx'),
        ),
        migrations.AddIndex(
            model_name='projecttask',
            index=models.Index(fields=['project', 'order'], name='projects_pr_project_743b2a_idx'),
        ),
        migrations.AddIndex(
            model_name='projecttask',
            index=models.Index(fields=['responsible_person', 'status'], name='projects_pr_respons_4cf0ef_idx'),
        ),
        migrations.RunPython(mark_hvac_project_types, migrations.RunPython.noop),
    ]
