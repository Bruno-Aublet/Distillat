"""Lecture des livres PDF et EPUB."""
from types import SimpleNamespace

from tests.support import DistillatTestCase

import pikepdf
from reportlab.pdfgen import canvas

from app.epub_parser import _first_image_in_document
from app.pdf_parser import parse_pdf


class PdfBookTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.path = str(self.work_dir / "livre.pdf")
        document = canvas.Canvas(self.path)
        for number in range(1, 46):
            if not 2 <= number <= 6:  # pages sans texte
                document.drawString(100, 700, f"Page {number} texte")
            document.showPage()
        document.save()

    def encrypt(self, user_password):
        path = str(self.work_dir / "protege.pdf")
        with pikepdf.open(self.path) as document:
            document.save(path, encryption=pikepdf.Encryption(owner="o", user=user_password))
        return path

    def test_titles_use_real_page_numbers(self):
        self.assertEqual([c.title for c in parse_pdf(self.path).chapters], ["Pages 1-25", "Pages 26-45"])

    def test_password_protected_pdf_gives_a_clear_message(self):
        with self.assertRaisesRegex(ValueError, "mot de passe"):
            parse_pdf(self.encrypt("u"))

    def test_pdf_with_only_an_owner_password_is_readable(self):
        self.assertEqual(len(parse_pdf(self.encrypt("")).chapters), 2)


class EpubCoverTests(DistillatTestCase):
    def test_svg_cover_is_found(self):
        image = SimpleNamespace(get_content=lambda: b"IMG")
        book = SimpleNamespace(get_item_with_href=lambda href: image if href == "i/c.jpg" else None)
        for attribute in ("xlink:href", "href"):
            with self.subTest(attribute):
                html = f'<svg><image {attribute}="../i/c.jpg"/></svg>'
                document = SimpleNamespace(get_content=lambda: html, get_name=lambda: "t/cover.xhtml")
                self.assertEqual(_first_image_in_document(book, document), b"IMG")
