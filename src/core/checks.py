from django.conf import settings
from django.core.checks import Error, Tags, register


@register(Tags.security, deploy=True)
def check_database_password(app_configs, **kwargs):
    db = settings.DATABASES["default"]
    if db["ENGINE"] == "django.db.backends.postgresql" and db.get("PASSWORD") in (
        None, "", "science_password", "replace-with-a-long-random-password",
    ):
        return [Error("Для PostgreSQL нужен уникальный пароль вместо значения из примера.", id="core.E001")]
    return []
