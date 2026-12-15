"""Structure unifiée d'une fiche de livre (résumé, personnages, analyse) et
sa sérialisation dans un fichier JSON unique, autonome et rechargeable."""
import base64
import json
from dataclasses import dataclass, field
from pathlib import Path

from app import config
from app.cover_image import shrink_cover_image
from app.i18n import tr

FILE_FORMAT_VERSION = 3

# Caractères réellement interdits par Windows dans un nom de fichier, plus
# les caractères de contrôle (0x00-0x1F). Tout le reste est autorisé, y
# compris la ponctuation la moins courante (&, #, $, %, @, +, =, ...).
_FORBIDDEN_FILENAME_CHARS = frozenset('<>:"/\\|?*') | {chr(c) for c in range(0x20)}

# Noms de fichier réservés par Windows, quelle que soit leur extension.
_RESERVED_WINDOWS_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
)

# Taille maximale acceptée pour la couverture base64 d'une fiche chargée
# (environ 15 Mo une fois décodée) : très au-dessus de toute couverture
# légitime (recompressées à quelques centaines de Ko par shrink_cover_image,
# quelques Mo au plus pour les fiches antérieures à la réduction automatique),
# mais borne le décodage en mémoire d'un fichier .distillat.json piégé ou
# corrompu portant un blob démesuré. Au-delà, la couverture est ignorée et la
# fiche se charge sans elle : même philosophie que shrink_cover_image(), une
# couverture inutilisable ne doit jamais faire échouer le chargement.
_MAX_COVER_B64_LENGTH = 20_000_000


def sanitize_filename(base: str, fallback: str | None = None) -> str:
    """Retire d'une chaîne les caractères interdits dans un nom de fichier
    Windows, en conservant tous les autres caractères (y compris ponctuation
    et accents)."""
    if fallback is None:
        fallback = tr("book_report.fallback_filename")
    safe_base = "".join(c for c in base if c not in _FORBIDDEN_FILENAME_CHARS).strip()
    # Windows tronque silencieusement les points/espaces finaux d'un nom de
    # fichier, et interdit certains noms (CON, NUL, COM1...) quelle que soit
    # leur extension.
    safe_base = safe_base.rstrip(" .")
    if not safe_base or safe_base.upper() in _RESERVED_WINDOWS_NAMES:
        return fallback
    return safe_base


@dataclass
class Character:
    name: str
    description: str


@dataclass
class BookReport:
    book_title: str
    author: str
    summary_text: str
    detailed_summary_text: str = ""
    characters: list[Character] = field(default_factory=list)
    analysis_text: str = ""
    cover_image: bytes | None = None
    was_split: bool = False
    chapter_count: int = 1
    # Texte que Gemini a produit en trop après le premier objet JSON exploité
    # (rare, cas d'une réponse mal formée) : conservé en mémoire pour que
    # l'utilisateur puisse le consulter et le récupérer à la main si c'est du
    # contenu légitime, mais jamais persisté (ni JSON, ni export PDF) car il
    # ne fait pas partie du contenu validé de la fiche.
    extra_generated_text: str = ""
    # Noms (traduits, ceux des onglets) des champs que Gemini a renvoyés vides
    # lors de cette génération (ex: "Personnages", "Analyse") : affiché une
    # seule fois en avertissement juste après la génération (voir
    # main_window._on_finished_ok), jamais persisté ni rechargé, puisque la
    # fiche elle-même (vide ou complétée depuis) fait foi une fois sauvegardée.
    missing_fields: list[str] = field(default_factory=list)
    # Titres des chapitres que Gemini a omis dans ses résumés par lots, donc
    # absents de la fiche : même usage que missing_fields, jamais persisté.
    missing_chapters: list[str] = field(default_factory=list)
    # Nom du modèle Gemini ayant généré cette fiche (ex: "gemini-2.5-flash"),
    # mention de transparence sur l'origine IA du contenu (jamais présentée
    # comme une certification légale). Chaîne vide pour une fiche antérieure
    # à ce champ ou de provenance inconnue.
    ai_model: str = ""

    def to_json(self) -> str:
        data = {
            "format_version": FILE_FORMAT_VERSION,
            "book_title": self.book_title,
            "author": self.author,
            "summary_text": self.summary_text,
            "detailed_summary_text": self.detailed_summary_text,
            "characters": [{"name": c.name, "description": c.description} for c in self.characters],
            "analysis_text": self.analysis_text,
            "cover_image_base64": (
                base64.b64encode(self.cover_image).decode("ascii") if self.cover_image else None
            ),
            "ai_model": self.ai_model,
        }
        return json.dumps(data, ensure_ascii=False, indent=2)

    @staticmethod
    def from_json(raw: str) -> "BookReport":
        data = json.loads(raw)
        cover_b64 = data.get("cover_image_base64")
        if isinstance(cover_b64, str) and len(cover_b64) > _MAX_COVER_B64_LENGTH:
            cover_b64 = None
        cover_image = base64.b64decode(cover_b64) if cover_b64 else None
        if cover_image:
            # Remet aux normes actuelles une couverture provenant d'une fiche
            # plus ancienne ou générée avant l'introduction de la réduction
            # automatique (pas d'effet si elle est déjà assez légère). Reste
            # en mémoire uniquement : ne réécrit pas le fichier source, une
            # simple lecture ne doit pas modifier le fichier sur disque.
            cover_image = shrink_cover_image(cover_image)
        return BookReport(
            book_title=data["book_title"],
            author=data["author"],
            summary_text=data["summary_text"],
            # absent des fiches sauvegardées avant l'ajout du résumé détaillé (format v1)
            detailed_summary_text=data.get("detailed_summary_text", ""),
            characters=[
                Character(name=c["name"], description=c["description"])
                for c in data.get("characters", [])
            ],
            analysis_text=data.get("analysis_text", ""),
            cover_image=cover_image,
            # absent des fiches sauvegardées avant l'ajout de la mention de transparence IA (format v3)
            ai_model=data.get("ai_model", ""),
        )

    def ensure_ai_model_mentioned(self) -> bool:
        """Renseigne ai_model avec une mention générique
        (book_report.legacy_ai_model) si vide : appelée lors de la migration
        d'une fiche .distillat.json vers .dstl (voir
        main_window._migrate_legacy_report()/_offer_bulk_migration()), pour
        que toute fiche produite par Distillat porte une mention de son
        origine IA une fois migrée, même une fiche générée avant l'ajout de
        ce champ (où le modèle exact n'a jamais été enregistré). Retourne
        True si le champ vient d'être renseigné (donc si la fiche doit être
        réenregistrée), False s'il l'était déjà."""
        if self.ai_model:
            return False
        self.ai_model = tr("book_report.legacy_ai_model")
        return True

    def save(self, path: Path) -> None:
        """Écriture atomique : un plantage ou une coupure pendant
        l'enregistrement laisse intacte la fiche déjà présente sous ce nom."""
        config.atomic_write_text(path, self.to_json())

    @staticmethod
    def load(path: Path) -> "BookReport":
        return BookReport.from_json(path.read_text(encoding="utf-8"))

    def suggested_filename(self, source_stem: str | None = None) -> str:
        """Nom de fichier suggéré pour la sauvegarde JSON. Basé sur le nom du
        fichier source (EPUB/PDF, sans extension) quand il est connu, sinon
        replié sur le titre du livre (ex: fiche rechargée depuis un JSON)."""
        base = source_stem or self.book_title
        return f"{sanitize_filename(base)}.dstl"
