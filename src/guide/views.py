import io
import os
import zipfile

from django.contrib.auth.decorators import login_required
from django.views.decorators.cache import never_cache
from django.db.models import Prefetch, Q
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.http import content_disposition_header

from works.forms import MAX_UPLOAD_BYTES

from .forms import MAX_FILE_SIZE, MAX_FILES, GostCheckForm
from .gostcheck import check_docx, fix_docx
from .gostcheck.report import NOT_CHECKED, report_to_text
from .models import GuideFile, GuideSection

# Образец оформления: методические рекомендации НИУ ВШЭ с шаблонами всех частей отчёта по ГОСТ 7.32-2017
SAMPLE_URL = "https://stratpro.hse.ru/mirror/pubs/share/901190930.docx"


def _visible_sections(user):
    sections = GuideSection.objects.all()
    if not user.is_staff:
        sections = sections.filter(is_published=True)
    return sections


def guide_index(request):
    sections = _visible_sections(request.user).prefetch_related(
        Prefetch("files", queryset=GuideFile.objects.filter(is_published=True))
    )
    general_files = GuideFile.objects.filter(is_published=True, section__isnull=True)

    return render(request, "guide/index.html", {
        "sections": sections,
        "general_files": general_files,
        "sample_url": SAMPLE_URL,
    })


def guide_section(request, slug):
    sections = list(_visible_sections(request.user))
    section = get_object_or_404(_visible_sections(request.user), slug=slug)
    position = next(index for index, item in enumerate(sections) if item.id == section.id)

    return render(request, "guide/section_detail.html", {
        "section": section,
        "sections": sections,
        "files": section.files.filter(is_published=True),
        "previous_section": sections[position - 1] if position > 0 else None,
        "next_section": sections[position + 1] if position + 1 < len(sections) else None,
    })


@never_cache
def guide_file_download(request, file_id):
    files = GuideFile.objects.all()
    if not request.user.is_staff:
        files = files.filter(
            Q(section__isnull=True) | Q(section__is_published=True),
            is_published=True,
        )
    guide_file = get_object_or_404(files, id=file_id)

    return FileResponse(
        guide_file.file.open("rb"),
        as_attachment=True,
        filename=guide_file.filename,
    )


DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _download(content, content_type, filename, fixed_count):
    response = HttpResponse(content, content_type=content_type)
    response.headers["Content-Disposition"] = content_disposition_header(True, filename)
    # Страница показывает это число после скачивания
    response.headers["X-Gost-Fixes"] = str(fixed_count)
    return response


def _fixed_name(filename):
    return f"{os.path.splitext(filename)[0]} (исправлено по ГОСТ).docx"


def _fixed_files_response(results):
    """Один исправленный файл отдаётся как .docx, несколько — архивом."""
    fixed = [result for result in results if not result.error]
    fixed_count = sum(len(result.applied) for result in fixed)

    if len(results) == 1:
        return _download(fixed[0].content, DOCX_TYPE, _fixed_name(fixed[0].filename), fixed_count)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        notes = []
        for position, result in enumerate(results, start=1):
            if result.error:
                notes += [f"{result.filename}: не исправлен. {result.error}", ""]
                continue
            # Номер в имени: в архив могут попасть файлы с одинаковыми названиями
            archive.writestr(f"{position}. {_fixed_name(result.filename)}", result.content)
            applied = result.applied or ["исправлять было нечего"]
            notes += [f"{result.filename}:"] + [f"  - {line}" for line in applied] + [""]
        archive.writestr("Что исправлено.txt", "\ufeff" + "\n".join(notes))
    return _download(buffer.getvalue(), "application/zip", "ГОСТ-исправление.zip", fixed_count)


@login_required
@never_cache
def gost_check(request):
    """Проверка и автоисправление работ по ГОСТ 7.32-2017. Файлы разбираются на лету и нигде не сохраняются."""
    reports = []

    if request.method == "POST":
        form = GostCheckForm(request.POST, request.FILES)
        if form.is_valid():
            files = form.cleaned_data["files"]
            if request.POST.get("action") == "fix":
                results = [fix_docx(file, file.name) for file in files]
                if any(not result.error for result in results):
                    return _fixed_files_response(results)
                form.add_error("files", results[0].error)
            else:
                reports = [check_docx(file, file.name) for file in files]
    else:
        form = GostCheckForm()

    return render(request, "guide/check.html", {
        "form": form,
        "reports": reports,
        "fixable_count": sum(report.fixable_count for report in reports),
        # Тексты отчётов для кнопки «Скачать»: файл собирает браузер, сервер их не хранит
        "report_texts": [
            {"filename": report.filename, "text": report_to_text(report)}
            for report in reports
        ],
        "not_checked": NOT_CHECKED,
        "max_files": MAX_FILES,
        "max_file_size_mb": MAX_FILE_SIZE // (1024 * 1024),
        "max_total_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
        "sample_url": SAMPLE_URL,
    })
