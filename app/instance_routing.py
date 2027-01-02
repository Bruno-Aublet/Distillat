"""Envoi d'une fiche à une fenêtre de Distillat déjà ouverte et libre."""
import os

from PyQt5.QtCore import QEventLoop, QTimer
from PyQt5.QtNetwork import QLocalSocket

from app import instance_lock

# Délai maximal d'attente d'une réponse "empty"/"busy" d'une instance
# existante interrogée lors du routage d'un fichier ouvert par double-clic
# (voir route_to_empty_instance()) : couvre le cas d'une instance
# injoignable (venant de planter, canal pas encore prêt) sans jamais bloquer
# indéfiniment le nouveau process candidat.
_PROBE_TIMEOUT_MS = 800


def _probe_instance_is_empty(pid: int, question: str) -> bool | None:
    """Interroge l'instance de ce PID via son canal QLocalServer (voir
    main_window._setup_new_instance_channel()) pour savoir si elle est un
    écran d'accueil libre. Retourne True/False sur réponse reçue à temps,
    None si injoignable ou si le délai _PROBE_TIMEOUT_MS est dépassé (instance
    plantée, lente à répondre, ou canal pas encore ouvert)."""
    socket = QLocalSocket()
    loop = QEventLoop()
    result: dict[str, bool | None] = {"value": None}

    def on_ready_read():
        reply = bytes(socket.readAll()).decode("utf-8", errors="replace").strip()
        result["value"] = reply == "empty"
        loop.quit()

    def on_error(_error):
        loop.quit()

    socket.readyRead.connect(on_ready_read)
    socket.errorOccurred.connect(on_error)
    socket.connected.connect(lambda: (socket.write(question.encode("ascii")), socket.flush()))
    socket.connectToServer(instance_lock.local_server_name_for_pid(pid))

    QTimer.singleShot(_PROBE_TIMEOUT_MS, loop.quit)
    loop.exec_()

    socket.disconnectFromServer()
    socket.deleteLater()
    return result["value"]


def route_series_to_free_instance(series_hash: str) -> bool:
    """Comme route_to_empty_instance(), pour une série à générer : la fenêtre
    doit aussi avoir un profil de clé API."""
    return _route("can_start_series?", f"start_series:{series_hash}")


def route_to_empty_instance(report_path: str) -> bool:
    """Cherche, parmi les instances Distillat actuellement vivantes, la
    première dont l'écran d'accueil est libre, et lui transmet le chemin de
    la fiche à ouvrir. Retourne True si une instance a effectivement pris en
    charge la fiche (le nouveau process candidat n'a alors plus qu'à quitter
    sans jamais afficher sa propre fenêtre), False sinon (aucune instance
    vivante, ou toutes occupées : à l'appelant de démarrer une nouvelle
    instance).

    Le verrou instance_lock.acquire_open_target_lock(pid) réserve un PID le
    temps de l'interroger et, le cas échéant, de lui transmettre le chemin :
    sans lui, deux fichiers .dstl ouverts en rafale pourraient tous les deux
    recevoir "empty" de la même instance et lui envoyer chacun un chemin
    différent, avec un résultat dépendant de l'ordre d'arrivée."""
    return _route("is_empty?", f"open_report:{report_path}")


def _route(question: str, order: str) -> bool:
    for pid in instance_lock.list_alive_instance_pids():
        if pid == os.getpid():
            continue  # appel depuis la bibliothèque : sa propre fenêtre est occupée
        if not instance_lock.acquire_open_target_lock(pid):
            continue
        try:
            if _probe_instance_is_empty(pid, question) is not True:
                continue
            socket = QLocalSocket()
            socket.connectToServer(instance_lock.local_server_name_for_pid(pid))
            if not socket.waitForConnected(_PROBE_TIMEOUT_MS):
                continue
            socket.write(order.encode("utf-8"))
            socket.flush()
            socket.disconnectFromServer()
            socket.deleteLater()
            return True
        finally:
            instance_lock.release_open_target_lock(pid)
    return False
