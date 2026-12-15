"""Règles du projet (CLAUDE.md) vérifiées sur les fichiers eux-mêmes."""
import json
import re
import string

from tests.support import PROJECT_DIR, DistillatTestCase

from app.__version__ import VERSION


def _read(name):
    return (PROJECT_DIR / name).read_text(encoding="utf-8")


class ProjectRulesTests(DistillatTestCase):
    def test_same_version_everywhere(self):
        windows = f"({VERSION.replace('.', ', ')}, 0)"
        for name, pattern, expected in (
            ("version_info.txt", r"(?:filevers|prodvers)=(\(.*?\))", [windows] * 2),
            ("version_info.txt", r"(?:File|Product)Version'\s*,\s*u?'(.*?)'", [f"{VERSION}.0"] * 2),
            ("README.md", r"\*\*Version (.*?)\*\*", [VERSION] * 2),
            ("index.html", r"version: 'v(\S+) ", [VERSION] * 2),
        ):
            with self.subTest(name, pattern=pattern):
                self.assertEqual(re.findall(pattern, _read(name)), expected)
        self.assertEqual(re.search(r"^## \[(.*?)\]", _read("CHANGELOG.md"), re.M).group(1), VERSION)

    def test_no_long_dash(self):
        paths = []
        for pattern in (
            "*.md", "*.py", "*.spec", "index.html", "version_info.txt", "requirements*.txt", "app/*.py", "tests/*.py",
            "locales/*.json", ".claude/skills/*/*.md", "shell_thumbnail/*.*",
        ):
            found = list(PROJECT_DIR.glob(pattern))
            self.assertTrue(found, pattern)
            paths += found
        for path in paths:
            with self.subTest(path.name):
                text = path.read_text(encoding="utf-8")
                # Bibliothèque tierce recopiée à la fin de la page web.
                text = text.split("// GENERATED from dc-runtime")[0]
                # Textes qui parlent de ces tirets, entre parenthèses ou guillemets.
                text = re.sub("[(\"'][–—][)\"']", "", text)
                lines = [line.strip()[:80] for line in text.splitlines() if re.search("[–—]", line)]
                self.assertEqual(lines, [])

    def test_changelog_items_are_on_one_line(self):
        allowed = re.compile(r"# Changelog|## \[\d+\.\d+\.\d+\] - \d{4}-\d\d-\d\d.*|\s*- .+|")
        wrong = [line[:80] for line in _read("CHANGELOG.md").splitlines() if not allowed.fullmatch(line)]
        self.assertEqual(wrong, [])

    def test_no_standard_qt_button(self):
        pattern = r"QDialogButtonBox\.(?!\w+Role\b)\w+"
        for path in (PROJECT_DIR / "app").glob("*.py"):
            with self.subTest(path.name):
                self.assertEqual(re.findall(pattern, path.read_text(encoding="utf-8")), [])

    def test_every_test_file_is_isolated_first(self):
        """Règle 11 : tests/support.py avant tout module de l'application."""
        for path in (PROJECT_DIR / "tests").glob("test_*.py"):
            with self.subTest(path.name):
                source = path.read_text(encoding="utf-8")
                imports = re.findall(r"^(?:from|import) (tests\.support|app|main)\b", source, re.M)
                self.assertEqual(imports[0], "tests.support")
