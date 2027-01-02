"""Extraction du texte d'un fichier PDF."""
import io
from pathlib import Path

import pypdfium2 as pdfium
from pypdf import PdfReader
from pypdf.errors import FileNotDecryptedError

from app.cover_image import shrink_cover_image
from app.epub_parser import Chapter, BookContent
from app.i18n import tr, tr_in

PAGES_PER_CHAPTER = 20

# Largeur de rendu de la couverture : un peu au-dessus du MAX_WIDTH_PX de
# shrink_cover_image, qui la ramènera à sa taille de stockage définitive.
_COVER_RENDER_WIDTH_PX = 900


def extract_pdf_cover(file_path: str) -> bytes | None:
    """Rend la première page du PDF en image (via pypdfium2) pour servir de
    couverture, telle qu'elle s'afficherait à l'écran : fonctionne quel que
    soit son contenu (image pleine page, composition de plusieurs images,
    page de titre en texte...)."""
    document = None
    try:
        document = pdfium.PdfDocument(file_path)
        page = document[0]
        page_width, _ = page.get_size()
        scale = _COVER_RENDER_WIDTH_PX / page_width
        bitmap = page.render(scale=scale)
        pil_image = bitmap.to_pil()
        output = io.BytesIO()
        pil_image.convert("RGB").save(output, format="JPEG", quality=90)
        return shrink_cover_image(output.getvalue())
    except Exception:  # noqa: BLE001 - pas de couverture ne doit pas bloquer le parsing
        return None
    finally:
        # Sans fermeture explicite, pypdfium2 garde un verrou sur le fichier
        # (l'utilisateur ne pourrait plus le déplacer/supprimer tant que
        # l'application est ouverte).
        if document is not None:
            try:
                document.close()
            except Exception:  # noqa: BLE001
                pass


def parse_pdf(file_path: str, language: str | None = None) -> BookContent:
    """Extrait le texte d'un PDF page par page. Les PDF n'ayant pas de structure
    de chapitres fiable, le contenu est découpé en blocs de PAGES_PER_CHAPTER
    pages pour permettre le même traitement par lots que pour un EPUB volumineux.
    `language` : langue de la fiche, comme pour parse_epub()."""
    reader = PdfReader(file_path)

    try:
        extracted = [page.extract_text() or "" for page in reader.pages]
    except FileNotDecryptedError as exc:
        raise ValueError(tr("pdf_parser.password_protected")) from exc
    # Numéro réel conservé avec chaque page : les pages sans texte (images,
    # pages blanches) sont écartées sans décaler la numérotation des suivantes.
    pages_text = [(number, text) for number, text in enumerate(extracted, start=1) if text.strip()]

    if not pages_text:
        raise ValueError(tr("pdf_parser.no_text_extracted"))

    chapters: list[Chapter] = []
    for start in range(0, len(pages_text), PAGES_PER_CHAPTER):
        block = pages_text[start : start + PAGES_PER_CHAPTER]
        first_page = block[0][0]
        last_page = block[-1][0]
        title = (
            tr_in(language, "pdf_parser.page_range_title", first_page=first_page, last_page=last_page)
            if len(block) > 1
            else tr_in(language, "pdf_parser.single_page_title", page=first_page)
        )
        chapters.append(Chapter(title=title, text="\n\n".join(text for _, text in block)))

    full_text = "\n\n".join(f"## {chapter.title}\n\n{chapter.text}" for chapter in chapters)

    metadata = reader.metadata
    book_title = (metadata.title if metadata and metadata.title else None) or Path(file_path).stem
    author = (metadata.author if metadata and metadata.author else None) or tr_in(
        language, "book_parsers.unknown_author"
    )

    return BookContent(
        book_title=book_title,
        author=author,
        full_text=full_text,
        chapters=chapters,
        cover_image=extract_pdf_cover(file_path),
    )
