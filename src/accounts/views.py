import django
import json
import logging
import shutil
import re
import smtplib
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.core.mail import BadHeaderError, send_mail
from django.core.management import call_command
from django.db.models import Prefetch
from django.db import connection, transaction
from django.core.management.color import no_style
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from .decorators import primary_admin_required
from .email_codes import CODE_TTL, RESEND_COOLDOWN, CodeError, issue_code, verify_code
from .forms import DataImportForm, GroupChatMessageForm, ProfileEditForm, ProfilePasswordForm, RegisterForm
from .models import EmailCode, GroupChatMessage, Profile
from .services import assign_study_group_from_email

BACKUP_FILENAME_PREFIX = "science_registry_backup"
FIXTURE_FILENAME = "data.json"
METADATA_FILENAME = "metadata.json"
MEDIA_DIRNAME = "media"
REGISTRATION_VERIFIED_SESSION_KEY = "registration_email_verified"
REGISTRATION_VERIFIED_TTL = timedelta(minutes=30)
GROUP_CHAT_ONLINE_WINDOW_SECONDS = 120

logger = logging.getLogger(__name__)

EXCLUDED_DUMPDATA_MODELS = [
    "admin.logentry",
    "sessions.session",
    "accounts.emailcode",
    "contenttypes",
    "auth.permission",
]

SEQUENCE_RESET_APPS = [
    "contenttypes",
    "auth",
    "accounts",
    "works",
    "discussions",
    "meetings",
    "events",
    "core",
    "guide",
]


def _normalize_email(email):
    return (email or "").strip().lower()


def _valid_email(email):
    try:
        validate_email(email)
    except ValidationError:
        return False
    return True


def _login_user(email):
    if not _valid_email(email):
        return None
    try:
        user = User.objects.get(email__iexact=email)
    except (User.DoesNotExist, User.MultipleObjectsReturned):
        return None
    return user if user.is_active else None


def _make_username_from_email(email):
    base_username = re.sub(r"[^a-zA-Z0-9_]", "_", email.split("@", 1)[0]).strip("_") or "user"
    username = base_username
    suffix = 1

    while User.objects.filter(username=username).exists():
        suffix += 1
        username = f"{base_username}_{suffix}"

    return username


def _send_code_email(email, purpose, subject, intro):
    """Выдаёт код и отправляет письмо. Возвращает JsonResponse с ошибкой или None."""
    user = _login_user(email) if purpose == EmailCode.PURPOSE_LOGIN else None
    try:
        code, record = issue_code(email, purpose, user=user)
    except CodeError as error:
        return JsonResponse({"error": str(error), "retry_after": error.retry_after}, status=429)

    # Для неизвестной почты действуют те же лимиты, но письмо не отправляется.
    if purpose == EmailCode.PURPOSE_LOGIN and user is None:
        return None

    minutes = int(CODE_TTL.total_seconds() // 60)
    try:
        send_mail(
            subject=subject,
            message=f"{intro}: {code}\n\nКод действует {minutes} минут.",
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            fail_silently=False,
        )
    except (BadHeaderError, OSError, smtplib.SMTPException, TimeoutError):
        logger.error("Ошибка отправки одноразового кода")
        # Письмо не ушло — не засчитываем запрос, чтобы можно было сразу повторить
        record.delete()
        return JsonResponse({"error": "Не удалось отправить письмо. Попробуйте позже."}, status=502)

    return None


def _registration_email_is_verified(request, email):
    verified = request.session.get(REGISTRATION_VERIFIED_SESSION_KEY)
    if not isinstance(verified, dict) or verified.get("email") != _normalize_email(email):
        return False
    return datetime.fromisoformat(verified["expires_at"]) >= timezone.now()


@require_POST
def send_registration_code(request):
    email = _normalize_email(request.POST.get("email"))

    if not _valid_email(email) or not email.endswith("@volsu.ru"):
        return JsonResponse({"error": "Введите почту в домене @volsu.ru."}, status=400)

    error_response = _send_code_email(
        email,
        EmailCode.PURPOSE_REGISTRATION,
        subject="Код подтверждения регистрации ScienceHub ВолГУ",
        intro="Ваш код подтверждения",
    )
    if error_response:
        return error_response

    return JsonResponse({
        "message": "Код отправлен на почту.",
        "resend_after": int(RESEND_COOLDOWN.total_seconds()),
    })


@require_POST
@sensitive_post_parameters("code")
def verify_registration_code(request):
    email = _normalize_email(request.POST.get("email"))

    try:
        verify_code(email, EmailCode.PURPOSE_REGISTRATION, request.POST.get("code"))
    except CodeError as error:
        return JsonResponse({"error": str(error)}, status=400)

    if User.objects.filter(email__iexact=email).exists():
        return JsonResponse({"error": "Эта почта уже зарегистрирована. Войдите в аккаунт."}, status=400)

    request.session.cycle_key()
    request.session[REGISTRATION_VERIFIED_SESSION_KEY] = {
        "email": email,
        "expires_at": (timezone.now() + REGISTRATION_VERIFIED_TTL).isoformat(),
    }
    return JsonResponse({"message": "Почта подтверждена."})


def _get_safe_login_redirect(request):
    redirect_to = request.POST.get("next") or request.GET.get("next") or settings.LOGIN_REDIRECT_URL
    if url_has_allowed_host_and_scheme(
        redirect_to,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect_to
    return settings.LOGIN_REDIRECT_URL


@require_POST
def send_login_code(request):
    email = _normalize_email(request.POST.get("email"))

    if not _valid_email(email):
        return JsonResponse({"error": "Введите корректный адрес почты."}, status=400)

    error_response = _send_code_email(
        email,
        EmailCode.PURPOSE_LOGIN,
        subject="Код входа ScienceHub ВолГУ",
        intro="Ваш код входа",
    )
    if error_response:
        return error_response

    return JsonResponse({
        "message": "Если аккаунт активен, код придёт на почту.",
        "resend_after": int(RESEND_COOLDOWN.total_seconds()),
    })


@require_POST
@sensitive_post_parameters("code")
def verify_login_code(request):
    email = _normalize_email(request.POST.get("email"))

    user = _login_user(email)
    try:
        verify_code(email, EmailCode.PURPOSE_LOGIN, request.POST.get("code"), user=user)
    except CodeError as error:
        return JsonResponse({"error": str(error)}, status=400)

    login(request, user)
    request.session.cycle_key()
    request.session["password_reset_user"] = user.pk
    request.session["password_reset_until"] = (timezone.now() + CODE_TTL).timestamp()
    return JsonResponse({"redirect_url": _get_safe_login_redirect(request)})


@sensitive_post_parameters("password1", "password2", "email_verification_code")
def register_view(request):
    if request.user.is_authenticated:
        return redirect("/accounts/profile/")

    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data["email"]

            if not _registration_email_is_verified(request, email):
                form.add_error("email", "Подтвердите почту кодом перед регистрацией.")
                return render(request, "accounts/register.html", {"form": form})

            if User.objects.filter(email__iexact=email).exists():
                form.add_error("email", "Эта почта уже зарегистрирована. Войдите в аккаунт.")
                return render(request, "accounts/register.html", {"form": form})

            user = form.save(commit=False)
            user.username = _make_username_from_email(email)
            user.email = email
            user.save()

            user.profile.full_name = form.cleaned_data["full_name"]
            user.profile.save()
            assign_study_group_from_email(user.profile)

            login(request, user)
            request.session.pop(REGISTRATION_VERIFIED_SESSION_KEY, None)
            return redirect("/")
    else:
        form = RegisterForm()

    return render(request, "accounts/register.html", {"form": form})


def _password_form(request, data=None):
    verified = (
        request.session.get("password_reset_user") == request.user.pk
        and request.session.get("password_reset_until", 0) > timezone.now().timestamp()
    )
    return ProfilePasswordForm(request.user, data, verified=verified)


@login_required
def profile_view(request):
    from works.models import Work

    works = Work.objects.filter(author=request.user).select_related("section").order_by("-updated_at")
    return render(request, "accounts/profile.html", {
        "profile": request.user.profile,
        "profile_user": request.user,
        "works": works,
        "is_own_profile": True,
        "password_form": _password_form(request),
        "show_password_form": False,
    })


def public_profile_view(request, username):
    from works.models import Work

    profile_user = get_object_or_404(
        User.objects.select_related("profile"),
        username=username,
    )
    works = Work.objects.filter(
        author=profile_user,
        status="published",
        visibility="public",
    ).select_related("section").order_by("-updated_at")

    return render(request, "accounts/profile.html", {
        "profile": profile_user.profile,
        "profile_user": profile_user,
        "works": works,
        "is_own_profile": request.user.is_authenticated and request.user == profile_user,
        "password_form": _password_form(request),
        "show_password_form": False,
    })


@login_required
@require_POST
@sensitive_post_parameters()
def change_profile_password_view(request):
    from works.models import Work

    form = _password_form(request, request.POST)
    if form.is_valid():
        request.user.set_password(form.cleaned_data["password"])
        request.user.save(update_fields=["password"])
        request.session.pop("password_reset_user", None)
        request.session.pop("password_reset_until", None)
        EmailCode.objects.filter(email__iexact=request.user.email, used_at__isnull=True).update(used_at=timezone.now())
        update_session_auth_hash(request, request.user)
        messages.success(request, "Пароль обновлен.")
        return redirect("/accounts/profile/")

    works = Work.objects.filter(author=request.user).select_related("section").order_by("-updated_at")
    return render(request, "accounts/profile.html", {
        "profile": request.user.profile,
        "profile_user": request.user,
        "works": works,
        "is_own_profile": True,
        "password_form": form,
        "show_password_form": True,
    })


@login_required
def edit_profile_view(request):
    profile = request.user.profile

    if request.method == "POST":
        form = ProfileEditForm(request.POST, request.FILES, instance=profile)
        if form.is_valid():
            form.save()
            return redirect("/accounts/profile/")
    else:
        form = ProfileEditForm(instance=profile)

    return render(request, "accounts/edit_profile.html", {"form": form})


def _get_user_study_group(user):
    profile = user.profile
    return profile.study_group or assign_study_group_from_email(profile)


def _touch_group_chat_presence(user):
    Profile.objects.filter(id=user.profile.id).update(last_seen_at=timezone.now())
    user.profile.last_seen_at = timezone.now()


def _get_online_member_ids(study_group):
    online_since = timezone.now() - timedelta(seconds=GROUP_CHAT_ONLINE_WINDOW_SECONDS)
    return set(
        study_group.members
        .filter(role="student", last_seen_at__gte=online_since)
        .values_list("user_id", flat=True)
    )


def _get_group_chat_members(study_group):
    return (
        study_group.members
        .select_related("user")
        .filter(role="student")
        .order_by("full_name", "user__username")
    )


def _get_group_chat_messages(study_group, user):
    chat_messages = (
        study_group.messages
        .filter(is_deleted=False)
        .exclude(hidden_for=user)
        .select_related("author", "author__profile", "reply_to", "reply_to__author", "reply_to__author__profile")
        .prefetch_related(
            Prefetch("read_by", queryset=User.objects.only("id")),
        )
        .order_by("-created_at", "-id")[:80]
    )
    chat_messages = list(reversed(chat_messages))
    unread_messages = [
        message
        for message in chat_messages
        if message.author_id != user.id
        and user.id not in {reader.id for reader in message.read_by.all()}
    ]

    for message in unread_messages:
        message.read_by.add(user)

    if unread_messages:
        chat_messages = list(
            study_group.messages
            .filter(is_deleted=False)
            .exclude(hidden_for=user)
            .filter(id__in=[message.id for message in chat_messages])
            .select_related("author", "author__profile", "reply_to", "reply_to__author", "reply_to__author__profile")
            .prefetch_related(Prefetch("read_by", queryset=User.objects.only("id")))
            .order_by("created_at", "id")
        )

    for message in chat_messages:
        message.has_been_read_by_others = any(
            reader.id != message.author_id
            for reader in message.read_by.all()
        )

    previous_author_id = None
    for message in chat_messages:
        message.starts_author_group = message.author_id != previous_author_id
        previous_author_id = message.author_id

    return chat_messages


def _group_chat_payload(request, study_group):
    members = _get_group_chat_members(study_group)
    online_member_ids = _get_online_member_ids(study_group)
    visible_online_member_ids = online_member_ids - {request.user.id}
    chat_messages = _get_group_chat_messages(study_group, request.user)
    html = render_to_string(
        "accounts/_group_chat_messages.html",
        {
            "chat_messages": chat_messages,
            "request": request,
        },
        request=request,
    )

    return {
        "html": html,
        "online_count": len(visible_online_member_ids),
        "online_member_ids": list(online_member_ids),
        "member_count": members.count(),
    }


def _group_chat_json_response(request, study_group):
    return JsonResponse(_group_chat_payload(request, study_group))


@login_required
def group_chat_view(request):
    profile = request.user.profile
    study_group = _get_user_study_group(request.user)

    if not study_group:
        return render(request, "accounts/group_chat.html", {
            "study_group": None,
            "members": [],
            "chat_messages": [],
            "message_form": GroupChatMessageForm(study_group=None),
            "online_member_ids": set(),
            "online_count": 0,
        })

    _touch_group_chat_presence(request.user)

    if request.method == "POST":
        message_form = GroupChatMessageForm(request.POST, study_group=study_group)
        if message_form.is_valid():
            message = message_form.save(commit=False)
            message.study_group = study_group
            message.author = request.user
            message.save()
            message.read_by.add(request.user)
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return _group_chat_json_response(request, study_group)
            return redirect("group_chat")
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"errors": message_form.errors}, status=400)
    else:
        message_form = GroupChatMessageForm(study_group=study_group)

    members = _get_group_chat_members(study_group)
    online_member_ids = _get_online_member_ids(study_group)
    visible_online_member_ids = online_member_ids - {request.user.id}
    chat_messages = _get_group_chat_messages(study_group, request.user)

    return render(request, "accounts/group_chat.html", {
        "study_group": study_group,
        "members": members,
        "online_member_ids": online_member_ids,
        "online_count": len(visible_online_member_ids),
        "member_count": members.count(),
        "chat_messages": chat_messages,
        "message_form": message_form,
    })


@login_required
@require_POST
def edit_group_chat_message_view(request, message_id):
    profile = request.user.profile
    study_group = _get_user_study_group(request.user)
    message = get_object_or_404(
        GroupChatMessage,
        id=message_id,
        author=request.user,
        study_group=study_group,
        is_deleted=False,
    )
    form = GroupChatMessageForm(request.POST, instance=message, study_group=study_group)

    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

    if form.is_valid():
        edited_message = form.save(commit=False)
        edited_message.save(update_fields=["text", "reply_to"])
        edited_message.mark_edited()
    elif is_ajax:
        return JsonResponse({"errors": form.errors}, status=400)

    if is_ajax:
        return _group_chat_json_response(request, study_group)

    return redirect("group_chat")


@login_required
@require_POST
def delete_group_chat_message_view(request, message_id):
    profile = request.user.profile
    study_group = _get_user_study_group(request.user)
    message = get_object_or_404(
        GroupChatMessage,
        id=message_id,
        study_group=study_group,
    )
    delete_scope = request.POST.get("scope", "me")

    if delete_scope == "all" and message.author == request.user and not message.is_deleted:
        message.mark_deleted()
    else:
        message.hidden_for.add(request.user)

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return _group_chat_json_response(request, study_group)

    return redirect("group_chat")


@login_required
def group_chat_updates_view(request):
    study_group = _get_user_study_group(request.user)
    if not study_group:
        return JsonResponse({"html": "", "online_count": 0, "online_member_ids": []})

    _touch_group_chat_presence(request.user)
    return _group_chat_json_response(request, study_group)


@login_required
def group_chat_message_readers_view(request, message_id):
    study_group = _get_user_study_group(request.user)
    message = get_object_or_404(
        GroupChatMessage.objects.prefetch_related("read_by", "read_by__profile"),
        id=message_id,
        author=request.user,
        study_group=study_group,
    )
    readers = [
        {
            "name": reader.profile.short_name,
            "url": request.build_absolute_uri(f"/accounts/users/{reader.username}/"),
        }
        for reader in message.read_by.all()
        if reader.id != request.user.id
    ]
    return JsonResponse({"readers": readers})


@primary_admin_required
def data_transfer_view(request):
    form = DataImportForm()
    return render(request, "accounts/data_transfer.html", {"form": form})


MAX_BACKUP_FILES = 10000
MAX_BACKUP_BYTES = 512 * 1024 * 1024


def _safe_extract_zip(archive_file, destination):
    destination = Path(destination).resolve()
    with zipfile.ZipFile(archive_file) as archive:
        members = archive.infolist()
        if len(members) > MAX_BACKUP_FILES or sum(m.file_size for m in members) > MAX_BACKUP_BYTES:
            raise ValueError("Превышен лимит распаковки архива (512 МиБ или 10 000 файлов).")
        paths = set()
        for member in members:
            name = member.filename
            path = Path(name)
            if (not path.parts or path.is_absolute() or ".." in path.parts or "\\" in name
                    or path in paths or not (destination / path).resolve().is_relative_to(destination)
                    or (name not in {FIXTURE_FILENAME, METADATA_FILENAME} and path.parts[0] != MEDIA_DIRNAME)):
                raise ValueError("Архив содержит недопустимые пути.")
            paths.add(path)
        archive.extractall(destination)


def _build_export_metadata():
    return {
        "format": 2,
        "project": "volsu-science-system",
        "exported_at": timezone.now().isoformat(),
        "fixture": FIXTURE_FILENAME,
        "media_dir": MEDIA_DIRNAME,
        "django_version": django.get_version(),
        "installed_apps": list(settings.INSTALLED_APPS),
    }


@primary_admin_required
@require_POST
@never_cache
def export_data_view(request):
    timestamp = timezone.now().strftime("%Y%m%d_%H%M%S")
    archive_name = f"{BACKUP_FILENAME_PREFIX}_{timestamp}.zip"
    # FileResponse закроет временный файл после передачи, в том числе при обрыве связи.
    output = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as fixture:
                call_command(
                    "dumpdata", format="json", indent=2, natural_foreign=True, natural_primary=True,
                    exclude=EXCLUDED_DUMPDATA_MODELS, stdout=fixture,
                )
                fixture.seek(0)
                with archive.open(FIXTURE_FILENAME, "w") as data:
                    shutil.copyfileobj(fixture.buffer, data)
            archive.writestr(METADATA_FILENAME, json.dumps(_build_export_metadata(), ensure_ascii=False))
            media_root = Path(settings.MEDIA_ROOT)
            for path in media_root.rglob("*"):
                if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(media_root.resolve()):
                    archive.write(path, Path(MEDIA_DIRNAME) / path.relative_to(media_root))

        output.seek(0)
        response = FileResponse(output, as_attachment=True, filename=archive_name)
        response["X-Backup-Format"] = "2"
        return response
    except Exception:
        output.close()
        raise


def _reset_sequences():
    app_models = []
    for app_label in SEQUENCE_RESET_APPS:
        app_models.extend(apps.get_app_config(app_label).get_models())

    sql_list = connection.ops.sequence_reset_sql(style=no_style(), model_list=app_models)
    if not sql_list:
        return

    with connection.cursor() as cursor:
        for sql in sql_list:
            cursor.execute(sql)


def _restore_database_from_fixture(fixture_path: Path):
    call_command("flush", interactive=False, verbosity=0)
    call_command("loaddata", str(fixture_path), verbosity=0)
    # Ранее созданные копии могли включать действующие коды.
    EmailCode.objects.all().delete()
    Session.objects.all().delete()
    if not Profile.objects.filter(is_primary_admin=True, user__is_superuser=True, user__is_active=True).exists():
        raise ValueError("Нет активного первичного администратора")
    _reset_sequences()


def _restore_media(media_dir: Path):
    media_root = Path(settings.MEDIA_ROOT)
    # MEDIA_ROOT может быть точкой монтирования Docker.
    media_root.mkdir(parents=True, exist_ok=True)
    for item in media_root.iterdir():
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)
        else:
            item.unlink()

    if not media_dir.exists():
        return

    for item in media_dir.iterdir():
        target = media_root / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)


def _backup_current_media(temp_dir: Path):
    media_root = Path(settings.MEDIA_ROOT)
    media_backup_dir = temp_dir / "media_backup"
    if media_root.exists():
        shutil.copytree(media_root, media_backup_dir, dirs_exist_ok=True)
    else:
        media_backup_dir.mkdir(parents=True, exist_ok=True)
    return media_backup_dir


@primary_admin_required
@require_POST
def import_data_view(request):
    form = DataImportForm(request.POST, request.FILES)
    if not form.is_valid():
        return render(request, "accounts/data_transfer.html", {"form": form})

    with tempfile.TemporaryDirectory(prefix="science_registry_import_") as temp:
        temp_dir = Path(temp)
        extract_dir = temp_dir / "extracted"
        fixture = extract_dir / FIXTURE_FILENAME
        metadata = extract_dir / METADATA_FILENAME
        try:
            _safe_extract_zip(form.cleaned_data["archive"], extract_dir)
            if not fixture.is_file() or not metadata.is_file():
                raise ValueError("В архиве отсутствуют данные или описание копии.")
            info = json.loads(metadata.read_text(encoding="utf-8"))
            if not isinstance(info, dict) or info.get("project") != "volsu-science-system" or info.get("format") != 2:
                raise ValueError("Неподдерживаемый формат резервной копии.")
        except (zipfile.BadZipFile, RuntimeError, OSError, ValueError):
            form.add_error("archive", "Проверьте формат архива, имена файлов и размер распакованных данных.")
            return render(request, "accounts/data_transfer.html", {"form": form})

        media_changed = False
        try:
            media_backup = _backup_current_media(temp_dir)
            with transaction.atomic():
                _restore_database_from_fixture(fixture)
                media_changed = True
                _restore_media(extract_dir / MEDIA_DIRNAME)
        except Exception as error:
            logger.error("Ошибка восстановления резервной копии (%s)", type(error).__name__)
            if media_changed:
                _restore_media(media_backup)
            form.add_error("archive", "Не удалось восстановить резервную копию. Проверьте журнал сервера.")
            return render(request, "accounts/data_transfer.html", {"form": form})

    logout(request)
    messages.success(request, "Данные успешно импортированы. Войдите снова.")
    return redirect("login")
