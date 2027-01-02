"""Point d'entrée de l'application Distillat."""
import sys

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QIcon, QPixmap
from PyQt5.QtWidgets import QApplication, QMessageBox, QSplashScreen

from app import config, i18n, instance_lock
from app.i18n import tr
from app.instance_routing import route_to_empty_instance
from app.main_window import (
    LEGACY_REPORT_EXTENSION,
    REPORT_EXTENSION,
    SERIES_ARGUMENT,
    MainWindow,
    warn_if_settings_were_corrupt,
)


def _detect_report_argument() -> str | None:
    """Chemin de fiche passé en argument (ouverture par double-clic Windows
    sur un .dstl ou, encore, un .distillat.json), ou None si l'application a
    été lancée normalement (aucun argument, ou argument non reconnu comme
    fiche)."""
    if len(sys.argv) < 2:
        return None
    candidate = sys.argv[1]
    if candidate.lower().endswith((REPORT_EXTENSION, LEGACY_REPORT_EXTENSION)):
        return candidate
    return None


def _detect_series_argument() -> str | None:
    """Série à générer, transmise par une autre fenêtre de Distillat (voir
    MainWindow._launch_series_elsewhere())."""
    if len(sys.argv) > 1 and sys.argv[1].startswith(SERIES_ARGUMENT):
        return sys.argv[1][len(SERIES_ARGUMENT):]
    return None


def main() -> None:
    config.copy_sample_reports()
    config.ensure_dstl_file_association()
    config.ensure_dstl_thumbnail_handler()
    i18n.init_language()

    app = QApplication(sys.argv)
    app.setApplicationName("Distillat")
    i18n.install_qt_menu_translator(app)
    app.setStyleSheet(
        """
        QToolTip {
            background-color: #ffffe1;
            color: #333333;
            border: 1px solid #999999;
        }
        """
    )

    icon_path = config.get_app_icon_path()
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    # Avant le routage ci-dessous, après lequel ce process peut s'arrêter sans
    # jamais afficher de fenêtre : l'avertissement serait alors perdu.
    warn_if_settings_were_corrupt()

    report_path = _detect_report_argument()
    if report_path is not None:
        if route_to_empty_instance(report_path):
            return
        if instance_lock.count_alive_instances() >= instance_lock.MAX_INSTANCES:
            QMessageBox.warning(
                None,
                tr("main_window.max_instances_title"),
                tr("main_window.max_instances_message", max_instances=instance_lock.MAX_INSTANCES),
            )
            return

    splash = None
    if icon_path.exists():
        splash = QSplashScreen(QPixmap(str(icon_path)), Qt.WindowStaysOnTopHint)
        splash.show()
        app.processEvents()

    series_hash = _detect_series_argument()
    window = MainWindow(initial_report_path=report_path, initial_series_hash=series_hash)
    if splash is not None:
        splash.finish(window)
    window.show()
    if series_hash is None:  # sinon, une génération démarre tout de suite
        window._offer_pending_resumes()

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
