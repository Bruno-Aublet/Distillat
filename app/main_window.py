"""Fenêtre principale de l'application Distillat."""
import hashlib
import os
import platform
import subprocess
import sys
import uuid
import webbrowser
import winsound
from pathlib import Path

from PyQt5.QtCore import QBuffer, QEvent, QIODevice, QObject, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from PyQt5.QtGui import (
    QColor,
    QCursor,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
)
from PyQt5.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QAction,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTabWidget,
    QTextEdit,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from app import config, generation_resume, i18n, instance_lock
from app.__version__ import VERSION
from app.i18n import tr
from app.update_checker import (
    check_for_updates_on_startup,
    project_site_url,
    releases_page_url,
    repo_page_url,
)
from app.book_report import BookReport, Character, sanitize_filename
from app.cover_image import shrink_cover_image
from app.gemini_client import AVAILABLE_MODELS, MODEL_NAME, default_prompt_templates, log_api_event
from app.pdf_export import export_book_report_to_pdf
from app.prompts_store import load_custom_prompts, reset_custom_prompt, save_custom_prompts
from app.quota_tracker import QuotaSnapshot, QuotaTracker, save_quota_limits
from app.worker import SummarizeWorker


class LicenseDialog(QDialog):
    """Affiche le contenu du fichier LICENSE à la racine du projet."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("license_dialog.window_title"))
        self.resize(650, 550)

        layout = QVBoxLayout(self)

        license_view = QTextEdit()
        license_view.setReadOnly(True)
        license_view.setFontFamily("Courier New")
        license_view.setStyleSheet("font-size: 14px;")

        license_path = config.get_resource_dir() / "LICENSE"
        try:
            license_view.setPlainText(license_path.read_text(encoding="utf-8"))
        except OSError:
            license_view.setPlainText(
                tr("license_dialog.file_not_found", license_path=license_path)
            )
        layout.addWidget(license_view)

        ok_row = QHBoxLayout()
        ok_row.addStretch()
        ok_button = QPushButton(tr("license_dialog.ok_button"))
        ok_button.clicked.connect(self.accept)
        ok_row.addWidget(ok_button)
        layout.addLayout(ok_row)


def _scale_markdown_font_size(text_edit: QTextEdit, factor: float) -> None:
    """setMarkdown() fixe une taille de police explicite en points sur
    chaque fragment de texte (titres, code inline, corps), qui ne dépend pas
    de la police par défaut du document ni du style CSS du widget : ni
    setStyleSheet() ni document().setDefaultFont() n'ont donc d'effet visible
    sur ce texte (constaté le 2026-08-06 sur ChangelogDialog, après plusieurs
    tentatives infructueuses par ces deux voies). Seule solution qui
    fonctionne réellement : multiplier explicitement, fragment par fragment,
    la taille de police déjà présente sur chaque portion de texte, pour
    l'agrandir tout en conservant la hiérarchie visuelle voulue par Markdown
    (titres toujours plus grands que le corps, dans les mêmes proportions
    qu'avant)."""
    cursor = QTextCursor(text_edit.document())
    block = text_edit.document().begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            if fragment.isValid():
                char_format = fragment.charFormat()
                current_size = char_format.font().pointSizeF()
                if current_size > 0:
                    new_format = QTextCharFormat()
                    new_format.setFontPointSize(current_size * factor)
                    cursor.setPosition(fragment.position())
                    cursor.setPosition(fragment.position() + fragment.length(), QTextCursor.KeepAnchor)
                    cursor.mergeCharFormat(new_format)
            it += 1
        block = block.next()


class ChangelogDialog(QDialog):
    """Affiche le contenu du fichier CHANGELOG.md à la racine du projet."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("changelog_dialog.window_title"))
        self.resize(650, 550)

        layout = QVBoxLayout(self)

        changelog_view = QTextEdit()
        changelog_view.setReadOnly(True)

        changelog_path = config.get_resource_dir() / "CHANGELOG.md"
        try:
            changelog_view.setMarkdown(changelog_path.read_text(encoding="utf-8"))
            _scale_markdown_font_size(changelog_view, 1.4)
        except OSError:
            changelog_view.setPlainText(
                tr("changelog_dialog.file_not_found", changelog_path=changelog_path)
            )
        layout.addWidget(changelog_view)

        close_row = QHBoxLayout()
        close_row.addStretch()
        close_button = QPushButton(tr("changelog_dialog.close_button"))
        close_button.clicked.connect(self.close)
        close_row.addWidget(close_button)
        layout.addLayout(close_row)


class QuotaHelpDialog(QDialog):
    """Explique en langage clair, sans jargon technique, le fonctionnement
    des quotas et des requêtes Gemini (public visé : non technique)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("quota_help_dialog.window_title"))
        self.setFixedWidth(480)

        layout = QVBoxLayout(self)

        intro = QLabel(tr("quota_help_dialog.intro"))
        intro.setStyleSheet("font-size: 14px;")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        for title_key, body_key in (
            ("quota_help_dialog.requests_title", "quota_help_dialog.requests_body"),
            ("quota_help_dialog.failures_title", "quota_help_dialog.failures_body"),
            ("quota_help_dialog.resume_title", "quota_help_dialog.resume_body"),
        ):
            title = QLabel(tr(title_key))
            title.setStyleSheet("font-weight: bold; font-size: 14px;")
            title.setWordWrap(True)
            layout.addWidget(title)

            body = QLabel(tr(body_key))
            body.setStyleSheet("font-size: 14px;")
            body.setWordWrap(True)
            layout.addWidget(body)

        close_row = QHBoxLayout()
        close_row.addStretch()
        close_button = QPushButton(tr("quota_help_dialog.close_button"))
        close_button.clicked.connect(self.close)
        close_row.addWidget(close_button)
        layout.addLayout(close_row)

        layout.activate()
        self.resize(480, layout.heightForWidth(480))


class ExtraTextDialog(QDialog):
    """Fenêtre non modale affichant le texte que Gemini a produit en trop
    après le premier objet JSON exploité, pour que l'utilisateur puisse le
    lire et le copier à son rythme sans bloquer le reste de l'application
    (il peut continuer à consulter/éditer la fiche pendant que cette fenêtre
    reste ouverte)."""

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowModality(Qt.NonModal)
        self.setWindowTitle(tr("extra_text_dialog.window_title"))
        self.resize(600, 450)

        layout = QVBoxLayout(self)

        explanation = QLabel(tr("extra_text_dialog.explanation"))
        explanation.setWordWrap(True)
        explanation.setStyleSheet("color: #555;")
        layout.addWidget(explanation)

        text_view = QTextEdit()
        text_view.setPlainText(text)
        text_view.setReadOnly(True)
        layout.addWidget(text_view)

        close_row = QHBoxLayout()
        close_row.addStretch()
        close_button = QPushButton(tr("extra_text_dialog.close_button"))
        close_button.clicked.connect(self.close)
        close_row.addWidget(close_button)
        layout.addLayout(close_row)


_MOSAICVIEW_SITE_URL = "https://bruno-aublet.github.io/MosaicView/"
_MOSAICVIEW_RELEASES_URL = "https://github.com/Bruno-Aublet/MosaicView/releases/latest"


class MosaicViewAdDialog(QDialog):
    """Présente MosaicView, une autre application de l'utilisateur, avec un
    lien vers sa page de présentation et un lien vers ses téléchargements."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("mosaicview_ad_dialog.window_title"))
        self.setFixedWidth(420)

        layout = QVBoxLayout(self)

        logos_row = QHBoxLayout()
        logos_row.addStretch()
        for icon_path in (config.get_mosaicview_logo_path(), config.get_mosaicview_exe_icon_path()):
            logo_label = QLabel()
            pixmap = QPixmap(str(icon_path))
            if not pixmap.isNull():
                logo_label.setPixmap(
                    pixmap.scaled(96, 96, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
            logos_row.addWidget(logo_label)
        logos_row.addStretch()
        layout.addLayout(logos_row)

        title_label = QLabel(tr("mosaicview_ad_dialog.title"))
        title_label.setStyleSheet("font-weight: bold; font-size: 14px;")
        title_label.setAlignment(Qt.AlignCenter)
        title_label.setWordWrap(True)
        layout.addWidget(title_label)

        description_label = QLabel(tr("mosaicview_ad_dialog.description"))
        description_label.setStyleSheet("font-size: 14px;")
        description_label.setAlignment(Qt.AlignCenter)
        description_label.setWordWrap(True)
        layout.addWidget(description_label)

        link_style = """
            QPushButton {
                color: #4a90d9;
                border: none;
                background: transparent;
                text-decoration: underline;
            }
            QPushButton:hover {
                color: #2a6bb0;
            }
            """

        layout.addSpacing(24)

        site_caption = QLabel(tr("mosaicview_ad_dialog.site_link_caption"))
        site_caption.setAlignment(Qt.AlignCenter)
        layout.addWidget(site_caption)

        site_button = QPushButton(_MOSAICVIEW_SITE_URL)
        site_button.setCursor(Qt.PointingHandCursor)
        site_button.setStyleSheet(link_style)
        site_button.clicked.connect(lambda: webbrowser.open(_MOSAICVIEW_SITE_URL))
        layout.addWidget(site_button, alignment=Qt.AlignCenter)

        layout.addSpacing(12)

        releases_caption = QLabel(tr("mosaicview_ad_dialog.releases_link_caption"))
        releases_caption.setAlignment(Qt.AlignCenter)
        layout.addWidget(releases_caption)

        releases_button = QPushButton(_MOSAICVIEW_RELEASES_URL)
        releases_button.setCursor(Qt.PointingHandCursor)
        releases_button.setStyleSheet(link_style)
        releases_button.clicked.connect(lambda: webbrowser.open(_MOSAICVIEW_RELEASES_URL))
        layout.addWidget(releases_button, alignment=Qt.AlignCenter)

        layout.addSpacing(24)

        close_row = QHBoxLayout()
        close_row.addStretch()
        close_button = QPushButton(tr("mosaicview_ad_dialog.close_button"))
        close_button.clicked.connect(self.close)
        close_row.addWidget(close_button)
        layout.addLayout(close_row)

        layout.activate()
        self.resize(420, layout.heightForWidth(420))


def _draw_eye_icon(color: str, slashed: bool) -> QIcon:
    """Dessine une icône "œil" monochrome (dé/masquer un mot de passe),
    pour éviter l'emoji 👁 dont le rendu couleur natif ne peut pas être
    recoloré par une feuille de style Qt."""
    size = 20
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    pen = QPen(QColor(color))
    pen.setWidthF(1.6)
    painter.setPen(pen)

    eye_rect = QRectF(2, 6, size - 4, size - 12)
    painter.drawArc(eye_rect, 0, 180 * 16)
    painter.drawArc(eye_rect, 180 * 16, 180 * 16)
    painter.drawEllipse(QPointF(size / 2, size / 2), 2.2, 2.2)

    if slashed:
        painter.drawLine(QPointF(3, size - 4), QPointF(size - 3, 4))

    painter.end()
    return QIcon(pixmap)


class _ApiKeyInputRow:
    """Champ de saisie de clé API avec bouton oeil (dé/masquer), factorisé
    entre ProfileEditDialog (seul appelant désormais) : un seul endroit à
    faire évoluer si ce composant change."""

    def __init__(self, layout: QFormLayout, label: str, placeholder: str, initial_value: str = "") -> None:
        key_row = QHBoxLayout()
        self.key_input = QLineEdit()
        self.key_input.setEchoMode(QLineEdit.Password)
        self.key_input.setPlaceholderText(placeholder)
        if initial_value:
            self.key_input.setText(initial_value)
        key_row.addWidget(self.key_input)

        self.toggle_visibility_button = QPushButton()
        self.toggle_visibility_button.setFixedSize(32, 26)
        self.toggle_visibility_button.setCheckable(True)
        self.toggle_visibility_button.setToolTip(tr("eye_icon.tooltip"))
        self.toggle_visibility_button.setIcon(_draw_eye_icon("#555555", slashed=False))
        self.toggle_visibility_button.setStyleSheet(
            """
            QPushButton {
                background-color: #f0f0f0;
                border: 1px solid #9aa5b1;
                border-radius: 4px;
                outline: none;
            }
            QPushButton:checked, QPushButton:checked:hover, QPushButton:checked:pressed {
                background-color: #d8e4f2;
                border: 1px solid #4a90d9;
                outline: none;
            }
            QPushButton:focus {
                outline: none;
            }
            """
        )
        self.toggle_visibility_button.setFocusPolicy(Qt.NoFocus)
        self.toggle_visibility_button.toggled.connect(self._on_toggle_visibility)
        key_row.addWidget(self.toggle_visibility_button)

        layout.addRow(label, key_row)

    def _on_toggle_visibility(self, checked: bool) -> None:
        self.key_input.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        self.toggle_visibility_button.setIcon(_draw_eye_icon("#2a5fa0" if checked else "#555555", slashed=checked))

    def value(self) -> str:
        return self.key_input.text().strip()


class ProfileEditDialog(QDialog):
    """Boîte de dialogue d'ajout ou de modification d'un profil de clé API
    Gemini (nom + clé), la clé restant stockée de façon chiffrée via le
    Gestionnaire d'identification Windows (keyring, voir app.config)."""

    def __init__(
        self,
        parent=None,
        current_name: str = "",
        current_api_key: str | None = None,
        current_model: str = MODEL_NAME,
    ):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("profiles_dialog.edit_window_title"))
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)

        info = QLabel(tr("profiles_dialog.info"))
        info.setWordWrap(True)
        info.setOpenExternalLinks(True)
        info.setAlignment(Qt.AlignCenter)
        layout.addWidget(info)

        account_warning = QLabel(tr("profiles_dialog.account_warning"))
        account_warning.setWordWrap(True)
        account_warning.setAlignment(Qt.AlignCenter)
        layout.addWidget(account_warning)

        warning = QLabel(tr("profiles_dialog.warning"))
        warning.setWordWrap(True)
        warning.setStyleSheet("color: #b02a2a; font-weight: bold;")
        warning.setAlignment(Qt.AlignCenter)
        layout.addWidget(warning)

        form = QFormLayout()
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText(tr("profiles_dialog.name_placeholder"))
        if current_name:
            self.name_input.setText(current_name)
        form.addRow(tr("profiles_dialog.name_label"), self.name_input)

        self._key_row = _ApiKeyInputRow(
            form,
            tr("profiles_dialog.key_label"),
            tr("profiles_dialog.key_placeholder"),
            current_api_key or "",
        )

        self.model_combo = QComboBox()
        for model_info in AVAILABLE_MODELS:
            self.model_combo.addItem(model_info.name)
        model_index = self.model_combo.findText(current_model)
        self.model_combo.setCurrentIndex(model_index if model_index >= 0 else 0)
        form.addRow(tr("profiles_dialog.model_label"), self.model_combo)

        layout.addLayout(form)

        buttons = QDialogButtonBox()
        buttons.addButton(tr("profiles_dialog.save_button"), QDialogButtonBox.AcceptRole)
        buttons.addButton(tr("profiles_dialog.cancel_button"), QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def profile_name(self) -> str:
        return self.name_input.text().strip()

    def api_key(self) -> str:
        return self._key_row.value()

    def profile_model(self) -> str:
        return self.model_combo.currentText()


class _DeselectableListWidget(QListWidget):
    """QListWidget dont un clic dans une zone vide (hors de tout item)
    désélectionne l'item courant, plutôt que de laisser la sélection
    précédente active sans retour visuel de survol (comportement Qt par
    défaut, jugé peu clair dans ProfilesDialog)."""

    def mousePressEvent(self, event) -> None:
        if self.itemAt(event.pos()) is None:
            self.clearSelection()
            self.setCurrentRow(-1)
        super().mousePressEvent(event)


class ProfilesDialog(QDialog):
    """Gestion des profils de clé API Gemini (ajout, renommage, modification
    de la clé, suppression) et sélection du profil actif pour l'instance
    courante de l'application. Remplace l'ancien dialogue à clé unique
    (ApiKeyDialog) depuis l'introduction du support multi-instances (une clé
    différente par instance, voir app.config et app.instance_lock).

    active_profile (attribut public, relu par l'appelant après exec_()) est
    initialisé au profil actuellement actif de l'instance, et mis à jour si
    l'utilisateur en sélectionne un autre via le bouton "Utiliser" - jamais
    modifié par un simple Ajouter/Renommer/Supprimer d'un profil différent.

    active_profile_changed est émis dès que active_profile est modifié en
    interne (édition du profil actif, suppression du profil actif,
    changement via "Utiliser"), pour permettre à l'appelant de rafraîchir son
    propre affichage pendant que ce dialogue est encore ouvert, plutôt que
    d'attendre sa fermeture (bug corrigé le 2026-08-24 : le modèle affiché
    sur la fenêtre principale ne se mettait pas à jour tant que la fenêtre de
    gestion des comptes restait ouverte)."""

    active_profile_changed = pyqtSignal()

    def __init__(
        self,
        parent=None,
        quota_tracker: QuotaTracker | None = None,
        active_profile: dict | None = None,
        generation_in_progress: bool = False,
    ):
        super().__init__(parent)
        self._quota_tracker = quota_tracker
        self.active_profile = active_profile
        self._generation_in_progress = generation_in_progress
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("profiles_dialog.window_title"))
        self.setMinimumWidth(460)
        self.setMinimumHeight(360)

        layout = QVBoxLayout(self)

        info = QLabel(tr("profiles_dialog.list_info"))
        info.setStyleSheet("font-size: 14px;")
        info.setWordWrap(True)
        layout.addWidget(info)

        self.list_widget = _DeselectableListWidget()
        self.list_widget.setStyleSheet("font-size: 14px;")
        self.list_widget.itemSelectionChanged.connect(self._on_selection_changed)
        layout.addWidget(self.list_widget)

        buttons_row = QHBoxLayout()
        self.use_button = QPushButton(tr("profiles_dialog.use_button"))
        self.use_button.clicked.connect(self._on_use_clicked)
        buttons_row.addWidget(self.use_button)
        self.add_button = QPushButton(tr("profiles_dialog.add_button"))
        self.add_button.clicked.connect(self._on_add_clicked)
        buttons_row.addWidget(self.add_button)
        self.edit_button = QPushButton(tr("profiles_dialog.edit_button"))
        self.edit_button.clicked.connect(self._on_edit_clicked)
        buttons_row.addWidget(self.edit_button)
        self.delete_button = QPushButton(tr("profiles_dialog.delete_button"))
        self.delete_button.clicked.connect(self._on_delete_clicked)
        buttons_row.addWidget(self.delete_button)
        layout.addLayout(buttons_row)

        close_buttons = QDialogButtonBox()
        close_buttons.addButton(tr("profiles_dialog.close_button"), QDialogButtonBox.AcceptRole)
        close_buttons.accepted.connect(self.accept)
        layout.addWidget(close_buttons)

        self._reload_list()

    def _reload_list(self) -> None:
        self.list_widget.clear()
        for profile in config.list_profiles():
            label = profile["name"]
            if self.active_profile is not None and profile["id"] == self.active_profile["id"]:
                label += tr("profiles_dialog.active_suffix")
            elif instance_lock.is_profile_locked_elsewhere(profile["id"]):
                label += tr("profiles_dialog.locked_suffix")
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, profile)
            self.list_widget.addItem(item)
        # QListWidget sélectionne automatiquement la première ligne dès
        # qu'un item y est ajouté : sans ce clearSelection(), les boutons
        # Utiliser/Modifier/Supprimer restaient actifs et agissaient sur le
        # premier profil de la liste même sans clic explicite de
        # l'utilisateur (bug signalé le 2026-07-22). setCurrentRow(-1) seul
        # ne suffit pas : currentItem() continue de renvoyer le premier item
        # tant que clearSelection() n'a pas aussi vidé la sélection.
        self.list_widget.clearSelection()
        self.list_widget.setCurrentRow(-1)
        self._on_selection_changed()

    def _current_profile(self) -> dict | None:
        items = self.list_widget.selectedItems()
        return items[0].data(Qt.UserRole) if items else None

    def _on_selection_changed(self, *_args) -> None:
        has_selection = self._current_profile() is not None
        self.use_button.setEnabled(has_selection)
        self.edit_button.setEnabled(has_selection)
        self.delete_button.setEnabled(has_selection)

    def _on_add_clicked(self) -> None:
        dialog = ProfileEditDialog(self)
        if dialog.exec_() != QDialog.Accepted:
            return
        name = dialog.profile_name()
        api_key = dialog.api_key()
        if not name or not api_key:
            QMessageBox.warning(
                self, tr("profiles_dialog.missing_fields_title"), tr("profiles_dialog.missing_fields_message")
            )
            return
        if config.find_profile_by_name(name) is not None:
            QMessageBox.warning(
                self, tr("profiles_dialog.duplicate_name_title"), tr("profiles_dialog.duplicate_name_message", name=name)
            )
            return
        duplicate = config.find_profile_by_api_key(api_key)
        if duplicate is not None:
            QMessageBox.warning(
                self,
                tr("profiles_dialog.duplicate_key_title"),
                tr("profiles_dialog.duplicate_key_message", name=duplicate["name"]),
            )
            return
        profile_id = str(uuid.uuid4())
        if not config.save_profile_api_key(profile_id, api_key):
            QMessageBox.critical(
                self, tr("profiles_dialog.save_error_title"), tr("profiles_dialog.save_error_message")
            )
            return
        # config.add_profile() relit et réécrit la liste sous le verrou
        # inter-processus de settings.json : un list_profiles() suivi d'un
        # save_profiles() ici perdait le profil ajouté au même moment par une
        # autre instance (course fermée le 2026-07-22).
        try:
            config.add_profile({"id": profile_id, "name": name, "model": dialog.profile_model()})
        except OSError as exc:
            # Profil non enregistré : retire la clé tout juste créée, sinon
            # orpheline dans le Gestionnaire d'identification Windows.
            config.delete_profile_api_key(profile_id)
            QMessageBox.critical(
                self,
                tr("profiles_dialog.save_error_title"),
                tr("profiles_dialog.settings_error_message", error=exc),
            )
            return
        self._reload_list()

    def _on_edit_clicked(self) -> None:
        profile = self._current_profile()
        if profile is None:
            return
        is_active_here = self.active_profile is not None and self.active_profile["id"] == profile["id"]
        if is_active_here and self._generation_in_progress:
            QMessageBox.warning(
                self,
                tr("profiles_dialog.in_use_title"),
                tr("profiles_dialog.in_use_generation_message", name=profile["name"]),
            )
            return
        if not is_active_here and not instance_lock.acquire_profile_lock(profile["id"]):
            QMessageBox.warning(
                self,
                tr("profiles_dialog.in_use_title"),
                tr("profiles_dialog.locked_message", name=profile["name"]),
            )
            return
        # Le verrou pris ci-dessus (profil non actif dans cette fenêtre) est
        # conservé pendant toute la durée du sous-dialogue d'édition, puis
        # relâché dans le finally : le relâcher aussitôt (comme avant le
        # 2026-07-22) rouvrait une fenêtre de course à échelle humaine - une
        # autre instance pouvait s'attribuer ce profil pendant que
        # l'utilisateur éditait, et la validation écrasait alors la clé d'un
        # profil devenu actif ailleurs.
        try:
            current_api_key = config.load_profile_api_key(profile["id"])
            dialog = ProfileEditDialog(
                self,
                current_name=profile["name"],
                current_api_key=current_api_key,
                current_model=profile.get("model", MODEL_NAME),
            )
            if dialog.exec_() != QDialog.Accepted:
                return
            name = dialog.profile_name()
            api_key = dialog.api_key()
            model = dialog.profile_model()
            if not name or not api_key:
                QMessageBox.warning(
                    self, tr("profiles_dialog.missing_fields_title"), tr("profiles_dialog.missing_fields_message")
                )
                return
            if config.find_profile_by_name(name, exclude_profile_id=profile["id"]) is not None:
                QMessageBox.warning(
                    self, tr("profiles_dialog.duplicate_name_title"), tr("profiles_dialog.duplicate_name_message", name=name)
                )
                return
            duplicate = config.find_profile_by_api_key(api_key, exclude_profile_id=profile["id"])
            if duplicate is not None:
                QMessageBox.warning(
                    self,
                    tr("profiles_dialog.duplicate_key_title"),
                    tr("profiles_dialog.duplicate_key_message", name=duplicate["name"]),
                )
                return
            if not config.save_profile_api_key(profile["id"], api_key):
                QMessageBox.critical(
                    self, tr("profiles_dialog.save_error_title"), tr("profiles_dialog.save_error_message")
                )
                return
            # config.rename_profile()/update_profile_model() relisent et
            # réécrivent la liste sous le verrou inter-processus de
            # settings.json (voir _on_add_clicked()).
            try:
                config.rename_profile(profile["id"], name)
                config.update_profile_model(profile["id"], model)
            except OSError as exc:
                QMessageBox.critical(
                    self,
                    tr("profiles_dialog.save_error_title"),
                    tr("profiles_dialog.settings_error_message", error=exc),
                )
                return
            if self.active_profile is not None and self.active_profile["id"] == profile["id"]:
                self.active_profile = {"id": profile["id"], "name": name, "model": model}
                if self._quota_tracker is not None:
                    self._quota_tracker.switch_context(api_key, model)
                self.active_profile_changed.emit()
        finally:
            if not is_active_here:
                instance_lock.release_profile_lock(profile["id"])
        self._reload_list()

    def _on_delete_clicked(self) -> None:
        profile = self._current_profile()
        if profile is None:
            return
        is_active_here = self.active_profile is not None and self.active_profile["id"] == profile["id"]
        if is_active_here and self._generation_in_progress:
            QMessageBox.warning(
                self,
                tr("profiles_dialog.in_use_title"),
                tr("profiles_dialog.in_use_generation_message", name=profile["name"]),
            )
            return
        if not is_active_here and not instance_lock.acquire_profile_lock(profile["id"]):
            QMessageBox.warning(
                self,
                tr("profiles_dialog.in_use_title"),
                tr("profiles_dialog.locked_message", name=profile["name"]),
            )
            return
        # Le verrou pris ci-dessus (profil non actif dans cette fenêtre) est
        # conservé pendant toute la durée de la confirmation, puis relâché
        # dans le finally : le relâcher aussitôt (comme avant le 2026-07-22)
        # laissait une autre instance s'attribuer ce profil pendant que la
        # confirmation restait ouverte, et le clic sur "Supprimer" effaçait
        # alors la clé keyring d'un profil activement utilisé ailleurs. Après
        # une suppression effective, ce release retire aussi le fichier de
        # verrou du profil disparu, qui ne serait sinon nettoyé par personne.
        try:
            confirm = QMessageBox(self)
            confirm.setWindowTitle(tr("profiles_dialog.delete_confirm_title"))
            confirm.setText(tr("profiles_dialog.delete_confirm_message", name=profile["name"]))
            yes_button = confirm.addButton(tr("profiles_dialog.delete_confirm_yes"), QMessageBox.YesRole)
            confirm.addButton(tr("profiles_dialog.delete_confirm_no"), QMessageBox.NoRole)
            confirm.exec_()
            if confirm.clickedButton() is not yes_button:
                return
            # config.remove_profile() relit et réécrit la liste sous le verrou
            # inter-processus de settings.json (voir _on_add_clicked()). Fait
            # avant la suppression de la clé, irréversible : si settings.json
            # est inaccessible, le profil reste entier et utilisable.
            try:
                config.remove_profile(profile["id"])
            except OSError as exc:
                QMessageBox.critical(
                    self,
                    tr("profiles_dialog.save_error_title"),
                    tr("profiles_dialog.settings_error_message", error=exc),
                )
                return
            config.delete_profile_api_key(profile["id"])
            if self.active_profile is not None and self.active_profile["id"] == profile["id"]:
                instance_lock.release_profile_lock(profile["id"])
                self.active_profile = None
                self.active_profile_changed.emit()
        finally:
            if not is_active_here:
                instance_lock.release_profile_lock(profile["id"])
        self._reload_list()

    def _on_use_clicked(self) -> None:
        profile = self._current_profile()
        if profile is None:
            return
        if self.active_profile is not None and self.active_profile["id"] == profile["id"]:
            return
        # Changer de profil actif pendant une génération est refusé (ajouté
        # le 2026-07-22, même garde-fou que Modifier/Supprimer). Protection
        # locale à CETTE instance uniquement (generation_in_progress vient de
        # self.worker.isRunning() de cette fenêtre, voir _prompt_for_api_key)
        # : le switch_context() ci-dessous rebasculerait aussitôt le suivi de
        # quota sur le fichier de la nouvelle clé alors que le worker de
        # cette même fenêtre continue d'enregistrer les requêtes de la
        # génération en cours (lancée avec l'ancienne clé), créditant le
        # mauvais compte ; et le verrou de l'ancien profil serait libéré
        # alors que sa clé est encore activement utilisée par CETTE
        # instance, permettant à une autre instance de prendre ce profil et
        # d'utiliser la même clé en parallèle de la génération en cours.
        if self._generation_in_progress:
            QMessageBox.warning(
                self,
                tr("profiles_dialog.in_use_title"),
                tr("profiles_dialog.switch_during_generation_message"),
            )
            return
        if not instance_lock.acquire_profile_lock(profile["id"]):
            QMessageBox.warning(
                self, tr("profiles_dialog.locked_title"), tr("profiles_dialog.locked_message", name=profile["name"])
            )
            return
        if self.active_profile is not None:
            instance_lock.release_profile_lock(self.active_profile["id"])
        self.active_profile = profile
        api_key = config.load_profile_api_key(profile["id"])
        # Si la clé n'est pas lisible ici (Gestionnaire d'identification
        # Windows indisponible), active_profile est quand même mis à jour
        # ci-dessus (l'utilisateur a bien choisi ce profil), mais
        # quota_tracker doit rester sur son état actuel plutôt que de rester
        # signalé comme bascule effectuée sans que le suivi de quota affiché
        # ne corresponde réellement au nouveau profil actif (audit du
        # 2026-07-22) : à défaut de pouvoir basculer proprement, mieux vaut
        # ne pas basculer du tout que de laisser l'affichage désynchronisé
        # entre le nom de profil affiché et le compteur de quota affiché.
        if api_key and self._quota_tracker is not None:
            self._quota_tracker.switch_context(api_key, profile.get("model", MODEL_NAME))
        self.active_profile_changed.emit()
        self._reload_list()


class QuotaLimitsDialog(QDialog):
    """Boîte de dialogue pour ajuster manuellement les limites RPM/TPM/RPD
    affichées dans l'application, si Google modifie le palier gratuit."""

    def __init__(
        self,
        parent=None,
        current_rpm: int = 0,
        current_tpm: int = 0,
        current_rpd: int = 0,
        model_name: str = MODEL_NAME,
    ):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("quota_limits_dialog.window_title"))
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)

        model_label = QLabel(tr("quota_limits_dialog.model_label", model_name=model_name))
        model_label.setStyleSheet("font-size: 14px;")
        model_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(model_label)

        info = QLabel(tr("quota_limits_dialog.info"))
        info.setStyleSheet("font-size: 14px;")
        info.setWordWrap(True)
        info.setOpenExternalLinks(True)
        info.setAlignment(Qt.AlignCenter)
        layout.addWidget(info)

        layout.addSpacing(16)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldsStayAtSizeHint)

        rpm_label = QLabel(tr("quota_limits_dialog.rpm_label"))
        rpm_label.setStyleSheet("font-size: 14px; font-weight: bold;")
        self.rpm_input = QSpinBox()
        self.rpm_input.setRange(1, 100_000)
        self.rpm_input.setValue(current_rpm)
        self.rpm_input.setFixedWidth(100)
        form.addRow(rpm_label, self.rpm_input)

        tpm_label = QLabel(tr("quota_limits_dialog.tpm_label"))
        tpm_label.setStyleSheet("font-size: 14px; font-weight: bold;")
        self.tpm_input = QSpinBox()
        self.tpm_input.setRange(1, 100_000_000)
        self.tpm_input.setSingleStep(1000)
        self.tpm_input.setValue(current_tpm)
        self.tpm_input.setFixedWidth(100)
        form.addRow(tpm_label, self.tpm_input)

        rpd_label = QLabel(tr("quota_limits_dialog.rpd_label"))
        rpd_label.setStyleSheet("font-size: 14px; font-weight: bold;")
        self.rpd_input = QSpinBox()
        self.rpd_input.setRange(1, 1_000_000)
        self.rpd_input.setValue(current_rpd)
        self.rpd_input.setFixedWidth(100)
        form.addRow(rpd_label, self.rpd_input)

        form_row = QHBoxLayout()
        form_row.addStretch()
        form_row.addLayout(form)
        form_row.addStretch()
        layout.addLayout(form_row)

        buttons = QDialogButtonBox()
        buttons.addButton(tr("quota_limits_dialog.ok_button"), QDialogButtonBox.AcceptRole)
        buttons.addButton(tr("quota_limits_dialog.cancel_button"), QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def limits(self) -> tuple[int, int, int]:
        return self.rpm_input.value(), self.tpm_input.value(), self.rpd_input.value()


def _prompt_tabs() -> tuple[tuple[str, str, str], ...]:
    return tuple(
        (key, tr(f"prompts_dialog.tabs.{key}.title"), tr(f"prompts_dialog.tabs.{key}.explanation"))
        for key in ("full_report", "chapter_summary", "consolidation")
    )


class PromptsDialog(QDialog):
    """Fenêtre permettant de consulter et modifier les prompts envoyés à
    Gemini. Chaque prompt a sa propre zone de saisie et son propre bouton de
    réinitialisation (n'affecte que cette zone). Le bouton de sauvegarde est
    inactif tant qu'aucun texte n'a été modifié par rapport à l'état initial
    (personnalisé ou par défaut) de la fenêtre, pour ne jamais graver de
    personnalisation identique au prompt par défaut du moment - voir
    prompts_store.save_custom_prompts. De même, le bouton de réinitialisation
    de chaque onglet est inactif tant que son texte affiché est déjà celui
    par défaut."""

    def __init__(self, parent=None, current_prompts: dict[str, str] | None = None, profile_id: str | None = None):
        super().__init__(parent)
        self._profile_id = profile_id
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("prompts_dialog.window_title"))
        self.resize(750, 680)

        current_prompts = current_prompts or {}

        layout = QVBoxLayout(self)

        warning = QLabel(tr("prompts_dialog.warning"))
        warning.setWordWrap(True)
        warning.setAlignment(Qt.AlignJustify)
        warning.setStyleSheet("color: #b02a2a; font-weight: bold; font-size: 14px;")
        layout.addWidget(warning)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, stretch=1)

        buttons = QDialogButtonBox()
        self._save_button = buttons.addButton(tr("prompts_dialog.save_button"), QDialogButtonBox.AcceptRole)
        self._save_button.setEnabled(False)
        buttons.addButton(tr("prompts_dialog.cancel_button"), QDialogButtonBox.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        self._text_edits: dict[str, QTextEdit] = {}
        self._initial_texts: dict[str, str] = {}
        self._reset_buttons: dict[str, QPushButton] = {}
        for key, tab_title, tab_explanation in _prompt_tabs():
            initial_text = current_prompts.get(key, "") or default_prompt_templates()[key]
            self._initial_texts[key] = initial_text
            self._build_tab(key, tab_title, tab_explanation, initial_text)

        layout.addWidget(buttons)

    def _build_tab(self, key: str, tab_title: str, tab_explanation: str, initial_text: str) -> QTextEdit:
        tab = QWidget()
        tab_layout = QVBoxLayout(tab)

        explanation = QLabel(tab_explanation)
        explanation.setWordWrap(True)
        explanation.setStyleSheet("color: #555; font-style: italic;")
        tab_layout.addWidget(explanation)

        text_edit = QTextEdit()
        # setFont AVANT tout setPlainText : setPlainText réinitialise le
        # document en repartant de la police par défaut du widget, donc sans
        # cet appel initial, un futur reset retomberait sur la police système
        # même si le format de caractère est corrigé après coup.
        text_edit.setFont(QFont("Courier New"))

        def _set_prompt_text(text: str) -> None:
            # setFontFamily (ou setCurrentFont) ne s'applique qu'au point
            # d'insertion courant, sans garantie d'effet sur le texte du
            # document une fois setPlainText appelé : on force donc
            # explicitement la police sur tout le document déjà rempli, en
            # sélectionnant tout son contenu après coup. document().setDefaultFont
            # et un repaint forcé du viewport, en plus du mergeCharFormat,
            # pour contourner un défaut de rafraîchissement du rendu observé
            # sur certaines machines (texte affiché dans une police différente
            # de l'état logique du widget tant qu'aucun repaint n'est forcé).
            courier = QFont("Courier New")
            text_edit.document().setDefaultFont(courier)
            text_edit.setPlainText(text)
            cursor = text_edit.textCursor()
            cursor.select(QTextCursor.Document)
            char_format = cursor.charFormat()
            char_format.setFontFamily("Courier New")
            cursor.mergeCharFormat(char_format)
            text_edit.setCurrentFont(courier)
            text_edit.viewport().update()
            text_edit.update()

        tab_layout.addWidget(text_edit)
        _set_prompt_text(initial_text)

        reset_row = QHBoxLayout()
        reset_row.addStretch()
        reset_button = QPushButton(tr("prompts_dialog.reset_button"))
        reset_button.clicked.connect(lambda: self._on_reset_clicked(key, _set_prompt_text))
        reset_row.addWidget(reset_button)
        tab_layout.addLayout(reset_row)
        self._reset_buttons[key] = reset_button
        self._text_edits[key] = text_edit

        text_edit.textChanged.connect(lambda: self._on_text_changed(key))
        self._on_text_changed(key)

        self.tabs.addTab(tab, tab_title)
        return text_edit

    def _on_reset_clicked(self, key: str, set_text) -> None:
        # Effacement immédiat et permanent sur disque, indépendant du bouton
        # Sauvegarder/Annuler de la fenêtre : comportement voulu, "Réinitialiser"
        # doit agir tout de suite plutôt qu'attendre la validation du dialogue.
        default_text = default_prompt_templates()[key]
        try:
            reset_custom_prompt(i18n.current_language(), key, self._profile_id)
        except OSError as exc:
            QMessageBox.critical(
                self,
                tr("prompts_dialog.save_error_title"),
                tr("prompts_dialog.save_error_message", error=exc),
            )
            return
        self._initial_texts[key] = default_text
        set_text(default_text)

    def _on_text_changed(self, key: str) -> None:
        current_text = self._text_edits[key].toPlainText()
        self._reset_buttons[key].setEnabled(current_text != default_prompt_templates()[key])
        any_modified = any(
            self._text_edits[k].toPlainText() != self._initial_texts[k] for k in self._text_edits
        )
        self._save_button.setEnabled(any_modified)

    def prompts(self) -> dict[str, str]:
        """Renvoie les prompts saisis. Une valeur identique au défaut équivaut
        à une réinitialisation (voir prompts_store.save_custom_prompts)."""
        return {key: text_edit.toPlainText() for key, text_edit in self._text_edits.items()}


SUPPORTED_EXTENSIONS = (".epub", ".pdf")
REPORT_EXTENSION = ".dstl"
# Ancienne extension des fiches (avant la migration vers .dstl) : toujours
# reconnue en lecture pour ne jamais casser les fiches existantes des
# utilisateurs, mais plus jamais utilisée en écriture (voir _load_report_from_path
# qui migre automatiquement chaque fiche ouverte sous cette extension).
LEGACY_REPORT_EXTENSION = ".distillat.json"
DROPPABLE_EXTENSIONS = SUPPORTED_EXTENSIONS + (REPORT_EXTENSION, LEGACY_REPORT_EXTENSION)


def _is_report_path(path: str) -> bool:
    """True si le chemin correspond à une fiche Distillat, format actuel
    (.dstl) ou ancien format encore reconnu en lecture (.distillat.json)."""
    lower_path = path.lower()
    return lower_path.endswith(REPORT_EXTENSION) or lower_path.endswith(LEGACY_REPORT_EXTENSION)


class DropZone(QLabel):
    """Zone de glisser-déposer pour les fichiers EPUB/PDF (à résumer) et les
    fiches Distillat déjà générées (.dstl, ou l'ancien format .distillat.json
    encore reconnu, à ouvrir directement)."""

    _ICON_HTML = None  # balise <img> en data URI, construite une fois au premier usage

    def __init__(self, on_file_dropped, on_report_dropped, parent=None):
        super().__init__(parent)
        self.on_file_dropped = on_file_dropped
        self.on_report_dropped = on_report_dropped
        self.busy = False
        self.setAcceptDrops(True)
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumHeight(180)
        self.setTextFormat(Qt.RichText)
        self._set_message(tr("drop_zone.prompt"))
        self._set_style(active=False)

    @classmethod
    def _icon_html(cls) -> str:
        if cls._ICON_HTML is None:
            icon_path = config.get_app_icon_path()
            pixmap = QPixmap(str(icon_path)) if icon_path.exists() else QPixmap()
            if pixmap.isNull():
                cls._ICON_HTML = ""
            else:
                pixmap = pixmap.scaledToHeight(64, Qt.SmoothTransformation)
                buffer = QBuffer()
                buffer.open(QIODevice.WriteOnly)
                pixmap.save(buffer, "PNG")
                data_base64 = buffer.data().toBase64().data().decode("ascii")
                cls._ICON_HTML = f'<img src="data:image/png;base64,{data_base64}"><br><br>'
        return cls._ICON_HTML

    def _set_message(self, message: str) -> None:
        self.setText(f"{self._icon_html()}{message}")

    def set_busy(self, busy: bool) -> None:
        """Désactive le dépôt et le clic (choix de fichier) tant qu'un résumé
        est en cours de génération, pour éviter de remplacer le fichier
        sélectionné ou d'écraser la fiche affichée pendant le traitement."""
        self.busy = busy
        if busy:
            self._set_message(tr("drop_zone.busy"))
        else:
            self._set_message(tr("drop_zone.prompt"))

    def _set_style(self, active: bool) -> None:
        border_color = "#4a90d9" if active else "#9aa5b1"
        background = "#eaf2fb" if active else "#f7f9fb"
        self.setStyleSheet(
            f"""
            QLabel {{
                border: 2px dashed {border_color};
                border-radius: 12px;
                background-color: {background};
                font-size: 15px;
                color: #333;
                padding: 20px;
            }}
            """
        )

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self.busy:
            event.ignore()
            return
        if event.mimeData().hasUrls():
            urls = event.mimeData().urls()
            if any(url.toLocalFile().lower().endswith(DROPPABLE_EXTENSIONS) for url in urls):
                self._set_style(active=True)
                event.acceptProposedAction()
                return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._set_style(active=False)

    def dropEvent(self, event: QDropEvent) -> None:
        self._set_style(active=False)
        urls = event.mimeData().urls()
        for url in urls:
            path = url.toLocalFile()
            lower_path = path.lower()
            if _is_report_path(path):
                event.acceptProposedAction()
                # Le traitement réel (qui peut ouvrir un QMessageBox modal via
                # _confirm_discard_unsaved_report) est différé après la fin du
                # dropEvent : ouvrir un dialogue modal en plein milieu du
                # traitement OLE du drag-and-drop natif Windows fait planter
                # l'application.
                QTimer.singleShot(0, lambda p=path: self.on_report_dropped(p))
                return
            if lower_path.endswith(SUPPORTED_EXTENSIONS):
                event.acceptProposedAction()
                QTimer.singleShot(0, lambda p=path: self.on_file_dropped(p))
                return
        event.ignore()

    def mousePressEvent(self, event) -> None:
        if self.busy:
            return
        default_dir = config.load_last_book_dir()
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("drop_zone.file_dialog_title"),
            str(default_dir) if default_dir else "",
            tr("drop_zone.file_dialog_filter"),
        )
        if not path:
            return
        config.save_last_book_dir(Path(path).parent)
        if _is_report_path(path):
            self.on_report_dropped(path)
        else:
            self.on_file_dropped(path)


def _style_display_paragraphs(text_edit: QTextEdit, margin: float = 8.0) -> None:
    """Justifie le texte affiché et ajoute un espacement visuel sous chaque
    paragraphe. Purement cosmétique : le format de bloc n'est pas restitué par
    toMarkdown ni toPlainText, le texte sauvegardé et l'export PDF restent
    inchangés. Les nouveaux paragraphes créés à la saisie (Entrée) héritent du
    format du bloc courant."""
    cursor = QTextCursor(text_edit.document())
    while True:
        block_format = cursor.blockFormat()
        block_format.setBottomMargin(margin)
        block_format.setAlignment(Qt.AlignJustify)
        cursor.setBlockFormat(block_format)
        if not cursor.movePosition(QTextCursor.NextBlock):
            break


def _heading_prefix(line: str) -> str:
    for marker in ("### ", "## ", "# "):
        if line.startswith(marker):
            return marker
    return ""


def _from_display_plain_text(plain_text: str, source_text: str) -> str:
    """Reconstruit le texte à sauvegarder à partir du texte réellement affiché
    (toPlainText : un vrai retour à la ligne par paragraphe ou titre, jamais de
    retour ajouté par un simple wrap visuel de l'affichage, contrairement à
    toMarkdown qui recoupe artificiellement les lignes trop longues autour de
    80 colonnes). toPlainText ne restitue pas les balises #/##/### (le titre
    n'est rendu qu'en gras/grande taille) : chaque bloc réaffiché est donc
    réassocié dans l'ordre au préfixe du bloc correspondant dans le texte
    source d'origine, pour ne reporter que les vraies éditions de
    l'utilisateur, jamais un artefact de mise en forme visuelle. Un bloc non
    modifié reprend sa ligne source telle quelle : toPlainText remplace les
    espaces insécables par des espaces simples."""
    source_blocks = [line.strip() for line in source_text.splitlines() if line.strip()]
    source_prefixes = [_heading_prefix(line) for line in source_blocks]
    displayed_blocks = [line.strip() for line in plain_text.splitlines() if line.strip()]

    result: list[str] = []
    for index, block in enumerate(displayed_blocks):
        prefix = source_prefixes[index] if index < len(source_prefixes) else ""
        if index < len(source_blocks):
            displayed_source = source_blocks[index][len(prefix):].replace("\u00a0", " ").strip()
            if block == displayed_source:
                result.append(source_blocks[index])
                continue
        # Si l'utilisateur a tapé le # lui-même (nouveau titre), pas de double préfixe.
        result.append(block if prefix and block.startswith(prefix) else prefix + block)
    return "\n".join(result)


def _set_display_text(text_edit: QTextEdit, text: str) -> None:
    """Affiche le texte stocké (une ligne = un paragraphe ou un titre #),
    exactement un bloc par ligne non vide, seuls les titres #/##/### étant
    interprétés : même lecture ligne à ligne que l'export PDF. N'utilise
    volontairement pas setMarkdown(), qui interprétait aussi le reste du texte
    (tiret de dialogue pris pour une puce, "1984. " pour un numéro de liste,
    astérisques, balises HTML...) : ces caractères disparaissaient alors de la
    fiche à la sauvegarde suivante, et une ligne "***" décalait tous les
    titres suivants dans _from_display_plain_text(). Le texte étant inséré
    littéralement, un lien ou une image Markdown présent dans le texte généré
    par Gemini (donc influençable par le contenu du livre) ne peut pas non
    plus faire charger un fichier local."""
    document = text_edit.document()
    # Le remplissage ne doit pas être annulable par Ctrl+Z.
    document.setUndoRedoEnabled(False)
    text_edit.clear()
    cursor = QTextCursor(document)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        prefix = _heading_prefix(line)
        block_format = QTextBlockFormat()
        char_format = QTextCharFormat()
        if prefix:
            # Mêmes propriétés que celles posées par setMarkdown() pour un titre.
            level = len(prefix) - 1
            block_format.setHeadingLevel(level)
            char_format.setProperty(QTextFormat.FontSizeAdjustment, 4 - level)
            char_format.setFontWeight(QFont.Bold)
        else:
            block_format.setTopMargin(8.0)
        if index == 0:
            cursor.setBlockFormat(block_format)
            cursor.setBlockCharFormat(char_format)
        else:
            cursor.insertBlock(block_format, char_format)
        cursor.insertText(line[len(prefix):].strip(), char_format)
    _style_display_paragraphs(text_edit)
    document.setUndoRedoEnabled(True)
    text_edit.moveCursor(QTextCursor.Start)


class AutoHeightTextEdit(QTextEdit):
    """QTextEdit qui ajuste sa hauteur à son contenu, y compris au tout premier
    affichage : resizeEvent se déclenche dès que la largeur réelle du widget
    est connue, contrairement à un simple recalcul sur textChanged qui utilise
    une largeur provisoire tant que le widget n'a pas été posé par le layout."""

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._adjust_height()

    def _adjust_height(self) -> None:
        self.document().setTextWidth(self.viewport().width())
        margins = self.contentsMargins()
        height = self.document().size().height() + margins.top() + margins.bottom()
        if self.height() != int(height):
            self.setFixedHeight(int(height))


class PendingResumesDialog(QDialog):
    """Liste au démarrage les livres dont une génération précédente s'est
    arrêtée en cours de route (voir generation_resume), pour proposer de
    reprendre l'un d'eux là où il en était plutôt que de reformuler depuis le
    début les lots de chapitres déjà résumés avec succès. Les verrous de
    livre (voir instance_lock) sont surveillés en direct par un timer : une
    reprise démarrée entre-temps dans une autre instance est marquée "en
    cours dans une autre fenêtre" et cesse d'être sélectionnable, et
    inversement une reprise dont le verrou se libère (fin de génération
    ailleurs, instance qui a planté) redevient sélectionnable sans avoir à
    rouvrir ce dialogue."""

    # Rôles de données portés par chaque entrée de la liste, en plus de
    # l'état de reprise lui-même (Qt.UserRole) : le libellé hors mention de
    # verrou (pour le reconstruire à chaque bascule) et le dernier état de
    # verrou constaté (pour ne retoucher l'entrée que lorsqu'il change).
    _BASE_LABEL_ROLE = Qt.UserRole + 1
    _LOCKED_ROLE = Qt.UserRole + 2

    def __init__(self, states: list, parent=None):
        super().__init__(parent)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setWindowTitle(tr("pending_resumes_dialog.window_title"))
        self.setMinimumWidth(480)
        self.selected_state = None
        self.states_to_clear: list = []

        self._states = states

        layout = QVBoxLayout(self)

        intro = QLabel(tr("pending_resumes_dialog.intro"))
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.list_widget = QListWidget()
        for state in states:
            book_exists = Path(state.book_path).exists()
            label = tr(
                "pending_resumes_dialog.item_label",
                filename=os.path.basename(state.book_path),
                batches_done=state.batches_done,
                batches_total=state.batches_total,
            )
            if not book_exists:
                label += " " + tr("pending_resumes_dialog.item_missing_suffix")
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, state)
            item.setData(self._BASE_LABEL_ROLE, label)
            item.setData(self._LOCKED_ROLE, False)
            if not book_exists:
                item.setForeground(QColor("#b02a2a"))
            self.list_widget.addItem(item)
        self.list_widget.currentRowChanged.connect(self._on_selection_changed)
        layout.addWidget(self.list_widget)

        buttons_layout = QHBoxLayout()

        self.delete_button = QPushButton(tr("pending_resumes_dialog.delete_button"))
        self.delete_button.setEnabled(False)
        self.delete_button.clicked.connect(self._on_delete_clicked)
        buttons_layout.addWidget(self.delete_button)

        buttons_layout.addStretch(1)

        self.close_button = QPushButton(tr("pending_resumes_dialog.close_button"))
        self.close_button.clicked.connect(self.reject)
        buttons_layout.addWidget(self.close_button)

        self.resume_button = QPushButton(tr("pending_resumes_dialog.resume_button"))
        self.resume_button.setEnabled(False)
        self.resume_button.clicked.connect(self._on_resume_clicked)
        buttons_layout.addWidget(self.resume_button)

        layout.addLayout(buttons_layout)

        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(0)

        self.delete_button.setAutoDefault(False)
        self.close_button.setAutoDefault(False)
        self.resume_button.setAutoDefault(False)
        self.close_button.setFocus()

        self._locks_timer = QTimer(self)
        self._locks_timer.setInterval(1000)
        self._locks_timer.timeout.connect(self._refresh_locked_states)
        self._locks_timer.start()
        self._refresh_locked_states()

    def _current_state(self):
        item = self.list_widget.currentItem()
        if item is None:
            return None
        return item.data(Qt.UserRole)

    def _refresh_locked_states(self) -> None:
        """Relit l'état des verrous de livre (lecture seule, jamais de prise
        de verrou par effet de bord, voir instance_lock.is_book_locked_elsewhere)
        et ne retouche une entrée que si son état a réellement changé."""
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            state = item.data(Qt.UserRole)
            locked = instance_lock.is_book_locked_elsewhere(state.book_hash)
            if locked == bool(item.data(self._LOCKED_ROLE)):
                continue
            item.setData(self._LOCKED_ROLE, locked)
            label = item.data(self._BASE_LABEL_ROLE)
            if locked:
                label += " " + tr("pending_resumes_dialog.item_locked_suffix")
            item.setText(label)
            if locked:
                item.setForeground(QColor("#888888"))
            elif not Path(state.book_path).exists():
                item.setForeground(QColor("#b02a2a"))
            else:
                # Efface le rôle pour revenir à la couleur par défaut de la
                # liste, plutôt que d'imposer un noir figé.
                item.setData(Qt.ForegroundRole, None)
        self._update_buttons()

    def _on_selection_changed(self, row: int) -> None:
        self._update_buttons()

    def _update_buttons(self) -> None:
        state = self._current_state()
        item = self.list_widget.currentItem()
        locked = item is not None and bool(item.data(self._LOCKED_ROLE))
        self.delete_button.setEnabled(state is not None and not locked)
        self.resume_button.setEnabled(
            state is not None and not locked and Path(state.book_path).exists()
        )

    def _on_delete_clicked(self) -> None:
        state = self._current_state()
        if state is None:
            return
        # Revérification synchrone : le timer d'une seconde peut ne pas avoir
        # encore relevé un verrou tout juste posé par une autre instance.
        if instance_lock.is_book_locked_elsewhere(state.book_hash):
            self._refresh_locked_states()
            return
        self.states_to_clear.append(state)
        row = self.list_widget.currentRow()
        self.list_widget.takeItem(row)
        if self.list_widget.count() == 0:
            self.reject()

    def _on_resume_clicked(self) -> None:
        state = self._current_state()
        if state is None:
            return
        # Même revérification synchrone que pour la suppression ci-dessus.
        if instance_lock.is_book_locked_elsewhere(state.book_hash):
            self._refresh_locked_states()
            return
        self.selected_state = state
        self.accept()


class ClickableLabel(QLabel):
    """QLabel qui déclenche un callback au clic gauche, quand `enabled` est
    vrai (utilisé pour le nom du fichier sélectionné : cliquer ouvre
    l'explorateur Windows sur ce fichier, mais seulement s'il y en a un)."""

    def __init__(self, on_click, parent=None):
        super().__init__(parent)
        self.on_click = on_click
        self.enabled_for_click = False

    def set_click_enabled(self, enabled: bool) -> None:
        self.enabled_for_click = enabled
        self.setCursor(Qt.PointingHandCursor if enabled else Qt.ArrowCursor)

    def mousePressEvent(self, event) -> None:
        if self.enabled_for_click and event.button() == Qt.LeftButton:
            self.on_click()
            return
        super().mousePressEvent(event)


class _InstantTooltipFilter(QObject):
    """Event filter affichant le tooltip d'un widget dès l'entrée du curseur
    (QEvent.Enter), sans attendre le délai de survol par défaut de Qt
    (~700ms) que QEvent.ToolTip respecte de toute façon même intercepté :
    seul QEvent.Enter, émis immédiatement au survol, permet un affichage
    réellement instantané. Pour un avertissement qui doit être vu tout de
    suite plutôt que découvert par hasard."""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Enter and watched.toolTip():
            QToolTip.showText(QCursor.pos(), watched.toolTip(), watched)
        elif event.type() == QEvent.Leave:
            QToolTip.hideText()
        return super().eventFilter(watched, event)


def warn_if_settings_were_corrupt() -> None:
    """Avertit, une seule fois, que settings.json était illisible et a été mis
    de côté (voir config.take_corrupt_settings_backup())."""
    backup_path = config.take_corrupt_settings_backup()
    if backup_path is None:
        return
    QMessageBox.warning(
        QApplication.activeWindow(),
        tr("main_window.corrupt_settings_title"),
        tr("main_window.corrupt_settings_message", path=backup_path),
    )


class MainWindow(QMainWindow):
    def __init__(self, initial_report_path: str | None = None):
        super().__init__()
        self.setWindowTitle(tr("main_window.window_title", version=VERSION))
        # Sans ceci, Qt calcule automatiquement une taille minimale à partir
        # du contenu du layout (header, onglets...), assez grande pour
        # empêcher Windows Snap de réduire la fenêtre à 1/4 d'écran sur
        # certains moniteurs. Cette valeur ne force aucune réorganisation du
        # contenu : elle autorise seulement Qt/Windows à redimensionner plus
        # petit que ce calcul automatique ; le contenu peut alors se
        # chevaucher ou être partiellement coupé en dessous de sa taille
        # confortable, comme pour toute fenêtre Windows redimensionnée
        # au-delà de son contenu.
        self.setMinimumSize(400, 300)
        self._size_to_available_screen()

        self.selected_book_path: str | None = None
        # Hash du livre en attente de reprise dont cette instance detient le
        # verrou par simple selection (avant meme de cliquer "Resumer"), pour
        # qu'une autre instance le voie deja verrouille des cet instant
        # plutot que seulement au demarrage effectif de la generation (voir
        # _lock_selected_resume_state()/_release_selected_resume_lock() et
        # SummarizeWorker.acquire_book_lock() pour le verrou pris ensuite par
        # le worker lui-meme, sans conflit puisque meme PID).
        self._selection_locked_book_hash: str | None = None
        self.worker: SummarizeWorker | None = None
        self.last_result: BookReport | None = None
        self._last_result_source_stem: str | None = None
        # Chemin du fichier .distillat.json d'où provient la fiche affichée
        # (None si elle vient d'être générée) : sert de dossier par défaut à
        # l'enregistrement et permet d'écraser la fiche d'origine sans
        # confirmation superflue.
        self._last_report_source_path: Path | None = None
        self._report_dirty = False
        # daily_state_path est un chemin provisoire (aucun compte connu tant
        # qu'aucune génération n'a démarré) : switch_context(), appelée dans
        # _on_summarize_clicked() dès que la clé API est connue, le remplace
        # par le fichier propre à cette clé (un fichier par compte, voir
        # quota_tracker.daily_state_path_for_key() - séparation ajoutée le
        # 2026-07-21 après avoir constaté qu'un changement de clé API en
        # cours de journée continuait sinon d'accumuler sur le même
        # compteur, mélangeant deux comptes Google distincts).
        self.quota_tracker = QuotaTracker(
            daily_state_path=config.get_settings_dir() / ".quota_state_pending.json",
            settings_dir=config.get_settings_dir(),
        )
        # Marqueur de comptage des instances vivantes (voir
        # instance_lock.count_alive_instances()), indépendant du verrou par
        # profil ci-dessous : une instance sans profil actif doit quand même
        # être comptée par le bouton "nouvelle instance" pour respecter
        # instance_lock.MAX_INSTANCES.
        instance_lock.register_instance()
        # Canal d'écoute propre à cette instance (voir
        # _setup_new_instance_channel()), pour recevoir les annonces "nouveau
        # lancement en cours"/"nouvelle instance prête" du mécanisme de
        # désactivation du bouton "nouvelle instance" (voir
        # _broadcast_new_instance_starting()) : ouvert avant
        # _announce_ready_to_all_instances() ci-dessous, sans quoi cette
        # instance ne pourrait jamais recevoir sa propre réactivation ni
        # celle déclenchée par une future instance.
        self._setup_new_instance_channel()
        # Attribue automatiquement à cette instance le premier profil de clé
        # API non verrouillé par une autre instance en cours d'exécution (voir
        # app.instance_lock), pour permettre de lancer plusieurs instances de
        # Distillat en parallèle (une clé différente chacune) sans risquer
        # qu'une instance écrase silencieusement le profil actif d'une autre.
        # Bascule aussi immédiatement le suivi de quota sur le fichier du
        # profil attribué : sans ça, l'affichage du quota au démarrage
        # montrerait encore .quota_state_pending.json (toujours à 0) jusqu'au
        # premier clic sur "Résumer".
        self.active_profile: dict | None = None
        self._resolve_active_profile()
        # Ligne de session dans le journal d'appels API : délimite les
        # lancements de l'application (version, machine, profil de clé API
        # attribué, compteur quotidien tel que rechargé du disque), pour
        # situer chaque génération dans sa session et rendre détectable un
        # double lancement simultané (deux lignes DEMARRAGE sans fermeture
        # entre - le pid, distinguant déjà deux instances, est ajouté
        # automatiquement en préfixe de chaque ligne du journal par
        # _log_api_call(), voir gemini_client.py). Le nom de la machine
        # permet d'attribuer son origine à un log recueilli sur un autre PC
        # (ex : tests croisés sur la machine d'un tiers avec sa propre clé
        # API).
        log_api_event(
            f"application DEMARRAGE version={VERSION} "
            f"machine={platform.node()} "
            f"profil={self.active_profile['name'] if self.active_profile else '(aucun)'} "
            f"requetes_jour_chargees={self.quota_tracker.snapshot().requests_today}"
        )

        self._latest_version_available: str | None = None
        self._elapsed_seconds = 0
        self._last_progress_message = ""
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._on_elapsed_tick)

        # La fenêtre glissante « requêtes/tokens par minute » décroît avec le
        # temps même sans nouvel appel Gemini : sans ce timer, l'affichage
        # restait figé sur la valeur du dernier appel jusqu'à la requête
        # suivante, ce qui est trompeur (ex : « 3/5 requêtes/minute » affiché
        # alors que la fenêtre est en fait redescendue à 0).
        self._quota_refresh_timer = QTimer(self)
        self._quota_refresh_timer.setInterval(2000)
        self._quota_refresh_timer.timeout.connect(
            lambda: self._update_quota_display(self.quota_tracker.snapshot())
        )
        self._quota_refresh_timer.start()

        self._build_ui()
        if initial_report_path is not None:
            self._load_report_from_path(initial_report_path)
        self._update_quota_display(self.quota_tracker.snapshot())
        check_for_updates_on_startup(self)
        # Le bouton "nouvelle instance" démarre désactivé (voir _build_ui()),
        # le temps que cette instance ait fini de s'initialiser : cet appel,
        # tout en fin de __init__(), annonce à toutes les fenêtres vivantes
        # (y compris celle qui a éventuellement servi de lanceur) que cette
        # instance est prête, ce qui réactive leur bouton respectif (voir
        # _announce_ready_to_all_instances() et _on_instance_message()).
        self._announce_ready_to_all_instances()

    def _size_to_available_screen(self) -> None:
        target_width, target_height = 820, 950

        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        if available is None:
            self.resize(target_width, target_height)
            return

        width = min(target_width, available.width())
        height = min(target_height, available.height())
        self.resize(width, height)
        vertical_margin = max(0, (available.height() - height) // 2 - 40)
        base_x = available.x() + (available.width() - width) // 2
        base_y = available.y() + vertical_margin
        # Décalage en cascade selon le nombre d'instances déjà vivantes (voir
        # instance_lock.count_alive_instances(), appelé ici avant
        # instance_lock.register_instance() ci-dessous : il ne compte donc pas
        # encore l'instance en cours de construction, ce qui donne directement
        # son rang parmi les instances déjà ouvertes). Sans ce décalage, une
        # nouvelle instance apparaissait exactement à la même place que la
        # précédente et la masquait totalement (bug signalé le 2026-07-30).
        # La position est bornée pour rester dans l'écran disponible plutôt
        # que de dériver hors champ quand plusieurs instances s'accumulent.
        cascade_step = 40
        offset = instance_lock.count_alive_instances() * cascade_step
        max_x_offset = max(0, available.width() - width)
        max_y_offset = max(0, available.height() - height)
        x = base_x + min(offset, max_x_offset)
        y = base_y + min(offset, max_y_offset)
        self.move(x, y)

    def _on_language_changed(self, index: int) -> None:
        language = self.language_selector.itemData(index)
        if language is None or language == i18n.current_language():
            return
        i18n.set_language(language)
        config.save_language_setting(language)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        """Réapplique les textes statiques (titres, labels fixes, placeholders,
        titres d'onglets, boutons) dans la langue actuellement chargée, sans
        toucher à l'état dynamique actuellement affiché (fiche en cours,
        statut de génération, quota affiché...) qui se retraduira de lui-même
        à sa prochaine mise à jour naturelle."""
        self.setWindowTitle(tr("main_window.window_title", version=VERSION))
        self.title_label.setText(tr("main_window.title_label"))
        self.new_instance_button.setText(tr("main_window.new_instance_button"))
        self.language_label.setText(tr("language_selector.label"))
        self.language_selector.setItemText(0, tr("language_selector.french"))
        self.language_selector.setItemText(1, tr("language_selector.english"))
        self.prompts_button.setText(tr("main_window.prompts_button"))
        self.quota_limits_button.setText(tr("main_window.quota_limits_button"))
        self.api_key_button.setText(tr("main_window.profiles_button"))
        self._update_profile_label()
        self.output_language_hint_label.setText(tr("main_window.output_language_hint"))
        if self._latest_version_available:
            self.update_banner_label.setText(
                tr("main_window.update_banner", version=self._latest_version_available)
            )
        self.drop_zone.set_busy(self.drop_zone.busy)
        if self.selected_book_path:
            filename = os.path.basename(self.selected_book_path)
            self.file_label.setText(
                tr("main_window.file_selected", filename=self._truncate_filename_for_display(filename))
            )
            self.file_label.setToolTip(filename)
        else:
            self.file_label.setText(tr("main_window.no_file_selected"))
        self.remove_file_button.setText(tr("main_window.remove_file_button"))
        self.summarize_button.setText(tr("main_window.summarize_button"))
        self.pending_resumes_button.setText(tr("main_window.pending_resumes_button"))
        self.quota_help_button.setToolTip(tr("quota_help_dialog.tooltip"))
        self.extra_text_label.setText(tr("main_window.extra_text_label"))
        self.quota_disclaimer_label.setText(tr("main_window.quota_disclaimer"))
        self.load_report_button.setText(tr("main_window.load_report_button"))
        self.save_report_button.setText(tr("main_window.save_report_button"))
        self.close_report_button.setText(tr("main_window.close_report_button"))
        self.save_button.setText(tr("main_window.export_pdf_button"))
        self.footer_button.setText(tr("main_window.footer_button"))
        self.source_code_link_button.setText(tr("main_window.source_code_link"))
        self.download_link_button.setText(tr("main_window.download_link"))
        self.changelog_link_button.setText(tr("main_window.changelog_link"))
        self.project_site_link_button.setText(tr("main_window.project_site_link"))
        self.mail_link_button.setText(tr("main_window.mail_link"))
        self.mosaicview_ad_button.setText(tr("main_window.mosaicview_ad_link"))
        if not self.last_result:
            self.cover_label.setText(tr("main_window.no_cover"))
        self.summary_view.setPlaceholderText(tr("main_window.summary_placeholder"))
        self._update_detailed_summary_placeholder()
        self.analysis_view.setPlaceholderText(tr("main_window.analysis_placeholder"))
        self.result_tabs.setTabText(0, tr("main_window.tab_cover"))
        self.result_tabs.setTabText(1, tr("main_window.tab_summary"))
        self.result_tabs.setTabText(2, tr("main_window.tab_detailed_summary"))
        self.result_tabs.setTabText(3, tr("main_window.tab_characters"))
        self.result_tabs.setTabText(4, tr("main_window.tab_analysis"))
        if not self.last_result:
            self.characters_placeholder.setText(tr("main_window.characters_placeholder"))
        if self.worker is None or not self.worker.isRunning():
            self.status_label.setText(tr("main_window.idle_status"))
        self._update_quota_display(self.quota_tracker.snapshot())

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setSpacing(14)
        layout.setContentsMargins(20, 20, 20, 6)

        header = QHBoxLayout()
        self.title_label = QLabel(tr("main_window.title_label"))
        self.title_label.setStyleSheet("font-size: 22px; font-weight: bold;")
        header.addWidget(self.title_label)
        self.new_instance_button = QPushButton(tr("main_window.new_instance_button"))
        self.new_instance_button.clicked.connect(self._on_new_instance_clicked)
        # Désactivé jusqu'à ce que cette instance ait fini de s'initialiser
        # (voir MainWindow.__init__(), _announce_ready_to_all_instances()
        # appelée en toute fin de constructeur) : sans ça, un clic donné dans
        # la fenêtre qui vient tout juste de s'ouvrir, avant même que son
        # canal d'écoute existe, ne serait jamais pris en compte par les
        # autres fenêtres.
        self.new_instance_button.setEnabled(False)
        header.addWidget(self.new_instance_button)
        header.addStretch()
        self.language_label = QLabel(tr("language_selector.label"))
        header.addWidget(self.language_label)
        self.language_selector = QComboBox()
        self.language_selector.addItem(tr("language_selector.french"), "fr")
        self.language_selector.addItem(tr("language_selector.english"), "en")
        current_index = self.language_selector.findData(i18n.current_language())
        self.language_selector.setCurrentIndex(max(current_index, 0))
        self.language_selector.currentIndexChanged.connect(self._on_language_changed)
        header.addWidget(self.language_selector)
        self.prompts_button = QPushButton(tr("main_window.prompts_button"))
        self.prompts_button.clicked.connect(self._on_edit_prompts)
        header.addWidget(self.prompts_button)
        self.quota_limits_button = QPushButton(tr("main_window.quota_limits_button"))
        self.quota_limits_button.clicked.connect(self._on_edit_quota_limits)
        header.addWidget(self.quota_limits_button)
        self.active_profile_label = QLabel()
        self._set_profile_label_color(QColor("#555555"))
        self.active_profile_label.setAlignment(Qt.AlignCenter)
        self._instant_tooltip_filter = _InstantTooltipFilter(self)
        self.active_profile_label.installEventFilter(self._instant_tooltip_filter)
        header.addWidget(self.active_profile_label)
        self.api_key_button = QPushButton(tr("main_window.profiles_button"))
        self.api_key_button.clicked.connect(self._on_edit_api_key)
        header.addWidget(self.api_key_button)
        layout.addLayout(header)
        self._update_profile_label()

        # Rappel discret mais permanent : la langue de l'UI détermine aussi la
        # langue dans laquelle Gemini rédige la fiche, ce qui n'est pas évident
        # pour l'utilisateur sans cette précision explicite.
        output_language_row = QHBoxLayout()
        output_language_row.addStretch()
        self.output_language_hint_label = QLabel(tr("main_window.output_language_hint"))
        self.output_language_hint_label.setStyleSheet("color: #888; font-size: 11px; font-style: italic;")
        output_language_row.addWidget(self.output_language_hint_label)
        layout.addLayout(output_language_row)

        # Discret et masqué par défaut : n'apparaît que si une vérification
        # au démarrage détecte réellement une version plus récente sur
        # GitHub Releases (silencieux en cas d'erreur réseau ou si à jour).
        self.update_banner_label = QLabel("")
        self.update_banner_label.setStyleSheet("color: #1a6b1a; font-size: 12px;")
        self.update_banner_label.setWordWrap(True)
        self.update_banner_label.setTextFormat(Qt.RichText)
        self.update_banner_label.setAlignment(Qt.AlignCenter)
        self.update_banner_label.linkActivated.connect(self._on_open_releases_page)
        self.update_banner_label.hide()
        layout.addWidget(self.update_banner_label)

        self.drop_zone = DropZone(
            on_file_dropped=self._on_file_selected,
            on_report_dropped=self._on_report_dropped,
        )
        layout.addWidget(self.drop_zone)

        file_row = QHBoxLayout()
        self.file_label = ClickableLabel(self._on_open_selected_file_in_explorer)
        self.file_label.setText(tr("main_window.no_file_selected"))
        self.file_label.setStyleSheet("color: #555; font-size: 15px; font-weight: bold;")
        self.file_label.setAlignment(Qt.AlignCenter)
        file_row.addStretch()
        file_row.addWidget(self.file_label)
        file_row.addStretch()

        self.remove_file_button = QPushButton(tr("main_window.remove_file_button"))
        self.remove_file_button.setCursor(Qt.PointingHandCursor)
        self.remove_file_button.setStyleSheet(
            """
            QPushButton {
                color: #b02a2a;
                border: none;
                background: transparent;
                font-size: 15px;
                font-weight: bold;
            }
            QPushButton:hover {
                text-decoration: underline;
            }
            """
        )
        self.remove_file_button.clicked.connect(self._on_remove_file_clicked)
        self.remove_file_button.hide()
        file_row.addWidget(self.remove_file_button)
        layout.addLayout(file_row)

        action_row = QHBoxLayout()
        self.summarize_button = QPushButton(tr("main_window.summarize_button"))
        self.summarize_button.setMinimumHeight(36)
        self.summarize_button.clicked.connect(self._on_summarize_clicked)
        action_row.addWidget(self.summarize_button, stretch=1)
        self._set_summarize_button_enabled(False)
        self.pending_resumes_button = QPushButton(tr("main_window.pending_resumes_button"))
        self.pending_resumes_button.setMinimumHeight(36)
        self.pending_resumes_button.clicked.connect(self._offer_pending_resumes)
        self.pending_resumes_button.setEnabled(False)
        self.pending_resumes_button.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        action_row.addWidget(self.pending_resumes_button, stretch=0)
        layout.addLayout(action_row)

        # Grise/degrise pending_resumes_button en direct. Le chemin normal
        # est instantane, sans aucun polling : un changement local
        # (selection/retrait d'un livre dans cette fenetre) appelle
        # directement _refresh_pending_resumes_button(), et diffuse aussitot
        # "resumes_changed" a toutes les autres fenetres vivantes via le
        # canal QLocalServer/QLocalSocket existant (voir
        # _broadcast_resumes_changed(), recu par _on_instance_message()), qui
        # se rafraichissent alors elles aussi sans delai. Ce timer n'est
        # qu'un filet de secours a bas cout pour l'unique cas non couvert par
        # ce canal : une instance injoignable au moment de la diffusion (ex.
        # plantee sans avoir pu se desinscrire) qui redevient consultable
        # plus tard (verrou orphelin demasque par instance_lock).
        self._pending_resumes_button_timer = QTimer(self)
        self._pending_resumes_button_timer.setInterval(15000)
        self._pending_resumes_button_timer.timeout.connect(self._refresh_pending_resumes_button)
        # Cas rare d'un settings.json corrompu en cours de session (au
        # démarrage, c'est main.py qui avertit).
        self._pending_resumes_button_timer.timeout.connect(warn_if_settings_were_corrupt)
        self._pending_resumes_button_timer.start()
        self._refresh_pending_resumes_button()

        status_row = QHBoxLayout()

        self.quota_help_button = QPushButton("?")
        self.quota_help_button.setFixedSize(22, 22)
        self.quota_help_button.setToolTip(tr("quota_help_dialog.tooltip"))
        self.quota_help_button.clicked.connect(self._on_show_quota_help)
        status_row.addWidget(self.quota_help_button)

        self.status_label = QLabel(tr("main_window.idle_status"))
        self.status_label.setStyleSheet("color: #555; font-size: 14px;")
        self.status_label.setWordWrap(True)
        status_row.addWidget(self.status_label, stretch=1)

        layout.addLayout(status_row)

        # Discret et masqué par défaut : n'apparaît que si Gemini a produit du
        # texte en trop après le premier objet JSON exploité (cas rare d'une
        # réponse mal formée). Ce texte peut être légitime, ce n'est pas à
        # l'application de décider silencieusement qu'il ne sert à rien.
        self.extra_text_label = QLabel(tr("main_window.extra_text_label"))
        self.extra_text_label.setStyleSheet("color: #a06a00; font-size: 12px;")
        self.extra_text_label.setWordWrap(True)
        self.extra_text_label.setTextFormat(Qt.RichText)
        self.extra_text_label.linkActivated.connect(self._on_show_extra_generated_text)
        self.extra_text_label.hide()
        layout.addWidget(self.extra_text_label)

        quota_block = QVBoxLayout()
        quota_block.setSpacing(0)

        self.quota_label = QLabel("")
        self.quota_label.setStyleSheet("color: #555; font-size: 13px;")
        self.quota_label.setWordWrap(True)
        self.quota_label.setAlignment(Qt.AlignCenter)
        quota_block.addWidget(self.quota_label)

        self.quota_disclaimer_label = QLabel(tr("main_window.quota_disclaimer"))
        self.quota_disclaimer_label.setStyleSheet("color: #888; font-size: 10px; font-style: italic;")
        self.quota_disclaimer_label.setWordWrap(True)
        self.quota_disclaimer_label.setAlignment(Qt.AlignCenter)
        quota_block.addWidget(self.quota_disclaimer_label)

        layout.addLayout(quota_block)

        self.quota_threshold_label = QLabel("")
        self.quota_threshold_label.setStyleSheet("color: #a06a00; font-weight: bold; font-size: 13px;")
        self.quota_threshold_label.setWordWrap(True)
        self.quota_threshold_label.setAlignment(Qt.AlignCenter)
        self.quota_threshold_label.hide()
        layout.addWidget(self.quota_threshold_label)

        self.quota_warning_label = QLabel("")
        self.quota_warning_label.setStyleSheet("color: #b02a2a; font-weight: bold; font-size: 13px;")
        self.quota_warning_label.setWordWrap(True)
        self.quota_warning_label.setAlignment(Qt.AlignCenter)
        self.quota_warning_label.hide()
        layout.addWidget(self.quota_warning_label)

        result_row = QHBoxLayout()
        result_row.addStretch()

        self.load_report_button = QPushButton(tr("main_window.load_report_button"))
        self.load_report_button.clicked.connect(self._on_load_report_clicked)
        result_row.addWidget(self.load_report_button)

        self.save_report_button = QPushButton(tr("main_window.save_report_button"))
        self.save_report_button.setEnabled(False)
        self.save_report_button.clicked.connect(self._on_save_report_clicked)
        result_row.addWidget(self.save_report_button)

        self.close_report_button = QPushButton(tr("main_window.close_report_button"))
        self.close_report_button.setEnabled(False)
        self.close_report_button.clicked.connect(self._on_close_report_clicked)
        result_row.addWidget(self.close_report_button)

        self.save_button = QPushButton(tr("main_window.export_pdf_button"))
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self._on_save_clicked)
        result_row.addWidget(self.save_button)
        layout.addLayout(result_row)

        self.result_tabs = QTabWidget()
        layout.addWidget(self.result_tabs, stretch=1)

        self._build_cover_tab()
        self._build_summary_tab()
        self._build_detailed_summary_tab()
        self._build_characters_tab()
        self._build_analysis_tab()

        footer_link_style = """
            QPushButton {
                color: #999;
                font-size: 11px;
                border: none;
                background: transparent;
                text-align: left;
                padding: 0;
            }
            QPushButton:hover {
                color: #4a90d9;
                text-decoration: underline;
            }
            """

        footer_row = QHBoxLayout()
        footer_row.setContentsMargins(0, -10, 0, 0)
        self.footer_button = QPushButton(tr("main_window.footer_button"))
        self.footer_button.setCursor(Qt.PointingHandCursor)
        self.footer_button.setStyleSheet(footer_link_style)
        self.footer_button.clicked.connect(self._on_show_license)
        footer_row.addWidget(self.footer_button)
        footer_row.addStretch()

        self.source_code_link_button = QPushButton(tr("main_window.source_code_link"))
        self.source_code_link_button.setCursor(Qt.PointingHandCursor)
        self.source_code_link_button.setStyleSheet(footer_link_style)
        self.source_code_link_button.clicked.connect(self._on_open_repo_page)
        footer_row.addWidget(self.source_code_link_button)

        self.download_link_button = QPushButton(tr("main_window.download_link"))
        self.download_link_button.setCursor(Qt.PointingHandCursor)
        self.download_link_button.setStyleSheet(footer_link_style)
        self.download_link_button.clicked.connect(self._on_open_releases_page)
        footer_row.addWidget(self.download_link_button)

        self.changelog_link_button = QPushButton(tr("main_window.changelog_link"))
        self.changelog_link_button.setCursor(Qt.PointingHandCursor)
        self.changelog_link_button.setStyleSheet(footer_link_style)
        self.changelog_link_button.clicked.connect(self._on_show_changelog)
        footer_row.addWidget(self.changelog_link_button)

        self.project_site_link_button = QPushButton(tr("main_window.project_site_link"))
        self.project_site_link_button.setCursor(Qt.PointingHandCursor)
        self.project_site_link_button.setStyleSheet(footer_link_style)
        self.project_site_link_button.clicked.connect(self._on_open_project_site)
        footer_row.addWidget(self.project_site_link_button)

        self.mail_link_button = QPushButton(tr("main_window.mail_link"))
        self.mail_link_button.setCursor(Qt.PointingHandCursor)
        self.mail_link_button.setStyleSheet(footer_link_style)
        self.mail_link_button.clicked.connect(self._on_open_mail)
        footer_row.addWidget(self.mail_link_button)

        self.mosaicview_ad_button = QPushButton(tr("main_window.mosaicview_ad_link"))
        self.mosaicview_ad_button.setCursor(Qt.PointingHandCursor)
        self.mosaicview_ad_button.setStyleSheet(footer_link_style)
        self.mosaicview_ad_button.clicked.connect(self._on_show_mosaicview_ad)
        footer_row.addWidget(self.mosaicview_ad_button)

        layout.addLayout(footer_row)

    def _build_cover_tab(self) -> None:
        tab = QWidget()
        tab_layout = QVBoxLayout(tab)
        tab_layout.addStretch()

        self.cover_label = QLabel()
        self.cover_label.setFixedSize(220, 320)
        self.cover_label.setAlignment(Qt.AlignCenter)
        self.cover_label.setStyleSheet("border: 1px solid #ccc; background-color: #f0f0f0;")
        self.cover_label.setText(tr("main_window.no_cover"))
        self.cover_label.setContextMenuPolicy(Qt.CustomContextMenu)
        self.cover_label.customContextMenuRequested.connect(self._on_cover_context_menu)
        cover_row = QHBoxLayout()
        cover_row.addStretch()
        cover_row.addWidget(self.cover_label)
        cover_row.addStretch()
        tab_layout.addLayout(cover_row)

        self.book_title_input = QLineEdit("")
        self.book_title_input.setStyleSheet(
            "font-size: 18px; font-weight: bold; margin-top: 14px;"
            " border: none; background: transparent;"
        )
        self.book_title_input.setAlignment(Qt.AlignCenter)
        self.book_title_input.textEdited.connect(self._on_result_edited)
        tab_layout.addWidget(self.book_title_input)

        # QLineEdit (et non QLabel) pour que le nom de l'auteur soit éditable,
        # comme le texte des autres onglets. textEdited (et non textChanged) ne
        # se déclenche que sur une frappe de l'utilisateur, pas sur le
        # remplissage programmatique : pas de faux « fiche modifiée ».
        self.book_author_input = QLineEdit("")
        self.book_author_input.setStyleSheet(
            "font-size: 14px; color: #555; border: none; background: transparent;"
        )
        self.book_author_input.setAlignment(Qt.AlignCenter)
        self.book_author_input.textEdited.connect(self._on_result_edited)
        tab_layout.addWidget(self.book_author_input)

        tab_layout.addStretch()
        self.result_tabs.addTab(tab, tr("main_window.tab_cover"))

    def _build_summary_tab(self) -> None:
        self.summary_view = QTextEdit()
        self.summary_view.setStyleSheet("font-size: 15px;")
        self.summary_view.setPlaceholderText(tr("main_window.summary_placeholder"))
        self.summary_view.textChanged.connect(self._on_result_edited)
        self.result_tabs.addTab(self.summary_view, tr("main_window.tab_summary"))

    def _build_detailed_summary_tab(self) -> None:
        self.detailed_summary_view = QTextEdit()
        self.detailed_summary_view.setStyleSheet("font-size: 15px;")
        self.detailed_summary_view.setPlaceholderText(tr("main_window.detailed_summary_placeholder"))
        self.detailed_summary_view.textChanged.connect(self._on_result_edited)
        self.result_tabs.addTab(self.detailed_summary_view, tr("main_window.tab_detailed_summary"))

    def _build_characters_tab(self) -> None:
        self.character_name_inputs: list[QLineEdit] = []
        self.character_description_inputs: list[QTextEdit] = []

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)

        container = QWidget()
        container.setStyleSheet("background-color: white;")
        self.characters_layout = QVBoxLayout(container)
        self.characters_layout.setContentsMargins(6, 6, 6, 6)
        self.characters_layout.addStretch()
        scroll.setWidget(container)

        self.characters_placeholder = QLabel(tr("main_window.characters_placeholder"))
        self.characters_placeholder.setStyleSheet("color: #888; font-size: 15px;")
        self.characters_placeholder.setWordWrap(True)
        self.characters_layout.insertWidget(0, self.characters_placeholder)

        self.result_tabs.addTab(scroll, tr("main_window.tab_characters"))

    def _build_analysis_tab(self) -> None:
        self.analysis_view = QTextEdit()
        self.analysis_view.setStyleSheet("font-size: 15px;")
        self.analysis_view.setPlaceholderText(tr("main_window.analysis_placeholder"))
        self.analysis_view.textChanged.connect(self._on_result_edited)
        self.result_tabs.addTab(self.analysis_view, tr("main_window.tab_analysis"))

    def _clear_characters_tab(self) -> None:
        while self.characters_layout.count() > 1:  # garder le stretch final
            item = self.characters_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def _populate_characters_tab(self, characters: list) -> None:
        self._clear_characters_tab()
        self.character_name_inputs = []
        self.character_description_inputs = []
        if not characters:
            placeholder = QLabel(tr("main_window.no_characters"))
            placeholder.setStyleSheet("color: #888; padding: 12px;")
            self.characters_layout.insertWidget(0, placeholder)
            return

        for index, character in enumerate(characters):
            card = QWidget()
            card.setStyleSheet(
                """
                QWidget {
                    background-color: #f7f9fb;
                    border: 1px solid #dde3ea;
                    border-radius: 8px;
                }
                """
            )
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(12, 10, 12, 10)

            name_input = QLineEdit(character.name)
            name_input.setStyleSheet(
                "font-size: 16px; font-weight: bold; border: none; background: transparent;"
            )
            name_input.textChanged.connect(self._on_result_edited)
            card_layout.addWidget(name_input)
            self.character_name_inputs.append(name_input)

            description_input = AutoHeightTextEdit()
            description_input.setPlainText(character.description)
            description_input.setStyleSheet(
                "font-size: 15px; color: #333; border: none; background: transparent;"
            )
            description_input.document().setDocumentMargin(0)
            description_input.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            # Avant la connexion de textChanged : la justification est un
            # changement de format qui déclencherait un faux « fiche modifiée ».
            _style_display_paragraphs(description_input, margin=0.0)
            description_input.textChanged.connect(self._on_result_edited)
            card_layout.addWidget(description_input)
            self.character_description_inputs.append(description_input)
            # Remplacer une fiche déjà affichée ne redimensionne pas la
            # fenêtre : resizeEvent ne se déclenche donc pas tout seul ici,
            # contrairement au tout premier affichage. Recalcul explicite
            # nécessaire pour éviter un bloc de description resté scrollable
            # à sa hauteur par défaut.
            description_input._adjust_height()

            self.characters_layout.insertWidget(index, card)
            self.characters_layout.insertSpacing(index + 1, 10)

    def _resolve_active_profile(self) -> None:
        """Attribue à cette instance le premier profil de clé API dont le
        verrou n'est pas détenu par une autre instance vivante (voir
        app.instance_lock) ET dont la clé API est réellement lisible via
        keyring, dans l'ordre d'enregistrement des profils. Bascule aussitôt
        le suivi de quota sur le profil attribué. Si des profils existent
        mais sont tous verrouillés ailleurs, l'instance démarre simplement
        sans profil actif (self.active_profile reste None) : l'utilisateur
        en sera informé au moment où il en aura réellement besoin (clic sur
        "Résumer" -> _ensure_api_key() -> ProfilesDialog, qui affiche déjà
        quels profils sont occupés), plutôt que par un avertissement au
        démarrage qui apparaîtrait avant même l'affichage de la fenêtre
        (modale bloquante avant window.show(), déroutant - constaté le
        2026-07-22). Un profil dont le verrou est acquis mais dont la clé
        n'est pas lisible (Gestionnaire d'identification Windows
        indisponible pour cette entrée précise) libère aussitôt son verrou
        et cède la place au profil suivant (audit du 2026-07-22) : le
        garder comme profil actif sans clé utilisable bloquerait ce profil
        pour toute autre instance sans qu'aucune génération ne soit
        possible avec lui depuis celle-ci."""
        for profile in config.list_profiles():
            if not instance_lock.acquire_profile_lock(profile["id"]):
                continue
            api_key = config.load_profile_api_key(profile["id"])
            if not api_key:
                instance_lock.release_profile_lock(profile["id"])
                continue
            self.active_profile = profile
            self.quota_tracker.switch_context(api_key, profile.get("model", MODEL_NAME))
            return

    def _set_profile_label_color(self, color: QColor) -> None:
        palette = self.active_profile_label.palette()
        palette.setColor(self.active_profile_label.foregroundRole(), color)
        self.active_profile_label.setPalette(palette)

    def _update_profile_label(self) -> None:
        if self.active_profile is not None:
            model = self.active_profile.get("model", MODEL_NAME)
            self.active_profile_label.setText(
                tr(
                    "main_window.active_profile_label",
                    name=self.active_profile["name"],
                    model=model,
                )
            )
            if model != MODEL_NAME:
                self._set_profile_label_color(QColor("#b36b00"))
                self.active_profile_label.setToolTip(
                    tr("main_window.active_profile_outdated_model_tooltip", model=MODEL_NAME)
                )
            else:
                # Vert : le profil utilise le modèle par défaut, le plus récent.
                self._set_profile_label_color(QColor("#2ea04f"))
                self.active_profile_label.setToolTip("")
        else:
            self.active_profile_label.setText(tr("main_window.no_profile_label"))
            self._set_profile_label_color(QColor("#555555"))
            self.active_profile_label.setToolTip("")

    def _ensure_api_key(self, prompt_if_missing: bool = True) -> str | None:
        if self.active_profile is not None:
            api_key = config.load_profile_api_key(self.active_profile["id"])
            if api_key:
                return api_key
        if not prompt_if_missing:
            return None
        return self._prompt_for_api_key()

    def _on_profiles_dialog_active_profile_changed(self, dialog: "ProfilesDialog") -> None:
        """Rafraîchit immédiatement le libellé de profil actif (nom, modèle)
        pendant que ProfilesDialog est encore ouvert, dès que son
        active_profile change (édition du profil actif, suppression du
        profil actif, changement via "Utiliser") - plutôt que d'attendre sa
        fermeture (bug corrigé le 2026-08-24 : le modèle affiché restait
        celui d'avant modification tant que la fenêtre de gestion des
        comptes restait ouverte)."""
        self.active_profile = dialog.active_profile
        self._update_profile_label()
        self._update_quota_display(self.quota_tracker.snapshot())

    def _prompt_for_api_key(self) -> str | None:
        generation_in_progress = self.worker is not None and self.worker.isRunning()
        dialog = ProfilesDialog(
            self,
            quota_tracker=self.quota_tracker,
            active_profile=self.active_profile,
            generation_in_progress=generation_in_progress,
        )
        dialog.active_profile_changed.connect(
            lambda: self._on_profiles_dialog_active_profile_changed(dialog)
        )
        dialog.exec_()
        self.active_profile = dialog.active_profile
        self._update_profile_label()
        self._update_quota_display(self.quota_tracker.snapshot())
        if self.active_profile is not None:
            return config.load_profile_api_key(self.active_profile["id"])
        return None

    def _on_new_instance_clicked(self) -> None:
        """Ouvre une nouvelle instance de Distillat directement depuis
        l'application (bouton en haut de la fenêtre, à droite du titre),
        sans avoir à relancer l'exe/le script manuellement de l'extérieur.
        Ne vérifie pas au préalable qu'un profil sera disponible pour la
        nouvelle instance : celle-ci affichera elle-même l'avertissement
        "aucun profil disponible" déjà existant (_resolve_active_profile())
        si besoin, sans dupliquer cette logique ici. La seule vérification
        faite ici est le nombre d'instances déjà vivantes
        (instance_lock.MAX_INSTANCES) : contrairement à la disponibilité de
        profil, ce n'est pas une ressource par compte Google mais un simple
        plafond d'ergonomie, qu'il vaut mieux vérifier avant de lancer un
        processus inutile plutôt qu'après.

        Ce bouton est désactivé PARTOUT (toutes les fenêtres ouvertes, pas
        seulement celle-ci) dès l'appel de cette méthode, via
        _broadcast_new_instance_starting(), et ne se réactive que sur
        réception explicite du message "ready" (voir
        _on_instance_message()), envoyé par la nouvelle fenêtre une
        fois qu'elle a réellement fini de démarrer. Remplace une première
        tentative par fichier de verrou partagé entre process (2026-07-30),
        qui s'est révélée sujette à des conditions de course non résolues
        (verrous orphelins mal détectés à cause de processus "lanceurs"
        python.exe d'un venv qui se terminent avant le vrai enfant, entre
        autres) : ce nouveau mécanisme n'utilise plus aucun fichier partagé
        entre process, seulement des canaux QLocalServer/QLocalSocket
        annoncés explicitement (voir MainWindow._setup_new_instance_channel()
        et instance_lock.local_server_name_for_pid())."""
        if instance_lock.count_alive_instances() >= instance_lock.MAX_INSTANCES:
            QMessageBox.warning(
                self,
                tr("main_window.max_instances_title"),
                tr("main_window.max_instances_message", max_instances=instance_lock.MAX_INSTANCES),
            )
            return
        self._broadcast_new_instance_starting()
        # En mode compilé, sys.executable pointe déjà sur Distillat.exe ; en
        # développement, il pointe sur l'interpréteur Python du venv, à qui
        # il faut alors passer le chemin de main.py en argument (résolu via
        # config.get_app_dir(), qui renvoie la racine du projet en dev).
        if getattr(sys, "frozen", False):
            args = [sys.executable]
        else:
            args = [sys.executable, str(config.get_app_dir() / "main.py")]
        try:
            subprocess.Popen(args)
        except OSError as exc:
            # Le lancement a échoué : aucune nouvelle instance ne viendra
            # jamais annoncer qu'elle est prête, il faut donc réactiver le
            # bouton nous-mêmes plutôt que d'attendre indéfiniment.
            self.new_instance_button.setEnabled(True)
            QMessageBox.critical(
                self,
                tr("main_window.new_instance_error_title"),
                tr("main_window.new_instance_error_message", error=exc),
            )

    def _setup_new_instance_channel(self) -> None:
        """Ouvre le canal d'écoute propre à cette fenêtre (QLocalServer, nom
        basé sur son PID via instance_lock.local_server_name_for_pid()), à
        appeler une fois au démarrage de MainWindow. Reçoit deux types de
        messages textuels (voir _on_new_instance_connection()) : "starting"
        (un lancement d'instance vient de démarrer quelque part, désactiver
        le bouton) et "ready" (la nouvelle instance a fini de démarrer,
        réactiver le bouton). Le contenu du message est indispensable : une
        première version ne transmettait aucune donnée et traitait toute
        connexion entrante comme "ready", si bien que la diffusion de
        "starting" aux autres fenêtres... réactivait leur bouton au lieu de
        le désactiver (bug "le blocage n'est pas global" du 2026-07-30).
        Une éventuelle instance fantôme du même nom (crash antérieur ayant
        laissé le canal mal fermé) est nettoyée via removeServer() avant
        d'écouter, comme le recommande la documentation Qt de
        QLocalServer.listen()."""
        server_name = instance_lock.local_server_name_for_pid(os.getpid())
        QLocalServer.removeServer(server_name)
        self._new_instance_server = QLocalServer(self)
        self._new_instance_server.newConnection.connect(self._on_new_instance_connection)
        self._new_instance_server.listen(server_name)

    def _on_new_instance_connection(self) -> None:
        """Accepte une connexion entrante sur le canal de cette fenêtre (voir
        _setup_new_instance_channel()) et attend son message : le contenu
        n'arrive qu'après l'établissement de la connexion (readyRead), il ne
        faut donc pas le lire ici même."""
        socket = self._new_instance_server.nextPendingConnection()
        if socket is None:
            return
        socket.readyRead.connect(lambda s=socket: self._on_instance_message(s))
        socket.disconnected.connect(socket.deleteLater)

    def _on_instance_message(self, socket: QLocalSocket) -> None:
        """Traite un message reçu d'une autre instance (ou de la toute
        nouvelle instance en train de finir son démarrage) : "starting"
        désactive le bouton "nouvelle instance" de cette fenêtre, "ready" le
        réactive. Les messages tiennent sur quelques octets : ils arrivent
        toujours en un seul bloc, pas besoin d'accumulation entre plusieurs
        readyRead. Un contenu inattendu est ignoré sans effet, pour qu'un
        éventuel process tiers qui se connecterait par erreur au canal ne
        puisse pas dérégler l'état du bouton.

        "is_empty?" et "open_report:<chemin>" font partie du routage d'un
        fichier .dstl ouvert par double-clic (voir main.py) : un nouveau
        process candidat interroge d'abord chaque instance vivante pour
        trouver un écran d'accueil libre avant, éventuellement, de lui
        transmettre le chemin à charger."""
        message = bytes(socket.readAll()).decode("utf-8", errors="replace").strip()
        if message == "starting":
            self.new_instance_button.setEnabled(False)
        elif message == "ready":
            self.new_instance_button.setEnabled(True)
        elif message == "resumes_changed":
            self._refresh_pending_resumes_button()
        elif message == "is_empty?":
            reply = b"empty" if self._is_empty_state() else b"busy"
            socket.write(reply)
            socket.flush()
            socket.disconnectFromServer()
        elif message.startswith("open_report:"):
            path = message[len("open_report:"):]
            self._load_report_from_path(path)
            self.raise_()
            self.activateWindow()

    def _is_empty_state(self) -> bool:
        """True si cette instance est un écran d'accueil strict : rien
        sélectionné, rien affiché, aucune génération en cours, aucune reprise
        en attente sélectionnée. Utilisé pour router vers cette instance un
        fichier .dstl ouvert par double-clic ailleurs (voir main.py) plutôt
        que d'ouvrir une nouvelle fenêtre."""
        return (
            self.selected_book_path is None
            and self.last_result is None
            and self.worker is None
            and self._selection_locked_book_hash is None
        )

    def _send_instance_message(self, pid: int, message: str) -> None:
        """Envoie un message ("starting" ou "ready") au canal de l'instance
        de ce PID. connectToServer() est asynchrone : l'écriture ne peut se
        faire qu'une fois la connexion réellement établie (signal connected),
        jamais immédiatement après l'appel. Une instance injoignable
        (fermée entre-temps, canal pas encore ouvert) est ignorée
        silencieusement via errorOccurred : son bouton n'existe déjà plus, ou
        sera mis à jour par un message ultérieur."""
        socket = QLocalSocket(self)

        def send_and_close(s=socket, m=message):
            s.write(m.encode("utf-8"))
            s.flush()
            s.disconnectFromServer()

        socket.connected.connect(send_and_close)
        socket.disconnected.connect(socket.deleteLater)
        socket.errorOccurred.connect(lambda _error, s=socket: s.deleteLater())
        socket.connectToServer(instance_lock.local_server_name_for_pid(pid))

    def _broadcast_new_instance_starting(self) -> None:
        """Désactive le bouton "nouvelle instance" de cette fenêtre
        immédiatement, puis envoie "starting" à chaque autre fenêtre vivante
        (canaux listés via instance_lock.list_alive_instance_pids()) pour
        qu'elle désactive aussi son propre bouton - le nouveau process, une
        fois prêt (fin de son MainWindow.__init__()), diffusera à son tour
        "ready" via _announce_ready_to_all_instances(), qui réactivera le
        bouton partout."""
        self.new_instance_button.setEnabled(False)
        for pid in instance_lock.list_alive_instance_pids():
            if pid == os.getpid():
                continue
            self._send_instance_message(pid, "starting")

    def _broadcast_resumes_changed(self) -> None:
        """Previent instantanement toutes les autres fenetres vivantes qu'un
        etat de reprise en attente vient potentiellement de se
        verrouiller/deverrouiller ici (selection ou retrait d'un livre en
        attente), pour qu'elles rafraichissent leur pending_resumes_button
        sans attendre le timer de secours (voir _pending_resumes_button_timer,
        qui ne couvre plus que le cas d'une instance injoignable, ex. crash
        sans notification)."""
        for pid in instance_lock.list_alive_instance_pids():
            if pid == os.getpid():
                continue
            self._send_instance_message(pid, "resumes_changed")

    def _announce_ready_to_all_instances(self) -> None:
        """Diffuse "ready" à toutes les fenêtres vivantes, pour qu'elles
        réactivent toutes leur bouton "nouvelle instance" désactivé par
        _broadcast_new_instance_starting(). Appelée une fois à la fin de
        MainWindow.__init__(), après _setup_new_instance_channel() et
        instance_lock.register_instance(). Le bouton de cette fenêtre-ci,
        désactivé par défaut à sa construction (voir _build_ui()), est
        activé directement plutôt que via un message à soi-même."""
        self.new_instance_button.setEnabled(True)
        for pid in instance_lock.list_alive_instance_pids():
            if pid == os.getpid():
                continue
            self._send_instance_message(pid, "ready")

    def _on_edit_api_key(self) -> None:
        self._prompt_for_api_key()

    def _on_edit_prompts(self) -> None:
        # Les prompts personnalisés sont propres à chaque profil de clé API
        # (2026-07-22, support des profils multiples) : sans profil actif,
        # aucune personnalisation cohérente à afficher ni à sauvegarder.
        if self.active_profile is None:
            QMessageBox.warning(
                self,
                tr("prompts_dialog.no_profile_title"),
                tr("prompts_dialog.no_profile_message"),
            )
            return
        profile_id = self.active_profile["id"]
        current_prompts = load_custom_prompts(i18n.current_language(), profile_id)
        dialog = PromptsDialog(self, current_prompts=current_prompts, profile_id=profile_id)
        if dialog.exec_() == QDialog.Accepted:
            try:
                save_custom_prompts(i18n.current_language(), dialog.prompts(), profile_id)
            except OSError as exc:
                QMessageBox.critical(
                    self,
                    tr("prompts_dialog.save_error_title"),
                    tr("prompts_dialog.save_error_message", error=exc),
                )

    def _on_edit_quota_limits(self) -> None:
        # Les limites RPM/TPM/RPD sont propres à chaque clé API (voir
        # quota_tracker.quota_limits_path_for_key, 2026-07-22) : sans profil
        # actif, aucun fichier de limites n'est encore résolu pour cette
        # instance, donc rien de cohérent à éditer ni à sauvegarder.
        if self.quota_tracker.quota_limits_path is None:
            QMessageBox.warning(
                self,
                tr("quota_limits_dialog.no_profile_title"),
                tr("quota_limits_dialog.no_profile_message"),
            )
            return
        snapshot = self.quota_tracker.snapshot()
        model_name = self.active_profile.get("model", MODEL_NAME) if self.active_profile is not None else MODEL_NAME
        dialog = QuotaLimitsDialog(
            self,
            current_rpm=snapshot.rpm_limit,
            current_tpm=snapshot.tpm_limit,
            current_rpd=snapshot.rpd_limit,
            model_name=model_name,
        )
        if dialog.exec_() == QDialog.Accepted:
            rpm_limit, tpm_limit, rpd_limit = dialog.limits()
            try:
                save_quota_limits(self.quota_tracker.quota_limits_path, rpm_limit, tpm_limit, rpd_limit)
            except OSError as exc:
                QMessageBox.critical(
                    self,
                    tr("quota_limits_dialog.save_error_title"),
                    tr("quota_limits_dialog.save_error_message", error=exc),
                )
                return
            self.quota_tracker.reload_limits()
            self._update_quota_display(self.quota_tracker.snapshot())

    def _on_show_license(self) -> None:
        LicenseDialog(self).exec_()

    def _on_show_changelog(self) -> None:
        ChangelogDialog(self).exec_()

    def _on_show_quota_help(self) -> None:
        QuotaHelpDialog(self).exec_()

    def _on_open_repo_page(self) -> None:
        webbrowser.open(repo_page_url())

    def _on_open_project_site(self) -> None:
        webbrowser.open(project_site_url())

    def _on_open_mail(self) -> None:
        # Adresse construite dynamiquement plutôt qu'en chaîne littérale pour
        # limiter le scraping automatisé (bots qui collectent des adresses
        # email en clair dans le code source public du dépôt) - sans effet
        # contre une lecture humaine du code, qui reste open source.
        address = "distillatresumeur" + "@" + "gmail.com"
        webbrowser.open(f"mailto:{address}?subject=Distillat")

    def _on_show_mosaicview_ad(self) -> None:
        MosaicViewAdDialog(self).exec_()

    def show_update_banner(self, latest_version: str) -> None:
        self._latest_version_available = latest_version
        self.update_banner_label.setText(tr("main_window.update_banner", version=latest_version))
        self.update_banner_label.show()

    def _on_open_releases_page(self) -> None:
        webbrowser.open(releases_page_url())

    def _set_summarize_button_enabled(self, enabled: bool) -> None:
        self.summarize_button.setEnabled(enabled)
        if enabled:
            self.summarize_button.setStyleSheet(
                """
                QPushButton {
                    background-color: #2ea04f;
                    color: white;
                    font-weight: bold;
                    font-size: 15px;
                    border-radius: 4px;
                }
                QPushButton:hover {
                    background-color: #268245;
                }
                """
            )
        else:
            self.summarize_button.setStyleSheet("")

    def _release_selection_lock(self) -> None:
        """Relache le verrou de livre pris par simple selection (voir
        _selection_locked_book_hash), sans effet si aucun n'est detenu."""
        if self._selection_locked_book_hash is not None:
            instance_lock.release_book_lock(self._selection_locked_book_hash)
            self._selection_locked_book_hash = None
            self._broadcast_resumes_changed()

    def _lock_selected_resume_state(self, path: str) -> None:
        """Prend immediatement le verrou de livre du fichier selectionne s'il
        correspond a un etat de reprise en attente (rien a faire sinon : pour
        un livre neuf, le hash n'est connu qu'apres extraction par
        SummarizeWorker, qui prend alors lui-meme son propre verrou). Rend
        aussitot ce livre visible comme verrouille dans les autres instances,
        au lieu d'attendre le clic sur "Resumer"."""
        self._release_selection_lock()
        resume_state = self._find_resume_state_for(path)
        if resume_state is None:
            return
        if instance_lock.acquire_book_lock(resume_state.book_hash):
            self._selection_locked_book_hash = resume_state.book_hash
            self._broadcast_resumes_changed()
        self._refresh_pending_resumes_button()

    @staticmethod
    def _truncate_filename_for_display(filename: str, max_length: int = 60) -> str:
        """Tronque la fin du nom de fichier (jamais le debut) au-dela de
        max_length caracteres, pour eviter que la ligne passe sur 2 lignes ou
        que le centrage du label ne coupe le debut du nom."""
        if len(filename) <= max_length:
            return filename
        return filename[: max_length - 5].rstrip() + " (...)"

    def _on_file_selected(self, path: str) -> None:
        if not self._confirm_discard_unsaved_report():
            return
        self._lock_selected_resume_state(path)
        self.selected_book_path = path
        filename = os.path.basename(path)
        self.file_label.setText(
            tr("main_window.file_selected", filename=self._truncate_filename_for_display(filename))
        )
        self.file_label.setToolTip(filename)
        self.file_label.set_click_enabled(True)
        self.remove_file_button.show()
        self._set_summarize_button_enabled(True)
        self.save_button.setEnabled(False)
        self.save_report_button.setEnabled(False)
        self.close_report_button.setEnabled(False)
        self.status_label.setText(tr("main_window.idle_status"))
        self.status_label.setStyleSheet("color: #555; font-size: 14px;")
        self.extra_text_label.hide()
        self.last_result = None
        self._last_report_source_path = None
        self._report_dirty = False
        self._clear_result_tabs()

    def _on_open_selected_file_in_explorer(self) -> None:
        if not self.selected_book_path:
            return
        try:
            normalized_path = os.path.normpath(self.selected_book_path)
            subprocess.Popen(f'explorer /select,"{normalized_path}"')
        except OSError:
            pass

    def _on_remove_file_clicked(self) -> None:
        if not self._confirm_discard_unsaved_report():
            return
        self._release_selection_lock()
        self._refresh_pending_resumes_button()
        self.selected_book_path = None
        self.file_label.setText(tr("main_window.no_file_selected"))
        self.file_label.setToolTip("")
        self.file_label.set_click_enabled(False)
        self.remove_file_button.hide()
        self._set_summarize_button_enabled(False)
        self.save_button.setEnabled(False)
        self.save_report_button.setEnabled(False)
        self.close_report_button.setEnabled(False)
        self.status_label.setText(tr("main_window.idle_status"))
        self.status_label.setStyleSheet("color: #555; font-size: 14px;")
        self.extra_text_label.hide()
        self.last_result = None
        self._last_report_source_path = None
        self._report_dirty = False
        self._clear_result_tabs()

    def _on_close_report_clicked(self) -> None:
        if not self._confirm_discard_unsaved_report():
            return
        self.last_result = None
        self._last_report_source_path = None
        self._report_dirty = False
        self.save_button.setEnabled(False)
        self.save_report_button.setEnabled(False)
        self.close_report_button.setEnabled(False)
        self.status_label.setText(tr("main_window.idle_status"))
        self.status_label.setStyleSheet("color: #555; font-size: 14px;")
        self.extra_text_label.hide()
        self._clear_result_tabs()
        self.result_tabs.setCurrentIndex(0)

    def _confirm_discard_unsaved_report(self) -> bool:
        """Retourne True si on peut continuer (rien à perdre, modifications
        abandonnées, ou fiche sauvegardée avec succès)."""
        if not self._report_dirty or not self.last_result:
            return True

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(tr("main_window.unsaved_report_dialog.window_title"))
        box.setText(tr("main_window.unsaved_report_dialog.text"))

        discard_button = box.addButton(
            tr("main_window.unsaved_report_dialog.discard_button"), QMessageBox.YesRole
        )
        discard_button.setStyleSheet(
            "background-color: #d9362e; color: white; font-weight: bold;"
        )
        cancel_button = box.addButton(
            tr("main_window.unsaved_report_dialog.cancel_button"), QMessageBox.RejectRole
        )
        cancel_button.setStyleSheet("background-color: #9aa5b1; color: white;")
        save_button = box.addButton(
            tr("main_window.unsaved_report_dialog.save_button"), QMessageBox.ActionRole
        )
        save_button.setStyleSheet(
            "background-color: #2ea04f; color: white; font-weight: bold;"
        )
        box.setDefaultButton(cancel_button)
        box.exec_()

        clicked = box.clickedButton()
        if clicked is discard_button:
            return True
        if clicked is save_button:
            return self._on_save_report_clicked()
        return False

    def _on_result_edited(self) -> None:
        """Marque la fiche comme modifiée dès qu'une édition manuelle a lieu
        dans un des onglets de résultat (résumés, analyse, personnages,
        auteur sur l'onglet Couverture)."""
        if self.last_result is not None:
            self._report_dirty = True

    def _sync_edits_to_last_result(self) -> None:
        """Reprend le contenu actuellement affiché (potentiellement édité à la
        main) dans self.last_result, avant toute sauvegarde (fiche JSON ou
        export .pdf) pour que le texte modifié soit bien celui conservé."""
        if self.last_result is None:
            return

        book_title = self.book_title_input.text().strip()
        if book_title:
            self.last_result.book_title = book_title
        author = self.book_author_input.text().strip()
        if author:
            self.last_result.author = author

        # toPlainText (et non toMarkdown) : le contenu est affiché en rendu
        # Markdown (titres stylés sans les #), mais toMarkdown recoupe les
        # lignes trop longues autour de 80 colonnes (wrap purement visuel,
        # sans signification), ce qui casserait un titre long en 2 blocs.
        # toPlainText restitue un vrai retour à la ligne par paragraphe/titre
        # sans cet artefact ; _from_display_plain_text réassocie chaque bloc
        # au préfixe #/##/### du texte source d'origine.
        self.last_result.summary_text = _from_display_plain_text(
            self.summary_view.toPlainText(), self.last_result.summary_text
        )
        self.last_result.detailed_summary_text = _from_display_plain_text(
            self.detailed_summary_view.toPlainText(), self.last_result.detailed_summary_text
        )
        self.last_result.analysis_text = _from_display_plain_text(
            self.analysis_view.toPlainText(), self.last_result.analysis_text
        )

        characters = []
        for name_input, description_input in zip(
            self.character_name_inputs, self.character_description_inputs
        ):
            name = name_input.text().strip()
            description = description_input.toPlainText().strip()
            if name and description:
                characters.append(Character(name=name, description=description))
        self.last_result.characters = characters

    def _confirm_abort_running_generation(self) -> bool:
        """Retourne True si on peut fermer l'application (aucune génération en
        cours, ou l'utilisateur accepte de l'interrompre). Sans cette étape,
        fermer la fenêtre pendant une génération laissait le QThread actif au
        moment de sa destruction ("QThread: Destroyed while thread is still
        running"), avec plantage possible à la sortie."""
        if self.worker is None or not self.worker.isRunning():
            return True

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(tr("main_window.abort_generation_dialog.window_title"))
        box.setText(tr("main_window.abort_generation_dialog.text"))
        quit_button = box.addButton(
            tr("main_window.abort_generation_dialog.quit_button"), QMessageBox.YesRole
        )
        quit_button.setStyleSheet(
            "background-color: #d9362e; color: white; font-weight: bold;"
        )
        stay_button = box.addButton(
            tr("main_window.abort_generation_dialog.stay_button"), QMessageBox.RejectRole
        )
        stay_button.setStyleSheet("background-color: #9aa5b1; color: white;")
        box.setDefaultButton(stay_button)
        box.exec_()
        if box.clickedButton() is not quit_button:
            return False

        # Plus aucun signal du worker ne doit atteindre la fenêtre en cours de
        # fermeture (ex : failed, qui ouvrirait un QMessageBox).
        for signal in (
            self.worker.progress,
            self.worker.quota_updated,
            self.worker.finished_ok,
            self.worker.failed,
        ):
            try:
                signal.disconnect()
            except TypeError:
                pass
        # terminate() est brutal (le thread est tué en plein appel réseau ou
        # parsing), acceptable ici uniquement parce que le processus se
        # termine juste après ; wait() garantit que le QThread n'est plus
        # actif au moment de sa destruction.
        self.worker.terminate()
        self.worker.wait()
        # terminate() court-circuite le finally de SummarizeWorker.run() :
        # libérer ici le verrou de livre encore détenu, plutôt que de laisser
        # aux autres instances un verrou que leur détection d'orphelin ne
        # jugera mort qu'une fois ce processus complètement terminé.
        if self.worker.locked_book_hash is not None:
            instance_lock.release_book_lock(self.worker.locked_book_hash)
            self.worker.locked_book_hash = None
        return True

    def closeEvent(self, event) -> None:
        if not self._confirm_abort_running_generation():
            event.ignore()
            return
        if self._confirm_discard_unsaved_report():
            self._release_selection_lock()
            if self.active_profile is not None:
                instance_lock.release_profile_lock(self.active_profile["id"])
            instance_lock.unregister_instance()
            self._new_instance_server.close()
            event.accept()
        else:
            event.ignore()

    def _offer_pending_resumes(self) -> None:
        states = generation_resume.load_all_resume_states(config.get_settings_dir())
        if not states:
            self._refresh_pending_resumes_button()
            return

        dialog = PendingResumesDialog(states, self)
        accepted = dialog.exec_() == QDialog.Accepted

        for cleared_state in dialog.states_to_clear:
            generation_resume.clear_resume_state(config.get_settings_dir(), cleared_state.book_hash)

        if accepted and dialog.selected_state is not None:
            self._on_file_selected(dialog.selected_state.book_path)

        self._refresh_pending_resumes_button()

    def _refresh_pending_resumes_button(self) -> None:
        """Actif seulement s'il existe au moins un livre en attente de
        reprise non verrouille par une autre instance (voir
        instance_lock.is_book_locked_elsewhere(), lecture seule) : si tous
        les livres en attente sont actuellement traites ailleurs, le dialogue
        n'offrirait aucune action possible (ni reprendre, ni supprimer), donc
        autant griser le bouton plutot que de l'ouvrir pour rien. Toujours
        grise pendant une generation dans cette fenetre : l'etat du livre en
        cours, sauvegarde apres chaque lot, y serait sinon propose a la
        reprise ou a la suppression."""
        if self.drop_zone.busy:
            self.pending_resumes_button.setEnabled(False)
            return
        states = generation_resume.load_all_resume_states(config.get_settings_dir())
        any_actionable = any(
            not instance_lock.is_book_locked_elsewhere(state.book_hash) for state in states
        )
        self.pending_resumes_button.setEnabled(any_actionable)

    def _find_resume_state_for(self, book_path: str | None) -> generation_resume.ResumeState | None:
        if not book_path:
            return None
        for state in generation_resume.load_all_resume_states(config.get_settings_dir()):
            if state.book_path == book_path:
                return state
        return None

    def _on_summarize_clicked(self) -> None:
        if not self.selected_book_path:
            return

        if not self._confirm_discard_unsaved_report():
            return

        api_key = self._ensure_api_key(prompt_if_missing=True)
        if not api_key:
            return
        model = self.active_profile.get("model", MODEL_NAME) if self.active_profile is not None else MODEL_NAME
        self.quota_tracker.switch_context(api_key, model)

        resume_state = self._find_resume_state_for(self.selected_book_path)

        # Refus anticipé si une autre instance génère déjà ce livre, possible
        # ici seulement quand un état de reprise fournit déjà le hash (pour
        # une première génération, le hash n'est connu qu'après extraction :
        # ce cas est couvert par le verrou pris dans SummarizeWorker.run()).
        # Évite de vider inutilement la fiche affichée et les onglets
        # ci-dessous pour une génération qui serait de toute façon refusée.
        if resume_state is not None and instance_lock.is_book_locked_elsewhere(resume_state.book_hash):
            QMessageBox.warning(
                self,
                tr("main_window.book_locked_title"),
                tr("worker_errors.book_locked_elsewhere"),
            )
            return

        self._set_summarize_button_enabled(False)
        self.save_button.setEnabled(False)
        self.save_report_button.setEnabled(False)
        self.close_report_button.setEnabled(False)
        # Charger une fiche pendant une génération l'affichait aussitôt, pour
        # la voir écrasée sans confirmation dès que finished_ok arrivait ;
        # modifier les prompts pendant le traitement changeait le
        # comportement des lots restants d'une même génération.
        self.load_report_button.setEnabled(False)
        self.prompts_button.setEnabled(False)
        # Même raison : les lots restants partiraient avec les prompts de la
        # nouvelle langue.
        self.language_selector.setEnabled(False)
        self.drop_zone.set_busy(True)
        self._refresh_pending_resumes_button()
        # last_result est remis à None AVANT de vider les onglets : leur
        # clear() émet textChanged, que _on_result_edited interpréterait
        # sinon comme une édition manuelle de la fiche précédente. Ce faux
        # « fiche modifiée » ressortait après un échec de génération
        # (dialogue « fiche non sauvegardée » injustifié à la fermeture),
        # avec pire encore : « sauvegarder et fermer » recopiait alors les
        # onglets vidés dans la fiche précédente et pouvait écraser son
        # fichier d'origine sur disque avec du contenu vide.
        self.last_result = None
        self._last_report_source_path = None
        self._report_dirty = False
        self.extra_text_label.hide()
        self._clear_result_tabs()

        self._last_progress_message = tr("main_window.starting_status")
        self._elapsed_seconds = 0
        self.status_label.setStyleSheet("color: #555; font-size: 14px;")
        self._render_status_with_elapsed()
        self._elapsed_timer.start()

        self.quota_warning_label.hide()
        # Hash de la clé API (jamais la clé en clair) en tête de chaque
        # génération : permet de distinguer dans le journal d'appels API
        # quelles requêtes proviennent de quel compte Google/clé, en testant
        # avec plusieurs comptes (un même hash = même clé, sans jamais
        # exposer la clé elle-même si le fichier de log est partagé).
        api_key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:8]
        log_api_event(f"generation DEMARRAGE cle_api_hash={api_key_hash}")
        profile_id = self.active_profile["id"] if self.active_profile is not None else None
        self.worker = SummarizeWorker(
            self.selected_book_path, api_key, self.quota_tracker, profile_id, resume_state, model
        )
        self.worker.progress.connect(self._on_progress)
        self.worker.quota_updated.connect(self._update_quota_display)
        self.worker.finished_ok.connect(self._on_finished_ok)
        self.worker.failed.connect(self._on_failed)
        # Relache le verrou de simple selection juste avant de lancer le
        # worker : celui-ci reprend aussitot le meme verrou de son propre cote
        # (acquire_book_lock(), meme PID -> succes immediat), donc aucune
        # fenetre ou le livre apparaitrait deverrouille pour une autre
        # instance entre les deux.
        self._release_selection_lock()
        self.worker.start()

    @staticmethod
    def _format_duration(total_seconds: int) -> str:
        minutes, seconds = divmod(max(total_seconds, 0), 60)
        if minutes:
            return tr("main_window.duration_minutes", minutes=minutes, seconds=seconds)
        return tr("main_window.duration_seconds", seconds=seconds)

    def _render_status_with_elapsed(self) -> None:
        elapsed = self._format_duration(self._elapsed_seconds)
        self.status_label.setText(
            tr("main_window.elapsed_suffix", message=self._last_progress_message, elapsed=elapsed)
        )

    def _on_elapsed_tick(self) -> None:
        self._elapsed_seconds += 1
        self._render_status_with_elapsed()

    def _on_progress(self, done: int, total: int, message: str) -> None:
        self._last_progress_message = message
        self._render_status_with_elapsed()

    QUOTA_WARNING_THRESHOLD = 0.8

    def _update_quota_display(self, snapshot: QuotaSnapshot) -> None:
        in_flight_suffix = (
            tr("main_window.quota_display_in_flight_suffix", count=snapshot.requests_in_flight)
            if snapshot.requests_in_flight > 0
            else ""
        )
        self.quota_label.setText(
            tr(
                "main_window.quota_display",
                input_tokens=f"{snapshot.input_tokens_total:,}".replace(",", " "),
                output_tokens=f"{snapshot.output_tokens_total:,}".replace(",", " "),
                total_tokens=f"{snapshot.input_tokens_total + snapshot.output_tokens_total:,}".replace(",", " "),
                rpm=snapshot.requests_per_minute,
                rpm_limit=snapshot.rpm_limit,
                tpm=f"{snapshot.tokens_per_minute:,}".replace(",", " "),
                tpm_limit=f"{snapshot.tpm_limit:,}".replace(",", " "),
                rpd=snapshot.requests_today,
                rpd_limit=snapshot.rpd_limit,
                in_flight_suffix=in_flight_suffix,
            )
        )
        self._check_quota_thresholds(snapshot)

    def _check_quota_thresholds(self, snapshot: QuotaSnapshot) -> None:
        warnings = []
        if snapshot.requests_today >= snapshot.rpd_limit * self.QUOTA_WARNING_THRESHOLD:
            warnings.append(
                tr("main_window.quota_threshold_rpd", used=snapshot.requests_today, limit=snapshot.rpd_limit)
            )
        if snapshot.requests_per_minute >= snapshot.rpm_limit * self.QUOTA_WARNING_THRESHOLD:
            warnings.append(
                tr(
                    "main_window.quota_threshold_rpm",
                    used=snapshot.requests_per_minute,
                    limit=snapshot.rpm_limit,
                )
            )
        if snapshot.tokens_per_minute >= snapshot.tpm_limit * self.QUOTA_WARNING_THRESHOLD:
            tpm_used = f"{snapshot.tokens_per_minute:,}".replace(",", " ")
            tpm_limit = f"{snapshot.tpm_limit:,}".replace(",", " ")
            warnings.append(tr("main_window.quota_threshold_tpm", used=tpm_used, limit=tpm_limit))

        if warnings:
            new_text = tr("main_window.quota_threshold_prefix") + " · ".join(warnings)
            if self.quota_threshold_label.text() != new_text:
                self.quota_threshold_label.setText(new_text)
            if self.quota_threshold_label.isHidden():
                self.quota_threshold_label.show()
        elif not self.quota_threshold_label.isHidden():
            self.quota_threshold_label.hide()

    def _update_detailed_summary_placeholder(self) -> None:
        """Texte grisé de l'onglet Résumé détaillé quand il est vide. La
        mention "aucun résumé détaillé" d'une fiche qui n'en a pas passe par
        ce placeholder, jamais par le contenu du champ : elle était sinon
        enregistrée dans la fiche et exportée comme un vrai résumé."""
        report_without_detail = self.last_result is not None and not self.last_result.detailed_summary_text
        key = "no_detailed_summary" if report_without_detail else "detailed_summary_placeholder"
        self.detailed_summary_view.setPlaceholderText(tr(f"main_window.{key}"))

    def _clear_result_tabs(self) -> None:
        self.book_title_input.setText("")
        self.book_author_input.setText("")
        self.cover_label.clear()
        self.cover_label.setText(tr("main_window.no_cover"))
        self.summary_view.clear()
        self.detailed_summary_view.clear()
        self._update_detailed_summary_placeholder()
        self.analysis_view.clear()
        self._clear_characters_tab()
        self.characters_placeholder = QLabel(tr("main_window.characters_placeholder"))
        self.characters_placeholder.setStyleSheet("color: #888; padding: 12px;")
        self.characters_placeholder.setWordWrap(True)
        self.characters_layout.insertWidget(0, self.characters_placeholder)

    def _display_book_report(self, result: BookReport) -> None:
        self.book_title_input.setText(result.book_title)
        self.book_author_input.setText(result.author)

        self._display_cover(result)

        # blockSignals évite que le remplissage programmatique du contenu
        # (_set_display_text) soit interprété comme une édition manuelle de
        # l'utilisateur, ce qui marquerait à tort la fiche comme modifiée.
        for widget in (self.summary_view, self.detailed_summary_view, self.analysis_view):
            widget.blockSignals(True)
        _set_display_text(self.summary_view, result.summary_text)
        _set_display_text(self.detailed_summary_view, result.detailed_summary_text)
        self._update_detailed_summary_placeholder()
        _set_display_text(self.analysis_view, result.analysis_text)
        for widget in (self.summary_view, self.detailed_summary_view, self.analysis_view):
            widget.blockSignals(False)

        self._populate_characters_tab(result.characters)

    def _on_show_extra_generated_text(self) -> None:
        if not self.last_result or not self.last_result.extra_generated_text:
            return
        # Référence gardée sur self : sans elle, PyQt détruirait la fenêtre
        # dès la fin de cette méthode puisque non modale (pas d'exec_()
        # bloquant qui la garde vivante).
        self._extra_text_dialog = ExtraTextDialog(self.last_result.extra_generated_text, self)
        self._extra_text_dialog.show()

    def _display_cover(self, result: BookReport) -> None:
        if result.cover_image:
            pixmap = QPixmap()
            if pixmap.loadFromData(result.cover_image):
                self.cover_label.setPixmap(
                    pixmap.scaled(
                        self.cover_label.width(),
                        self.cover_label.height(),
                        Qt.KeepAspectRatio,
                        Qt.SmoothTransformation,
                    )
                )
            else:
                self.cover_label.setText(tr("main_window.no_cover"))
        else:
            self.cover_label.setText(tr("main_window.no_cover"))

    def _on_cover_context_menu(self, pos) -> None:
        if not self.last_result:
            return
        menu = QMenu(self)
        set_cover_action = menu.addAction(tr("main_window.set_cover_action"))
        set_cover_action.triggered.connect(self._on_set_cover_manually)
        menu.exec_(self.cover_label.mapToGlobal(pos))

    def _on_set_cover_manually(self) -> None:
        if not self.last_result:
            return
        default_dir = config.load_last_cover_dir()
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("main_window.set_cover_dialog_title"),
            str(default_dir) if default_dir else "",
            tr("main_window.set_cover_dialog_filter"),
        )
        if not path:
            return
        raw_bytes = Path(path).read_bytes()
        pixmap = QPixmap()
        if not pixmap.loadFromData(raw_bytes):
            QMessageBox.warning(
                self, tr("main_window.set_cover_action"), tr("main_window.set_cover_invalid_image")
            )
            return
        self.last_result.cover_image = shrink_cover_image(raw_bytes)
        self._report_dirty = True
        self._display_cover(self.last_result)
        config.save_last_cover_dir(Path(path).parent)

    _MAX_LISTED_MISSING_CHAPTERS = 15

    def _on_finished_ok(self, result: BookReport) -> None:
        self._elapsed_timer.stop()
        self.last_result = result
        self._last_result_source_stem = (
            Path(self.selected_book_path).stem if self.selected_book_path else None
        )
        self._last_report_source_path = None
        self._report_dirty = True
        self._display_book_report(result)
        self.result_tabs.setCurrentIndex(0)
        winsound.PlaySound(
            str(config.get_success_sound_path()), winsound.SND_FILENAME | winsound.SND_ASYNC
        )
        mode = (
            tr("main_window.mode_split", chapter_count=result.chapter_count)
            if result.was_split
            else tr("main_window.mode_single")
        )
        duration = self._format_duration(self._elapsed_seconds)
        self.status_label.setStyleSheet("color: #2ea04f; font-weight: bold; font-size: 14px;")
        self.status_label.setText(tr("main_window.finished_status", duration=duration, mode=mode))
        if result.extra_generated_text:
            self.extra_text_label.show()
        else:
            self.extra_text_label.hide()
        self._set_summarize_button_enabled(True)
        self.save_button.setEnabled(True)
        self.save_report_button.setEnabled(True)
        self.close_report_button.setEnabled(True)
        self.load_report_button.setEnabled(True)
        self.prompts_button.setEnabled(True)
        self.language_selector.setEnabled(True)
        self.drop_zone.set_busy(False)
        self._refresh_pending_resumes_button()
        # Filet de sécurité : après une rafale de show()/hide()/setText() sur les
        # labels de quota pendant le traitement, force un repaint pour garantir
        # que le contenu final s'affiche (observé bloqué visuellement sur Windows
        # après un traitement long, bien que les données soient à jour en mémoire).
        self.repaint()
        # Avertissement affiché APRES la fiche (déjà affichée ci-dessus, même
        # partielle) plutôt que de bloquer toute la génération pour un champ
        # manquant parmi d'autres (revu le 2026-08-01) : l'utilisateur garde
        # les champs valides déjà générés (ex : résumés) sous les yeux et peut
        # choisir en connaissance de cause de les compléter à la main ou de
        # relancer une génération à zéro pour les champs listés ci-dessous.
        if result.missing_fields:
            QMessageBox.warning(
                self,
                tr("main_window.warning_title"),
                tr("gemini_errors.empty_report_fields", field_names=", ".join(result.missing_fields)),
            )
        if result.missing_chapters:
            titles = result.missing_chapters[: self._MAX_LISTED_MISSING_CHAPTERS]
            if len(result.missing_chapters) > len(titles):
                titles = titles + ["(...)"]
            QMessageBox.warning(
                self,
                tr("main_window.warning_title"),
                tr(
                    "gemini_errors.missing_chapters",
                    count=len(result.missing_chapters),
                    chapter_titles="\n".join(titles),
                ),
            )

    def _on_failed(self, error_message: str, error_kind: str | None) -> None:
        self._elapsed_timer.stop()
        duration = self._format_duration(self._elapsed_seconds)
        self.status_label.setStyleSheet("color: #b02a2a; font-weight: bold; font-size: 14px;")
        self.status_label.setText(tr("main_window.failed_status", duration=duration))
        self._set_summarize_button_enabled(True)
        self.load_report_button.setEnabled(True)
        self.prompts_button.setEnabled(True)
        self.language_selector.setEnabled(True)
        self.drop_zone.set_busy(False)
        self._refresh_pending_resumes_button()
        if error_kind in ("daily_quota", "rate_quota"):
            self.quota_warning_label.setText(tr("main_window.quota_exceeded_warning"))
            self.quota_warning_label.show()
        resume_state = self._find_resume_state_for(self.selected_book_path)
        # error_kind "book_locked" : la génération a été refusée parce qu'une
        # autre instance traite déjà ce livre - suggérer de recliquer sur
        # "Résumer" pour reprendre serait contradictoire avec ce refus.
        # error_kind "content_blocked" : Gemini a bloqué ce lot précis pour son
        # contenu (ex. PROHIBITED_CONTENT) - un nouvel essai sur le même lot
        # échouera de la même façon, donc pas de suggestion de reprise ici. Le
        # fichier de reprise reste néanmoins sauvegardé comme pour tout autre
        # échec partiel (voir worker.py) : l'utilisateur peut toujours choisir
        # de la déclencher lui-même depuis "Reprises en attente".
        if resume_state is not None and error_kind not in ("book_locked", "content_blocked"):
            if error_kind == "daily_quota":
                wait_hint = tr("main_window.resume_wait_hint_daily")
            elif error_kind == "rate_quota":
                wait_hint = tr("main_window.resume_wait_hint_minute")
            elif error_kind == "safety_stopped":
                # Réponse interrompue par les filtres de sécurité : un nouvel
                # essai peut aboutir, mais rien ne permet de parler d'un
                # simple aléa ponctuel comme dans le cas générique ci-dessous.
                wait_hint = tr("main_window.resume_wait_hint_safety")
            else:
                # Pas un problème de quota (ex : réponse mal formée renvoyée par Gemini,
                # aléa ponctuel) : aucun délai à attendre, un nouvel essai peut suffire
                # immédiatement, contrairement aux cas de quota traités ci-dessus.
                wait_hint = tr("main_window.resume_wait_hint_other")
            error_message += tr(
                "main_window.resume_hint_suffix",
                batches_done=resume_state.batches_done,
                batches_total=resume_state.batches_total,
                wait_hint=wait_hint,
            )
        QMessageBox.critical(self, tr("main_window.error_title"), error_message)

    def _default_save_dir(self) -> Path:
        """Dossier proposé par défaut à l'enregistrement d'une fiche : celui
        d'où provient la fiche affichée si elle a été chargée, sinon le
        dernier dossier utilisé pour une fiche, sinon Documents\\Distillat\\Fiches."""
        if self._last_report_source_path is not None:
            return self._last_report_source_path.parent
        return config.load_last_report_dir() or config.get_reports_dir()

    def _default_pdf_dir(self) -> Path:
        """Dossier proposé par défaut à l'export PDF : celui d'où provient la
        fiche affichée si elle a été chargée, sinon le dernier dossier utilisé
        pour un export PDF, sinon Documents\\Distillat\\Fiches."""
        if self._last_report_source_path is not None:
            return self._last_report_source_path.parent
        return config.load_last_pdf_dir() or config.get_reports_dir()

    def _on_save_clicked(self) -> None:
        if not self.last_result:
            return
        self._sync_edits_to_last_result()

        base_name = self._last_result_source_stem or self.last_result.book_title
        default_path = str(self._default_pdf_dir() / f"{sanitize_filename(base_name)}.pdf")
        path, _ = QFileDialog.getSaveFileName(
            self, tr("main_window.save_pdf_dialog_title"), default_path, tr("main_window.save_pdf_filter")
        )
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"

        try:
            export_book_report_to_pdf(self.last_result, path)
            config.save_last_pdf_dir(Path(path).parent)
            QMessageBox.information(
                self, tr("main_window.save_success_title"), tr("main_window.pdf_saved_message", path=path)
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, tr("main_window.save_error_title"), str(exc))

    def _on_save_report_clicked(self) -> bool:
        """Retourne True si la fiche a bien été sauvegardée (False si annulé
        par l'utilisateur ou en erreur), pour permettre à l'appelant de savoir
        s'il peut continuer une action qui dépendait de cette sauvegarde."""
        if not self.last_result:
            return False
        self._sync_edits_to_last_result()

        if self._last_report_source_path is not None:
            default_name = self._last_report_source_path.name
        else:
            default_name = self.last_result.suggested_filename(self._last_result_source_stem)
        default_path = str(self._default_save_dir() / default_name)
        # DontConfirmOverwrite : réenregistrer la fiche qu'on vient d'ouvrir ne
        # doit pas demander « le fichier existe déjà, remplacer ? ». La
        # confirmation est reposée à la main uniquement si la cible est un
        # AUTRE fichier existant.
        path, _ = QFileDialog.getSaveFileName(
            self,
            tr("main_window.save_report_dialog_title"),
            default_path,
            tr("main_window.save_report_filter"),
            options=QFileDialog.DontConfirmOverwrite,
        )
        if not path:
            return False
        if not path.lower().endswith(REPORT_EXTENSION):
            path = path[: -len(".json")] if path.lower().endswith(".json") else path
            path += REPORT_EXTENSION

        target = Path(path)
        overwrites_source = (
            self._last_report_source_path is not None
            and target == self._last_report_source_path
        )
        if target.exists() and not overwrites_source:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle(tr("main_window.existing_file_title"))
            box.setText(tr("main_window.existing_file_message", path=path))
            yes_button = box.addButton(tr("main_window.yes"), QMessageBox.YesRole)
            no_button = box.addButton(tr("main_window.no"), QMessageBox.NoRole)
            box.setDefaultButton(no_button)
            box.exec_()
            if box.clickedButton() is not yes_button:
                return False

        try:
            self.last_result.save(target)
            self._report_dirty = False
            self._last_report_source_path = target
            self._last_result_source_stem = target.stem.removesuffix(".distillat")
            config.save_last_report_dir(target.parent)
            if overwrites_source:
                QMessageBox.information(
                    self, tr("main_window.save_success_title"), tr("main_window.report_overwritten_message")
                )
            else:
                QMessageBox.information(
                    self, tr("main_window.save_success_title"), tr("main_window.report_saved_message", path=path)
                )
            return True
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, tr("main_window.save_error_title"), str(exc))
            return False

    def _on_load_report_clicked(self) -> None:
        if not self._confirm_discard_unsaved_report():
            return
        default_dir = config.load_last_report_dir() or config.get_reports_dir()
        path, _ = QFileDialog.getOpenFileName(
            self, tr("main_window.load_report_dialog_title"), str(default_dir), tr("main_window.load_report_filter")
        )
        if not path:
            return
        self._load_report_from_path(path)

    def _on_report_dropped(self, path: str) -> None:
        if not self._confirm_discard_unsaved_report():
            return
        self._load_report_from_path(path)

    def _load_report_from_path(self, path: str) -> None:
        try:
            result = BookReport.load(Path(path))
        # TypeError/AttributeError couvrent un JSON syntaxiquement valide mais
        # de forme inattendue (racine qui n'est pas un objet, entrée de
        # characters qui n'est pas un dict...) : sans cela, une fiche
        # corrompue ou modifiée à la main plantait l'application au lieu
        # d'afficher ce message d'erreur.
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            QMessageBox.critical(
                self, tr("main_window.load_error_title"), tr("main_window.load_error_message", error=exc)
            )
            return

        loaded_path = Path(path)
        if loaded_path.name.lower().endswith(LEGACY_REPORT_EXTENSION):
            loaded_path = self._migrate_legacy_report(loaded_path, result)

        self.last_result = result
        self._last_result_source_stem = loaded_path.stem.removesuffix(".distillat")
        self._last_report_source_path = loaded_path
        self._report_dirty = False
        config.save_last_report_dir(self._last_report_source_path.parent)
        self._display_book_report(result)
        self.status_label.setText(tr("main_window.report_loaded_status", filename=os.path.basename(str(loaded_path))))
        self.extra_text_label.hide()
        self.save_button.setEnabled(True)
        self.save_report_button.setEnabled(True)
        self.close_report_button.setEnabled(True)

    def _migrate_legacy_report(self, legacy_path: Path, result: BookReport) -> Path:
        """Renomme sur place une fiche ouverte sous l'ancienne extension
        .distillat.json vers .dstl, informe l'utilisateur, puis lui propose
        de migrer en une fois tous ses fichiers .distillat.json. Retourne le
        nouveau chemin en cas de succès, ou le chemin d'origine inchangé si
        le renommage a échoué (fichier verrouillé/lecture seule) : le
        chargement de la fiche n'est jamais bloqué par cet échec.

        Complète aussi au passage la mention IA (result.ai_model) si cette
        fiche est antérieure à l'ajout de ce champ, et réenregistre le
        fichier .dstl fraîchement renommé dans ce cas : la migration
        d'extension est le meilleur moment pour que toute fiche produite par
        Distillat porte cette mention, même approximative (voir
        BookReport.ensure_ai_model_mentioned())."""
        base_name = legacy_path.name[: -len(LEGACY_REPORT_EXTENSION)]
        new_path = legacy_path.with_name(f"{base_name}{REPORT_EXTENSION}")
        try:
            legacy_path.rename(new_path)
        except OSError as exc:
            QMessageBox.warning(
                self,
                tr("main_window.warning_title"),
                tr("main_window.report_migration_rename_error", error=exc),
            )
            return legacy_path

        if result.ensure_ai_model_mentioned():
            try:
                result.save(new_path)
            except OSError:
                pass

        QMessageBox.information(
            self,
            tr("main_window.save_success_title"),
            tr("main_window.report_migrated_message", filename=new_path.name),
        )
        self._offer_bulk_migration(new_path.parent)
        return new_path

    def _offer_bulk_migration(self, default_dir: Path) -> None:
        """Propose à l'utilisateur de migrer en une fois tous les fichiers
        .distillat.json d'un dossier (et ses sous-dossiers) vers .dstl."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(tr("main_window.save_success_title"))
        box.setText(tr("main_window.bulk_migration_question"))
        yes_button = box.addButton(tr("main_window.yes"), QMessageBox.YesRole)
        box.addButton(tr("main_window.no"), QMessageBox.NoRole)
        box.setDefaultButton(yes_button)
        box.exec_()
        if box.clickedButton() is not yes_button:
            return

        chosen_dir = QFileDialog.getExistingDirectory(
            self, tr("main_window.bulk_migration_dialog_title"), str(default_dir)
        )
        if not chosen_dir:
            return

        success_count = 0
        errors: list[str] = []
        for legacy_file in Path(chosen_dir).rglob(f"*{LEGACY_REPORT_EXTENSION}"):
            base_name = legacy_file.name[: -len(LEGACY_REPORT_EXTENSION)]
            target = legacy_file.with_name(f"{base_name}{REPORT_EXTENSION}")
            if target.exists():
                errors.append(str(legacy_file))
                continue
            try:
                legacy_file.rename(target)
                success_count += 1
            except OSError:
                errors.append(str(legacy_file))
                continue
            # Complète aussi la mention IA (voir _migrate_legacy_report()) :
            # une erreur de lecture/écriture ici ne remet pas en cause le
            # renommage déjà compté en succès, la fiche reste utilisable,
            # simplement sans cette mention ajoutée après coup.
            try:
                migrated_report = BookReport.load(target)
                if migrated_report.ensure_ai_model_mentioned():
                    migrated_report.save(target)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass

        if errors:
            QMessageBox.warning(
                self,
                tr("main_window.warning_title"),
                tr(
                    "main_window.bulk_migration_summary_with_errors",
                    success_count=success_count,
                    error_count=len(errors),
                    errors="\n".join(errors),
                ),
            )
        else:
            QMessageBox.information(
                self,
                tr("main_window.save_success_title"),
                tr("main_window.bulk_migration_summary_success", count=success_count),
            )
