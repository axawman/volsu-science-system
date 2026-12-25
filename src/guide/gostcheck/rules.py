"""Правила проверки по ГОСТ 7.32-2017.

Каждое правило получает DocumentModel и возвращает (статус, сообщение, примеры).
Декоратор rule добавляет к ответу название, пункт ГОСТ и категорию.
"""

import logging
import re
from collections import Counter

from .document import (
    APPENDIX, CONCLUSION, CORRECT_NAMES, INTRO, REFERAT, SOURCES, TOC, TWIPS_PER_CM, TWIPS_PER_MM,
)
from .report import FAIL, INFO, OK, SKIP, WARN, Finding

logger = logging.getLogger(__name__)

RULES = []

PAGE = "Страница и текст"
STRUCTURE = "Структура работы"
HEADINGS = "Заголовки"
OBJECTS = "Рисунки, таблицы и формулы"
REFERENCES = "Ссылки и источники"


def rule(rule_id, category, title, clause):
    def decorator(function):
        def run(model):
            try:
                status, message, *rest = function(model)
                examples = rest[0] if rest else []
            except Exception:
                logger.exception("Правило %s не выполнилось", rule_id)
                status, message, examples = SKIP, "Не удалось проверить: в документе необычная разметка.", []
            return Finding(rule_id, category, title, clause, status, message, list(examples)[:3])

        RULES.append(run)
        return run

    return decorator


def snippet(text, limit=90):
    text = re.sub(r"\s+", " ", text).strip()
    return f"«{text[:limit]}…»" if len(text) > limit else f"«{text}»"


def percent(part, total):
    return f"{round(100 * part / total)}%" if total else "0%"


def number(value):
    """1.5 → «1,5»; 14.0 → «14»."""
    return f"{value:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def plural(count, one, few, many):
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} {one}"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} {few}"
    return f"{count} {many}"


# === Страница и текст =======================================================

A4 = (210, 297)
MARGINS = {"left": 30, "right": 15, "top": 20, "bottom": 20}
MARGIN_NAMES = {"left": "левое", "right": "правое", "top": "верхнее", "bottom": "нижнее"}
PAGE_TOLERANCE_MM = 1


def outside_page_tolerance(twips, target_mm):
    """Границы допуска включены. В DOCX обе они записываются с точностью до целого твипа."""
    lower = round((target_mm - PAGE_TOLERANCE_MM) * TWIPS_PER_MM)
    upper = round((target_mm + PAGE_TOLERANCE_MM) * TWIPS_PER_MM)
    return not lower <= twips <= upper


def is_a4(size):
    return all(not outside_page_tolerance(value, target) for value, target in zip(sorted(size), A4))


@rule("page_size", PAGE, "Формат листа А4", "п. 6.1.1")
def page_size(model):
    sizes = {
        tuple(sorted((section.width, section.height)))
        for section in model.sections if section.width and section.height
    }
    wrong = sorted(size for size in sizes if not is_a4(size))
    if wrong:
        found = ", ".join(
            f"{number(width / TWIPS_PER_MM)}×{number(height / TWIPS_PER_MM)} мм"
            for width, height in wrong
        )
        return FAIL, f"Лист должен быть формата А4 (210×297 мм), в документе: {found}."
    if not sizes or any(not s.width or not s.height for s in model.sections):
        return SKIP, "Не для всех разделов указан размер листа."
    return OK, f"Формат листа — А4 (допуск программы ±{PAGE_TOLERANCE_MM} мм)."


@rule("margins", PAGE, "Поля страницы", "п. 6.1.1")
def margins(model):
    problems = Counter()
    portrait = [section for section in model.sections if not section.landscape]
    if not portrait:
        return SKIP, "Нет книжных страниц. Поля альбомных страниц не проверяются."

    incomplete = False
    for section in portrait:
        for side, required in MARGINS.items():
            value = section.margins.get(side)
            if value is None:
                incomplete = True
                continue
            if outside_page_tolerance(value, required):
                problems[f"{MARGIN_NAMES[side]} поле — {number(value / TWIPS_PER_MM)} мм вместо {required} мм"] += 1

    if problems:
        return FAIL, "Поля должны быть: левое — 30 мм, правое — 15 мм, верхнее и нижнее — 20 мм.", list(problems)
    if incomplete:
        return SKIP, "Не удалось определить все поля книжных страниц."
    return OK, f"Поля книжных страниц в пределах допуска программы ±{PAGE_TOLERANCE_MM} мм."


def _text_runs(model):
    for paragraph in model.text_paragraphs:
        for run in paragraph.runs:
            yield paragraph, run


@rule("font_name", PAGE, "Шрифт основного текста", "п. 6.1.1")
def font_name(model):
    fonts = Counter()
    for _, run in _text_runs(model):
        fonts[run.font] += len(run.text)

    total = sum(fonts.values())
    if not total:
        return SKIP, "Основной текст не найден."
    if fonts[None] > total / 2:
        return SKIP, "Шрифт задан темой документа — определить его название не удалось."

    known = total - fonts[None]
    times = sum(count for font, count in fonts.items() if font and font.lower() == "times new roman")
    if times >= 0.95 * known:
        return OK, "Основной текст набран шрифтом Times New Roman."

    others = [
        f"{font} — {percent(count, known)} текста"
        for font, count in fonts.most_common()
        if font and font.lower() != "times new roman"
    ]
    return WARN, "ГОСТ рекомендует Times New Roman, в тексте встречаются другие шрифты.", others


@rule("font_size", PAGE, "Размер шрифта", "п. 6.1.1")
def font_size(model):
    sizes = Counter()
    small = {}
    for paragraph, run in _text_runs(model):
        sizes[run.size] += len(run.text)
        if run.size is not None and run.size < 12:
            small.setdefault(paragraph.index, (paragraph, run.size))

    total = sum(sizes.values())
    if not total:
        return SKIP, "Основной текст не найден."
    if sizes[None] > total / 2:
        return SKIP, "Размер шрифта определить не удалось."

    small_chars = sum(count for size, count in sizes.items() if size is not None and size < 12)
    if small_chars:
        examples = [f"{number(size)} пт: {snippet(paragraph.text, 70)}" for paragraph, size in small.values()]
        return (
            FAIL,
            f"Шрифт должен быть не меньше 12 пт. Мельче набрано {percent(small_chars, total)} текста "
            f"({plural(len(small), 'абзац', 'абзаца', 'абзацев')}).",
            examples,
        )

    main_size = sizes.most_common(1)[0][0]
    return OK, f"Основной текст набран размером {number(main_size)} пт (нужно не меньше 12 пт)."


@rule("font_color", PAGE, "Цвет шрифта", "п. 6.1.1")
def font_color(model):
    total = 0
    colored = 0
    examples = {}
    for paragraph, run in _text_runs(model):
        if run.in_hyperlink:
            continue
        total += len(run.text)
        if run.color not in ("auto", "000000"):
            colored += len(run.text)
            examples.setdefault(paragraph.index, snippet(run.text, 70))

    if not total:
        return SKIP, "Основной текст не найден."
    if colored:
        message = f"Цвет шрифта должен быть чёрным. Цветом набрано {percent(colored, total)} текста."
        return FAIL, message, examples.values()
    return OK, "Текст набран чёрным цветом."


@rule("bold_usage", PAGE, "Полужирный шрифт в тексте", "п. 6.1.1")
def bold_usage(model):
    total = bold = 0
    examples = {}
    for paragraph, run in _text_runs(model):
        total += len(run.text)
        if run.bold:
            bold += len(run.text)
            examples.setdefault(paragraph.index, snippet(run.text, 70))

    if not total:
        return SKIP, "Основной текст не найден."
    if bold:
        return (
            WARN,
            "Полужирный шрифт применяют только для заголовков разделов, подразделов и структурных элементов. "
            f"В основном тексте им выделено {plural(len(examples), 'место', 'места', 'мест')}.",
            examples.values(),
        )
    return OK, "В основном тексте полужирный шрифт не используется."


def _spacing_name(spacing):
    line, line_rule = spacing
    if line_rule == "auto":
        return {240: "одинарный", 360: "полуторный", 480: "двойной"}.get(line, f"множитель {number(line / 240)}")
    return f"{'точно' if line_rule == 'exact' else 'минимум'} {number(line / 20)} пт"


def _share_verdict(bad_chars, total, message, ok_message, examples):
    """Нарушение, если им затронута заметная часть текста; иначе замечание об отдельных абзацах."""
    if not bad_chars:
        return OK, ok_message
    if bad_chars > 0.05 * total:
        return FAIL, f"{message} Не так оформлено {percent(bad_chars, total)} текста.", examples
    return WARN, f"{message} В отдельных абзацах ({percent(bad_chars, total)} текста) это не так.", examples


@rule("line_spacing", PAGE, "Межстрочный интервал", "п. 6.1.1")
def line_spacing(model):
    total = bad = 0
    examples = []
    for paragraph in model.text_paragraphs:
        line, line_rule = paragraph.line_spacing
        total += paragraph.char_count
        if line_rule != "auto" or not 350 <= (line or 0) <= 370:
            bad += paragraph.char_count
            examples.append(f"{_spacing_name(paragraph.line_spacing)}: {snippet(paragraph.text, 70)}")

    if not total:
        return SKIP, "Основной текст не найден."
    return _share_verdict(
        bad, total,
        "Интервал должен быть полуторным.",
        "Межстрочный интервал — полуторный.",
        examples,
    )


@rule("indent", PAGE, "Абзацный отступ", "п. 6.1.1")
def indent(model):
    total = bad = 0
    examples = []
    for paragraph in model.text_paragraphs:
        # У списков отступ задаёт нумерация, у строк по центру и справа его нет
        if paragraph.has_numbering or paragraph.alignment not in ("left", "both"):
            continue
        total += paragraph.char_count
        if not 690 <= paragraph.first_line_indent <= 730:
            bad += paragraph.char_count
            examples.append(f"{number(paragraph.first_line_indent / TWIPS_PER_CM)} см: {snippet(paragraph.text, 70)}")

    if not total:
        return SKIP, "Основной текст не найден."
    return _share_verdict(
        bad, total,
        "Абзацный отступ должен быть 1,25 см и одинаковым во всём тексте.",
        "Абзацный отступ — 1,25 см.",
        examples,
    )


@rule("page_numbers", PAGE, "Нумерация страниц", "п. 6.3.1, 6.3.2")
def page_numbers(model):
    sections = model.sections
    if not sections:
        return SKIP, "Колонтитулы в документе не найдены."

    in_footer = any(section.footers.get("default") for section in sections)
    in_header = any(section.headers.get("default") for section in sections)

    if not in_footer:
        if in_header:
            return FAIL, "Номер страницы стоит вверху. По ГОСТ его ставят внизу по центру, без точки."
        return FAIL, "Нумерации страниц нет. Номер ставят внизу по центру, без точки."

    problems = []
    alignment = next((section.footer_alignment for section in sections if section.footers.get("default")), None)
    if alignment != "center":
        problems.append("номер страницы должен стоять по центру нижнего поля")

    first = sections[0]
    # Номера на титульном листе нет, если у первой страницы свой колонтитул без номера
    # или титульный лист вынесен в отдельную секцию без нумерации
    hidden_on_title = (
        (first.title_page and not first.footers.get("first"))
        or (len(sections) > 1 and not first.footers.get("default"))
    )
    if not hidden_on_title:
        problems.append("на титульном листе номер ставить не нужно (включите «Особый колонтитул для первой страницы»)")

    if problems:
        return FAIL, "Нумерация страниц есть, но оформлена не по ГОСТ.", problems
    return OK, "Номера страниц стоят внизу по центру, на титульном листе номера нет."


# === Структура работы =======================================================


def _first_headings(model):
    result = {}
    for heading in model.structural:
        result.setdefault(heading.key, heading)
    return result


@rule("required_parts", STRUCTURE, "Обязательные структурные элементы", "раздел 4")
def required_parts(model):
    found = _first_headings(model)
    missing = [CORRECT_NAMES[key] for key in (REFERAT, INTRO, CONCLUSION) if key not in found]
    if not model.section_headings:
        missing.append("основная часть (разделы между введением и заключением)")

    if missing:
        return FAIL, "В работе не найдены обязательные части.", missing
    return OK, "Реферат, введение, основная часть и заключение на месте."


@rule("optional_parts", STRUCTURE, "Содержание и список источников", "п. 5.4.3, 5.10")
def optional_parts(model):
    found = _first_headings(model)
    notes = []
    if TOC not in found:
        notes.append("нет элемента СОДЕРЖАНИЕ — он обязателен, если в работе больше 10 страниц")
    if SOURCES not in found:
        notes.append("нет элемента СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ — в учебных работах его требуют практически всегда")

    for heading in model.structural:
        if heading.wrong_name and heading.key in CORRECT_NAMES:
            notes.append(f"{snippet(heading.paragraph.text)} по ГОСТ называется «{CORRECT_NAMES[heading.key]}»")

    if notes:
        return WARN, "Есть замечания к составу работы.", notes
    return OK, "Содержание и список использованных источников есть, названия — по ГОСТ."


@rule("parts_order", STRUCTURE, "Порядок структурных элементов", "раздел 4")
def parts_order(model):
    found = _first_headings(model)
    order = [key for key in (REFERAT, TOC, INTRO, CONCLUSION, SOURCES, APPENDIX) if key in found]
    if len(order) < 2:
        return SKIP, "Структурных элементов слишком мало, чтобы проверить порядок."

    positions = [found[key].paragraph.index for key in order]
    if positions == sorted(positions):
        return OK, "Структурные элементы идут в порядке, заданном ГОСТ."

    names = {**CORRECT_NAMES, APPENDIX: "ПРИЛОЖЕНИЯ"}
    actual = " → ".join(names[key] for key in sorted(order, key=lambda key: found[key].paragraph.index))
    expected = " → ".join(names[key] for key in order)
    return FAIL, "Структурные элементы идут не в том порядке.", [f"в работе: {actual}", f"по ГОСТ: {expected}"]


@rule("abstract", STRUCTURE, "Реферат", "п. 5.3, 6.12")
def abstract(model):
    found = _first_headings(model)
    if REFERAT not in found:
        return SKIP, "Реферат не найден."

    paragraphs = model.zone_after(found[REFERAT].paragraph.index)
    text = "\n".join(paragraph.text for paragraph in paragraphs)
    notes = []

    keywords = []
    for paragraph in paragraphs:
        if paragraph.is_uppercase and "," in paragraph.text:
            keywords += [word for word in paragraph.text.rstrip(".").split(",") if word.strip()]
            if paragraph.text.endswith("."):
                notes.append("после перечня ключевых слов точку не ставят")
    if not keywords:
        notes.append("не найдены ключевые слова: от 5 до 15 слов прописными буквами через запятые")
    elif not 5 <= len(keywords) <= 15:
        notes.append(f"ключевых слов должно быть от 5 до 15, в реферате — {len(keywords)}")

    # Сведения об объёме: «45 с., 9 рис., 3 табл., 8 источн.»
    declared = [
        ("рисунков", r"(\d+)\s*рис", len(model.figure_captions)),
        ("таблиц", r"(\d+)\s*табл", len(model.table_captions)),
        ("источников", r"(\d+)\s*(?:источн|использ)", len(model.zone_after(model.sources_index))),
    ]
    for name, pattern, actual in declared:
        match = re.search(pattern, text, re.IGNORECASE)
        if match and int(match.group(1)) != actual:
            notes.append(f"в реферате указано {name}: {match.group(1)}, в работе найдено: {actual}")

    if not re.search(r"\d+\s*с\.", text):
        notes.append("не найдены сведения об объёме работы (число страниц, рисунков, таблиц, источников)")

    if notes:
        return WARN, "Есть замечания к реферату.", notes
    return OK, "В реферате есть сведения об объёме и ключевые слова."


# === Заголовки ==============================================================


@rule("structural_headings", HEADINGS, "Заголовки структурных элементов", "п. 6.2.1")
def structural_headings(model):
    if not model.structural:
        return SKIP, "Заголовки структурных элементов (ВВЕДЕНИЕ, ЗАКЛЮЧЕНИЕ и другие) не найдены."

    problems = Counter()
    examples = []
    for heading in model.structural:
        paragraph = heading.paragraph
        issues = []
        if not paragraph.is_uppercase:
            issues.append("не прописными буквами")
        if paragraph.alignment != "center":
            issues.append("не по центру")
        if paragraph.text.endswith("."):
            issues.append("точка в конце")
        if heading.numbered:
            issues.append("с номером")
        if heading.key == APPENDIX and re.match(r"^приложение\s+\S+[\s.:]+\S", paragraph.text, re.IGNORECASE):
            issues.append("название приложения пишут отдельной строкой под словом «ПРИЛОЖЕНИЕ А»")
        if issues:
            problems.update(issues)
            examples.append(f"{snippet(paragraph.text, 60)} — {', '.join(issues)}")

    if problems:
        return (
            FAIL,
            "Заголовки структурных элементов пишут прописными буквами, по центру, без точки в конце и без номера. "
            f"С ошибками: {len(examples)} из {len(model.structural)}.",
            examples,
        )
    return OK, "Заголовки структурных элементов набраны прописными буквами по центру, без точки и без номера."


@rule("structural_new_page", HEADINGS, "Структурные элементы с новой страницы", "п. 6.2.1")
def structural_new_page(model):
    if not model.structural:
        return SKIP, "Заголовки структурных элементов не найдены."

    wrong = []
    for heading in model.structural:
        previous = model.previous_content(heading.paragraph.index)
        # «Приложение А» сразу под общим заголовком «Приложения» уже стоит на новой странице
        under_heading = previous is not None and previous.index in model.structural_indexes
        if not under_heading and not model.starts_new_page(heading.paragraph):
            wrong.append(heading.paragraph)
    if wrong:
        return (
            FAIL,
            "Каждый структурный элемент начинают с новой страницы (разрыв страницы перед заголовком).",
            [snippet(paragraph.text, 70) for paragraph in wrong],
        )
    return OK, "Каждый структурный элемент начинается с новой страницы."


def _numbered(model):
    return [heading for heading in model.section_headings if heading.number]


@rule("section_numbering", HEADINGS, "Нумерация разделов", "п. 6.4.1")
def section_numbering(model):
    headings = model.section_headings
    if not headings:
        return SKIP, "Заголовки разделов основной части не найдены."

    numbered = _numbered(model)
    automatic = [heading for heading in headings if heading.auto_numbered]
    unnumbered = [heading for heading in headings if not heading.number and not heading.auto_numbered]

    if unnumbered:
        return (
            FAIL,
            "Разделы и подразделы основной части нумеруют арабскими цифрами: «1 Название», «1.1 Название». "
            f"Без номера: {len(unnumbered)} из {len(headings)}.",
            [snippet(heading.paragraph.text, 70) for heading in unnumbered],
        )

    with_dot = [heading for heading in numbered if heading.dot_after_number]
    if with_dot:
        return (
            FAIL,
            "После номера раздела точку не ставят: «2.3 Методика», а не «2.3. Методика».",
            [snippet(heading.paragraph.text, 70) for heading in with_dot],
        )

    if automatic:
        return SKIP, "Номера разделов ставит автонумерация Word — их последовательность программа не видит."

    out_of_order = []
    previous = None
    for heading in numbered:
        current = heading.number
        if previous is None:
            valid = current == (1,)
        else:
            deeper = current == previous + (1,)
            next_at_level = any(
                current == previous[:level] + (previous[level] + 1,)
                for level in range(len(previous))
            )
            valid = deeper or next_at_level
        if not valid:
            out_of_order.append(snippet(heading.paragraph.text, 70))
        previous = current

    if out_of_order:
        return FAIL, "Номера разделов идут не по порядку.", out_of_order
    return OK, f"Разделы пронумерованы по порядку, без точки после номера ({len(numbered)} заголовков)."


@rule("section_format", HEADINGS, "Оформление заголовков разделов", "п. 6.2.3")
def section_format(model):
    headings = model.section_headings
    if not headings:
        return SKIP, "Заголовки разделов основной части не найдены."

    examples = []
    for heading in headings:
        paragraph = heading.paragraph
        title = heading.title or paragraph.text
        issues = []
        if not paragraph.is_bold:
            issues.append("не полужирный")
        if paragraph.text.endswith("."):
            issues.append("точка в конце")
        if title[:1].isalpha() and not title[:1].isupper():
            issues.append("со строчной буквы")
        if paragraph.is_uppercase and len(title) > 3:
            issues.append("весь прописными (так пишут только ВВЕДЕНИЕ, ЗАКЛЮЧЕНИЕ и т. п.)")
        if paragraph.alignment == "center":
            issues.append("по центру, а нужно с абзацного отступа")
        elif not paragraph.has_numbering and not 690 <= paragraph.first_line_indent <= 730:
            issues.append("без абзацного отступа")
        if issues:
            examples.append(f"{snippet(paragraph.text, 60)} — {', '.join(issues)}")

    if examples:
        return (
            FAIL,
            "Заголовки разделов пишут с абзацного отступа, с прописной буквы, полужирным, без точки в конце. "
            f"С ошибками: {len(examples)} из {len(headings)}.",
            examples,
        )
    return OK, "Заголовки разделов набраны полужирным с абзацного отступа, без точки в конце."


@rule("section_new_page", HEADINGS, "Разделы с новой страницы", "п. 6.2.1")
def section_new_page(model):
    top_level = [heading for heading in model.section_headings if heading.level == 1]
    if not top_level:
        return SKIP, "Заголовки разделов основной части не найдены."

    wrong = [heading.paragraph for heading in top_level if not model.starts_new_page(heading.paragraph)]
    if wrong:
        return (
            FAIL,
            "Каждый раздел основной части начинают с новой страницы (подразделы — нет). "
            f"Не с новой страницы: {len(wrong)} из {len(top_level)}.",
            [snippet(paragraph.text, 70) for paragraph in wrong],
        )
    return OK, "Каждый раздел основной части начинается с новой страницы."


# === Рисунки, таблицы и формулы =============================================

# В тексте стандарта пример набран как «Рисунок 1 - Схема прибора», поэтому дефис
# с пробелами считаем тире наравне с «–» и «—»
CAPTION_REST = re.compile(r"^ [—–-] \S")


def _caption_issues(caption, full_word):
    """Ошибки записи подписи «Рисунок 1 — Название» / «Таблица 1 — Название»."""
    issues = []
    text = caption.paragraph.text
    if caption.word != full_word:
        issues.append(f"нужно слово «{full_word}» полностью и с прописной буквы")
    if not re.match(rf"^{caption.word}\s\S", text):
        issues.append("между словом и номером — один пробел")

    rest = caption.rest
    if rest.strip():
        if rest.startswith("."):
            issues.append("точка после номера не нужна")
        elif not CAPTION_REST.match(rest):
            issues.append("название отделяют тире с пробелами: «1 — Название»")
    if text.endswith("."):
        issues.append("точка в конце")
    return issues


def _sequence_problem(captions):
    """Сквозная нумерация 1, 2, 3… Нумерацию по разделам (2.1) и в приложениях (А.1) проверяем только на повторы."""
    numbers = [caption.number for caption in captions]
    repeated = [value for value, count in Counter(numbers).items() if count > 1]
    if repeated:
        return f"номера повторяются: {', '.join(repeated)}"

    simple = [int(value) for value in numbers if value.isdigit()]
    if simple and len(simple) == len([value for value in numbers if value[0].isdigit()]):
        if simple != list(range(1, len(simple) + 1)):
            return f"номера идут не по порядку: {', '.join(str(value) for value in simple)}"
    return None


def _referenced_numbers(text, stem):
    """Номера из ссылок в тексте: «рисунок 2», «на рисунках 1 и 3», «таблицы 2–4», «рис. А.1»."""
    found = set()
    for match in re.finditer(rf"{stem}[а-яё]*\.?\s*((?:[А-ЯA-Z]\.)?\d[\dА-ЯA-Z.,\s–—\-и]*)", text, re.IGNORECASE):
        chunk = match.group(1)
        for start, end in re.findall(r"(\d+)\s*[–—-]\s*(\d+)", chunk):
            if int(start) < int(end) <= int(start) + 50:
                found.update(str(value) for value in range(int(start), int(end) + 1))
        # «рисунки Д.1–Д.8» в приложениях
        for letter, start, end in re.findall(r"([А-ЯA-Z])\.(\d+)\s*[–—-]\s*\1\.(\d+)", chunk):
            if int(start) < int(end) <= int(start) + 50:
                found.update(f"{letter}.{value}" for value in range(int(start), int(end) + 1))
        found.update(value.rstrip(".") for value in re.findall(r"(?:[А-ЯA-Z]\.)?\d+(?:\.\d+)*", chunk))
    return found


@rule("figure_captions", OBJECTS, "Подписи рисунков", "п. 6.5.4, 6.5.7")
def figure_captions(model):
    captions = model.figure_captions
    images = len(model.images)
    if not captions:
        if images:
            count = plural(images, "рисунок", "рисунка", "рисунков")
            return FAIL, f"В работе {count}, но нет ни одной подписи «Рисунок N — Название»."
        return INFO, "Рисунков в работе нет."

    examples = []
    for caption in captions:
        paragraph = caption.paragraph
        issues = _caption_issues(caption, "Рисунок")
        if paragraph.alignment != "center":
            issues.append("не по центру")

        previous = model.previous_content(paragraph.index)
        following = model.next_content(paragraph.index)
        image_above = paragraph.has_image or (previous is not None and previous.has_image)
        if not image_above and following is not None and following.has_image:
            issues.append("подпись стоит над рисунком, а нужно под ним")
        if issues:
            examples.append(f"{snippet(paragraph.text, 60)} — {'; '.join(issues)}")

    sequence = _sequence_problem(captions)
    if sequence:
        examples.insert(0, sequence)
    if images > len(captions):
        examples.append(f"изображений в работе {images}, подписей — {len(captions)}: у части рисунков подписи нет")

    if examples:
        return FAIL, "Подпись ставят под рисунком по центру: «Рисунок 1 — Название», без точки в конце.", examples
    return OK, f"Подписи рисунков оформлены по ГОСТ ({len(captions)} шт.)."


def _missing_references(model, captions, stem):
    referenced = _referenced_numbers(model.running_text, stem)
    return [caption.number for caption in captions if caption.number not in referenced]


@rule("figure_references", OBJECTS, "Ссылки на рисунки в тексте", "п. 6.5.1")
def figure_references(model):
    if not model.figure_captions:
        return SKIP, "Подписей рисунков нет."

    missing = _missing_references(model, model.figure_captions, "рис")
    if missing:
        return (
            FAIL,
            "На каждый рисунок в тексте должна быть ссылка («в соответствии с рисунком 2», «(рисунок 2)»). "
            f"Нет ссылок на рисунки: {', '.join(missing)}.",
        )
    return OK, "На все рисунки есть ссылки в тексте."


@rule("table_captions", OBJECTS, "Названия таблиц", "п. 6.6.3, 6.6.4")
def table_captions(model):
    captions = model.table_captions
    tables = model.tables
    if not tables and not captions:
        return INFO, "Таблиц в работе нет."

    examples = []
    for caption in captions:
        paragraph = caption.paragraph
        issues = _caption_issues(caption, "Таблица")
        if paragraph.alignment not in ("left", "both"):
            issues.append("название ставят слева, а не по центру")
        elif paragraph.first_line_indent > 30:
            issues.append("название пишут без абзацного отступа")

        previous = model.previous_content(paragraph.index)
        following = model.next_content(paragraph.index)
        if not (following is not None and following.is_table) and previous is not None and previous.is_table:
            issues.append("название стоит под таблицей, а нужно над ней")
        if issues:
            examples.append(f"{snippet(paragraph.text, 60)} — {'; '.join(issues)}")

    sequence = _sequence_problem(captions)
    if sequence:
        examples.insert(0, sequence)

    # Таблица без названия: над ней нет ни «Таблица N», ни «Продолжение таблицы N»
    titled = {caption.paragraph.index for caption in captions} | model.table_continuations
    untitled = []
    for table in tables:
        previous = model.previous_content(table.index)
        following = model.next_content(table.index)
        if not any(block is not None and block.index in titled for block in (previous, following)):
            untitled.append(table)
    if untitled:
        examples.append(
            f"без названия: {plural(len(untitled), 'таблица', 'таблицы', 'таблиц')} из {len(tables)} "
            "(над каждой таблицей нужно «Таблица N — Название»)"
        )

    if examples:
        message = "Название ставят над таблицей слева, без абзацного отступа: «Таблица 1 — Название», без точки."
        return FAIL, message, examples
    return OK, f"Названия таблиц оформлены по ГОСТ ({len(captions)} шт.)."


@rule("table_references", OBJECTS, "Ссылки на таблицы в тексте", "п. 6.6.2")
def table_references(model):
    if not model.table_captions:
        return SKIP, "Названий таблиц нет."

    missing = _missing_references(model, model.table_captions, "табл")
    if missing:
        return (
            FAIL,
            "На каждую таблицу в тексте должна быть ссылка («в таблице 1»). "
            f"Нет ссылок на таблицы: {', '.join(missing)}.",
        )
    return OK, "На все таблицы есть ссылки в тексте."


FORMULA_NUMBER = re.compile(r"\(((?:[А-ЯA-Z]\.)?\d+(?:\.\d+)*)\)\s*$")


@rule("formulas", OBJECTS, "Формулы", "п. 6.8.3, 6.8.4")
def formulas(model):
    formula_paragraphs = [
        block for block in model.blocks
        if not block.is_table and block.has_math and block.index >= model.main_start
    ]
    if not formula_paragraphs:
        return INFO, "Формул, набранных в редакторе формул, в работе нет."

    numbers = []
    for paragraph in formula_paragraphs:
        match = FORMULA_NUMBER.search(paragraph.text)
        if match:
            numbers.append(match.group(1))

    text = model.running_text
    unreferenced = [value for value in numbers if not re.search(rf"\({re.escape(value)}\)", text)]
    summary = f"Формул: {len(formula_paragraphs)}, с номером: {len(numbers)}."
    if unreferenced:
        return (
            WARN,
            f"{summary} На нумерованные формулы ссылаются в тексте: «по формуле (1)». "
            f"Нет ссылок на: {', '.join(unreferenced)}.",
        )
    return INFO, f"{summary} Номер ставят в круглых скобках у правого края строки."


# === Ссылки и источники =====================================================

CITATION = re.compile(r"\[(\d+(?:\s*[,;–—-]\s*\d+)*)(?:\s*,\s*[сc]\.[^\]]*)?\]")


def _cited_numbers(text):
    cited = set()
    for match in CITATION.finditer(text):
        chunk = match.group(1)
        for start, end in re.findall(r"(\d+)\s*[–—-]\s*(\d+)", chunk):
            if int(start) < int(end) <= int(start) + 100:
                cited.update(range(int(start), int(end) + 1))
        cited.update(int(value) for value in re.findall(r"\d+", chunk))
    return cited


@rule("citations", REFERENCES, "Ссылки на источники", "п. 6.9.1")
def citations(model):
    if model.sources_index is None:
        return SKIP, "Список использованных источников не найден."

    sources = len(model.zone_after(model.sources_index))
    if not sources:
        return WARN, "Список использованных источников пуст."

    cited = _cited_numbers(model.running_text)
    if not cited:
        return (
            WARN,
            f"В списке {plural(sources, 'источник', 'источника', 'источников')}, но в тексте нет ни одной ссылки. "
            "Ссылку ставят номером источника в квадратных скобках: [5], [1, 4], [9, с. 25].",
        )

    unknown = sorted(value for value in cited if value > sources or value < 1)
    if unknown:
        return (
            FAIL,
            f"В тексте есть ссылки на источники, которых нет в списке (в списке {sources}): "
            f"{', '.join(f'[{value}]' for value in unknown)}.",
        )

    unused = [value for value in range(1, sources + 1) if value not in cited]
    if unused:
        return (
            WARN,
            f"На часть источников нет ссылок в тексте: {', '.join(str(value) for value in unused)}.",
        )
    return OK, f"На все источники ({sources}) есть ссылки в тексте."


@rule("sources_list", REFERENCES, "Оформление списка источников", "п. 6.16")
def sources_list(model):
    entries = model.zone_after(model.sources_index)
    if not entries:
        return SKIP, "Список использованных источников не найден."

    without_dot = [entry for entry in entries if re.match(r"^\d+[\s)]", entry.text)]
    unnumbered = [
        entry for entry in entries
        if not entry.has_numbering and not re.match(r"^\d+", entry.text)
    ]
    automatic = [entry for entry in entries if entry.has_numbering]

    if without_dot or unnumbered:
        examples = [snippet(entry.text, 70) for entry in without_dot + unnumbered]
        return FAIL, "Источники нумеруют арабскими цифрами с точкой: «1. Иванов, И. И. …».", examples
    if len(automatic) == len(entries):
        return INFO, "Номера источников ставит автонумерация Word — проверьте, что после номера стоит точка."
    return OK, "Источники пронумерованы арабскими цифрами с точкой."


@rule("sources_order", REFERENCES, "Порядок источников", "п. 6.16")
def sources_order(model):
    if model.sources_index is None:
        return SKIP, "Список использованных источников не найден."

    first_seen = []
    for match in CITATION.finditer(model.running_text):
        for value in re.findall(r"\d+", match.group(1)):
            if int(value) not in first_seen:
                first_seen.append(int(value))
    if not first_seen:
        return SKIP, "Ссылок на источники в тексте нет."

    # Каждый новый источник должен получать следующий по порядку номер
    highest = 0
    out_of_order = []
    for value in first_seen:
        if value > highest + 1:
            out_of_order.append(f"[{value}] встречается раньше, чем [{highest + 1}]")
        highest = max(highest, value)

    if out_of_order:
        return (
            WARN,
            "Источники располагают в порядке появления ссылок в тексте: первая ссылка — [1], следующий новый "
            "источник — [2] и так далее.",
            out_of_order,
        )
    return OK, "Источники идут в порядке появления ссылок в тексте."
