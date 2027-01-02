"""Extraction du texte et de la table des matières d'un fichier EPUB."""
import posixpath
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import ebooklib
from bs4 import BeautifulSoup
from ebooklib import epub

from app.cover_image import shrink_cover_image
from app.i18n import tr, tr_in

# Taille décompressée totale maximale acceptée pour un EPUB (somme des tailles
# déclarées dans le répertoire central du zip) : très au-dessus de tout livre
# légitime, même abondamment illustré, mais borne un EPUB piégé ("bombe zip",
# minuscule sur disque mais gigantesque une fois décompressé) qui épuiserait
# sinon la mémoire, ebooklib chargeant tout le contenu en mémoire (audit de
# sécurité du 2026-07-22). Contrôle fiable : zipfile (utilisé par ebooklib)
# refuse de lire au-delà de la taille déclarée d'une entrée, une archive qui
# mentirait sur ses tailles ne peut donc pas contourner ce plafond.
_MAX_UNCOMPRESSED_EPUB_BYTES = 500 * 1024 * 1024


def _check_uncompressed_size(file_path: str) -> None:
    """Pré-contrôle avant de confier le fichier à ebooklib : lit uniquement le
    répertoire central du zip (aucune décompression, coût quasi nul) et refuse
    le fichier si le total décompressé déclaré dépasse le plafond. Un fichier
    illisible ou qui n'est pas un vrai zip est laissé passer tel quel :
    read_epub() lèvera alors sa propre erreur, comme avant l'ajout de ce
    contrôle."""
    try:
        with zipfile.ZipFile(file_path) as archive:
            total_bytes = sum(info.file_size for info in archive.infolist())
    except (OSError, zipfile.BadZipFile):
        return
    if total_bytes > _MAX_UNCOMPRESSED_EPUB_BYTES:
        raise ValueError(
            tr(
                "epub_parser.uncompressed_too_large",
                size_mb=total_bytes // (1024 * 1024),
                max_mb=_MAX_UNCOMPRESSED_EPUB_BYTES // (1024 * 1024),
            )
        )


@dataclass
class Chapter:
    title: str
    text: str = field(default="", repr=False)


@dataclass
class BookContent:
    book_title: str
    author: str
    full_text: str
    chapters: list[Chapter]
    cover_image: bytes | None = None


def _html_to_text(html_content: bytes | str) -> str:
    if isinstance(html_content, bytes):
        # UTF-8 d'abord : sans encodage déclaré, BeautifulSoup le devinerait,
        # parfois à tort. Sinon, il se fie à l'encodage déclaré par la page.
        try:
            html_content = html_content.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    soup = BeautifulSoup(html_content, "html.parser")
    for tag in soup(["script", "style"]) + soup.select("head > title"):
        tag.decompose()
    text = soup.get_text(separator="\n")
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    return "\n".join(lines)


def _get_title(book: epub.EpubBook) -> str | None:
    """Premier titre non vide (une balise présente mais vide vaut None)."""
    for value, _ in book.get_metadata("DC", "title"):
        if value and value.strip():
            return " ".join(value.split())
    return None


def _get_authors(book: epub.EpubBook) -> str | None:
    """Tous les auteurs, séparés par des virgules. Les personnes dont l'EPUB
    précise un autre rôle (traducteur, illustrateur...) sont écartées, sauf si
    aucun auteur ne reste (ex : recueil ne citant que son directeur)."""
    # EPUB 3 : le rôle est dans une balise <meta property="role"> à part, que
    # ebooklib range sous "meta" (voir _find_cover_image_bytes), ou sous None
    # selon la déclaration des espaces de noms.
    roles = {
        attributes.get("refines", "").lstrip("#"): (value or "").strip()
        for value, attributes in book.get_metadata("OPF", "meta") + book.get_metadata("OPF", None)
        if attributes.get("property") == "role"
    }
    creators: dict[str, bool] = {}  # nom -> auteur ou non
    for value, attributes in book.get_metadata("DC", "creator"):
        name = " ".join((value or "").split())
        if not name:
            continue
        # EPUB 2 : attribut opf:role.
        role = attributes.get(f"{{{epub.NAMESPACES['OPF']}}}role") or roles.get(attributes.get("id", ""))
        creators[name] = creators.get(name, False) or not role or role.lower() == "aut"
    authors = [name for name, is_author in creators.items() if is_author]
    return ", ".join(authors or creators) or None


def _first_image_in_document(book: epub.EpubBook, document: epub.EpubItem) -> bytes | None:
    """Cherche la première image (balise <img src="..."> ou <image href="...">
    SVG) référencée dans un document XHTML, et retourne son contenu. Le chemin
    trouvé dans le HTML est relatif au dossier du document lui-même (pas à la
    racine de l'EPUB ni à l'id du manifest), d'où la résolution via
    posixpath.normpath avant de chercher l'item correspondant."""
    soup = BeautifulSoup(document.get_content(), "html.parser")
    # html.parser garde le préfixe de l'attribut : xlink:href (SVG 1.1, forme
    # la plus courante dans les EPUB) est distinct de href (SVG 2).
    img_tag = (
        soup.find("img", src=True)
        or soup.find("image", href=True)
        or soup.find("image", attrs={"xlink:href": True})
    )
    if img_tag is None:
        return None

    src = img_tag.get("src") or img_tag.get("href") or img_tag.get("xlink:href")
    if not src or src.startswith(("http://", "https://", "data:")):
        return None

    doc_dir = posixpath.dirname(document.get_name())
    resolved_href = posixpath.normpath(posixpath.join(doc_dir, src))
    item = book.get_item_with_href(resolved_href)
    return item.get_content() if item is not None else None


def _find_cover_image_bytes(book: epub.EpubBook) -> bytes | None:
    """Cherche l'image de couverture : d'abord via le type ITEM_COVER, puis via
    la métadonnée <meta name="cover">, puis par convention de nom (fallbacks
    nécessaires car de nombreux EPUB ne taguent pas proprement leur couverture).
    Le repli "fc"/"front" (front cover) reconnaît une convention rencontrée sur
    des EPUB qui ne mentionnent jamais le mot "cover". Les deux derniers replis
    couvrent les EPUB sans aucune métadonnée ni nom de fichier exploitable :
    une page XHTML dédiée à la couverture (repérée par id/nom "cover", motif
    EPUB3 courant où l'image est encapsulée dans du XHTML plutôt que déclarée
    comme image nue) puis, à défaut, la première image de la première page du
    spine (comme le fait un lecteur EPUB : la couverture est presque toujours
    la première page visuelle du livre, même sans métadonnée)."""
    for item in book.get_items_of_type(ebooklib.ITEM_COVER):
        return item.get_content()

    # ebooklib range cette balise sous "meta" (et non "cover") dès que l'OPF
    # déclare son espace de noms, ce que font tous les EPUB normaux.
    for _, attributes in book.get_metadata("OPF", "meta") + book.get_metadata("OPF", "cover"):
        if attributes.get("name") == "cover" and attributes.get("content"):
            item = book.get_item_with_id(attributes["content"])
            # Désigne parfois à tort la page de couverture au lieu de l'image.
            if item is not None and item.get_type() == ebooklib.ITEM_IMAGE:
                return item.get_content()

    for item in book.get_items_of_type(ebooklib.ITEM_IMAGE):
        if "cover" in item.get_name().lower() or "cover" in (item.get_id() or "").lower():
            return item.get_content()

    for item in book.get_items_of_type(ebooklib.ITEM_IMAGE):
        stem = item.get_name().rsplit("/", 1)[-1].lower()
        item_id = (item.get_id() or "").lower()
        if stem.startswith("fc") or "front" in stem or "front" in item_id:
            return item.get_content()

    for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        stem = item.get_name().rsplit("/", 1)[-1].lower()
        item_id = (item.get_id() or "").lower()
        if "cover" in stem or "cover" in item_id:
            image_bytes = _first_image_in_document(book, item)
            if image_bytes is not None:
                return image_bytes

    for spine_id, _ in book.spine:
        item = book.get_item_with_id(spine_id)
        if item is None or item.get_type() != ebooklib.ITEM_DOCUMENT:
            continue
        if isinstance(item, epub.EpubNav) or "nav" in (item.properties or []):
            continue
        return _first_image_in_document(book, item)

    return None


def _get_cover_image(book: epub.EpubBook) -> bytes | None:
    raw_bytes = _find_cover_image_bytes(book)
    return shrink_cover_image(raw_bytes) if raw_bytes else None


def _build_toc_map(book: epub.EpubBook) -> dict[str, str]:
    """Associe le nom de fichier (href) au titre donné par la table des matières."""
    toc_map: dict[str, str] = {}

    def walk(items):
        for item in items:
            if isinstance(item, tuple):
                # (Section, [children]) ou (Link, [children])
                link_or_section, children = item
                if hasattr(link_or_section, "href"):
                    href = link_or_section.href.split("#")[0]
                    toc_map.setdefault(href, link_or_section.title)
                walk(children)
            elif isinstance(item, epub.Link):
                href = item.href.split("#")[0]
                toc_map.setdefault(href, item.title)

    # Table des matières vide : ebooklib renvoie un Link seul au lieu d'une liste.
    walk(book.toc if isinstance(book.toc, (list, tuple)) else [])
    return toc_map


def parse_epub(file_path: str, language: str | None = None) -> BookContent:
    """Parcourt l'EPUB dans l'ordre de lecture (spine) et découpe par chapitre
    en utilisant la table des matières quand elle est disponible. `language` :
    langue de la fiche, pour les titres de repli (None : celle de
    l'interface)."""
    _check_uncompressed_size(file_path)
    try:
        book = epub.read_epub(file_path, options={"ignore_ncx": False})
    except (zipfile.BadZipFile, KeyError) as exc:
        # ebooklib/zipfile lèvent une KeyError brute (ex: "There is no item
        # named '...' in the archive") quand le manifeste interne de l'EPUB
        # référence une ressource absente de l'archive : signe d'un EPUB
        # corrompu ou mal formé, pas d'un bug Distillat. On la remplace par un
        # message clair plutôt que de laisser remonter l'erreur technique
        # brute jusqu'à l'utilisateur.
        raise ValueError(tr("epub_parser.corrupted_archive")) from exc

    toc_map = _build_toc_map(book)

    doc_items = {item.get_name(): item for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT)}

    chapters: list[Chapter] = []
    full_text_parts: list[str] = []
    fallback_index = 1

    for spine_id, _ in book.spine:
        item = book.get_item_with_id(spine_id)
        if item is None or item.get_type() != ebooklib.ITEM_DOCUMENT:
            continue
        if isinstance(item, epub.EpubNav) or "nav" in (item.properties or []):
            continue

        # item.content (page d'origine) et non get_content(), qui la reconstruit
        # en perdant le texte placé avant la première balise de <body>.
        text = _html_to_text(item.content)
        if not text.strip():
            continue

        name = item.get_name()
        title = toc_map.get(name)
        if not title:
            title = tr_in(language, "epub_parser.fallback_chapter_title", index=fallback_index)
            fallback_index += 1

        chapters.append(Chapter(title=title, text=text))
        full_text_parts.append(f"## {title}\n\n{text}")

    if not chapters:
        raise ValueError(tr("epub_parser.no_text_extracted"))

    return BookContent(
        book_title=_get_title(book) or Path(file_path).stem,
        author=_get_authors(book) or tr_in(language, "book_parsers.unknown_author"),
        full_text="\n\n".join(full_text_parts),
        chapters=chapters,
        cover_image=_get_cover_image(book),
    )
