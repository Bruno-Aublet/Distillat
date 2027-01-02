"""Fenêtre principale et traductions."""
import json

from tests.support import APP, BOOK_HASH, PROJECT_DIR, REPORT_REPLY, DistillatTestCase, FakeGemini, add_profile

from PyQt5.QtCore import QBuffer, QEvent, QPoint, Qt
from PyQt5.QtGui import QHelpEvent, QPixmap
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QPushButton, QToolTip

from app import gemini_client, generation_resume, i18n, instance_lock, main_window, prompts_store, worker
from app.book_report import BookReport, Character
from app.epub_parser import BookContent, Chapter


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

    def hover(self, button):
        """Texte affiché au survol de ce bouton."""
        shown = []
        self.patch(QToolTip, "showText", lambda position, text, widget=None: shown.append(text))
        APP.sendEvent(button, QHelpEvent(QEvent.ToolTip, QPoint(1, 1), QPoint(1, 1)))
        return shown[0] if shown else None

    def test_disabled_buttons_explain_why(self):
        window = self.window
        for button, text in (
            (window.summarize_button, "Choisissez d'abord un livre EPUB ou PDF"),
            (window.pending_resumes_button, "Aucune génération à reprendre"),
            (window.save_report_button, "Aucune fiche à sauvegarder"),
            (window.close_report_button, "Aucune fiche à fermer"),
            (window.save_button, "Aucune fiche à exporter"),
            (window.load_report_button, None),
            (window.prompts_button, None),
        ):
            with self.subTest(button.text()):
                self.assertEqual(self.hover(button), text)
        state = generation_resume.ResumeState("l.epub", BOOK_HASH, [("a", "b")], 1, 3)
        generation_resume.save_resume_state(self.settings_dir, state)
        self.assertEqual(
            self.hover(window.pending_resumes_button), "Déjà en cours dans une autre fenêtre de Distillat"
        )
        window.selected_book_path = "l.epub"
        self.patch(window, "_ensure_api_key", lambda **kwargs: "cle")
        window._on_summarize_clicked()
        # Tout bouton grisé pendant une génération doit l'expliquer.
        disabled = [button for button in window.findChildren(QPushButton) if not button.isEnabled()]
        self.assertEqual(len(disabled), 8)
        i18n.set_language("en")
        for button in disabled:
            with self.subTest(button.text()):
                self.assertEqual(self.hover(button), "Unavailable while a report is being generated")

    def test_language_selector_is_disabled_during_generation(self):
        self.window.selected_book_path = "l.epub"
        self.patch(self.window, "_ensure_api_key", lambda **kwargs: "cle")
        self.window._on_summarize_clicked()
        self.assertFalse(self.window.language_selector.isEnabled())
        self.window._on_failed("x", None)
        self.assertTrue(self.window.language_selector.isEnabled())

    def test_book_in_progress_is_displayed_during_generation(self):
        window = self.window
        window.selected_book_path = "l.epub"
        self.patch(window, "_ensure_api_key", lambda **kwargs: "cle")
        endings = (
            (lambda: window._on_failed("x", None), ("T", "A"), True),
            (lambda: window._on_finished_ok(BookReport("T2", "A2", "s", "d", [], "a")), ("T2", "A2"), False),
        )
        for finish, expected, read_only in endings:
            with self.subTest(expected):
                window._report_dirty = False
                window._on_summarize_clicked()
                window.worker.book_loaded.emit(BookContent("T", "A", "abc", []))
                self.assertEqual((window.book_title_input.text(), window.book_author_input.text()), ("T", "A"))
                self.assertTrue(window.book_title_input.isReadOnly())
                self.assertFalse(window.remove_file_button.isEnabled())
                self.assertIsNotNone(window.cover_label.pixmap())
                finish()
                self.assertEqual((window.book_title_input.text(), window.book_author_input.text()), expected)
                self.assertEqual(window.book_title_input.isReadOnly(), read_only)
                self.assertTrue(window.remove_file_button.isEnabled())
                if not read_only:
                    self.assertEqual(window.cover_label.text(), "Pas de couverture")

    def test_cover_stays_displayed_after_a_failure(self):
        window = self.window
        stamps = []
        self.patch(main_window, "draw_diagonal_stamp", lambda pixmap, text, color: stamps.append(text))
        self.patch(window, "_ensure_api_key", lambda **kwargs: "cle")
        image = QPixmap(40, 60)
        image.fill(Qt.red)
        buffer = QBuffer()
        image.save(buffer, "PNG")
        window._on_file_selected("l.epub")
        window._on_summarize_clicked()
        window.worker.book_loaded.emit(BookContent("T", "A", "abc", [], bytes(buffer.data())))
        window._on_failed("x", None)
        self.assertIsNotNone(window.cover_label.pixmap())
        i18n.set_language("en")
        window.retranslate_ui()
        self.assertIsNotNone(window.cover_label.pixmap())
        self.assertEqual(stamps, ["EN COURS", "ÉCHEC", "FAILED"])
        window._on_file_selected("autre.epub")
        window.retranslate_ui()
        self.assertIsNone(window.cover_label.pixmap())
        self.assertEqual(window.book_title_input.text(), "")

    def test_cover_never_overlaps_the_title(self):
        window, cover = self.window, self.window.cover_label
        image = QPixmap(400, 600)
        image.fill(Qt.red)
        buffer = QBuffer()
        image.save(buffer, "PNG")
        window._display_book_in_progress(BookContent("T", "A", "abc", [], bytes(buffer.data())))
        window.steps_bar.set_progress(1, 4)
        window.show()
        for height in (1200, 950, 900, 850, 1200):
            with self.subTest(height):
                window.resize(820, height)
                for _ in range(5):
                    APP.processEvents()
                self.assertLessEqual(cover.geometry().bottom(), window.book_title_input.geometry().top())
                self.assertLessEqual(
                    window.book_title_input.geometry().bottom(), window.book_author_input.geometry().top()
                )
                self.assertLessEqual(cover.pixmap().height(), cover.height())
                self.assertAlmostEqual(cover.pixmap().width() / cover.pixmap().height(), 2 / 3, delta=0.02)
        self.assertEqual((cover.width(), cover.height()), (220, 320))

    def test_steps_bar_follows_the_generation(self):
        window, bar = self.window, self.window.steps_bar
        self.patch(window, "_ensure_api_key", lambda **kwargs: "cle")
        window.selected_book_path = "l.epub"
        window._on_summarize_clicked()
        window.worker.progress.emit(0, 0, "lecture")
        self.assertTrue(bar.isHidden())
        window.worker.progress.emit(0, 1, "une seule requête")
        self.assertFalse(bar.isHidden())
        self.assertEqual((bar.segment_states(), bar.captions()), (["active"], None))
        window.worker.progress.emit(1, 3, "lot 2")
        self.assertEqual(bar.segment_states(), ["done", "active", "pending"])
        self.assertEqual(bar.captions(), ("Lots de chapitres : 1/2 faits", "Rédaction finale : à venir"))
        window.worker.progress.emit(2, 3, "fusion")
        self.assertEqual(bar.captions(), ("Lots de chapitres : 2/2 faits", "Rédaction finale : en cours"))
        self.assertFalse(bar.grab().isNull())
        window._on_failed("x", None)
        self.assertFalse(bar.isHidden())
        self.assertFalse(bar._animation_timer.isActive())
        self.assertEqual(bar.segment_states(), ["done", "done", "failed"])
        window._on_file_selected("l.epub")
        self.assertTrue(bar.isHidden())

    def test_steps_bar_shows_the_batches_already_done_when_resuming(self):
        window, bar = self.window, self.window.steps_bar
        self.patch(window, "_ensure_api_key", lambda **kwargs: "cle")
        state = generation_resume.ResumeState("l.epub", BOOK_HASH, [("a", "b")], 1, 3)
        generation_resume.save_resume_state(self.settings_dir, state)
        window.selected_book_path = "l.epub"
        window._on_summarize_clicked()
        window.worker.progress.emit(0, 0, "lecture")
        self.assertEqual(bar.segment_states(), ["done", "active", "pending", "pending"])
        window._on_failed("x", "book_locked")
        self.assertTrue(bar.isHidden())
        window._on_summarize_clicked()
        window._on_finished_ok(BookReport("T", "A", "s", "d", [], "a"))
        self.assertTrue(bar.isHidden())

    def test_book_waits_after_a_first_request_failure(self):
        window = self.window
        self.patch(window, "_ensure_api_key", lambda **kwargs: "cle")
        window._on_file_selected("l.epub")
        window._on_summarize_clicked()
        state = generation_resume.ResumeState("l.epub", BOOK_HASH, [], 0, 0, book_title="T", language="fr")
        generation_resume.save_resume_state(self.settings_dir, state)
        window.worker.progress.emit(0, 1, "x")
        window._on_failed("x", None)
        self.assertIn("Le livre reste en attente", self.messages[-1][1])
        self.assertEqual(window.steps_bar.segment_states(), ["failed"])
        self.assertTrue(window.pending_resumes_button.isEnabled())
        window._on_summarize_clicked()
        self.assertEqual(window.worker.resume_state, state)
        self.assertTrue(window.steps_bar.isHidden())  # nombre de requêtes pas encore connu

    def test_failure_message_counts_the_finished_batches(self):
        for done, expected in ((1, "1 lot de chapitres sur 4 est"), (2, "2 lots de chapitres sur 4 sont")):
            with self.subTest(done):
                state = generation_resume.ResumeState("l.epub", BOOK_HASH, [("a", "b")] * done, done, 4)
                generation_resume.save_resume_state(self.settings_dir, state)
                self.window.selected_book_path = "l.epub"
                self.window._on_failed("x", None)
                self.assertIn(expected, self.messages[-1][1])

    def test_modified_prompt_asks_before_resuming(self):
        window = self.window
        window.active_profile = add_profile("p1")
        self.patch(window, "_ensure_api_key", lambda **kwargs: "cle")
        window.selected_book_path = "l.epub"
        default = gemini_client.default_prompt_templates("fr")

        def launch(answer, signature=None):
            """Questions posées, et lots repris (None si rien n'a démarré)."""
            if signature is not None:
                state = generation_resume.ResumeState(
                    "l.epub", BOOK_HASH, [("a", "b")] * 2, 2, 4, language="fr", batch_prompt=signature
                )
                generation_resume.save_resume_state(self.settings_dir, state)
            window.worker = None
            questions = self.answer_question(answer)
            window._on_summarize_clicked()
            if window.worker is None:
                return questions, None
            state = window.worker.resume_state
            window._on_failed("x", None)
            return questions, state.batches_done if state else 0

        original = gemini_client.batch_prompt_signature(False, "p1", "fr")
        # Seul le prompt final a changé : il n'a pas encore servi.
        prompts_store.save_custom_prompts("fr", {"consolidation": default["consolidation"] + "x"}, "p1")
        self.assertEqual(launch("Annuler", original), ([], 2))
        prompts_store.save_custom_prompts("fr", {"chapter_summary": default["chapter_summary"] + "x"}, "p1")
        for signature in ("", "autre profil:default", gemini_client.batch_prompt_signature(False, "p1", "fr")):
            with self.subTest(signature):
                self.assertEqual(launch("Annuler", signature), ([], 2))
        questions, resumed = launch("Annuler", original)
        self.assertIsNone(resumed)
        self.assertIn("2 requêtes sur 5", questions[0])
        self.assertIn("toute la fiche sera faite", questions[0])
        self.assertEqual(self.saved_state().batch_prompt, original)
        self.assertTrue(window.summarize_button.isEnabled())
        questions, resumed = launch("Continuer")
        self.assertEqual((len(questions), resumed), (1, 2))
        self.assertEqual(launch("Annuler"), ([], 2))  # déjà répondu
        questions, resumed = launch("Tout recommencer", original)
        self.assertEqual((len(questions), resumed), (1, 0))
        self.assertIsNone(self.saved_state())

    def test_pending_resume_is_displayed_when_selected(self):
        window = self.window
        stamps = []
        self.patch(main_window, "draw_diagonal_stamp", lambda pixmap, text, color: stamps.append(text))
        self.patch(window, "_ensure_api_key", lambda **kwargs: "cle")
        state = generation_resume.ResumeState(
            "l.epub", BOOK_HASH, [("a", "b")], 1, 3, book_title="T", author="A", cover_image=b"x"
        )
        generation_resume.save_resume_state(self.settings_dir, state)
        self.assertEqual(self.saved_state(), state)
        window._on_file_selected("l.epub")
        self.assertEqual((window.book_title_input.text(), window.book_author_input.text()), ("T", "A"))
        window._on_summarize_clicked()
        window._on_failed("x", None)
        i18n.set_language("en")
        window.retranslate_ui()
        self.assertEqual(stamps, ["À REPRENDRE", "EN COURS", "À REPRENDRE", "TO RESUME"])
        window._on_file_selected("autre.epub")
        self.assertEqual(window.book_title_input.text(), "")
        self.assertEqual(len(stamps), 4)

    def test_resume_state_survives_a_damaged_or_missing_cover(self):
        state = generation_resume.ResumeState("l.epub", BOOK_HASH, [("a", "b")], 1, 3)
        generation_resume.save_resume_state(self.settings_dir, state)
        (path,) = self.settings_dir.glob(".generation_resume_*")
        data = json.loads(path.read_text(encoding="utf-8"))
        data["cover_image_base64"] = "a"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.saved_state(), state)
        for key in ("cover_image_base64", "book_title", "author"):
            del data[key]
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.saved_state(), state)
        self.window._on_file_selected("l.epub")
        self.assertEqual(self.window.cover_label.text(), "Pas de couverture")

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

    def test_only_the_cover_tab_is_available_without_a_report(self):
        window, tabs = self.window, self.window.result_tabs
        self.patch(window, "_ensure_api_key", lambda **kwargs: "cle")
        report = BookReport("T", "A", "s", "d", [], "")  # une section vide reste modifiable
        path = self.work_dir / "fiche.dstl"
        report.save(path)

        def enabled_tabs():
            return [index for index in range(tabs.count()) if tabs.isTabEnabled(index)]

        self.assertEqual(enabled_tabs(), [0])
        emptying_actions = (
            ("choix d'un livre", lambda: window._on_file_selected("l.epub")),
            ("lancement", window._on_summarize_clicked),
            ("échec", lambda: window._on_failed("x", None)),
            ("retrait du livre", window._on_remove_file_clicked),
            ("fermeture de la fiche", window._on_close_report_clicked),
        )
        for name, action in emptying_actions:
            with self.subTest(name):
                window._load_report_from_path(str(path))
                self.assertEqual(enabled_tabs(), [0, 1, 2, 3, 4])
                tabs.setCurrentIndex(3)
                action()
                self.assertEqual(tabs.currentIndex(), 0)
                self.assertEqual(enabled_tabs(), [0])
        window._on_finished_ok(report)
        self.assertEqual(enabled_tabs(), [0, 1, 2, 3, 4])

    def test_opening_a_report_always_shows_the_cover(self):
        path = self.work_dir / "fiche.dstl"
        BookReport("T", "A", "s", "d", [], "a").save(path)
        self.window._load_report_from_path(str(path))
        self.window.result_tabs.setCurrentIndex(2)
        self.window._load_report_from_path(str(path))
        self.assertEqual(self.window.result_tabs.currentIndex(), 0)

    def test_omitted_chapters_warning_is_limited_to_15_titles(self):
        chapters = [f"ch{i}" for i in range(20)]
        self.window._on_finished_ok(BookReport("T", "A", "s", "d", [], "a", missing_chapters=chapters))
        ((kind, text),) = self.messages
        self.assertEqual(kind, "warning")
        self.assertIn("ch14", text)
        self.assertNotIn("ch15", text)


class DraftTests(DistillatTestCase):
    """Brouillon d'une fiche terminée, tant qu'elle n'est pas sauvegardée."""

    def setUp(self):
        super().setUp()
        self.messages = self.record_messages()
        self.patch(main_window.SummarizeWorker, "start", lambda worker: None)
        self.patch(main_window.MainWindow, "_show_file_saved_message", lambda *args: None)
        self.window = self.open_main_window()
        self.patch(self.window, "_ensure_api_key", lambda **kwargs: "cle")
        self.locks = lambda: list(self.settings_dir.glob(".book_lock_*"))

    def finish_generation(self):
        """Fiche terminée et affichée, comme après une vraie génération."""
        report = BookReport("T", "A", "s", "d", [Character("n", "x")], "a")
        state = generation_resume.ResumeState("l.epub", BOOK_HASH, [], 1, 1, report_json=report.to_json())
        generation_resume.save_resume_state(self.settings_dir, state)
        instance_lock.acquire_book_lock(BOOK_HASH)
        self.window.selected_book_path = "l.epub"
        self.window._on_summarize_clicked()
        self.window.worker.draft_book_hash = BOOK_HASH
        self.window._on_finished_ok(report)

    def test_draft_is_kept_until_the_report_is_saved_or_abandoned(self):
        target = self.work_dir / "fiche.dstl"
        self.patch(main_window.QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(target), ""))
        window = self.window
        self.patch(window, "_confirm_discard_unsaved_report", lambda: True)
        endings = {
            "sauvegarde": window._on_save_report_clicked,
            "fermeture de la fiche": window._on_close_report_clicked,
            "retrait du livre": window._on_remove_file_clicked,
            "autre livre": lambda: window._on_file_selected("autre.epub"),
            "nouvelle génération": window._on_summarize_clicked,
            "autre fiche": lambda: window._load_report_from_path(str(target)),
            "fermeture de la fenêtre": window.close,
        }
        for name, action in endings.items():
            with self.subTest(name):
                self.finish_generation()
                self.assertIsNotNone(self.saved_state())
                self.assertTrue(self.locks())
                # Jamais proposé à la récupération dans la fenêtre qui l'affiche.
                self.assertFalse(window.pending_resumes_button.isEnabled())
                action()
                self.assertIsNone(self.saved_state())
                self.assertEqual(self.locks(), [])
                window.drop_zone.set_busy(False)

    def test_real_generation_leaves_nothing_once_saved(self):
        target = self.work_dir / "fiche.dstl"
        self.patch(main_window.QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(target), ""))
        book = BookContent("T", "A", "abc", [Chapter("c", "x")])
        self.patch(worker, "parse_book", lambda path, language=None: book)
        self.patch(gemini_client, "configure", lambda key: None)
        self.patch(gemini_client, "count_tokens", lambda *args, **kwargs: 10)
        self.patch(gemini_client, "_client", FakeGemini([REPORT_REPLY]))
        self.patch(main_window.SummarizeWorker, "start", main_window.SummarizeWorker.run)
        self.window.selected_book_path = "l.epub"
        self.window._on_summarize_clicked()
        self.assertEqual(self.window.last_result.analysis_text, "c")
        self.assertTrue(self.saved_state().report_json)
        self.assertEqual(len(self.locks()), 1)
        self.window._on_save_report_clicked()
        self.assertTrue(target.exists())
        self.assertIsNone(self.saved_state())
        self.assertEqual(self.locks(), [])

    def test_refusing_to_abandon_keeps_the_draft(self):
        self.finish_generation()
        self.patch(self.window, "_confirm_discard_unsaved_report", lambda: False)
        self.window._on_close_report_clicked()
        self.window.close()
        self.assertIsNotNone(self.saved_state())

    def test_report_is_recovered_after_a_crash(self):
        self.finish_generation()
        # Fenêtre disparue sans rien effacer ; le livre source n'existe pas.
        self.window._draft_book_hash = None
        instance_lock.release_book_lock(BOOK_HASH)
        window = self.open_main_window()
        labels = []

        def choose(dialog):
            labels.append(dialog.list_widget.item(0).text())
            dialog.resume_button.click()
            return dialog.result()

        self.patch(main_window.PendingResumesDialog, "exec_", choose)
        window._offer_pending_resumes()
        self.assertEqual(labels, ["l.epub - fiche terminée mais pas sauvegardée : à récupérer (sans nouvelle requête)"])
        self.assertEqual((window.last_result.book_title, window.last_result.analysis_text), ("T", "a"))
        self.assertTrue(window._report_dirty and window.save_report_button.isEnabled())
        self.assertTrue(window.result_tabs.isTabEnabled(4))
        self.assertIsNotNone(self.saved_state())

    def test_damaged_draft_is_reported(self):
        state = generation_resume.ResumeState("l.epub", BOOK_HASH, [], 1, 1, report_json="[]")
        generation_resume.save_resume_state(self.settings_dir, state)
        self.window._on_file_selected("l.epub")
        self.assertEqual([kind for kind, _ in self.messages], ["critical"])
        self.assertIsNone(self.window.last_result)
        self.assertEqual(self.locks(), [])


class ShortcutTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.messages = self.record_messages()
        self.window = self.open_main_window()
        self.window.show()
        self.window.activateWindow()
        APP.processEvents()

    def press(self, key, modifier=Qt.ControlModifier, widget=None):
        QTest.keyClick(widget or self.window, key, modifier)
        APP.processEvents()

    def display_report(self):
        characters = [Character(f"Nom {i}", "Une longue description. " * 40) for i in range(12)]
        characters.append(Character("Zoe", "Amie de ZOE."))
        self.report = BookReport("T", "A", "Le chat.\nUn CHAT noir, un chaton.", "## Partie\nrien", characters, "a")
        self.window.last_result = self.report
        self.window._display_book_report(self.report)
        APP.processEvents()

    def test_save_and_open(self):
        calls = []
        self.patch(
            main_window.QFileDialog, "getSaveFileName", lambda *args, **kwargs: (calls.append("save"), ("", ""))[1]
        )
        self.patch(main_window.QFileDialog, "getOpenFileName", lambda *args: (calls.append("open"), ("", ""))[1])
        self.press(Qt.Key_S)
        self.assertEqual(calls, [])  # aucune fiche à sauvegarder
        self.press(Qt.Key_O)
        self.assertEqual(calls, ["open"])
        self.window.drop_zone.set_busy(True)
        self.press(Qt.Key_O)
        self.assertEqual(calls, ["open"])
        self.display_report()
        self.window.save_report_button.setEnabled(True)
        self.window.result_tabs.setCurrentIndex(1)
        self.window.summary_view.setFocus()
        self.press(Qt.Key_S, widget=self.window.summary_view)
        self.assertEqual(calls, ["open", "save"])

    def test_search_in_the_displayed_tab(self):
        window, bar = self.window, self.window.find_bar
        self.press(Qt.Key_F)
        self.assertTrue(bar.isHidden())  # onglet Couverture
        self.display_report()
        window.result_tabs.setCurrentIndex(1)
        self.press(Qt.Key_F)
        self.assertFalse(bar.isHidden())
        QTest.keyClicks(bar.input, "chat")
        self.assertEqual(bar.count_label.text(), "1/3")
        self.assertEqual(len(window.summary_view.extraSelections()), 3)
        self.press(Qt.Key_Return, Qt.NoModifier, bar.input)
        self.assertEqual(bar.count_label.text(), "2/3")
        self.press(Qt.Key_Return, Qt.ShiftModifier, bar.input)
        self.press(Qt.Key_Return, Qt.ShiftModifier, bar.input)
        self.assertEqual(bar.count_label.text(), "3/3")
        self.assertFalse(window._report_dirty)
        window.result_tabs.setCurrentIndex(2)
        self.assertEqual(bar.count_label.text(), "Aucun résultat")
        self.assertEqual(window.summary_view.extraSelections(), [])
        window.result_tabs.setCurrentIndex(1)
        window.summary_view.textCursor().insertText("chat ")
        self.assertEqual(bar.count_label.text(), "1/4")
        self.press(Qt.Key_Escape, Qt.NoModifier, bar.input)
        self.assertTrue(bar.isHidden())
        self.assertEqual(window.summary_view.extraSelections(), [])
        self.assertEqual(window.summary_view.textCursor().selectedText().lower(), "chat")

    def test_search_scrolls_to_the_character(self):
        window, bar = self.window, self.window.find_bar
        self.display_report()
        window.result_tabs.setCurrentIndex(3)
        APP.processEvents()
        self.press(Qt.Key_F)
        QTest.keyClicks(bar.input, "zoe")
        self.assertEqual(bar.count_label.text(), "1/2")
        self.assertEqual(window.character_name_inputs[-1].selectedText(), "Zoe")
        for field in (window.character_name_inputs[-1], window.character_description_inputs[-1]):
            self.assertFalse(field.visibleRegion().isEmpty())
            bar.move_by(1)
        # Remplacer la fiche supprime les champs que la recherche connaissait.
        self.display_report()
        APP.sendPostedEvents(None, 0)
        self.assertTrue(bar.isHidden())
        bar.move_by(1)
        self.press(Qt.Key_F)
        self.assertEqual(bar.count_label.text(), "1/2")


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
