import io
import json
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from PIL import Image

from .models import EmailCode
from .tests import code_from_last_email
from .views import _safe_extract_zip


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AccountSecurityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("student", "student@volsu.ru", "old-pass")
        self.password = {"password": "Replacement-42", "password_repeat": "Replacement-42"}

    def change_password(self, **fields):
        return self.client.post(reverse("change_profile_password"), self.password | fields)

    def test_password_change_needs_confirmation(self):
        self.client.force_login(self.user)
        for current in ("", "wrong"):
            response = self.change_password(current_password=current)
            self.assertIn("current_password", response.context["password_form"].errors)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("old-pass"))

    def test_password_validators_also_apply_in_profile(self):
        self.client.force_login(self.user)
        response = self.change_password(current_password="old-pass", password="1234567890", password_repeat="1234567890")
        self.assertIn("password", response.context["password_form"].errors)

    def login_by_email(self):
        self.client.post(reverse("send_login_code"), {"email": self.user.email})
        response = self.client.post(reverse("verify_login_code"), {
            "email": self.user.email, "code": code_from_last_email(),
        })
        self.assertEqual(response.status_code, 200)

    def test_email_login_allows_one_reset(self):
        self.login_by_email()
        self.assertRedirects(self.change_password(), reverse("profile"))
        self.assertIn("current_password", self.change_password().context["password_form"].errors)

    def test_expired_email_confirmation_requires_password(self):
        self.login_by_email()
        session = self.client.session
        session["password_reset_until"] = 1
        session.save()
        self.assertIn("current_password", self.change_password().context["password_form"].errors)

    def test_code_bound_to_current_account(self):
        self.client.post(reverse("send_login_code"), {"email": self.user.email})
        self.user.set_password("another-password")
        self.user.save()
        response = self.client.post(reverse("verify_login_code"), {
            "email": self.user.email, "code": code_from_last_email(),
        })
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_unknown_and_duplicate_email_do_not_receive_login_code(self):
        User.objects.create_user("second", self.user.email.upper())
        for address in ("unknown@example.com", self.user.email):
            response = self.client.post(reverse("send_login_code"), {"email": address})
            self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    def test_invalid_registration_address_is_rejected_before_delivery(self):
        response = self.client.post(reverse("send_registration_code"), {"email": "not valid@volsu.ru"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(EmailCode.objects.exists())

    @override_settings(DJANGO_SUPERUSER_USERNAME="student", DJANGO_SUPERUSER_EMAIL="student@volsu.ru",
                       DJANGO_SUPERUSER_PASSWORD="test-admin-password")
    def test_initadmin_never_promotes_existing_user(self):
        with self.assertRaises(CommandError):
            call_command("initadmin")
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_superuser)
        self.assertFalse(self.user.profile.is_primary_admin)

    @override_settings(DJANGO_SUPERUSER_USERNAME="primary", DJANGO_SUPERUSER_EMAIL="primary@example.com",
                       DJANGO_SUPERUSER_PASSWORD="test-admin-password")
    def test_initadmin_is_idempotent(self):
        for _ in range(2):
            call_command("initadmin", stdout=io.StringIO())
        self.assertTrue(User.objects.get(username="primary").profile.is_primary_admin)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DataAccessTests(TransactionTestCase):
    def setUp(self):
        self.primary = User.objects.create_superuser("primary", "p@example.com", "admin-pass")
        self.primary.profile.is_primary_admin = True
        self.primary.profile.role = "admin"
        self.primary.profile.save()
        self.client.force_login(self.primary)
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        self.media = Path(media.name)
        self.enterContext(override_settings(MEDIA_ROOT=self.media))

    def test_public_photo_is_reencoded_without_metadata(self):
        photo = io.BytesIO()
        Image.new("RGB", (10, 10)).save(photo, "JPEG", comment=b"private-comment")
        response = self.client.post(reverse("edit_profile"), {
            "full_name": "Test", "photo": SimpleUploadedFile("avatar.jpg", photo.getvalue()),
        })
        self.assertRedirects(response, reverse("profile"))
        self.primary.profile.refresh_from_db()
        filename = self.primary.profile.photo.url
        self.assertTrue(filename.endswith(".png"))
        self.client.logout()
        data = b"".join(self.client.get(filename).streaming_content)
        self.assertEqual(Image.open(io.BytesIO(data)).format, "PNG")
        self.assertNotIn(b"private-comment", data)

    def test_only_public_image_types_are_served(self):
        directory = self.media / "platform_news"
        directory.mkdir()
        (directory / "note.txt").write_text("test")
        self.assertEqual(self.client.get("/media/platform_news/note.txt").status_code, 404)

    def test_staff_and_secondary_admin_cannot_transfer_data(self):
        for superuser in (False, True):
            user = User.objects.create_user(str(superuser), is_staff=True, is_superuser=superuser)
            self.client.force_login(user)
            for view in ("data_transfer", "export_data", "import_data"):
                self.assertEqual(self.client.post(reverse(view)).status_code, 403)

    def test_admin_cannot_change_primary_account_or_password(self):
        other = User.objects.create_superuser("other", "other@example.com", "other-pass")
        self.client.force_login(other)
        for view in ("admin:auth_user_change", "admin:auth_user_password_change"):
            response = self.client.post(reverse(view, args=[self.primary.pk]), {})
            self.assertEqual(response.status_code, 403)

    def test_staff_with_user_permission_cannot_grant_privileges(self):
        staff = User.objects.create_user("staff", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="change_user"))
        self.client.force_login(staff)
        response = self.client.post(reverse("admin:auth_user_changelist"), {
            "action": "make_admin", "_selected_action": staff.pk,
        })
        staff.refresh_from_db()
        self.assertFalse(staff.is_superuser)
        self.assertNotEqual(response.status_code, 500)

    def test_export_requires_post_and_does_not_include_codes(self):
        self.assertEqual(self.client.get(reverse("export_data")).status_code, 405)
        self.client.post(reverse("send_login_code"), {"email": self.primary.email})
        self.assertTrue(EmailCode.objects.exists())
        response = self.client.post(reverse("export_data"))
        self.assertIn("no-store", response["Cache-Control"])
        with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as archive:
            models = {obj["model"] for obj in json.loads(archive.read("data.json"))}
        self.assertIn("auth.user", models)
        self.assertNotIn("accounts.emailcode", models)
        self.assertNotIn("sessions.session", models)

    def test_restore_copy_with_media_and_logout(self):
        example = self.media / "example.txt"
        example.write_text("before")
        response = self.client.post(reverse("export_data"))
        upload = SimpleUploadedFile("backup.zip", b"".join(response.streaming_content))
        example.write_text("after")
        User.objects.create_user("new")
        response = self.client.post(reverse("import_data"), {"archive": upload})
        self.assertRedirects(response, reverse("login"))
        self.assertEqual(example.read_text(), "before")
        self.assertFalse(User.objects.filter(username="new").exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_archive_limits_checked_before_extraction(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("data.json", "[]")
        with patch("accounts.views.MAX_BACKUP_BYTES", 1), self.assertRaises(ValueError):
            _safe_extract_zip(data, self.media)
        self.assertFalse(list(self.media.iterdir()))

    def test_reject_unexpected_backup_paths(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("other/file.txt", "test")
        with self.assertRaises(ValueError):
            _safe_extract_zip(data, self.media)
        self.assertFalse(list(self.media.iterdir()))
