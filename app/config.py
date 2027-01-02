"""Gestion de la clé API Gemini (stockée chiffrée via le Gestionnaire
d'identification Windows, par le module keyring - jamais en clair sur disque),
et des emplacements de stockage persistants (indépendants du dossier de
l'application, pour ne pas perdre ces données si l'utilisateur
supprime/remplace le dossier de l'exe)."""
import ctypes
import filecmp
import json
import msvcrt
import os
import shutil
import sys
import time
import uuid
import winreg
from contextlib import contextmanager
from pathlib import Path

import keyring
from keyring.errors import KeyringError

APP_FOLDER_NAME = "Distillat"
KEYRING_SERVICE_NAME = "Distillat"
_SETTINGS_FILENAME = "settings.json"
# Petit fichier dédié au verrou inter-processus de settings.json (voir
# _settings_lock()) : jamais lu, seul son octet 0 est verrouillé via
# msvcrt.locking pour sérialiser les cycles lecture-fusion-écriture entre
# plusieurs instances de Distillat lancées en parallèle (app.instance_lock).
_SETTINGS_LOCK_FILENAME = ".settings.lock"


def get_app_dir() -> Path:
    """Répertoire de l'exécutable (ou du script en développement)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def get_resource_dir() -> Path:
    """Répertoire des ressources embarquées à la compilation (ex: LICENSE).
    En mode gelé, PyInstaller les place dans sys._MEIPASS (souvent un
    sous-dossier _internal/), distinct du dossier de l'exécutable."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", get_app_dir()))
    return Path(__file__).resolve().parent.parent


def get_app_icon_path() -> Path:
    """Chemin de l'icône de l'application (bandeau de toutes les fenêtres)."""
    return get_resource_dir() / "icons" / "open-book_4681875.png"


def get_mosaicview_logo_path() -> Path:
    """Chemin du logo MosaicView (fenêtre "Publicité éhontée")."""
    return get_resource_dir() / "icons" / "MosaicView.png"


def get_mosaicview_exe_icon_path() -> Path:
    """Chemin de l'icône d'exécutable MosaicView (fenêtre "Publicité éhontée")."""
    return get_resource_dir() / "icons" / "MosaicView_exe.png"


def get_undo_icon_path() -> Path:
    return get_resource_dir() / "icons" / "BTN_Batch_Undo.png"


def get_redo_icon_path() -> Path:
    return get_resource_dir() / "icons" / "BTN_Batch_Redo.png"


def get_success_sound_path() -> Path:
    """Chemin du son joué lorsqu'une fiche est générée avec succès."""
    return get_resource_dir() / "assets" / "success.wav"


def get_settings_dir() -> Path:
    """Dossier pour les données techniques (compteur de quota, prompts et
    limites personnalisés, derniers dossiers utilisés) : %APPDATA%\\Distillat,
    en mode gelé comme en développement. Indépendant du dossier de l'exe (ou
    du projet) pour survivre à une réinstallation."""
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else get_app_dir()
    settings_dir = base / APP_FOLDER_NAME
    settings_dir.mkdir(parents=True, exist_ok=True)
    return settings_dir


def get_reports_dir() -> Path:
    """Dossier où sauvegarder/charger les fiches (.distillat.json) et les
    exports PDF : Documents\\Distillat\\Fiches, en mode développement comme
    en mode compilé. Indépendant du dossier de l'exe pour survivre à une
    réinstallation."""
    reports_dir = Path.home() / "Documents" / APP_FOLDER_NAME / "Fiches"
    reports_dir.mkdir(parents=True, exist_ok=True)
    return reports_dir


def get_library_path() -> Path:
    """Fichier de la bibliothèque : Documents\\Distillat\\Bibliotheque, à côté
    des fiches pour être sauvegardé avec elles. Ne crée rien : le fichier n'existe
    qu'à partir du premier livre ou de la première ouverture (app/library.py)."""
    return Path.home() / "Documents" / APP_FOLDER_NAME / "Bibliotheque" / "Bibliotheque.dstb"


def copy_sample_reports() -> None:
    """Copie dans le dossier normal des fiches (get_reports_dir()) les fiches
    d'exemple fournies avec l'application (dossier Fiches/ du projet en
    développement, embarqué sous get_resource_dir()/Fiches en mode compilé,
    voir distillat.spec). Ne copie que les fichiers .dstl (jamais
    Couverture.png, image de travail non destinée à être distribuée) et
    n'écrase jamais un fichier déjà présent à la destination, pour ne
    jamais perdre une modification que l'utilisateur y aurait faite.

    Les fiches d'exemple étaient auparavant distribuées en .distillat.json :
    si l'utilisateur possède déjà la fiche d'exemple sous ce nom (installation
    antérieure au passage à .dstl), elle est renommée sur place plutôt que
    recopiée depuis la source, pour ne jamais créer un doublon de la même
    fiche sous les deux extensions."""
    source_dir = get_resource_dir() / "Fiches"
    if not source_dir.is_dir():
        return
    destination_dir = get_reports_dir()
    for item in source_dir.glob("*.dstl"):
        target = destination_dir / item.name
        if target.exists():
            continue
        legacy_target = destination_dir / f"{item.stem}.distillat.json"
        if legacy_target.exists():
            try:
                legacy_target.rename(target)
            except OSError:
                pass
            continue
        try:
            shutil.copyfile(item, target)
        except OSError:
            pass


_DSTL_PROG_ID = "Distillat.Report"
_DSTL_MIME_TYPE = "application/vnd.distillat.report+json"


def ensure_dstl_file_association() -> None:
    """Associe l'extension .dstl à Distillat.exe dans le Registre Windows
    (HKEY_CURRENT_USER\\Software\\Classes, aucun droit administrateur requis),
    pour qu'un double-clic sur une fiche l'ouvre directement (voir main.py).
    N'agit qu'en mode compilé (sys.frozen) : un lancement en développement via
    `python main.py` n'a pas d'exécutable stable à associer.

    N'écrit dans le Registre que si la commande d'ouverture actuellement
    enregistrée diffère de la cible (absente, ou pointant vers un ancien
    emplacement de l'exe après déplacement du dossier) : pas de réécriture à
    chaque lancement une fois l'association déjà à jour. Toute erreur d'accès
    au Registre est absorbée silencieusement : cette association est une
    commodité, jamais une condition de démarrage de l'application.

    Enregistre aussi un type MIME dédié (Content Type sur la clé .dstl) sans
    usage actuel ni par l'application ni par Windows en local (le double-clic
    ne dépend que de l'association d'extension ci-dessous) : simple anticipation
    d'un éventuel usage web futur (téléchargement, pièce jointe email) où un
    type MIME devient consulté."""
    if not getattr(sys, "frozen", False):
        return
    exe_path = str(Path(sys.executable))
    command_value = f'"{exe_path}" "%1"'
    icon_value = f'"{exe_path}",0'

    try:
        if _registry_string_value(
            winreg.HKEY_CURRENT_USER, rf"Software\Classes\{_DSTL_PROG_ID}\shell\open\command"
        ) == command_value:
            return

        _set_registry_string_value(winreg.HKEY_CURRENT_USER, r"Software\Classes\.dstl", None, _DSTL_PROG_ID)
        _set_registry_string_value(
            winreg.HKEY_CURRENT_USER, r"Software\Classes\.dstl", "Content Type", _DSTL_MIME_TYPE
        )
        _set_registry_string_value(
            winreg.HKEY_CURRENT_USER, rf"Software\Classes\{_DSTL_PROG_ID}", None, "Fiche Distillat"
        )
        _set_registry_string_value(
            winreg.HKEY_CURRENT_USER, rf"Software\Classes\{_DSTL_PROG_ID}\DefaultIcon", None, icon_value
        )
        _set_registry_string_value(
            winreg.HKEY_CURRENT_USER,
            rf"Software\Classes\{_DSTL_PROG_ID}\shell\open\command",
            None,
            command_value,
        )

        # SHCNE_ASSOCCHANGED/SHCNF_IDLIST : force l'Explorateur à reprendre en
        # compte la nouvelle association sans redémarrage.
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except OSError:
        pass


# Gestionnaire de miniatures .dstl (DLL native, sources dans shell_thumbnail/).
# Le CLSID doit rester identique à CLSID_DistillatThumbnailProvider dans
# shell_thumbnail/DistillatThumbs.cpp. Le nom de la DLL est fixe : une DLL
# mise à jour est détectée par comparaison de contenu (voir
# ensure_dstl_thumbnail_handler()).
_THUMBNAIL_HANDLER_CLSID = "{CFDC04D7-751B-4145-935F-D6D8BFB0A65A}"
_THUMBNAIL_DLL_NAME = "DistillatThumbs.dll"
# Anciennes DLL mises de côté lors d'une mise à jour (renommées, voir
# _install_thumbnail_dll()), et copie temporaire éventuellement restée d'une
# installation interrompue : supprimées dès que Windows les a libérées.
_THUMBNAIL_LEFTOVER_GLOBS = (f"{_THUMBNAIL_DLL_NAME}.*.old", f"{_THUMBNAIL_DLL_NAME}.tmp")
# Identifiant fixe défini par Windows pour IThumbnailProvider.
_THUMBNAIL_PROVIDER_SHELLEX_ID = "{e357fccd-a995-4576-b01f-234630154e96}"


def get_thumbnail_handler_dir() -> Path:
    """Emplacement fixe où est copiée la DLL du gestionnaire de miniatures
    (sous-dossier de get_settings_dir(), même emplacement quel que soit le mode
    de lancement) : le Registre pointe vers ce chemin, qui ne dépend donc
    jamais de l'emplacement du dossier de Distillat."""
    return get_settings_dir() / "shell"


def ensure_dstl_thumbnail_handler() -> None:
    """Enregistre pour l'utilisateur courant (HKEY_CURRENT_USER\\Software\\Classes,
    aucun droit administrateur requis) le gestionnaire de miniatures qui
    affiche la couverture du livre comme miniature des fichiers .dstl dans
    l'Explorateur Windows.

    La DLL livrée avec l'application (get_resource_dir()/shell_thumbnail/bin)
    est copiée vers l'emplacement fixe get_thumbnail_handler_dir() et
    enregistrée depuis là : déplacer, renommer ou remplacer ensuite le dossier
    de Distillat n'a aucun effet sur les miniatures. Agit en mode compilé comme
    en développement (la DLL ne dépend ni de l'exe ni de Python).

    À chaque lancement, compare le contenu de la DLL livrée à celui de la DLL
    installée (simple lecture) : identiques, rien n'est écrit ; différentes
    (DLL recompilée livrée avec une nouvelle version de Distillat), la DLL
    installée est remplacée sous le même nom (voir _install_thumbnail_dll()).
    Le Registre n'est écrit qu'au premier lancement, ou si ses clés ont
    disparu ou ne correspondent plus.

    La classe COM est aussi enregistrée pour toute la machine
    (HKEY_LOCAL_MACHINE\\Software\\Classes\\CLSID) quand Distillat en a le
    droit : quand l'Explorateur tourne avec des droits administrateur (UAC
    désactivé, constaté le 2026-12-13 sur la machine de l'utilisateur),
    Windows ignore les classes COM enregistrées dans HKEY_CURRENT_USER et
    l'extraction de miniature échoue en REGDB_E_CLASSNOTREG. Sans ce droit
    (UAC activé), l'échec est ignoré et seul l'enregistrement utilisateur
    reste. L'association .dstl\\ShellEx, elle, suffit dans HKEY_CURRENT_USER.

    Toute erreur est absorbée silencieusement : c'est une commodité, jamais
    une condition de démarrage."""
    try:
        target_dir = get_thumbnail_handler_dir()
        target = target_dir / _THUMBNAIL_DLL_NAME
        source = get_resource_dir() / "shell_thumbnail" / "bin" / _THUMBNAIL_DLL_NAME
        inproc_subkey = rf"Software\Classes\CLSID\{_THUMBNAIL_HANDLER_CLSID}\InprocServer32"
        shellex_subkey = rf"Software\Classes\.dstl\ShellEx\{_THUMBNAIL_PROVIDER_SHELLEX_ID}"

        if source.is_file() and not (target.is_file() and filecmp.cmp(source, target, shallow=False)):
            _install_thumbnail_dll(source, target)
        _remove_thumbnail_dll_leftovers(target_dir)
        if not target.is_file():
            return

        changed = False
        user_registered = (
            _registry_string_value(winreg.HKEY_CURRENT_USER, inproc_subkey) == str(target)
            and _registry_string_value(winreg.HKEY_CURRENT_USER, shellex_subkey) == _THUMBNAIL_HANDLER_CLSID
        )
        if not user_registered:
            _register_thumbnail_class(winreg.HKEY_CURRENT_USER, target)
            _set_registry_string_value(winreg.HKEY_CURRENT_USER, shellex_subkey, None, _THUMBNAIL_HANDLER_CLSID)
            changed = True

        if _registry_string_value(winreg.HKEY_LOCAL_MACHINE, inproc_subkey) != str(target):
            try:
                _register_thumbnail_class(winreg.HKEY_LOCAL_MACHINE, target)
                changed = True
            except OSError:
                pass  # pas de droits administrateur : enregistrement utilisateur seul.

        if changed:
            # SHCNE_ASSOCCHANGED/SHCNF_IDLIST : l'Explorateur prend en compte
            # le nouveau gestionnaire sans redémarrage.
            ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except OSError:
        pass


def _register_thumbnail_class(hive, dll_path: Path) -> None:
    """Écrit la classe COM du gestionnaire de miniatures (CLSID ->
    InprocServer32 = chemin de la DLL) dans la ruche donnée."""
    clsid_subkey = rf"Software\Classes\CLSID\{_THUMBNAIL_HANDLER_CLSID}"
    _set_registry_string_value(hive, clsid_subkey, None, "Distillat - miniatures .dstl")
    _set_registry_string_value(hive, rf"{clsid_subkey}\InprocServer32", None, str(dll_path))
    _set_registry_string_value(hive, rf"{clsid_subkey}\InprocServer32", "ThreadingModel", "Apartment")


def _install_thumbnail_dll(source: Path, target: Path) -> None:
    """Copie (ou remplace) la DLL installée sous son nom fixe.

    Une DLL en cours d'utilisation par l'Explorateur (ou son processus
    d'isolation dllhost.exe) ne peut être ni écrasée ni supprimée, mais
    Windows autorise à la renommer : l'ancienne est donc renommée sur place
    (suffixe unique .old), puis la nouvelle prend son nom. Le processus qui
    l'avait chargée continue d'utiliser l'ancienne jusqu'à ce qu'il la
    libère ; les .old sont supprimés par _remove_thumbnail_dll_leftovers(),
    aussitôt si l'ancienne DLL n'était pas chargée, sinon à un lancement
    suivant. Copie préalable vers un fichier
    temporaire : jamais de DLL tronquée sous le nom final en cas
    d'interruption."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    shutil.copyfile(source, temporary)
    if target.exists():
        target.rename(target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.old"))
    os.replace(temporary, target)


def _remove_thumbnail_dll_leftovers(target_dir: Path) -> None:
    if not target_dir.is_dir():
        return
    for pattern in _THUMBNAIL_LEFTOVER_GLOBS:
        for item in target_dir.glob(pattern):
            try:
                item.unlink()
            except OSError:
                pass


def _registry_string_value(hive, subkey: str) -> str | None:
    try:
        with winreg.OpenKey(hive, subkey) as key:
            value, _ = winreg.QueryValueEx(key, "")
            return value
    except OSError:
        return None


def _set_registry_string_value(hive, subkey: str, name: str | None, value: str) -> None:
    with winreg.CreateKey(hive, subkey) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def get_debug_logs_dir() -> Path:
    """Sous-dossier de `get_settings_dir()` où sont journalisées les réponses
    Gemini brutes en cas d'échec de parsing JSON (voir
    `gemini_client._log_unparsable_response()`), pour permettre un diagnostic
    après coup sans avoir à reproduire l'appel API. Même emplacement unique
    quel que soit le mode de lancement, comme le reste des données techniques
    (règle 6 du projet)."""
    logs_dir = get_settings_dir() / "debug_logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    return logs_dir


# Sous Windows, remplacer un fichier (os.replace) échoue en PermissionError
# tant qu'un autre processus le lit (autre instance de Distillat, antivirus),
# et le lire peut échouer de même pendant son remplacement : conflits de
# quelques millisecondes, absorbés par de nouvelles tentatives (1 s au plus).
_FILE_RETRY_ATTEMPTS = 20
_FILE_RETRY_DELAY_SECONDS = 0.05


def _retry_on_permission_error(action):
    for attempt in range(_FILE_RETRY_ATTEMPTS):
        try:
            return action()
        except PermissionError:
            if attempt == _FILE_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(_FILE_RETRY_DELAY_SECONDS)


def atomic_write_text(path: Path, text: str) -> None:
    """Écrit `text` dans un fichier temporaire du même dossier, puis le
    substitue d'un bloc à `path` via os.replace() : une interruption en pleine
    écriture laisse l'ancien fichier intact. Lève OSError si le remplacement
    reste impossible après plusieurs tentatives.

    Nom temporaire unique (aucune collision entre instances ou threads) et
    court, sans reprendre celui de `path` : un chemin proche de la limite
    Windows de 260 caractères la dépasserait sinon."""
    tmp_path = path.with_name(f"~{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(text)
            # Sans fsync, une coupure de courant juste après le remplacement
            # pourrait laisser un fichier vide sous le nom définitif.
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        _retry_on_permission_error(lambda: os.replace(tmp_path, path))
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_settings() -> dict:
    """Charge settings.json (dossier de config), qui regroupe la langue de
    l'UI, les prompts personnalisés par langue et les derniers dossiers
    utilisés : des réglages peu fréquemment modifiés, à la différence du
    compteur de quota (.quota_state.json) ou des limites RPM/TPM/RPD
    (quota_limits.json), réécrits bien plus souvent et donc gardés dans des
    fichiers séparés. Retourne {} si le fichier est absent, illisible ou de
    forme inattendue, sans jamais lever d'erreur."""
    settings_path = get_settings_dir() / _SETTINGS_FILENAME
    if not settings_path.exists():
        return {}
    try:
        data = json.loads(_retry_on_permission_error(lambda: settings_path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# Copie du dernier settings.json corrompu mis de côté, tant que l'utilisateur
# n'en a pas été averti (voir take_corrupt_settings_backup()).
_corrupt_settings_backup: Path | None = None


def take_corrupt_settings_backup() -> Path | None:
    """Chemin du settings.json corrompu mis de côté depuis le dernier appel,
    ou None. Ne le renvoie qu'une fois, pour un seul avertissement."""
    global _corrupt_settings_backup
    backup_path, _corrupt_settings_backup = _corrupt_settings_backup, None
    return backup_path


def _load_settings_for_update() -> dict:
    """Lecture de settings.json préalable à sa réécriture (save_settings()/
    update_settings()). Contrairement à load_settings(), ne confond jamais un
    fichier illisible avec un fichier vide, ce qui ferait écraser tous les
    réglages et la liste des profils par la seule clé en cours de sauvegarde :
    - fichier présent mais inaccessible : l'OSError remonte, rien n'est écrit ;
    - contenu corrompu : le fichier est d'abord mis de côté sous un nom unique
      (settings.json.corrompu_<date>_<id>), récupérable à la main, puis on
      repart d'un contenu vide. L'interface en avertit l'utilisateur (voir
      take_corrupt_settings_backup())."""
    global _corrupt_settings_backup
    settings_path = get_settings_dir() / _SETTINGS_FILENAME
    try:
        raw = _retry_on_permission_error(settings_path.read_bytes)
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        data = None
    if isinstance(data, dict):
        return data
    backup_path = settings_path.with_name(
        f"{_SETTINGS_FILENAME}.corrompu_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    )
    _retry_on_permission_error(lambda: os.replace(settings_path, backup_path))
    _corrupt_settings_backup = backup_path
    return {}


@contextmanager
def _settings_lock():
    """Verrou inter-processus autour de tout cycle lecture-fusion-écriture de
    settings.json : plusieurs instances de Distillat (voir app.instance_lock)
    écrivent le même fichier, et deux cycles concurrents non sérialisés se
    font perdre mutuellement leurs mises à jour - ex. un profil ajouté par une
    instance effacé par la sauvegarde d'un dernier dossier utilisé dans une
    autre, son entrée keyring devenant alors orpheline (course fermée le
    2026-07-22). Verrouille l'octet 0 d'un petit fichier dédié
    (.settings.lock) via msvcrt.locking(LK_LOCK), qui réessaie environ 10
    secondes avant d'abandonner. Best-effort : si le verrou ne peut pas être
    pris (délai dépassé, erreur disque), on continue sans verrou plutôt que de
    faire échouer la sauvegarde - le comportement redevient alors simplement
    celui d'avant l'introduction de ce verrou."""
    lock_path = get_settings_dir() / _SETTINGS_LOCK_FILENAME
    handle = None
    locked = False
    try:
        handle = open(lock_path, "a")
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        locked = True
    except OSError:
        pass
    try:
        yield
    finally:
        if handle is not None:
            if locked:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            try:
                handle.close()
            except OSError:
                pass


def _write_settings_file(data: dict) -> None:
    """Écriture atomique de settings.json (voir atomic_write_text()). Un crash ou une coupure en
    pleine écriture laisse ainsi l'ancien fichier intact, au lieu d'un
    settings.json tronqué que load_settings() lirait ensuite comme {} - ce qui
    faisait silencieusement disparaître d'un coup tous les réglages ET la
    liste des profils de clé API, leurs entrées keyring devenant orphelines,
    irrécupérables depuis l'application (risque fermé le 2026-07-22)."""
    settings_path = get_settings_dir() / _SETTINGS_FILENAME
    atomic_write_text(settings_path, json.dumps(data, ensure_ascii=False, indent=2))


def save_settings(update: dict) -> None:
    """Fusionne `update` dans settings.json déjà présent (les autres clés de
    premier niveau, ex. "prompts" ou "last_dirs", sont préservées telles
    quelles) et réécrit le fichier. La relecture et la fusion se font sous le
    verrou inter-processus (_settings_lock) et l'écriture est atomique
    (_write_settings_file). Attention : `update` remplace les clés de premier
    niveau entières ; pour une modification qui dépend du contenu existant
    d'une clé (ajout à une liste, mise à jour d'un sous-dictionnaire), passer
    par update_settings() plutôt que par un load_settings() préalable, qui
    recréerait la fenêtre de mise à jour perdue que le verrou ferme. Lève
    OSError si le fichier ne peut être ni lu ni réécrit (son contenu reste
    alors intact) : à l'appelant de l'absorber ou d'en informer l'utilisateur."""
    with _settings_lock():
        data = _load_settings_for_update()
        data.update(update)
        _write_settings_file(data)


def update_settings(mutate) -> None:
    """Cycle lecture-modification-écriture complet de settings.json sous le
    verrou inter-processus : `mutate(data)` reçoit le contenu fraîchement relu
    du fichier, le modifie en place, et retourne True si quelque chose a
    réellement changé (False/None : rien n'est réécrit sur disque). À utiliser
    pour toute modification qui dépend du contenu existant (ajout à une liste,
    mise à jour d'un sous-dictionnaire...) : relire en dehors du verrou puis
    passer le résultat à save_settings() laisserait une autre instance écrire
    entre la relecture et l'écriture, et sa mise à jour serait perdue. Lève
    OSError dans les mêmes cas que save_settings()."""
    with _settings_lock():
        data = _load_settings_for_update()
        if mutate(data):
            _write_settings_file(data)


def load_last_report_dir() -> Path | None:
    """Dernier dossier utilisé pour sauvegarder/charger une fiche
    (.distillat.json), ou None si aucun n'a encore été mémorisé ou si le
    dossier mémorisé n'existe plus."""
    return _load_last_dir("report_dir")


def save_last_report_dir(directory: Path) -> None:
    _save_last_dir("report_dir", directory)


def load_last_pdf_dir() -> Path | None:
    """Dernier dossier utilisé pour exporter un PDF, ou None si aucun n'a
    encore été mémorisé ou si le dossier mémorisé n'existe plus."""
    return _load_last_dir("pdf_dir")


def save_last_pdf_dir(directory: Path) -> None:
    _save_last_dir("pdf_dir", directory)


def load_last_cover_dir() -> Path | None:
    """Dernier dossier utilisé pour choisir manuellement une image de
    couverture, ou None si aucun n'a encore été mémorisé ou si le dossier
    mémorisé n'existe plus."""
    return _load_last_dir("cover_dir")


def save_last_cover_dir(directory: Path) -> None:
    _save_last_dir("cover_dir", directory)


def load_last_book_dir() -> Path | None:
    """Dernier dossier utilisé pour choisir un livre (EPUB/PDF) ou une fiche
    via le sélecteur de fichier de la zone de dépôt, ou None si aucun n'a
    encore été mémorisé ou si le dossier mémorisé n'existe plus."""
    return _load_last_dir("book_dir")


def save_last_book_dir(directory: Path) -> None:
    _save_last_dir("book_dir", directory)


def _load_last_dir(key: str) -> Path | None:
    last_dirs = load_settings().get("last_dirs", {})
    if not isinstance(last_dirs, dict):
        return None
    value = last_dirs.get(key)
    if not value:
        return None
    directory = Path(value)
    return directory if directory.is_dir() else None


def _save_last_dir(key: str, directory: Path) -> None:
    """Best-effort : simple commodité, dont l'échec ne doit jamais interrompre
    l'ouverture ou la sauvegarde en cours chez l'appelant."""

    def _mutate(data: dict) -> bool:
        last_dirs = data.get("last_dirs", {})
        if not isinstance(last_dirs, dict):
            last_dirs = {}
        last_dirs[key] = str(directory)
        data["last_dirs"] = last_dirs
        return True

    try:
        update_settings(_mutate)
    except OSError:
        pass


def load_language_setting() -> str | None:
    """Langue de l'interface choisie par l'utilisateur (code "fr"/"en"), ou
    None si aucune n'a encore été enregistrée (premier démarrage : la langue
    sera alors déterminée depuis la langue système, voir app.i18n)."""
    return load_settings().get("language")


def save_language_setting(language: str) -> None:
    """Best-effort : en cas d'échec, la langue reste appliquée pour la session
    en cours, elle n'est simplement pas mémorisée."""
    try:
        save_settings({"language": language})
    except OSError:
        pass


def _profile_keyring_username(profile_id: str) -> str:
    """Chaque profil de clé API a sa propre entrée dans le Gestionnaire
    d'identification Windows, pour que plusieurs clés puissent coexister sans
    jamais s'écraser entre elles."""
    return f"gemini_api_key_{profile_id}"


def list_profiles() -> list[dict]:
    """Liste des profils de clé API enregistrés (chacun {"id": str, "name":
    str, "model": str optionnel}, jamais la clé elle-même qui reste uniquement
    dans keyring), dans leur ordre d'enregistrement. "model" est absent des
    profils créés avant l'introduction du choix de modèle par profil :
    l'appelant doit résoudre cette absence via .get("model", MODEL_NAME) (voir
    app/gemini_client.py). Liste vide si aucun profil n'existe encore
    (première utilisation, ou migration pas encore effectuée)."""
    profiles = load_settings().get("api_profiles", [])
    return profiles if isinstance(profiles, list) else []


def save_profiles(profiles: list[dict]) -> None:
    """Remplace la liste complète des profils. À réserver aux cas où la liste
    cible ne dépend pas de la liste existante : pour ajouter, renommer ou
    supprimer un profil, utiliser add_profile()/rename_profile()/
    remove_profile(), qui relisent la liste sous le verrou inter-processus de
    settings.json - un enchaînement list_profiles() puis save_profiles() dans
    l'appelant perdrait le profil ajouté par une autre instance entre les
    deux (course fermée le 2026-07-22)."""
    save_settings({"api_profiles": profiles})


def add_profile(profile: dict) -> None:
    """Ajoute un profil ({"id": str, "name": str}) à la liste enregistrée,
    sous le verrou inter-processus de settings.json (voir save_profiles)."""
    def _mutate(data: dict) -> bool:
        profiles = data.get("api_profiles", [])
        if not isinstance(profiles, list):
            profiles = []
        profiles.append(profile)
        data["api_profiles"] = profiles
        return True

    update_settings(_mutate)


def rename_profile(profile_id: str, name: str) -> None:
    """Renomme un profil enregistré, sous le verrou inter-processus de
    settings.json (voir save_profiles). Un profil disparu entre-temps
    (supprimé par une autre instance) est ignoré sans erreur."""
    def _mutate(data: dict) -> bool:
        profiles = data.get("api_profiles", [])
        if not isinstance(profiles, list):
            return False
        changed = False
        for stored in profiles:
            if isinstance(stored, dict) and stored.get("id") == profile_id and stored.get("name") != name:
                stored["name"] = name
                changed = True
        return changed

    update_settings(_mutate)


def update_profile_model(profile_id: str, model: str) -> None:
    """Change le modèle Gemini choisi pour un profil enregistré, sous le
    verrou inter-processus de settings.json (voir save_profiles). Un profil
    disparu entre-temps (supprimé par une autre instance) est ignoré sans
    erreur."""
    def _mutate(data: dict) -> bool:
        profiles = data.get("api_profiles", [])
        if not isinstance(profiles, list):
            return False
        changed = False
        for stored in profiles:
            if isinstance(stored, dict) and stored.get("id") == profile_id and stored.get("model") != model:
                stored["model"] = model
                changed = True
        return changed

    update_settings(_mutate)


def remove_profile(profile_id: str) -> None:
    """Retire un profil de la liste enregistrée, sous le verrou
    inter-processus de settings.json (voir save_profiles). L'entrée keyring
    associée est à supprimer séparément via delete_profile_api_key()."""
    def _mutate(data: dict) -> bool:
        profiles = data.get("api_profiles", [])
        if not isinstance(profiles, list):
            return False
        kept = [
            stored
            for stored in profiles
            if not (isinstance(stored, dict) and stored.get("id") == profile_id)
        ]
        if len(kept) == len(profiles):
            return False
        data["api_profiles"] = kept
        return True

    update_settings(_mutate)


def load_profile_api_key(profile_id: str) -> str | None:
    """Retourne None aussi si le Gestionnaire d'identification Windows est
    indisponible (KeyringError) : sans ce garde-fou, l'application planterait,
    sans aucun recours pour l'utilisateur."""
    try:
        return keyring.get_password(KEYRING_SERVICE_NAME, _profile_keyring_username(profile_id))
    except KeyringError:
        return None


def save_profile_api_key(profile_id: str, api_key: str) -> bool:
    """Retourne False (au lieu de laisser l'exception remonter) si le
    Gestionnaire d'identification Windows est indisponible ; à l'appelant
    d'en informer l'utilisateur."""
    try:
        keyring.set_password(KEYRING_SERVICE_NAME, _profile_keyring_username(profile_id), api_key)
        return True
    except KeyringError:
        return False


def delete_profile_api_key(profile_id: str) -> None:
    """Best-effort : si le Gestionnaire d'identification Windows est
    indisponible ou que l'entrée n'existe déjà plus, ne fait rien plutôt que
    de faire échouer la suppression du profil dans settings.json."""
    try:
        keyring.delete_password(KEYRING_SERVICE_NAME, _profile_keyring_username(profile_id))
    except KeyringError:
        pass


def find_profile_by_api_key(api_key: str, exclude_profile_id: str | None = None) -> dict | None:
    """Cherche, parmi les profils enregistrés, celui dont la clé API réelle
    (relue via keyring, jamais comparée sur autre chose que sa valeur) est
    identique à `api_key` - pour empêcher qu'une même clé Google se retrouve
    enregistrée sous deux profils distincts (2026-07-22), source de confusion
    (quel profil "possède" réellement ce compte ?) même si le suivi de quota
    par hash de clé (voir quota_tracker.py) resterait, lui, cohérent dans ce
    cas. `exclude_profile_id` ignore un profil précis (celui en cours de
    modification), pour qu'une clé inchangée ne se signale pas elle-même
    comme un doublon."""
    for profile in list_profiles():
        if profile["id"] == exclude_profile_id:
            continue
        if load_profile_api_key(profile["id"]) == api_key:
            return profile
    return None


def find_profile_by_name(name: str, exclude_profile_id: str | None = None) -> dict | None:
    """Cherche, parmi les profils enregistrés, celui dont le nom est
    identique à `name` (comparaison stricte, sensible à la casse et aux
    espaces superflus non retirés par l'appelant) - pour empêcher que deux
    profils distincts partagent le même nom, source de confusion dans la
    liste affichée par ProfilesDialog. `exclude_profile_id` ignore un profil
    précis (celui en cours de modification), pour qu'un nom inchangé ne se
    signale pas lui-même comme un doublon."""
    for profile in list_profiles():
        if profile["id"] == exclude_profile_id:
            continue
        if profile["name"] == name:
            return profile
    return None


