"""Récapitulatif de série : préparation, génération, affichage, sauvegarde."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.support import APP, FakeGemini, add_profile, wait_until
from tests.test_library import LibraryTestCase, _cover

import httpx
import pypdf
from PyQt5.QtCore import QMimeData, QPoint, QPointF, Qt
from PyQt5.QtGui import QDropEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QDialog, QFileDialog, QMenu

from app import (
    config,
    gemini_client,
    generation_resume,
    i18n,
    instance_lock,
    library_window,
    main_window,
    prompts_store,
    series_generation,
    series_window,
)
from app.book_report import BookReport, Character
from app.cover_wheel import CoverWheel
from app.i18n import tr
from app.library import read_report
from app.quota_tracker import QuotaTracker
from app.series_recap import (
    JobBook,
    SeriesBook,
    SeriesJob,
    SeriesRecap,
    load_report,
    plan_batches,
    request_count,
)

CHARACTERS = [{"name": "N", "description": "D"}]


def full_reply(**changes):
    reply = {"essentials": "essentiel", "story": "## 1. A\nhistoire", "characters": CHARACTERS,
             "open_threads": "## Mystère\nsuspens", "analysis": "analyse", **changes}
    return json.dumps(reply)


def batch_reply(number, **changes):
    reply = {"story": f"histoire {number}", "characters": [{"name": f"P{number}", "description": "D"}],
             "open_threads": f"suspens {number}", "analysis_notes": f"notes {number}", **changes}
    return json.dumps(reply)


class SeriesGemini(FakeGemini):
    """100 tokens par fiche. Garde les prompts reçus."""

    def __init__(self, replies=()):
        super().__init__(replies)
        self.prompts = []
        self.counted = 0
        self.count_error = None

    def count_tokens(self, model, contents, config):
        self.counted += 1
        if self.count_error is not None:
            raise self.count_error
        return SimpleNamespace(total_tokens=100)

    def generate_content(self, model, contents, config):
        self.prompts.append(contents)
        return super().generate_content(model, contents, config)


class SeriesTestCase(LibraryTestCase):
    def use_gemini(self, *replies):
        client = SeriesGemini(replies)
        self.patch(gemini_client, "configure", lambda key: None)
        self.patch(gemini_client, "_client", client)
        return client

    def job(self, count, **values):
        books = [
            JobBook(f"Livre {n}", "Auteur", f"{n}.dstl", None, text=f"texte {n}", tokens=100)
            for n in range(1, count + 1)
        ]
        return SeriesJob("Ma série", books, plan_batches([100] * count, 200_000), **values)


class SeriesFileTests(SeriesTestCase):
    def test_requests_are_planned_without_ever_cutting_a_report(self):
        for tokens, limit, expected in (
            ([1] * 10, 100, [10]),
            ([1] * 11, 100, [10, 1]),
            ([1] * 25, 100, [10, 10, 5]),
            ([60, 60, 30, 10], 100, [1, 3]),
            ([500, 1], 100, [1, 1]),
            ([], 100, []),
        ):
            with self.subTest(tokens):
                batches = plan_batches(tokens, limit)
                self.assertEqual([len(batch) for batch in batches], expected)
                self.assertEqual(sum(batches, []), list(range(len(tokens))))
        self.assertEqual([request_count(count) for count in (1, 2, 3)], [1, 3, 4])

    def test_file_is_read_back_and_refused_by_older_versions(self):
        recap = SeriesRecap(
            "Ma série", [SeriesBook("A", "X", "a.dstl", _cover()), SeriesBook("B", "", "b.dstl")],
            "e", "h", [Character("N", "D")], "s", "a", "modele",
        )
        path = self.work_dir / "serie.dstl"
        recap.save(path)
        self.assertEqual(load_report(path), recap)
        with self.assertRaises(KeyError):  # ce que faisaient les anciennes versions
            BookReport.load(path)
        # Lue par le gestionnaire de miniatures : une seule image de ce nom.
        self.assertEqual(path.read_text(encoding="utf-8").count("cover_image_base64"), 1)
        BookReport("T", "A", "s").save(path)
        self.assertIsInstance(load_report(path), BookReport)

    def test_library_counts_series_apart(self):
        self.write("Univers/a.dstl", "A")
        self.add_folder()
        group = self.library.groups()[0]
        empty_id = self.library.create_group("Autre")
        path = self.root / "ailleurs.dstl"
        SeriesRecap("Ma série", [SeriesBook("A", "X", "a.dstl", _cover())], "", "", [], "", "").save(path)
        (book_id,) = self.library.add([read_report(path)], group_id=group.id)
        book = next(book for book in self.library.books() if book.id == book_id)
        self.assertEqual((book.title, book.author, book.is_series, book.group_ids), ("Ma série", "", True, {group.id}))
        self.assertTrue(self.library.cover(book_id).startswith(b"\x89PNG"))
        counts = {g.name: (g.book_count, g.series_count) for g in self.library.groups()}
        self.assertEqual(counts, {"Univers": (1, 1), "Autre": (0, 0)})
        self.library.undo()
        self.library.redo()
        self.assertTrue(next(book for book in self.library.books() if book.id == book_id).is_series)
        self.library.delete_group(empty_id)
        # Groupe supprimé entre-temps : rangé comme une fiche ordinaire.
        other = self.root / "Univers" / "b.dstl"
        SeriesRecap("Autre série", [], "", "", [], "", "").save(other)
        self.library.add([read_report(other)], group_id=empty_id)
        self.assertEqual(self.library.groups()[0].series_count, 2)
        path.write_text('{"report_type": "series_recap"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            read_report(path)


class SeriesGenerationTests(SeriesTestCase):
    def generate(self, job, client, **values):
        steps = []
        tracker = QuotaTracker(daily_state_path=self.work_dir / "quota.json")
        recap = series_generation.generate_series_recap(
            job, tracker, on_progress=lambda done, total, message: steps.append((done, total)), **values
        )
        return recap, steps

    def test_up_to_ten_books_take_one_request(self):
        client = self.use_gemini(full_reply(story="a \u2014 b", characters=None))
        recap, steps = self.generate(self.job(10), client)
        self.assertEqual((client.sent, steps[-1]), (1, (1, 1)))
        for number in range(1, 11):
            self.assertIn(f"=== FICHE {number} : Livre {number} - Auteur ===\ntexte {number}", client.prompts[0])
        self.assertEqual((recap.story_text, recap.essentials_text, recap.analysis_text), ("a - b", "essentiel", "analyse"))
        self.assertEqual(recap.missing_fields, [tr("series.tab_characters")])

    def test_long_series_is_read_in_order_then_assembled(self):
        client = self.use_gemini(batch_reply(1), batch_reply(2), batch_reply(3), full_reply(story="ignorée"))
        recap, steps = self.generate(self.job(25), client)
        self.assertEqual((client.sent, steps), (4, [(0, 4), (1, 4), (2, 4), (3, 4), (4, 4)]))
        first, second, third, final = client.prompts
        self.assertNotIn("suspens 1", first)
        self.assertIn("FICHE 11", second)
        self.assertNotIn("FICHE 10 ", second)
        # Les lectures suivantes connaissent les personnages et les intrigues,
        # pas l'histoire déjà écrite ni les notes d'analyse.
        for known in ("P1", "suspens 1", "P2", "suspens 2"):
            self.assertIn(known, third)
        for unknown in ("histoire 1", "notes 1"):
            self.assertNotIn(unknown, third)
        for number in (1, 2, 3):
            for text in ("histoire", "suspens", "notes"):
                self.assertIn(f"{text} {number}", final)
        self.assertEqual(recap.story_text, "histoire 1\nhistoire 2\nhistoire 3")

    def test_failure_keeps_finished_requests(self):
        job = self.job(25)
        saved = []
        client = self.use_gemini(batch_reply(1), httpx.ConnectError("x"))
        with self.assertRaises(gemini_client.GeminiError):
            self.generate(job, client, on_part_done=lambda: saved.append(len(job.parts)))
        self.assertEqual(saved, [1])
        job = SeriesJob.from_dict(json.loads(json.dumps(job.to_dict())))
        client = self.use_gemini(batch_reply(2), batch_reply(3), full_reply())
        recap, steps = self.generate(job, client)
        self.assertEqual((client.sent, steps[0], recap.story_text[:10]), (3, (1, 4), "histoire 1"))

    def test_part_without_story_is_a_failure(self):
        client = self.use_gemini(batch_reply(1, story=""))
        job = self.job(11)
        with self.assertRaisesRegex(gemini_client.GeminiError, "histoire"):
            self.generate(job, client)
        self.assertEqual(job.parts, [])

    def test_closed_too_early_reply_is_refused(self):
        client = self.use_gemini('{"essentials": "e"}, "story": "h"}')
        with self.assertRaises(gemini_client.GeminiError):
            self.generate(self.job(2), client)

    def test_language_and_old_reports(self):
        client = self.use_gemini(full_reply())
        self.generate(self.job(2), client, language="en")
        self.assertIn("ALWAYS IN ENGLISH", client.prompts[0])
        self.assertIn("=== REPORT 2: Livre 2", client.prompts[0])
        old = BookReport("T", "A", "court", "", [Character("N", "D")], "an")
        self.assertIn("court", series_generation.report_text(old, "fr"))
        old.detailed_summary_text = "long"
        self.assertNotIn("court", series_generation.report_text(old, "fr"))


class WheelTests(SeriesTestCase):
    def wheel(self, count):
        wheel = CoverWheel()
        self.addCleanup(wheel.deleteLater)
        wheel.resize(900, 360)
        wheel.set_books([SeriesBook(f"Livre {n}", "") for n in range(count)])
        return wheel

    def settle(self, wheel):
        self.assertTrue(wait_until(lambda: wheel._animation.state() == wheel._animation.Stopped))

    def test_wheel_turns_forever_without_stopping_on_the_gap(self):
        wheel = self.wheel(3)
        seen = [wheel.current()]
        for _ in range(4):
            wheel.turn(1)
            seen.append(wheel.current())
        wheel.turn(-1)
        wheel.turn(-1)
        self.assertEqual((seen, wheel.current()), ([0, 1, 2, 0, 1], 2))
        self.settle(wheel)
        self.assertEqual(wheel._position % 4, 2)
        # Le vide sépare le dernier livre du premier.
        wheel = self.wheel(5)
        wheel.turn(-1)
        self.settle(wheel)
        centers = {index: rect.center().x() for index, rect in wheel._visible()}
        self.assertEqual(wheel.current(), 4)
        self.assertGreater(centers[0] - centers[4], 1.5 * (centers[4] - centers[3]))
        self.assertFalse(wheel.grab().isNull())

    def test_mouse_and_keyboard(self):
        wheel = self.wheel(5)
        QTest.keyClick(wheel, Qt.Key_Right)
        QTest.keyClick(wheel, Qt.Key_Right)
        QTest.keyClick(wheel, Qt.Key_Left)
        self.assertEqual(wheel.current(), 1)
        # Après chaque mouvement : un clic vise le livre vu sous la souris.
        for point, expected in ((QPoint(890, 100), 2), (QPoint(5, 100), 1), (QPoint(450, 100), 1)):
            self.settle(wheel)
            QTest.mouseClick(wheel, Qt.LeftButton, pos=point)
            self.assertEqual(wheel.current(), expected)
        self.settle(wheel)
        place = {index: rect for index, rect in wheel._visible()}[2]
        QTest.mouseClick(wheel, Qt.LeftButton, pos=QPoint(int(place.right()) - 4, 160))
        self.assertEqual(wheel.current(), 2)
        for delta, expected in ((60, 2), (60, 1), (-240, 3)):
            event = SimpleNamespace(angleDelta=lambda delta=delta: QPoint(0, delta), accept=lambda: None)
            wheel.wheelEvent(event)
            self.assertEqual(wheel.current(), expected)


class SeriesWindowTests(SeriesTestCase):
    def setUp(self):
        super().setUp()
        add_profile("p1")
        self.messages = self.record_messages()

    def open_library(self, count=3, group="Univers"):
        for number in range(1, count + 1):
            self.write(f"{group}/tome {number}.dstl", f"Livre {number}", text=f"texte {number}")
        self.add_folder()
        self.library.set_first_opening_done()
        self.main = self.open_main_window()
        self.main._on_library_clicked()
        self.window = self.main.library_window
        self.select_group(group)
        return self.window

    def select_group(self, name):
        tree = self.window.group_list
        (item,) = [item for item in tree.findItems(name, Qt.MatchStartsWith | Qt.MatchRecursive)]
        tree.setCurrentItem(item)

    def shelf_titles(self):
        shelf = self.window.shelf
        return [shelf.item(row).data(library_window._BOOK_ROLE).title for row in range(shelf.count())]

    def prepare(self, button=None):
        (button or self.window.series_button).click()
        series = self.main.series_windows[-1]
        self.assertTrue(wait_until(lambda: series._batches or series._count_error or series._blocking_reason()
                                   != tr("series.reason_counting")))
        return series

    def order(self, series):
        return [entry.title for entry in series.entries]

    def save_to(self, path):
        self.patch(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(path or args[2]), ""))

    def finish(self, main=None):
        main = main or self.main
        self.assertTrue(wait_until(lambda: main.worker is not None and not main.worker.isRunning()
                                   and not main.drop_zone.busy))

    def test_buttons_follow_the_group_and_the_selection(self):
        window = self.open_library()
        self.assertTrue(window.series_button.isEnabled())
        self.assertFalse(window.update_series_button.isEnabled())
        self.assertEqual(window.update_series_button.toolTip(), tr("library.select_series_first"))
        self.select_group(tr("library.all_books"))
        self.assertFalse(window.series_button.isEnabled())
        self.assertEqual(window.series_button.toolTip(), tr("library.open_group_first"))

    def test_prepare_the_whole_group_or_the_selection(self):
        client = self.use_gemini()
        window = self.open_library(12)
        series = self.prepare()
        self.assertEqual(self.order(series), [f"Livre {n}" for n in range(1, 13)])
        self.assertEqual((series.name_input.text(), client.counted), ("Univers", 12))
        self.assertIn("3 requêtes", series.count_label.text())
        self.assertFalse(series.add_button.isEnabled())
        for row in (1, 2):
            window.shelf.item(row).setSelected(True)
        series = self.prepare()
        self.assertEqual(self.order(series), ["Livre 2", "Livre 3"])
        self.assertIn("1 requête ", series.count_label.text())
        self.assertTrue(series.launch_button.isEnabled())
        series.name_input.setText(" ")
        self.assertEqual(series.launch_button.toolTip(), tr("series.reason_no_name"))
        # Ajouter : les autres livres du groupe, placés à la fin.
        def choose(dialog):
            self.assertEqual(dialog.list.count(), 10)
            dialog.list.item(0).setSelected(True)
            return QDialog.Accepted

        self.patch(series_window.AddBooksDialog, "exec_", choose)
        series.add_button.click()
        self.assertEqual(self.order(series), ["Livre 2", "Livre 3", "Livre 1"])
        for key in (Qt.Key_Delete, Qt.Key_Backspace):
            series.list.clearSelection()
            series.list.item(0).setSelected(True)
            QTest.keyClick(series.list, key)
        self.assertEqual(self.order(series), ["Livre 1"])
        self.assertFalse(series.launch_button.isEnabled())
        self.assertEqual(len(self.library.books()), 12)
        self.assertFalse(series.grab().isNull())

    def test_books_are_reordered_by_dragging(self):
        client = self.use_gemini()
        self.open_library(4)
        series = self.prepare()
        for positions, target, expected in (
            ([0], 4, [1, 2, 3, 0]), ([3], 0, [3, 0, 1, 2]), ([0, 2], 2, [1, 0, 2, 3]), ([1], 1, [0, 1, 2, 3]),
        ):
            with self.subTest(positions=positions, target=target):
                self.assertEqual(series_window.moved([0, 1, 2, 3], positions, target), expected)
        mime_data = QMimeData()
        mime_data.setData(series_window._POSITIONS_MIME_TYPE, b"[0]")
        end = series.list.visualItemRect(series.list.item(3)).center() + QPoint(40, 0)
        # Sans cela, Qt n'envoie jamais le dépôt à la liste.
        self.assertTrue(series.list.viewport().acceptDrops())
        event = QDropEvent(QPointF(end), Qt.MoveAction, mime_data, Qt.LeftButton, Qt.NoModifier)
        series.list.dropEvent(event)
        APP.processEvents()
        self.assertEqual(self.order(series), ["Livre 2", "Livre 3", "Livre 4", "Livre 1"])
        self.assertTrue(wait_until(lambda: series._batches))
        self.assertEqual(client.counted, 4)  # jamais recomptées

    def test_missing_report_and_failed_count(self):
        client = self.use_gemini()
        client.count_error = httpx.ConnectError("x")
        self.open_library(3)
        series = self.prepare()
        self.assertFalse(series.launch_button.isEnabled())
        self.assertFalse(series.retry_button.isHidden())
        client.count_error = None
        series.retry_button.click()
        self.assertTrue(wait_until(lambda: series._batches))
        self.assertTrue(series.retry_button.isHidden())
        Path(series.entries[1].path).unlink()
        series._show_entries()
        self.assertEqual(series.launch_button.toolTip(), tr("series.reason_missing"))
        self.assertFalse(series.grab().isNull())
        series.entries.pop(1)
        series._show_entries()
        self.assertTrue(wait_until(lambda: series._batches))
        # Fiche modifiée juste avant de lancer : elle est relue.
        BookReport("Livre 1", "Auteur", "nouveau texte").save(Path(series.entries[0].path))
        series.launch_button.click()
        self.assertIsNone(self.main.worker)
        self.assertTrue(wait_until(lambda: series._batches))
        self.assertIn("nouveau texte", series._counted[series.entries[0].path][1])

    def test_from_the_group_to_the_saved_recap(self):
        client = self.use_gemini(full_reply())
        window = self.open_library(3)
        series = self.prepare()
        series.name_input.setText("Ma série")
        series.launch_button.click()
        self.assertEqual(self.main.series_windows, [])  # refermée, son travail est fait
        main = self.main
        self.assertTrue(main._is_series_mode())
        self.assertFalse(main.summarize_button.isEnabled())
        self.finish()
        tabs = main.result_tabs
        names = [tr(f"series.tab_{name}") for name in ("essentials", "story", "characters", "open_threads", "analysis")]
        self.assertEqual([tabs.tabText(index) for index in range(1, tabs.count())], names)
        self.assertEqual(main.open_threads_view.toPlainText(), "Mystère\nsuspens")
        self.assertEqual(main.book_author_input.text(), "Récapitulatif de série - 3 livres")
        self.assertIsNone(main.selected_series)
        main.result_tabs.setCurrentWidget(main.open_threads_view)
        self.assertEqual(main._searchable_fields(), [main.open_threads_view])
        main.open_threads_view.append("ajout")

        self.save_to(None)
        saved = []
        self.patch(main, "_show_file_saved_message", lambda *args: saved.append(args))
        main.save_report_button.click()
        path = self.root / "Univers" / "Ma série - Récapitulatif de série.dstl"
        self.assertEqual(saved, [("series.saved_message", str(path), tr("series.added_in_group_note", group="Univers"))])
        recap = load_report(path)
        self.assertEqual(recap.open_threads_text, "## Mystère\nsuspens\najout")
        self.assertEqual([book.filename for book in recap.books], [f"tome {n}.dstl" for n in (1, 2, 3)])
        self.assertEqual(generation_resume.load_all_resume_states(self.settings_dir), [])

        self.assertEqual(self.shelf_titles(), ["Ma série", "Livre 1", "Livre 2", "Livre 3"])
        self.assertIn("3 livres, 1 série", window.totals_label.text())
        self.assertIn("(3)", window.group_list.currentItem().text(0))
        self.assertFalse(window.shelf.grab().isNull())

        # Une fiche ordinaire retrouve ses propres onglets.
        main._load_report_from_path(str(self.root / "Univers" / "tome 1.dstl"))
        self.assertEqual([tabs.tabText(4), tabs.count()], [tr("main_window.tab_analysis"), 5])
        self.assertTrue(main.cover_wheel.isHidden())
        main._load_report_from_path(str(path))
        self.assertEqual(tabs.count(), 6)
        self.assertEqual(tabs.currentIndex(), 0)
        pdf_path = self.work_dir / "serie.pdf"
        self.save_to(pdf_path)
        main.save_button.click()
        self.assertEqual(self.messages, [])
        text = "\n".join(page.extract_text() for page in pypdf.PdfReader(str(pdf_path)).pages)
        for expected in ("Ma série", "3. Livre 3 - Auteur", "istoire", "ajout", "nalyse"):
            self.assertIn(expected, text)

        # Nouveau tome : mêmes livres, puis le nouveau ; l'ancien fichier est
        # proposé, avec son propre avertissement.
        self.write("Univers/tome 4.dstl", "Livre 4")
        self.add_folder()
        window.reload()
        window.shelf.item(0).setSelected(True)
        series = self.prepare(window.update_series_button)
        self.assertEqual((self.order(series), series.name_input.text()), (["Livre 1", "Livre 2", "Livre 3"], "Ma série"))
        self.assertEqual([book.title for book in series._candidates], ["Livre 4"])
        client.replies.append(full_reply(story="nouvelle histoire"))
        series.launch_button.click()
        self.finish()
        self.assertEqual(recap, load_report(path))
        self.save_to(None)
        questions = self.answer_question(tr("series.cancel_button"))
        main.save_report_button.click()
        self.assertEqual((len(questions), load_report(path)), (1, recap))
        self.answer_question(tr("series.replace_button"))
        main.save_report_button.click()
        self.assertEqual(load_report(path).story_text, "nouvelle histoire")
        self.assertEqual(saved[-1][2], tr("series.updated_note"))
        self.assertEqual(len([book for book in self.library.books() if book.is_series]), 1)
        count = len(questions)
        self.messages.clear()
        main.save_report_button.click()  # le même, sauvegardé de nouveau
        self.assertEqual(self.messages, [("information", tr("series.overwritten_message"))])
        self.assertEqual(len(questions), count)

    def test_second_recap_of_the_same_series_keeps_the_first(self):
        self.use_gemini(*[full_reply(story=f"histoire {n}") for n in (1, 2, 3)])
        self.open_library(3)
        self.save_to(None)
        self.patch(self.main, "_show_file_saved_message", lambda *args: None)
        questions = self.answer_question("Annuler")
        for _ in range(3):
            self.window.shelf.clearSelection()
            self.prepare().launch_button.click()
            self.finish()
            self.main.save_report_button.click()
        recaps = {path.stem: load_report(path).story_text for path in self.root.rglob("Univers - *.dstl")}
        name = "Univers - Récapitulatif de série"
        self.assertEqual(recaps, {name: "histoire 1", f"{name} (2)": "histoire 2", f"{name} (3)": "histoire 3"})
        self.assertEqual(questions, [])
        self.assertEqual(len([book for book in self.library.books() if book.is_series]), 3)

    def test_failure_then_resume(self):
        client = self.use_gemini(batch_reply(1), httpx.ConnectError("x"))
        self.open_library(12)
        self.prepare().launch_button.click()
        self.finish()
        main = self.main
        self.assertIn("1 sur 3", self.messages[-1][1])
        self.assertEqual(main.cover_wheel._stamp[0], tr("main_window.cover_to_resume"))
        self.assertEqual(main.steps_bar.segment_states(), ["done", "failed", "pending"])
        (state,) = generation_resume.load_all_resume_states(self.settings_dir)
        dialog = main_window.PendingResumesDialog([state])
        self.assertIn("1 requête faite sur 3", dialog.list_widget.item(0).text())
        main.remove_file_button.click()
        self.assertIsNone(main.selected_series)
        self.assertTrue(main.cover_wheel.isHidden())
        # Une génération terminée n'empêche pas la fenêtre de resservir.
        self.assertTrue(main._is_empty_state())
        with mock.patch.object(main.worker, "isRunning", lambda: True):
            self.assertFalse(main._is_empty_state())
        # Fiches disparues entre-temps : la reprise a gardé leur texte.
        for path in self.root.rglob("tome*.dstl"):
            path.unlink()
        main._refresh_pending_resumes_button()

        def resume(dialog):
            dialog.resume_button.click()
            return dialog.result()

        self.patch(main_window.PendingResumesDialog, "exec_", resume)
        main.pending_resumes_button.click()
        self.assertIn("Univers", main.file_label.text())
        client.replies += [batch_reply(2), full_reply()]
        main.summarize_button.click()
        self.finish()
        self.assertEqual(main.last_result.story_text, "histoire 1\nhistoire 2")
        self.assertEqual(client.sent, 4)

    def test_same_series_launched_again_keeps_its_requests(self):
        client = self.use_gemini(batch_reply(1), httpx.ConnectError("x"), batch_reply(2), full_reply())
        self.open_library(12)
        for _ in range(2):
            self.prepare().launch_button.click()
            self.finish()
        self.assertEqual((client.sent, self.main.last_result.story_text), (4, "histoire 1\nhistoire 2"))

    def test_modified_prompt_asks_before_resuming(self):
        prompt = gemini_client.default_prompt_templates("fr")["series_batch"]
        client = self.use_gemini(batch_reply(1), httpx.ConnectError("x"))
        self.open_library(12)
        self.prepare().launch_button.click()
        self.finish()
        prompts_store.save_custom_prompts("fr", {"series_batch": prompt + "NOUVEAU"}, "p1")
        questions = self.answer_question("Annuler")
        series = self.prepare()
        series.launch_button.click()
        self.assertIn("1 requête sur 3", questions[0])
        self.assertIn("tout le récapitulatif sera fait", questions[0])
        self.assertEqual((client.sent, self.main.series_windows), (2, [series]))
        (state,) = generation_resume.load_all_resume_states(self.settings_dir)
        self.assertEqual(state.batches_done, 1)
        # Même si la première requête échoue, la préparation est gardée.
        client.replies.append(httpx.ConnectError("x"))
        questions = self.answer_question("Tout recommencer")
        series.launch_button.click()
        self.finish()
        (state,) = generation_resume.load_all_resume_states(self.settings_dir)
        self.assertEqual((state.batches_done, state.series["parts"], len(state.series["books"])), (0, [], 12))
        client.replies += [batch_reply(3), batch_reply(4), full_reply()]
        self.main.summarize_button.click()
        self.finish()
        self.assertEqual(len(questions), 1)
        self.assertEqual(self.main.last_result.story_text, "histoire 3\nhistoire 4")
        self.assertTrue(all("NOUVEAU" in text for text in client.prompts[2:5]))

    def test_first_request_failure_keeps_the_preparation(self):
        client = self.use_gemini(httpx.ConnectError("x"), full_reply())
        self.open_library(3)
        series = self.prepare()
        series.name_input.setText("Nom corrigé")
        series.entries.reverse()
        series._show_entries()
        self.assertTrue(wait_until(lambda: series.launch_button.isEnabled()))
        series.launch_button.click()
        # Déjà gardée pendant la première requête, en cas de plantage.
        self.assertTrue(wait_until(lambda: generation_resume.load_all_resume_states(self.settings_dir)))
        self.finish()
        self.assertIn("La préparation de la série", self.messages[-1][1])
        main = self.main
        self.assertEqual(main.cover_wheel._stamp[0], tr("main_window.cover_to_resume"))
        main.remove_file_button.click()
        (state,) = generation_resume.load_all_resume_states(self.settings_dir)
        dialog = main_window.PendingResumesDialog([state])
        self.assertIn("« Nom corrigé » : préparé, aucune requête faite sur 1", dialog.list_widget.item(0).text())
        self.assertTrue(main._on_series_selected(state))
        main.summarize_button.click()
        self.finish()
        self.assertEqual(main.last_result.series_name, "Nom corrigé")
        self.assertEqual([book.title for book in main.last_result.books], ["Livre 3", "Livre 2", "Livre 1"])
        self.assertEqual(client.sent, 2)

    def test_refused_launch_never_erases_a_finished_recap(self):
        self.use_gemini(full_reply())
        self.open_library(3)
        self.prepare().launch_button.click()
        self.finish()
        main = self.main
        series = self.prepare()
        (before,) = generation_resume.load_all_resume_states(self.settings_dir)
        main.drop_zone.set_busy(True)
        self.patch(main, "_show_series_message", lambda *args: None)
        self.patch(main_window, "route_series_to_free_instance", lambda _hash: False)
        self.patch(instance_lock, "count_alive_instances", lambda: 4)
        series.launch_button.click()
        self.assertEqual(main.series_windows, [series])  # refusé : rien à refaire
        (after,) = generation_resume.load_all_resume_states(self.settings_dir)
        self.assertEqual(after.report_json, before.report_json)
        main.drop_zone.set_busy(False)

    def test_unsaved_recap_is_recovered_after_a_crash(self):
        self.use_gemini(full_reply())
        self.open_library(3)
        self.prepare().launch_button.click()
        self.finish()
        (state,) = generation_resume.load_all_resume_states(self.settings_dir)
        instance_lock.release_book_lock(state.book_hash)
        other = self.open_main_window()
        dialog = main_window.PendingResumesDialog([state])
        self.assertIn("terminé mais pas sauvegardé", dialog.list_widget.item(0).text())
        self.assertTrue(other._on_series_selected(state))
        self.assertEqual(other.last_result.essentials_text, "essentiel")
        self.assertEqual(Path(other.last_result.folder), self.root / "Univers")
        self.assertEqual(other.last_result.group_id, self.library.groups()[0].id)
        other._discard_draft()

    def test_busy_window_passes_the_series_on(self):
        self.use_gemini(full_reply())
        self.open_library(3)
        main = self.main
        main.drop_zone.set_busy(True)
        shown, launched = [], []
        self.patch(main, "_show_series_message", lambda title, text: shown.append(text))
        self.patch(main, "_launch_instance", lambda *args: launched.append(args))
        for routed, alive, free, message in (
            (False, 4, True, "too_many_windows"), (False, 2, False, "no_free_profile"),
            (False, 2, True, None), (True, 4, False, None),
        ):
            with self.subTest(message, routed=routed), mock.patch.object(
                main_window, "route_series_to_free_instance", lambda _hash: routed
            ), mock.patch.object(instance_lock, "count_alive_instances", lambda: alive), mock.patch.object(
                main, "_has_free_profile", lambda: free
            ):
                shown.clear()
                launched.clear()
                self.prepare().launch_button.click()
                self.assertEqual(len(main.series_windows), 1 if message else 0)
                if message:
                    main.series_windows[0].close()
                self.assertEqual(len(shown), 1 if message else 0)
                if message:
                    self.assertEqual(shown[0], tr(f"series.{message}_message", max_instances=4))
                self.assertEqual(len(launched), 0 if message or routed else 1)
                # Rien ne traîne dans les reprises en attente après un refus.
                states = generation_resume.load_all_resume_states(self.settings_dir)
                self.assertEqual(len(states), 0 if message else 1)
        self.assertFalse(main._has_free_profile())
        add_profile("p2")
        self.assertTrue(main._has_free_profile())
        # Côté fenêtre qui reçoit la série.
        (state,) = generation_resume.load_all_resume_states(self.settings_dir)
        main.drop_zone.set_busy(False)
        main._start_saved_series(state.book_hash)
        self.finish()
        self.assertEqual(main.last_result.series_name, "Univers")

    def test_closing_during_a_recap(self):
        self.open_library(2)
        self.main.worker = mock.Mock(spec=series_generation.SeriesWorker)
        self.main.worker.isRunning.return_value = True
        questions = self.answer_question(tr("series.abort_stay_button"))
        self.assertFalse(self.main.close())
        self.assertEqual(questions, [tr("series.abort_message")])

    def test_subgroup_name_and_menus(self):
        self.use_gemini()
        window = self.open_library(3)
        group = self.library.groups()[0]
        subgroup = self.library.create_group("Cycle 7", group.id)
        self.library.add_to_group([book.id for book in self.library.books()[:2]], subgroup)
        window.reload()
        choices = []

        def click(menu, *_args):
            choices.extend(action.text() for action in menu.actions())
            next(action for action in menu.actions() if action.text() == tr("library.series_action")).trigger()

        self.patch(QMenu, "exec_", click)
        (item,) = window.group_list.findItems("Cycle 7", Qt.MatchStartsWith | Qt.MatchRecursive)
        window._on_group_menu(window.group_list.visualItemRect(item).center())
        series = self.main.series_windows[-1]
        self.assertEqual((series.name_input.text(), len(series.entries)), ("Univers - Cycle 7", 2))
        window.shelf.item(2).setSelected(True)
        window._on_book_menu(window.shelf.visualItemRect(window.shelf.item(2)).center())
        self.assertEqual(self.order(self.main.series_windows[-1]), ["Livre 3"])

    def test_language_change(self):
        self.use_gemini()
        self.open_library(2)
        series = self.prepare()
        self.addCleanup(i18n.set_language, "fr")
        i18n.set_language("en")
        self.main.retranslate_ui()
        self.assertEqual(series.launch_button.text(), "Start the recap")
        self.assertTrue(wait_until(lambda: series._batches))
        self.assertIn("DETAILED SUMMARY", series._counted[series.entries[0].path][1])


class SeriesPromptsTests(SeriesTestCase):
    def test_book_and_series_prompts_are_never_shown_together(self):
        dialog = main_window.PromptsDialog(profile_id="p1")
        book, series = dialog.choice_buttons
        self.assertTrue(book.isChecked())
        edits = dialog._text_edits
        self.assertEqual(
            (edits["full_report"].isVisibleTo(dialog), edits["series_full"].isVisibleTo(dialog)), (True, False)
        )
        series.click()
        self.assertFalse(book.isChecked())
        self.assertEqual(
            (edits["full_report"].isVisibleTo(dialog), edits["series_full"].isVisibleTo(dialog)), (False, True)
        )
        edits["series_batch"].setPlainText("perso")
        self.assertTrue(dialog._save_button.isEnabled())
        self.assertEqual(dialog.prompts()["series_batch"], "perso")
