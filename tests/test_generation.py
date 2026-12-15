"""Génération de la fiche : lots, reprise, réponses inattendues de Gemini."""
import json
from types import SimpleNamespace

from tests.support import BATCH_REPLY, REPORT_REPLY, DistillatTestCase

import httpx
from google.genai import types as genai_types

from app import gemini_client
from app.epub_parser import Chapter
from app.generation_resume import ResumeState
from app.quota_tracker import QuotaTracker


class BatchGenerationTests(DistillatTestCase):
    def test_network_error_keeps_finished_batches(self):
        for error, counted_requests in ((httpx.ConnectError("x"), 1), (httpx.ReadTimeout("x"), 2)):
            with self.subTest(type(error).__name__):
                (self.work_dir / "quota.json").unlink(missing_ok=True)
                status, message, _, tracker = self.generate([BATCH_REPLY, error])
                self.assertEqual(status, "failed")
                self.assertIn("connexion", message)
                self.assertEqual(self.saved_state().batches_done, 1)
                self.assertEqual(tracker.snapshot().requests_today, counted_requests)

    def test_resume_sends_only_remaining_requests(self):
        self.generate([BATCH_REPLY, httpx.ConnectError("x")])
        status, _, client, _ = self.generate([BATCH_REPLY, BATCH_REPLY, REPORT_REPLY], self.saved_state())
        self.assertEqual((status, client.sent), ("ok", 3))
        self.assertIsNone(self.saved_state())

    def test_progress_is_saved_after_each_batch(self):
        seen = []

        def capture(reply):
            return lambda: (seen.append(self.saved_state().batches_done), reply)[1]

        self.generate([BATCH_REPLY, capture(BATCH_REPLY), capture(BATCH_REPLY), capture(RuntimeError("x"))])
        self.assertEqual(seen, [1, 2, 3])
        self.assertEqual(self.saved_state().batches_done, 3)
        status, _, client, _ = self.generate([REPORT_REPLY], self.saved_state())
        self.assertEqual((status, client.sent), ("ok", 1))

    def test_stale_resume_state_is_replaced_by_the_right_one(self):
        self.generate([BATCH_REPLY, httpx.ConnectError("x")])
        stale = ResumeState("livre.epub", "0" * 64, [], 2, 3)
        status, _, client, _ = self.generate([BATCH_REPLY, BATCH_REPLY, REPORT_REPLY], stale)
        self.assertEqual((status, client.sent), ("ok", 3))

    def test_omitted_chapter_is_reported_even_after_resume(self):
        self.generate([BATCH_REPLY, json.dumps({"chapter_summaries": []}), httpx.ConnectError("x")])
        self.assertEqual(self.saved_state().chapter_summaries[1], ("c1", None))
        _, report, _, _ = self.generate([BATCH_REPLY, REPORT_REPLY], self.saved_state())
        self.assertEqual(report.missing_chapters, ["c1"])

    def test_null_chapter_summaries_gives_a_clear_message(self):
        status, message, _, _ = self.generate([BATCH_REPLY, '{"chapter_summaries":null}'])
        self.assertEqual(status, "failed")
        self.assertIn("forme attendue", message)


class ChapterMatchingTests(DistillatTestCase):
    def match(self, *entries):
        batch = [Chapter(title, "x") for title in ("Un", "Deux", "Trois")]
        reply = json.dumps({"chapter_summaries": [{"title": t, "summary": s} for t, s in entries]})
        return gemini_client._parse_chapter_summaries_batch_json(reply, batch)[0]

    def test_omitted_chapter_does_not_shift_the_next_ones(self):
        self.assertEqual(self.match(("un", "A"), ("Trois ", "C")), [("Un", "A"), ("Deux", None), ("Trois", "C")])

    def test_unknown_titles_fall_back_to_position(self):
        self.assertEqual(self.match(("?", "A"), ("??", "B")), [("Un", "A"), ("Deux", "B"), ("Trois", None)])

    def test_empty_or_null_summary_is_not_an_omission(self):
        self.assertEqual(
            self.match(("a", "A"), ("b", ""), ("c", None)), [("Un", "A"), ("Deux", ""), ("Trois", "")]
        )

    def test_surplus_entries_are_kept(self):
        self.assertEqual(self.match(("a", "A"), ("b", "B"), ("c", "C"), ("d", "D"))[2], ("Trois", "C\n\nD"))

    def test_no_entry_at_all(self):
        self.assertEqual([summary for _, summary in self.match()], [None] * 3)


class ReplyParsingTests(DistillatTestCase):
    def test_null_fields_become_empty_and_are_reported(self):
        parsed = gemini_client._parse_full_report_json(
            '{"summary":null,"detailed_summary":null,"characters":null,"analysis":null}'
        )
        self.assertEqual((parsed[0], parsed[1], parsed[3]), ("", "", ""))
        self.assertEqual(len(parsed[5]), 4)

    def test_empty_reply_at_size_limit_is_not_called_blocked(self):
        reply = SimpleNamespace(
            usage_metadata=SimpleNamespace(prompt_token_count=1, candidates_token_count=0),
            text=None,
            candidates=[
                SimpleNamespace(
                    finish_reason=genai_types.FinishReason.MAX_TOKENS, finish_message=None, safety_ratings=None
                )
            ],
        )
        models = SimpleNamespace(generate_content=lambda **kwargs: reply)
        self.patch(gemini_client, "_client", SimpleNamespace(models=models))
        with self.assertRaises(gemini_client.GeminiError) as caught:
            gemini_client._call_gemini("p", QuotaTracker(daily_state_path=self.work_dir / "q.json"), True)
        self.assertIsNone(caught.exception.error_kind)
        self.assertIn("longueur", str(caught.exception))


class PromptTests(DistillatTestCase):
    def test_misplaced_brace_gives_a_clear_message(self):
        for template in ("a } {full_text}", "{} {full_text}", "{full_text.x}"):
            with self.subTest(template), self.assertRaisesRegex(gemini_client.GeminiError, "accolade"):
                gemini_client._format_prompt_template(template, "P", full_text="x")

    def test_default_prompts_are_valid(self):
        values = dict.fromkeys(("book_title", "author", "full_text", "chapters_text", "chapter_summaries"), "")
        for templates in (gemini_client.DEFAULT_PROMPT_TEMPLATES_FR, gemini_client.DEFAULT_PROMPT_TEMPLATES_EN):
            for name, template in templates.items():
                with self.subTest(name):
                    gemini_client._format_prompt_template(template, name, **values)
