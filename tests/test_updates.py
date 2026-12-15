"""Détection d'une nouvelle version (GitHub simulé)."""
import io
import json
import threading
from urllib.error import URLError

from tests.support import OPENED_URLS, DistillatTestCase, wait_until

from app import update_checker


class UpdateTests(DistillatTestCase):
    def github_answers(self, answer):
        """`answer` : contenu de la réponse, ou exception à lever."""

        def urlopen(request, timeout):
            if isinstance(answer, BaseException):
                raise answer
            return io.BytesIO(answer.encode("utf-8"))

        self.patch(update_checker.urllib.request, "urlopen", urlopen)

    def start_check(self, window):
        """Lance la vraie vérification et attend la fin de son thread."""
        before = set(threading.enumerate())
        update_checker.check_for_updates_on_startup(window)
        for thread in set(threading.enumerate()) - before:
            thread.join(5)

    def test_version_comparison(self):
        for latest, current, newer in (
            ("v1.6.2", "1.6.1", True),
            ("1.10.0", "1.9.9", True),  # comparaison numérique, pas alphabétique
            ("v1.6.1", "1.6.1", False),
            ("v1.6.0", "1.6.1", False),
            ("derniere", "1.6.1", False),
            ("", "1.6.1", False),
        ):
            with self.subTest(latest=latest):
                self.assertIs(update_checker._is_newer(latest, current), newer)

    def test_latest_version_is_read_from_github(self):
        self.github_answers(json.dumps({"tag_name": "v9.8.7"}))
        self.assertEqual(update_checker._fetch_latest_tag(), "v9.8.7")

    def test_network_problems_are_silent(self):
        for answer in (URLError("x"), TimeoutError(), ConnectionResetError(), "pas du JSON", "{}"):
            with self.subTest(repr(answer)):
                self.github_answers(answer)
                self.assertIsNone(update_checker._fetch_latest_tag())

    def test_banner_appears_and_opens_the_download_page(self):
        window = self.open_main_window()
        self.assertTrue(window.update_banner_label.isHidden())
        self.github_answers(json.dumps({"tag_name": "v999.0.0"}))
        self.start_check(window)
        self.assertTrue(wait_until(lambda: not window.update_banner_label.isHidden()))
        self.assertIn("999.0.0", window.update_banner_label.text())
        window.update_banner_label.linkActivated.emit("#")
        self.assertEqual(OPENED_URLS, [update_checker.releases_page_url()])

    def test_no_banner_when_up_to_date_or_offline(self):
        window = self.open_main_window()
        for answer in (json.dumps({"tag_name": f"v{update_checker.VERSION}"}), URLError("x")):
            with self.subTest(repr(answer)):
                self.github_answers(answer)
                self.start_check(window)
                wait_until(lambda: False, timeout=0.2)
                self.assertTrue(window.update_banner_label.isHidden())
