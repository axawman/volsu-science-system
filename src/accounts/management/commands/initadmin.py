from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = "Создаёт первичного администратора, не меняя права существующих пользователей"

    @transaction.atomic
    def handle(self, *args, **kwargs):
        User = get_user_model()
        username = settings.DJANGO_SUPERUSER_USERNAME
        email = settings.DJANGO_SUPERUSER_EMAIL
        password = settings.DJANGO_SUPERUSER_PASSWORD

        if not username or not email or not password:
            self.stdout.write(self.style.WARNING("Переменные суперпользователя не заданы"))
            return

        existing = User.objects.filter(username=username).first()
        if existing:
            if (existing.is_superuser and existing.is_staff and existing.profile.is_primary_admin
                    and existing.email.casefold() == email.casefold()):
                self.stdout.write(self.style.SUCCESS("Первичный администратор уже существует"))
                return
            raise CommandError("Имя первичного администратора занято. Права не изменены.")

        if User.objects.filter(email__iexact=email).exists():
            raise CommandError("Почта первичного администратора занята. Права не изменены.")
        if password == "replace-with-a-long-random-admin-password":
            raise CommandError("Задайте собственный пароль администратора.")

        user = User.objects.create_superuser(username=username, email=email, password=password)
        profile = user.profile
        profile.role = "admin"
        profile.is_primary_admin = True
        profile.save(update_fields=["role", "is_primary_admin"])
        self.stdout.write(self.style.SUCCESS("Первичный администратор создан"))
