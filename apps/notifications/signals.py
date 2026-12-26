from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from . import live, outbox
from .models import Notification


@receiver(post_save, sender=Notification)
def on_notification_saved(sender, instance, created, **kwargs):
    if created:
        announce([instance])
    else:
        live.changed([instance.recipient_id])


@receiver(post_delete, sender=Notification)
def on_notification_deleted(sender, instance, **kwargs):
    live.changed([instance.recipient_id])


def announce(notifications):
    """New rows: the open pages of the recipients notice them, and their devices get a push message."""
    live.changed([row.recipient_id for row in notifications])
    outbox.enqueue_pushes(notifications)
