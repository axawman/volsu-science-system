import hashlib
import io
import os
import shutil
import tempfile
import zipfile
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.test.utils import override_settings
from django.urls import reverse
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Mm, Pt
from PIL import Image

from works.models import Work, WorkVersionFile

from .gostcheck import check_docx, fix_docx
from .gostcheck.report import report_to_text
from .models import GuideFile, GuideSection


class GuideInitialContentTests(TestCase):
    def test_migration_creates_published_sections(self):
        sections = GuideSection.objects.filter(is_published=True)

        self.assertTrue(sections.filter(slug="oformlenie-teksta").exists())
        self.assertFalse(sections.filter(content="").exists())


class GuideViewsTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.media_root = tempfile.mkdtemp()
        cls.media_override = override_settings(MEDIA_ROOT=cls.media_root)
        cls.media_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls.media_override.disable()
        shutil.rmtree(cls.media_root, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        GuideSection.objects.all().delete()
        self.published = GuideSection.objects.create(
            title="Оформление текста", slug="text", content="## Поля", sort_order=1
        )
        self.hidden = GuideSection.objects.create(
            title="Черновик", slug="draft", is_published=False, sort_order=2
        )

    def create_file(self, **kwargs):
        return GuideFile.objects.create(
            title="Шаблон",
            file=SimpleUploadedFile("template.docx", b"docx-content"),
            **kwargs,
        )

    def test_index_lists_only_published_sections(self):
        response = self.client.get(reverse("guide_index"))

        self.assertContains(response, "Оформление текста")
        self.assertNotContains(response, "Черновик")

    def test_hidden_section_returns_404_for_regular_user(self):
        response = self.client.get(reverse("guide_section", kwargs={"slug": "draft"}))

        self.assertEqual(response.status_code, 404)

    def test_staff_can_preview_hidden_section(self):
        staff = User.objects.create_user("staff", password="password", is_staff=True)
        self.client.force_login(staff)

        response = self.client.get(reverse("guide_section", kwargs={"slug": "draft"}))

        self.assertContains(response, "Скрыт от пользователей")

    def test_section_page_links_to_neighbours(self):
        GuideSection.objects.create(title="Таблицы", slug="tables", sort_order=3)

        response = self.client.get(reverse("guide_section", kwargs={"slug": "text"}))

        self.assertIsNone(response.context["previous_section"])
        self.assertEqual(response.context["next_section"].slug, "tables")

    def test_direct_media_url_never_serves_guide_files(self):
        attachment = self.create_file(is_published=False)
        for debug in (False, True):
            with self.settings(DEBUG=debug):
                self.assertEqual(self.client.get(attachment.file.url).status_code, 404)

    def test_published_file_downloads(self):
        guide_file = self.create_file()

        response = self.client.get(reverse("guide_file_download", kwargs={"file_id": guide_file.id}))

        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(b"".join(response.streaming_content), b"docx-content")

    def test_file_of_hidden_section_is_not_downloadable(self):
        guide_file = self.create_file(section=self.hidden)

        response = self.client.get(reverse("guide_file_download", kwargs={"file_id": guide_file.id}))

        self.assertEqual(response.status_code, 404)

    def test_unpublished_file_is_not_downloadable(self):
        guide_file = self.create_file(is_published=False)

        response = self.client.get(reverse("guide_file_download", kwargs={"file_id": guide_file.id}))

        self.assertEqual(response.status_code, 404)

    def test_home_shows_guide_sections_and_general_files(self):
        self.create_file()
        GuideFile.objects.create(
            title="Файл раздела",
            section=self.published,
            file=SimpleUploadedFile("section.pdf", b"pdf-content"),
        )

        response = self.client.get(reverse("home"))

        self.assertContains(response, "Оформление текста")
        self.assertContains(response, "Шаблон")
        self.assertNotContains(response, "Файл раздела")
        self.assertNotContains(response, "Черновик")


def build_docx(
    *,
    right_margin=15,
    font_size=14,
    line_spacing=1.5,
    with_intro=True,
    section_title="1 Обзор предметной области",
    figure_caption="Рисунок 1 — Схема установки",
    figure_reference="на рисунке 1",
    table_caption_above=True,
    citation="[1], [2, 3]",
    source_number="{}. ",
    bold_phrase="",
    sources_title="СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ",
    page_number=True,
    appendix="",
):
    """Собирает в памяти работу, оформленную по ГОСТ; параметры вносят по одному отклонению."""
    document = Document()

    section = document.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.left_margin, section.right_margin = Mm(30), Mm(right_margin)
    section.top_margin, section.bottom_margin = Mm(20), Mm(20)
    section.different_first_page_header_footer = True

    if page_number:
        footer = section.footer.paragraphs[0]
        footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
        page_field = OxmlElement("w:fldSimple")
        page_field.set(qn("w:instr"), "PAGE")
        footer._p.append(page_field)

    normal = document.styles["Normal"]
    normal.font.name = "Times New Roman"
    normal.font.size = Pt(font_size)
    normal.paragraph_format.line_spacing = line_spacing
    normal.paragraph_format.first_line_indent = Cm(1.25)

    def text(value):
        return document.add_paragraph(value)

    def centered(value, new_page=False):
        paragraph = document.add_paragraph(value)
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.paragraph_format.first_line_indent = Cm(0)
        paragraph.paragraph_format.page_break_before = new_page
        return paragraph

    def heading(value, new_page=True):
        paragraph = document.add_paragraph()
        paragraph.add_run(value).bold = True
        paragraph.paragraph_format.page_break_before = new_page
        return paragraph

    def table_title():
        paragraph = document.add_paragraph("Таблица 1 — Результаты измерений")
        paragraph.paragraph_format.first_line_indent = Cm(0)

    centered("Отчёт о научно-исследовательской работе")

    centered("РЕФЕРАТ", new_page=True)
    text("Отчёт 12 с., 1 рис., 1 табл., 3 источн.")
    text("ГОСТ, ОТЧЁТ, ОФОРМЛЕНИЕ, ПРОВЕРКА, ТЕКСТ")
    text("Объект исследования — оформление отчётов о научно-исследовательской работе.")

    centered("СОДЕРЖАНИЕ", new_page=True)
    text("Введение..........3")
    text("Заключение..........9")

    if with_intro:
        centered("ВВЕДЕНИЕ", new_page=True)
        text("Работа посвящена проверке оформления отчётов по требованиям стандарта.")

    heading(section_title)
    text(f"Схема показана {figure_reference}, результаты приведены в таблице 1. Подход описан в работах {citation}.")

    picture = centered("")
    image = io.BytesIO()
    Image.new("RGB", (20, 10), "navy").save(image, format="PNG")
    picture.add_run().add_picture(image, width=Cm(2))
    centered(figure_caption)

    if table_caption_above:
        table_title()
    table = document.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [("Номер", "Значение"), ("1", "12,3")]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    if not table_caption_above:
        table_title()

    heading("1.1 Существующие решения", new_page=False)
    text("Существующие решения проверяют только часть требований стандарта.")

    heading("2 Результаты работы")
    results = text("Получены результаты, которые подтверждают применимость подхода.")
    if bold_phrase:
        results.add_run(f" {bold_phrase}").bold = True

    centered("ЗАКЛЮЧЕНИЕ", new_page=True)
    text("Задачи работы решены полностью.")

    centered(sources_title, new_page=True)
    sources = [
        "Иванов, И. И. Оформление отчётов / И. И. Иванов. — Москва : Наука, 2020. — 120 с.",
        "Петров, П. П. Научная работа студента / П. П. Петров. — Волгоград : ВолГУ, 2021. — 80 с.",
        "Сидоров, С. С. Стандарты в науке / С. С. Сидоров. — Москва : Мир, 2022. — 64 с.",
    ]
    for position, source in enumerate(sources, start=1):
        text(source_number.format(position) + source)

    if appendix:
        text(appendix)
        text("В приложении приведены дополнительные материалы к работе.")

    buffer = io.BytesIO()
    document.save(buffer)
    buffer.seek(0)
    return buffer


class GostCheckRulesTests(SimpleTestCase):
    def check(self, **changes):
        report = check_docx(build_docx(**changes), "work.docx")
        self.assertEqual(report.error, "")
        return {finding.rule_id: finding for finding in report.findings}

    def test_compliant_document_has_no_violations_or_remarks(self):
        findings = self.check()

        problems = {
            rule_id: finding.message
            for rule_id, finding in findings.items()
            if finding.status in ("fail", "warn")
        }
        self.assertEqual(problems, {})
        self.assertEqual(findings["margins"].status, "ok")
        self.assertEqual(findings["citations"].status, "ok")

    def test_each_deviation_triggers_its_own_rule(self):
        cases = [
            ("margins", {"right_margin": 10}),
            ("font_size", {"font_size": 10}),
            ("line_spacing", {"line_spacing": 1.0}),
            ("required_parts", {"with_intro": False}),
            ("section_numbering", {"section_title": "1. Обзор предметной области"}),
            ("section_numbering", {"section_title": "Обзор предметной области"}),
            ("section_format", {"section_title": "1 Обзор предметной области."}),
            ("figure_captions", {"figure_caption": "Рис. 1 — Схема установки"}),
            ("figure_captions", {"figure_caption": "Рисунок 1 Схема установки"}),
            ("figure_captions", {"figure_caption": "Рисунок 1. Схема установки"}),
            ("figure_captions", {"figure_caption": "Рисунок 1 — Схема установки."}),
            ("figure_references", {"figure_reference": "ниже"}),
            ("table_captions", {"table_caption_above": False}),
            ("citations", {"citation": "[9]"}),
            ("sources_list", {"source_number": "{} "}),
            ("sources_list", {"source_number": ""}),
        ]

        for rule_id, changes in cases:
            with self.subTest(rule=rule_id, changes=changes):
                findings = self.check(**changes)
                self.assertEqual(findings[rule_id].status, "fail", findings[rule_id].message)

    def test_deviation_does_not_break_unrelated_rules(self):
        findings = self.check(right_margin=10)

        failed = [rule_id for rule_id, finding in findings.items() if finding.status == "fail"]
        self.assertEqual(failed, ["margins"])

    def test_missing_introduction_does_not_hide_main_section(self):
        findings = self.check(with_intro=False)

        failed = [rule_id for rule_id, finding in findings.items() if finding.status == "fail"]
        self.assertEqual(failed, ["required_parts"])
        for rule_id in ("section_numbering", "figure_captions", "table_captions", "citations"):
            self.assertEqual(findings[rule_id].status, "ok")

    def test_remarks_that_are_not_violations(self):
        cases = [
            ("citations", {"citation": "разных авторов"}),
            ("sources_order", {"citation": "[3], [1], [2]"}),
            ("bold_usage", {"bold_phrase": "Важный вывод."}),
        ]

        for rule_id, changes in cases:
            with self.subTest(rule=rule_id):
                findings = self.check(**changes)
                self.assertEqual(findings[rule_id].status, "warn", findings[rule_id].message)

    def test_caption_dash_may_be_typed_as_hyphen_with_spaces(self):
        # В тексте самого ГОСТ пример набран через дефис с пробелами: «Рисунок 1 - Схема прибора»
        for dash in ("—", "–", "-"):
            with self.subTest(dash=dash):
                findings = self.check(figure_caption=f"Рисунок 1 {dash} Схема установки")
                self.assertEqual(findings["figure_captions"].status, "ok", findings["figure_captions"].message)

    def test_not_a_docx_gives_error_instead_of_exception(self):
        for content in (b"plain text, not a zip archive", b""):
            report = check_docx(io.BytesIO(content), "fake.docx")

            self.assertIn("не удалось прочитать", report.error)
            self.assertEqual(report.findings, [])

    def test_zip_without_word_document_is_rejected(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("readme.txt", "not a document")
        buffer.seek(0)

        self.assertIn("не удалось прочитать", check_docx(buffer, "archive.docx").error)

    def test_text_report_lists_violations(self):
        report = check_docx(build_docx(right_margin=10), "work.docx")
        text = report_to_text(report)

        self.assertIn("Файл: work.docx", text)
        self.assertIn("[Нарушение] Поля страницы", text)
        self.assertIn("правое поле — 10 мм вместо 15 мм", text)


class GostFixTests(SimpleTestCase):
    def fix(self, **changes):
        result = fix_docx(build_docx(**changes), "work.docx")
        self.assertEqual(result.error, "")
        return result, check_docx(io.BytesIO(result.content), "work.docx")

    def texts(self, result):
        return [paragraph.text for paragraph in Document(io.BytesIO(result.content)).paragraphs]

    def test_compliant_document_is_left_untouched(self):
        result, report = self.fix()

        self.assertEqual(result.applied, [])
        self.assertEqual(report.fail_count, 0)

    def test_formatting_violations_are_fixed(self):
        deviations = [
            {"right_margin": 10},
            {"font_size": 10},
            {"line_spacing": 1.0},
            {"page_number": False},
            {"section_title": "1. обзор предметной области."},
            {"figure_caption": "Рис.1. Схема установки."},
            {"table_caption_above": False},
            {"source_number": "{} "},
            {"source_number": ""},
            {"sources_title": "Список литературы"},
            {"appendix": "Приложение А. Листинг программы"},
        ]

        for changes in deviations:
            with self.subTest(changes=changes):
                before = check_docx(build_docx(**changes), "work.docx")
                result, after = self.fix(**changes)

                self.assertGreater(before.fail_count + before.warn_count, 0)
                self.assertTrue(result.applied)
                self.assertEqual(
                    [finding.title for finding in after.findings if finding.status in ("fail", "warn")], []
                )

    def test_text_is_rewritten_only_where_gost_requires(self):
        result, _ = self.fix(
            section_title="1. обзор предметной области.",
            figure_caption="Рис.1. Схема установки.",
            sources_title="Список литературы",
            source_number="{}) ",
            appendix="Приложение А. Листинг программы",
        )
        texts = self.texts(result)

        self.assertIn("1 Обзор предметной области", texts)
        self.assertIn("Рисунок 1 — Схема установки", texts)
        self.assertIn("СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ", texts)
        self.assertTrue(any(text.startswith("1. Иванов, И. И.") for text in texts))
        position = texts.index("ПРИЛОЖЕНИЕ А")
        self.assertEqual(texts[position + 1], "Листинг программы")
        # Основной текст не тронут
        self.assertIn("Задачи работы решены полностью.", texts)

    def test_table_title_is_moved_above_table(self):
        result, _ = self.fix(table_caption_above=False)
        body = Document(io.BytesIO(result.content)).element.body
        tags = [child.tag.split("}")[1] for child in body]
        title = next(
            index for index, child in enumerate(body)
            if "Таблица 1" in "".join(child.itertext())
        )

        self.assertEqual(tags[title + 1], "tbl")

    def test_violations_that_need_author_stay_in_report(self):
        _, report = self.fix(figure_reference="ниже", right_margin=10)
        failed = {finding.rule_id for finding in report.findings if finding.status == "fail"}

        self.assertEqual(failed, {"figure_references"})

    def test_report_tells_what_autofix_will_do(self):
        report = check_docx(build_docx(right_margin=10, figure_reference="ниже"), "work.docx")
        findings = {finding.rule_id: finding for finding in report.findings}

        self.assertIn("поля", findings["margins"].autofix)
        # Ссылку на рисунок программа не допишет, а к выполненному правилу подсказка не нужна
        self.assertEqual(findings["figure_references"].autofix, "")
        self.assertEqual(findings["page_size"].autofix, "")
        self.assertEqual(report.fixable_count, 1)
        self.assertIn("Автоисправление", report_to_text(report))

    def test_not_a_docx_gives_error(self):
        result = fix_docx(io.BytesIO(b"plain text"), "work.docx")

        self.assertIn("не удалось прочитать", result.error)
        self.assertEqual(result.content, b"")


class PageToleranceTests(SimpleTestCase):
    """Шесть параметров по пять значений, включая обе границы допуска программы."""

    def test_check_and_fix_agree_at_page_boundaries(self):
        parameters = [
            ("page_width", 210, "page_size"), ("page_height", 297, "page_size"),
            ("left_margin", 30, "margins"), ("right_margin", 15, "margins"),
            ("top_margin", 20, "margins"), ("bottom_margin", 20, "margins"),
        ]
        sample = build_docx()
        for field, target, rule in parameters:
            for delta in (-1.2, -1, 0, 1, 1.2):
                with self.subTest(field=field, delta=delta):
                    doc = Document(sample)
                    setattr(doc.sections[0], field, Mm(target + delta))
                    original = io.BytesIO()
                    doc.save(original)
                    report = check_docx(original, "sample.docx")
                    self.assertFalse(report.error)
                    errors = [f.rule_id for f in report.findings if f.status == "fail"]
                    outside = abs(delta) > 1
                    self.assertEqual(errors, [rule] if outside else [])
                    self.assertEqual(next(f.status for f in report.findings if f.rule_id == rule),
                                     "fail" if outside else "ok")

                    fixed = fix_docx(original, "sample.docx")
                    self.assertFalse(fixed.error)
                    self.assertEqual(bool(fixed.applied), outside)
                    copy = io.BytesIO(fixed.content)
                    expected = target if outside else target + delta
                    self.assertEqual(getattr(Document(copy).sections[0], field).twips, Mm(expected).twips)
                    checked = check_docx(copy, "copy.docx")
                    self.assertFalse(checked.error)
                    self.assertEqual(checked.fail_count, 0)
                    repeated = fix_docx(copy, "copy.docx")
                    self.assertFalse(repeated.error)
                    self.assertEqual(repeated.applied, [])

    def test_landscape_margins_are_skipped_and_preserved(self):
        doc = Document(build_docx(right_margin=25))
        section = doc.sections[0]
        section.page_width, section.page_height = Mm(297), Mm(210)
        source = io.BytesIO()
        doc.save(source)
        report = check_docx(source, "landscape.docx")
        status = {f.rule_id: f.status for f in report.findings}
        self.assertEqual(status["page_size"], "ok")
        self.assertEqual(status["margins"], "skip")
        self.assertIn("неполная", report.verdict)
        fixed = fix_docx(source, "landscape.docx")
        self.assertFalse(fixed.error)
        self.assertEqual(Document(io.BytesIO(fixed.content)).sections[0].right_margin.twips, Mm(25).twips)

    def test_incomplete_margins_are_not_reported_as_compliant(self):
        doc = Document(build_docx())
        doc.sections[0].right_margin = None
        source = io.BytesIO()
        doc.save(source)
        report = check_docx(source, "incomplete.docx")
        self.assertEqual(next(f.status for f in report.findings if f.rule_id == "margins"), "skip")

    def test_sample_documents_keep_table_data_and_images(self):
        def contents(file):
            doc = Document(file)
            rows = [[cell.text for cell in row.cells] for table in doc.tables for row in table.rows]
            with zipfile.ZipFile(file) as package:
                images = sorted(hashlib.sha256(package.read(name)).digest()
                                for name in package.namelist() if name.startswith("word/media/"))
            return rows, images, len(doc.inline_shapes)

        cases = [
            ({}, set()), ({"right_margin": 20}, {"margins"}), ({"font_size": 10}, {"font_size"}),
            ({"line_spacing": 1.0}, {"line_spacing"}), ({"with_intro": False}, {"required_parts"}),
            ({"section_title": "1. Обзор предметной области", "figure_caption": "Рис. 1 — Схема установки"},
             {"section_numbering", "figure_captions"}),
        ]
        for options, errors in cases:
            with self.subTest(options=options):
                source = build_docx(**options)
                expected = contents(source)
                self.assertTrue(expected[0] and expected[1] and expected[2])
                report = check_docx(source, "sample.docx")
                self.assertFalse(report.error)
                self.assertEqual({f.rule_id for f in report.findings if f.status == "fail"}, errors)
                fixed = fix_docx(source, "sample.docx")
                self.assertFalse(fixed.error)
                copy = io.BytesIO(fixed.content)
                self.assertEqual(contents(copy), expected)
                checked = check_docx(copy, "copy.docx")
                self.assertFalse(checked.error)
                self.assertEqual({f.rule_id for f in checked.findings if f.status == "fail"},
                                 errors & {"required_parts"})
                repeated = fix_docx(copy, "copy.docx")
                self.assertFalse(repeated.error)
                self.assertEqual(repeated.applied, [])


class GostCheckViewTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.media_root = tempfile.mkdtemp()
        cls.media_override = override_settings(MEDIA_ROOT=cls.media_root)
        cls.media_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls.media_override.disable()
        shutil.rmtree(cls.media_root, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.user = User.objects.create_user(username="student", password="pass-12345")
        self.url = reverse("gost_check")

    def upload(self, name="work.docx", **changes):
        return SimpleUploadedFile(name, build_docx(**changes).getvalue())

    def test_anonymous_user_is_sent_to_login(self):
        response = self.client.post(self.url, {"files": [self.upload()]})

        self.assertRedirects(response, f"{reverse('login')}?next={self.url}")

    def test_page_renders_form(self):
        self.client.force_login(self.user)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'accept=".docx"')
        self.assertContains(response, 'data-limit="5"')
        self.assertContains(response, 'data-max-total="24"')
        self.assertContains(response, "Выбрать файлы")
        self.assertEqual(response.context["reports"], [])

    def test_each_uploaded_file_gets_its_own_report(self):
        self.client.force_login(self.user)

        response = self.client.post(self.url, {
            "files": [self.upload("good.docx"), self.upload("bad.docx", right_margin=10)],
        })

        reports = response.context["reports"]
        self.assertEqual([report.filename for report in reports], ["good.docx", "bad.docx"])
        self.assertEqual(reports[0].fail_count, 0)
        self.assertEqual(reports[0].info_count, 1)
        self.assertContains(response, "Справка: 1")
        self.assertIn("справка: 1", report_to_text(reports[0]))
        self.assertEqual(reports[1].fail_count, 1)
        self.assertContains(response, "Правое поле — 10 мм вместо 15 мм")
        self.assertContains(response, "Скачать все отчёты")
        self.assertContains(response, "Исправить и скачать ZIP")
        self.assertContains(response, 'data-fix>', count=1)
        self.assertEqual(len(response.context["report_texts"]), 2)
        self.assertIn("Поля страницы", response.context["report_texts"][1]["text"])

    def test_broken_file_does_not_stop_other_files(self):
        self.client.force_login(self.user)

        response = self.client.post(self.url, {
            "files": [SimpleUploadedFile("broken.docx", b"not a document"), self.upload("good.docx")],
        })

        broken, good = response.context["reports"]
        self.assertIn("не удалось прочитать", broken.error)
        self.assertEqual(good.error, "")
        self.assertTrue(good.findings)

    def test_only_docx_files_are_accepted(self):
        self.client.force_login(self.user)

        response = self.client.post(self.url, {"files": [SimpleUploadedFile("work.pdf", b"%PDF-1.7")]})

        self.assertEqual(response.context["reports"], [])
        self.assertContains(response, "проверяются только файлы .docx")

    def test_too_many_files_are_rejected(self):
        self.client.force_login(self.user)

        response = self.client.post(self.url, {
            "files": [self.upload(f"work-{number}.docx") for number in range(6)],
        })

        self.assertEqual(response.context["reports"], [])
        self.assertContains(response, "не больше 5 файлов")

    @patch("works.forms.MAX_UPLOAD_BYTES", 10)
    def test_size_limit_applies_to_whole_batch(self):
        self.client.force_login(self.user)
        files = [SimpleUploadedFile(f"{i}.docx", b"sample") for i in range(2)]
        response = self.client.post(self.url, {"files": files})
        self.assertContains(response, "Суммарный размер файлов")
        self.assertEqual(response.context["reports"], [])

    @patch("guide.gostcheck.MAX_ARCHIVE_ENTRIES", 1)
    def test_archive_limit_applies_to_check_and_fix(self):
        for action in (check_docx, fix_docx):
            result = action(self.upload(), "sample.docx")
            self.assertIn("слишком большой", result.error)

    def test_checked_work_is_not_stored_anywhere(self):
        self.client.force_login(self.user)

        self.client.post(self.url, {"files": [self.upload()]})

        self.assertEqual(os.listdir(self.media_root), [])
        self.assertEqual(Work.objects.count(), 0)
        self.assertEqual(WorkVersionFile.objects.count(), 0)
        self.assertEqual(GuideFile.objects.count(), 0)

    def test_fix_returns_corrected_docx(self):
        self.client.force_login(self.user)

        response = self.client.post(self.url, {"action": "fix", "files": [self.upload("Отчёт.docx", right_margin=10)]})

        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertIn("docx", response.headers["Content-Disposition"])
        self.assertEqual(response.headers["X-Gost-Fixes"], "1")
        report = check_docx(io.BytesIO(response.content), "fixed.docx")
        self.assertEqual(report.fail_count, 0)

    def test_fix_of_several_files_returns_archive(self):
        self.client.force_login(self.user)

        response = self.client.post(self.url, {
            "action": "fix",
            "files": [
                self.upload("work.docx", right_margin=10),
                self.upload("work.docx", font_size=10),
                SimpleUploadedFile("broken.docx", b"not a document"),
            ],
        })

        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = archive.namelist()
            notes = archive.read("Что исправлено.txt").decode("utf-8")
        self.assertEqual(len([name for name in names if name.endswith(".docx")]), 2)
        self.assertIn("Исправлены поля страницы", notes)
        self.assertIn("broken.docx: не исправлен", notes)

    def test_fix_of_unreadable_file_shows_error(self):
        self.client.force_login(self.user)

        response = self.client.post(self.url, {
            "action": "fix",
            "files": [SimpleUploadedFile("broken.docx", b"not a document")],
        })

        self.assertNotIn("Content-Disposition", response.headers)
        self.assertContains(response, "не удалось прочитать")

    def test_fixed_work_is_not_stored_anywhere(self):
        self.client.force_login(self.user)

        self.client.post(self.url, {"action": "fix", "files": [self.upload(right_margin=10)]})

        self.assertEqual(os.listdir(self.media_root), [])
        self.assertEqual(Work.objects.count(), 0)
        self.assertEqual(GuideFile.objects.count(), 0)

    def test_report_page_offers_autofix(self):
        self.client.force_login(self.user)

        response = self.client.post(self.url, {"files": [self.upload(right_margin=10, with_intro=False)]})

        self.assertContains(response, "Исправить и скачать")
        self.assertContains(response, "Правое поле — 10 мм вместо 15 мм")
        self.assertContains(response, "Можно исправить автоматически")
        self.assertContains(response, "Проверьте вручную")
        report = response.context["reports"][0]
        self.assertEqual([item.rule_id for item in report.issues], ["margins", "required_parts"])
        other = [item for group in report.other_groups for item in group["findings"]]
        self.assertTrue(all(item.status in ("ok", "info") for item in other))
        self.assertCountEqual([*report.issues, *other], report.findings)
        html = response.content.decode()
        self.assertLess(html.index("Обязательные структурные элементы"), html.index("Остальные результаты"))
