"""Génération de la fiche : lots, reprise, réponses inattendues de Gemini."""
import json
from dataclasses import replace
from types import SimpleNamespace

from tests.support import BATCH_REPLY, BOOK_TEXT, REPORT_REPLY, DistillatTestCase, FakeGemini

import httpx
from google.genai import types as genai_types

from app import gemini_client, generation_resume, i18n, worker
from app.book_report import BookReport
from app.epub_parser import BookContent, Chapter
from app.generation_resume import ResumeState
from app.quota_tracker import QuotaTracker


class BatchGenerationTests(DistillatTestCase):
    def test_interrupted_book_remembers_its_prompt(self):
        status, *_ = self.generate([BATCH_REPLY, httpx.ConnectError("x")], profile_id="p1")
        self.assertEqual((status, self.saved_state().batch_prompt), ("failed", "p1:default"))

    def count_requests(self, tokens):
        """Textes comptés par Gemini ; `tokens` pour le livre entier."""
        counted = []

        def count(client, model, contents, config):
            counted.append(contents)
            return SimpleNamespace(total_tokens=tokens if contents == BOOK_TEXT else 150_000)

        self.patch(FakeGemini, "count_tokens", count)
        return counted

    def test_first_request_failure_keeps_the_book_and_its_split(self):
        batches = [BATCH_REPLY] * 3
        for tokens, total, count, replies in ((1000, 1, 1, []), (450_000, 4, 4, batches)):
            with self.subTest(tokens):
                counted = self.count_requests(tokens)
                self.generate([httpx.ConnectError("x")])
                state = self.saved_state()
                self.assertEqual((state.batches_done, state.requests_total), (0, total))
                self.assertEqual((state.book_path, state.book_title), ("livre.epub", "T"))
                self.assertEqual(len(counted), count)
                counted.clear()
                status, _, client, _ = self.generate([*replies, REPORT_REPLY], state)
                self.assertEqual((status, client.sent), ("ok", total))
                # Seul le texte de la dernière requête est nouveau.
                self.assertEqual(len(counted), 1 if replies else 0)

    def test_moved_book_keeps_its_finished_batches(self):
        self.generate([BATCH_REPLY, httpx.ConnectError("x")])
        client = FakeGemini([httpx.ConnectError("x")])
        self.patch(gemini_client, "_client", client)
        tracker = QuotaTracker(daily_state_path=self.work_dir / "quota.json")
        worker.SummarizeWorker("ailleurs.epub", "cle", tracker).run()
        state = self.saved_state()
        self.assertEqual((client.sent, state.batches_done, state.book_path), (1, 1, "ailleurs.epub"))

    def test_book_is_kept_even_if_counting_fails(self):
        def count(*args, **kwargs):
            raise httpx.ConnectError("x")

        self.patch(FakeGemini, "count_tokens", count)
        status, _, client, _ = self.generate([])
        self.assertEqual((status, client.sent, self.saved_state().batches_done), ("failed", 0, 0))

    def test_another_model_or_language_can_be_chosen_before_the_first_reply(self):
        self.addCleanup(i18n.set_language, "fr")
        counted = self.count_requests(1000)
        for changes in ({"model": "autre"}, {"language": "en"}):
            with self.subTest(changes):
                self.generate([httpx.ConnectError("x")])
                counted.clear()
                self.generate([httpx.ConnectError("x")], replace(self.saved_state(), **changes))
                state = self.saved_state()
                self.assertEqual((state.model, state.language), (gemini_client.MODEL_NAME, "fr"))
                self.assertEqual(len(counted), 1)

    def test_unsaved_report_survives_a_first_request_failure(self):
        self.generate([BATCH_REPLY, BATCH_REPLY, BATCH_REPLY, REPORT_REPLY])
        draft = self.saved_state()
        self.generate([httpx.ConnectError("x")], ResumeState("livre.epub", "0" * 64, [], 1, 3))
        self.assertEqual(self.saved_state(), draft)

    def test_network_error_keeps_finished_batches(self):
        for error, counted_requests in ((httpx.ConnectError("x"), 1), (httpx.ReadTimeout("x"), 2)):
            with self.subTest(type(error).__name__):
                (self.work_dir / "quota.json").unlink(missing_ok=True)
                status, message, _, tracker = self.generate([BATCH_REPLY, error])
                self.assertEqual(status, "failed")
                self.assertIn("connexion", message)
                self.assertEqual(self.saved_state().batches_done, 1)
                self.assertEqual((self.saved_state().book_title, self.saved_state().author), ("T", "A"))
                self.assertEqual(tracker.snapshot().requests_today, counted_requests)

    def test_resume_sends_only_remaining_requests(self):
        self.generate([BATCH_REPLY, httpx.ConnectError("x")])
        status, _, client, _ = self.generate([BATCH_REPLY, BATCH_REPLY, REPORT_REPLY], self.saved_state())
        self.assertEqual((status, client.sent), ("ok", 3))
        # Remplacé par le brouillon de la fiche, jusqu'à sa sauvegarde.
        self.assertEqual(BookReport.from_json(self.saved_state().report_json).analysis_text, "c")
        self.assertEqual(self.saved_state().chapter_summaries, [])

    def test_progress_counts_the_finished_requests(self):
        original = gemini_client.generate_book_report
        steps = []

        def spy(*args, on_progress, **kwargs):
            def record(done, total, message):
                steps.append((done, total))
                on_progress(done, total, message)

            return original(*args, on_progress=record, **kwargs)

        self.patch(gemini_client, "generate_book_report", spy)
        self.generate([BATCH_REPLY, ConnectionError("x")])
        self.assertEqual(steps, [(0, 0), (0, 4), (0, 4), (1, 4), (1, 4)])
        steps.clear()
        status, *_ = self.generate([BATCH_REPLY, BATCH_REPLY, REPORT_REPLY], self.saved_state())
        self.assertEqual(status, "ok")
        self.assertEqual(steps, [(1, 4), (1, 4), (2, 4), (2, 4), (3, 4), (3, 4), (4, 4)])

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

    def test_resume_keeps_the_language_it_started_with(self):
        """Les titres de repli, traduits, font partie du texte du livre."""
        self.addCleanup(i18n.set_language, "fr")
        sent = []
        book_languages = []

        def parse(path, language=None):
            book_languages.append(language)
            titles = [i18n.tr_in(language, "epub_parser.fallback_chapter_title", index=i) for i in range(3)]
            return BookContent("T", "A", "\n".join(titles), [Chapter(title, "x") for title in titles])

        def start(replies, state=None):
            client = FakeGemini(replies)
            send = client.generate_content
            client.generate_content = lambda model, contents, config: (sent.append(contents), send(model, contents, config))[1]
            self.patch(gemini_client, "_client", client)
            tracker = QuotaTracker(daily_state_path=self.work_dir / "quota.json")
            worker.SummarizeWorker("livre.epub", "cle", tracker, None, state).run()
            return generation_resume.load_all_resume_states(self.settings_dir)

        self.patch(worker, "parse_book", parse)
        self.patch(gemini_client, "configure", lambda key: None)
        (state,) = start([BATCH_REPLY, httpx.ConnectError("x")])
        self.assertEqual(state.language, "fr")
        i18n.set_language("en")
        sent.clear()
        (draft,) = start([BATCH_REPLY, BATCH_REPLY, REPORT_REPLY], state)
        self.assertTrue(draft.report_json)
        self.assertEqual(len(sent), 3)
        self.assertTrue(all("EN FRANÇAIS" in prompt for prompt in sent))
        # Livre modifié depuis : l'état ne sert plus, sa langue non plus.
        state.book_hash = "0" * 64
        book_languages.clear()
        generation_resume.clear_draft(self.settings_dir, draft.book_hash)
        (state,) = start([BATCH_REPLY, httpx.ConnectError("x")], state)
        self.assertEqual((book_languages, state.language), (["fr", "en"], "en"))

    def test_omitted_chapter_is_reported_even_after_resume(self):
        self.generate([BATCH_REPLY, json.dumps({"chapter_summaries": []}), httpx.ConnectError("x")])
        self.assertEqual(self.saved_state().chapter_summaries[1], ("c1", None))
        _, report, _, _ = self.generate([BATCH_REPLY, REPORT_REPLY], self.saved_state())
        self.assertEqual(report.missing_chapters, ["c1"])

    def test_null_chapter_summaries_gives_a_clear_message(self):
        status, message, _, _ = self.generate([BATCH_REPLY, '{"chapter_summaries":null}'])
        self.assertEqual(status, "failed")
        self.assertIn("forme attendue", message)


class OversizedChapterTests(DistillatTestCase):
    def split(self, *texts):
        """Un caractère = un token, limite de 200 000 tokens par requête."""
        self.patch(gemini_client, "count_tokens", lambda text, *args, **kwargs: len(text))
        return gemini_client._split_chapters_into_batches(
            [Chapter(f"c{index}", text) for index, text in enumerate(texts)]
        )

    def test_oversized_chapter_is_split_without_losing_text(self):
        for name, text in (
            ("paragraphes", "mot mot mot.\n" * 35_000),
            ("sans paragraphe", "mot " * 110_000),
            ("sans espace", "x" * 450_000),
        ):
            with self.subTest(name):
                batches = self.split(text)
                self.assertGreater(len(batches), 1)
                self.assertTrue(all(tokens <= 200_000 for _, tokens in batches))
                parts = [chapter for batch, _ in batches for chapter in batch]
                self.assertEqual("".join(part.text for part in parts), text)
                self.assertEqual(parts[0].title, f"c0 (partie 1/{len(parts)})")
                if name == "paragraphes":
                    self.assertTrue(all(part.text.endswith("\n") for part in parts))

    def test_dense_passage_is_split_again(self):
        """Un passage bien plus riche en tokens que le reste du chapitre."""
        def count(text, *args, **kwargs):
            return len(text) + 9 * text.count("#")

        self.patch(gemini_client, "count_tokens", count)
        text = "#" * 40_000 + "x" * 160_000
        batches = gemini_client._split_chapters_into_batches([Chapter("c", text)])
        self.assertTrue(all(tokens <= 200_000 for _, tokens in batches))
        self.assertEqual("".join(chapter.text for batch, _ in batches for chapter in batch), text)

    def test_batches_before_an_oversized_chapter_do_not_change(self):
        """Une reprise enregistrée avant ce découpage reste valable."""
        batches = self.split("a" * 1000, "b" * 300_000, "c" * 1000)
        self.assertEqual([chapter.title for chapter in batches[0][0]], ["c0"])
        self.assertEqual(batches[-1][0][-1].title, "c2")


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
        names = ("book_title", "author", "full_text", "chapters_text", "chapter_summaries")
        series_names = ("series_name", "reports_text", "part", "part_count", "previous_notes", "parts_text")
        values = dict.fromkeys(names + series_names, "")
        for templates in (gemini_client.DEFAULT_PROMPT_TEMPLATES_FR, gemini_client.DEFAULT_PROMPT_TEMPLATES_EN):
            for name, template in templates.items():
                with self.subTest(name):
                    gemini_client._format_prompt_template(template, name, **values)
