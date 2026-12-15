"""Glisser-déposer d'un livre ou d'une fiche."""
from tests.support import DistillatTestCase, wait_until

from PyQt5.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PyQt5.QtGui import QDragEnterEvent, QDropEvent

from app.book_report import BookReport
from app.main_window import DropZone


class DropTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.received = []
        self.zone = DropZone(
            lambda path: self.received.append(("livre", path)), lambda path: self.received.append(("fiche", path))
        )

    def drag(self, zone, *paths):
        """Survole puis dépose ces fichiers. Retourne False si refusés."""
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        enter = QDragEnterEvent(QPoint(5, 5), Qt.CopyAction, data, Qt.LeftButton, Qt.NoModifier)
        enter.ignore()
        zone.dragEnterEvent(enter)
        if not enter.isAccepted():
            return False  # Windows n'autorise alors pas le dépôt
        zone.dropEvent(QDropEvent(QPointF(5, 5), Qt.CopyAction, data, Qt.LeftButton, Qt.NoModifier))
        return True

    def test_accepted_files(self):
        for name, kind in (
            ("a.epub", "livre"),
            ("B.PDF", "livre"),
            ("c.dstl", "fiche"),
            ("d.distillat.json", "fiche"),
        ):
            with self.subTest(name):
                self.received.clear()
                self.assertTrue(self.drag(self.zone, f"C:/x/{name}"))
                # Traité seulement après la fin du dépôt.
                self.assertEqual(self.received, [])
                wait_until(lambda: self.received, 2)
                self.assertEqual(
                    [(kind_, path.replace("\\", "/")) for kind_, path in self.received], [(kind, f"C:/x/{name}")]
                )

    def test_refused_files(self):
        for paths in (["C:/x/a.docx"], ["C:/x/a.json"], ["C:/x/dossier"], []):
            with self.subTest(paths):
                self.assertFalse(self.drag(self.zone, *paths))

    def test_nothing_is_accepted_during_a_generation(self):
        self.zone.set_busy(True)
        self.assertFalse(self.drag(self.zone, "C:/x/a.epub"))
        self.zone.set_busy(False)
        self.assertTrue(self.drag(self.zone, "C:/x/a.epub"))

    def test_drop_on_the_main_window(self):
        window = self.open_main_window()
        report = self.work_dir / "fiche.dstl"
        BookReport("Titre déposé", "A", "r", "d", [], "a").save(report)
        self.assertTrue(self.drag(window.drop_zone, report))
        wait_until(lambda: window.last_result is not None, 2)
        self.assertEqual(window.last_result.book_title, "Titre déposé")
