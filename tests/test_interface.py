"""Fenêtre principale et traductions."""
import json

from tests.support import BOOK_HASH, PROJECT_DIR, DistillatTestCase

from app import generation_resume, i18n, main_window
from app.book_report import BookReport


class MainWindowTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.messages = self.record_messages()
        self.patch(main_window.SummarizeWorker, "start", lambda worker: None)
        self.window = self.open_main_window()

    def test_pending_resumes_button_is_disabled_during_generation(self):
        state = generation_resume.ResumeState("l.epub", BOOK_HASH, [("a", "b")], 1, 3)
        generation_resume.save_resume_state(self.settings_dir, state)
        button = self.window.pending_resumes_button
        self.window._refresh_pending_resumes_button()
        self.assertTrue(button.isEnabled())
        self.window.drop_zone.set_busy(True)
        self.window._refresh_pending_resumes_button()
        self.assertFalse(button.isEnabled())
        self.window._on_failed("x", None)
        self.assertTrue(button.isEnabled())

    def test_language_selector_is_disabled_during_generation(self):
        self.window.selected_book_path = "l.epub"
        self.patch(self.window, "_ensure_api_key", lambda **kwargs: "cle")
        self.window._on_summarize_clicked()
        self.assertFalse(self.window.language_selector.isEnabled())
        self.window._on_failed("x", None)
        self.assertTrue(self.window.language_selector.isEnabled())

    def test_displayed_report_keeps_its_text(self):
        text = "- Dialogue\n## Titre\n*non*"
        self.window._on_finished_ok(BookReport("T", "A", text, text, [], text))
        self.window._sync_edits_to_last_result()
        report = self.window.last_result
        self.assertEqual([report.summary_text, report.detailed_summary_text, report.analysis_text], [text] * 3)

    def test_missing_detailed_summary_is_only_a_placeholder(self):
        view = self.window.detailed_summary_view
        default = view.placeholderText()
        self.window._on_finished_ok(BookReport("T", "A", "s", "", [], "a"))
        self.assertTrue(view.placeholderText().startswith("Aucun"))
        self.window._sync_edits_to_last_result()
        self.assertEqual(self.window.last_result.detailed_summary_text, "")
        i18n.set_language("en")
        self.window.retranslate_ui()
        self.assertTrue(view.placeholderText().startswith("No detailed"))
        i18n.set_language("fr")
        self.window.retranslate_ui()
        self.window._report_dirty = False
        self.window._on_close_report_clicked()
        self.assertEqual(view.placeholderText(), default)

    def test_omitted_chapters_warning_is_limited_to_15_titles(self):
        chapters = [f"ch{i}" for i in range(20)]
        self.window._on_finished_ok(BookReport("T", "A", "s", "d", [], "a", missing_chapters=chapters))
        ((kind, text),) = self.messages
        self.assertEqual(kind, "warning")
        self.assertIn("ch14", text)
        self.assertNotIn("ch15", text)


class TranslationTests(DistillatTestCase):
    def keys(self, language):
        def walk(node, prefix=""):
            for key, value in node.items():
                if isinstance(value, dict):
                    yield from walk(value, f"{prefix}{key}.")
                else:
                    yield prefix + key

        path = PROJECT_DIR / "locales" / f"{language}.json"
        return set(walk(json.loads(path.read_text(encoding="utf-8"))))

    def test_both_languages_have_the_same_texts(self):
        self.assertEqual(self.keys("fr"), self.keys("en"))
