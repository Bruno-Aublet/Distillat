"""Fichier de réglages : corruption, accès concurrents, avertissement."""
import json
import sys
import threading
from unittest import mock

from tests.support import DistillatTestCase

import main
from app import config, main_window

SETTINGS = {"api_profiles": [{"id": "x", "name": "FICTIF"}]}
CORRUPT = '{"api_profiles":[{"id":"x","name":"FICTIF"}],"lang'


class SettingsFileTests(DistillatTestCase):
    def read(self):
        return json.loads(self.settings_path.read_text(encoding="utf-8"))

    def test_corrupt_file_is_set_aside(self):
        self.settings_path.write_text(CORRUPT, encoding="utf-8")
        config.save_settings({"language": "fr"})
        (backup,) = self.settings_dir.glob("settings.json.corrompu_*")
        self.assertEqual(backup.read_text(encoding="utf-8"), CORRUPT)
        self.assertEqual(self.read(), {"language": "fr"})
        self.assertEqual(config.take_corrupt_settings_backup(), backup)
        self.assertIsNone(config.take_corrupt_settings_backup())

    def test_short_concurrent_read_is_absorbed(self):
        self.settings_path.write_text(json.dumps(SETTINGS))
        reader = open(self.settings_path)
        threading.Timer(0.3, reader.close).start()
        config.save_settings({"language": "en"})
        self.assertEqual(self.read(), {**SETTINGS, "language": "en"})

    def test_locked_file_is_never_overwritten(self):
        self.settings_path.write_text(json.dumps(SETTINGS))
        with open(self.settings_path):
            # Simples commodités : échec silencieux, sans exception.
            config.save_language_setting("fr")
            config.save_last_report_dir(self.work_dir)
            with self.assertRaises(OSError):
                config.add_profile({"id": "y", "name": "Z"})
        self.assertEqual(self.read(), SETTINGS)
        self.assertEqual(list(self.settings_dir.glob("*.tmp")), [])


class CorruptSettingsWarningTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.warnings = []
        self.patch(main_window.QMessageBox, "warning", lambda *args: self.warnings.append(args[2]))

    def start_application(self, *arguments, routed=False):
        """Exécute main.main() sans fenêtre ni accès au Registre."""
        with mock.patch.multiple(
            main,
            QApplication=mock.Mock(return_value=mock.Mock(exec_=mock.Mock(return_value=0))),
            QSplashScreen=mock.Mock(),
            MainWindow=mock.Mock(),
            route_to_empty_instance=lambda path: routed,
        ), mock.patch.multiple(
            config,
            copy_sample_reports=mock.Mock(),
            ensure_dstl_file_association=mock.Mock(),
            ensure_dstl_thumbnail_handler=mock.Mock(),
        ), mock.patch.object(
            main.i18n, "install_qt_menu_translator"  # refuse un faux QApplication
        ), mock.patch.object(sys, "argv", ["main.py", *arguments]):
            try:
                main.main()
            except SystemExit:
                pass

    def test_user_is_warned_once_at_startup(self):
        self.settings_path.write_text(CORRUPT, encoding="utf-8")
        self.start_application()
        (backup,) = self.settings_dir.glob("settings.json.corrompu_*")
        self.assertEqual(len(self.warnings), 1)
        self.assertIn(str(backup), self.warnings[0])
        self.start_application()
        self.assertEqual(len(self.warnings), 1)

    def test_user_is_warned_when_report_opens_in_another_instance(self):
        self.settings_path.write_text(CORRUPT, encoding="utf-8")
        self.start_application("fiche.dstl", routed=True)
        self.assertEqual(len(self.warnings), 1)

    def test_no_warning_with_valid_settings(self):
        self.settings_path.write_text(json.dumps(SETTINGS))
        self.start_application()
        self.assertEqual(self.warnings, [])
