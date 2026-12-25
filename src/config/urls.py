import posixpath
from pathlib import Path

from django.contrib import admin
from django.urls import path, include, re_path
from django.views.static import serve
from django.contrib.auth import views as auth_views
from django.conf import settings
from django.http import Http404
from accounts.forms import EmailOrUsernameAuthenticationForm

urlpatterns = [
    path("admin/", admin.site.urls),

    path("accounts/", include("accounts.urls")),

    path(
        "login/",
        auth_views.LoginView.as_view(
            template_name="accounts/login.html",
            authentication_form=EmailOrUsernameAuthenticationForm,
        ),
        name="login",
    ),
    path("logout/", auth_views.LogoutView.as_view(next_page="/"), name="logout"),

    path("", include("core.urls")),
    path("works/", include("works.urls")),
    path("guide/", include("guide.urls")),
    path("calendar/personal/", include("events.urls")),
]

# Файлы работ и справочника отдают отдельные view с проверкой доступа.
PUBLIC_MEDIA_DIRS = ("profile_photos", "platform_news")


def public_media(request, path):
    # serve() сам схлопывает "..", поэтому папку проверяем уже у нормализованного пути
    path = posixpath.normpath(path).lstrip("/")
    directory, _, filename = path.partition("/")
    if directory not in PUBLIC_MEDIA_DIRS or "/" in filename:
        raise Http404
    if Path(filename).suffix.lower() not in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif"}:
        raise Http404
    root = Path(settings.MEDIA_ROOT) / directory
    if root.is_symlink() or (root / filename).is_symlink():
        raise Http404
    return serve(request, filename, document_root=root)


urlpatterns += [re_path(r"^media/(?P<path>.+)$", public_media)]
