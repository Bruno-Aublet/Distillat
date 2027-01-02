"""Lecture d'un fichier EPUB complet, fabriqué pour chaque test."""
import io
import zipfile

from tests.support import DistillatTestCase

from PIL import Image

from app import epub_parser
from app.epub_parser import parse_epub
from app.i18n import tr

_CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>
<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>"""
_TYPES = {"xhtml": "application/xhtml+xml", "png": "image/png", "ncx": "application/x-dtbncx+xml"}


def _page(body):
    return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>'


def _image(color):
    buffer = io.BytesIO()
    Image.new("RGB", (40, 60), color).save(buffer, "PNG")
    return buffer.getvalue()


class EpubTests(DistillatTestCase):
    def epub(self, files, toc=(("Un", "a.xhtml"),), metadata="<dc:title>Titre</dc:title><dc:creator>Autrice</dc:creator>", missing=()):
        """`files` : {nom: contenu}, dans l'ordre de lecture. `toc` : couples
        (titre, nom). `missing` : fichiers annoncés mais absents."""
        points = "".join(
            f'<navPoint id="n{i}" playOrder="{i}"><navLabel><text>{title}</text></navLabel>'
            f'<content src="{name}"/></navPoint>'
            for i, (title, name) in enumerate(toc, start=1)
        )
        files = {
            **files,
            "toc.ncx": '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/>'
            f"<docTitle><text>t</text></docTitle><navMap>{points}</navMap></ncx>",
        }
        names = list(files) + list(missing)
        ids = {name: name.replace("/", "_").replace(".", "_") for name in names}
        manifest = "".join(
            f'<item id="{ids[name]}" href="{name}" media-type="{_TYPES[name.rsplit(".", 1)[1]]}"'
            + (' properties="nav"/>' if name == "nav.xhtml" else "/>")
            for name in names
        )
        spine = "".join(f'<itemref idref="{ids[name]}"/>' for name in names if name.endswith(".xhtml"))
        path = self.work_dir / "livre.epub"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr("META-INF/container.xml", _CONTAINER)
            archive.writestr(
                "OEBPS/content.opf",
                '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="i">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="i">x</dc:identifier>'
                f'{metadata}</metadata><manifest>{manifest}</manifest><spine toc="toc_ncx">{spine}</spine></package>',
            )
            for name, content in files.items():
                archive.writestr(f"OEBPS/{name}", content)
        return str(path)

    def test_chapters_follow_the_reading_order(self):
        nav = '<nav epub:type="toc" xmlns:epub="http://www.idpf.org/2007/ops"><ol><li>Sommaire</li></ol></nav>'
        book = parse_epub(
            self.epub(
                {
                    "nav.xhtml": _page(nav),
                    "b.xhtml": _page("<style>p{}</style><script>x()</script><p>Premier texte</p><p>Suite</p>"),
                    "vide.xhtml": _page("<p> </p>"),
                    "a.xhtml": _page("<p>Deuxième</p>"),
                    "c.xhtml": _page("<p>Sans titre</p>"),
                },
                toc=(("Chapitre Deux", "a.xhtml#debut"), ("Chapitre Un", "b.xhtml")),
            )
        )
        self.assertEqual((book.book_title, book.author), ("Titre", "Autrice"))
        self.assertEqual([chapter.text for chapter in book.chapters], ["Premier texte\nSuite", "Deuxième", "Sans titre"])
        self.assertEqual([chapter.title for chapter in book.chapters[:2]], ["Chapitre Un", "Chapitre Deux"])
        fallback = tr("epub_parser.fallback_chapter_title", index="#").split("#")[0]
        self.assertTrue(book.chapters[2].title.startswith(fallback))
        self.assertTrue(book.full_text.startswith("## Chapitre Un\n\nPremier"))

    def test_missing_title_and_author(self):
        book = parse_epub(self.epub({"a.xhtml": _page("<p>x</p>")}, metadata=""))
        self.assertEqual(
            (book.book_title, book.author), ("livre", tr("book_parsers.unknown_author"))
        )

    def test_title_and_authors_are_read_from_the_metadata(self):
        cases = (
            ("<dc:title/><dc:creator> </dc:creator>", ("livre", "Auteur inconnu")),
            ("<dc:title>T</dc:title><dc:creator>A</dc:creator><dc:creator>B</dc:creator>", ("T", "A, B")),
            (
                '<dc:title>T</dc:title><dc:creator xmlns:opf="http://www.idpf.org/2007/opf" opf:role="aut">A</dc:creator>'
                '<dc:creator xmlns:opf="http://www.idpf.org/2007/opf" opf:role="trl">B</dc:creator>',
                ("T", "A"),
            ),
            (
                '<dc:title>T</dc:title><dc:creator id="a">A</dc:creator><dc:creator id="b">B</dc:creator>'
                '<meta refines="#b" property="role" scheme="marc:relators">ill</meta>',
                ("T", "A"),
            ),
            (
                '<dc:title>T</dc:title><dc:creator id="b">B</dc:creator><meta refines="#b" property="role">edt</meta>',
                ("T", "B"),
            ),
        )
        for metadata, expected in cases:
            with self.subTest(metadata):
                book = parse_epub(self.epub({"a.xhtml": _page("<p>x</p>")}, metadata=metadata))
                self.assertEqual((book.book_title, book.author), expected)

    def test_empty_table_of_contents(self):
        book = parse_epub(self.epub({"a.xhtml": _page("<p>x</p>")}, toc=()))
        self.assertEqual(book.chapters[0].text, "x")

    def test_text_outside_any_paragraph(self):
        book = parse_epub(self.epub({"a.xhtml": _page("Début<br/>suite")}))
        self.assertEqual(book.chapters[0].text, "Début\nsuite")

    def test_accents_whatever_the_encoding(self):
        page = _page("<p>Été à Noël</p>")
        for encoding, declaration in (
            ("utf-8", ""),
            ("utf-8-sig", ""),
            ("latin-1", '<?xml version="1.0" encoding="iso-8859-1"?>'),
            ("utf-16", '<?xml version="1.0" encoding="utf-16"?>'),
        ):
            with self.subTest(encoding):
                book = parse_epub(self.epub({"a.xhtml": (declaration + page).encode(encoding)}))
                self.assertEqual(book.chapters[0].text, "Été à Noël")

    def cover_color(self, files, metadata=""):
        cover = parse_epub(self.epub(files, metadata=metadata)).cover_image
        if cover is None:
            return None
        red, _, blue = Image.open(io.BytesIO(cover)).convert("RGB").getpixel((20, 30))
        return "rouge" if red > blue else "bleu"

    def test_cover_search(self):
        text, red, blue = _page("<p>x</p>"), _image("red"), _image("blue")
        for name, files in (
            ("nom cover", {"a.xhtml": text, "autre.png": blue, "Cover1.png": red}),
            ("nom fc", {"a.xhtml": text, "rc_750.png": blue, "fc_750.png": red}),
            (
                "page de couverture",
                {
                    "a.xhtml": _page('<img src="b.png"/>x'),
                    "t/cover.xhtml": _page('<img src="../i/r.png"/>'),
                    "b.png": blue,
                    "i/r.png": red,
                },
            ),
            ("première page", {"a.xhtml": _page('<p>x</p><img src="r.png"/>'), "b.png": blue, "r.png": red}),
        ):
            with self.subTest(name):
                self.assertEqual(self.cover_color(files), "rouge")

    def test_cover_named_in_the_metadata(self):
        files = {"a.xhtml": _page("<p>x</p>"), "b.png": _image("blue"), "i.png": _image("red")}
        self.assertEqual(self.cover_color(files, '<meta name="cover" content="i_png"/>'), "rouge")

    def test_metadata_naming_a_page_instead_of_an_image(self):
        files = {"a.xhtml": _page("<p>x</p>"), "b.png": _image("blue"), "cover.png": _image("red")}
        self.assertEqual(self.cover_color(files, '<meta name="cover" content="a_xhtml"/>'), "rouge")

    def test_book_without_cover(self):
        self.assertIsNone(self.cover_color({"a.xhtml": _page("<p>x</p>"), "carte.png": _image("red")}))

    def test_unreadable_books_give_a_clear_message(self):
        with self.assertRaises(ValueError) as caught:
            parse_epub(self.epub({"a.xhtml": _page("<p>x</p>")}, missing=["perdu.xhtml"]))
        self.assertEqual(str(caught.exception), tr("epub_parser.corrupted_archive"))
        with self.assertRaises(ValueError) as caught:
            parse_epub(self.epub({"a.xhtml": _page("<p> </p>")}))
        self.assertEqual(str(caught.exception), tr("epub_parser.no_text_extracted"))

    def test_oversized_archive_is_refused(self):
        path = self.epub({"a.xhtml": _page("<p>" + "x" * 5000 + "</p>")})
        parse_epub(path)
        self.patch(epub_parser, "_MAX_UNCOMPRESSED_EPUB_BYTES", 4000)
        with self.assertRaises(ValueError):
            parse_epub(path)
