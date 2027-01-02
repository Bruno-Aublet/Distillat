"""Bibliothèque : son fichier, ses groupes, sa fenêtre."""
import io
import json
import os
import re
import shutil
import sqlite3
from pathlib import Path
from unittest import mock

from tests.support import APP, DistillatTestCase, wait_until

from PIL import Image
from PyQt5.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PyQt5.QtGui import QColor, QDropEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QDialog, QFileDialog, QInputDialog, QMenu, QMessageBox

from app import config, instance_lock, library, library_window, main_window
from app.book_report import BookReport
from app.i18n import tr
from app.library import Library, LibraryError, find_reports, read_report


def _cover(width=300, height=800):
    output = io.BytesIO()
    Image.new("RGB", (width, height), "navy").save(output, "PNG")
    return output.getvalue()


class LibraryTestCase(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.work_dir / "Mes fiches"
        self.library = Library()

    def write(self, name, title="Titre", author="Auteur", text="texte", cover=None):
        """Crée une fiche fictive. `name` : chemin relatif au dossier de test."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        BookReport(title, author, text, cover_image=cover).save(path)
        return path

    def scan(self, *paths):
        return self.library.sort_reports([read_report(path, self.library.known_fingerprints()) for path in paths])

    def add_folder(self, folder=None):
        folder = folder or self.root
        found = self.scan(*find_reports([str(folder)]))
        return self.library.add(found.new + found.removed_before, [str(folder)])

    def content(self):
        """{groupe (None : sans groupe) : titres}, groupes vides compris. Un
        sous-groupe est nommé « groupe/sous-groupe »."""
        names = {}
        for group in self.library.groups():
            names[group.id] = f"{names[group.parent_id]}/{group.name}" if group.parent_id else group.name
        result = {name: [] for name in names.values()}
        for book in self.library.books():
            for name in [names[group_id] for group_id in book.group_ids] or [None]:
                result.setdefault(name, []).append(book.title)
        return result

    def group_id(self, name):
        return next(group.id for group in self.library.groups() if group.name == name)

    def book_id(self, title):
        return next(book.id for book in self.library.books() if book.title == title)


class LibraryFileTests(LibraryTestCase):
    def test_groups_come_from_folders_then_authors(self):
        self.write("Univers/a.dstl", "A", "Auteur 1")
        self.write("Univers/b.dstl", "B", "Auteur 2")
        self.write("c.dstl", "C", "Auteur 1")
        self.write("d.dstl", "D", "")
        self.add_folder()
        self.assertEqual(self.content(), {"Univers": ["A", "B"], "Auteur 1": ["C"], None: ["D"]})
        self.assertEqual([group.name for group in self.library.groups()], ["Auteur 1", "Univers"])

    def test_default_reports_folder_is_not_a_group(self):
        for name, title in (("a.dstl", "A"), ("Univers/b.dstl", "B")):
            path = config.get_reports_dir() / name
            path.parent.mkdir(exist_ok=True)
            self.addCleanup(path.unlink)
            BookReport(title, "Auteur", "x").save(path)
            self.library.add([read_report(path)])
        self.assertEqual(self.content(), {"Auteur": ["A"], "Univers": ["B"]})

    def test_books_are_in_explorer_order(self):
        for number in (10, 2, 1):
            self.write(f"Saga {number}.dstl", str(number))
        self.add_folder()
        self.assertEqual([book.title for book in self.library.books()], ["1", "2", "10"])

    def test_the_library_does_not_depend_on_the_reports(self):
        self.write("a.dstl", "A", cover=_cover())
        self.add_folder()
        shutil.rmtree(self.root)
        (book,) = Library().books()
        self.assertEqual((book.title, book.author), ("A", "Auteur"))
        self.assertEqual(Image.open(io.BytesIO(self.library.cover(book.id))).size, (150, 400))
        self.assertEqual(self.scan(), library.SortedReports())
        self.assertEqual(len(self.library.books()), 1)

    def test_identical_reports_are_shown_once_and_different_ones_all(self):
        original = self.write("a.dstl", "A")
        (self.root / "Clé").mkdir()
        shutil.copy(original, self.root / "Clé" / "a.dstl")
        self.write("a bis.dstl", "A", text="autre version")
        self.add_folder()
        self.assertEqual([book.filename for book in self.library.books()], ["a bis.dstl", "a.dstl"])
        self.assertEqual(self.add_folder(), [])
        self.add_folder(self.root / "Clé")
        self.assertEqual(len(self.library.books()), 2)

    def test_moved_report_is_found_again(self):
        path = self.write("a.dstl", "A")
        self.add_folder()
        target = self.root / "Ailleurs" / "nouveau nom.dstl"
        target.parent.mkdir()
        path.rename(target)
        found = self.scan(target)
        self.assertEqual((len(found.moved), found.new), (1, []))
        (book,) = self.library.books()
        self.assertEqual(Path(book.path), target)

    def test_removed_book_stays_removed_even_through_its_copy(self):
        original = self.write("a.dstl", "A")
        (self.root / "Clé").mkdir()
        shutil.copy(original, self.root / "Clé" / "a.dstl")
        self.write("b.dstl", "B")
        self.add_folder()
        self.library.add_to_group([self.book_id("A")], self.library.create_group("Choisi"))
        self.library.remove_books([self.book_id("A")])
        self.assertTrue(original.exists())
        self.write("c.dstl", "C")
        found = self.scan(*find_reports([str(self.root)]))
        self.assertEqual([report.title for report in found.new], ["C"])
        self.assertEqual([Path(report.path) for report in found.removed_before], [original])
        # Remise exprès, elle revient dans les groupes où elle était.
        self.library.add(found.removed_before)
        self.assertEqual((self.content()["Choisi"], self.content()["Auteur"]), (["A"], ["A", "B"]))

    def test_removing_a_folder_never_touches_the_files(self):
        self.write("a.dstl", "A")
        other = self.write("../Mes fiches bis/b.dstl", "B")
        self.add_folder()
        self.add_folder(other.parent)
        self.library.remove_folder(str(self.root))
        self.assertEqual([book.title for book in self.library.books()], ["B"])
        self.assertEqual([Path(folder) for folder in self.library.folders()], [Path(os.path.abspath(other.parent))])
        self.assertTrue((self.root / "a.dstl").exists())
        self.library.undo()
        self.assertEqual((len(self.library.books()), len(self.library.folders())), (2, 2))

    def test_deleted_groups(self):
        self.write("Univers/a.dstl", "A", "Auteur 1")
        self.write("b.dstl", "B", "Auteur 2")
        self.add_folder()
        mine = self.library.create_group("À moi")
        self.library.add_to_group([self.book_id("A"), self.book_id("B")], mine)
        self.assertEqual(self.content(), {"À moi": ["A", "B"], "Auteur 2": ["B"], "Univers": ["A"]})
        # Les livres restent dans leurs autres groupes.
        self.library.delete_group(self.group_id("Auteur 2"))
        self.assertEqual(self.content(), {"À moi": ["A", "B"], "Univers": ["A"]})
        self.library.delete_group(mine)
        self.assertEqual(self.content(), {"Univers": ["A"], None: ["B"]})
        self.library.delete_group(self.group_id("Univers"))
        self.assertEqual(self.content(), {None: ["A", "B"]})
        # Un groupe supprimé ne revient pas tout seul.
        self.write("Univers/c.dstl", "C")
        self.add_folder()
        self.assertEqual(self.content(), {None: ["A", "B", "C"]})

    def test_subgroups_come_from_nested_folders(self):
        for name in ("Saga/a", "Saga/Cycle 7/b", "Autre/Cycle 7/c", "Saga/Partie/Cycle 8/d"):
            self.write(f"{name}.dstl", name[-1].upper())
        self.add_folder()
        self.assertEqual(
            self.content(), {"Saga": ["A"], "Saga/Cycle 7": ["B"], "Saga/Cycle 8": ["D"], "Autre": [], "Autre/Cycle 7": ["C"]}
        )
        counts = [(group.name, group.book_count) for group in self.library.groups()]
        self.assertEqual(counts, [("Autre", 1), ("Cycle 7", 1), ("Saga", 3), ("Cycle 7", 1), ("Cycle 8", 1)])
        saga, other = self.group_id("Saga"), self.group_id("Autre")
        self.assertTrue(self.library.is_group_name_used("cycle 8", saga))
        self.assertFalse(self.library.is_group_name_used("cycle 8", other))
        self.assertFalse(self.library.is_group_name_used("cycle 8"))

    def test_a_book_can_be_in_several_groups(self):
        for name in ("Saga/a", "Saga/Cycle 7/b", "Autre/c"):
            self.write(f"{name}.dstl", name[-1].upper())
        self.add_folder()
        cycle_7, other = self.group_id("Cycle 7"), self.group_id("Autre")
        cycle_8 = self.library.create_group("Cycle 8", self.group_id("Saga"))
        books = [self.book_id("B"), self.book_id("C")]
        self.assertEqual(self.library.add_to_group(books, cycle_8), 2)
        self.assertEqual(self.library.add_to_group(books, cycle_8), 0)
        self.assertEqual(self.library.add_to_group(books, other), 1)
        self.assertEqual(
            self.content(),
            {"Saga": ["A"], "Saga/Cycle 7": ["B"], "Saga/Cycle 8": ["B", "C"], "Autre": ["B", "C"]},
        )
        self.assertEqual(len(self.library.books()), 3)
        counts = {group.name: group.book_count for group in self.library.groups()}
        self.assertEqual(counts, {"Saga": 3, "Cycle 7": 1, "Cycle 8": 2, "Autre": 2})
        # Sorti de son dernier sous-groupe, un livre reste dans le groupe.
        self.library.remove_from_group([self.book_id("B")], cycle_7)
        self.assertEqual(self.content()["Saga"], ["A"])
        self.library.remove_from_group([self.book_id("B")], cycle_8)
        self.assertEqual(self.content()["Saga"], ["A", "B"])
        # Enlever du groupe principal enlève aussi de ses sous-groupes.
        self.library.remove_from_group(books, self.group_id("Saga"))
        self.assertEqual(self.content(), {"Saga": ["A"], "Saga/Cycle 7": [], "Saga/Cycle 8": [], "Autre": ["B", "C"]})

    def test_library_with_one_group_per_book_is_converted(self):
        self.write("Univers/a.dstl", "A", cover=_cover())
        self.write("b.dstl", "B", "")
        self.write("Supprimé/c.dstl", "C")
        self.add_folder()
        before, covers = self.content(), [self.library.cover(book.id) for book in self.library.books()]
        # Revient au format précédent.
        connection = sqlite3.connect(self.library.path)
        connection.executescript(
            "ALTER TABLE books ADD COLUMN group_id INTEGER; ALTER TABLE books ADD COLUMN home_group_id INTEGER;"
            "UPDATE books SET group_id = (SELECT group_id FROM memberships WHERE book_id = books.id);"
            "DROP TABLE memberships; DROP TABLE series; UPDATE groups SET deleted = 1 WHERE name = 'Supprimé'; PRAGMA user_version = 1;"
        )
        connection.close()
        converted = Library()
        del before["Supprimé"]
        before[None] = ["B", "C"]
        self.assertEqual(self.content(), before)
        self.assertEqual([converted.cover(book.id) for book in converted.books()], covers)
        self.assertEqual([Path(folder) for folder in converted.folders()], [self.root])
        self.add_folder()
        self.assertEqual(len(converted.books()), 3)

    def test_deleted_subgroups(self):
        self.write("Saga/a.dstl", "A")
        self.write("Saga/Cycle 7/b.dstl", "B")
        self.add_folder()
        before = self.content()
        self.library.delete_group(self.group_id("Cycle 7"))
        self.assertEqual(self.content(), {"Saga": ["A", "B"]})
        self.write("Saga/Cycle 7/c.dstl", "C")
        self.add_folder()
        self.assertEqual(self.content(), {"Saga": ["A", "B", "C"]})
        for _ in range(2):
            self.library.undo()
        self.assertEqual(self.content(), before)
        # Le groupe principal emporte ses sous-groupes, et tout revient d'un coup.
        self.library.delete_group(self.group_id("Saga"))
        self.assertEqual(self.content(), {None: ["A", "B"]})
        self.library.undo()
        self.assertEqual(self.content(), before)
        self.library.redo()
        self.add_folder()
        self.assertEqual(self.content(), {None: ["A", "B", "C"]})

    def test_renamed_group_still_receives_its_folder(self):
        self.write("Univers/a.dstl", "A")
        self.add_folder()
        self.library.rename_group(self.group_id("Univers"), "Autre nom")
        self.write("Univers/b.dstl", "B")
        self.add_folder()
        self.assertEqual(self.content(), {"Autre nom": ["A", "B"]})
        self.assertTrue(self.library.is_group_name_used("autre NOM"))

    def test_undo_and_redo_every_action(self):
        path = self.write("Univers/a.dstl", "A", cover=_cover())
        self.write("b.dstl", "B")
        steps = [
            self.add_folder,
            lambda: self.library.create_group("Nouveau"),
            lambda: self.library.add_to_group([self.book_id("A")], self.group_id("Nouveau")),
            lambda: self.library.rename_group(self.group_id("Nouveau"), "Renommé"),
            lambda: self.library.remove_from_group([self.book_id("B")], self.group_id("Auteur")),
            lambda: self.library.delete_group(self.group_id("Renommé")),
            lambda: self.library.remove_books([self.book_id("A")]),
            lambda: self.library.remove_folder(str(self.root)),
        ]
        states = [(self.content(), self.library.folders())]
        for step in steps:
            step()
            states.append((self.content(), self.library.folders()))
        for _ in range(2):
            for state in reversed(states[:-1]):
                self.library.undo()
                self.assertEqual((self.content(), self.library.folders()), state)
            self.assertFalse(self.library.can_undo())
            for state in states[1:]:
                self.library.redo()
                self.assertEqual((self.content(), self.library.folders()), state)
            self.assertFalse(self.library.can_redo())
        self.library.undo()
        self.library.undo()
        self.assertIsNotNone(self.library.cover(self.book_id("A")))
        # Une nouvelle action efface ce qui pouvait être refait, et rien ne
        # survit à la fermeture de Distillat.
        self.library.create_group("Autre")
        self.assertFalse(self.library.can_redo())
        self.assertFalse(Library().can_undo())
        self.assertTrue(path.exists())

    def test_undoing_an_addition_makes_the_report_new_again(self):
        path = self.write("a.dstl", "A")
        self.add_folder()
        self.library.undo()
        self.assertEqual(len(self.scan(path).new), 1)

    def test_damaged_reports_and_damaged_library(self):
        for name, content in (("a", "{"), ("b", "[]"), ("c", '{"x": 1}'), ("d", "\udcff")):
            path = self.root / f"{name}.dstl"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(content.encode("utf-8", "surrogateescape"))
            with self.subTest(name), self.assertRaises(ValueError):
                read_report(path)
        data = json.loads(BookReport("", None, "x").to_json())
        data["cover_image_base64"] = "!"
        path = self.root / "sans titre.dstl"
        path.write_text(json.dumps(data), encoding="utf-8")
        report = read_report(path)
        self.assertEqual((report.title, report.author, report.cover), ("sans titre", "", None))
        self.library.path.parent.mkdir(parents=True)
        self.library.path.write_bytes(b"abime" * 500)
        with self.assertRaises(LibraryError):
            self.library.books()
        self.assertEqual(self.library.path.read_bytes(), b"abime" * 500)

    def test_interrupted_change_leaves_the_library_intact(self):
        self.write("a.dstl", "A")
        self.write("b.dstl", "B")
        self.add_folder()
        with self.assertRaises(LibraryError), mock.patch.object(
            library, "_update", side_effect=[None, sqlite3.OperationalError("disque plein")]
        ):
            self.library.remove_books([1, 2])
        self.assertEqual(len(self.library.books()), 2)


class LibraryWindowTests(LibraryTestCase):
    def open_library(self, first_opening=False):
        if not first_opening:
            self.library.set_first_opening_done()
        self.main = self.open_main_window()
        self.main._on_library_clicked()
        self.window = self.main.library_window
        return self.window

    def titles(self):
        shelf = self.window.shelf
        return [shelf.item(row).data(library_window._BOOK_ROLE).title for row in range(shelf.count())]

    def group_item(self, text):
        """Groupe de ce nom, sans son nombre de livres ; « (vide) » compris."""
        (item,) = self.group_items(text)
        return item

    def group_items(self, text):
        pattern = f"^{re.escape(text)}( \\(\\d+\\))?$"
        return self.window.group_list.findItems(pattern, Qt.MatchRegularExpression | Qt.MatchRecursive)

    def select_group(self, text):
        self.window.group_list.setCurrentItem(self.group_item(text))

    def wait_scan(self):
        self.assertTrue(wait_until(lambda: self.window._scan is None))

    def choose_in_menu(self, show, text):
        """Clique sur cette action du menu affiché par `show`. Retourne tous
        les choix du menu."""
        choices = []

        def click(menu, *_args):
            choices.extend(action.text() for action in menu.actions())
            for action in menu.actions():
                if action.text() == text:
                    action.trigger()

        with mock.patch.object(QMenu, "exec_", click):
            show()
        return choices

    def book_menu(self, title, action=None):
        row = self.titles().index(title)
        self.window.shelf.item(row).setSelected(True)
        center = self.window.shelf.visualItemRect(self.window.shelf.item(row)).center()
        return self.choose_in_menu(lambda: self.window._on_book_menu(center), action)

    def group_menu(self, text, action=None):
        center = self.window.group_list.visualItemRect(self.group_item(text)).center()
        return self.choose_in_menu(lambda: self.window._on_group_menu(center), action)

    def type_group_names(self, *names):
        names = list(names)

        def type_name(dialog):
            dialog.setTextValue(names.pop(0))
            return QDialog.Accepted

        self.patch(QInputDialog, "exec_", type_name)

    def drop(self, widget, position, mime_data):
        event = QDropEvent(QPointF(position), Qt.CopyAction | Qt.MoveAction, mime_data, Qt.LeftButton, Qt.NoModifier)
        event.ignore()
        widget.dragEnterEvent(event)
        accepted = event.isAccepted()
        if accepted:
            if widget is self.window.group_list:
                widget.dragMoveEvent(event)
            widget.dropEvent(event)
            APP.processEvents()
        return accepted

    def drop_files(self, *paths):
        mime_data = QMimeData()
        mime_data.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        accepted = self.drop(self.window, QPoint(5, 5), mime_data)
        if accepted:
            self.wait_scan()
        return accepted

    def test_first_opening_asks_for_the_folder_once(self):
        self.write("a.dstl", "A")
        self.patch(QFileDialog, "getExistingDirectory", lambda *args: str(self.root))
        questions = self.answer_question(tr("library.choose_folder_button"))
        self.open_library(first_opening=True)
        self.wait_scan()
        self.assertEqual((len(questions), self.titles()), (1, ["A"]))
        self.window.close()
        self.assertIsNone(self.main.library_window)
        self.main._on_library_clicked()
        self.assertEqual(len(questions), 1)

    def test_first_opening_can_be_skipped(self):
        self.answer_question(tr("library.skip_button"))
        self.open_library(first_opening=True)
        self.assertEqual(self.titles(), [])
        self.assertFalse(self.library.is_first_opening())

    def test_second_click_does_not_open_another_window(self):
        window = self.open_library()
        self.main._on_library_clicked()
        self.assertIs(self.main.library_window, window)
        self.main.close()
        self.assertFalse(window.isVisible())

    def test_groups_search_and_ungrouped_filter(self):
        self.write("Univers/a.dstl", "Été", "Zoé")
        self.write("b.dstl", "B", "")
        self.add_folder()
        self.library.create_group("Nouveau")
        window = self.open_library()
        self.assertEqual(self.titles(), ["Été", "B"])
        empty = self.group_item("Nouveau (vide)")
        self.assertTrue(empty.font(0).italic())
        self.assertFalse(self.group_item("Univers").font(0).italic())
        self.select_group("Nouveau (vide)")
        self.assertEqual(self.titles(), [])
        self.assertTrue(window.loose_checkbox.isHidden())
        self.select_group("Univers")
        self.assertEqual(self.titles(), ["Été"])
        self.select_group("Tous les livres")
        self.assertIn("(1)", window.loose_checkbox.text())
        window.loose_checkbox.setChecked(True)
        self.assertEqual(self.titles(), ["B"])
        window.loose_checkbox.setChecked(False)
        for text, expected in (("ete", ["Été"]), ("zoe", ["Été"]), ("b.dstl", ["B"]), ("rien", [])):
            with self.subTest(text):
                window.search_input.setText(text)
                self.assertEqual(self.titles(), expected)

    def test_create_rename_and_delete_a_group(self):
        self.write("Univers/a.dstl", "A")
        self.add_folder()
        messages = self.record_messages()
        window = self.open_library()
        # Noms refusés : vide, déjà pris, celui de « Tous les livres ».
        self.type_group_names(" ", "univers", "tous les livres", "Nouveau")
        window.create_group_button.click()
        self.assertEqual(len(messages), 2)
        mime_data = QMimeData()
        mime_data.setData(library_window._BOOKS_MIME_TYPE, json.dumps([self.book_id("A")]).encode())
        center = window.group_list.visualItemRect(self.group_item("Nouveau (vide)")).center()
        self.assertTrue(self.drop(window.group_list, center, mime_data))
        self.assertEqual(self.content(), {"Nouveau": ["A"], "Univers": ["A"]})
        self.assertIn("« Nouveau » : 1", window.status_label.text())
        self.type_group_names("Renommé")
        self.group_menu("Nouveau", tr("library.rename_group_action"))
        self.group_menu("Renommé", tr("library.delete_group_action"))
        self.assertEqual(self.content(), {"Univers": ["A"]})
        self.assertEqual(self.group_menu("Tous les livres"), [])
        window.undo_button.click()
        self.assertEqual(self.content(), {"Renommé": ["A"], "Univers": ["A"]})
        window.redo_button.click()
        self.assertEqual(self.content(), {"Univers": ["A"]})

    def drop_books(self, titles, item):
        mime_data = QMimeData()
        ids = [self.book_id(title) for title in titles]
        mime_data.setData(library_window._BOOKS_MIME_TYPE, json.dumps(ids).encode())
        center = self.window.group_list.visualItemRect(item).center()
        return self.drop(self.window.group_list, center, mime_data)

    def test_subgroups_in_the_window(self):
        for name in ("Saga/a", "Saga/Cycle 7/b", "Autre/c"):
            self.write(f"{name}.dstl", name[-1].upper())
        self.add_folder()
        messages = self.record_messages()
        window = self.open_library()
        self.select_group("Saga")
        self.assertEqual(self.titles(), ["A", "B"])
        self.assertEqual(window.loose_checkbox.text(), tr("library.without_subgroup_checkbox", count=1))
        window.loose_checkbox.setChecked(True)
        self.assertEqual(self.titles(), ["A"])
        self.select_group("Cycle 7")
        self.assertEqual(self.titles(), ["B"])
        self.assertTrue(window.loose_checkbox.isHidden())
        self.assertFalse(window.loose_checkbox.isChecked())
        self.select_group("Autre")
        self.assertTrue(window.loose_checkbox.isHidden())
        # Création : même nom refusé dans le même groupe, permis dans un autre.
        self.type_group_names("cycle 7", "Cycle 8")
        self.group_menu("Saga", tr("library.create_subgroup_action"))
        self.assertEqual(len(messages), 1)
        self.type_group_names("Cycle 8")
        self.group_menu("Autre", tr("library.create_subgroup_action"))
        # Un livre déposé s'ajoute, sans quitter ses autres groupes.
        (_, saga_8) = self.group_items("Cycle 8 (vide)")
        self.assertTrue(self.drop_books(["C"], saga_8))
        self.assertTrue(self.drop_books(["B"], self.group_item("Cycle 8 (vide)")))
        self.assertEqual(
            self.content(),
            {"Saga": ["A"], "Saga/Cycle 7": ["B"], "Saga/Cycle 8": ["C"], "Autre": ["C"], "Autre/Cycle 8": ["B"]},
        )
        self.select_group("Saga")
        self.assertEqual(self.titles(), ["A", "B", "C"])
        window.loose_checkbox.setChecked(True)
        self.assertEqual(self.titles(), ["A"])
        self.assertTrue(self.drop_books(["C"], self.group_item("Autre")))
        self.assertEqual(window.status_label.text(), "Déjà dans « Autre ».")
        # Enlever d'un endroit laisse le livre dans les autres.
        self.select_group("Cycle 7")
        self.book_menu("B", tr("library.remove_from_subgroup_action"))
        self.assertEqual((self.content()["Saga"], self.content()["Autre/Cycle 8"]), (["A", "B"], ["B"]))
        self.select_group("Saga")
        self.book_menu("C", tr("library.remove_from_group_action"))
        self.assertEqual((self.content()["Saga/Cycle 8"], self.content()["Autre"]), ([], ["C"]))

    def test_group_buttons_follow_the_selection(self):
        for name in ("Saga/a", "Saga/Cycle 7/b", "Autre/c"):
            self.write(f"{name}.dstl", name[-1].upper())
        self.add_folder()
        window = self.open_library()
        buttons = (window.create_subgroup_button, window.delete_group_button, window.delete_subgroup_button)
        for group, enabled, totals in (
            ("Tous les livres", (False, False, False), "Bibliothèque : 3 livres"),
            ("Saga", (True, True, False), "Saga : 2 livres   |   Bibliothèque : 3 livres"),
            ("Cycle 7", (False, False, True), "Cycle 7 : 1 livre   |   Bibliothèque : 3 livres"),
        ):
            with self.subTest(group):
                self.select_group(group)
                self.assertEqual(tuple(button.isEnabled() for button in buttons), enabled)
                self.assertEqual(window.totals_label.text(), totals)
                self.assertEqual(
                    buttons[2].toolTip(),
                    "Supprimer le sous-groupe" if enabled[2] else "Sélectionnez d'abord un sous-groupe",
                )
        window.delete_subgroup_button.click()
        self.assertEqual(window.status_label.text(), "Sous-groupe « Cycle 7 » supprimé.")
        self.assertEqual(self.content(), {"Saga": ["A", "B"], "Autre": ["C"]})
        self.select_group("Saga")
        self.type_group_names("Nouveau")
        window.create_subgroup_button.click()
        self.assertIn("Saga/Nouveau", self.content())
        self.answer_question(tr("library.delete_button"))
        window.delete_group_button.click()
        self.assertEqual(self.content(), {"Autre": ["C"], None: ["A", "B"]})
        self.assertFalse(window.delete_group_button.isEnabled())

    def test_folded_group(self):
        for name in ("Saga/a", "Saga/Cycle 7/b"):
            self.write(f"{name}.dstl", name[-1].upper())
        self.add_folder()
        window = self.open_library()
        self.assertTrue(self.group_item("Saga").isExpanded())
        # Replier un groupe dont un sous-groupe est affiché montre le groupe.
        self.select_group("Cycle 7")
        self.group_item("Saga").setExpanded(False)
        self.assertEqual(self.titles(), ["A", "B"])
        window.reload()
        self.assertFalse(self.group_item("Saga").isExpanded())

    def test_deleting_a_group_warns_about_its_subgroups(self):
        self.write("Saga/Cycle 7/b.dstl", "B")
        self.add_folder()
        self.open_library()
        questions = self.answer_question(tr("library.cancel_button"))
        self.group_menu("Saga", tr("library.delete_group_action"))
        self.assertIn("Cycle 7", questions[0])
        self.assertEqual(self.content(), {"Saga": [], "Saga/Cycle 7": ["B"]})
        questions = self.answer_question(tr("library.delete_button"))
        self.group_menu("Cycle 7", tr("library.delete_subgroup_action"))
        self.assertEqual((questions, self.content()), ([], {"Saga": ["B"]}))
        self.window.undo_button.click()
        self.group_menu("Saga", tr("library.delete_group_action"))
        self.assertEqual((len(questions), self.content()), (1, {None: ["B"]}))

    def test_remove_from_group_then_from_library(self):
        path = self.write("Univers/a.dstl", "A")
        self.add_folder()
        window = self.open_library()
        actions = [tr("library.series_action"), tr("library.remove_from_library_action")]
        self.assertEqual(self.book_menu("A"), actions)
        self.select_group("Univers")
        self.book_menu("A", tr("library.remove_from_group_action"))
        self.assertEqual(self.titles(), [])
        self.select_group("Tous les livres")
        self.assertEqual(self.titles(), ["A"])
        questions = self.answer_question(tr("library.cancel_button"))
        self.book_menu("A", tr("library.remove_from_library_action"))
        self.assertEqual((len(questions), self.titles()), (1, ["A"]))
        self.answer_question(tr("library.remove_button"))
        self.book_menu("A", tr("library.remove_from_library_action"))
        self.assertEqual(self.titles(), [])
        self.assertTrue(path.exists())
        window.undo_button.click()
        self.assertEqual(self.titles(), ["A"])

    def test_delete_key(self):
        for name in ("Saga/a", "Saga/Cycle 7/b"):
            self.write(f"{name}.dstl", name[-1].upper())
        self.add_folder()
        window = self.open_library()
        questions = self.answer_question(tr("library.cancel_button"))

        def press(group, *titles):
            self.select_group(group)
            window.shelf.clearSelection()
            for title in titles:
                window.shelf.item(self.titles().index(title)).setSelected(True)
            QTest.keyClick(window.shelf, Qt.Key_Delete)
            return window.status_label.text()

        self.assertEqual(press("Saga"), "")  # rien de sélectionné
        self.assertEqual(press("Cycle 7", "B"), "Livres enlevés de « Cycle 7 » : 1.")
        self.assertEqual(self.content(), {"Saga": ["A", "B"], "Saga/Cycle 7": []})
        self.assertEqual(press("Saga", "A", "B"), "Livres enlevés de « Saga » : 2.")
        self.assertEqual((self.content()[None], questions), (["A", "B"], []))
        press("Tous les livres", "A", "B")
        self.assertEqual((len(questions), self.titles()), (1, ["A", "B"]))
        self.answer_question(tr("library.remove_button"))
        self.assertEqual(press("Tous les livres", "A", "B"), "Livres enlevés de la bibliothèque : 2.")
        self.assertEqual(self.titles(), [])

    def test_undo_and_redo_say_what_changed(self):
        for name in ("Saga/a", "Saga/Cycle 7/b"):
            self.write(f"{name}.dstl", name[-1].upper())
        window = self.open_library()
        self.library = window.library  # l'historique à annuler est celui de la fenêtre
        self.add_folder()
        ids = {book.title: book.id for book in self.library.books()}

        def group_id(name):
            return next(group.id for group in self.library.groups() if group.name == name)

        def check(undone, redone):
            window.reload()
            for button, text in ((window.undo_button, undone), (window.redo_button, redone)):
                button.click()
                self.assertEqual(window.status_label.text(), text)

        check("Livres enlevés de la bibliothèque : 2.", "Fiches ajoutées : 2.")
        self.library.remove_from_group([ids["B"]], group_id("Cycle 7"))
        check("Livres ajoutés à « Cycle 7 » : 1.", "Livres enlevés de « Cycle 7 » : 1.")
        self.library.remove_from_group([ids["A"], ids["B"]], group_id("Saga"))
        check("Livres ajoutés à « Saga » : 2.", "Livres enlevés de « Saga » : 2.")
        self.library.add_to_group([ids["A"]], group_id("Cycle 7"))
        check("Livres enlevés de « Cycle 7 » : 1.", "Livres ajoutés à « Cycle 7 » : 1.")
        self.library.rename_group(group_id("Cycle 7"), "Cycle 8")
        check("Groupe « Cycle 8 » renommé en « Cycle 7 ».", "Groupe « Cycle 7 » renommé en « Cycle 8 ».")
        self.library.delete_group(group_id("Cycle 8"))
        check("Sous-groupe « Cycle 8 » ajouté.", "Sous-groupe « Cycle 8 » supprimé.")
        self.library.create_group("Essai", None)
        check("Groupe « Essai » supprimé.", "Groupe « Essai » ajouté.")
        self.library.remove_books([ids["A"]])
        check("Fiches ajoutées : 1.", "Livres enlevés de la bibliothèque : 1.")

    def test_both_delete_keys(self):
        self.write("a.dstl", "A")
        self.add_folder()
        window = self.open_library()
        questions = self.answer_question(tr("library.cancel_button"))
        self.select_group("Tous les livres")
        window.shelf.item(0).setSelected(True)
        for count, key in enumerate((Qt.Key_Delete, Qt.Key_Backspace), 1):
            QTest.keyClick(window.shelf, key)
            self.assertEqual(len(questions), count)

    def test_drop_reports_and_folders(self):
        messages = self.record_messages()
        first = self.write("a.dstl", "A")
        self.write("Univers/Sous/b.dstl", "B")
        self.open_library()
        self.assertTrue(self.drop_files(first))
        self.assertEqual((self.titles(), messages), (["A"], []))
        self.assertTrue(self.drop_files(first))
        self.assertIn("Déjà dans la bibliothèque : 1", messages.pop()[1])
        self.library.remove_books([self.book_id("A")])
        self.assertTrue(self.drop_files(first))
        self.assertEqual(self.titles(), ["A"])
        self.assertFalse(self.drop_files(self.root / "livre.epub", self.root / "livre.pdf"))
        self.assertTrue(self.drop_files(self.root))
        self.assertEqual(sorted(self.titles()), ["A", "B"])
        self.assertEqual([Path(folder) for folder in self.library.folders()], [self.root])
        (self.root / "abime.dstl").write_text("{", encoding="utf-8")
        self.assertTrue(self.drop_files(self.root / "abime.dstl"))
        self.assertIn("abime.dstl", messages.pop()[1])

    def test_look_for_new_reports(self):
        messages = self.record_messages()
        self.write("a.dstl", "A")
        window = self.open_library()
        window.search_reports_button.click()
        self.assertEqual(messages.pop()[1], tr("library.no_folder"))
        self.add_folder()
        window.search_reports_button.click()
        self.wait_scan()
        self.assertIn(tr("library.nothing_new"), messages.pop()[1])
        self.library.remove_books([self.book_id("A")])
        self.write("b.dstl", "B")
        offered = []

        def accept(dialog):
            items = [dialog.list_widget.item(row) for row in range(dialog.list_widget.count())]
            offered.extend((item.text(), item.checkState() == Qt.Checked) for item in items)
            return QDialog.Accepted

        self.patch(library_window._FoundReportsDialog, "exec_", accept)
        window.search_reports_button.click()
        self.wait_scan()
        self.assertEqual(offered, [("b.dstl", True), ("a.dstl   (enlevée auparavant)", False)])
        self.assertEqual(self.titles(), ["B"])

    def test_remove_a_folder(self):
        self.write("a.dstl", "A")
        self.add_folder()
        self.patch(library_window._RemoveFolderDialog, "exec_", lambda dialog: QDialog.Accepted)
        self.open_library().remove_folder_button.click()
        self.assertEqual((self.titles(), self.library.folders()), ([], []))
        self.assertEqual(self.window.status_label.text(), "Livres enlevés de la bibliothèque : 1.")

    def test_open_a_report(self):
        path = self.write("a.dstl", "A")
        self.write("b.dstl", "B")
        self.add_folder()
        window = self.open_library()
        center = window.shelf.visualItemRect(window.shelf.item(0)).center()
        QTest.mouseClick(window.shelf.viewport(), Qt.LeftButton, pos=center)
        self.assertIsNone(self.main.last_result)
        QTest.mouseDClick(window.shelf.viewport(), Qt.LeftButton, pos=center)
        self.assertEqual(self.main.last_result.book_title, "A")
        self.assertTrue(window.isVisible())
        # Fiche modifiée, pas encore sauvegardée.
        self.main._report_dirty = True
        questions = self.answer_question(tr("main_window.unsaved_report_dialog.cancel_button"))
        self.main._on_open_library_report(str(self.root / "b.dstl"))
        self.assertEqual((len(questions), self.main.last_result.book_title), (1, "A"))
        # Fichier disparu : message, et le livre reste.
        path.unlink()
        questions = self.answer_question(tr("library.close_button"))
        self.main._on_open_library_report(str(path))
        self.assertIn(str(path), questions[0])
        self.assertEqual(self.titles(), ["A", "B"])

    def test_open_a_report_during_a_generation(self):
        path = str(self.write("a.dstl", "A"))
        self.open_library()
        self.main.drop_zone.set_busy(True)
        with mock.patch.object(main_window.subprocess, "Popen") as launch:
            self.main._on_open_library_report(path)
            self.assertEqual(launch.call_args[0][0][-1], path)
            self.patch(instance_lock, "count_alive_instances", lambda: instance_lock.MAX_INSTANCES)
            questions = self.answer_question(tr("library.close_button"))
            self.main._on_open_library_report(path)
            self.assertEqual((launch.call_count, len(questions)), (1, 1))
        self.assertIsNone(self.main.last_result)

    def save_report(self, window, path):
        """Sauvegarde la fiche affichée. Retourne la phrase ajoutée au message."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self.patch(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(path), ""))
        notes = []
        self.patch(window, "_show_file_saved_message", lambda key, saved_path, note="": notes.append(note))
        self.patch(main_window, "show_information", lambda *args: notes.append(None))
        self.assertTrue(window._on_save_report_clicked())
        return notes[0]

    def display_new_report(self, window, title):
        window.last_result = BookReport(title, "Auteur", "texte")
        window._last_report_source_path = None
        window._display_book_report(window.last_result)

    def test_saved_reports_enter_the_library(self):
        window = self.open_main_window()
        self.display_new_report(window, "A")
        path = config.get_reports_dir() / "Univers" / "a.dstl"
        self.addCleanup(shutil.rmtree, path.parent)
        self.assertEqual(self.save_report(window, path), tr("library.created_note"))
        self.assertEqual(self.content(), {"Univers": ["A"]})
        self.assertTrue(self.library.is_first_opening())
        # Modifiée puis sauvegardée : mise à jour, sans changer de groupe.
        self.library.add_to_group([self.book_id("A")], self.library.create_group("Choisi"))
        window.book_title_input.setText("A corrigé")
        self.assertIsNone(self.save_report(window, path))
        self.assertEqual(self.content(), {"Choisi": ["A corrigé"], "Univers": ["A corrigé"]})
        self.display_new_report(window, "B")
        other = path.with_name("b.dstl")
        self.assertEqual(self.save_report(window, other), tr("library.added_in_group_note", group="Univers"))
        # Enlevée exprès : une nouvelle sauvegarde ne la remet pas.
        self.library.remove_books([self.book_id("B")])
        self.assertIsNone(self.save_report(window, other))
        self.assertEqual(self.content()["Univers"], ["A corrigé"])

    def test_library_failure_does_not_prevent_saving(self):
        window = self.open_main_window()
        self.display_new_report(window, "A")
        self.library.path.parent.mkdir(parents=True)
        self.library.path.write_bytes(b"abime" * 500)
        path = self.root / "a.dstl"
        note = self.save_report(window, path)
        self.assertTrue(note.startswith("Elle n'a pas pu être ajoutée"))
        self.assertTrue(path.exists())

    def test_never_saved_report_has_its_own_warning(self):
        window = self.open_main_window()
        self.display_new_report(window, "A")
        window._report_dirty = True
        questions = self.answer_question(tr("main_window.unsaved_report_dialog.never_saved_discard_button"))
        self.assertTrue(window._confirm_discard_unsaved_report())
        window._last_report_source_path = self.root / "a.dstl"
        self.answer_question(tr("main_window.unsaved_report_dialog.discard_button"))
        self.assertTrue(window._confirm_discard_unsaved_report())
        self.assertIn("entièrement perdue", questions[0])

    def test_long_titles_are_cut_after_two_lines(self):
        font = self.open_library().font()
        self.assertEqual(library_window.two_lines("Court", font, 140), ["Court"])
        lines = library_window.two_lines("Un titre vraiment interminable " * 5, font, 140)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].endswith("…"))

    def test_covers_and_missing_covers_are_drawn(self):
        self.write("a.dstl", "A", cover=_cover())
        self.write("b.dstl", "B")
        self.add_folder()
        window = self.open_library()
        image = window.shelf.viewport().grab().toImage()
        ratio = image.devicePixelRatio()
        for row, color in ((0, "#000080"), (1, "#dcdcdc")):
            cell = window.shelf.visualItemRect(window.shelf.item(row))
            x, y = cell.center().x(), cell.top() + library_window._BOARD_TOP - 12
            with self.subTest(color):
                found, expected = image.pixelColor(int(x * ratio), int(y * ratio)), QColor(color)
                for channel in ("red", "green", "blue"):
                    self.assertAlmostEqual(getattr(found, channel)(), getattr(expected, channel)(), delta=3)

    def test_language_change_updates_the_window(self):
        window = self.open_library()
        self.main.language_selector.setCurrentIndex(1)
        self.assertEqual(window.windowTitle(), "Library")
        self.assertEqual(self.main.library_button.toolTip(), "All your reports on shelves, sorted into groups")
        self.assertEqual(window.group_list.topLevelItem(0).text(0), "All books (0)")
