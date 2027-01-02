"""Bibliothèque de fiches : un fichier à part entière (SQLite, .dstb), qui ne
dépend pas de la présence des fiches. Il garde de chaque fiche son titre, son
auteur, une couverture réduite et son emplacement.

Ce module ne supprime, ne déplace et ne renomme JAMAIS un fichier de fiche :
il ne fait que les lire. Aucune interface ici (voir app/library_window.py)."""
import base64
import ctypes
import functools
import hashlib
import json
import os
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from app import config
from app.book_report import MAX_COVER_B64_LENGTH
from app.cover_image import cover_thumbnail
from app.series_recap import SeriesRecap, fan_image, is_series_data

COVER_HEIGHT_PX = 400
_REPORT_EXTENSION = ".dstl"
_LOCK_TIMEOUT_SECONDS = 10

# Un livre peut être dans plusieurs groupes et sous-groupes.
_MEMBERSHIPS_TABLE = (
    "CREATE TABLE memberships (id INTEGER PRIMARY KEY AUTOINCREMENT, book_id INTEGER NOT NULL,"
    " group_id INTEGER NOT NULL)"
)
# Récapitulatifs de série. Table à part, et non une colonne : ajoutée après
# l'image, elle obligerait à traverser celle-ci à chaque lecture.
_SERIES_TABLE = "CREATE TABLE series (book_id INTEGER PRIMARY KEY)"
_SCHEMA = (
    "CREATE TABLE books (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, author TEXT NOT NULL,"
    " path TEXT NOT NULL, path_key TEXT NOT NULL, fingerprint TEXT NOT NULL,"
    " removed INTEGER NOT NULL DEFAULT 0,"
    # En dernier : SQLite n'a pas à traverser l'image pour lire le reste.
    " cover BLOB)",
    # parent_id : groupe qui contient ce sous-groupe (un seul niveau).
    # auto_key : dossier ou auteur à l'origine du groupe, inchangé si on le
    # renomme. deleted : gardé pour ne jamais recréer un groupe supprimé.
    "CREATE TABLE groups (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, parent_id INTEGER,"
    " auto_key TEXT, user_made INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE folders (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL, path_key TEXT NOT NULL)",
    _MEMBERSHIPS_TABLE,
    _SERIES_TABLE,
    "CREATE TABLE options (name TEXT PRIMARY KEY, value TEXT)",
    "PRAGMA user_version = 3",
)
_MIGRATION_FROM_2 = (_SERIES_TABLE, "PRAGMA user_version = 3")
# Version 1 : un seul groupe par livre, dans la table des livres.
_MIGRATION_FROM_1 = (
    _MEMBERSHIPS_TABLE,
    "INSERT INTO memberships (book_id, group_id) SELECT books.id, groups.id FROM books"
    " JOIN groups ON groups.id = books.group_id WHERE NOT groups.deleted",
    "ALTER TABLE books DROP COLUMN group_id",
    "ALTER TABLE books DROP COLUMN home_group_id",
    *_MIGRATION_FROM_2,
)
# Colonnes suivies par annuler/refaire (la couverture, lourde et jamais
# modifiée par ces actions, n'est gardée que pour une ligne supprimée).
_TRACKED = {
    "books": "id, title, author, path, path_key, fingerprint, removed",
    "groups": "id, name, parent_id, auto_key, user_made, deleted",
    "folders": "id, path, path_key",
    "memberships": "id, book_id, group_id",
}


class LibraryError(Exception):
    """Fichier de la bibliothèque illisible ou impossible à écrire."""


@dataclass
class Book:
    id: int
    title: str
    author: str
    path: str
    group_ids: frozenset[int]  # groupes et sous-groupes, vide : sans groupe
    is_series: bool = False  # récapitulatif de série, jamais compté comme un livre

    @property
    def filename(self) -> str:
        return os.path.basename(self.path)


@dataclass
class Group:
    id: int
    name: str
    parent_id: int | None  # None : groupe principal
    book_count: int  # sous-groupes compris
    series_count: int = 0


@dataclass
class ScannedReport:
    """Fiche lue sur le disque. title vaut None si son contenu est déjà connu
    de la bibliothèque : inutile alors d'en extraire le reste."""

    path: str
    fingerprint: str
    title: str | None = None
    author: str = ""
    cover: bytes | None = None
    is_series: bool = False


@dataclass
class SortedReports:
    """Fiches lues, comparées au contenu de la bibliothèque."""

    new: list[ScannedReport] = field(default_factory=list)
    removed_before: list[ScannedReport] = field(default_factory=list)
    present: list[ScannedReport] = field(default_factory=list)
    moved: list[ScannedReport] = field(default_factory=list)


@dataclass
class _Change:
    """Modification d'une ligne. before/after : colonnes modifiées, ou None si
    la ligne n'existait pas avant/n'existe plus après."""

    table: str
    row_id: int
    before: dict | None
    after: dict | None
    deleted_row: dict | None = None  # ligne entière, pour la remettre


def path_key(path: str | Path) -> str:
    """Forme comparable d'un chemin (sous Windows, la casse ne compte pas)."""
    return os.path.normcase(os.path.abspath(path))


def _is_inside(key: str, folder_key: str) -> bool:
    return key.startswith(folder_key.rstrip(os.sep) + os.sep)


def simplify(text: str) -> str:
    """Texte sans accents ni majuscules, pour la recherche et le tri."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold().strip()


def explorer_order(names: list[str]) -> list[int]:
    """Positions de `names` dans l'ordre de l'Explorateur Windows, où
    « tome 2 » vient avant « tome 10 »."""
    compare = ctypes.windll.shlwapi.StrCmpLogicalW
    compare.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    key = functools.cmp_to_key(lambda a, b: compare(names[a], names[b]))
    return sorted(range(len(names)), key=key)


def find_reports(folders: list[str]) -> list[str]:
    """Chemins de toutes les fiches de ces dossiers, sous-dossiers compris.
    Un dossier inaccessible est simplement ignoré."""
    found = {}
    for folder in folders:
        for directory, subdirectories, filenames in os.walk(folder):
            subdirectories.sort()
            for name in sorted(filenames):
                if name.lower().endswith(_REPORT_EXTENSION):
                    path = os.path.join(directory, name)
                    found.setdefault(path_key(path), path)
    return list(found.values())


def read_report(path: str | Path, known_fingerprints=frozenset()) -> ScannedReport:
    """Lit une fiche sans la modifier. Lève OSError ou ValueError si elle est
    illisible."""
    raw = Path(path).read_bytes()
    report = ScannedReport(os.path.abspath(path), hashlib.sha256(raw).hexdigest())
    if report.fingerprint in known_fingerprints:
        return report
    data = json.loads(raw.decode("utf-8"))
    if is_series_data(data):
        try:
            recap = SeriesRecap.from_dict(data)
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError("Récapitulatif de série abîmé") from exc
        report.title, report.is_series = recap.series_name, True
        report.cover = fan_image([book.cover_image for book in recap.books], COVER_HEIGHT_PX)
        return report
    if not isinstance(data, dict) or "summary_text" not in data:
        raise ValueError("Ce fichier n'est pas une fiche Distillat")
    title, author, cover = (data.get(key) for key in ("book_title", "author", "cover_image_base64"))
    report.title = title.strip() if isinstance(title, str) and title.strip() else Path(path).stem
    report.author = author.strip() if isinstance(author, str) else ""
    if isinstance(cover, str) and cover and len(cover) <= MAX_COVER_B64_LENGTH:
        try:
            report.cover = cover_thumbnail(base64.b64decode(cover), COVER_HEIGHT_PX)
        except ValueError:
            pass  # couverture abîmée : le livre s'affiche sans elle
    return report


def _rows(connection, table: str) -> dict[int, dict]:
    return {row["id"]: dict(row) for row in connection.execute(f"SELECT {_TRACKED[table]} FROM {table}")}


def _insert(connection, table: str, row: dict) -> int:
    columns, marks = ", ".join(row), ", ".join("?" * len(row))
    return connection.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", list(row.values())).lastrowid


def _update(connection, table: str, row_id: int, values: dict) -> None:
    columns = ", ".join(f"{name} = ?" for name in values)
    connection.execute(f"UPDATE {table} SET {columns} WHERE id = ?", [*values.values(), row_id])


class Library:
    """Accès au fichier de la bibliothèque. Chaque opération l'ouvre et le
    referme aussitôt : plusieurs fenêtres de Distillat peuvent s'en servir, et
    le fichier reste copiable à tout moment.

    Annuler/refaire vit en mémoire, donc jusqu'à la fermeture de Distillat."""

    def __init__(self, path: Path | None = None):
        self.path = path or config.get_library_path()
        self._done: list[list[_Change]] = []
        self._undone: list[list[_Change]] = []

    def exists(self) -> bool:
        return self.path.exists()

    @contextmanager
    def _open(self):
        """Transaction complète : tout est écrit, ou rien."""
        if not self.exists():
            # Fichier absent ou effacé entre-temps : l'historique n'y correspond plus.
            self._done.clear()
            self._undone.clear()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=_LOCK_TIMEOUT_SECONDS, isolation_level=None)
            try:
                connection.row_factory = sqlite3.Row
                # IMMEDIATE : réserve l'écriture dès la lecture, sinon deux
                # fenêtres pourraient décider d'après le même état.
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                for statement in {0: _SCHEMA, 1: _MIGRATION_FROM_1, 2: _MIGRATION_FROM_2}.get(version, ()):
                    connection.execute(statement)
                try:
                    yield connection
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")
            finally:
                connection.close()
        except (sqlite3.Error, OSError) as exc:
            raise LibraryError(str(exc)) from exc

    @contextmanager
    def _undoable(self):
        """Comme _open(), en retenant les modifications pour les annuler."""
        with self._open() as connection:
            before = {table: _rows(connection, table) for table in _TRACKED}
            yield connection
            after = {table: _rows(connection, table) for table in _TRACKED}
        changes = []
        for table in _TRACKED:
            for row_id in before[table].keys() | after[table].keys():
                old, new = before[table].get(row_id), after[table].get(row_id)
                if old == new:
                    continue
                if old and new:
                    names = [name for name in old if old[name] != new[name]]
                    old, new = {n: old[n] for n in names}, {n: new[n] for n in names}
                changes.append(_Change(table, row_id, old, new, deleted_row=old if new is None else None))
        if changes:
            self._done.append(changes)
            self._undone.clear()

    # --- Annuler et refaire ---

    def can_undo(self) -> bool:
        return bool(self._done)

    def can_redo(self) -> bool:
        return bool(self._undone)

    def undo(self) -> None:
        self._replay(self._done, self._undone, forward=False)

    def redo(self) -> None:
        self._replay(self._undone, self._done, forward=True)

    def _replay(self, source: list, destination: list, forward: bool) -> None:
        if not source:
            return
        with self._open() as connection:
            if not source:
                return  # bibliothèque effacée du disque : historique vidé
            for change in source[-1]:
                target = change.after if forward else change.before
                if target is None:
                    row = connection.execute(
                        f"SELECT * FROM {change.table} WHERE id = ?", (change.row_id,)
                    ).fetchone()
                    change.deleted_row = dict(row) if row else None
                    connection.execute(f"DELETE FROM {change.table} WHERE id = ?", (change.row_id,))
                elif (change.before if forward else change.after) is None:
                    if change.deleted_row:
                        _insert(connection, change.table, change.deleted_row)
                else:
                    _update(connection, change.table, change.row_id, target)
        destination.append(source.pop())

    # --- Lecture ---

    def books(self) -> list[Book]:
        """Livres de la bibliothèque, dans l'ordre des noms de fichiers."""
        with self._open() as connection:
            rows = connection.execute("SELECT id, title, author, path FROM books WHERE NOT removed").fetchall()
            group_ids = _groups_by_book(connection)
            series = _series_ids(connection)
        books = [
            Book(**row, group_ids=frozenset(group_ids.get(row["id"], ())), is_series=row["id"] in series)
            for row in rows
        ]
        return [books[index] for index in explorer_order([book.filename for book in books])]

    def groups(self) -> list[Group]:
        """Groupes, vides compris, dans l'ordre alphabétique, chacun suivi de
        ses sous-groupes."""
        with self._open() as connection:
            rows = connection.execute("SELECT id, name, parent_id FROM groups WHERE NOT deleted").fetchall()
            removed = {row["id"] for row in connection.execute("SELECT id FROM books WHERE removed")}
            group_ids = _groups_by_book(connection)
            series = _series_ids(connection)
        books: dict[int, set[int]] = {row["id"]: set() for row in rows}
        for book_id, ids in group_ids.items():
            for group_id in ids if book_id not in removed else ():
                books[group_id].add(book_id)
        for row in rows:
            if row["parent_id"] is not None:
                # Un livre présent à plusieurs endroits d'un groupe n'y compte qu'une fois.
                books[row["parent_id"]] |= books[row["id"]]
        groups = [
            Group(**row, book_count=len(books[row["id"]] - series), series_count=len(books[row["id"]] & series))
            for row in rows
        ]
        groups.sort(key=lambda group: simplify(group.name))
        result = []
        for group in groups:
            if group.parent_id is None:
                result += [group, *(child for child in groups if child.parent_id == group.id)]
        return result

    def cover(self, book_id: int) -> bytes | None:
        with self._open() as connection:
            row = connection.execute("SELECT cover FROM books WHERE id = ?", (book_id,)).fetchone()
        return row["cover"] if row else None

    def folders(self) -> list[str]:
        with self._open() as connection:
            return [row["path"] for row in connection.execute("SELECT path FROM folders ORDER BY id")]

    def known_fingerprints(self) -> frozenset:
        with self._open() as connection:
            return frozenset(row[0] for row in connection.execute("SELECT fingerprint FROM books"))

    def is_first_opening(self) -> bool:
        """True tant que l'application n'a pas demandé où sont les fiches, même
        si la bibliothèque a déjà été créée par une sauvegarde."""
        with self._open() as connection:
            row = connection.execute("SELECT 1 FROM options WHERE name = 'folders_asked'").fetchone()
        return row is None

    def set_first_opening_done(self) -> None:
        with self._open() as connection:
            connection.execute("INSERT OR REPLACE INTO options VALUES ('folders_asked', '1')")

    # --- Ajouter des livres ---

    def sort_reports(self, reports: list[ScannedReport]) -> SortedReports:
        """Compare des fiches lues à la bibliothèque. Une fiche y est déjà si
        son fichier ou un contenu identique y figure. Met au passage à jour, sans
        rien ajouter ni enlever, l'emplacement d'une fiche déplacée et le titre
        d'une fiche modifiée hors de Distillat."""
        result = SortedReports()
        with self._open() as connection:
            by_path, by_content = {}, {}
            # Livres présents en dernier : ils priment sur les livres enlevés.
            for row in connection.execute("SELECT * FROM books ORDER BY removed DESC, id DESC"):
                by_path[row["path_key"]] = by_content[row["fingerprint"]] = row
            seen = set()
            for report in reports:
                same_path = by_path.get(path_key(report.path))
                same_content = by_content.get(report.fingerprint)
                if same_path and not same_path["removed"]:
                    if report.title is not None and same_path["fingerprint"] != report.fingerprint:
                        self._refresh(connection, same_path["id"], report)
                    result.present.append(report)
                elif same_content and not same_content["removed"]:
                    if os.path.exists(same_content["path"]) or report.fingerprint in seen:
                        result.present.append(report)
                    else:
                        _update(connection, "books", same_content["id"], _location(report))
                        result.moved.append(report)
                elif report.fingerprint in seen:
                    pass  # copie identique d'une fiche déjà triée ici
                elif same_path or same_content:
                    result.removed_before.append(report)
                else:
                    result.new.append(report)
                seen.add(report.fingerprint)
        return result

    def add(
        self, reports: list[ScannedReport], folders: list[str] = (), group_id: int | None = None
    ) -> list[int]:
        """Ajoute des fiches triées par sort_reports() (nouvelles ou enlevées
        auparavant), et retient ces dossiers pour les recherches suivantes.
        `group_id` : groupe où les ranger, au lieu du groupe automatique."""
        added = []
        with self._undoable() as connection:
            chosen_group_id = group_id if group_id is not None and _family(connection, group_id) else None
            known_folders = {row[0] for row in connection.execute("SELECT path_key FROM folders")}
            for folder in folders:
                if path_key(folder) not in known_folders:
                    _insert(connection, "folders", {"path": os.path.abspath(folder), "path_key": path_key(folder)})
                    known_folders.add(path_key(folder))
            for report in reports:
                row = connection.execute(
                    "SELECT id FROM books WHERE removed AND (path_key = ? OR fingerprint = ?)"
                    " ORDER BY path_key = ? DESC LIMIT 1",
                    (path_key(report.path), report.fingerprint, path_key(report.path)),
                ).fetchone()
                if row:
                    # Le livre revient dans les groupes où il était.
                    _update(connection, "books", row["id"], {**_location(report), "removed": 0})
                    if report.title is not None:
                        self._refresh(connection, row["id"], report)
                    if chosen_group_id is not None:
                        _join(connection, row["id"], chosen_group_id)
                    added.append(row["id"])
                    continue
                book_group_id = chosen_group_id
                if book_group_id is None:
                    book_group_id = self._automatic_group(connection, report, known_folders)
                book_id = _insert(
                    connection,
                    "books",
                    {
                        "title": report.title or Path(report.path).stem,
                        "author": report.author,
                        **_location(report),
                        "fingerprint": report.fingerprint,
                        "cover": report.cover,
                    },
                )
                _set_series(connection, book_id, report.is_series)
                if book_group_id is not None:
                    _join(connection, book_id, book_group_id)
                added.append(book_id)
        return added

    @staticmethod
    def _automatic_group(connection, report: ScannedReport, folder_keys: set[str]) -> int | None:
        """Groupe du dossier de la fiche ou, si elle n'est rangée dans aucun
        sous-dossier, de son auteur. Un dossier rangé lui-même dans un autre
        donne un sous-groupe du premier. Un groupe supprimé n'est jamais recréé."""
        directory = os.path.dirname(report.path)
        default_key = path_key(config.get_reports_dir())
        # Le dossier normal des fiches prime : sans cela, ajouter tout
        # « Documents » ferait de « Distillat » le seul groupe.
        roots = [default_key, *sorted(folder_keys, key=len)]
        root = next((root for root in roots if _is_inside(path_key(directory), root)), None)
        if root is None or path_key(directory) == default_key:
            return _find_or_create_group(connection, report.author, None)
        folders = os.path.relpath(directory, root).split(os.sep)
        group_id = _find_or_create_group(connection, folders[0], None)
        if group_id is None or len(folders) == 1:
            return group_id
        # Sous-groupe supprimé : la fiche reste dans le groupe principal.
        return _find_or_create_group(connection, folders[-1], group_id) or group_id

    @staticmethod
    def _refresh(connection, book_id: int, report: ScannedReport) -> None:
        values = {"title": report.title, "author": report.author, "cover": report.cover}
        _update(connection, "books", book_id, {**values, "fingerprint": report.fingerprint})
        _set_series(connection, book_id, report.is_series)

    def update_saved_report(self, path: str | Path) -> bool:
        """Reprend le titre, l'auteur et la couverture d'une fiche qui vient
        d'être modifiée. Retourne False si elle n'est pas dans la bibliothèque."""
        report = read_report(path)
        with self._open() as connection:
            row = connection.execute(
                "SELECT id FROM books WHERE path_key = ? AND NOT removed", (path_key(path),)
            ).fetchone()
            if row is None:
                return False
            self._refresh(connection, row["id"], report)
        return True

    # --- Enlever des livres (jamais leurs fichiers) ---

    def remove_books(self, book_ids: list[int]) -> None:
        with self._undoable() as connection:
            for book_id in book_ids:
                _update(connection, "books", book_id, {"removed": 1})

    def remove_folder(self, folder: str) -> None:
        """Enlève de la bibliothèque les fiches de ce dossier et l'oublie."""
        key = path_key(folder)
        with self._undoable() as connection:
            connection.execute("DELETE FROM folders WHERE path_key = ?", (key,))
            for row in connection.execute("SELECT id, path_key FROM books WHERE NOT removed").fetchall():
                if _is_inside(row["path_key"], key):
                    _update(connection, "books", row["id"], {"removed": 1})

    # --- Groupes ---

    def is_group_name_used(self, name: str, parent_id: int | None = None, except_id: int | None = None) -> bool:
        """Deux groupes principaux, ou deux sous-groupes d'un même groupe, ne
        peuvent pas porter le même nom."""
        return any(
            simplify(group.name) == simplify(name) and group.parent_id == parent_id and group.id != except_id
            for group in self.groups()
        )

    def create_group(self, name: str, parent_id: int | None = None) -> int:
        with self._undoable() as connection:
            return _insert(connection, "groups", {"name": name.strip(), "parent_id": parent_id, "user_made": 1})

    def rename_group(self, group_id: int, name: str) -> None:
        with self._undoable() as connection:
            _update(connection, "groups", group_id, {"name": name.strip()})

    def delete_group(self, group_id: int) -> None:
        """Supprime le groupe et ses sous-groupes, jamais leurs livres : ils
        restent dans leurs autres groupes. Ceux d'un sous-groupe supprimé seul
        restent aussi dans son groupe principal."""
        with self._undoable() as connection:
            for book_id in _members(connection, group_id):
                _leave(connection, book_id, group_id)
            connection.execute("UPDATE groups SET deleted = 1 WHERE id = ? OR parent_id = ?", (group_id, group_id))

    def add_to_group(self, book_ids: list[int], group_id: int) -> int:
        """Ajoute ces livres au groupe ; ils restent dans leurs autres groupes.
        Retourne le nombre de livres qui n'y étaient pas encore."""
        with self._undoable() as connection:
            new = set(book_ids) - _members(connection, group_id)
            for book_id in book_ids:
                _join(connection, book_id, group_id)
        return len(new)

    def remove_from_group(self, book_ids: list[int], group_id: int) -> None:
        """Enlève ces livres du groupe et de ses sous-groupes, ou du seul
        sous-groupe (ils restent alors dans son groupe principal)."""
        with self._undoable() as connection:
            for book_id in book_ids:
                _leave(connection, book_id, group_id)


def _series_ids(connection) -> set[int]:
    return {row["book_id"] for row in connection.execute("SELECT book_id FROM series")}


def _set_series(connection, book_id: int, is_series: bool) -> None:
    """Hors d'annuler/refaire : reste vrai pour ce livre même une fois son ajout
    annulé, donc aussi quand il est refait."""
    if is_series:
        connection.execute("INSERT OR IGNORE INTO series VALUES (?)", (book_id,))
    else:
        connection.execute("DELETE FROM series WHERE book_id = ?", (book_id,))


def _groups_by_book(connection) -> dict[int, set[int]]:
    """Groupes existants de chaque livre."""
    result: dict[int, set[int]] = {}
    for row in connection.execute(
        "SELECT book_id, group_id FROM memberships JOIN groups ON groups.id = group_id WHERE NOT deleted"
    ):
        result.setdefault(row["book_id"], set()).add(row["group_id"])
    return result


def _family(connection, group_id: int) -> set[int]:
    """Le groupe et ses sous-groupes."""
    rows = connection.execute("SELECT id FROM groups WHERE (id = ? OR parent_id = ?) AND NOT deleted", (group_id,) * 2)
    return {row["id"] for row in rows}


def _members(connection, group_id: int) -> set[int]:
    family = _family(connection, group_id)
    return {book_id for book_id, ids in _groups_by_book(connection).items() if ids & family}


def _join(connection, book_id: int, group_id: int) -> None:
    values = (book_id, group_id)
    if not connection.execute("SELECT 1 FROM memberships WHERE book_id = ? AND group_id = ?", values).fetchone():
        _insert(connection, "memberships", {"book_id": book_id, "group_id": group_id})


def _leave(connection, book_id: int, group_id: int) -> None:
    for member_id in _family(connection, group_id):
        connection.execute("DELETE FROM memberships WHERE book_id = ? AND group_id = ?", (book_id, member_id))
    parent_id = connection.execute("SELECT parent_id FROM groups WHERE id = ?", (group_id,)).fetchone()["parent_id"]
    if parent_id is not None and not _groups_by_book(connection).get(book_id, set()) & _family(connection, parent_id):
        _join(connection, book_id, parent_id)


def _find_or_create_group(connection, name: str, parent_id: int | None) -> int | None:
    """Groupe automatique de ce nom. None s'il a été supprimé, ou sans nom."""
    key = simplify(name)
    if not key:
        return None
    groups = connection.execute("SELECT * FROM groups WHERE parent_id IS ? ORDER BY id", (parent_id,)).fetchall()
    alive = [group for group in groups if not group["deleted"]]
    for group in alive:
        if group["auto_key"] == key:
            return group["id"]
    for group in alive:
        if simplify(group["name"]) == key:
            return group["id"]
    if any(group["auto_key"] == key for group in groups):
        return None
    return _insert(connection, "groups", {"name": name, "parent_id": parent_id, "auto_key": key})


def _location(report: ScannedReport) -> dict:
    return {"path": report.path, "path_key": path_key(report.path)}
