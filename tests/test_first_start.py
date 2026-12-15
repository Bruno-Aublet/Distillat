"""Premier démarrage (langue) et reprise des fichiers d'anciennes versions."""
import json
from types import SimpleNamespace

from tests.support import BOOK_HASH, PROJECT_DIR, DistillatTestCase

from app import config, generation_resume, i18n, quota_tracker
from app.prompts_store import load_custom_prompts
from app.quota_tracker import QuotaTracker


class LanguageTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(i18n.set_language, i18n.current_language())

    def start(self, system):
        locale = SimpleNamespace(name=lambda: system)
        self.patch(i18n, "QLocale", SimpleNamespace(system=lambda: locale))
        i18n.init_language()
        return i18n.current_language()

    def test_system_language_is_used_the_first_time(self):
        for system, expected in (("fr_FR", "fr"), ("fr_CA", "fr"), ("en_US", "en"), ("de_DE", "en"), ("C", "en")):
            with self.subTest(system):
                self.settings_path.unlink(missing_ok=True)
                self.assertEqual(self.start(system), expected)
                # Enregistrée : le lancement suivant ne dépend plus du système.
                self.assertEqual(self.start("en_US" if expected == "fr" else "fr_FR"), expected)


class OldFilesTests(DistillatTestCase):
    OLD_MODEL = "gemini-3.5-flash"

    def write(self, name, data):
        (self.settings_dir / name).write_text(json.dumps(data), encoding="utf-8")

    def test_old_prompts_go_to_the_first_profile_only(self):
        # Format d'origine : ni profil ni langue (l'application était en français).
        self.write("settings.json", {"prompts": {"full_report": "perso"}})
        self.assertEqual(load_custom_prompts("fr", "p1"), {"full_report": "perso"})
        self.assertEqual(load_custom_prompts("en", "p1"), {})
        self.assertEqual(load_custom_prompts("fr", "p2"), {})

    def test_old_prompts_by_language(self):
        self.write("settings.json", {"prompts": {"fr": {"full_report": "a"}, "en": {"full_report": "b"}}})
        self.assertEqual(load_custom_prompts("en", "p1"), {"full_report": "b"})

    def test_old_quota_files(self):
        today = quota_tracker._pacific_today()
        today = today if isinstance(today, str) else today.isoformat()
        hashed = quota_tracker.api_key_hash("cle")
        for state, limit in (
            (".quota_state.json", "quota_limits.json"),
            (f".quota_state_{hashed}.json", f"quota_limits_{hashed}.json"),
        ):
            with self.subTest(state):
                for path in self.settings_dir.glob("*quota*"):
                    path.unlink()
                self.write(state, {"date": today, "requests": 4})
                quota_tracker.save_quota_limits(self.settings_dir / limit, 9, 8, 7)
                tracker = QuotaTracker(self.settings_dir / "attente.json", settings_dir=self.settings_dir)
                tracker.switch_context("cle", self.OLD_MODEL)
                snapshot = tracker.snapshot()
                self.assertEqual((snapshot.requests_today, snapshot.rpm_limit, snapshot.rpd_limit), (4, 9, 7))
                # Repris une seule fois : un autre compte repart de zéro.
                tracker.switch_context("autre", self.OLD_MODEL)
                snapshot = tracker.snapshot()
                self.assertEqual(
                    (snapshot.requests_today, snapshot.rpm_limit), (0, quota_tracker.DEFAULT_RPM_LIMIT)
                )

    def test_old_resume_file(self):
        self.write(
            ".generation_resume.json",
            {
                "book_path": "l.epub",
                "book_hash": BOOK_HASH,
                "chapter_summaries": [["a", "b"]],
                "batches_done": 1,
                "batches_total": 3,
            },
        )
        for _ in range(2):  # la seconde lecture ne trouve plus que le nouveau fichier
            (state,) = generation_resume.load_all_resume_states(self.settings_dir)
            self.assertEqual((state.book_path, state.batches_done), ("l.epub", 1))
        self.assertFalse((self.settings_dir / ".generation_resume.json").exists())


class SampleReportsTests(DistillatTestCase):
    """Fiches d'exemple copiées dans le dossier des fiches."""

    def setUp(self):
        super().setUp()
        self.patch(config, "get_reports_dir", lambda: self.work_dir)
        self.names = sorted(path.name for path in (PROJECT_DIR / "Fiches").glob("*.dstl"))
        self.assertTrue(self.names)

    def assert_kept(self, existing_name):
        (self.work_dir / existing_name).write_text("modifiée", encoding="utf-8")
        config.copy_sample_reports()
        self.assertEqual(sorted(path.name for path in self.work_dir.iterdir()), self.names)
        self.assertEqual((self.work_dir / self.names[0]).read_text(encoding="utf-8"), "modifiée")

    def test_modified_sample_is_not_overwritten(self):
        self.assert_kept(self.names[0])

    def test_old_sample_is_renamed_not_duplicated(self):
        self.assert_kept(self.names[0].replace(".dstl", ".distillat.json"))
