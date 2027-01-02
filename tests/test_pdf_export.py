"""Export PDF de la fiche."""
import re

from tests.support import DistillatTestCase

from pypdf import PdfReader
from reportlab.pdfbase.pdfmetrics import stringWidth

from app.book_report import BookReport, Character
from app.pdf_export import CONTENT_WIDTH, FONT_ITALIC, TEXT_WIDTH, _character_flowables, _shorten_to_width, export_book_report_to_pdf


def _report(description):
    characters = [Character("Avant", "court"), Character("NomX", description), Character("Apres", "court")]
    return BookReport("T", "A", "Resume ici", "Detail", characters, "Analyse")


class PdfExportTests(DistillatTestCase):
    def test_long_descriptions_lose_no_text(self):
        # Pas de 100 autour d'une page pleine : les blocages de mise en page
        # ne se produisent qu'à certaines longueurs précises.
        path = str(self.work_dir / "fiche.pdf")
        for length in (50, 2000, *range(3500, 5200, 100), 20000):
            with self.subTest(length):
                words = [f"mot{i}" for i in range(length // 7)]
                export_book_report_to_pdf(_report(" ".join(words)), path)
                text = " ".join(page.extract_text() for page in PdfReader(path).pages)
                self.assertEqual(set(re.findall(r"mot\d+", text)), set(words))
                self.assertIn("NomX", text)

    def test_long_title_is_shortened_in_the_footer(self):
        self.assertEqual(_shorten_to_width("Titre", FONT_ITALIC, 8.5, 100), "Titre")
        short = _shorten_to_width("Titre " * 60, FONT_ITALIC, 8.5, CONTENT_WIDTH - 30)
        self.assertTrue(short.endswith("Titre...") or short.endswith("..."))
        self.assertLessEqual(stringWidth(short, FONT_ITALIC, 8.5), CONTENT_WIDTH - 30)
        path = str(self.work_dir / "fiche.pdf")
        report = _report("x")
        report.book_title = "Titre " * 60
        export_book_report_to_pdf(report, path)
        first, second = [page.extract_text() for page in PdfReader(path).pages][:2]
        self.assertNotIn("...", first)
        self.assertIn("...", second)

    def test_descriptions_stay_inside_the_text_width(self):
        tables = [f for f in _character_flowables(_report("mot " * 3000)) if hasattr(f, "_argW")]
        self.assertTrue(tables)
        for table in tables:
            self.assertLessEqual(sum(table._argW), TEXT_WIDTH)
