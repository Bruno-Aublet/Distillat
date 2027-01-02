"""Plusieurs instances de Distillat en parallèle : de vrais processus, avec
chacun sa fenêtre (invisible), partageant les mêmes réglages temporaires."""
import json
import os
import queue
import subprocess
import sys
import threading
from unittest import mock

from tests.support import (
    BOOK_HASH,
    PROJECT_DIR,
    SHARED_DIR_VARIABLE,
    TEMP_DIR,
    DistillatTestCase,
    add_profile,
    wait_until,
)

import psutil

from app import config, generation_resume, instance_lock, instance_routing, main_window
from app.book_report import BookReport
from app.library import Library

_TIMEOUT = 30


class Instance:
    """Processus Distillat piloté à distance (voir instance_process.py)."""

    def __init__(self):
        self.process = subprocess.Popen(
            [sys.executable, "-m", "tests.instance_process"],
            cwd=PROJECT_DIR,
            env={**os.environ, SHARED_DIR_VARIABLE: str(TEMP_DIR), "PYTHONIOENCODING": "utf-8"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.replies = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            self.replies.put(json.loads(line))

    def wait_ready(self):
        # PID annoncé par l'instance : celui de self.process est, dans un
        # environnement virtuel, celui du lanceur python.exe.
        self.pid = self.receive()
        return self

    def send(self, expression):
        self.process.stdin.write(expression + "\n")
        self.process.stdin.flush()

    def receive(self):
        reply = self.replies.get(timeout=_TIMEOUT)
        if isinstance(reply, dict) and "error" in reply:
            raise AssertionError(reply["error"])
        return reply

    def ask(self, expression):
        self.send(expression)
        return self.receive()

    def kill(self):
        """Arrêt brutal, comme un plantage."""
        if self.process.stdout.closed:
            return
        try:
            process = psutil.Process(self.pid)
            process.kill()
            process.wait(_TIMEOUT)
        except psutil.NoSuchProcess:
            pass
        self.process.wait(_TIMEOUT)
        self.reader.join(_TIMEOUT)
        self.process.stdout.close()
        self.process.stdin.close()


class MultiInstanceTests(DistillatTestCase):
    def start(self, count):
        instances = [Instance() for _ in range(count)]
        for instance in instances:
            instance.wait_ready()
            self.addCleanup(instance.kill)
        return instances

    def active_profile(self, instance):
        return instance.ask("window.active_profile and window.active_profile['id']")

    def test_each_instance_gets_its_own_profile(self):
        add_profile("p1")
        add_profile("p2")
        instances = self.start(3)
        profiles = [self.active_profile(instance) for instance in instances]
        self.assertCountEqual(profiles, ["p1", "p2", None])
        self.assertEqual(instance_lock.count_alive_instances(), 3)

    def test_profile_is_free_again_after_closing_or_crashing(self):
        add_profile("p1")
        for stop in ("fermeture", "plantage"):
            with self.subTest(stop):
                (instance,) = self.start(1)
                self.assertEqual(self.active_profile(instance), "p1")
                self.assertTrue(instance_lock.is_profile_locked_elsewhere("p1"))
                if stop == "fermeture":
                    self.assertTrue(instance.ask("window.close()"))
                else:
                    instance.kill()
                self.assertFalse(instance_lock.is_profile_locked_elsewhere("p1"))
                self.assertEqual(instance_lock.count_alive_instances(), 0)
                instance.kill()

    def test_only_one_instance_wins_each_lock(self):
        instances = self.start(3)
        crashed = json.dumps({"pid": 999_999, "hostname": main_window.platform.node(), "created": 1.0})
        for number in range(200):
            if number % 2:  # une fois sur deux, verrou laissé par un plantage
                instance_lock._book_lock_path(f"livre{number}").write_text(crashed, encoding="utf-8")
            for instance in instances:
                instance.send(f"instance_lock.acquire_book_lock('livre{number}')")
            self.assertEqual([i.receive() for i in instances].count(True), 1)

    def test_lock_is_released_even_while_another_instance_reads_it(self):
        self.assertTrue(instance_lock.acquire_book_lock("livre"))
        reader = open(instance_lock._book_lock_path("livre"), encoding="utf-8")
        threading.Timer(0.2, reader.close).start()
        instance_lock.release_book_lock("livre")
        self.assertFalse(instance_lock._book_lock_path("livre").exists())

    def test_simultaneous_settings_changes_are_all_kept(self):
        instances = self.start(3)
        for number in range(15):
            for index, instance in enumerate(instances):
                instance.send(f"config.add_profile({{'id': '{index}-{number}', 'name': 'x'}})")
        for instance in instances:
            for _ in range(15):
                instance.receive()
        self.assertEqual(len(config.list_profiles()), 45)

    def test_same_book_is_refused_while_generated_elsewhere(self):
        (instance,) = self.start(1)
        self.assertTrue(instance.ask(f"instance_lock.acquire_book_lock('{BOOK_HASH}')"))
        status, _, client, _ = self.generate([])
        self.assertEqual((status, client.sent), ("failed", 0))
        self.assertTrue(instance_lock.is_book_locked_elsewhere(BOOK_HASH))

    def test_report_opens_in_an_empty_instance_only(self):
        path = self.work_dir / "fiche é.dstl"
        BookReport("Titre reçu", "A", "r", "d", [], "a").save(path)
        (instance,) = self.start(1)
        self.assertTrue(instance_routing.route_to_empty_instance(str(path)))
        title = "window.last_result and window.last_result.book_title"
        self.assertTrue(wait_until(lambda: instance.ask(title) == "Titre reçu"))
        # L'instance affiche maintenant une fiche : elle n'est plus libre.
        self.assertFalse(instance_routing.route_to_empty_instance(str(path)))

    def test_library_changes_are_seen_in_the_other_window(self):
        first, second = self.start(2)
        Library().set_first_opening_done()
        for instance in (first, second):
            instance.ask("window._on_library_clicked()")
        first.ask("window.library_window._change(window.library.create_group, 'Nouveau')")
        names = "[group.name for group in window.library_window._groups]"
        self.assertTrue(wait_until(lambda: second.ask(names) == ["Nouveau"]))

    def test_library_report_goes_to_a_free_window_during_a_generation(self):
        path = self.work_dir / "fiche.dstl"
        BookReport("Titre reçu", "A", "r", "d", [], "a").save(path)
        first, second = self.start(2)
        first.ask("window.drop_zone.set_busy(True)")
        first.ask(f"window._on_open_library_report({str(path)!r})")
        title = "window.last_result and window.last_result.book_title"
        self.assertTrue(wait_until(lambda: second.ask(title) == "Titre reçu"))
        self.assertIsNone(first.ask(title))

    def test_crashed_instance_does_not_receive_the_report(self):
        (instance,) = self.start(1)
        instance.kill()
        self.assertFalse(instance_routing.route_to_empty_instance("x.dstl"))

    def test_pending_resume_selected_in_one_window_is_locked_in_the_other(self):
        state = generation_resume.ResumeState("livre.epub", BOOK_HASH, [("a", "b")], 1, 3)
        generation_resume.save_resume_state(self.settings_dir, state)
        first, second = self.start(2)
        enabled = "window.pending_resumes_button.isEnabled()"
        self.assertTrue(second.ask(enabled))
        # Délai inférieur aux 15 s du minuteur de secours : c'est bien la
        # notification entre fenêtres qui est testée.
        first.ask("window._on_file_selected('livre.epub')")
        self.assertTrue(wait_until(lambda: not second.ask(enabled), timeout=5))
        first.ask("window._on_remove_file_clicked()")
        self.assertTrue(wait_until(lambda: second.ask(enabled), timeout=5))

    def test_new_window_button_is_blocked_everywhere_during_a_launch(self):
        first, second = self.start(2)
        enabled = "window.new_instance_button.isEnabled()"
        self.assertTrue(wait_until(lambda: first.ask(enabled) and second.ask(enabled)))
        first.ask("window._broadcast_new_instance_starting()")
        self.assertTrue(wait_until(lambda: not second.ask(enabled)))
        self.assertFalse(first.ask(enabled))
        self.start(1)  # la nouvelle fenêtre annonce qu'elle est prête
        self.assertTrue(wait_until(lambda: first.ask(enabled) and second.ask(enabled)))


class NewWindowButtonTests(DistillatTestCase):
    def test_limit_and_launch_failure(self):
        messages = self.record_messages()
        window = self.open_main_window()
        with mock.patch.object(main_window.subprocess, "Popen", side_effect=OSError("x")) as launch:
            window._on_new_instance_clicked()
            self.assertEqual([kind for kind, _ in messages], ["critical"])
            self.assertTrue(window.new_instance_button.isEnabled())
            self.patch(instance_lock, "count_alive_instances", lambda: instance_lock.MAX_INSTANCES)
            window._on_new_instance_clicked()
            self.assertEqual([kind for kind, _ in messages], ["critical", "warning"])
            self.assertEqual(launch.call_count, 1)

    def test_lock_left_by_a_recycled_pid_is_ignored(self):
        # Même PID qu'un processus vivant, mais créé à une autre date.
        content = {"pid": os.getppid(), "hostname": main_window.platform.node(), "created": 1.0}
        instance_lock._lock_path("p1").write_text(json.dumps(content), encoding="utf-8")
        self.assertFalse(instance_lock.is_profile_locked_elsewhere("p1"))
        self.assertTrue(instance_lock.acquire_profile_lock("p1"))
