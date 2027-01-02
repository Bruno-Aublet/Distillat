"""Export de la fiche de livre en PDF via ReportLab (pur pip, aucune
dépendance système - contrairement à WeasyPrint qui exige Pango/GTK).

Dépendances : pip install reportlab pikepdf
"""
import io
import math
import os

import pikepdf
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Flowable,
    HRFlowable,
    Image as RLImage,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from xml.sax.saxutils import escape

from app.book_report import BookReport
from app.i18n import tr
from app.series_recap import SeriesRecap

INK = colors.HexColor("#201E1C")
INK_MUTED = colors.HexColor("#6E6A66")
NAVY = colors.HexColor("#16283F")
GOLD = colors.HexColor("#B8863B")
NUMBER_RED = colors.HexColor("#D90000")
CREAM = colors.HexColor("#F4EFE6")
HAIRLINE = colors.HexColor("#E1DAD0")

MARGIN_LEFT = 3 * cm
MARGIN_RIGHT = 3 * cm
MARGIN_TOP = 2.3 * cm
MARGIN_BOTTOM = 2.6 * cm
CONTENT_WIDTH = A4[0] - MARGIN_LEFT - MARGIN_RIGHT
# Largeur réelle du texte : le Frame de SimpleDocTemplate ajoute 6pt de
# padding interne de chaque côté.
TEXT_WIDTH = CONTENT_WIDTH - 12
# Hauteur utile d'une page, même padding de 6pt en haut et en bas.
_PAGE_TEXT_HEIGHT = A4[1] - MARGIN_TOP - MARGIN_BOTTOM - 12


def _register_fonts() -> tuple[str, str, str, str]:
    """Tente d'enregistrer Georgia depuis les emplacements habituels de l'OS ;
    retombe sur Times (embarqué dans ReportLab) sinon.
    Retourne (normal, gras, italique, gras-italique)."""
    candidates = {
        "georgia.ttf": ("Georgia", "georgiab.ttf", "georgiai.ttf", "georgiaz.ttf"),
    }
    search_dirs = [
        "C:/Windows/Fonts",
        "/Library/Fonts",
        "/System/Library/Fonts/Supplemental",
        os.path.expanduser("~/Library/Fonts"),
        "/usr/share/fonts/truetype/msttcorefonts",
    ]
    for regular, (family, bold, italic, bold_italic) in candidates.items():
        for directory in search_dirs:
            path = os.path.join(directory, regular)
            if os.path.exists(path):
                try:
                    pdfmetrics.registerFont(TTFont(family, path))
                    names = [family, family, family, family]
                    for suffix, filename, index in (
                        ("-Bold", bold, 1),
                        ("-Italic", italic, 2),
                        ("-BoldItalic", bold_italic, 3),
                    ):
                        variant_path = os.path.join(directory, filename)
                        if os.path.exists(variant_path):
                            pdfmetrics.registerFont(TTFont(family + suffix, variant_path))
                            names[index] = family + suffix
                    pdfmetrics.registerFontFamily(
                        family, normal=names[0], bold=names[1],
                        italic=names[2], boldItalic=names[3],
                    )
                    return tuple(names)
                except Exception:  # noqa: BLE001
                    break
    return ("Times-Roman", "Times-Bold", "Times-Italic", "Times-BoldItalic")


FONT, FONT_BOLD, FONT_ITALIC, FONT_BOLD_ITALIC = _register_fonts()


def _styles() -> dict[str, ParagraphStyle]:
    base = dict(fontName=FONT, fontSize=11, leading=11 * 1.35, textColor=INK)
    return {
        "body": ParagraphStyle("body", alignment=TA_JUSTIFY, spaceAfter=8, **base),
        "body_indent": ParagraphStyle(
            "body_indent", alignment=TA_JUSTIFY, spaceAfter=8, firstLineIndent=0.5 * cm, **base
        ),
        "title": ParagraphStyle(
            "title", fontName=FONT_BOLD, fontSize=26, leading=30,
            alignment=TA_CENTER, textColor=INK, spaceAfter=6,
        ),
        "author": ParagraphStyle(
            "author", fontName=FONT_ITALIC, fontSize=13, leading=16,
            alignment=TA_CENTER, textColor=GOLD, spaceAfter=12,
        ),
        "series_book": ParagraphStyle("series_book", spaceAfter=3, **base),
        "tag": ParagraphStyle(
            "tag", fontName=FONT_BOLD, fontSize=11, leading=14,
            textColor=CREAM, alignment=TA_LEFT,
        ),
        "h3": ParagraphStyle(
            "h3", fontName=FONT_BOLD_ITALIC, fontSize=12.5, leading=15,
            textColor=NAVY, spaceBefore=12, spaceAfter=5, keepWithNext=True,
        ),
        "h4": ParagraphStyle(
            "h4", fontName=FONT_BOLD_ITALIC, fontSize=12, leading=14,
            textColor=NAVY, spaceBefore=10, spaceAfter=4, keepWithNext=True,
        ),
        "char_name": ParagraphStyle(
            "char_name", fontName=FONT_BOLD, fontSize=12.5, leading=15,
            textColor=NAVY, spaceAfter=3,
        ),
        "char_body": ParagraphStyle(
            "char_body", fontName=FONT, fontSize=10.5, leading=10.5 * 1.3,
            textColor=INK, alignment=TA_JUSTIFY,
        ),
        "muted": ParagraphStyle(
            "muted", fontName=FONT_ITALIC, fontSize=11, leading=15, textColor=INK_MUTED
        ),
        "dropcap": ParagraphStyle(
            "dropcap", fontName=FONT_BOLD, fontSize=30, leading=30, textColor=NAVY
        ),
    }


STYLES = _styles()


class _TagHeading(Flowable):
    """Bandeau bleu marine ajusté à la largeur du texte, avec l'espacement
    de lettres dessiné directement (Paragraph ne gère ni l'un ni l'autre :
    le tableau prenait toute la largeur et l'espace fine U+2009 n'existe pas
    dans toutes les polices, d'où les mots collés)."""

    CHAR_SPACE = 1.5
    PAD_X = 10
    HEIGHT = 24

    def __init__(self, text: str):
        super().__init__()
        self.text = text.upper()
        text_width = pdfmetrics.stringWidth(self.text, FONT_BOLD, 11)
        self.width = text_width + self.CHAR_SPACE * len(self.text) + 2 * self.PAD_X
        self.height = self.HEIGHT

    def wrap(self, available_width, available_height):
        return self.width, self.height

    def draw(self):
        self.canv.setFillColor(NAVY)
        self.canv.rect(0, 0, self.width, self.height, stroke=0, fill=1)
        self.canv.setFillColor(CREAM)
        self.canv.setFont(FONT_BOLD, 11)
        # Espacement de lettres dessiné caractère par caractère (setCharSpace
        # n'existe pas sur toutes les versions de ReportLab).
        x = self.PAD_X
        for char in self.text:
            self.canv.drawString(x, 7.5, char)
            x += pdfmetrics.stringWidth(char, FONT_BOLD, 11) + self.CHAR_SPACE


def _tag_heading(title: str) -> list:
    rule = HRFlowable(width="100%", thickness=2, color=GOLD, spaceBefore=5, spaceAfter=12)
    return [_TagHeading(title), rule]


def _split_for_lines(text: str, available_width: float, max_lines: int) -> tuple[str, str]:
    """Découpe `text` au mot près : la 1re partie tient dans `max_lines`
    lignes de largeur `available_width` (police du corps de texte)."""
    words = text.split()
    space_width = pdfmetrics.stringWidth(" ", FONT, 11)
    line = 0
    line_width = 0.0
    for index, word in enumerate(words):
        word_width = pdfmetrics.stringWidth(word, FONT, 11)
        needed = word_width if line_width == 0 else line_width + space_width + word_width
        if needed > available_width:
            line += 1
            if line >= max_lines:
                return " ".join(words[:index]), " ".join(words[index:])
            line_width = word_width
        else:
            line_width = needed
    return text, ""


class _DropCapBlock(Flowable):
    """Lettrine + les deux premières lignes du paragraphe, dessinées
    entièrement à la main : la justification est calculée mot à mot sur la
    largeur réelle, ce que le découpage approximatif + re-césure de Paragraph
    ne garantissait pas (mots débordant dans la marge, 2e ligne trop courte)."""

    GAP = 9  # espace entre la lettre et le texte

    def __init__(self, letter: str, line1: list, line2: list, justify_last: bool):
        super().__init__()
        self.letter = letter
        self.lines = [line1, line2]
        self.justify_last = justify_last
        self.leading = STYLES["body"].leading
        self.height = 2 * self.leading
        self.width = TEXT_WIDTH
        self.text_x = pdfmetrics.stringWidth(letter, FONT_BOLD, 33) + self.GAP

    def wrap(self, available_width, available_height):
        # Se caler sur la largeur réelle du cadre (justification exacte).
        self.width = available_width
        return self.width, self.height

    def _draw_line(self, words: list, y: float, justify: bool) -> None:
        available = self.width - self.text_x
        space_width = pdfmetrics.stringWidth(" ", FONT, 11)
        widths = [pdfmetrics.stringWidth(word, FONT, 11) for word in words]
        if justify and len(words) > 1:
            gap = (available - sum(widths)) / (len(words) - 1)
        else:
            gap = space_width
        x = self.text_x
        for word, word_width in zip(words, widths):
            self.canv.drawString(x, y, word)
            x += word_width + gap

    def draw(self):
        self.canv.setFillColor(NAVY)
        self.canv.setFont(FONT_BOLD, 33)
        self.canv.drawString(0, 4, self.letter)
        self.canv.setFillColor(INK)
        self.canv.setFont(FONT, 11)
        baseline1 = self.height - 11
        self._draw_line(self.lines[0], baseline1, justify=True)
        if self.lines[1]:
            self._draw_line(self.lines[1], baseline1 - self.leading, justify=self.justify_last)


def _dropcap_flowables(text: str) -> list:
    """Lettrine : la grande lettre et les 2 premières lignes dessinées à la
    main, le reste du paragraphe reprend pleine largeur."""
    letter = text[0]
    text_x = pdfmetrics.stringWidth(letter, FONT_BOLD, 33) + _DropCapBlock.GAP
    available = TEXT_WIDTH - text_x
    line1_text, rest = _split_for_lines(text[1:].strip(), available, 1)
    line2_text, below = _split_for_lines(rest, available, 1) if rest else ("", "")
    block = _DropCapBlock(
        letter, line1_text.split(), line2_text.split(), justify_last=bool(below)
    )
    flowables = [block, Spacer(1, 3)]
    if below:
        flowables.append(Paragraph(escape(below), STYLES["body"]))
    else:
        flowables.append(Spacer(1, 5))
    return flowables


def _body_flowables(text: str) -> list:
    flowables = []
    lead_used = False
    just_after_heading = True
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("### "):
            flowables.append(Paragraph(escape(line[4:].strip()), STYLES["h4"]))
            just_after_heading = True
        elif line.startswith("## ") or line.startswith("# "):
            content = line[3:].strip() if line.startswith("## ") else line[2:].strip()
            flowables.append(Paragraph(escape(content), STYLES["h3"]))
            just_after_heading = True
        else:
            if not lead_used and len(line) > 1:
                lead_used = True
                flowables.extend(_dropcap_flowables(line))
            else:
                flowables.append(Paragraph(escape(line), STYLES["body_indent"]))
            just_after_heading = False
    return flowables


def _description_parts(text: str) -> list:
    """Description d'un personnage, en un seul paragraphe sauf si elle dépasse
    une page : une ligne de tableau plus haute qu'une page ferait échouer tout
    l'export (LayoutError). Elle est alors découpée en morceaux de quelques
    lignes, un par ligne de tableau, entre lesquels le tableau peut changer de
    page. Ne pas utiliser l'option splitInRow de Table à la place : elle boucle
    sans fin sur certaines longueurs (reportlab 5.0.0, 2026-12-15)."""
    width = TEXT_WIDTH - 10  # LEFTPADDING du tableau
    rest = Paragraph(escape(text), STYLES["char_body"])
    if rest.wrap(width, _PAGE_TEXT_HEIGHT)[1] <= _PAGE_TEXT_HEIGHT:
        return [rest]
    parts = []
    chunk_height = 4 * STYLES["char_body"].leading + 1
    while rest is not None:
        pieces = rest.split(width, chunk_height)
        if len(pieces) < 2:
            parts.append(rest)
            break
        parts.append(pieces[0])
        rest = pieces[1]
    return parts


def _character_flowables(result: BookReport | SeriesRecap) -> list:
    if not result.characters:
        return [Paragraph(tr("main_window.no_characters"), STYLES["muted"])]
    flowables = []
    for index, character in enumerate(result.characters):
        if index > 0:
            flowables.append(
                HRFlowable(width="100%", thickness=0.5, color=HAIRLINE, spaceBefore=2, spaceAfter=10)
            )
        block = Table(
            [[
                Paragraph(escape(character.name), STYLES["char_name"]),
            ], *([part] for part in _description_parts(character.description))],
            colWidths=[TEXT_WIDTH],
            style=TableStyle([
                ("LINEBEFORE", (0, 0), (0, -1), 2.5, GOLD),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (0, 0), 3),
                ("BOTTOMPADDING", (0, 1), (0, -1), 0),
            ]),
            hAlign="LEFT",
        )
        block.keepWithNext = False
        flowables.append(block)
        flowables.append(Spacer(1, 10))
    return flowables


def _shorten_to_width(text: str, font: str, size: float, max_width: float) -> str:
    """Raccourcit le texte, terminé par "...", s'il dépasse la largeur donnée."""
    if pdfmetrics.stringWidth(text, font, size) <= max_width:
        return text
    while text and pdfmetrics.stringWidth(text + "...", font, size) > max_width:
        text = text[:-1].rstrip()
    return text + "..."


def _footer_factory(book_title: str, ai_model: str):
    # 1 cm réservé au numéro de page, à droite.
    short_title = _shorten_to_width(book_title, FONT_ITALIC, 8.5, CONTENT_WIDTH - 1 * cm)

    def _footer(canvas, doc):
        canvas.saveState()
        y = MARGIN_BOTTOM - 0.9 * cm
        canvas.setStrokeColor(HAIRLINE)
        canvas.setLineWidth(0.5)
        canvas.line(MARGIN_LEFT, y + 12, A4[0] - MARGIN_RIGHT, y + 12)
        canvas.setFont(FONT_ITALIC, 8.5)
        canvas.setFillColor(INK_MUTED)
        canvas.drawString(MARGIN_LEFT, y, short_title)
        canvas.setFont(FONT, 8.5)
        canvas.drawRightString(A4[0] - MARGIN_RIGHT, y, str(canvas.getPageNumber()))
        # Mention visuelle discrète (en plus des métadonnées non affichées
        # ci-dessous) signalant l'origine IA du contenu, sous la ligne de
        # séparation existante. Affichée même si ai_model est vide (fiche
        # résiduelle jamais passée par la migration qui le renseigne
        # normalement) : un PDF exporté par Distillat porte toujours cette
        # mention, avec le nom du modèle si connu.
        canvas.setFont(FONT_ITALIC, 6.5)
        canvas.setFillColor(INK_MUTED)
        footer_text = (
            tr("pdf_export.ai_generated_footer", model=ai_model)
            if ai_model
            else tr("pdf_export.ai_generated_footer_unknown_model")
        )
        canvas.drawCentredString(A4[0] / 2, y - 10, footer_text)
        canvas.restoreState()
    return _footer


class _CoverGrid(Flowable):
    """Toutes les couvertures d'une série, numérotées en rouge, sur autant de
    colonnes qu'il en faut pour tenir dans `max_height`."""

    GAP = 8
    RATIO = 1.5  # hauteur d'une couverture pour une largeur de 1

    def __init__(self, covers: list, max_height: float):
        super().__init__()
        self.covers = covers
        self.width = TEXT_WIDTH
        self.columns = 0
        while True:
            self.columns += 1
            self.cell_width = min(4 * cm, (TEXT_WIDTH - (self.columns - 1) * self.GAP) / self.columns)
            self.cell_height = self.cell_width * self.RATIO
            rows = math.ceil(len(covers) / self.columns)
            self.height = rows * self.cell_height + (rows - 1) * self.GAP
            if self.height <= max_height:
                break

    def wrap(self, available_width, available_height):
        return self.width, self.height

    def draw(self):
        for start in range(0, len(self.covers), self.columns):
            row = self.covers[start:start + self.columns]
            used = len(row) * self.cell_width + (len(row) - 1) * self.GAP
            x = (self.width - used) / 2
            y = self.height - (start // self.columns) * (self.cell_height + self.GAP) - self.cell_height
            for offset, cover in enumerate(row):
                self._draw_cover(cover, x, y, start + offset + 1)
                x += self.cell_width + self.GAP

    def _draw_cover(self, cover: bytes | None, x: float, y: float, number: int) -> None:
        width, height = self.cell_width, self.cell_height
        image = None
        if cover:
            try:
                image = ImageReader(io.BytesIO(cover))
                image_width, image_height = image.getSize()
                scale = min(width / image_width, height / image_height)
                x, y = x + (width - image_width * scale) / 2, y + (height - image_height * scale) / 2
                width, height = image_width * scale, image_height * scale
                self.canv.drawImage(image, x, y, width, height)
            except Exception:  # noqa: BLE001 - une couverture illisible ne bloque pas l'export
                image = None
        if image is None:
            self.canv.setFillColor(HAIRLINE)
            self.canv.rect(x, y, width, height, stroke=0, fill=1)
        self.canv.setStrokeColor(INK_MUTED)
        self.canv.setLineWidth(0.5)
        self.canv.rect(x, y, width, height, stroke=1, fill=0)
        # Contour blanc dessous : lisible sur une couverture rouge ou sombre.
        size = self.cell_height * 0.22
        left, base = x + size * 0.2, y + height - size * 0.95
        for mode, color in ((1, colors.white), (0, NUMBER_RED)):
            # Un nouveau texte n'annule pas le mode du précédent : sans ceci, le
            # second passage redessinerait le contour, en rouge.
            self.canv.saveState()
            text = self.canv.beginText(left, base)
            text.setFont("Helvetica-Bold", size)
            text.setTextRenderMode(mode)
            self.canv.setLineWidth(size * 0.16)
            self.canv.setLineJoin(1)
            text.setStrokeColor(color)
            text.setFillColor(color)
            text.textOut(str(number))
            self.canv.drawText(text)
            self.canv.restoreState()


def export_series_recap_to_pdf(result: SeriesRecap, output_path: str) -> None:
    story = [
        Paragraph(escape(result.series_name), STYLES["title"]),
        Paragraph(escape(tr("series.recap_name")), STYLES["author"]),
        HRFlowable(width=2.2 * cm, thickness=2, color=GOLD, spaceBefore=0, spaceAfter=14, hAlign="CENTER"),
    ]
    if result.books:
        story += [_CoverGrid([book.cover_image for book in result.books], 12 * cm), Spacer(1, 14)]
    for number, book in enumerate(result.books, start=1):
        line = f"{number}. {book.title}" + (f" - {book.author}" if book.author else "")
        story.append(Paragraph(escape(line), STYLES["series_book"]))
    for tab, text in (
        ("essentials", result.essentials_text),
        ("story", result.story_text),
        ("characters", None),
        ("open_threads", result.open_threads_text),
        ("analysis", result.analysis_text),
    ):
        story.append(PageBreak())
        story.extend(_tag_heading(tr(f"series.tab_{tab}")))
        story.extend(_character_flowables(result) if text is None else _body_flowables(text))
    _build_pdf(story, output_path, result.series_name, result.authors(), result.ai_model)


def _build_pdf(story: list, output_path: str, title: str, author: str, ai_model: str) -> None:
    document = SimpleDocTemplate(
        output_path,
        pagesize=A4,
        leftMargin=MARGIN_LEFT,
        rightMargin=MARGIN_RIGHT,
        topMargin=MARGIN_TOP,
        bottomMargin=MARGIN_BOTTOM,
        title=title,
        author=author,
        # Mention de transparence sur l'origine IA du contenu dans les
        # métadonnées du document (propriété standard /Keywords, jamais
        # affichée dans le contenu visible du PDF), consultable via les
        # propriétés du fichier dans un lecteur PDF. Absente si ai_model est
        # vide (fiche pour laquelle le modèle n'est pas connu).
        keywords=(
            tr("pdf_export.ai_generated_keywords", model=ai_model) if ai_model else ""
        ),
    )
    footer = _footer_factory(title, ai_model)
    document.build(story, onFirstPage=lambda c, d: None, onLaterPages=footer)

    # ReportLab n'écrit que le dictionnaire /Info classique (title=/author=/
    # keywords= ci-dessus), lisible par pypdf ou Adobe Acrobat mais jamais
    # affiché par l'onglet Détails de l'Explorateur Windows, qui ne lit que
    # les métadonnées XMP (bloc XML/RDF séparé). pikepdf rouvre ici le PDF
    # tout juste généré pour y ajouter ce bloc XMP en plus (le /Info n'est ni
    # retiré ni modifié), avec les mêmes valeurs, pour que Titre/Auteurs/Mots
    # clés apparaissent enfin dans Windows. Jamais de retouche d'un PDF déjà
    # remis à l'utilisateur : uniquement dans cette même passe d'export.
    try:
        with pikepdf.open(output_path, allow_overwriting_input=True) as pdf:
            with pdf.open_metadata() as meta:
                meta["dc:title"] = title
                meta["dc:creator"] = [author]
                if ai_model:
                    meta["pdf:Keywords"] = tr("pdf_export.ai_generated_keywords", model=ai_model)
            pdf.save(output_path)
    except Exception:  # noqa: BLE001 - le PDF de base (/Info correct) existe déjà, jamais bloquant
        pass


def export_book_report_to_pdf(result: BookReport, output_path: str) -> None:
    story = []

    if result.cover_image:
        try:
            image = RLImage(io.BytesIO(result.cover_image))
            ratio = image.imageHeight / image.imageWidth
            image.drawWidth = 6.2 * cm
            image.drawHeight = 6.2 * cm * ratio
            framed = Table(
                [[image]],
                style=TableStyle([
                    ("BOX", (0, 0), (0, 0), 2, GOLD),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]),
                hAlign="CENTER",
            )
            story.append(framed)
            story.append(Spacer(1, 16))
        except Exception:  # noqa: BLE001 - une couverture illisible ne bloque pas l'export
            pass

    story.append(Paragraph(escape(result.book_title), STYLES["title"]))
    story.append(Paragraph(escape(result.author), STYLES["author"]))
    story.append(
        HRFlowable(width=2.2 * cm, thickness=2, color=GOLD, spaceBefore=0, spaceAfter=14, hAlign="CENTER")
    )

    story.extend(_tag_heading(tr("pdf_export.summary_heading")))
    story.extend(_body_flowables(result.summary_text))

    if result.detailed_summary_text:
        story.append(PageBreak())
        story.extend(_tag_heading(tr("pdf_export.detailed_summary_heading")))
        story.extend(_body_flowables(result.detailed_summary_text))

    story.append(PageBreak())
    story.extend(_tag_heading(tr("pdf_export.characters_heading")))
    story.extend(_character_flowables(result))

    story.append(PageBreak())
    story.extend(_tag_heading(tr("pdf_export.analysis_heading")))
    story.extend(_body_flowables(result.analysis_text))

    _build_pdf(story, output_path, result.book_title, result.author, result.ai_model)
