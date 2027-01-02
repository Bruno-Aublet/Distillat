"""Sauvegarde de l'état intermédiaire d'une génération en lots interrompue par
un échec (voir gemini_client.PartialGenerationError), pour proposer une
reprise au lieu de reformuler depuis le début les lots déjà résumés avec
succès. Un fichier par livre interrompu (nommé d'après le hash de son texte
extrait) : plusieurs livres peuvent donc être en attente de reprise en même
temps, chacun dans son propre fichier."""
import base64
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from send2trash import send2trash

from app import config, i18n

_RESUME_FILENAME_PREFIX = ".generation_resume_"
_RESUME_FILENAME_SUFFIX = ".json"
# Nom fixe utilisé avant l'introduction d'un fichier par livre (un seul livre
# en attente de reprise pouvait exister à la fois) : migré automatiquement
# vers le nouveau format au premier chargement suivant la mise à jour, pour ne
# pas perdre silencieusement une reprise déjà en attente chez un utilisateur.
_LEGACY_RESUME_FILENAME = ".generation_resume.json"
# Modèle par défaut pour les états de reprise sauvegardés avant l'introduction
# du champ "model" (2026-07-22, choix de modèle par profil) : seul modèle
# existant à cette époque. Valeur figée volontairement, pas un import de
# app.gemini_client.MODEL_NAME (cycle d'imports potentiel, et ce repère
# historique ne doit pas changer si la valeur par défaut change à l'avenir).
_LEGACY_DEFAULT_MODEL = "gemini-3.5-flash"


@dataclass
class ResumeState:
    book_path: str
    book_hash: str
    # Résumé None (null en JSON) : chapitre omis par Gemini dans sa réponse.
    chapter_summaries: list[tuple[str, str | None]]
    batches_done: int
    batches_total: int
    model: str = _LEGACY_DEFAULT_MODEL
    # Nombre de tokens du texte intégral du livre (compte local, sans appel
    # API), calculé une fois avant le découpage en lots : sauvegardé pour ne
    # pas le recalculer à chaque reprise (0 si absent d'un ancien fichier
    # sauvegardé avant l'ajout de ce champ, auquel cas l'appelant doit le
    # recalculer lui-même).
    token_count: int = 0
    # Livre à afficher dès sa sélection, sans relire le fichier source (vides
    # si l'état a été sauvegardé avant l'ajout de ces champs).
    book_title: str = ""
    author: str = ""
    cover_image: bytes | None = None
    # Langue dans laquelle la génération a commencé, conservée jusqu'à la fin
    # (vide si l'état a été sauvegardé avant l'ajout de ce champ).
    language: str = ""
    # Brouillon : fiche terminée (BookReport.to_json()) mais pas encore
    # sauvegardée par l'utilisateur. Vide pour une génération interrompue.
    report_json: str = ""
    # Récapitulatif de série (voir series_recap.SeriesJob) : travail complet,
    # réponses déjà reçues comprises. None pour un livre. book_path est alors
    # vide, et book_title contient le nom de la série.
    series: dict | None = None
    # Prompt des requêtes déjà faites (voir gemini_client.batch_prompt_signature()).
    # Vide si l'état a été sauvegardé avant l'ajout de ce champ.
    batch_prompt: str = ""
    # Livre découpé en lots : [[[titre, texte], ...], tokens] pour chacun, pour
    # ne pas refaire le comptage et le découpage. Vide s'il tient en une seule
    # requête, si rien n'est encore compté, ou dans un état plus ancien.
    batches: list = field(default_factory=list)

    @property
    def requests_total(self) -> int:
        """Requêtes de la génération : une par lot, et une finale s'il y a
        plusieurs lots. batches_total vaut 0 pour un livre non découpé."""
        return 1 if self.series and self.batches_total == 1 else self.batches_total + 1


def compute_book_hash(full_text: str) -> str:
    return hashlib.sha256(full_text.encode("utf-8")).hexdigest()


def _decode_cover(encoded: str | None) -> bytes | None:
    """Une couverture abîmée ne doit jamais faire perdre les lots déjà résumés."""
    try:
        return base64.b64decode(encoded) if encoded else None
    except (ValueError, TypeError):
        return None


def _resume_path(settings_dir: Path, book_hash: str) -> Path:
    return settings_dir / f"{_RESUME_FILENAME_PREFIX}{book_hash}{_RESUME_FILENAME_SUFFIX}"


def save_resume_state(settings_dir: Path, state: ResumeState) -> None:
    """Appelée après chaque lot réussi, donc potentiellement interrompue en
    pleine écriture (fermeture de l'application) : l'écriture atomique garantit
    que l'état du lot précédent reste alors intact."""
    try:
        config.atomic_write_text(
            _resume_path(settings_dir, state.book_hash),
            json.dumps(
                {
                    "book_path": state.book_path,
                    "book_hash": state.book_hash,
                    "chapter_summaries": [list(pair) for pair in state.chapter_summaries],
                    "batches_done": state.batches_done,
                    "batches_total": state.batches_total,
                    "model": state.model,
                    "token_count": state.token_count,
                    "book_title": state.book_title,
                    "author": state.author,
                    "language": state.language,
                    "report_json": state.report_json,
                    "series": state.series,
                    "batch_prompt": state.batch_prompt,
                    "batches": state.batches,
                    "cover_image_base64": (
                        base64.b64encode(state.cover_image).decode("ascii") if state.cover_image else None
                    ),
                },
                ensure_ascii=False,
            ),
        )
    except OSError:
        pass


def _load_resume_state_from_path(resume_path: Path) -> ResumeState | None:
    try:
        data = json.loads(resume_path.read_text(encoding="utf-8"))
        return ResumeState(
            book_path=data["book_path"],
            book_hash=data["book_hash"],
            chapter_summaries=[tuple(pair) for pair in data["chapter_summaries"]],
            batches_done=int(data["batches_done"]),
            batches_total=int(data["batches_total"]),
            model=data.get("model", _LEGACY_DEFAULT_MODEL),
            token_count=int(data.get("token_count", 0)),
            book_title=data.get("book_title") or "",
            author=data.get("author") or "",
            cover_image=_decode_cover(data.get("cover_image_base64")),
            language=data["language"] if data.get("language") in i18n.SUPPORTED_LANGUAGES else "",
            report_json=data.get("report_json") or "",
            series=data.get("series"),
            batch_prompt=data.get("batch_prompt") or "",
            batches=[
                [[[str(title), str(text)] for title, text in chapters], int(tokens)]
                for chapters, tokens in data.get("batches") or []
            ],
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_resume_state(settings_dir: Path, book_hash: str) -> ResumeState | None:
    resume_path = _resume_path(settings_dir, book_hash)
    if not resume_path.exists():
        return None
    return _load_resume_state_from_path(resume_path)


def _migrate_legacy_resume_state(settings_dir: Path) -> None:
    legacy_path = settings_dir / _LEGACY_RESUME_FILENAME
    if not legacy_path.exists():
        return
    state = _load_resume_state_from_path(legacy_path)
    if state is not None:
        save_resume_state(settings_dir, state)
    try:
        send2trash(str(legacy_path))
    except OSError:
        pass


def load_all_resume_states(settings_dir: Path) -> list[ResumeState]:
    """Charge tous les états de reprise en attente, un par livre interrompu."""
    if not settings_dir.exists():
        return []
    _migrate_legacy_resume_state(settings_dir)
    states = []
    for resume_path in sorted(
        settings_dir.glob(f"{_RESUME_FILENAME_PREFIX}*{_RESUME_FILENAME_SUFFIX}")
    ):
        state = _load_resume_state_from_path(resume_path)
        if state is not None:
            states.append(state)
    return states


def clear_draft(settings_dir: Path, book_hash: str) -> None:
    """Efface le brouillon d'une fiche sauvegardée ou abandonnée. Sans passer
    par la Corbeille, qui recevrait sinon un fichier par livre généré."""
    try:
        _resume_path(settings_dir, book_hash).unlink(missing_ok=True)
    except OSError:
        pass


def clear_resume_state(settings_dir: Path, book_hash: str) -> None:
    resume_path = _resume_path(settings_dir, book_hash)
    if not resume_path.exists():
        return
    try:
        send2trash(str(resume_path))
    except OSError:
        pass
