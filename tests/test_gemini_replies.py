"""Réponses mal formées de Gemini : ce qui est réparé, ce qui est refusé."""
import json

from tests.support import DistillatTestCase

from app import config, gemini_client
from app.gemini_client import GeminiError
from app.i18n import tr

REPORT = {
    "summary": "Résumé",
    "detailed_summary": "## Partie 1\nDétail",
    "characters": [{"name": "Nom", "description": "Description"}],
    "analysis": "Une analyse qui se termine par une profanation",
}


class ReplyRepairTests(DistillatTestCase):
    def parse(self, text, finish_reason="STOP"):
        return gemini_client._parse_json_object(text, "test", finish_reason)[:2]

    def logs(self):
        return list(config.get_debug_logs_dir().glob("gemini_unparsable_*.txt"))

    def assert_refused(self, text, key, finish_reason="STOP"):
        with self.assertRaises(GeminiError) as caught:
            self.parse(text, finish_reason)
        self.assertIn(tr(key, error="").split("\n")[0][:40], str(caught.exception))

    def test_valid_reply(self):
        text = json.dumps(REPORT)
        for reply in (text, f"```json\n{text}\n```", f"```\n{text}\n```", f"\n  {text}\n"):
            with self.subTest(reply[:10]):
                self.assertEqual(self.parse(reply), (REPORT, ""))
        self.assertEqual(self.logs(), [])

    def test_extra_text_is_returned_not_lost(self):
        self.assertEqual(self.parse(json.dumps(REPORT) + '\n{"autre": 1}'), (REPORT, '{"autre": 1}'))

    def test_raw_line_breaks_inside_a_text(self):
        reply = json.dumps(REPORT, indent=2, ensure_ascii=False).replace("1\\nDétail", "1\nDé\ttail")
        report, _ = self.parse(reply)
        self.assertEqual(report["detailed_summary"], "## Partie 1\nDé\ttail")
        self.assertEqual(report["analysis"], REPORT["analysis"])

    def test_missing_bracket_and_repeated_ending(self):
        reply = json.dumps(REPORT, indent=2, ensure_ascii=False).removesuffix("\n}")
        for ending in ('\nanation"\n}', '\nanation"\n', '\npar une profanation"\n}\n}'):
            with self.subTest(ending):
                self.assertEqual(self.parse(reply + ending)[0], REPORT)

    def test_repeated_line_before_the_closing_brackets(self):
        data = {"chapter_summaries": [{"title": "Un", "summary": "Elle rentre enfin chez elle"}]}
        lines = json.dumps(data, indent=1).split("\n")
        lines.insert(5, 'chez elle"')
        self.assertEqual(self.parse("\n".join(lines))[0], data)

    def test_new_content_is_never_removed_silently(self):
        reply = json.dumps(REPORT, indent=2, ensure_ascii=False).removesuffix("\n}")
        self.assert_refused(
            reply + "\nUn paragraphe entièrement nouveau, absent du texte précédent",
            "gemini_errors.unreadable_response",
        )

    def test_cut_reply(self):
        reply = json.dumps(REPORT)[:80]
        self.assert_refused(reply, "gemini_errors.truncated_response", "MAX_TOKENS")
        self.assert_refused(reply, "gemini_errors.unreadable_response", "STOP")

    def test_unreadable_replies_are_kept_for_diagnosis(self):
        with self.assertRaises(GeminiError):
            self.parse("réponse illisible")
        (log,) = self.logs()
        self.assertIn("réponse illisible", log.read_text(encoding="utf-8"))


class ReportParsingTests(DistillatTestCase):
    def parse(self, reply):
        return gemini_client._parse_full_report_json(reply)

    def test_object_closed_too_early(self):
        start = json.dumps({**REPORT, "characters": [], "analysis": ""})
        rest = json.dumps({key: REPORT[key] for key in ("characters", "analysis")})
        with self.assertRaises(GeminiError) as caught:
            self.parse(start + "," + rest[1:])
        self.assertEqual(str(caught.exception), tr("gemini_errors.incomplete_first_json_object"))

    def test_reply_that_is_not_an_object(self):
        with self.assertRaises(GeminiError) as caught:
            self.parse("[1, 2]")
        self.assertEqual(str(caught.exception), tr("gemini_errors.unexpected_response_shape"))

    def test_long_dashes_are_replaced(self):
        characters = [{"name": "X\u2013Y", "description": "d"}]
        parsed = self.parse(json.dumps({**REPORT, "summary": "a \u2014 b", "characters": characters}))
        self.assertEqual((parsed[0], parsed[2][0].name), ("a - b", "X-Y"))

    def test_unusable_characters_are_ignored(self):
        characters = [None, "x", REPORT["characters"][0]]
        parsed = self.parse(json.dumps({**REPORT, "characters": characters}))
        self.assertEqual([character.name for character in parsed[2]], ["Nom"])
        self.assertEqual(parsed[5], [])
