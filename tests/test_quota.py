"""Suivi du quota : jour du Pacifique, fenêtre d'une minute, compteurs séparés."""
from datetime import datetime, timezone
from types import SimpleNamespace

from tests.support import DistillatTestCase

from app import quota_tracker
from app.quota_tracker import QuotaTracker


class QuotaTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.seconds = 1000.0
        self.patch(quota_tracker, "time", SimpleNamespace(monotonic=lambda: self.seconds))
        self.set_date("2026-12-15 20:00")

    def set_date(self, utc):
        now = datetime.strptime(utc, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        self.patch(quota_tracker, "datetime", SimpleNamespace(now=now.astimezone))

    def tracker(self, key="cle", model="modele"):
        tracker = QuotaTracker(self.settings_dir / "attente.json", settings_dir=self.settings_dir)
        tracker.switch_context(key, model)
        return tracker

    def test_day_changes_at_midnight_pacific_time(self):
        # Minuit en Californie : 8 h UTC en hiver, 7 h UTC en été.
        for before, after in (
            ("2026-12-15 07:59", "2026-12-15 08:00"),
            ("2026-07-15 06:59", "2026-07-15 07:00"),
        ):
            with self.subTest(after):
                self.set_date(before)
                tracker = self.tracker(key=after)
                tracker.record_call(1, 1)
                self.assertEqual(tracker.snapshot().requests_today, 1)
                self.set_date(after)
                self.assertEqual(tracker.snapshot().requests_today, 0)

    def test_daily_count_survives_a_restart_but_not_the_night(self):
        self.tracker().record_call(1, 1)
        self.assertEqual(self.tracker().snapshot().requests_today, 1)
        self.set_date("2026-12-16 20:00")
        self.assertEqual(self.tracker().snapshot().requests_today, 0)

    def test_minute_window(self):
        tracker = self.tracker()
        tracker.record_call(100, 10)
        self.seconds += 30
        tracker.record_call(200, 20)
        self.assertEqual(tracker.snapshot().requests_per_minute, 2)
        both = tracker.snapshot().tokens_per_minute
        self.seconds += 31
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot.requests_per_minute, 1)
        self.assertLess(snapshot.tokens_per_minute, both)
        self.assertEqual(snapshot.requests_today, 2)

    def test_counts_are_separate_for_each_key_and_model(self):
        tracker = self.tracker("cle1", "modele1")
        tracker.record_call(1, 1)
        for key, model in (("cle2", "modele1"), ("cle1", "modele2")):
            with self.subTest(key=key, model=model):
                tracker.switch_context(key, model)
                snapshot = tracker.snapshot()
                self.assertEqual((snapshot.requests_today, snapshot.requests_per_minute), (0, 0))
        tracker.switch_context("cle1", "modele1")
        self.assertEqual(tracker.snapshot().requests_today, 1)

    def test_same_context_keeps_the_current_minute(self):
        tracker = self.tracker()
        tracker.record_call(1, 1)
        tracker.switch_context("cle", "modele")
        self.assertEqual(tracker.snapshot().requests_per_minute, 1)

    def test_limits_are_separate_and_never_below_one(self):
        tracker = self.tracker("cle1")
        quota_tracker.save_quota_limits(tracker.quota_limits_path, 7, 0, 42)
        snapshot = self.tracker("cle1").snapshot()
        self.assertEqual((snapshot.rpm_limit, snapshot.tpm_limit, snapshot.rpd_limit), (7, 1, 42))
        self.assertEqual(self.tracker("cle2").snapshot().rpd_limit, quota_tracker.DEFAULT_RPD_LIMIT)

    def test_damaged_files_fall_back_to_default_values(self):
        for content in ("", "{", "{}", '{"date": "hier", "requests": 3}'):
            with self.subTest(content):
                for path in self.settings_dir.glob("*quota*"):
                    path.unlink()
                tracker = self.tracker()
                tracker.daily_state_path.write_text(content, encoding="utf-8")
                tracker.quota_limits_path.write_text(content, encoding="utf-8")
                snapshot = self.tracker().snapshot()
                self.assertEqual(snapshot.requests_today, 0)
                self.assertEqual(snapshot.rpm_limit, quota_tracker.DEFAULT_RPM_LIMIT)

    def test_api_key_never_appears_in_file_names(self):
        self.tracker("cle-tres-secrete").record_call(1, 1)
        names = [path.name for path in self.settings_dir.iterdir()]
        self.assertTrue(names)
        self.assertFalse([name for name in names if "secrete" in name])
