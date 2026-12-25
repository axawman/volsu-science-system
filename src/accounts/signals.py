from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Profile


@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, raw, **kwargs):
    # При loaddata профиль загружается из той же резервной копии.
    if created and not raw:
        Profile.objects.create(user=instance, full_name=instance.username)
