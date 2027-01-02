"""Roue des couvertures d'une série, et dessins communs aux couvertures."""
import math

from PyQt5.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QVariantAnimation, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PyQt5.QtWidgets import QSizePolicy, QWidget

NUMBER_COLOR = "#d90000"


def _outlined(painter: QPainter, path: QPainterPath, color: str, outline: float) -> None:
    """Contour blanc : lisible même sur une couverture sombre ou de même couleur."""
    painter.strokePath(path, QPen(QColor("white"), outline, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    painter.fillPath(path, QColor(color))


def draw_diagonal_stamp(pixmap: QPixmap, text: str, color: str) -> None:
    """Écrit `text` en gros et en gras sur `pixmap`, du coin bas
    gauche au coin haut droit. La taille s'adapte à la longueur du texte (donc
    à la langue) et aux proportions de l'image, pour ne jamais être coupé."""
    painter = QPainter(pixmap)
    paint_diagonal_stamp(painter, QRectF(0, 0, pixmap.width(), pixmap.height()), text, color)
    painter.end()


def paint_diagonal_stamp(painter: QPainter, rect: QRectF, text: str, color: str) -> None:
    font = QFont("Arial")
    font.setPixelSize(100)
    font.setWeight(QFont.Black)
    path = QPainterPath()
    path.addText(0, 0, font, text)
    bounds = path.boundingRect()

    width, height = rect.width(), rect.height()
    angle = math.atan2(height, width)
    cos, sin = math.cos(angle), math.sin(angle)
    scale = 0.94 * min(
        width / (bounds.width() * cos + bounds.height() * sin),
        height / (bounds.width() * sin + bounds.height() * cos),
    )
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.translate(rect.center())
    painter.rotate(-math.degrees(angle))
    painter.scale(scale, scale)
    painter.translate(-bounds.center())
    _outlined(painter, path, color, 12)
    painter.restore()


def paint_number(painter: QPainter, cover: QRectF, number: int) -> None:
    """Numéro du livre, en gros et en rouge dans le coin haut gauche."""
    size = cover.height() * 0.2
    font = QFont("Arial")
    font.setPixelSize(100)
    font.setWeight(QFont.Black)
    path = QPainterPath()
    path.addText(0, 0, font, str(number))
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.translate(cover.left() + size * 0.2, cover.top() + size * 0.2)
    painter.scale(size / 100, size / 100)
    painter.translate(-path.boundingRect().topLeft())
    _outlined(painter, path, NUMBER_COLOR, 12)
    painter.restore()


def load_cover(data: bytes | None) -> QPixmap | None:
    pixmap = QPixmap()
    return pixmap if data and pixmap.loadFromData(data) else None


def paint_cover(painter: QPainter, rect: QRectF, pixmap: QPixmap | None, title: str) -> None:
    """Couverture, ou rectangle gris portant le titre si elle manque."""
    if pixmap is not None:
        painter.drawPixmap(rect, pixmap, QRectF(pixmap.rect()))
    else:
        painter.fillRect(rect, QColor("#dcdcdc"))
        painter.setPen(QColor("#555"))
        margin = rect.width() * 0.08
        painter.drawText(
            rect.adjusted(margin, margin, -margin, -margin),
            int(Qt.AlignCenter | Qt.TextWordWrap | Qt.TextWrapAnywhere), title,
        )
    painter.setPen(QColor(0, 0, 0, 90))
    painter.setBrush(Qt.NoBrush)
    painter.drawRect(rect.adjusted(0, 0, -1, -1))


class CoverWheel(QWidget):
    """Le livre choisi en grand au centre, ses voisins plus petits de chaque
    côté. La roue tourne sans fin ; un vide de la largeur d'une couverture
    sépare le dernier livre du premier, et ne s'arrête jamais au centre."""

    current_changed = pyqtSignal(int)

    COVER_SIZE = QSize(220, 320)
    _ANIMATION_MS = 250
    _ARROW_WIDTH = 44
    _MINIMUM_HEIGHT = 110

    def __init__(self, parent=None):
        super().__init__(parent)
        self._books: list[tuple[str, QPixmap | None]] = []
        self._current = 0
        # Position affichée, et celle visée : en nombre de places depuis le
        # premier livre, sans limite (la roue a une place de plus que de livres).
        self._position = 0.0
        self._target = 0
        self._stamp: tuple[str, str] | None = None
        self._wheel_angle = 0
        self._animation = QVariantAnimation(self)
        self._animation.setDuration(self._ANIMATION_MS)
        self._animation.setEasingCurve(QEasingCurve.OutCubic)
        self._animation.valueChanged.connect(self._on_animation_step)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setMinimumHeight(self._MINIMUM_HEIGHT)
        self.setMaximumHeight(self.sizeHint().height())

    def sizeHint(self) -> QSize:
        return QSize(900, self.COVER_SIZE.height() + self._text_height())

    def _text_height(self) -> int:
        return 2 * self.fontMetrics().height() + 14

    def set_books(self, books: list, stamp: tuple[str, str] | None = None) -> None:
        """Livres à montrer (title, cover_image), le premier au centre. `stamp` :
        texte et couleur écrits en diagonale sur la couverture du centre."""
        self._animation.stop()
        self._books = [(book.title, load_cover(book.cover_image)) for book in books]
        self._current = self._target = 0
        self._position = 0.0
        self._stamp = stamp
        self.update()

    def current(self) -> int:
        return self._current

    def turn(self, step: int) -> None:
        """Avance de `step` livres. Pendant un mouvement, repart de la position
        affichée vers le nouveau livre : aucun retard si on va vite."""
        if len(self._books) < 2 or not step:
            return
        places = len(self._books) + 1
        for _ in range(abs(step)):
            self._target += 1 if step > 0 else -1
            if self._target % places == len(self._books):  # le vide
                self._target += 1 if step > 0 else -1
        self._current = self._target % places
        self._animation.stop()
        self._animation.setStartValue(float(self._position))
        self._animation.setEndValue(float(self._target))
        self._animation.start()
        self.current_changed.emit(self._current)

    def _on_animation_step(self, value: float) -> None:
        self._position = value
        self.update()

    # --- Dessin ---

    def _center_rect(self) -> QRectF:
        height = max(20.0, min(self.COVER_SIZE.height(), self.height() - self._text_height()))
        width = height * self.COVER_SIZE.width() / self.COVER_SIZE.height()
        return QRectF((self.width() - width) / 2, 0, width, height)

    def _visible(self) -> list[tuple[int, QRectF]]:
        """Livres visibles et leur emplacement, du plus loin au plus proche."""
        center = self._center_rect()
        places = len(self._books) + 1
        result = []
        for index in range(len(self._books)):
            # Chaque livre n'apparaît qu'une fois, du côté où il est le plus près.
            offset = (index - self._position + places / 2) % places - places / 2
            distance = abs(offset)
            scale = max(0.45, 1 - 0.28 * min(distance, 1) - 0.1 * max(0, distance - 1))
            shift = math.copysign(center.width() * (min(distance, 1) * 0.98 + max(0, distance - 1) * 0.76), offset)
            width, height = center.width() * scale, center.height() * scale
            rect = QRectF(
                center.center().x() + shift - width / 2, (center.height() - height) / 2, width, height
            )
            if rect.right() > self._ARROW_WIDTH and rect.left() < self.width() - self._ARROW_WIDTH:
                result.append((index, rect))
        result.sort(key=lambda item: -abs(item[1].center().x() - center.center().x()))
        return result

    @staticmethod
    def _fitted(rect: QRectF, pixmap: QPixmap | None) -> QRectF:
        if pixmap is None:
            return rect
        size = pixmap.size().scaled(rect.size().toSize(), Qt.KeepAspectRatio)
        return QRectF(
            rect.center().x() - size.width() / 2, rect.center().y() - size.height() / 2, size.width(), size.height()
        )

    def paintEvent(self, event) -> None:
        if not self._books:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        center = self._center_rect()
        painter.save()
        painter.setClipRect(
            QRectF(self._ARROW_WIDTH, 0, self.width() - 2 * self._ARROW_WIDTH, self.height())
        )
        for index, place in self._visible():
            title, pixmap = self._books[index]
            rect = self._fitted(place, pixmap)
            paint_cover(painter, rect, pixmap, title)
            paint_number(painter, rect, index + 1)
        painter.restore()
        title, pixmap = self._books[self._current]
        if self._stamp:
            paint_diagonal_stamp(painter, self._fitted(center, pixmap), *self._stamp)

        font = QFont(self.font())
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#222"))
        metrics = QFontMetrics(font)
        top = center.bottom() + 6
        width = self.width() - 2 * self._ARROW_WIDTH
        line = metrics.elidedText(title, Qt.ElideRight, width)
        painter.drawText(QRectF(self._ARROW_WIDTH, top, width, metrics.height()), Qt.AlignCenter, line)
        painter.setFont(self.font())
        painter.setPen(QColor("#777"))
        painter.drawText(
            QRectF(self._ARROW_WIDTH, top + metrics.height() + 2, width, metrics.height()), Qt.AlignCenter,
            f"{self._current + 1} / {len(self._books)}",
        )
        if len(self._books) > 1:
            self._paint_arrows(painter, center)

    def _paint_arrows(self, painter: QPainter, center: QRectF) -> None:
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#4a90d9"))
        middle = center.center().y()
        for x, direction in ((self._ARROW_WIDTH / 2, -1), (self.width() - self._ARROW_WIDTH / 2, 1)):
            path = QPainterPath(QPointF(x + 9 * direction, middle))
            path.lineTo(x - 7 * direction, middle - 13)
            path.lineTo(x - 7 * direction, middle + 13)
            path.closeSubpath()
            painter.drawPath(path)

    # --- Souris et clavier ---

    def _step_at(self, position) -> int:
        """Nombre de livres dont il faut avancer pour ce clic, 0 si aucun."""
        if position.y() > self._center_rect().bottom():
            return 0
        if position.x() < self._ARROW_WIDTH:
            return -1
        if position.x() > self.width() - self._ARROW_WIDTH:
            return 1
        center = self._center_rect().center().x()
        for index, rect in reversed(self._visible()):  # le plus proche d'abord
            if rect.contains(QPointF(position)):
                if index == self._current:
                    return 0
                count = len(self._books)
                steps = (index - self._current) % count
                return steps if rect.center().x() > center else steps - count
        return 0

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.turn(self._step_at(event.pos()))
        super().mousePressEvent(event)

    def wheelEvent(self, event) -> None:
        # Additionné : un pavé tactile envoie beaucoup de petits mouvements.
        delta = event.angleDelta()
        self._wheel_angle += delta.y() or delta.x()
        steps = int(self._wheel_angle / 120)
        self._wheel_angle -= steps * 120
        self.turn(-steps)
        event.accept()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Left, Qt.Key_Right):
            self.turn(1 if event.key() == Qt.Key_Right else -1)
        else:
            super().keyPressEvent(event)
