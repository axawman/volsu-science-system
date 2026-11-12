"""Автоисправление оформления по ГОСТ 7.32-2017.

Исправляется только то, что можно поправить, не меняя смысла работы: поля, шрифт,
интервалы, отступы, запись заголовков и подписей. Недостающие части, номера разделов,
подписи и ссылки программа не придумывает — они остаются автору.

Каждая функция-исправление получает DocumentModel и документ python-docx, меняет XML
документа на месте и возвращает список сделанного. Модель при этом не пересчитывается,
поэтому перестановка абзацев выполняется последней.
"""

import copy
import logging
import re
from collections import Counter

from docx.oxml import OxmlElement

from .document import APPENDIX, CORRECT_NAMES, REFERAT, _has_page_field, _page_field_alignment, w
from .rules import A4, CAPTION_REST, MARGINS, MARGIN_NAMES, plural

logger = logging.getLogger(__name__)

VAL = w("val")
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

A4_TWIPS = (11906, 16838)
MARGIN_TWIPS = {"left": 1701, "right": 851, "top": 1134, "bottom": 1134}
INDENT = 709          # 1,25 см
MIN_SIZE = 12
FONT = "Times New Roman"

# Листинги программ набирают моноширинным шрифтом — их оформление не трогаем
MONOSPACE = {
    "courier new", "courier", "consolas", "lucida console", "liberation mono", "dejavu sans mono",
    "cascadia code", "cascadia mono", "jetbrains mono", "fira code", "source code pro", "monospace",
}

FIXES = []


def fix(function):
    FIXES.append(function)
    return function


def apply_fixes(model, document):
    """Применяет все исправления и возвращает список сделанного."""
    applied = []
    for function in FIXES:
        try:
            applied += function(model, document) or []
        except Exception:
            # Необычная разметка: пропускаем одно исправление, остальные выполняются
            logger.exception("Исправление %s не выполнилось", function.__name__)
    return applied


# --- текст абзаца -----------------------------------------------------------


class Text:
    """Текст абзаца с правкой по позициям: меняются только затронутые символы,
    разбиение на фрагменты, их оформление и поля Word остаются как были."""

    def __init__(self, element):
        self.nodes = list(element.iter(w("t")))

    @property
    def value(self):
        return "".join(node.text or "" for node in self.nodes)

    def replace(self, start, end, new):
        offset = 0
        inserted = False
        for node in self.nodes:
            text = node.text or ""
            node_start, node_end = offset, offset + len(text)
            offset = node_end

            cut_from = min(max(start - node_start, 0), len(text))
            cut_to = min(max(end - node_start, 0), len(text))
            insert = ""
            if not inserted and (start < node_end or node is self.nodes[-1]):
                inserted = True
                insert = new
            if cut_from != cut_to or insert:
                node.text = text[:cut_from] + insert + text[cut_to:]
                node.set(XML_SPACE, "preserve")

    def remove_final_dot(self):
        stripped = self.value.rstrip()
        if stripped.endswith(".") and not stripped.endswith(".."):
            self.replace(len(stripped) - 1, len(stripped), "")
            return True
        return False

    def upper(self, start=0, end=None):
        value = self.value
        end = len(value) if end is None else end
        if value[start:end] == value[start:end].upper():
            return False
        self.replace(start, end, value[start:end].upper())
        return True


# --- оформление абзаца и фрагментов -------------------------------------------


def _set_alignment(paragraph, value):
    paragraph.element.get_or_add_pPr().get_or_add_jc().set(VAL, value)


def _set_first_line(paragraph, twips):
    indent = paragraph.element.get_or_add_pPr().get_or_add_ind()
    for name in ("hanging", "hangingChars", "firstLineChars"):
        indent.attrib.pop(w(name), None)
    indent.set(w("firstLine"), str(twips))


def _set_line_spacing(paragraph):
    spacing = paragraph.element.get_or_add_pPr().get_or_add_spacing()
    spacing.set(w("line"), "360")
    spacing.set(w("lineRule"), "auto")


def _set_page_break_before(paragraph):
    paragraph.element.get_or_add_pPr().get_or_add_pageBreakBefore().attrib.pop(VAL, None)


def _runs(paragraph):
    """Фрагменты с текстом вместе с их разобранным оформлением (порядок тот же, что в Paragraph.runs)."""
    elements = [
        run for run in paragraph.element.iter(w("r"))
        if "".join(node.text or "" for node in run.iter(w("t"))).strip()
    ]
    return zip(elements, paragraph.runs)


def _is_code(paragraph):
    total = paragraph.char_count
    mono = sum(len(run.text) for run in paragraph.runs if run.font and run.font.lower() in MONOSPACE)
    return total > 0 and mono > total / 2


# === Страница ===============================================================


@fix
def fix_page(model, document):
    applied = []
    resized = False
    margins_fixed = set()

    for element, section in zip(document.element.body.iter(w("sectPr")), model.sections):
        landscape = bool(section.width and section.height and section.width > section.height)

        if section.width and section.height:
            size = sorted((section.width, section.height))
            if any(abs(value - required) > 57 for value, required in zip(size, A4_TWIPS)):
                page = element.get_or_add_pgSz()
                width, height = reversed(A4_TWIPS) if landscape else A4_TWIPS
                page.set(w("w"), str(width))
                page.set(w("h"), str(height))
                resized = True

        # Альбомные страницы проверка пропускает — не трогаем их и здесь
        if section.margins and not landscape:
            for side, required in MARGINS.items():
                value = section.margins.get(side)
                if value is not None and abs(value / 56.7 - required) > 1:
                    element.get_or_add_pgMar().set(w(side), str(MARGIN_TWIPS[side]))
                    margins_fixed.add(MARGIN_NAMES[side])

    if resized:
        applied.append(f"Формат листа изменён на А4 ({A4[0]}×{A4[1]} мм).")
    if margins_fixed:
        applied.append(f"Исправлены поля страницы: {', '.join(sorted(margins_fixed))}.")
    return applied


def _append_page_field(container):
    """Номер страницы по центру: в пустой абзац колонтитула или в новый."""
    paragraphs = container.findall(w("p"))
    empty = next((item for item in paragraphs if not "".join(item.itertext()).strip() and len(item) <= 1), None)
    paragraph = empty if empty is not None else OxmlElement("w:p")
    if empty is None:
        container.append(paragraph)

    paragraph.get_or_add_pPr().get_or_add_jc().set(VAL, "center")
    field = OxmlElement("w:fldSimple")
    field.set(w("instr"), " PAGE ")
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "1"
    run.append(text)
    field.append(run)
    paragraph.append(field)


def _remove_page_field(container):
    removed = False
    for paragraph in container.iter(w("p")):
        if _has_page_field(paragraph):
            for child in list(paragraph):
                if child.tag != w("pPr"):
                    paragraph.remove(child)
            removed = True
    return removed


@fix
def fix_page_numbers(model, document):
    sections = model.sections
    doc_sections = list(document.sections)
    if not sections or len(sections) != len(doc_sections):
        return []

    applied = []
    first, first_doc = sections[0], doc_sections[0]

    if not any(section.footers.get("default") for section in sections):
        first_doc.footer.is_linked_to_previous = False
        done = set()
        for section in doc_sections:
            footer = section.footer
            # Секция со своим нижним колонтитулом перекрывает унаследованный — номер нужен и в нём
            if not footer.is_linked_to_previous and id(footer._element) not in done:
                done.add(id(footer._element))
                _append_page_field(footer._element)

        moved = False
        for section in doc_sections:
            for header in (section.header, section.first_page_header, section.even_page_header):
                if not header.is_linked_to_previous:
                    moved = _remove_page_field(header._element) or moved
        applied.append(
            "Номер страницы перенесён сверху вниз, по центру." if moved
            else "Добавлена нумерация страниц внизу по центру."
        )
        title_hidden = False
    else:
        centered = False
        for section in doc_sections:
            footer = section.footer
            if footer.is_linked_to_previous:
                continue
            if _page_field_alignment(footer._element, model.styles) not in (None, "center"):
                for element in footer._element.iter(w("p")):
                    if _has_page_field(element):
                        ppr = element.get_or_add_pPr()
                        ppr.get_or_add_jc().set(VAL, "center")
                        frame = ppr.find(w("framePr"))
                        if frame is not None and frame.get(w("xAlign")):
                            frame.set(w("xAlign"), "center")
                        centered = True
        if centered:
            applied.append("Номер страницы поставлен по центру.")
        title_hidden = (
            (first.title_page and not first.footers.get("first"))
            or (len(sections) > 1 and not first.footers.get("default"))
        )

    if not title_hidden:
        first_doc._sectPr.get_or_add_titlePg().attrib.pop(VAL, None)
        footer = first_doc.first_page_footer
        if not footer.is_linked_to_previous:
            _remove_page_field(footer._element)
        applied.append("Номер страницы убран с титульного листа.")
    return applied


# === Основной текст =========================================================


def _styled_paragraphs(model):
    """Заголовки и подписи: шрифт и цвет у них должны быть те же, что у текста."""
    result = [heading.paragraph for heading in model.structural]
    result += [heading.paragraph for heading in model.section_headings]
    result += [caption.paragraph for caption in model.figure_captions + model.table_captions]
    return result


@fix
def fix_font(model, document):
    paragraphs = model.text_paragraphs
    sizes = Counter()
    for paragraph in paragraphs:
        for run in paragraph.runs:
            if run.size is not None:
                sizes[run.size] += len(run.text)
    main_size = sizes.most_common(1)[0][0] if sizes else None
    target_size = main_size if main_size and main_size >= MIN_SIZE else MIN_SIZE

    fonts = colors = small = 0
    text_indexes = {paragraph.index for paragraph in paragraphs}

    for paragraph in paragraphs + _styled_paragraphs(model):
        for element, run in _runs(paragraph):
            font = (run.font or "").lower()
            if font != FONT.lower() and font not in MONOSPACE:
                node = element.get_or_add_rPr().get_or_add_rFonts()
                for name in ("ascii", "hAnsi", "cs", "eastAsia"):
                    node.set(w(name), FONT)
                for name in ("asciiTheme", "hAnsiTheme", "cstheme", "eastAsiaTheme"):
                    node.attrib.pop(w(name), None)
                fonts += 1

            if not run.in_hyperlink and run.color not in ("auto", "000000"):
                node = element.get_or_add_rPr().get_or_add_color()
                node.set(VAL, "000000")
                for name in ("themeColor", "themeTint", "themeShade"):
                    node.attrib.pop(w(name), None)
                colors += 1

            if paragraph.index in text_indexes and run.size is not None and run.size < MIN_SIZE:
                rpr = element.get_or_add_rPr()
                rpr.get_or_add_sz().set(VAL, str(int(target_size * 2)))
                complex_size = rpr.find(w("szCs"))
                if complex_size is not None:
                    complex_size.set(VAL, str(int(target_size * 2)))
                small += 1

    applied = []
    if fonts:
        applied.append(f"Шрифт текста, заголовков и подписей заменён на {FONT}.")
    if small:
        applied.append(f"Мелкий шрифт увеличен до {target_size:g} пт.")
    if colors:
        applied.append("Цветной текст сделан чёрным.")
    return applied


@fix
def fix_spacing_and_indent(model, document):
    spacing = indents = 0
    for paragraph in model.text_paragraphs:
        if _is_code(paragraph):
            continue

        line, line_rule = paragraph.line_spacing
        if line_rule != "auto" or not 350 <= (line or 0) <= 370:
            _set_line_spacing(paragraph)
            spacing += 1

        if (
            not paragraph.has_numbering and not paragraph.has_image and not paragraph.has_math
            and paragraph.alignment in ("left", "both")
            and not 690 <= paragraph.first_line_indent <= 730
        ):
            _set_first_line(paragraph, INDENT)
            indents += 1

    applied = []
    if spacing:
        applied.append(f"Полуторный интервал выставлен в {plural(spacing, 'абзаце', 'абзацах', 'абзацах')}.")
    if indents:
        applied.append(f"Абзацный отступ 1,25 см выставлен в {plural(indents, 'абзаце', 'абзацах', 'абзацах')}.")
    return applied


# === Заголовки ==============================================================

NUMBER_AT_START = re.compile(r"^\s*\d+(?:\.\d+)*\.?\s+")
APPENDIX_WORD = re.compile(r"^\s*приложени[ея](\s+[^\W_]{1,2}(?=$|[\s.:]))?", re.IGNORECASE)
APPENDIX_TITLE = re.compile(r"^[\s.:—–-]*(?=\S)")
DOT_AFTER_NUMBER = re.compile(r"^\s*\d+(?:\.\d+)*(\.)(?=\s)")


def _split_appendix_title(paragraph, word_end):
    """«ПРИЛОЖЕНИЕ А. Схема» → «ПРИЛОЖЕНИЕ А» и отдельной строкой ниже полужирное «Схема»."""
    text = Text(paragraph.element)
    rest = text.value[word_end:]
    separator = APPENDIX_TITLE.match(rest)
    if separator is None or paragraph.has_image or paragraph.has_section_break:
        return False

    title = copy.deepcopy(paragraph.element)
    paragraph.element.addnext(title)
    text.replace(word_end, len(text.value), "")

    title_text = Text(title)
    title_text.replace(0, word_end + separator.end(), "")
    first = title_text.value[:1]
    if first.islower():
        title_text.replace(0, 1, first.upper())

    # Разрыв страницы остаётся у строки «ПРИЛОЖЕНИЕ А», название идёт сразу под ней
    ppr = title.get_or_add_pPr()
    for child in ppr.findall(w("pageBreakBefore")):
        ppr.remove(child)
    for node in list(title.iter(w("br"), w("lastRenderedPageBreak"))):
        node.getparent().remove(node)
    ppr.get_or_add_jc().set(VAL, "center")
    for run in title.iter(w("r")):
        run.get_or_add_rPr().get_or_add_b().attrib.pop(VAL, None)
    return True


def _needs_new_page(model, paragraph):
    previous = model.previous_content(paragraph.index)
    under_heading = previous is not None and previous.index in model.structural_indexes
    return not under_heading and not model.starts_new_page(paragraph)


@fix
def fix_structural_headings(model, document):
    changed = renamed = pages = 0

    for heading in model.structural:
        paragraph = heading.paragraph
        text = Text(paragraph.element)
        touched = False

        if heading.numbered:
            match = NUMBER_AT_START.match(text.value)
            if match:
                text.replace(0, match.end(), "")
                touched = True
        touched = text.remove_final_dot() or touched

        if heading.wrong_name and heading.key in CORRECT_NAMES:
            text.replace(0, len(text.value), CORRECT_NAMES[heading.key])
            renamed += 1
        elif heading.key == APPENDIX:
            # Прописными пишут только слово «ПРИЛОЖЕНИЕ» с буквой, название приложения — нет
            match = APPENDIX_WORD.match(text.value)
            if match:
                touched = text.upper(0, match.end()) or touched
                if match.group(1):
                    touched = _split_appendix_title(paragraph, match.end()) or touched
        elif not paragraph.is_uppercase:
            touched = text.upper() or touched

        if paragraph.alignment != "center":
            _set_alignment(paragraph, "center")
            _set_first_line(paragraph, 0)
            touched = True

        if _needs_new_page(model, paragraph):
            _set_page_break_before(paragraph)
            pages += 1
        changed += touched

    applied = []
    if renamed:
        applied.append(
            f"Названия структурных элементов заменены на принятые в ГОСТ: "
            f"{plural(renamed, 'заголовок', 'заголовка', 'заголовков')}."
        )
    if changed:
        applied.append(
            "Заголовки структурных элементов набраны прописными, по центру, без номера и точки: "
            f"{plural(changed, 'заголовок', 'заголовка', 'заголовков')}."
        )
    if pages:
        applied.append(
            "Разрыв страницы добавлен перед структурными элементами: "
            f"{plural(pages, 'заголовок', 'заголовка', 'заголовков')}."
        )
    return applied


@fix
def fix_section_headings(model, document):
    changed = pages = 0

    for heading in model.section_headings:
        paragraph = heading.paragraph
        text = Text(paragraph.element)
        touched = False

        match = DOT_AFTER_NUMBER.match(text.value)
        if match:
            text.replace(match.start(1), match.end(1), "")
            touched = True
        touched = text.remove_final_dot() or touched

        value = text.value
        prefix = NUMBER_AT_START.match(value)
        start = prefix.end() if prefix else len(value) - len(value.lstrip())
        if value[start:start + 1].isalpha() and value[start].islower():
            text.replace(start, start + 1, value[start].upper())
            touched = True

        if not paragraph.is_bold:
            for element, _ in _runs(paragraph):
                element.get_or_add_rPr().get_or_add_b().attrib.pop(VAL, None)
            touched = True

        if paragraph.alignment == "center":
            _set_alignment(paragraph, "left")
            if not paragraph.has_numbering:
                _set_first_line(paragraph, INDENT)
            touched = True
        elif not paragraph.has_numbering and not 690 <= paragraph.first_line_indent <= 730:
            _set_first_line(paragraph, INDENT)
            touched = True

        # Уровень заголовка без номера и без стиля неизвестен — разрыв ставим только там, где он точно нужен
        top_level = len(heading.number) == 1 if heading.number else paragraph.outline_level == 0
        if top_level and not model.starts_new_page(paragraph):
            _set_page_break_before(paragraph)
            pages += 1
        changed += touched

    applied = []
    if changed:
        applied.append(
            "Заголовки разделов оформлены полужирным, с абзацного отступа, без точек: "
            f"{plural(changed, 'заголовок', 'заголовка', 'заголовков')}."
        )
    if pages:
        applied.append(f"Разрыв страницы добавлен перед {plural(pages, 'разделом', 'разделами', 'разделами')}.")
    return applied


# === Рисунки и таблицы ======================================================

CAPTION_TEXT = re.compile(
    r"^(\s*)(рисунок|рис\.?|таблица|табл\.?)(\s*)((?:[А-ЯA-Z]\.)?\d+(?:\.\d+)*)(.*)$",
    re.IGNORECASE | re.DOTALL,
)
CAPTION_SEPARATOR = re.compile(r"^[\s.:—–-]*")


def _fix_caption_text(paragraph, full_word):
    """«Рис.2. Схема.» → «Рисунок 2 — Схема». Правки идут с конца строки, чтобы позиции не съезжали."""
    text = Text(paragraph.element)
    changed = text.remove_final_dot()

    match = CAPTION_TEXT.match(text.value)
    if not match:
        return changed

    rest = match.group(5)
    if rest.strip() and not CAPTION_REST.match(rest):
        separator = CAPTION_SEPARATOR.match(rest)
        text.replace(match.start(5), match.start(5) + separator.end(), " — ")
        changed = True
    if match.group(3) != " ":
        text.replace(match.start(3), match.end(3), " ")
        changed = True
    if match.group(2) != full_word:
        text.replace(match.start(2), match.end(2), full_word)
        changed = True
    return changed


def _movable(paragraph):
    return not (paragraph.has_section_break or paragraph.has_page_break or paragraph.page_break_before
                or paragraph.has_image)


@fix
def fix_captions(model, document):
    figures = tables = moved = 0
    moves = []

    for caption in model.figure_captions:
        paragraph = caption.paragraph
        touched = _fix_caption_text(paragraph, "Рисунок")
        if paragraph.alignment != "center":
            _set_alignment(paragraph, "center")
            _set_first_line(paragraph, 0)
            touched = True
        figures += touched

        previous = model.previous_content(paragraph.index)
        following = model.next_content(paragraph.index)
        image_above = paragraph.has_image or (previous is not None and previous.has_image)
        if not image_above and following is not None and following.has_image and _movable(paragraph):
            moves.append((following.element.addnext, paragraph.element))

    for caption in model.table_captions:
        paragraph = caption.paragraph
        touched = _fix_caption_text(paragraph, "Таблица")
        if paragraph.alignment not in ("left", "both"):
            _set_alignment(paragraph, "left")
            _set_first_line(paragraph, 0)
            touched = True
        elif paragraph.first_line_indent > 30:
            _set_first_line(paragraph, 0)
            touched = True
        tables += touched

        previous = model.previous_content(paragraph.index)
        following = model.next_content(paragraph.index)
        below = not (following is not None and following.is_table) and previous is not None and previous.is_table
        if below and _movable(paragraph):
            moves.append((previous.element.addprevious, paragraph.element))

    # Перестановка — в самом конце: остальным исправлениям нужен исходный порядок абзацев
    for move, element in moves:
        move(element)
        moved += 1

    applied = []
    if figures:
        applied.append(f"Исправлены подписи рисунков: {figures}.")
    if tables:
        applied.append(f"Исправлены названия таблиц: {tables}.")
    if moved:
        applied.append(f"Подписи перенесены под рисунки, названия — над таблицы: {moved}.")
    return applied


# === Реферат и источники ====================================================

SOURCE_NUMBER = re.compile(r"^(\s*\d+)([\s)])")


@fix
def fix_abstract_and_sources(model, document):
    applied = []

    referat = next((heading for heading in model.structural if heading.key == REFERAT), None)
    if referat is not None:
        for paragraph in model.zone_after(referat.paragraph.index):
            if paragraph.is_uppercase and "," in paragraph.text and Text(paragraph.element).remove_final_dot():
                applied.append("Убрана точка после ключевых слов в реферате.")

    entries = model.zone_after(model.sources_index)
    numbered = 0
    for entry in entries:
        text = Text(entry.element)
        match = SOURCE_NUMBER.match(text.value)
        if match:
            # «1 Иванов» и «1) Иванов» → «1. Иванов»
            closing = match.group(2) == ")"
            text.replace(match.end(1), match.end(1) + closing, ".")
            numbered += 1

    plain = [entry for entry in entries if not entry.has_numbering and not re.match(r"^\d", entry.text)]
    if entries and len(plain) == len(entries):
        for position, entry in enumerate(entries, start=1):
            Text(entry.element).replace(0, 0, f"{position}. ")
        numbered += len(entries)

    if numbered:
        applied.append(
            f"Источники пронумерованы арабскими цифрами с точкой: {plural(numbered, 'запись', 'записи', 'записей')}."
        )
    return applied
