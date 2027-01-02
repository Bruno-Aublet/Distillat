"""Fenêtre de préparation d'un récapitulatif de série : nom de la série, livres
et leur ordre, nombre de requêtes."""
import html
import json
import os
from dataclasses import dataclass

from PyQt5.QtCore import QMimeData, QPoint, QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QDrag, QFont, QFontMetrics, QPainter, QPixmap
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from app import library_window
from app.cover_wheel import load_cover, paint_cover, paint_diagonal_stamp, paint_number
from app.i18n import current_language, tr
from app.library import Library, LibraryError
from app.series_generation import ReportCounter, batches_for, file_stamp
from app.series_recap import JobBook, SeriesJob, SeriesRecap, request_count

_POSITIONS_MIME_TYPE = "application/x-distillat-series-positions"
_COVER_WIDTH, _COVER_HEIGHT = 120, 175
_CELL_WIDTH, _CELL_HEIGHT = 152, _COVER_HEIGHT + 76
_ENTRY_ROLE = Qt.UserRole
_COUNT_DELAY_MS = 300


@dataclass(eq=False)
class SeriesEntry:
    """Livre de la série. path vide : fiche introuvable, emplacement inconnu."""

    title: str
    author: str
    path: str
    filename: str
    cover_image: bytes | None = None

    def is_missing(self) -> bool:
        return not self.path or not os.path.exists(self.path)


@dataclass
class SeriesRequest:
    """Ce que la bibliothèque demande de préparer."""

    name: str
    entries: list[SeriesEntry]
    group_id: int | None  # groupe où ranger le récapitulatif
    source_group_ids: frozenset[int]  # groupes des livres proposés par « Ajouter »
    folder: str
    previous_path: str = ""  # récapitulatif à mettre à jour


def entry_from_book(library: Library, book) -> SeriesEntry:
    try:
        cover = library.cover(book.id)
    except LibraryError:
        cover = None
    return SeriesEntry(book.title, book.author, book.path, book.filename, cover)


def entries_from_recap(library: Library, recap: SeriesRecap, recap_path: str) -> list[SeriesEntry]:
    """Livres d'un récapitulatif, retrouvés dans la bibliothèque (le fichier ne
    dit pas dans quel dossier sont les fiches) ou, sinon, à côté de lui."""
    books = [book for book in library.books() if not book.is_series]
    entries = []
    for series_book in recap.books:
        same_file = [book for book in books if book.filename.lower() == series_book.filename.lower()]
        same_title = [book for book in books if (book.title, book.author) == (series_book.title, series_book.author)]
        found = [book for book in same_file if book in same_title] or same_file or same_title
        if found:
            found.sort(key=lambda book: not os.path.exists(book.path))
            entries.append(entry_from_book(library, found[0]))
            continue
        beside = os.path.join(os.path.dirname(recap_path), series_book.filename) if series_book.filename else ""
        entries.append(
            SeriesEntry(
                series_book.title, series_book.author, beside if os.path.isfile(beside) else "",
                series_book.filename, series_book.cover_image,
            )
        )
    return entries


def moved(items: list, positions: list[int], target: int) -> list:
    """Déplace les éléments de ces positions devant l'élément `target`."""
    picked = [items[position] for position in sorted(positions)]
    before = [item for position, item in enumerate(items) if position < target and position not in positions]
    after = [item for position, item in enumerate(items) if position >= target and position not in positions]
    return before + picked + after


class _EntryDelegate(QStyledItemDelegate):
    """Couverture, titre et auteur ; avec le numéro du livre si `numbered`."""

    def __init__(self, numbered: bool, parent=None):
        super().__init__(parent)
        self._numbered = numbered
        self._pixmaps: dict[SeriesEntry, QPixmap | None] = {}

    def pixmap(self, entry: SeriesEntry) -> QPixmap | None:
        if entry not in self._pixmaps:
            pixmap = load_cover(entry.cover_image)
            if pixmap is not None:
                pixmap = pixmap.scaled(_COVER_WIDTH, _COVER_HEIGHT, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self._pixmaps[entry] = pixmap
        return self._pixmaps[entry]

    def sizeHint(self, _option, _index) -> QSize:
        return QSize(_CELL_WIDTH, _CELL_HEIGHT)

    def paint(self, painter: QPainter, option, index) -> None:
        entry, cell = index.data(_ENTRY_ROLE), option.rect
        painter.save()
        if option.state & QStyle.State_Selected:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QColor("#4a90d9"))
            painter.setBrush(QColor(74, 144, 217, 70))
            painter.drawRoundedRect(cell.adjusted(2, 2, -3, -3), 6, 6)
            painter.setRenderHint(QPainter.Antialiasing, False)
        pixmap = self.pixmap(entry)
        size = pixmap.size() if pixmap is not None else QSize(_COVER_WIDTH, _COVER_HEIGHT)
        cover = QRectF(
            cell.x() + (cell.width() - size.width()) // 2, cell.y() + 8 + _COVER_HEIGHT - size.height(),
            size.width(), size.height(),
        )
        paint_cover(painter, cover, pixmap, entry.title)
        if entry.is_missing():
            paint_diagonal_stamp(painter, cover, tr("series.missing_stamp"), "#b02a2a")
        if self._numbered:
            paint_number(painter, cover, index.row() + 1)
        left, width, top = cell.x() + 8, cell.width() - 16, cell.y() + 8 + _COVER_HEIGHT + 5
        font = QFont(option.font)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#222"))
        height = QFontMetrics(font).height()
        for line in library_window.two_lines(entry.title, font, width):
            painter.drawText(QRect(left, top, width, height), Qt.AlignHCenter, line)
            top += height
        painter.setFont(option.font)
        painter.setPen(QColor("#666"))
        author = option.fontMetrics.elidedText(entry.author, Qt.ElideRight, width)
        painter.drawText(QRect(left, top + 1, width, height), Qt.AlignHCenter, author)
        painter.restore()


class _CoverList(QListWidget):
    """Couvertures sur plusieurs lignes, à déplacer à la souris si `numbered`."""

    dropped = pyqtSignal(list, int)  # positions déplacées, position d'arrivée
    delete_pressed = pyqtSignal()

    def __init__(self, numbered: bool, parent=None):
        super().__init__(parent)
        self.setViewMode(QListView.IconMode)
        self.setMovement(QListView.Static)
        self.setResizeMode(QListView.Adjust)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.verticalScrollBar().setSingleStep(40)
        self.setGridSize(QSize(_CELL_WIDTH, _CELL_HEIGHT))
        self.setItemDelegate(_EntryDelegate(numbered, self))
        self._target: int | None = None
        if numbered:
            self.setDragEnabled(True)
            self.setAcceptDrops(True)
            self.setDragDropMode(QAbstractItemView.DragDrop)
            self.setDropIndicatorShown(False)  # remplacé par le trait bleu
            # setMovement(Static) l'interdit, et rien d'autre ne le rétablit.
            self.viewport().setAcceptDrops(True)

    def set_entries(self, entries: list[SeriesEntry], selected=()) -> None:
        position = self.verticalScrollBar().value()
        self.clear()
        for entry in entries:
            item = QListWidgetItem()
            item.setData(_ENTRY_ROLE, entry)
            lines = (f"<b>{html.escape(entry.title)}</b>", html.escape(entry.author), html.escape(entry.filename))
            item.setToolTip("<br>".join(line for line in lines if line))
            self.addItem(item)
            item.setSelected(entry in selected)
        self.doItemsLayout()
        self.verticalScrollBar().setValue(position)

    def selected_positions(self) -> list[int]:
        return sorted(self.row(item) for item in self.selectedItems())

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self.delete_pressed.emit()
        else:
            super().keyPressEvent(event)

    def startDrag(self, _actions) -> None:
        positions = self.selected_positions()
        if not positions:
            return
        mime_data = QMimeData()
        mime_data.setData(_POSITIONS_MIME_TYPE, json.dumps(positions).encode("ascii"))
        drag = QDrag(self)
        drag.setMimeData(mime_data)
        pixmap = self.itemDelegate().pixmap(self.item(positions[0]).data(_ENTRY_ROLE))
        if pixmap is not None:
            drag.setPixmap(pixmap.scaledToHeight(90, Qt.SmoothTransformation))
            drag.setHotSpot(QPoint(-12, -12))
        drag.exec_(Qt.MoveAction)
        self._set_target(None)

    def _set_target(self, target: int | None) -> None:
        if target != self._target:
            self._target = target
            self.viewport().update()

    def position_at(self, point: QPoint) -> int:
        """Place où arriverait un livre lâché ici : avant ou après la couverture
        la plus proche sur cette ligne."""
        for row in range(self.count()):
            rect = self.visualItemRect(self.item(row))
            if point.y() < rect.top() or (point.y() <= rect.bottom() and point.x() < rect.center().x()):
                return row
        return self.count()

    def dragEnterEvent(self, event) -> None:
        # Même fenêtre seulement : les positions d'une autre n'auraient pas de sens.
        if event.source() is self and event.mimeData().hasFormat(_POSITIONS_MIME_TYPE):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        # Fait défiler la liste quand on approche du haut ou du bas.
        margin, bar = 40, self.verticalScrollBar()
        if event.pos().y() < margin:
            bar.setValue(bar.value() - 15)
        elif event.pos().y() > self.viewport().height() - margin:
            bar.setValue(bar.value() + 15)
        self._set_target(self.position_at(event.pos()))
        event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:
        self._set_target(None)

    def dropEvent(self, event) -> None:
        positions = json.loads(bytes(event.mimeData().data(_POSITIONS_MIME_TYPE)).decode("ascii"))
        target = self.position_at(event.pos())
        self._set_target(None)
        event.acceptProposedAction()
        # Différé : rien ne doit modifier la liste pendant le glisser-déposer.
        QTimer.singleShot(0, lambda: self.dropped.emit(positions, target))

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._target is None or not self.count():
            return
        # Trait à l'endroit où le livre va se placer.
        if self._target < self.count():
            rect = self.visualItemRect(self.item(self._target))
            x = rect.left() + 1
        else:
            rect = self.visualItemRect(self.item(self.count() - 1))
            x = rect.right() - 1
        painter = QPainter(self.viewport())
        painter.fillRect(x - 2, rect.top() + 6, 4, _COVER_HEIGHT + 4, QColor("#1f6fd0"))
        painter.end()


class AddBooksDialog(QDialog):
    """Livres du même groupe qui ne sont pas encore dans la série."""

    def __init__(self, entries: list[SeriesEntry], parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("series.add_dialog_title"))
        self.resize(700, 520)
        layout = QVBoxLayout(self)
        intro = QLabel(tr("series.add_dialog_intro"))
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.list = _CoverList(numbered=False)
        self.list.set_entries(entries)
        layout.addWidget(self.list)
        buttons = QDialogButtonBox()
        buttons.addButton(tr("series.cancel_button"), QDialogButtonBox.RejectRole)
        self.add_button = buttons.addButton(tr("series.add_button"), QDialogButtonBox.AcceptRole)
        self.add_button.setEnabled(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.list.itemSelectionChanged.connect(lambda: self.add_button.setEnabled(bool(self.list.selectedItems())))
        self.list.itemDoubleClicked.connect(lambda _item: self.accept())

    def chosen(self) -> list[SeriesEntry]:
        return [self.list.item(position).data(_ENTRY_ROLE) for position in self.list.selected_positions()]


class SeriesWindow(QWidget):
    """Fenêtre indépendante, qui reste ouverte après le lancement. `get_access`
    donne la clé API et le modèle du profil actif (ou None), `launch` reçoit le
    SeriesJob à générer."""

    closed = pyqtSignal(object)

    def __init__(self, library: Library, request: SeriesRequest, get_access, launch):
        super().__init__()
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(860, 740)
        self.library = library
        self.request = request
        self.entries = list(request.entries)
        self._get_access = get_access
        self._launch = launch
        # Par chemin : (date et taille du fichier, texte envoyé, tokens).
        self._counted: dict[str, tuple] = {}
        self._counter: ReportCounter | None = None
        self._count_error = ""
        self._batches: list[list[int]] | None = None
        self._candidates: list = []
        self._language = current_language()
        # Un seul calcul pour plusieurs changements rapprochés.
        self._count_timer = QTimer(self)
        self._count_timer.setSingleShot(True)
        self._count_timer.setInterval(_COUNT_DELAY_MS)
        self._count_timer.timeout.connect(self._count)
        self._build_ui()
        self.retranslate()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self.title_label = QLabel()
        self.title_label.setStyleSheet("font-size: 17px; font-weight: bold;")
        self.sources_label = QLabel()
        self.sources_label.setStyleSheet("font-size: 14px;")
        self.order_label = QLabel()
        self.order_label.setStyleSheet("font-size: 14px;")
        name_row = QHBoxLayout()
        self.name_label = QLabel()
        self.name_label.setStyleSheet("font-size: 14px; font-weight: bold;")
        name_row.addWidget(self.name_label)
        self.name_input = QLineEdit(self.request.name)
        self.name_input.setStyleSheet("QLineEdit { border: 2px solid #d90000; padding: 4px; font-size: 14px; }")
        self.name_input.textChanged.connect(self._update_state)
        name_row.addWidget(self.name_input)
        self.check_name_label = QLabel()
        self.check_name_label.setStyleSheet("color: #d90000; font-weight: bold;")
        for label in (self.title_label, self.sources_label, self.order_label, self.check_name_label):
            label.setWordWrap(True)
        layout.addWidget(self.title_label)
        layout.addWidget(self.sources_label)
        layout.addWidget(self.order_label)
        layout.addSpacing(8)
        layout.addLayout(name_row)
        layout.addWidget(self.check_name_label)
        layout.addSpacing(8)

        tools = QHBoxLayout()
        self.add_button, self.remove_button = QPushButton(), QPushButton()
        self.add_button.clicked.connect(self._on_add)
        self.remove_button.clicked.connect(self._on_remove)
        tools.addWidget(self.add_button)
        tools.addWidget(self.remove_button)
        tools.addStretch()
        layout.addLayout(tools)
        self.list = _CoverList(numbered=True)
        self.list.dropped.connect(self._on_dropped)
        self.list.delete_pressed.connect(self._on_remove)
        self.list.itemSelectionChanged.connect(self._update_state)
        layout.addWidget(self.list, stretch=1)

        footer = QHBoxLayout()
        self.count_label = QLabel()
        self.count_label.setWordWrap(True)
        self.count_label.setStyleSheet("font-size: 14px;")
        footer.addWidget(self.count_label, stretch=1)
        self.retry_button = QPushButton()
        self.retry_button.clicked.connect(self._on_retry)
        self.retry_button.hide()
        footer.addWidget(self.retry_button)
        self.cancel_button = QPushButton()
        self.cancel_button.clicked.connect(self.close)
        footer.addWidget(self.cancel_button)
        self.launch_button = QPushButton()
        self.launch_button.clicked.connect(self._on_launch)
        footer.addWidget(self.launch_button)
        layout.addLayout(footer)

    def retranslate(self) -> None:
        self.setWindowTitle(tr("series.recap_name"))
        self.title_label.setText(tr("series.intro_title"))
        self.sources_label.setText(tr("series.intro_sources"))
        self.order_label.setText(tr("series.intro_order"))
        self.name_label.setText(tr("series.name_label"))
        self.check_name_label.setText(tr("series.check_name"))
        self.add_button.setText(tr("series.add_button"))
        self.remove_button.setText(tr("series.remove_button"))
        self.retry_button.setText(tr("series.retry_button"))
        self.cancel_button.setText(tr("series.cancel_button"))
        self.launch_button.setText(tr("series.launch_button"))
        if self._language != current_language():
            # Les intitulés qui accompagnent les fiches changent de langue.
            self._language = current_language()
            self._stop_counter()
            self._counted.clear()
        self._show_entries()

    # --- Livres ---

    def _show_entries(self, selected=()) -> None:
        self.list.set_entries(self.entries, selected)
        self._refresh_candidates()
        self._count_error = ""
        self._batches = None
        self._update_state()
        self._count_timer.start()

    def _refresh_candidates(self) -> None:
        """Livres du groupe qui ne sont pas encore dans la série."""
        present = {entry.path for entry in self.entries}
        try:
            self._candidates = [
                book
                for book in self.library.books()
                if not book.is_series and book.path not in present and book.group_ids & self.request.source_group_ids
            ]
        except LibraryError:
            self._candidates = []

    def _on_add(self) -> None:
        dialog = AddBooksDialog([entry_from_book(self.library, book) for book in self._candidates], self)
        if dialog.exec_() == QDialog.Accepted:
            added = dialog.chosen()
            self.entries += added
            self._show_entries(selected=added)

    def _on_remove(self) -> None:
        positions = self.list.selected_positions()
        if positions:
            self.entries = [entry for position, entry in enumerate(self.entries) if position not in positions]
            self._show_entries()

    def _on_dropped(self, positions: list[int], target: int) -> None:
        picked = [self.entries[position] for position in positions]
        self.entries = moved(self.entries, positions, target)
        self._show_entries(selected=picked)

    # --- Nombre de requêtes ---

    def _is_counted(self, entry: SeriesEntry) -> bool:
        counted = self._counted.get(entry.path)
        return counted is not None and counted[0] == file_stamp(entry.path)

    def _count(self) -> None:
        if self._counter is not None:
            return  # reprendra à la fin du calcul en cours
        self._batches = None
        if not self.entries or any(entry.is_missing() for entry in self.entries):
            self._update_state()
            return
        access = self._get_access()
        if access is None:
            self._count_error = tr("series.no_profile")
            self._update_state()
            return
        api_key, model = access
        missing = list(dict.fromkeys(entry.path for entry in self.entries if not self._is_counted(entry)))
        if missing:
            self._counter = ReportCounter(missing, api_key, model, self._language, self)
            self._counter.counted.connect(self._counted.__setitem__)
            self._counter.failed.connect(self._on_count_failed)
            self._counter.finished.connect(self._on_counter_finished)
            self._counter.start()
        else:
            self._batches = batches_for([self._counted[entry.path][2] for entry in self.entries], model)
        self._update_state()

    def _on_count_failed(self, message: str) -> None:
        self._count_error = tr("series.count_failed", error=message)

    def _on_counter_finished(self) -> None:
        self._counter = None
        if not self._count_error:
            self._count()
        self._update_state()

    def _on_retry(self) -> None:
        self._count_error = ""
        self._count()

    def _stop_counter(self) -> None:
        counter, self._counter = self._counter, None
        if counter is not None:
            for signal in (counter.counted, counter.failed, counter.finished):
                signal.disconnect()
            counter.requestInterruption()
            counter.wait()

    # --- Boutons ---

    def _blocking_reason(self) -> str:
        """Ce qui empêche de lancer, vide si tout est prêt."""
        if len(self.entries) < 2:
            return tr("series.reason_two_books")
        if not self.name_input.text().strip():
            return tr("series.reason_no_name")
        if any(entry.is_missing() for entry in self.entries):
            return tr("series.reason_missing")
        if self._count_error:
            return self._count_error
        return "" if self._batches else tr("series.reason_counting")

    def _update_state(self, *_args) -> None:
        reason = self._blocking_reason()
        self.launch_button.setEnabled(not reason)
        self.launch_button.setToolTip(html.escape(reason))
        self.add_button.setEnabled(bool(self._candidates))
        self.add_button.setToolTip("" if self._candidates else tr("series.nothing_to_add"))
        selected = bool(self.list.selectedItems())
        self.remove_button.setEnabled(selected)
        self.remove_button.setToolTip("" if selected else tr("series.select_first"))
        self.retry_button.setVisible(bool(self._count_error))
        if self._count_error:
            text = self._count_error
        elif len(self.entries) < 2:
            text = tr("series.reason_two_books")
        elif any(entry.is_missing() for entry in self.entries):
            text = tr("series.reason_missing")
        elif self._batches:
            count = request_count(len(self._batches))
            text = tr("series.request_count_one" if count == 1 else "series.request_count", count=count)
        else:
            text = tr("series.counting")
        self.count_label.setText(text)

    def _on_launch(self) -> None:
        if not all(self._is_counted(entry) for entry in self.entries):
            # Une fiche vient d'être modifiée ou déplacée : nouveau calcul.
            self._show_entries()
            return
        name = self.name_input.text().strip()
        job = SeriesJob(
            series_name=name,
            books=[
                JobBook(entry.title, entry.author, os.path.basename(entry.path), entry.cover_image, *self._counted[entry.path][1:])
                for entry in self.entries
            ],
            batches=self._batches,
            group_id=self.request.group_id,
            folder=self.request.folder or os.path.dirname(self.entries[0].path),
            # Nom corrigé : le récapitulatif aura un autre nom de fichier.
            previous_path=self.request.previous_path if name == self.request.name else "",
        )
        if self._launch(job):
            self.close()

    def changeEvent(self, event) -> None:
        # De retour dans cette fenêtre : une fiche a pu être modifiée, remise à
        # sa place ou ajoutée à la bibliothèque entre-temps.
        if event.type() == event.ActivationChange and self.isActiveWindow():
            self.list.viewport().update()
            if not all(self._is_counted(entry) for entry in self.entries):
                self._count_timer.start()
            self._refresh_candidates()
            self._update_state()
        super().changeEvent(event)

    def closeEvent(self, event) -> None:
        self._count_timer.stop()
        self._stop_counter()
        self.closed.emit(self)
        event.accept()
