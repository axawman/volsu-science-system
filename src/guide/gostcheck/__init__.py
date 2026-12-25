"""Проверка .docx на соответствие ГОСТ 7.32-2017.

Пакет не зависит от Django: check_docx принимает открытый файл и возвращает Report,
fix_docx — исправленный документ. Файлы никуда не сохраняются.
"""

import io
import logging
import zipfile
from dataclasses import dataclass, field

from docx import Document

from .document import DocumentModel
from .fixer import apply_fixes
from .report import Report
from .rules import RULES

logger = logging.getLogger(__name__)

# Суммарный размер распакованного .docx: защита от zip-бомбы
MAX_UNPACKED_SIZE = 100 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 4096

NOT_DOCX = "Файл не удалось прочитать как документ Word (.docx). Сохраните работу в формате .docx и загрузите снова."
TOO_LARGE = "Документ слишком большой для проверки."


@dataclass
class FixResult:
    filename: str
    content: bytes = b""
    applied: list = field(default_factory=list)   # что исправлено, по одной строке
    error: str = ""


def _open(file, filename):
    """Документ python-docx или текст ошибки, если файл не читается."""
    try:
        with zipfile.ZipFile(file) as archive:
            if len(archive.infolist()) > MAX_ARCHIVE_ENTRIES:
                return None, TOO_LARGE
            names = archive.namelist()
            if "word/document.xml" not in names or len(set(names)) != len(names):
                return None, NOT_DOCX
            if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_SIZE:
                return None, TOO_LARGE

        file.seek(0)
        return Document(file), ""
    except Exception:
        # Битый архив, старый .doc под новым расширением, повреждённый XML
        logger.info("Файл %s не разобран как .docx", filename, exc_info=True)
        return None, NOT_DOCX


def check_docx(file, filename):
    report = Report(filename=filename)

    document, report.error = _open(file, filename)
    if document is None:
        return report

    try:
        model = DocumentModel(document)
    except Exception:
        logger.info("Файл %s не разобран как .docx", filename, exc_info=True)
        report.error = NOT_DOCX
        return report

    report.findings = [run(model) for run in RULES]
    return report


def fix_docx(file, filename):
    """Исправляет оформление и возвращает новый .docx; исходный файл не меняется."""
    result = FixResult(filename=filename)

    document, result.error = _open(file, filename)
    if document is None:
        return result

    try:
        result.applied = apply_fixes(DocumentModel(document), document)
        buffer = io.BytesIO()
        document.save(buffer)
        result.content = buffer.getvalue()
    except Exception:
        logger.info("Файл %s не удалось исправить", filename, exc_info=True)
        result.error = NOT_DOCX
    return result
