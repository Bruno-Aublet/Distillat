"""Fiches : enregistrement et conservation exacte du texte."""
import os

from tests.support import PROJECT_DIR, DistillatTestCase

from PyQt5.QtWidgets import QTextEdit

from app import main_window
from app.book_report import BookReport


def _raise(error):
    def action(*_args):
        raise error

    return action


class SaveTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.work_dir / "fiche.dstl"

    def save(self, text, path=None):
        BookReport("T", "A", text, "D", [], "An").save(path or self.path)

    def test_save_and_replace(self):
        for text in ("été", "deuxième version"):
            self.save(text)
            self.assertEqual(BookReport.load(self.path).summary_text, text)

    def test_interrupted_save_keeps_the_previous_version(self):
        self.save("avant")
        before = self.path.read_bytes()
        for name, error in (("replace", PermissionError("x")), ("fsync", OSError(28, "disque plein"))):
            with self.subTest(name):
                original = getattr(os, name)
                setattr(os, name, _raise(error))
                try:
                    with self.assertRaises(OSError):
                        self.save("après")
                finally:
                    setattr(os, name, original)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(list(self.work_dir.iterdir()), [self.path])

    def test_path_close_to_windows_limit(self):
        stem = "a" * (259 - len(str(self.work_dir)) - len("\\.dstl"))
        path = self.work_dir / f"{stem}.dstl"
        self.save("x", path)
        self.assertTrue(path.exists())


class TextRoundTripTests(DistillatTestCase):
    def show(self, text):
        view = QTextEdit()
        main_window._set_display_text(view, text)
        return view

    def test_text_is_unchanged(self):
        for text in (
            "- Bonjour, dit-il.\nSuite",
            "## T\nIl dit *non* et a_b_c\n1984. Une année",
            "# T\nUn <b>mot</b> & co",
            "***\nFin",
            "> cite",
            "## A\n***\nP1\n## B\nP2",
            "Quoi\u00a0! dit-il\n### S",
            "![x](file:///c:/a.png) [l](u) \\* `c`",
            "#### X\n**gras**",
            "",
        ):
            with self.subTest(text):
                shown = self.show(text).toPlainText()
                self.assertEqual(main_window._from_display_plain_text(shown, text), text)

    def test_sample_reports_are_unchanged(self):
        paths = list((PROJECT_DIR / "Fiches").glob("*.dstl"))
        self.assertTrue(paths)
        for path in paths:
            report = BookReport.load(path)
            for text in (report.summary_text, report.detailed_summary_text, report.analysis_text):
                with self.subTest(path.name):
                    expected = "\n".join(line.strip() for line in text.splitlines() if line.strip())
                    shown = self.show(text).toPlainText()
                    self.assertEqual(main_window._from_display_plain_text(shown, text), expected)

    def test_editing_one_paragraph_keeps_the_rest(self):
        text = "## A\nP1 - x\n## B\nP2"
        shown = self.show(text).toPlainText().replace("P2", "P2 modifié")
        self.assertEqual(main_window._from_display_plain_text(shown, text), "## A\nP1 - x\n## B\nP2 modifié")

    def test_undo_cannot_empty_the_field(self):
        view = self.show("texte")
        self.assertFalse(view.document().isUndoAvailable())
        self.assertTrue(view.isUndoRedoEnabled())
