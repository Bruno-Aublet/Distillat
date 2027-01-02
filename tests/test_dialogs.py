"""Fenêtres secondaires et questions posées à l'utilisateur."""
import io
import json
from pathlib import Path
from unittest import mock

from tests.support import (
    BOOK_HASH,
    FAKE_KEYRING,
    OPENED_URLS,
    PROJECT_DIR,
    DistillatTestCase,
    add_profile,
)

from PIL import Image
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QFileDialog, QLabel, QLineEdit, QMessageBox, QPushButton

from app import config, i18n, instance_lock, main_window
from app.__version__ import VERSION
from app.book_report import BookReport, Character
from app.gemini_client import AVAILABLE_MODELS, MODEL_NAME, default_prompt_templates
from app.generation_resume import ResumeState, load_all_resume_states, save_resume_state
from app.i18n import tr
from app.prompts_store import load_custom_prompts, save_custom_prompts
from app.quota_tracker import QuotaTracker

# La vraie fonction, remplacée par record_messages() dans chaque test.
SHOW_INFORMATION = main_window.show_information

OTHER_MODEL = next(model.name for model in AVAILABLE_MODELS if model.name != MODEL_NAME)


def _report(text="texte"):
    return BookReport("Titre", "Auteur", text, "Détail", [Character("Nom", "Description")], "Analyse")


class AllDialogsTests(DistillatTestCase):
    def test_every_button_is_translated(self):
        """Règle 3 de CLAUDE.md : aucun bouton Qt standard, dont le texte ne
        suivrait pas la langue choisie."""

        def texts(node):
            for value in node.values():
                yield from texts(value) if isinstance(value, dict) else (value,)

        save_resume_state(self.settings_dir, ResumeState("l.epub", BOOK_HASH, [], 1, 3))
        for language in ("fr", "en"):
            i18n.set_language(language)
            path = PROJECT_DIR / "locales" / f"{language}.json"
            known = set(texts(json.loads(path.read_text(encoding="utf-8"))))
            for create in (
                main_window.LicenseDialog,
                main_window.ChangelogDialog,
                main_window.QuotaHelpDialog,
                lambda: main_window.ExtraTextDialog("x"),
                main_window.MosaicViewAdDialog,
                main_window.ProfileEditDialog,
                main_window.ProfilesDialog,
                main_window.QuotaLimitsDialog,
                main_window.PromptsDialog,
                lambda: main_window.PendingResumesDialog(load_all_resume_states(self.settings_dir)),
            ):
                dialog = create()
                with self.subTest(type(dialog).__name__, language=language):
                    self.assertIn(dialog.windowTitle(), known)
                    buttons = [button.text() for button in dialog.findChildren(QPushButton) if button.text()]
                    self.assertTrue(buttons)
                    for text in buttons:
                        if not text.startswith("https://"):
                            self.assertIn(text, known)


class InformationDialogsTests(DistillatTestCase):
    def text_of(self, dialog):
        return dialog.findChild(main_window.QTextEdit).toPlainText()

    def test_license_and_changelog_show_their_file(self):
        self.assertEqual(
            self.text_of(main_window.LicenseDialog()), (PROJECT_DIR / "LICENSE").read_text(encoding="utf-8")
        )
        self.assertIn(VERSION, self.text_of(main_window.ChangelogDialog()))

    def test_missing_file_is_explained(self):
        self.patch(config, "get_resource_dir", lambda: self.work_dir)
        self.assertIn("LICENSE", self.text_of(main_window.LicenseDialog()))
        self.assertIn("CHANGELOG.md", self.text_of(main_window.ChangelogDialog()))

    def test_extra_text_is_shown_as_is(self):
        dialog = main_window.ExtraTextDialog("# brut *texte*")
        self.assertEqual(self.text_of(dialog), "# brut *texte*")
        self.assertFalse(dialog.isModal())

    def test_mosaicview_links(self):
        dialog = main_window.MosaicViewAdDialog()
        for button in dialog.findChildren(QPushButton):
            if button.text().startswith("https://"):
                button.click()
                self.assertEqual(OPENED_URLS[-1], button.text())
        self.assertEqual(len(OPENED_URLS), 2)


class ProfilesDialogTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.messages = self.record_messages()
        self.first = add_profile("p1", "Premier")
        add_profile("p2", "Second")
        self.tracker = QuotaTracker(daily_state_path=self.work_dir / "quota.json", settings_dir=self.settings_dir)

    def open(self, active=None, generating=False):
        dialog = main_window.ProfilesDialog(None, self.tracker, active, generating)
        self.changes = []
        dialog.active_profile_changed.connect(lambda: self.changes.append(dialog.active_profile))
        return dialog

    def select(self, dialog, row):
        dialog.list_widget.setCurrentRow(row)

    def fill_form(self, name, key, model=MODEL_NAME, accept=True):
        """Remplit la fenêtre d'ajout ou de modification dès son ouverture."""

        def fill(form):
            form.name_input.setText(name)
            form._key_row.key_input.setText(key)
            form.model_combo.setCurrentText(model)
            return QDialog.Accepted if accept else QDialog.Rejected

        self.patch(main_window.ProfileEditDialog, "exec_", fill)

    def names(self):
        return [profile["name"] for profile in config.list_profiles()]

    def test_nothing_is_selected_at_opening(self):
        dialog = self.open()
        buttons = (dialog.use_button, dialog.edit_button, dialog.delete_button)
        self.assertFalse(any(button.isEnabled() for button in buttons))
        self.select(dialog, 1)
        self.assertTrue(all(button.isEnabled() for button in buttons))

    def test_add(self):
        self.fill_form(" Troisième ", " cle-3 ", OTHER_MODEL)
        dialog = self.open()
        dialog.add_button.click()
        added = config.list_profiles()[-1]
        self.assertEqual((added["name"], added["model"]), ("Troisième", OTHER_MODEL))
        self.assertEqual(config.load_profile_api_key(added["id"]), "cle-3")
        self.assertEqual(dialog.list_widget.count(), 3)

    def test_refused_additions(self):
        for name, key in (("", "cle"), ("Nouveau", ""), ("Premier", "cle"), ("Nouveau", "cle-p1")):
            with self.subTest(name=name, key=key):
                self.messages.clear()
                self.fill_form(name, key)
                self.open().add_button.click()
                self.assertEqual([kind for kind, _ in self.messages], ["warning"])
                self.assertEqual(self.names(), ["Premier", "Second"])

    def test_failed_addition_leaves_no_orphan_key(self):
        self.fill_form("Nouveau", "cle")
        self.patch(config, "add_profile", mock.Mock(side_effect=OSError("x")))
        self.open().add_button.click()
        self.assertEqual([kind for kind, _ in self.messages], ["critical"])
        self.assertEqual(len(FAKE_KEYRING), 2)

    def test_edit_active_profile_updates_the_display(self):
        self.fill_form("Renommé", "autre-cle", OTHER_MODEL)
        dialog = self.open(active=self.first)
        self.select(dialog, 0)
        dialog.edit_button.click()
        self.assertEqual(self.changes, [{"id": "p1", "name": "Renommé", "model": OTHER_MODEL}])
        self.assertEqual(self.names(), ["Renommé", "Second"])
        self.assertEqual(config.load_profile_api_key("p1"), "autre-cle")

    def test_cancelled_edit_changes_nothing(self):
        self.fill_form("Renommé", "autre-cle", accept=False)
        dialog = self.open()
        self.select(dialog, 0)
        dialog.edit_button.click()
        self.assertEqual(self.names(), ["Premier", "Second"])
        self.assertTrue(instance_lock.acquire_profile_lock("p1"))

    def test_delete(self):
        self.answer_question(tr("profiles_dialog.delete_confirm_yes"))
        dialog = self.open(active=self.first)
        self.select(dialog, 0)
        dialog.delete_button.click()
        self.assertEqual(self.names(), ["Second"])
        self.assertIsNone(config.load_profile_api_key("p1"))
        self.assertEqual(self.changes, [None])

    def test_delete_can_be_refused(self):
        questions = self.answer_question(tr("profiles_dialog.delete_confirm_no"))
        dialog = self.open()
        self.select(dialog, 0)
        dialog.delete_button.click()
        self.assertIn("Premier", questions[0])
        self.assertEqual(self.names(), ["Premier", "Second"])
        self.assertEqual(config.load_profile_api_key("p1"), "cle-p1")

    def test_use(self):
        instance_lock.acquire_profile_lock("p1")
        dialog = self.open(active=self.first)
        self.select(dialog, 1)
        dialog.use_button.click()
        self.assertEqual(self.changes[0]["id"], "p2")
        self.assertFalse(instance_lock._lock_path("p1").exists())
        self.assertTrue(instance_lock._lock_path("p2").exists())

    def double_click(self, dialog, row=None):
        """Double-clic réel sur un profil, ou sous la liste si row est None."""
        dialog.show()
        self.addCleanup(dialog.close)
        widget = dialog.list_widget
        viewport = widget.viewport()
        if row is None:
            position = QPoint(20, viewport.height() - 5)
            self.assertIsNone(widget.itemAt(position))
        else:
            position = widget.visualItemRect(widget.item(row)).center()
        QTest.mouseClick(viewport, Qt.LeftButton, pos=position)
        QTest.mouseDClick(viewport, Qt.LeftButton, pos=position)

    def test_double_click_uses_the_profile(self):
        dialog = self.open(active=self.first)
        self.double_click(dialog, 1)
        self.assertEqual([profile["id"] for profile in self.changes], ["p2"])
        self.assertEqual(self.messages, [])

    def test_double_click_without_effect(self):
        for row in (0, None):
            with self.subTest(row=row):
                dialog = self.open(active=self.first)
                self.double_click(dialog, row)
                self.assertEqual((self.changes, self.messages), ([], []))

    def test_double_click_is_refused_during_generation(self):
        dialog = self.open(active=self.first, generating=True)
        self.double_click(dialog, 1)
        self.assertEqual(self.changes, [])
        self.assertEqual([kind for kind, _ in self.messages], ["warning"])

    def test_profile_used_elsewhere_is_protected(self):
        self.patch(instance_lock, "acquire_profile_lock", lambda profile_id: False)
        self.patch(instance_lock, "is_profile_locked_elsewhere", lambda profile_id: True)
        dialog = self.open()
        self.assertIn(tr("profiles_dialog.locked_suffix"), dialog.list_widget.item(0).text())
        self.check_refused(dialog, row=0, names=("use_button", "edit_button", "delete_button"))

    def test_active_profile_is_protected_during_generation(self):
        self.check_refused(self.open(self.first, generating=True), row=0, names=("edit_button", "delete_button"))
        self.check_refused(self.open(self.first, generating=True), row=1, names=("use_button",))

    def check_refused(self, dialog, row, names):
        for name in names:
            with self.subTest(name):
                self.messages.clear()
                self.select(dialog, row)
                getattr(dialog, name).click()
                self.assertEqual([kind for kind, _ in self.messages], ["warning"])
                self.assertEqual(self.names(), ["Premier", "Second"])
                self.assertEqual(self.changes, [])


class ProfileEditDialogTests(DistillatTestCase):
    def test_key_is_hidden_until_requested(self):
        dialog = main_window.ProfileEditDialog(current_name="N", current_api_key="secret")
        row = dialog._key_row
        self.assertEqual(row.key_input.echoMode(), QLineEdit.Password)
        row.toggle_visibility_button.click()
        self.assertEqual(row.key_input.echoMode(), QLineEdit.Normal)
        self.assertEqual((dialog.profile_name(), dialog.api_key()), ("N", "secret"))

    def test_model_choice(self):
        self.assertEqual(main_window.ProfileEditDialog().profile_model(), MODEL_NAME)
        self.assertEqual(main_window.ProfileEditDialog(current_model=OTHER_MODEL).profile_model(), OTHER_MODEL)


class PromptsDialogTests(DistillatTestCase):
    def test_save_and_reset_buttons_follow_the_text(self):
        dialog = main_window.PromptsDialog(profile_id="p1")
        self.assertFalse(dialog._save_button.isEnabled())
        self.assertFalse(dialog._reset_buttons["full_report"].isEnabled())
        dialog._text_edits["full_report"].setPlainText("perso {full_text}")
        self.assertTrue(dialog._save_button.isEnabled())
        self.assertTrue(dialog._reset_buttons["full_report"].isEnabled())
        self.assertFalse(dialog._reset_buttons["consolidation"].isEnabled())

    def test_reset_is_immediate_and_limited_to_one_prompt(self):
        prompts = {"full_report": "a", "consolidation": "b"}
        save_custom_prompts("fr", prompts, "p1")
        dialog = main_window.PromptsDialog(current_prompts=load_custom_prompts("fr", "p1"), profile_id="p1")
        dialog._reset_buttons["full_report"].click()
        self.assertEqual(dialog.prompts()["full_report"], default_prompt_templates()["full_report"])
        remaining = {key: text for key, text in load_custom_prompts("fr", "p1").items() if text}
        self.assertEqual(remaining, {"consolidation": "b"})


class PendingResumesDialogTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.book = self.work_dir / "livre.epub"
        self.book.write_bytes(b"x")

    def open(self, *paths):
        return main_window.PendingResumesDialog(
            [ResumeState(str(path), f"{i:064}", [], 1, 3) for i, path in enumerate(paths)]
        )

    def test_resume(self):
        dialog = self.open(self.book)
        self.assertIn("livre.epub", dialog.list_widget.item(0).text())
        dialog.resume_button.click()
        self.assertEqual(dialog.selected_state.book_path, str(self.book))
        self.assertEqual(dialog.result(), QDialog.Accepted)

    def test_language_of_the_report_is_shown(self):
        for done, language, expected in (
            (1, "en", "- langue : English"), (1, "", "résumé(s)"), (0, "en", "aucune requête faite"),
        ):
            state = ResumeState(str(self.book), "0" * 64, [], done, 3, language=language)
            dialog = main_window.PendingResumesDialog([state])
            self.assertTrue(dialog.list_widget.item(0).text().endswith(expected))

    def test_finished_report_has_its_own_texts(self):
        draft = ResumeState("disparu.epub", "0" * 64, [], 1, 1, report_json="{}")
        other = ResumeState(str(self.book), "1" * 64, [], 1, 3)
        dialog = main_window.PendingResumesDialog([draft, other])
        self.assertIn("se sont arrêtées avant la fin", dialog.intro_label.text())
        self.assertEqual(dialog.resume_button.text(), "Récupérer la fiche")
        self.assertTrue(dialog.resume_button.isEnabled())
        green = dialog.list_widget.item(0).foreground().color().name()
        self.assertEqual(green, "#1a7f37")
        with mock.patch.object(instance_lock, "is_book_locked_elsewhere", lambda book_hash: True):
            dialog._refresh_locked_states()
        self.assertNotEqual(dialog.list_widget.item(0).foreground().color().name(), green)
        dialog._refresh_locked_states()
        self.assertEqual(dialog.list_widget.item(0).foreground().color().name(), green)
        dialog.list_widget.setCurrentRow(1)
        self.assertEqual(dialog.resume_button.text(), "Reprendre la sélection")
        dialog.delete_button.click()
        self.assertIn("avant que cette fiche soit sauvegardée", dialog.intro_label.text())
        dialog = main_window.PendingResumesDialog([draft, draft])
        self.assertIn("avant que ces fiches soient sauvegardées", dialog.intro_label.text())

    def test_missing_book_can_only_be_deleted(self):
        dialog = self.open(self.work_dir / "disparu.epub")
        self.assertFalse(dialog.resume_button.isEnabled())
        dialog.delete_button.click()
        self.assertEqual(len(dialog.states_to_clear), 1)
        self.assertIsNone(dialog.selected_state)

    def test_book_processed_elsewhere_is_unavailable_until_released(self):
        dialog = self.open(self.book)
        label = dialog.list_widget.item(0).text()
        with mock.patch.object(instance_lock, "is_book_locked_elsewhere", lambda book_hash: True):
            dialog.resume_button.click()  # verrou pris juste avant le clic
            self.assertIsNone(dialog.selected_state)
            self.assertFalse(dialog.resume_button.isEnabled() or dialog.delete_button.isEnabled())
            self.assertNotEqual(dialog.list_widget.item(0).text(), label)
        dialog._refresh_locked_states()
        self.assertTrue(dialog.resume_button.isEnabled())
        self.assertEqual(dialog.list_widget.item(0).text(), label)


class MainWindowDialogsTests(DistillatTestCase):
    """Actions de la fenêtre principale passant par une autre fenêtre."""

    def setUp(self):
        super().setUp()
        self.messages = self.record_messages()

    def kinds(self):
        return [kind for kind, _ in self.messages]

    def choose_file(self, path):
        """Simule le choix de ce fichier dans les fenêtres Windows."""
        for name in ("getOpenFileName", "getSaveFileName"):
            self.patch(QFileDialog, name, lambda *args, **kwargs: (str(path) if path else "", ""))

    def window_with_report(self, text="texte"):
        window = self.open_main_window()
        window._on_finished_ok(_report(text))
        return window

    def test_profile_label(self):
        add_profile("p1", "Ancien", OTHER_MODEL)
        window = self.open_main_window()
        label = window.active_profile_label

        def color():
            return label.palette().color(label.foregroundRole()).name()

        self.assertEqual(color(), "#b36b00")  # orange : modèle plus ancien
        self.assertIn(OTHER_MODEL, label.text())
        self.assertIn(MODEL_NAME, label.toolTip())
        window.active_profile = {"id": "p1", "name": "Ancien", "model": MODEL_NAME}
        window._update_profile_label()
        self.assertEqual(color(), "#2ea04f")  # vert : modèle par défaut
        self.assertEqual(label.toolTip(), "")
        window.active_profile = None
        window._update_profile_label()
        self.assertEqual(color(), "#555555")

    def test_prompts_and_limits_need_a_profile(self):
        window = self.open_main_window()
        window._on_edit_prompts()
        window._on_edit_quota_limits()
        self.assertEqual(self.kinds(), ["warning", "warning"])

    def test_prompts_are_saved_for_the_current_profile_and_language(self):
        add_profile("p1")

        def edit(dialog):
            dialog._text_edits["full_report"].setPlainText("perso {full_text}")
            return QDialog.Accepted

        self.patch(main_window.PromptsDialog, "exec_", edit)
        self.open_main_window()._on_edit_prompts()
        self.assertEqual(load_custom_prompts("fr", "p1")["full_report"], "perso {full_text}")
        for language, profile_id in (("en", "p1"), ("fr", "p2")):
            self.assertFalse(load_custom_prompts(language, profile_id).get("full_report"))

    def test_quota_limits_are_saved_and_applied(self):
        add_profile("p1")

        def edit(dialog):
            dialog.rpm_input.setValue(7)
            dialog.tpm_input.setValue(123_000)
            dialog.rpd_input.setValue(42)
            return QDialog.Accepted

        self.patch(main_window.QuotaLimitsDialog, "exec_", edit)
        window = self.open_main_window()
        window._on_edit_quota_limits()
        snapshot = window.quota_tracker.snapshot()
        self.assertEqual((snapshot.rpm_limit, snapshot.tpm_limit, snapshot.rpd_limit), (7, 123_000, 42))

    def test_unsaved_report_question(self):
        self.choose_file(None)  # « Sauvegarder », puis annulation du choix du fichier
        for button, continues in (("discard", True), ("cancel", False), ("save", False)):
            with self.subTest(button):
                window = self.window_with_report()
                window._report_dirty = True
                window._last_report_source_path = self.work_dir / "fiche.dstl"
                questions = self.answer_question(tr(f"main_window.unsaved_report_dialog.{button}_button"))
                self.assertIs(window._confirm_discard_unsaved_report(), continues)
                self.assertEqual(len(questions), 1)

    def test_closing_during_a_generation(self):
        window = self.open_main_window()
        for button, closes in (("stay", False), ("quit", True)):
            with self.subTest(button):
                window.worker = mock.Mock(locked_book_hash=None)
                window.show()
                self.answer_question(tr(f"main_window.abort_generation_dialog.{button}_button"))
                self.assertIs(window.close(), closes)
                self.assertEqual(window.worker.terminate.called, closes)

    def click_saved_file_link(self):
        """Clique sur le chemin affiché après un enregistrement. Retourne les
        textes affichés et les commandes lancées."""
        texts, commands = [], []

        def click(box):
            texts.append(box.text())
            self.assertEqual([button.text() for button in box.buttons()], [tr("main_window.ok_button")])
            label = box.findChild(QLabel, "qt_msgbox_label")
            self.assertFalse(label.openExternalLinks())
            label.linkActivated.emit("#")
            return 0

        self.patch(QMessageBox, "exec_", click)
        self.patch(main_window.subprocess, "Popen", commands.append)
        return texts, commands

    def test_saved_file_link_reacts_to_a_real_click(self):
        """Fenêtre centrée. Un clic sur le chemin ouvre l'Explorateur sans fermer la
        fenêtre, que seul le bouton OK ferme. La fenêtre n'est pas affichée :
        Qt plante en affichant une QMessageBox sans écran (« offscreen »)."""
        commands, closed = [], []

        def use(box):
            closed.clear()
            box.finished.connect(closed.append)
            label = box.findChild(QLabel, "qt_msgbox_label")
            box.layout().activate()
            box.resize(box.sizeHint())
            box.layout().setGeometry(box.rect())
            icon = box.findChild(QLabel, "qt_msgboxex_icon_label")
            buttons = box.findChild(QDialogButtonBox)
            self.assertTrue(buttons.centerButtons())
            self.assertEqual(label.alignment(), Qt.AlignCenter)
            for widget in (icon, label, buttons):
                self.assertAlmostEqual(widget.geometry().center().x(), box.rect().center().x(), delta=1)
            self.assertLess(icon.geometry().bottom(), label.y())
            self.assertLess(label.geometry().bottom(), buttons.y())
            # Descend dans le texte jusqu'à toucher le lien, sous la première ligne.
            clicks = 0
            while not commands and clicks * 4 < label.height():
                QTest.mouseClick(label, Qt.LeftButton, pos=QPoint(label.width() // 2, clicks * 4))
                clicks += 1
            self.assertEqual(len(commands), 1)
            self.assertGreater(clicks, 1)
            self.assertEqual(closed, [])
            (ok_button,) = box.buttons()
            QTest.mouseClick(ok_button, Qt.LeftButton)
            self.assertEqual(len(closed), 1)
            return 0

        self.patch(QMessageBox, "exec_", use)
        self.patch(main_window.subprocess, "Popen", commands.append)
        window = self.open_main_window()
        path = self.work_dir / "fiche.dstl"
        for message_key in ("report_saved_message", "pdf_saved_message"):
            with self.subTest(message_key):
                commands.clear()
                window._show_file_saved_message(f"main_window.{message_key}", path.as_posix())
                self.assertEqual(commands, [f'explorer /select,"{path}"'])

    def test_information_shows_the_app_icon(self):
        boxes = []

        def check(box):
            boxes.append(box.text())
            self.assertEqual(box.icon(), QMessageBox.NoIcon)
            self.assertFalse(box.iconPixmap().isNull())
            self.assertEqual([button.text() for button in box.buttons()], ["OK"])
            return 0

        self.patch(QMessageBox, "exec_", check)
        SHOW_INFORMATION(None, "titre", "texte")
        self.assertEqual(boxes, ["texte"])

    def test_save_then_load_report(self):
        path = self.work_dir / "fiche & co"
        self.choose_file(path)
        texts, commands = self.click_saved_file_link()
        self.assertTrue(self.window_with_report("mon texte")._on_save_report_clicked())
        self.choose_file(f"{path}.dstl")
        window = self.open_main_window()
        window._on_load_report_clicked()
        self.assertEqual(window.summary_view.toPlainText(), "mon texte")
        self.assertEqual(self.kinds(), [])
        self.assertEqual(commands, [f'explorer /select,"{path}.dstl"'])
        self.assertIn("fiche &amp; co.dstl</a>", texts[0])

    def test_overwriting_another_report_must_be_confirmed(self):
        path = self.work_dir / "autre.dstl"
        _report("ancienne").save(path)
        self.choose_file(path)
        window = self.window_with_report("nouvelle")
        self.patch(window, "_show_file_saved_message", lambda *args: None)
        for button, expected in (("no", "ancienne"), ("yes", "nouvelle")):
            with self.subTest(button):
                questions = self.answer_question(tr(f"main_window.{button}"))
                self.assertIs(window._on_save_report_clicked(), button == "yes")
                self.assertEqual(len(questions), 1)
                self.assertEqual(BookReport.load(path).summary_text, expected)

    def test_damaged_report_gives_a_message(self):
        path = self.work_dir / "abimee.dstl"
        window = self.open_main_window()
        for content in ("{", "[]", '{"characters": [1]}'):
            with self.subTest(content):
                self.messages.clear()
                path.write_text(content, encoding="utf-8")
                window._load_report_from_path(str(path))
                self.assertEqual(self.kinds(), ["critical"])
                self.assertIsNone(window.last_result)

    def test_pdf_export(self):
        self.choose_file(self.work_dir / "fiche")
        texts, commands = self.click_saved_file_link()
        self.window_with_report()._on_save_clicked()
        self.assertTrue((self.work_dir / "fiche.pdf").read_bytes().startswith(b"%PDF"))
        self.assertEqual(self.kinds(), [])
        self.assertEqual(len(texts), 1)
        self.assertEqual(commands, [f'explorer /select,"{self.work_dir / "fiche.pdf"}"'])

    def test_old_reports_are_renamed(self):
        for name in ("a", "b", "sous/c"):
            path = self.work_dir / f"{name}.distillat.json"
            path.parent.mkdir(exist_ok=True)
            _report(name).save(path)
        _report("déjà là").save(self.work_dir / "b.dstl")
        self.answer_question(tr("main_window.yes"))
        self.patch(QFileDialog, "getExistingDirectory", lambda *args: str(self.work_dir))
        self.open_main_window()._load_report_from_path(str(self.work_dir / "a.distillat.json"))
        files = {path.relative_to(self.work_dir).as_posix() for path in self.work_dir.rglob("*") if path.is_file()}
        self.assertEqual(files, {"a.dstl", "b.dstl", "b.distillat.json", "sous/c.dstl"})
        self.assertEqual(BookReport.load(self.work_dir / "b.dstl").summary_text, "déjà là")
        self.assertTrue(BookReport.load(self.work_dir / "sous/c.dstl").ai_model)

    def test_cover_chosen_by_hand(self):
        window = self.window_with_report()
        path = self.work_dir / "image.png"
        self.choose_file(path)
        path.write_bytes(b"pas une image")
        window._on_set_cover_manually()
        self.assertEqual(self.kinds(), ["warning"])
        self.assertIsNone(window.last_result.cover_image)
        Image.new("RGB", (900, 1200), "blue").save(path)
        window._on_set_cover_manually()
        self.assertEqual(Image.open(io.BytesIO(window.last_result.cover_image)).width, 600)
        self.assertTrue(window._report_dirty)

    def test_resume_chosen_at_startup_selects_the_book(self):
        book = self.work_dir / "livre.epub"
        book.write_bytes(b"x")
        save_resume_state(self.settings_dir, ResumeState(str(book), BOOK_HASH, [], 1, 3))
        self.patch(
            main_window.PendingResumesDialog, "exec_", lambda dialog: (dialog.resume_button.click(), dialog.result())[1]
        )
        window = self.open_main_window()
        window._offer_pending_resumes()
        self.assertEqual(Path(window.selected_book_path), book)
