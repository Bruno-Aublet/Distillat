"""Fenêtre de la bibliothèque : les fiches posées comme des livres sur des
étagères, classées par groupes. Toutes les données viennent d'app/library.py."""
import html
import json
import os
from collections import OrderedDict

from PyQt5.QtCore import QMimeData, QPoint, QPointF, QRect, QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QDrag,
    QFont,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPalette,
    QPixmap,
    QTextLayout,
    QTextOption,
)
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QShortcut,
    QStyle,
    QStyledItemDelegate,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

# Module et non ses noms : main_window importe lui-même ce fichier.
from app import config, main_window, series_window
from app.i18n import tr
from app.cover_wheel import NUMBER_COLOR
from app.library import Library, LibraryError, find_reports, read_report, simplify
from app.series_recap import SeriesRecap, load_report

_BOOKS_MIME_TYPE = "application/x-distillat-books"
_ALL_BOOKS = -1  # identifiant du groupe « Tous les livres »
_ID_ROLE = Qt.UserRole
_BOOK_ROLE = Qt.UserRole + 1

# Mesures d'un emplacement de l'étagère, en pixels.
_COVER_WIDTH, _COVER_HEIGHT = 130, 190
_TOP_MARGIN = 16
_BOARD_TOP = _TOP_MARGIN + _COVER_HEIGHT
_BOARD_HEIGHT = 13
_SHADOW_HEIGHT = 9
_TEXT_TOP = _BOARD_TOP + _BOARD_HEIGHT + 7
_CELL_WIDTH, _CELL_HEIGHT = 164, _TEXT_TOP + 66

_CREAM = QColor("#fbf6ea")
_SELECTION = QColor(74, 144, 217, 70)
_MAX_CACHED_COVERS = 400
_MAX_LISTED_SUBGROUPS = 10
_UNFOLD_DELAY_MS = 700


class ScanWorker(QThread):
    """Lit les fiches hors du thread d'interface. `paths` : fiches et dossiers."""

    progress = pyqtSignal(int, int)
    done = pyqtSignal(list, list)  # fiches lues, chemins illisibles

    def __init__(self, paths: list[str], known_fingerprints, parent=None):
        super().__init__(parent)
        self._paths = paths
        self._known = known_fingerprints

    def run(self) -> None:
        files = [path for path in self._paths if not os.path.isdir(path)]
        files += find_reports([path for path in self._paths if os.path.isdir(path)])
        reports, unreadable = [], []
        for index, path in enumerate(files):
            if self.isInterruptionRequested():
                return
            try:
                reports.append(read_report(path, self._known))
            except (OSError, ValueError):
                unreadable.append(path)
            self.progress.emit(index + 1, len(files))
        self.done.emit(reports, unreadable)


class _GroupTree(QTreeWidget):
    """Groupes et sous-groupes, à gauche. On y dépose des livres venant des
    étagères."""

    books_dropped = pyqtSignal(list, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setIndentation(18)
        self.setUniformRowHeights(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(False)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self._target: QTreeWidgetItem | None = None

    def drawBranches(self, painter: QPainter, rect: QRect, index) -> None:
        """Traits reliant chaque sous-groupe à son groupe, que le style de
        Windows ne dessine plus. Flèche d'origine pour les groupes."""
        if not index.parent().isValid():
            super().drawBranches(painter, rect, index)
            return
        x, middle = rect.x() + self.indentation() // 2, rect.center().y()
        is_last = not index.sibling(index.row() + 1, 0).isValid()
        painter.save()
        painter.setPen(QColor("#9a9a9a"))
        painter.drawLine(x, rect.top(), x, middle if is_last else rect.bottom())
        painter.drawLine(x, middle, rect.right() - 2, middle)
        painter.restore()

    def _set_target(self, item: QTreeWidgetItem | None) -> None:
        if item is self._target:
            return
        if self._target is not None:
            self._target.setBackground(0, QColor(0, 0, 0, 0))
        self._target = item
        if item is not None:
            item.setBackground(0, QColor("#cfe3f8"))
            if item.childCount() and not item.isExpanded():
                # Un groupe replié s'ouvre si on reste dessus avec des livres.
                QTimer.singleShot(_UNFOLD_DELAY_MS, lambda: item is self._target and item.setExpanded(True))

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasFormat(_BOOKS_MIME_TYPE):
            event.acceptProposedAction()
        else:
            event.ignore()  # fiche venant de l'Explorateur : traitée par la fenêtre

    def dragMoveEvent(self, event) -> None:
        item = self.itemAt(event.pos())
        if item is None or item.data(0, _ID_ROLE) == _ALL_BOOKS:
            self._set_target(None)
            event.ignore()
            return
        self._set_target(item)
        event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:
        self._set_target(None)

    def dropEvent(self, event) -> None:
        target, book_ids = self._target, event.mimeData().data(_BOOKS_MIME_TYPE)
        self._set_target(None)
        if target is None or not book_ids:
            event.ignore()
            return
        event.acceptProposedAction()
        # Différé : rien ne doit modifier les listes pendant le glisser-déposer.
        group_id, ids = target.data(0, _ID_ROLE), json.loads(bytes(book_ids).decode("ascii"))
        QTimer.singleShot(0, lambda: self.books_dropped.emit(ids, group_id))


class _ShelfView(QListWidget):
    """Étagères : des planches dessinées en fond, les livres posés dessus."""

    delete_pressed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setViewMode(QListView.IconMode)
        self.setMovement(QListView.Static)
        self.setResizeMode(QListView.Adjust)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.verticalScrollBar().setSingleStep(40)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        # Après setMovement(Static), qui désactive le glisser.
        self.setDragDropMode(QAbstractItemView.DragOnly)
        self.setDragEnabled(True)
        palette = self.palette()
        palette.setColor(QPalette.Base, _CREAM)
        self.setPalette(palette)
        self.setGridSize(QSize(_CELL_WIDTH, _CELL_HEIGHT))

    def resizeEvent(self, event) -> None:
        # Les livres se répartissent sur toute la largeur de l'étagère.
        width = self.viewport().width() - 1
        columns = max(1, width // _CELL_WIDTH)
        self.setGridSize(QSize(max(_CELL_WIDTH, width // columns), _CELL_HEIGHT))
        super().resizeEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self.viewport())
        width, height = self.viewport().width(), self.viewport().height()
        top = -(self.verticalOffset() % _CELL_HEIGHT)
        while top < height:
            self._paint_board(painter, top + _BOARD_TOP, width)
            top += _CELL_HEIGHT
        painter.end()
        super().paintEvent(event)

    @staticmethod
    def _paint_board(painter: QPainter, top: int, width: int) -> None:
        shadow = QLinearGradient(0, top + _BOARD_HEIGHT, 0, top + _BOARD_HEIGHT + _SHADOW_HEIGHT)
        shadow.setColorAt(0, QColor(90, 60, 25, 75))
        shadow.setColorAt(1, QColor(90, 60, 25, 0))
        painter.fillRect(0, top + _BOARD_HEIGHT, width, _SHADOW_HEIGHT, shadow)
        wood = QLinearGradient(0, top, 0, top + _BOARD_HEIGHT)
        wood.setColorAt(0, QColor("#f0d5a8"))
        wood.setColorAt(0.25, QColor("#e3c08c"))
        wood.setColorAt(1, QColor("#cda269"))
        painter.fillRect(0, top, width, _BOARD_HEIGHT, wood)
        painter.fillRect(0, top + _BOARD_HEIGHT - 1, width, 1, QColor("#b08548"))

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self.delete_pressed.emit()
        else:
            super().keyPressEvent(event)

    def selected_ids(self) -> list[int]:
        return [item.data(_ID_ROLE) for item in self.selectedItems()]

    def startDrag(self, _actions) -> None:
        ids = self.selected_ids()
        if not ids:
            return
        mime_data = QMimeData()
        mime_data.setData(_BOOKS_MIME_TYPE, json.dumps(ids).encode("ascii"))
        drag = QDrag(self)
        drag.setMimeData(mime_data)
        delegate = self.itemDelegate()
        pixmap = delegate.cover_pixmap((self.currentItem() or self.selectedItems()[0]).data(_BOOK_ROLE))
        if pixmap is not None:
            drag.setPixmap(pixmap.scaledToHeight(90, Qt.SmoothTransformation))
            drag.setHotSpot(QPoint(-12, -12))
        drag.exec_(Qt.MoveAction | Qt.CopyAction, Qt.MoveAction)


class _BookDelegate(QStyledItemDelegate):
    """Dessine un livre : couverture posée sur la planche, titre et auteur
    en dessous."""

    def __init__(self, library: Library, parent=None):
        super().__init__(parent)
        self._library = library
        self._covers: OrderedDict[int, QPixmap | None] = OrderedDict()

    def forget_covers(self) -> None:
        self._covers.clear()

    def cover_pixmap(self, book) -> QPixmap | None:
        if book.id in self._covers:
            self._covers.move_to_end(book.id)
            return self._covers[book.id]
        try:
            data = self._library.cover(book.id)
        except LibraryError:
            data = None
        pixmap = QPixmap()
        if data and pixmap.loadFromData(data):
            pixmap = pixmap.scaled(_COVER_WIDTH, _COVER_HEIGHT, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        else:
            pixmap = None
        self._covers[book.id] = pixmap
        if len(self._covers) > _MAX_CACHED_COVERS:
            self._covers.popitem(last=False)
        return pixmap

    def sizeHint(self, _option, _index) -> QSize:
        return QSize(_CELL_WIDTH, _CELL_HEIGHT)

    def paint(self, painter: QPainter, option, index) -> None:
        book = index.data(_BOOK_ROLE)
        cell = option.rect
        painter.save()
        if option.state & QStyle.State_Selected:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QColor("#4a90d9"))
            painter.setBrush(_SELECTION)
            painter.drawRoundedRect(cell.adjusted(4, 5, -5, -5), 6, 6)
            painter.setRenderHint(QPainter.Antialiasing, False)
        pixmap = self.cover_pixmap(book)
        size = pixmap.size() if pixmap is not None else QSize(_COVER_WIDTH, _COVER_HEIGHT)
        # Le bas de la couverture touche la planche.
        frame = QRect(
            cell.x() + (cell.width() - size.width()) // 2, cell.y() + _BOARD_TOP - size.height(),
            size.width(), size.height(),
        )
        if not book.is_series:  # un éventail n'est pas un rectangle
            painter.fillRect(frame.adjusted(3, 3, 3, 0), QColor(60, 40, 20, 60))
        if pixmap is not None:
            painter.drawPixmap(frame.topLeft(), pixmap)
        else:
            painter.fillRect(frame, QColor("#dcdcdc"))
            painter.setPen(QColor("#555"))
            painter.drawText(
                frame.adjusted(8, 8, -8, -8), Qt.AlignCenter | Qt.TextWrapAnywhere | Qt.TextWordWrap, book.title
            )
        if book.is_series:
            self._paint_series_banner(painter, frame)
        else:
            painter.setPen(QColor(0, 0, 0, 90))
            painter.drawRect(frame.adjusted(0, 0, -1, -1))

        text_left, text_width = cell.x() + 10, cell.width() - 20
        font = QFont(option.font)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#3a2c1a"))
        top = cell.y() + _TEXT_TOP
        for line in two_lines(book.title, font, text_width):
            line_height = QFontMetrics(font).height()
            painter.drawText(QRect(text_left, top, text_width, line_height), Qt.AlignHCenter, line)
            top += line_height
        painter.setFont(option.font)
        painter.setPen(QColor("#6f5c42"))
        author = option.fontMetrics.elidedText(book.author, Qt.ElideRight, text_width)
        painter.drawText(QRect(text_left, top + 1, text_width, option.fontMetrics.height()), Qt.AlignHCenter, author)
        painter.restore()


    @staticmethod
    def _paint_series_banner(painter: QPainter, frame: QRect) -> None:
        text = tr("library.series_banner")
        font = QFont("Arial")
        font.setPixelSize(17)
        font.setWeight(QFont.Black)
        font.setLetterSpacing(QFont.AbsoluteSpacing, 2)
        height = 26
        banner = QRect(frame.x() + 4, frame.bottom() - height - 14, frame.width() - 8, height)
        painter.fillRect(banner, QColor(NUMBER_COLOR))
        painter.setFont(font)
        painter.setPen(QColor("white"))
        painter.drawText(banner, Qt.AlignCenter, text)


def two_lines(text: str, font: QFont, width: int) -> list[str]:
    """Découpe un texte sur deux lignes au plus, la seconde finissant par
    « … » si tout ne tient pas."""
    layout = QTextLayout(text, font)
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(option)
    layout.beginLayout()
    line = layout.createLine()
    line.setLineWidth(width)
    line.setPosition(QPointF(0, 0))
    end = line.textLength()
    layout.endLayout()
    rest = text[end:].strip()
    return [text[:end].strip()] + ([QFontMetrics(font).elidedText(rest, Qt.ElideRight, width)] if rest else [])


class _FoundReportsDialog(QDialog):
    """Fiches trouvées qui ne sont pas dans la bibliothèque, à cocher."""

    def __init__(self, new: list, removed_before: list, parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("library.search_reports_button"))
        self.resize(620, 420)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("library.found_intro")))
        self.list_widget = QListWidget()
        for reports, suffix, state in (
            (new, "", Qt.Checked),
            (removed_before, tr("library.removed_before_suffix"), Qt.Unchecked),
        ):
            for report in reports:
                item = QListWidgetItem(os.path.basename(report.path) + suffix)
                item.setToolTip(report.path)
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                item.setCheckState(state)
                item.setData(Qt.UserRole, report)
                self.list_widget.addItem(item)
        layout.addWidget(self.list_widget)
        buttons = QDialogButtonBox()
        buttons.addButton(tr("library.cancel_button"), QDialogButtonBox.RejectRole)
        self.add_button = buttons.addButton(tr("library.add_button"), QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.list_widget.itemChanged.connect(self._update_button)
        self._update_button()

    def _update_button(self, *_args) -> None:
        self.add_button.setEnabled(bool(self.checked_reports()))

    def checked_reports(self) -> list:
        items = [self.list_widget.item(row) for row in range(self.list_widget.count())]
        return [item.data(Qt.UserRole) for item in items if item.checkState() == Qt.Checked]


class _RemoveFolderDialog(QDialog):
    """Choix du dossier dont les fiches quittent la bibliothèque."""

    def __init__(self, folders: list[str], parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("library.remove_folder_button"))
        self.resize(560, 300)
        layout = QVBoxLayout(self)
        intro = QLabel(tr("library.remove_folder_intro"))
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.list_widget = QListWidget()
        self.list_widget.addItems(folders)
        self.list_widget.setCurrentRow(0)
        layout.addWidget(self.list_widget)
        buttons = QDialogButtonBox()
        buttons.addButton(tr("library.cancel_button"), QDialogButtonBox.RejectRole)
        buttons.addButton(tr("library.remove_folder_confirm_button"), QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def folder(self) -> str:
        return self.list_widget.currentItem().text()


def _describe_change(old_books, old_groups, new_books, new_groups) -> str:
    """Phrase qui résume la différence entre deux états de la bibliothèque."""
    old, new = {book.id: book for book in old_books}, {book.id: book for book in new_books}
    parts = []
    if new.keys() - old.keys():
        parts.append(tr("library.status_added", count=len(new.keys() - old.keys())))
    if old.keys() - new.keys():
        parts.append(tr("library.status_removed", count=len(old.keys() - new.keys())))
    if parts:
        return " ".join(parts)

    # Un groupe principal avant ses sous-groupes : il les résume.
    for key, groups, others in (("added", new_groups, old_groups), ("deleted", old_groups, new_groups)):
        known = {group.id for group in others}
        changed = sorted((g for g in groups if g.id not in known), key=lambda g: g.parent_id is not None)
        if changed:
            kind = "group" if changed[0].parent_id is None else "subgroup"
            return tr(f"library.status_{kind}_{key}", name=changed[0].name)
    old_names = {group.id: group.name for group in old_groups}
    for group in new_groups:
        if old_names[group.id] != group.name:
            return tr("library.status_group_renamed", old=old_names[group.id], name=group.name)

    def members(books, group):
        family = {group.id} | {g.id for g in new_groups if g.parent_id == group.id}
        return {book.id for book in books if family & book.group_ids}

    # Le groupe le plus touché ; à égalité, le sous-groupe, plus précis.
    best, text = (0, False), ""
    for group in new_groups:
        was, now = members(old_books, group), members(new_books, group)
        for key, count in (("status_grouped", len(now - was)), ("status_removed_from_group", len(was - now))):
            rank = (count, group.parent_id is not None)
            if count and rank > best:
                best, text = rank, tr(f"library.{key}", name=group.name, count=count)
    if text:
        return text
    moved = sum(old[book_id].path != book.path for book_id, book in new.items())
    return tr("library.status_moved", count=moved) if moved else ""


class LibraryWindow(QWidget):
    """Fenêtre indépendante (sans parent, sinon Windows la garderait toujours
    devant la fenêtre principale). `open_report` reçoit le chemin de la fiche à
    ouvrir, `notify_changed` est appelé après chaque modification,
    `prepare_series` reçoit le series_window.SeriesRequest à préparer."""

    closed = pyqtSignal()

    def __init__(self, library: Library, open_report, notify_changed, prepare_series):
        super().__init__()
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setAcceptDrops(True)
        self.resize(1060, 760)
        self.library = library
        self._open_report = open_report
        self._notify_changed = notify_changed
        self._prepare_series = prepare_series
        self._books: list = []
        self._groups: list = []
        self._group_id = _ALL_BOOKS
        self._folded_ids: set[int] = set()
        self._scan: ScanWorker | None = None
        self._scan_handler = None
        self._build_ui()
        self.retranslate()

    # --- Construction ---

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        self.undo_button, self.redo_button = QToolButton(), QToolButton()
        for button, icon_path, action, shortcut in (
            (self.undo_button, config.get_undo_icon_path(), self._on_undo, "Ctrl+Z"),
            (self.redo_button, config.get_redo_icon_path(), self._on_redo, "Ctrl+Y"),
        ):
            button.setIcon(QIcon(str(icon_path)))
            button.setIconSize(QSize(26, 26))
            button.setAutoRaise(True)
            button.clicked.connect(action)
            # Passer par le bouton : sans effet tant qu'il est grisé.
            QShortcut(QKeySequence(shortcut), self, button.click)
            toolbar.addWidget(button)
        toolbar.addSpacing(12)
        self.add_folder_button = QPushButton()
        self.add_folder_button.clicked.connect(self._on_add_folder)
        self.remove_folder_button = QPushButton()
        self.remove_folder_button.clicked.connect(self._on_remove_folder)
        self.search_reports_button = QPushButton()
        self.search_reports_button.clicked.connect(self._on_search_reports)
        for button in (self.add_folder_button, self.remove_folder_button, self.search_reports_button):
            toolbar.addWidget(button)
        toolbar.addStretch()
        layout.addLayout(toolbar)

        search_row = QHBoxLayout()
        self.search_label = QLabel()
        search_row.addWidget(self.search_label)
        self.search_input = QLineEdit()
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._show_books)
        search_row.addWidget(self.search_input)
        layout.addLayout(search_row)

        columns = QHBoxLayout()
        left = QVBoxLayout()
        group_grid = QGridLayout()
        group_grid.setHorizontalSpacing(4)
        self.group_label, self.subgroup_label = QLabel(), QLabel()
        self.create_group_button, self.delete_group_button = QPushButton(), QPushButton()
        self.create_subgroup_button, self.delete_subgroup_button = QPushButton(), QPushButton()
        self.create_group_button.clicked.connect(self._on_create_group)
        self.create_subgroup_button.clicked.connect(lambda: self._create_subgroup(self._group(self._group_id)))
        for button in (self.delete_group_button, self.delete_subgroup_button):
            button.clicked.connect(lambda: self._delete_group(self._group(self._group_id)))
        for row, widgets in enumerate((
            (self.group_label, self.create_group_button, self.delete_group_button),
            (self.subgroup_label, self.create_subgroup_button, self.delete_subgroup_button),
        )):
            for column, widget in enumerate(widgets):
                if column:
                    widget.setMinimumWidth(56)  # la colonne reste étroite
                group_grid.addWidget(widget, row, column)
        left.addLayout(group_grid)
        self.group_list = _GroupTree()
        self.group_list.itemCollapsed.connect(self._on_group_folded)
        self.group_list.itemExpanded.connect(lambda item: self._folded_ids.discard(item.data(0, _ID_ROLE)))
        self.group_list.currentItemChanged.connect(self._on_group_selected)
        self.group_list.customContextMenuRequested.connect(self._on_group_menu)
        self.group_list.books_dropped.connect(self._on_books_dropped)
        left.addWidget(self.group_list)
        columns.addLayout(left, stretch=1)

        right = QVBoxLayout()
        self.loose_checkbox = QCheckBox()
        self.loose_checkbox.toggled.connect(self._show_books)
        # Garde sa place quand elle est masquée : les étagères ne bougent pas.
        policy = self.loose_checkbox.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.loose_checkbox.setSizePolicy(policy)
        self.loose_checkbox.setMinimumHeight(self.create_group_button.sizeHint().height())
        series_row = QHBoxLayout()
        series_row.addWidget(self.loose_checkbox)
        series_row.addStretch()
        self.series_button, self.update_series_button = QPushButton(), QPushButton()
        self.series_button.clicked.connect(lambda: self._create_series(self._group(self._group_id), selection=True))
        self.update_series_button.clicked.connect(self._update_series)
        series_row.addWidget(self.series_button)
        series_row.addWidget(self.update_series_button)
        right.addLayout(series_row)
        self.shelf = _ShelfView()
        self.delegate = _BookDelegate(self.library, self.shelf)
        self.shelf.setItemDelegate(self.delegate)
        self.shelf.itemDoubleClicked.connect(lambda item: self._open_report(item.data(_BOOK_ROLE).path))
        self.shelf.customContextMenuRequested.connect(self._on_book_menu)
        self.shelf.delete_pressed.connect(self._on_delete_pressed)
        self.shelf.itemSelectionChanged.connect(self._update_series_buttons)
        right.addWidget(self.shelf)
        columns.addLayout(right, stretch=4)
        layout.addLayout(columns, stretch=1)

        self.status_label = QLabel()
        self.status_label.setStyleSheet("color: #555;")
        footer = QHBoxLayout()
        footer.addWidget(self.status_label, stretch=1)
        self.totals_label = QLabel()
        self.totals_label.setStyleSheet("color: #555;")
        footer.addWidget(self.totals_label)
        layout.addLayout(footer)

    def retranslate(self) -> None:
        self.setWindowTitle(tr("library.window_title"))
        self.undo_button.setToolTip(tr("library.undo_tooltip"))
        self.redo_button.setToolTip(tr("library.redo_tooltip"))
        for button, key in (
            (self.add_folder_button, "add_folder"),
            (self.remove_folder_button, "remove_folder"),
            (self.search_reports_button, "search_reports"),
        ):
            button.setText(tr(f"library.{key}_button"))
            button.setToolTip(tr(f"library.{key}_tooltip"))
        self.search_label.setText(tr("library.search_label"))
        self.group_label.setText(tr("library.group_label"))
        self.subgroup_label.setText(tr("library.subgroup_label"))
        for button in (self.create_group_button, self.create_subgroup_button):
            button.setText(tr("library.create_button"))
        for button in (self.delete_group_button, self.delete_subgroup_button):
            button.setText(tr("library.delete_button"))
        self.series_button.setText(tr("library.series_action"))
        self.update_series_button.setText(tr("library.update_series_action"))
        self.status_label.clear()
        self.reload()

    # --- Affichage ---

    def reload(self) -> None:
        """Relit la bibliothèque (modifiée ici ou dans une autre fenêtre)."""
        try:
            self._books, self._groups = self.library.books(), self.library.groups()
        except LibraryError as exc:
            self._books, self._groups = [], []
            self._show_error(exc)
        self.delegate.forget_covers()
        if self._group_id not in {group.id for group in self._groups}:
            self._group_id = _ALL_BOOKS
        self._show_groups()
        self._show_books()
        self._update_buttons()

    def _show_groups(self) -> None:
        tree = self.group_list
        tree.blockSignals(True)
        position = tree.verticalScrollBar().value()
        tree.clear()
        everything = QTreeWidgetItem([tr("library.group_count", name=tr("library.all_books"), count=self._book_total())])
        everything.setData(0, _ID_ROLE, _ALL_BOOKS)
        tree.addTopLevelItem(everything)
        items = {_ALL_BOOKS: everything}
        for group in self._groups:  # chaque groupe précède ses sous-groupes
            is_empty = not group.book_count and not group.series_count
            key = "empty_group" if is_empty else "group_count"
            item = QTreeWidgetItem([tr(f"library.{key}", name=group.name, count=group.book_count)])
            item.setData(0, _ID_ROLE, group.id)
            item.setToolTip(0, html.escape(group.name))
            if is_empty:
                font = item.font(0)
                font.setItalic(True)
                item.setFont(0, font)
                item.setForeground(0, QColor("#a8a8a8"))
            if group.parent_id is None:
                tree.addTopLevelItem(item)
            else:
                items[group.parent_id].addChild(item)
            items[group.id] = item
        # Le groupe choisi reste visible, même dans un groupe replié.
        selected = items[self._group_id]
        for group_id, item in items.items():
            item.setExpanded(group_id not in self._folded_ids or item is selected.parent())
        tree.setCurrentItem(selected)
        tree.verticalScrollBar().setValue(position)
        tree.blockSignals(False)
        self._update_group_buttons()

    def _book_total(self) -> int:
        return sum(not book.is_series for book in self._books)

    def _on_group_folded(self, item: QTreeWidgetItem) -> None:
        self._folded_ids.add(item.data(0, _ID_ROLE))
        # Le sous-groupe affiché vient d'être masqué : on passe à son groupe.
        current = self.group_list.currentItem()
        if current is not None and current.parent() is item:
            self.group_list.setCurrentItem(item)

    def _update_group_buttons(self) -> None:
        """Boutons et totaux qui dépendent du groupe choisi."""
        group = None if self._group_id == _ALL_BOOKS else self._group(self._group_id)
        is_main, is_subgroup = group is not None and group.parent_id is None, group is not None and group.parent_id
        self.create_group_button.setToolTip(tr("library.create_group_button"))
        for button, enabled, action, reason in (
            (self.create_subgroup_button, is_main, "create_subgroup_action", "select_group_first"),
            (self.delete_group_button, is_main, "delete_group_action", "select_group_first"),
            (self.delete_subgroup_button, is_subgroup, "delete_subgroup_action", "select_subgroup_first"),
        ):
            button.setEnabled(bool(enabled))
            button.setToolTip(tr(f"library.{action if enabled else reason}"))
        books = self._book_total()
        totals = [(tr("library.window_title"), books, len(self._books) - books)]
        if group is not None:
            totals.insert(0, (group.name, group.book_count, group.series_count))
        self.totals_label.setText("   |   ".join(self._total_text(*total) for total in totals))

    @staticmethod
    def _total_text(name: str, books: int, series: int) -> str:
        text = tr("library.total_one" if books == 1 else "library.total", name=name, count=books)
        if series:
            text += tr("library.total_one_series" if series == 1 else "library.total_series", count=series)
        return text

    def _show_books(self, *_args) -> None:
        # Livres du groupe choisi, sous-groupes compris, et parmi eux ceux qui
        # ne sont rangés nulle part à l'intérieur (seuls affichés si coché).
        if self._group_id == _ALL_BOOKS:
            books, inside, label = self._books, None, "ungrouped_checkbox"
        else:
            inside = {group.id for group in self._groups if group.parent_id == self._group_id}
            books = [book for book in self._books if book.group_ids & (inside | {self._group_id})]
            label = "without_subgroup_checkbox" if inside else None
            # Le récapitulatif avant les livres qu'il résume.
            books.sort(key=lambda book: not book.is_series)
        loose = [
            book
            for book in books
            if not book.is_series and not (book.group_ids if inside is None else book.group_ids & inside)
        ]
        self.loose_checkbox.setVisible(label is not None)
        if label is not None:
            self.loose_checkbox.setText(tr(f"library.{label}", count=len(loose)))
            if self.loose_checkbox.isChecked():
                books = loose
        words = simplify(self.search_input.text()).split()
        position = self.shelf.verticalScrollBar().value()
        selected = set(self.shelf.selected_ids())
        self.shelf.clear()
        for book in books:
            searched = simplify(f"{book.title} {book.author} {book.filename}")
            if not all(word in searched for word in words):
                continue
            item = QListWidgetItem()
            item.setData(_ID_ROLE, book.id)
            item.setData(_BOOK_ROLE, book)
            lines = (f"<b>{html.escape(book.title)}</b>", html.escape(book.author), html.escape(book.filename))
            item.setToolTip("<br>".join(line for line in lines if line))
            self.shelf.addItem(item)
            item.setSelected(book.id in selected)
        self.shelf.doItemsLayout()
        self.shelf.verticalScrollBar().setValue(position)
        self._update_series_buttons()

    def _update_buttons(self) -> None:
        idle = self._scan is None
        self.undo_button.setEnabled(idle and self.library.can_undo())
        self.redo_button.setEnabled(idle and self.library.can_redo())
        for button in (self.add_folder_button, self.remove_folder_button, self.search_reports_button):
            button.setEnabled(idle)

    def _on_group_selected(self, item, _previous=None) -> None:
        if item is not None:
            self._group_id = item.data(0, _ID_ROLE)
            self._update_group_buttons()
            self.loose_checkbox.blockSignals(True)
            self.loose_checkbox.setChecked(False)
            self.loose_checkbox.blockSignals(False)
            self.shelf.verticalScrollBar().setValue(0)
            self._show_books()

    def _show_error(self, error) -> None:
        QMessageBox.critical(self, tr("library.error_title"), tr("library.error_message", error=error))

    def _change(self, action, *args) -> bool:
        """Exécute une modification, puis met à jour toutes les fenêtres."""
        try:
            action(*args)
        except LibraryError as exc:
            self._show_error(exc)
            return False
        self.reload()
        self._notify_changed()
        return True

    # --- Récapitulatif de série ---

    def _selected_books(self) -> list:
        ids = set(self.shelf.selected_ids())
        return [book for book in self._books if book.id in ids]

    def _selected_series(self):
        """Récapitulatif sélectionné, None s'il n'y en a pas exactement un."""
        selected = self._selected_books()
        return selected[0] if len(selected) == 1 and selected[0].is_series else None

    def _group_books(self, group) -> list:
        """Livres du groupe et de ses sous-groupes, sans les récapitulatifs."""
        family = self._family(group)
        return [book for book in self._books if not book.is_series and book.group_ids & family]

    def _family(self, group) -> frozenset:
        return frozenset({group.id} | {child.id for child in self._groups if child.parent_id == group.id})

    def _series_reason(self, group) -> str:
        """Pourquoi ce groupe n'a pas de récapitulatif possible, vide sinon."""
        if group is None:
            return tr("library.open_group_first")
        return "" if self._group_books(group) else tr("library.group_without_book")

    def _update_series_buttons(self) -> None:
        reason = self._series_reason(None if self._group_id == _ALL_BOOKS else self._group(self._group_id))
        self.series_button.setEnabled(not reason)
        self.series_button.setToolTip(reason or tr("library.series_tooltip"))
        series = self._selected_series()
        self.update_series_button.setEnabled(series is not None)
        self.update_series_button.setToolTip(
            tr("library.select_series_first" if series is None else "library.update_series_tooltip")
        )

    def _create_series(self, group, selection: bool) -> None:
        """Prépare un récapitulatif des livres sélectionnés ou, à défaut, de
        tout le groupe."""
        books = [book for book in self._selected_books() if not book.is_series] if selection else []
        books = books or self._group_books(group)
        parent = next((other for other in self._groups if other.id == group.parent_id), None)
        self._prepare_series(
            series_window.SeriesRequest(
                name=f"{parent.name} - {group.name}" if parent else group.name,
                entries=[series_window.entry_from_book(self.library, book) for book in books],
                group_id=group.id,
                source_group_ids=self._family(group),
                folder=os.path.dirname(books[0].path),
            )
        )

    def _update_series(self) -> None:
        """Rouvre la préparation d'un récapitulatif, avec les mêmes livres."""
        series = self._selected_series()
        if series is None:
            return
        if not os.path.exists(series.path):
            self._open_report(series.path)  # affiche « Fiche introuvable »
            return
        try:
            recap = load_report(series.path)
            if not isinstance(recap, SeriesRecap):
                raise ValueError(series.filename)
            entries = series_window.entries_from_recap(self.library, recap, series.path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, LibraryError) as exc:
            QMessageBox.critical(
                self, tr("main_window.load_error_title"), tr("main_window.load_error_message", error=exc)
            )
            return
        sources = frozenset().union(
            *(self._family(group) for group in self._groups if group.id in series.group_ids)
        )
        self._prepare_series(
            series_window.SeriesRequest(
                name=recap.series_name,
                entries=entries,
                group_id=self._group_id if self._group_id in series.group_ids else min(series.group_ids, default=None),
                source_group_ids=sources,
                folder=os.path.dirname(series.path),
                previous_path=series.path,
            )
        )

    # --- Annuler et refaire ---

    def _on_undo(self) -> None:
        self._replay(self.library.undo)

    def _on_redo(self) -> None:
        self._replay(self.library.redo)

    def _replay(self, action) -> None:
        """Annule ou refait, puis dit en bas à gauche ce qui a changé."""
        self.status_label.clear()
        try:
            before = self.library.books(), self.library.groups()
            action()
            after = self.library.books(), self.library.groups()
        except LibraryError as exc:
            self._show_error(exc)
            return
        self.reload()
        self._notify_changed()
        self.status_label.setText(_describe_change(*before, *after))

    # --- Groupes ---

    def _ask_group_name(
        self, title: str, button: str, parent_id: int | None = None, name: str = "", group_id: int | None = None
    ) -> str | None:
        while True:
            dialog = QInputDialog(self)
            dialog.setWindowFlags(dialog.windowFlags() & ~Qt.WindowContextHelpButtonHint)
            dialog.setWindowTitle(title)
            dialog.setLabelText(tr("library.group_name_label"))
            dialog.setTextValue(name)
            dialog.setOkButtonText(button)
            dialog.setCancelButtonText(tr("library.cancel_button"))
            dialog.resize(360, dialog.height())
            if dialog.exec_() != QDialog.Accepted:
                return None
            name = dialog.textValue().strip()
            if not name:
                continue
            reserved = parent_id is None and simplify(name) == simplify(tr("library.all_books"))
            if not reserved and not self.library.is_group_name_used(name, parent_id, group_id):
                return name
            QMessageBox.warning(self, title, tr("library.group_name_used", name=name))

    def _on_create_group(self) -> None:
        name = self._ask_group_name(tr("library.create_group_button"), tr("library.create_button"))
        if name:
            self._change(self.library.create_group, name)

    def _on_group_menu(self, position) -> None:
        item = self.group_list.itemAt(position)
        if item is None or item.data(0, _ID_ROLE) == _ALL_BOOKS:
            return
        group = self._group(item.data(0, _ID_ROLE))
        kind = "group" if group.parent_id is None else "subgroup"
        menu = QMenu(self)
        if group.parent_id is None:
            menu.addAction(tr("library.create_subgroup_action"), lambda: self._create_subgroup(group))
        if self._group_books(group):
            menu.addAction(tr("library.series_action"), lambda: self._create_series(group, selection=False))
        menu.addAction(tr(f"library.rename_{kind}_action"), lambda: self._rename_group(group, kind))
        menu.addAction(tr(f"library.delete_{kind}_action"), lambda: self._delete_group(group))
        menu.exec_(self.group_list.viewport().mapToGlobal(position))

    def _group(self, group_id: int):
        return next(group for group in self._groups if group.id == group_id)

    def _create_subgroup(self, group) -> None:
        name = self._ask_group_name(tr("library.create_subgroup_action"), tr("library.create_button"), group.id)
        if name:
            self._change(self.library.create_group, name, group.id)

    def _rename_group(self, group, kind: str) -> None:
        name = self._ask_group_name(
            tr(f"library.rename_{kind}_action"), tr("library.rename_button"), group.parent_id, group.name, group.id
        )
        if name and name != group.name:
            self._change(self.library.rename_group, group.id, name)

    def _delete_group(self, group) -> None:
        names = [child.name for child in self._groups if child.parent_id == group.id]
        if names:
            listed = names[:_MAX_LISTED_SUBGROUPS] + (["(...)"] if len(names) > _MAX_LISTED_SUBGROUPS else [])
            key = "delete_one_subgroup_message" if len(names) == 1 else "delete_subgroups_message"
            text = tr(f"library.{key}", name=group.name, count=len(names), subgroups="\n".join(listed))
            if not self._confirm(tr("library.delete_group_action"), text, tr("library.delete_button")):
                return
        if self._change(self.library.delete_group, group.id):
            key = "status_group_deleted" if group.parent_id is None else "status_subgroup_deleted"
            self.status_label.setText(tr(f"library.{key}", name=group.name))

    def _on_books_dropped(self, book_ids: list[int], group_id: int) -> None:
        counts = []
        if self._change(lambda: counts.append(self.library.add_to_group(book_ids, group_id))):
            # Le livre ne quitte pas l'étagère : sans ce texte, rien ne
            # montrerait que le dépôt a marché.
            key = "status_grouped" if counts[0] else "status_already_grouped"
            self.status_label.setText(tr(f"library.{key}", name=self._group(group_id).name, count=counts[0]))

    def _on_book_menu(self, position) -> None:
        if self.shelf.itemAt(position) is None:
            return
        menu = QMenu(self)
        if self._selected_series() is not None:
            menu.addAction(tr("library.update_series_action"), self._update_series)
        else:
            action = menu.addAction(tr("library.series_action"), self.series_button.click)
            action.setEnabled(self.series_button.isEnabled())
        if self._group_id != _ALL_BOOKS:
            shown_id, parent_id = self._group_id, self._group(self._group_id).parent_id
            main_id = shown_id if parent_id is None else parent_id
            if parent_id is not None:
                menu.addAction(
                    tr("library.remove_from_subgroup_action"), lambda: self._remove_from_group(shown_id)
                )
            menu.addAction(tr("library.remove_from_group_action"), lambda: self._remove_from_group(main_id))
        menu.addAction(tr("library.remove_from_library_action"), self._remove_from_library)
        menu.exec_(self.shelf.viewport().mapToGlobal(position))

    def _on_delete_pressed(self) -> None:
        """Touche Suppr : enlève du seul groupe ou sous-groupe affiché, ou de la
        bibliothèque dans « Tous les livres »."""
        if not self.shelf.selected_ids():
            return
        if self._group_id == _ALL_BOOKS:
            self._remove_from_library()
        else:
            self._remove_from_group(self._group_id)

    def _remove_from_group(self, group_id: int) -> None:
        ids, name = self.shelf.selected_ids(), self._group(group_id).name
        if self._change(self.library.remove_from_group, ids, group_id):
            self.status_label.setText(tr("library.status_removed_from_group", name=name, count=len(ids)))

    def _remove_from_library(self) -> None:
        ids = self.shelf.selected_ids()
        title = next(book.title for book in self._books if book.id == ids[0])
        key = "remove_one_book_message" if len(ids) == 1 else "remove_books_message"
        if not self._confirm(
            tr("library.remove_from_library_action"),
            tr(f"library.{key}", title=title, count=len(ids)),
            tr("library.remove_button"),
        ):
            return
        if self._change(self.library.remove_books, ids):
            self.status_label.setText(tr("library.status_removed", count=len(ids)))

    def _confirm(self, title: str, text: str, button: str) -> bool:
        box = QMessageBox(self)
        main_window.set_app_icon(box)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.PlainText)
        box.setText(text)
        confirm_button = box.addButton(button, QMessageBox.AcceptRole)
        box.setDefaultButton(box.addButton(tr("library.cancel_button"), QMessageBox.RejectRole))
        box.exec_()
        return box.clickedButton() is confirm_button

    # --- Dossiers et recherche de fiches ---

    def ask_folder_at_first_opening(self) -> None:
        """Demande une seule fois où sont les fiches ; l'étape peut être passée."""
        try:
            if not self.library.is_first_opening():
                return
            box = QMessageBox(self)
            main_window.set_app_icon(box)
            box.setWindowTitle(tr("library.window_title"))
            box.setText(tr("library.first_opening_message"))
            choose_button = box.addButton(tr("library.choose_folder_button"), QMessageBox.AcceptRole)
            box.addButton(tr("library.skip_button"), QMessageBox.RejectRole)
            box.setDefaultButton(choose_button)
            box.exec_()
            if box.clickedButton() is choose_button and not self._on_add_folder():
                return  # choix du dossier abandonné : la question sera reposée
            self.library.set_first_opening_done()
        except LibraryError as exc:
            self._show_error(exc)

    def _on_add_folder(self, *_args) -> bool:
        folder = QFileDialog.getExistingDirectory(
            self, tr("library.add_folder_dialog_title"), str(config.get_reports_dir())
        )
        if not folder:
            return False
        self.add_paths([folder])
        return True

    def add_paths(self, paths: list[str]) -> None:
        """Ajoute ces fiches et toutes celles de ces dossiers, y compris les
        fiches enlevées auparavant : l'utilisateur les désigne exprès."""
        folders = [path for path in paths if os.path.isdir(path)]

        def finish(reports, unreadable):
            found = self.library.sort_reports(reports)
            added = self.library.add(found.new + found.removed_before, folders)
            parts = [tr("library.status_added", count=len(added))]
            if found.present:
                parts.append(tr("library.status_present", count=len(found.present)))
            if found.moved:
                parts.append(tr("library.status_moved", count=len(found.moved)))
            self._finish_scan(parts, unreadable, show_box=not added)

        self._start_scan(paths, finish)

    def _on_remove_folder(self) -> None:
        try:
            folders = self.library.folders()
        except LibraryError as exc:
            self._show_error(exc)
            return
        if not folders:
            main_window.show_information(self, tr("library.remove_folder_button"), tr("library.no_folder"))
            return
        dialog = _RemoveFolderDialog(folders, self)
        before = len(self._books)
        if dialog.exec_() == QDialog.Accepted and self._change(self.library.remove_folder, dialog.folder()):
            self.status_label.setText(tr("library.status_removed", count=before - len(self._books)))

    def _on_search_reports(self) -> None:
        try:
            folders = self.library.folders()
        except LibraryError as exc:
            self._show_error(exc)
            return
        if not folders:
            main_window.show_information(self, tr("library.search_reports_button"), tr("library.no_folder"))
            return

        def finish(reports, unreadable):
            found = self.library.sort_reports(reports)
            if not found.new and not found.removed_before:
                self._finish_scan([tr("library.nothing_new")], unreadable, show_box=True)
                return
            dialog = _FoundReportsDialog(found.new, found.removed_before, self)
            added = []
            if dialog.exec_() == QDialog.Accepted:
                added = self.library.add(dialog.checked_reports())
            self._finish_scan([tr("library.status_added", count=len(added))], unreadable)

        self._start_scan(folders, finish)

    def _start_scan(self, paths: list[str], on_finished) -> None:
        if self._scan is not None:
            return
        try:
            known = self.library.known_fingerprints()
        except LibraryError as exc:
            self._show_error(exc)
            return
        self._scan_handler = on_finished
        self._scan = ScanWorker(paths, known, self)
        self._scan.progress.connect(
            lambda done, total: self.status_label.setText(tr("library.status_reading", done=done, total=total))
        )
        self._scan.done.connect(self._on_scan_done)
        self._update_buttons()
        self._scan.start()

    def _on_scan_done(self, reports: list, unreadable: list) -> None:
        self._scan.wait()
        try:
            self._scan_handler(reports, unreadable)
        except LibraryError as exc:
            self._show_error(exc)
        finally:
            self._scan = self._scan_handler = None
            self._update_buttons()

    def _finish_scan(self, parts: list[str], unreadable: list, show_box: bool = False) -> None:
        self.reload()
        self._notify_changed()
        text = " ".join(parts)
        self.status_label.setText(text)
        if unreadable:
            names = "\n".join(os.path.basename(path) for path in unreadable[:10])
            if len(unreadable) > 10:
                names += "\n(...)"
            message = tr("library.unreadable_reports", count=len(unreadable), names=names)
            QMessageBox.warning(self, tr("library.window_title"), f"{text}\n\n{message}")
        elif show_box:
            main_window.show_information(self, tr("library.window_title"), text)

    # --- Glisser-déposer depuis l'Explorateur ---

    @staticmethod
    def _droppable_paths(mime_data) -> list[str]:
        paths = [os.path.normpath(url.toLocalFile()) for url in mime_data.urls() if url.isLocalFile()]
        return [path for path in paths if os.path.isdir(path) or path.lower().endswith(".dstl")]

    def dragEnterEvent(self, event) -> None:
        if self._scan is None and self._droppable_paths(event.mimeData()):
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        paths = self._droppable_paths(event.mimeData())
        # Toujours une copie : « déplacer » autoriserait l'Explorateur à
        # effacer le fichier d'origine.
        event.setDropAction(Qt.CopyAction)
        event.accept()
        # Différé, comme DropZone : aucun message pendant le glisser-déposer.
        QTimer.singleShot(0, lambda: self.add_paths(paths))

    def closeEvent(self, event) -> None:
        if self._scan is not None:
            self._scan.done.disconnect()
            self._scan.requestInterruption()
            self._scan.wait()
            self._scan = None
        self.closed.emit()
        event.accept()
