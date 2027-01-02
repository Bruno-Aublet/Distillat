"""Isolation et outils communs des tests.

À importer en premier dans chaque fichier de test, avant tout module de app/ :
les tests ne doivent JAMAIS toucher aux vrais réglages ni aux vraies clés API
de l'utilisateur (voir la règle 11 de CLAUDE.md)."""
import atexit
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
import webbrowser
import winreg
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

# Les processus lancés par test_instances.py partagent le dossier temporaire du
# processus principal, qui le leur transmet par cette variable.
SHARED_DIR_VARIABLE = "DISTILLAT_TESTS_DIR"
if SHARED_DIR_VARIABLE in os.environ:
    TEMP_DIR = Path(os.environ[SHARED_DIR_VARIABLE])
else:
    TEMP_DIR = Path(tempfile.mkdtemp(prefix="distillat_tests_"))
    atexit.register(shutil.rmtree, TEMP_DIR, ignore_errors=True)
# %APPDATA% : réglages. USERPROFILE : dossier des fiches.
for _variable in ("APPDATA", "LOCALAPPDATA", "USERPROFILE"):
    os.environ[_variable] = str(TEMP_DIR)
os.environ["QT_QPA_PLATFORM"] = "offscreen"  # aucune fenêtre affichée

import keyring  # noqa: E402

# Gestionnaire d'identification Windows remplacé par un simple dictionnaire.
FAKE_KEYRING: dict = {}
keyring.get_password = lambda service, name: FAKE_KEYRING.get((service, name))
keyring.set_password = lambda service, name, value: FAKE_KEYRING.__setitem__((service, name), value)
keyring.delete_password = lambda service, name: FAKE_KEYRING.pop((service, name), None)


def _no_network(*_args, **_kwargs):
    raise RuntimeError("Accès réseau interdit pendant les tests")


def _no_registry(*_args, **_kwargs):
    raise PermissionError("Écriture dans le Registre interdite pendant les tests")


socket.socket.connect = _no_network
winreg.CreateKey = winreg.CreateKeyEx = winreg.SetValueEx = winreg.DeleteKey = _no_registry
OPENED_URLS: list = []
webbrowser.open = OPENED_URLS.append

from app import config  # noqa: E402

if TEMP_DIR not in config.get_settings_dir().parents:
    raise SystemExit("Isolation des tests en échec : arrêt avant de toucher aux vrais réglages.")

from PyQt5.QtWidgets import QApplication, QMessageBox  # noqa: E402

from app import generation_resume, gemini_client, i18n, main_window, worker  # noqa: E402
from app.epub_parser import BookContent, Chapter  # noqa: E402
from app.quota_tracker import QuotaTracker  # noqa: E402

# Sinon les fichiers supprimés par les tests iraient dans la vraie Corbeille.
generation_resume.send2trash = os.unlink

APP = QApplication.instance() or QApplication([])

BOOK_TEXT = "abc"
BOOK_HASH = generation_resume.compute_book_hash(BOOK_TEXT)
# Réponses simulées de Gemini : un lot d'un chapitre, puis la fiche complète.
BATCH_REPLY = json.dumps({"chapter_summaries": [{"summary": "res"}]})
REPORT_REPLY = (
    '{"summary":"a","detailed_summary":"b","characters":[{"name":"n","description":"x"}],"analysis":"c"}'
)


def wait_until(condition, timeout=10.0):
    """Laisse tourner l'interface jusqu'à ce que `condition()` soit vraie.
    Retourne False si elle ne l'est toujours pas après `timeout` secondes."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        APP.processEvents()
        time.sleep(0.01)
    return True


def add_profile(profile_id, name=None, model=gemini_client.MODEL_NAME):
    """Enregistre un profil fictif et sa clé. Retourne le profil."""
    profile = {"id": profile_id, "name": name or f"Profil {profile_id}", "model": model}
    config.add_profile(profile)
    config.save_profile_api_key(profile_id, f"cle-{profile_id}")
    return profile


class FakeGemini:
    """Remplace le client Gemini. Le livre simulé a 3 chapitres, un par lot.
    `replies` : textes à renvoyer, exceptions à lever, ou fonctions."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = 0
        self.models = self

    def count_tokens(self, model, contents, config):
        return SimpleNamespace(total_tokens=150_000 if len(contents) == 1 else 450_000)

    def generate_content(self, model, contents, config):
        self.sent += 1
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply()
        if isinstance(reply, BaseException):
            raise reply
        if not isinstance(reply, str):
            return reply  # réponse complète fournie par le test
        return SimpleNamespace(
            usage_metadata=SimpleNamespace(prompt_token_count=1, candidates_token_count=1),
            text=reply,
            candidates=[SimpleNamespace(finish_reason="STOP", finish_message=None, safety_ratings=None)],
        )


class DistillatTestCase(unittest.TestCase):
    """Repart de réglages vides et de l'interface en français à chaque test."""

    def setUp(self):
        FAKE_KEYRING.clear()
        OPENED_URLS.clear()
        self.settings_dir = config.get_settings_dir()
        shutil.rmtree(self.settings_dir)
        self.settings_dir.mkdir()
        shutil.rmtree(config.get_library_path().parent, ignore_errors=True)
        self.settings_path = self.settings_dir / "settings.json"
        config.take_corrupt_settings_backup()
        self.work_dir = Path(tempfile.mkdtemp(dir=TEMP_DIR))
        i18n.set_language("fr")

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def record_messages(self):
        """Remplace les messages (avertissement, erreur, information) par une
        liste de couples (type, texte), pour qu'aucun ne bloque le test."""
        messages = []
        for kind in ("warning", "critical"):
            self.patch(
                QMessageBox, kind, lambda *args, kind=kind, **kwargs: messages.append((kind, str(args[2])))
            )
        self.patch(
            main_window, "show_information", lambda parent, title, text: messages.append(("information", text))
        )
        return messages

    def answer_question(self, button_text):
        """Répond aux questions en cliquant sur le bouton portant ce texte.
        Retourne la liste des questions posées."""
        questions = []

        def click(box):
            questions.append(box.text())
            (box.answer,) = [button for button in box.buttons() if button.text() == button_text]
            return 0

        self.patch(QMessageBox, "exec_", click)
        self.patch(QMessageBox, "clickedButton", lambda box: box.answer)
        return questions

    def open_main_window(self):
        self.patch(main_window, "check_for_updates_on_startup", lambda window: None)
        self.patch(main_window.winsound, "PlaySound", lambda *args: None)
        window = main_window.MainWindow()

        def close():
            window.worker = None
            window._report_dirty = False
            window.close()

        self.addCleanup(close)
        return window

    def generate(self, replies, resume_state=None, profile_id=None):
        """Lance une génération complète. Retourne (statut, résultat ou
        message d'erreur, client simulé, suivi de quota)."""
        if resume_state is None:
            generation_resume.clear_draft(self.settings_dir, BOOK_HASH)
        book = BookContent("T", "A", BOOK_TEXT, [Chapter(f"c{i}", "x") for i in range(3)])
        client = FakeGemini(replies)
        self.patch(worker, "parse_book", lambda path, language=None: book)
        self.patch(gemini_client, "configure", lambda key: None)
        self.patch(gemini_client, "_client", client)
        tracker = QuotaTracker(daily_state_path=self.work_dir / "quota.json")
        summarizer = worker.SummarizeWorker("livre.epub", "cle", tracker, profile_id, resume_state)
        outcome = []
        summarizer.failed.connect(lambda message, kind: outcome.append(("failed", message)))
        summarizer.finished_ok.connect(lambda report: outcome.append(("ok", report)))
        summarizer.run()
        self.assertEqual(len(outcome), 1)
        return (*outcome[0], client, tracker)

    def saved_state(self):
        return generation_resume.load_resume_state(self.settings_dir, BOOK_HASH)
