from io import BytesIO
from uuid import uuid4

from django import forms
from django.contrib.auth import authenticate, password_validation
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile, UploadedFile
from PIL import Image, ImageOps

from .models import GroupChatMessage, Profile


class EmailOrUsernameAuthenticationForm(AuthenticationForm):
    username = forms.CharField(
        label="Email",
        max_length=254,
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "autocomplete": "email",
            "placeholder": "name@volsu.ru",
        }),
    )
    password = forms.CharField(
        strip=False,
        label="Пароль",
        widget=forms.PasswordInput(attrs={
            "class": "form-control",
            "autocomplete": "current-password",
        }),
    )

    def clean(self):
        login_value = self.cleaned_data.get("username", "").strip()
        password = self.cleaned_data.get("password")
        if login_value and password:
            username = login_value
            if "@" in login_value:
                try:
                    username = User.objects.get(email__iexact=login_value).get_username()
                except (User.DoesNotExist, User.MultipleObjectsReturned):
                    # Как и ModelBackend, затрачиваем время на хеширование.
                    User().set_password(password)
                    raise self.get_invalid_login_error()

            self.user_cache = authenticate(self.request, username=username, password=password)
            if self.user_cache is None:
                raise self.get_invalid_login_error()

            self.confirm_login_allowed(self.user_cache)

        return self.cleaned_data


class RegisterForm(UserCreationForm):
    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={"class": "form-control"})
    )
    full_name = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={"class": "form-control"})
    )

    class Meta:
        model = User
        fields = ["full_name", "email", "password1", "password2"]

    password1 = forms.CharField(
        strip=False,
        label="Пароль",
        widget=forms.PasswordInput(attrs={"class": "form-control"})
    )
    password2 = forms.CharField(
        strip=False,
        label="Подтверждение пароля",
        widget=forms.PasswordInput(attrs={"class": "form-control"})
    )

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()

        if not email.endswith("@volsu.ru"):
            raise forms.ValidationError("Для регистрации нужна почта в домене @volsu.ru.")

        return email


class ProfileEditForm(forms.ModelForm):
    class Meta:
        model = Profile
        fields = ["full_name", "bio", "photo"]
        widgets = {
            "full_name": forms.TextInput(attrs={"class": "form-control"}),
            "bio": forms.Textarea(attrs={"class": "form-control", "rows": 5}),
            "photo": forms.ClearableFileInput(attrs={"class": "form-control"}),
        }

    def clean_photo(self):
        photo = self.cleaned_data["photo"]
        if not isinstance(photo, UploadedFile):
            return photo
        if photo.size > 5 * 1024 * 1024 or photo.image.width * photo.image.height > 16_000_000:
            raise ValidationError("Выберите фотографию до 5 МиБ и 16 мегапикселей.")
        try:
            photo.seek(0)
            with Image.open(photo) as image:
                image.thumbnail((1600, 1600))
                pixels = ImageOps.exif_transpose(image).convert("RGBA")
                pixels.info.clear()
                output = BytesIO()
                pixels.save(output, "PNG")
        except (OSError, ValueError, Image.DecompressionBombError):
            raise ValidationError("Не удалось прочитать фотографию.")
        return SimpleUploadedFile(f"{uuid4().hex}.png", output.getvalue(), "image/png")


class ProfilePasswordForm(forms.Form):
    current_password = forms.CharField(
        label="Текущий пароль",
        strip=False,
        widget=forms.PasswordInput(attrs={"class": "form-control", "autocomplete": "current-password"}),
    )
    password = forms.CharField(
        label="Новый пароль",
        strip=False,
        min_length=9,
        widget=forms.PasswordInput(attrs={
            "class": "form-control",
            "autocomplete": "new-password",
        }),
        error_messages={
            "min_length": "Пароль должен быть длиннее 8 символов.",
            "required": "Введите пароль.",
        },
    )
    password_repeat = forms.CharField(
        strip=False,
        label="Повторите пароль",
        widget=forms.PasswordInput(attrs={
            "class": "form-control",
            "autocomplete": "new-password",
        }),
        error_messages={
            "required": "Повторите пароль.",
        },
    )

    def __init__(self, user, *args, verified=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        if verified:
            del self.fields["current_password"]

    def clean_current_password(self):
        password = self.cleaned_data["current_password"]
        if not self.user.check_password(password):
            raise ValidationError("Неверный текущий пароль.")
        return password

    def clean_password(self):
        password = self.cleaned_data["password"]
        password_validation.validate_password(password, self.user)
        return password

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get("password")
        password_repeat = cleaned_data.get("password_repeat")

        if password and password_repeat and password != password_repeat:
            self.add_error("password_repeat", "Пароли не совпадают.")

        return cleaned_data


class DataImportForm(forms.Form):
    archive = forms.FileField(
        label="Архив с данными",
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": ".zip"})
    )


class GroupChatMessageForm(forms.ModelForm):
    class Meta:
        model = GroupChatMessage
        fields = ["text", "reply_to"]
        widgets = {
            "text": forms.Textarea(attrs={
                "class": "form-control",
                "rows": 1,
                "maxlength": 2000,
                "placeholder": "Написать сообщение",
            }),
            "reply_to": forms.HiddenInput(),
        }

    def __init__(self, *args, study_group=None, **kwargs):
        super().__init__(*args, **kwargs)
        queryset = GroupChatMessage.objects.none()

        if study_group is not None:
            queryset = GroupChatMessage.objects.filter(
                study_group=study_group,
                is_deleted=False,
            )

        self.fields["reply_to"].queryset = queryset
        self.fields["reply_to"].required = False

    def clean_text(self):
        text = self.cleaned_data["text"].strip()
        if not text:
            raise forms.ValidationError("Сообщение не может быть пустым.")
        return text[:2000]
