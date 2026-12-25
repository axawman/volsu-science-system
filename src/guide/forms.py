from django import forms

from works.forms import MultipleFileField

MAX_FILES = 5
MAX_FILE_SIZE = 20 * 1024 * 1024


class GostCheckForm(forms.Form):
    files = MultipleFileField(
        label="Файлы работы",
        widget=MultipleFileField.widget(attrs={
            "class": "form-control",
            "accept": ".docx",
        }),
    )

    def clean_files(self):
        files = self.cleaned_data["files"]

        if len(files) > MAX_FILES:
            raise forms.ValidationError(f"За один раз можно проверить не больше {MAX_FILES} файлов.")

        for file in files:
            if not file.name.lower().endswith(".docx"):
                raise forms.ValidationError(
                    f"«{file.name}»: проверяются только файлы .docx. "
                    "Работу из другого редактора сохраните в формате Word (.docx)."
                )
            if file.size > MAX_FILE_SIZE:
                raise forms.ValidationError(
                    f"«{file.name}»: файл больше {MAX_FILE_SIZE // (1024 * 1024)} МиБ."
                )

        return files
