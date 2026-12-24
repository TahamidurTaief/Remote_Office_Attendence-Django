from django.apps import AppConfig


class TenantsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.tenants"

    def ready(self):
        from fieldtrack.uploads import lock_down_pillow, watch_uploads
        lock_down_pillow()
        watch_uploads()
