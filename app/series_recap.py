"""Récapitulatif de série : structure, fichier .dstl, et travail à faire pour
le générer. Il ne s'appuie que sur les fiches des livres, jamais sur les livres.

Le fichier porte une étiquette ("report_type") et aucune des clés obligatoires
d'une fiche : une ancienne version de Distillat affiche donc une erreur, plutôt
qu'une fiche à moitié vide qu'elle écraserait à la sauvegarde."""
import base64
import hashlib
import io
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

from app import config
from app.book_report import MAX_COVER_B64_LENGTH, BookReport, Character, sanitize_filename
from app.i18n import tr

REPORT_TYPE = "series_recap"
_FILE_FORMAT_VERSION = 4
# Gemini ne peut pas écrire assez long pour davantage de livres à la fois.
MAX_BOOKS_PER_REQUEST = 10


def _encode(image: bytes | None) -> str | None:
    return base64.b64encode(image).decode("ascii") if image else None


def _decode(text: object) -> bytes | None:
    """Une couverture abîmée ou démesurée est simplement ignorée."""
    if not isinstance(text, str) or not text or len(text) > MAX_COVER_B64_LENGTH:
        return None
    try:
        return base64.b64decode(text)
    except ValueError:
        return None


@dataclass
class SeriesBook:
    """Livre d'une série. `filename` : nom du fichier de sa fiche, sans son
    dossier, qui peut contenir le nom de l'utilisateur de l'ordinateur."""

    title: str
    author: str
    filename: str = ""
    cover_image: bytes | None = None

    def to_dict(self) -> dict:
        # Surtout pas "cover_image_base64" : le gestionnaire de miniatures de
        # l'Explorateur prend la première image de ce nom, voir save().
        return {"title": self.title, "author": self.author, "filename": self.filename, "cover": _encode(self.cover_image)}

    @staticmethod
    def from_dict(data: dict) -> "SeriesBook":
        texts = (str(data.get(key) or "") for key in ("title", "author", "filename"))
        return SeriesBook(*texts, cover_image=_decode(data.get("cover")))


@dataclass
class SeriesRecap:
    series_name: str
    books: list[SeriesBook]
    essentials_text: str = ""
    story_text: str = ""
    characters: list[Character] = field(default_factory=list)
    open_threads_text: str = ""
    analysis_text: str = ""
    ai_model: str = ""
    # Jamais enregistrés dans le fichier, comme dans BookReport.
    extra_generated_text: str = ""
    missing_fields: list[str] = field(default_factory=list)
    # D'où vient un récapitulatif qui vient d'être généré (voir SeriesJob).
    group_id: int | None = None
    folder: str = ""
    previous_path: str = ""

    def to_json(self) -> str:
        return json.dumps(self._to_dict(), ensure_ascii=False, indent=2)

    def _to_dict(self) -> dict:
        return {
            "format_version": _FILE_FORMAT_VERSION,
            "report_type": REPORT_TYPE,
            "series_name": self.series_name,
            "books": [book.to_dict() for book in self.books],
            "essentials_text": self.essentials_text,
            "story_text": self.story_text,
            "characters": [asdict(character) for character in self.characters],
            "open_threads_text": self.open_threads_text,
            "analysis_text": self.analysis_text,
            "ai_model": self.ai_model,
        }

    @staticmethod
    def from_dict(data: dict) -> "SeriesRecap":
        return SeriesRecap(
            series_name=data["series_name"],
            books=[SeriesBook.from_dict(book) for book in data["books"]],
            essentials_text=data["essentials_text"],
            story_text=data["story_text"],
            characters=[Character(c["name"], c["description"]) for c in data["characters"]],
            open_threads_text=data["open_threads_text"],
            analysis_text=data["analysis_text"],
            ai_model=data.get("ai_model", ""),
        )

    def save(self, path: Path) -> None:
        """Ajoute l'image affichée par l'Explorateur, jamais relue par Distillat :
        refaite à chaque sauvegarde."""
        thumbnail = _encode(thumbnail_image([book.cover_image for book in self.books]))
        data = {**self._to_dict(), "cover_image_base64": thumbnail}
        config.atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))

    def suggested_stem(self) -> str:
        return sanitize_filename(f"{self.series_name} - {tr('series.recap_name')}")

    def authors(self) -> str:
        return ", ".join(dict.fromkeys(book.author for book in self.books if book.author))


def is_series_data(data: object) -> bool:
    return isinstance(data, dict) and data.get("report_type") == REPORT_TYPE


def report_from_json(raw: str) -> BookReport | SeriesRecap:
    """Fiche d'un livre ou récapitulatif, selon l'étiquette du fichier."""
    data = json.loads(raw)
    return SeriesRecap.from_dict(data) if is_series_data(data) else BookReport.from_json(raw)


def load_report(path: str | Path) -> BookReport | SeriesRecap:
    return report_from_json(Path(path).read_text(encoding="utf-8"))


def is_series_file(path: str | Path) -> bool:
    try:
        return is_series_data(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False


def series_book_count(count: int) -> str:
    return tr("series.recap_of", count=count)


@dataclass
class JobBook(SeriesBook):
    """Livre à lire, avec une copie du texte de sa fiche : la génération peut
    reprendre même si la fiche a été modifiée ou déplacée depuis."""

    text: str = ""
    tokens: int = 0


@dataclass
class SeriesJob:
    """Tout ce qu'il faut pour générer un récapitulatif, et les réponses déjà
    reçues. Gardé tel quel dans l'état de reprise (voir generation_resume)."""

    series_name: str
    books: list[JobBook]
    batches: list[list[int]]  # positions des livres de chaque requête
    group_id: int | None = None  # groupe de la bibliothèque où le ranger
    folder: str = ""  # dossier proposé à la sauvegarde
    previous_path: str = ""  # récapitulatif que celui-ci met à jour
    parts: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        books = [{**book.to_dict(), "text": book.text, "tokens": book.tokens} for book in self.books]
        return {**self.__dict__, "books": books}

    @staticmethod
    def from_dict(data: dict) -> "SeriesJob":
        books = []
        for book in data["books"]:
            base = SeriesBook.from_dict(book)
            books.append(JobBook(**base.__dict__, text=book["text"], tokens=int(book["tokens"])))
        return SeriesJob(**{**data, "books": books})

    def compute_hash(self, language: str) -> str:
        """Le même travail relancé retrouve ainsi ses requêtes déjà faites."""
        content = json.dumps([language, self.series_name, [book.text for book in self.books]])
        return hashlib.sha256(content.encode("utf-8")).hexdigest()


def plan_batches(token_counts: list[int], max_tokens: int) -> list[list[int]]:
    """Répartit les fiches entre les requêtes, dans l'ordre : 10 au maximum, et
    pas plus que la taille permise. Une fiche n'est jamais coupée en deux."""
    batches: list[list[int]] = []
    size = 0
    for index, tokens in enumerate(token_counts):
        if not batches or len(batches[-1]) >= MAX_BOOKS_PER_REQUEST or size + tokens > max_tokens:
            batches.append([])
            size = 0
        batches[-1].append(index)
        size += tokens
    return batches


def request_count(batch_count: int) -> int:
    """Une requête d'assemblage s'ajoute dès qu'il y a plusieurs lectures."""
    return batch_count if batch_count <= 1 else batch_count + 1


def fan_image(covers: list[bytes | None], height: int = 400) -> bytes:
    """Trois premières couvertures en éventail, en PNG à fond transparent :
    image d'un récapitulatif dans la bibliothèque."""
    card_height = round(height * 0.86)
    card_width = round(card_height * 0.66)
    canvas = Image.new("RGBA", (round(height * 1.02), height), (0, 0, 0, 0))
    pivot = (canvas.width / 2, height * 1.25)
    covers = covers[:3]
    angles = {1: [0], 2: [0, 11], 3: [0, -11, 11]}.get(len(covers), [])
    # La première couverture, dessinée en dernier, reste entière devant.
    for cover, angle in reversed(list(zip(covers, angles))):
        card = None
        if cover:
            try:
                card = ImageOps.fit(Image.open(io.BytesIO(cover)).convert("RGB"), (card_width, card_height))
            except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
                pass
        card = ImageOps.expand(
            ImageOps.crop(card or Image.new("RGB", (card_width, card_height), "#dcdcdc"), 2), 2, "#4a3a28"
        )
        layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        layer.paste(card, ((canvas.width - card_width) // 2, height - card_height))
        canvas.alpha_composite(layer.rotate(-angle, Image.BICUBIC, center=pivot))
    canvas = canvas.crop(canvas.getbbox()) if canvas.getbbox() else canvas
    output = io.BytesIO()
    canvas.save(output, format="PNG", optimize=True)
    return output.getvalue()


def thumbnail_image(covers: list[bytes | None]) -> bytes:
    """Éventail et bandeau « SÉRIE », comme sur les étagères de la bibliothèque :
    miniature du fichier dans l'Explorateur Windows."""
    image = Image.open(io.BytesIO(fan_image(covers))).convert("RGBA")
    draw = ImageDraw.Draw(image)
    scale = image.width / 130  # largeur d'un livre sur l'étagère
    left, right = 4 * scale, image.width - 4 * scale
    bottom = image.height - 14 * scale
    top = bottom - 26 * scale
    draw.rectangle((left, top, right, bottom), fill="#d90000")
    text, spacing = tr("library.series_banner"), 2 * scale
    try:
        font = ImageFont.truetype("ariblk.ttf", round(17 * scale))
    except OSError:
        font = ImageFont.load_default(round(17 * scale))
    x = (left + right - sum(font.getlength(letter) + spacing for letter in text) + spacing) / 2
    for letter in text:
        # Aligné sur la ligne d'écriture, pour que l'accent ne décale rien.
        draw.text((x, (top + bottom) / 2 + 6 * scale), letter, font=font, fill="white", anchor="ls")
        x += font.getlength(letter) + spacing
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()
