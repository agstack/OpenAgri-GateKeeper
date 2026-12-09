# aegis/signals.py
"""Signal handlers of the aegis app."""

from django.db.models.signals import post_save
from django.dispatch import receiver

from aegis.models import PermissionMaster, ServiceMaster


@receiver(post_save, sender=ServiceMaster)
def seed_standard_permissions(sender, instance, created, **kwargs):
    """When a service is created, creates its add, edit, view and delete PermissionMaster rows."""
    if not created:
        return
    existing = set(PermissionMaster.objects.filter(service=instance).values_list("action", flat=True))
    PermissionMaster.objects.bulk_create([
        PermissionMaster(service=instance, action=action, status=1)
        for action, _ in PermissionMaster.ACTION_CHOICES
        if action not in existing
    ])
