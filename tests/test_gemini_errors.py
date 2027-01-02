"""Erreurs de l'API Gemini : bon message, et lots déjà faits conservés."""
from types import SimpleNamespace

from tests.support import BATCH_REPLY, DistillatTestCase

from google.genai import errors as genai_errors

from app import gemini_client
from app.i18n import tr


def _error(code, *details):
    error_class = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return error_class(code, {"error": {"code": code, "message": "x", "status": "X", "details": list(details)}})


def _quota(quota_id):
    return {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": quota_id}]}


_INVALID_KEY = {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}

# (erreur, clé du message attendu, error_kind attendu)
CASES = (
    (_error(429, _quota("GenerateRequestsPerDayPerProjectPerModel-FreeTier")), "daily_quota_exceeded", "daily_quota"),
    (_error(429, _quota("GenerateRequestsPerMinutePerProject")), "rate_quota_exceeded", "rate_quota"),
    (_error(429), "rate_quota_exceeded", "rate_quota"),
    (_error(500), "internal_server_error", None),
    (_error(503), "service_unavailable", None),
    (_error(504), "deadline_exceeded", None),
    (_error(400, _INVALID_KEY), "invalid_api_key", None),
    (_error(403), "invalid_api_key", None),
)


class GeminiErrorTests(DistillatTestCase):
    def test_each_error_has_its_own_message(self):
        for error, key, kind in CASES:
            with self.subTest(code=error.code, key=key):
                self.assertEqual(
                    gemini_client._friendly_error_message(error), (tr(f"gemini_errors.{key}"), kind)
                )

    def test_unknown_error_shows_its_code(self):
        message, kind = gemini_client._friendly_error_message(_error(418))
        self.assertIn("418", message)
        self.assertIsNone(kind)

    def test_finished_batches_survive_every_error(self):
        for error, key, _ in CASES:
            with self.subTest(code=error.code, key=key):
                status, message, client, _ = self.generate([BATCH_REPLY, error])
                self.assertEqual((status, message), ("failed", tr(f"gemini_errors.{key}")))
                self.assertEqual(self.saved_state().batches_done, 1)
                # Aucun nouvel essai automatique : il consommerait le quota.
                self.assertEqual(client.sent, 2)

    def test_failed_request_counts_in_the_quota(self):
        _, _, _, tracker = self.generate([BATCH_REPLY, _error(503)])
        self.assertEqual(tracker.snapshot().requests_today, 2)

    def test_error_on_the_first_batch_keeps_the_book(self):
        status, _, _, _ = self.generate([_error(503)])
        state = self.saved_state()
        self.assertEqual((status, state.batches_done, state.batches_total, state.token_count), ("failed", 0, 3, 450_000))
        self.assertEqual([chapters for chapters, _ in state.batches], [[["c0", "x"]], [["c1", "x"]], [["c2", "x"]]])

    def test_blocked_content(self):
        usage = SimpleNamespace(prompt_token_count=1, candidates_token_count=None)
        before_writing = SimpleNamespace(
            usage_metadata=usage,
            text=None,
            candidates=[],
            prompt_feedback=SimpleNamespace(block_reason="PROHIBITED_CONTENT"),
        )

        def while_writing(finish_reason, text=None):
            return SimpleNamespace(
                usage_metadata=usage,
                text=text,
                prompt_feedback=None,
                candidates=[SimpleNamespace(finish_reason=finish_reason, finish_message=None, safety_ratings=None)],
            )

        # SAFETY seul peut aboutir au prochain essai : message distinct.
        for name, reply, key in (
            ("avant", before_writing, "blocked_by_safety_filters"),
            ("pendant", while_writing("PROHIBITED_CONTENT"), "blocked_by_safety_filters"),
            ("pendant, SAFETY", while_writing("SAFETY"), "stopped_by_safety_filters"),
            (
                "pendant, SAFETY, texte partiel",
                while_writing("SAFETY", '{"chapter_summaries": [{"summary": "re'),
                "stopped_by_safety_filters",
            ),
        ):
            with self.subTest(name):
                _, message, _, _ = self.generate([BATCH_REPLY, reply])
                self.assertEqual(message, tr(f"gemini_errors.{key}"))
                self.assertEqual(self.saved_state().batches_done, 1)
