"""Результат проверки: замечания и отчёт по одному файлу."""

from dataclasses import dataclass, field

OK = "ok"
FAIL = "fail"
WARN = "warn"
INFO = "info"
SKIP = "skip"

STATUS_LABELS = {
    FAIL: "Нарушение",
    WARN: "Замечание",
    OK: "Соответствует",
    INFO: "Справка",
    SKIP: "Не проверено",
}
STATUS_ORDER = [FAIL, WARN, SKIP, INFO, OK]

# Категория → адрес раздела справочника, где описано правило
CATEGORIES = {
    "Страница и текст": "oformlenie-teksta",
    "Структура работы": "struktura",
    "Заголовки": "zagolovki-i-numeraciya",
    "Рисунки, таблицы и формулы": "risunki-tablicy-formuly",
    "Ссылки и источники": "ssylki-i-istochniki",
}

NOT_CHECKED = [
    "содержание и качество текста, полнота введения и заключения",
    "переносы слов в заголовках и подписях",
    "оформление записей в списке источников по ГОСТ Р 7.0.100-2018",
    "требования кафедры и руководителя, которые отличаются от ГОСТ",
]

DISCLAIMER = (
    "Проверка автоматическая и не заменяет нормоконтроль: часть замечаний может быть "
    "ложной, а часть ошибок программа не видит."
)

# Что сделает автоисправление по правилу; правил, которых здесь нет, оно не касается
AUTOFIX = {
    "page_size": "выставит формат А4",
    "margins": "выставит поля 30, 15, 20 и 20 мм",
    "font_name": (
        "заменит шрифт текста, заголовков и подписей на Times New Roman "
        "(листинги моноширинным шрифтом не трогает)"
    ),
    "font_size": "увеличит мелкий шрифт до размера основного текста",
    "font_color": "сделает текст чёрным",
    "line_spacing": "выставит полуторный интервал в основном тексте",
    "indent": "выставит абзацный отступ 1,25 см",
    "page_numbers": "поставит номер страницы внизу по центру и уберёт его с титульного листа",
    "optional_parts": "заменит название на принятое в ГОСТ; недостающие части добавьте сами",
    "abstract": "уберёт точку после ключевых слов; остальное исправьте сами",
    "structural_headings": (
        "наберёт заголовки прописными, поставит по центру, уберёт номер и точку; "
        "название приложения на отдельную строку перенесите сами"
    ),
    "structural_new_page": "добавит разрыв страницы перед заголовком",
    "section_numbering": "уберёт точку после номера; расставить номера и их порядок нужно самому",
    "section_format": (
        "сделает заголовки полужирными, с абзацного отступа, с прописной буквы и без точки; "
        "заголовки, набранные прописными, перепишите сами"
    ),
    "section_new_page": "добавит разрыв страницы перед нумерованными разделами",
    "figure_captions": (
        "исправит запись подписи, поставит её по центру и под рисунок; "
        "недостающие подписи и порядок номеров — на вас"
    ),
    "table_captions": (
        "исправит запись названия, поставит его слева над таблицей; "
        "недостающие названия и порядок номеров — на вас"
    ),
    "sources_list": "поставит номер с точкой перед каждым источником",
}


@dataclass
class Finding:
    rule_id: str
    category: str
    title: str
    clause: str
    status: str
    message: str
    examples: list = field(default_factory=list)

    @property
    def status_label(self):
        return STATUS_LABELS[self.status]

    @property
    def autofix(self):
        """Что с этим замечанием сделает автоисправление; пусто — исправлять нужно вручную."""
        return AUTOFIX.get(self.rule_id, "") if self.status in (FAIL, WARN) else ""

    @property
    def guide_slug(self):
        return CATEGORIES.get(self.category, "")


@dataclass
class Report:
    filename: str
    findings: list = field(default_factory=list)
    error: str = ""

    def count(self, status):
        return sum(1 for finding in self.findings if finding.status == status)

    @property
    def fail_count(self):
        return self.count(FAIL)

    @property
    def warn_count(self):
        return self.count(WARN)

    @property
    def ok_count(self):
        return self.count(OK)

    @property
    def fixable_count(self):
        return sum(1 for finding in self.findings if finding.autofix)

    @property
    def skip_count(self):
        return self.count(SKIP)

    @property
    def verdict(self):
        if self.error:
            return "Файл не проверен"
        if self.fail_count:
            return "Есть нарушения ГОСТ"
        if self.warn_count:
            return "Нарушений не найдено, есть замечания"
        return "Нарушений не найдено"

    @property
    def groups(self):
        """Замечания по категориям; внутри категории сначала нарушения."""
        result = []
        for category, slug in CATEGORIES.items():
            findings = [finding for finding in self.findings if finding.category == category]
            if findings:
                findings.sort(key=lambda finding: STATUS_ORDER.index(finding.status))
                result.append({"title": category, "slug": slug, "findings": findings})
        return result


def report_to_text(report):
    """Текстовая версия отчёта — её пользователь скачивает со страницы."""
    lines = [
        "Проверка по ГОСТ 7.32-2017",
        f"Файл: {report.filename}",
        f"Итог: {report.verdict}",
    ]

    if report.error:
        lines += ["", report.error]
        return "\n".join(lines) + "\n"

    lines.append(
        f"Нарушений: {report.fail_count}, замечаний: {report.warn_count}, "
        f"соответствует: {report.ok_count}, не проверено: {report.skip_count}"
    )

    for group in report.groups:
        lines += ["", group["title"].upper()]
        for finding in group["findings"]:
            lines.append(f"[{finding.status_label}] {finding.title} ({finding.clause})")
            lines.append(f"    {finding.message}")
            for example in finding.examples:
                lines.append(f"      - {example}")
            if finding.autofix:
                lines.append(f"    Автоисправление: {finding.autofix}.")

    lines += ["", "Не проверяется автоматически:"]
    lines += [f"  - {item}" for item in NOT_CHECKED]
    lines += ["", DISCLAIMER]
    return "\n".join(lines) + "\n"
