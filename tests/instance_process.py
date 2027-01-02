"""Instance réelle de Distillat (fenêtre invisible) pilotée par
test_instances.py : chaque ligne reçue est une expression Python, évaluée dans
le thread de l'interface ; la réponse est une ligne JSON. Lancée avec
`python -m tests.instance_process`, jamais directement par pytest."""
import json
import os
import sys
import threading

from tests import support

from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QMessageBox

from app import config, generation_resume, instance_lock, main_window

MESSAGES: list = []


class _Commands(QObject):
    received = pyqtSignal(str)


def _reply(value) -> None:
    sys.__stdout__.write(json.dumps(value) + "\n")
    sys.__stdout__.flush()


def main() -> None:
    for kind in ("warning", "critical"):
        setattr(QMessageBox, kind, lambda *args, **kwargs: MESSAGES.append(str(args[2])))
    main_window.show_information = lambda parent, title, text: MESSAGES.append(text)
    main_window.check_for_updates_on_startup = lambda window: None
    # Le faux gestionnaire de clés n'est pas partagé entre les processus.
    for profile in config.list_profiles():
        config.save_profile_api_key(profile["id"], f"cle-{profile['id']}")
    support.i18n.set_language("fr")
    window = main_window.MainWindow()
    names = {
        "window": window,
        "config": config,
        "instance_lock": instance_lock,
        "generation_resume": generation_resume,
        "messages": MESSAGES,
    }

    def execute(expression: str) -> None:
        try:
            result = eval(expression, names)  # noqa: S307 - expressions écrites dans test_instances.py
            json.dumps(result)
        except TypeError:
            result = None
        except Exception as exc:  # noqa: BLE001
            result = {"error": repr(exc)}
        _reply(result)

    commands = _Commands()
    commands.received.connect(execute)

    def read_commands() -> None:
        for line in sys.stdin:
            commands.received.emit(line.strip())
        os._exit(0)  # le processus de test a disparu

    threading.Thread(target=read_commands, daemon=True).start()
    _reply(os.getpid())
    support.APP.setQuitOnLastWindowClosed(False)
    support.APP.exec_()


if __name__ == "__main__":
    main()
