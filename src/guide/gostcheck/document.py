"""Разбор .docx: абзацы с «эффективным» форматированием и разметка частей работы.

Форматирование читается прямо из XML, а не через свойства python-docx: в файлах
из Word и LibreOffice встречаются значения, на которых те падают (например,
выравнивание "end"). Значение свойства ищется по цепочке: сам абзац или
фрагмент → его стиль → базовые стили → настройки документа по умолчанию.
"""

import re
from dataclasses import dataclass, field
from functools import cached_property

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"

TWIPS_PER_MM = 1440 / 25.4
TWIPS_PER_CM = TWIPS_PER_MM * 10


def w(tag):
    return f"{{{W_NS}}}{tag}"


def _val(element, tag):
    """Атрибут w:val дочернего элемента или None."""
    if element is None:
        return None
    child = element.find(w(tag))
    return None if child is None else child.get(w("val"))


def _toggle(element, tag):
    """Свойство-переключатель (полужирный, прописные): True, False или None, если не задано."""
    if element is None:
        return None
    child = element.find(w(tag))
    if child is None:
        return None
    return child.get(w("val")) not in ("0", "false", "off")


def _int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


class StyleSheet:
    def __init__(self, styles_element):
        self.by_id = {}
        self.default_paragraph_id = None
        self.default_ppr = None
        self.default_rpr = None

        if styles_element is None:
            return

        for style in styles_element.iter(w("style")):
            style_id = style.get(w("styleId"))
            if not style_id:
                continue
            self.by_id[style_id] = style
            if style.get(w("type")) == "paragraph" and style.get(w("default")) in ("1", "true"):
                self.default_paragraph_id = style_id

        defaults = styles_element.find(w("docDefaults"))
        if defaults is not None:
            ppr_default = defaults.find(w("pPrDefault"))
            rpr_default = defaults.find(w("rPrDefault"))
            self.default_ppr = None if ppr_default is None else ppr_default.find(w("pPr"))
            self.default_rpr = None if rpr_default is None else rpr_default.find(w("rPr"))

    def chain(self, style_id):
        """Стиль и все его базовые стили."""
        seen = set()
        while style_id and style_id in self.by_id and style_id not in seen:
            seen.add(style_id)
            style = self.by_id[style_id]
            yield style
            style_id = _val(style, "basedOn")

    def name(self, style_id):
        style = self.by_id.get(style_id)
        return (_val(style, "name") or "") if style is not None else ""


def _first(sources, getter):
    for source in sources:
        if source is None:
            continue
        value = getter(source)
        if value is not None:
            return value
    return None


def _font_name(rpr):
    fonts = rpr.find(w("rFonts"))
    if fonts is None:
        return None
    # Кириллица берётся из hAnsi; шрифт из темы по имени не определить
    return fonts.get(w("hAnsi")) or fonts.get(w("ascii"))


def _line_spacing(ppr):
    spacing = ppr.find(w("spacing"))
    if spacing is None or spacing.get(w("line")) is None:
        return None
    return _int(spacing.get(w("line"))), spacing.get(w("lineRule")) or "auto"


def _first_line_indent(ppr):
    indent = ppr.find(w("ind"))
    if indent is None:
        return None
    if indent.get(w("firstLine")) is not None:
        return _int(indent.get(w("firstLine")))
    if indent.get(w("hanging")) is not None:
        hanging = _int(indent.get(w("hanging")))
        return None if hanging is None else -hanging
    return None


@dataclass
class Run:
    text: str
    font: str
    size: float
    bold: bool
    caps: bool
    color: str
    in_hyperlink: bool


class Block:
    is_table = False
    text = ""
    has_image = False


class Table(Block):
    is_table = True

    def __init__(self, element, index):
        self.element = element
        self.index = index


class Paragraph(Block):
    def __init__(self, element, index, styles, in_toc_field=False):
        self.element = element
        self.index = index
        self.styles = styles
        self.in_toc_field = in_toc_field
        self.ppr = element.find(w("pPr"))
        self.style_id = _val(self.ppr, "pStyle") or styles.default_paragraph_id
        self._scan()

    def _scan(self):
        """Один проход по содержимому: текст, картинки, разрывы страницы."""
        parts = []
        self.has_image = False
        self.has_math = False
        self.break_before_text = False
        self.break_at_end = False

        for node in self.element.iter():
            tag = node.tag
            if tag == w("t"):
                if node.text:
                    parts.append(node.text)
                    if node.text.strip():
                        self.break_at_end = False
            elif tag == w("tab"):
                parts.append("\t")
            elif tag == w("noBreakHyphen"):
                parts.append("-")
            elif tag == w("br"):
                if node.get(w("type")) == "page":
                    if "".join(parts).strip():
                        self.break_at_end = True
                    else:
                        self.break_before_text = True
                else:
                    parts.append(" ")
            elif tag == w("lastRenderedPageBreak"):
                if not "".join(parts).strip():
                    self.break_before_text = True
            elif tag in (w("drawing"), w("pict"), w("object")):
                self.has_image = True
            elif tag == f"{{{M_NS}}}oMath":
                self.has_math = True

        self.text = "".join(parts).strip()
        self.has_page_break = self.break_before_text or self.break_at_end

    # --- свойства абзаца -------------------------------------------------

    def _ppr_sources(self):
        yield self.ppr
        for style in self.styles.chain(self.style_id):
            yield style.find(w("pPr"))
        yield self.styles.default_ppr

    def _style_rpr_sources(self):
        for style in self.styles.chain(self.style_id):
            yield style.find(w("rPr"))
        yield self.styles.default_rpr

    @cached_property
    def style_name(self):
        return self.styles.name(self.style_id)

    @cached_property
    def alignment(self):
        value = _first(self._ppr_sources(), lambda ppr: _val(ppr, "jc")) or "left"
        return {"start": "left", "end": "right"}.get(value, value)

    @cached_property
    def line_spacing(self):
        """(значение, правило): правило "auto" — в 240-х долях строки, иначе в двадцатых пункта."""
        return _first(self._ppr_sources(), _line_spacing) or (240, "auto")

    @cached_property
    def first_line_indent(self):
        """Отступ первой строки в twips; отрицательный — выступ."""
        return _first(self._ppr_sources(), _first_line_indent) or 0

    @cached_property
    def page_break_before(self):
        return bool(_first(self._ppr_sources(), lambda ppr: _toggle(ppr, "pageBreakBefore")))

    @cached_property
    def outline_level(self):
        return _int(_first(self._ppr_sources(), lambda ppr: _val(ppr, "outlineLvl")))

    @cached_property
    def has_numbering(self):
        def numbering_id(ppr):
            numpr = ppr.find(w("numPr"))
            return None if numpr is None else (_val(numpr, "numId") or "1")

        return (_first(self._ppr_sources(), numbering_id) or "0") != "0"

    @cached_property
    def has_section_break(self):
        return self.ppr is not None and self.ppr.find(w("sectPr")) is not None

    @cached_property
    def is_heading_style(self):
        if self.outline_level is not None and self.outline_level < 9:
            return True
        return bool(re.match(r"(heading|заголовок)\s*\d", self.style_name.lower()))

    # --- фрагменты текста ------------------------------------------------

    @cached_property
    def runs(self):
        result = []
        style_sources = list(self._style_rpr_sources())

        for run in self.element.iter(w("r")):
            text = "".join(node.text or "" for node in run.iter(w("t")))
            if not text.strip():
                continue

            rpr = run.find(w("rPr"))
            sources = [rpr]
            sources += [style.find(w("rPr")) for style in self.styles.chain(_val(rpr, "rStyle"))]
            sources += style_sources

            size = _int(_first(sources, lambda item: _val(item, "sz")))
            parent = run.getparent()
            result.append(Run(
                text=text,
                font=_first(sources, _font_name),
                size=None if size is None else size / 2,
                bold=bool(_first(sources, lambda item: _toggle(item, "b"))),
                caps=bool(_first(sources, lambda item: _toggle(item, "caps"))),
                color=(_first(sources, lambda item: _val(item, "color")) or "auto").lower(),
                in_hyperlink=parent is not None and parent.tag == w("hyperlink"),
            ))
        return result

    @cached_property
    def char_count(self):
        return sum(len(run.text) for run in self.runs)

    @cached_property
    def is_bold(self):
        """Полужирным набран почти весь абзац."""
        total = self.char_count
        return total > 0 and sum(len(run.text) for run in self.runs if run.bold) >= 0.8 * total

    @cached_property
    def is_uppercase(self):
        letters = [char for run in self.runs for char in (run.text.upper() if run.caps else run.text) if char.isalpha()]
        return bool(letters) and all(char.isupper() for char in letters)


# --- секции: размер листа, поля, колонтитулы --------------------------------


@dataclass
class Section:
    width: int = None
    height: int = None
    margins: dict = field(default_factory=dict)
    title_page: bool = False
    footers: dict = field(default_factory=dict)   # тип ("default", "first") → есть ли номер страницы
    headers: dict = field(default_factory=dict)
    footer_alignment: str = None

    @property
    def landscape(self):
        return bool(self.width and self.height and self.width > self.height)


def _has_page_field(element):
    for node in element.iter():
        if node.tag == w("instrText") and node.text and re.search(r"\bPAGE\b", node.text):
            return True
        if node.tag == w("fldSimple") and re.search(r"\bPAGE\b", node.get(w("instr")) or ""):
            return True
    return False


def _page_field_alignment(element, styles):
    for index, paragraph in enumerate(element.iter(w("p"))):
        if _has_page_field(paragraph):
            # Word ставит номер и в рамке: тогда положение задаёт она, а не выравнивание абзаца
            frame = paragraph.find(f"{w('pPr')}/{w('framePr')}")
            if frame is not None and frame.get(w("xAlign")):
                return frame.get(w("xAlign"))
            return Paragraph(paragraph, index, styles).alignment
    return None


def _read_sections(document, styles):
    sections = []
    footers = {}
    headers = {}
    footer_alignment = None

    for sect in document.element.body.iter(w("sectPr")):
        section = Section()

        size = sect.find(w("pgSz"))
        if size is not None:
            section.width = _int(size.get(w("w")))
            section.height = _int(size.get(w("h")))

        margins = sect.find(w("pgMar"))
        if margins is not None:
            section.margins = {side: _int(margins.get(w(side))) for side in ("left", "right", "top", "bottom")}

        section.title_page = bool(_toggle(sect, "titlePg"))

        # Секция без своих колонтитулов наследует их от предыдущей
        for tag, store in (("footerReference", footers), ("headerReference", headers)):
            for reference in sect.findall(w(tag)):
                relation_id = reference.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
                part = document.part.related_parts.get(relation_id)
                if part is None:
                    continue
                kind = reference.get(w("type")) or "default"
                store[kind] = _has_page_field(part.element)
                if tag == "footerReference" and kind == "default" and store[kind]:
                    footer_alignment = _page_field_alignment(part.element, styles)

        section.footers = dict(footers)
        section.headers = dict(headers)
        section.footer_alignment = footer_alignment
        sections.append(section)

    return sections


# --- разметка частей работы --------------------------------------------------

REFERAT, TOC, INTRO, CONCLUSION, SOURCES, APPENDIX, EXECUTORS, TERMS = (
    "referat", "toc", "intro", "conclusion", "sources", "appendix", "executors", "terms",
)

STRUCTURAL_NAMES = {
    "список исполнителей": EXECUTORS,
    "реферат": REFERAT,
    "содержание": TOC,
    "термины и определения": TERMS,
    "перечень сокращений и обозначений": TERMS,
    "введение": INTRO,
    "заключение": CONCLUSION,
    "список использованных источников": SOURCES,
}

# Распространённые названия, которых в ГОСТ 7.32-2017 нет
WRONG_NAMES = {
    "оглавление": TOC,
    "аннотация": REFERAT,
    "список литературы": SOURCES,
    "список использованной литературы": SOURCES,
    "список источников": SOURCES,
    "список использованных источников и литературы": SOURCES,
    "библиографический список": SOURCES,
    "литература": SOURCES,
    "обозначения и сокращения": TERMS,
    "определения, обозначения и сокращения": TERMS,
}

CORRECT_NAMES = {
    REFERAT: "РЕФЕРАТ",
    TOC: "СОДЕРЖАНИЕ",
    INTRO: "ВВЕДЕНИЕ",
    CONCLUSION: "ЗАКЛЮЧЕНИЕ",
    SOURCES: "СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ",
}

NUMBER_PREFIX = re.compile(r"^(\d+(?:\.\d+)*)(\.?)\s+(?=\S)")
TOC_LINE = re.compile(r"(\.{3,}|…|\t)[.\s…]*\d*\s*$")
TOC_STYLE = re.compile(r"^(toc|contents|оглавление|содержание)\s*\d*$", re.IGNORECASE)
APPENDIX_HEADING = re.compile(r"^приложени[ея](\s+[а-я])?(?=$|[\s.:])", re.IGNORECASE)
FIGURE_CAPTION = re.compile(r"^(рисунок|рис\.?)\s*((?:[А-ЯA-Z]\.)?\d+(?:\.\d+)*)(.*)$", re.IGNORECASE | re.DOTALL)
TABLE_CAPTION = re.compile(r"^(таблица|табл\.?)\s*((?:[А-ЯA-Z]\.)?\d+(?:\.\d+)*)(.*)$", re.IGNORECASE | re.DOTALL)
TABLE_CONTINUATION = re.compile(r"^(продолжение|окончание)\s+таблицы\s", re.IGNORECASE)
DASH_START = re.compile(r"^\s*[—–-]")


def normalize(text):
    return re.sub(r"\s+", " ", text.lower().replace("ё", "е")).strip()


@dataclass
class StructuralHeading:
    paragraph: Paragraph
    key: str
    numbered: bool = False       # перед названием стоит номер
    wrong_name: bool = False     # название не из ГОСТ


@dataclass
class SectionHeading:
    paragraph: Paragraph
    number: tuple = None         # (2, 3) для «2.3»; None — номера в тексте нет
    dot_after_number: bool = False
    auto_numbered: bool = False  # номер ставит Word (нумерованный список)
    title: str = ""

    @property
    def level(self):
        if self.number:
            return len(self.number)
        outline = self.paragraph.outline_level
        return 1 if outline is None else outline + 1


@dataclass
class Caption:
    paragraph: Paragraph
    word: str                    # как написано: «Рисунок», «Рис.»
    number: str                  # «2», «2.1», «А.3»
    rest: str                    # всё после номера


class DocumentModel:
    """Документ, разложенный на блоки и части работы."""

    def __init__(self, document):
        self.styles = StyleSheet(document.styles.element)
        self.sections = _read_sections(document, self.styles)
        self.blocks = list(self._read_blocks(document.element.body))
        for index, block in enumerate(self.blocks):
            block.index = index
        self._mark_up()

    def _read_blocks(self, parent, in_toc_field=False):
        for child in parent:
            if child.tag == w("p"):
                yield Paragraph(child, 0, self.styles, in_toc_field)
            elif child.tag == w("tbl"):
                yield Table(child, 0)
            elif child.tag == w("sdt"):
                # Автособираемое оглавление Word лежит внутри элемента управления содержимым
                content = child.find(w("sdtContent"))
                if content is not None:
                    gallery = child.find(f".//{w('docPartGallery')}")
                    is_toc = gallery is not None and "Table of Contents" in (gallery.get(w("val")) or "")
                    yield from self._read_blocks(content, in_toc_field or is_toc)

    # --- навигация по блокам ---------------------------------------------

    def previous_content(self, index):
        """Ближайший блок выше, в котором что-то есть (текст, рисунок или таблица)."""
        for block in reversed(self.blocks[:index]):
            if block.is_table or block.text or block.has_image:
                return block
        return None

    def next_content(self, index):
        for block in self.blocks[index + 1:]:
            if block.is_table or block.text or block.has_image:
                return block
        return None

    def starts_new_page(self, paragraph):
        if paragraph.page_break_before or paragraph.break_before_text:
            return True

        for block in reversed(self.blocks[:paragraph.index]):
            if block.is_table:
                return False
            if block.text or block.has_image:
                return block.break_at_end or block.has_section_break
            if block.has_page_break or block.has_section_break:
                return True
        return True  # начало документа

    # --- разметка ---------------------------------------------------------

    def _mark_up(self):
        paragraphs = [block for block in self.blocks if not block.is_table]

        self.toc_indexes = {
            paragraph.index
            for paragraph in paragraphs
            if paragraph.in_toc_field or TOC_STYLE.match(paragraph.style_name) or TOC_LINE.search(paragraph.text)
        }

        self.structural = []
        for paragraph in paragraphs:
            if paragraph.index in self.toc_indexes:
                continue
            heading = self._structural_heading(paragraph)
            if heading:
                self.structural.append(heading)

        first_index = {}
        for heading in self.structural:
            first_index.setdefault(heading.key, heading.paragraph.index)
        self.intro_index = first_index.get(INTRO)
        self.conclusion_index = first_index.get(CONCLUSION)
        self.sources_index = first_index.get(SOURCES)

        # Титульный лист и всё перед рефератом/содержанием/введением в проверку текста не входит
        starts = [first_index[key] for key in (EXECUTORS, REFERAT, TOC, INTRO) if key in first_index]
        self.main_start = min(starts) if starts else 0

        # «Приложения» до основной части (например, пункт задания на практику) — не приложения работы
        after = max(
            [index for index in (self.intro_index, self.conclusion_index, self.sources_index) if index is not None],
            default=self.main_start,
        )
        self.structural = [
            heading for heading in self.structural
            if heading.key != APPENDIX or heading.paragraph.index > after
        ]
        appendixes = [heading.paragraph.index for heading in self.structural if heading.key == APPENDIX]
        self.appendix_start = min(appendixes) if appendixes else None
        self.structural_indexes = {heading.paragraph.index for heading in self.structural}

        # Оглавление, набранное вручную: строки сразу после заголовка «Содержание»
        if TOC in first_index:
            for block in self.blocks[first_index[TOC] + 1:]:
                if block.is_table or block.has_image or block.index in self.structural_indexes:
                    break
                if block.text and block.index not in self.toc_indexes:
                    # При отсутствии введения основная часть может начаться сразу после оглавления.
                    if len(block.text) > 150 or (NUMBER_PREFIX.match(block.text) and self.starts_new_page(block)):
                        break
                self.toc_indexes.add(block.index)

        self._find_captions(paragraphs)
        self._find_section_headings(paragraphs)

        # Название приложения — строка по центру сразу под «ПРИЛОЖЕНИЕ А»; это заголовок, а не текст
        self.appendix_titles = set()
        for heading in self.structural:
            following = self.next_content(heading.paragraph.index) if heading.key == APPENDIX else None
            if (following is not None and not following.is_table and not following.has_image
                    and following.alignment == "center" and len(following.text) <= 150):
                self.appendix_titles.add(following.index)

        skip = (
            self.toc_indexes | self.structural_indexes | self.appendix_titles
            | {heading.paragraph.index for heading in self.section_headings}
            | {caption.paragraph.index for caption in self.figure_captions + self.table_captions}
            | self.table_continuations
        )
        self.text_paragraphs = [
            paragraph for paragraph in paragraphs
            if paragraph.index >= self.main_start
            and paragraph.index not in skip
            and paragraph.char_count >= 3
            and not (paragraph.has_math and paragraph.char_count < 20)
        ]

    def _structural_heading(self, paragraph):
        text = paragraph.text
        if not text or len(text) > 150 or paragraph.has_image:
            return None

        prefix = NUMBER_PREFIX.match(text)
        name = normalize(text[prefix.end():] if prefix else text)
        short_name = name[:-1].strip() if name.endswith((".", ":")) else name

        if short_name in STRUCTURAL_NAMES:
            return StructuralHeading(paragraph, STRUCTURAL_NAMES[short_name], numbered=bool(prefix))
        if short_name in WRONG_NAMES:
            return StructuralHeading(paragraph, WRONG_NAMES[short_name], numbered=bool(prefix), wrong_name=True)

        # «Приложение А» или «Приложение А. Название»; предложение из текста заканчивается точкой
        if APPENDIX_HEADING.match(name) and not (name.endswith(".") and len(name) > 20):
            return StructuralHeading(paragraph, APPENDIX, numbered=bool(prefix))
        return None

    def zone_after(self, index):
        """Абзацы от заголовка структурного элемента до следующего структурного элемента."""
        if index is None:
            return []
        end = min((item for item in self.structural_indexes if item > index), default=len(self.blocks))
        return [block for block in self.blocks[index + 1:end] if not block.is_table and block.text]

    def _find_captions(self, paragraphs):
        self.figure_captions = []
        self.table_captions = []
        self.table_continuations = set()

        for paragraph in paragraphs:
            index = paragraph.index
            text = paragraph.text
            if index < self.main_start or index in self.toc_indexes or not text or len(text) > 300:
                continue

            previous = self.previous_content(index)
            following = self.next_content(index)

            if TABLE_CONTINUATION.match(text):
                self.table_continuations.add(index)
                continue

            match = FIGURE_CAPTION.match(text)
            if match:
                near_image = paragraph.has_image or any(block is not None and block.has_image
                                                        for block in (previous, following))
                # «Рисунок 2 показывает…» в начале предложения — не подпись
                if near_image or DASH_START.match(match.group(3)) or paragraph.alignment == "center":
                    self.figure_captions.append(Caption(paragraph, match.group(1), match.group(2), match.group(3)))
                    continue

            match = TABLE_CAPTION.match(text)
            if match:
                near_table = any(block is not None and block.is_table for block in (previous, following))
                if near_table or DASH_START.match(match.group(3)):
                    self.table_captions.append(Caption(paragraph, match.group(1), match.group(2), match.group(3)))

    def _find_section_headings(self, paragraphs):
        """Заголовки разделов и подразделов основной части (между введением и заключением)."""
        start = self.intro_index if self.intro_index is not None else self.main_start
        ends = [index for index in (self.conclusion_index, self.sources_index, self.appendix_start)
                if index is not None and index > start]
        end = min(ends) if ends else len(self.blocks)
        captions = {caption.paragraph.index for caption in self.figure_captions + self.table_captions}

        self.section_headings = []
        for paragraph in paragraphs:
            index = paragraph.index
            text = paragraph.text
            if not start <= index < end or not text or "\n" in text:
                continue
            if (index in self.toc_indexes or index in self.structural_indexes or index in captions
                    or index in self.table_continuations or paragraph.has_image):
                continue

            styled = paragraph.is_heading_style
            prefix = NUMBER_PREFIX.match(text)
            no_end_punctuation = not text.endswith((".", ":", ";", ","))

            if prefix and len(text) <= 200:
                # Короткая нумерованная строка без знака в конце — заголовок, даже если не полужирная
                plain = (
                    len(text) <= 100 and no_end_punctuation
                    and not paragraph.has_numbering and text[prefix.end()].isupper()
                )
                if styled or paragraph.is_bold or plain:
                    self.section_headings.append(SectionHeading(
                        paragraph,
                        number=tuple(int(part) for part in prefix.group(1).split(".")),
                        dot_after_number=bool(prefix.group(2)),
                        title=text[prefix.end():],
                    ))
                    continue

            if styled or (paragraph.is_bold and len(text) <= 150 and no_end_punctuation):
                self.section_headings.append(SectionHeading(
                    paragraph,
                    auto_numbered=paragraph.has_numbering,
                    title=text,
                ))

    # --- ссылки в тексте --------------------------------------------------

    @cached_property
    def running_text(self):
        """Текст работы без заголовков и подписей — в нём ищутся ссылки на рисунки, таблицы, источники."""
        sources_zone = {paragraph.index for paragraph in self.zone_after(self.sources_index)}
        parts = [paragraph.text for paragraph in self.text_paragraphs if paragraph.index not in sources_zone]
        # Текст в ячейках таблиц тоже может ссылаться на рисунки и источники
        for block in self.blocks:
            if block.is_table and block.index >= self.main_start:
                parts.append(" ".join(node.text or "" for node in block.element.iter(w("t"))))
        return "\n".join(parts)

    @cached_property
    def tables(self):
        return [block for block in self.blocks if block.is_table and block.index >= self.main_start]

    @cached_property
    def images(self):
        return [block for block in self.blocks
                if not block.is_table and block.has_image and block.index >= self.main_start]
