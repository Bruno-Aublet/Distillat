"""Miniatures des fiches dans l'Explorateur : la vraie DLL, appelée comme le
fait Windows mais sans l'enregistrer, puis son installation (Registre simulé)."""
import base64
import ctypes
import io
import json
import shutil
import winreg
from ctypes import wintypes
from unittest import mock

from tests.support import PROJECT_DIR, DistillatTestCase

from PIL import Image

from app import config
from app.series_recap import SeriesBook, SeriesRecap

DLL_PATH = PROJECT_DIR / "shell_thumbnail" / "bin" / "DistillatThumbs.dll"

_ole32 = ctypes.WinDLL("ole32")
_gdi32 = ctypes.WinDLL("gdi32")
_gdi32.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
_gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
_shlwapi = ctypes.WinDLL("shlwapi")
_shlwapi.SHCreateMemStream.restype = ctypes.c_void_p
_shlwapi.SHCreateMemStream.argtypes = [ctypes.c_char_p, wintypes.UINT]


class _Bitmap(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.LONG),
        ("width", wintypes.LONG),
        ("height", wintypes.LONG),
        ("row_bytes", wintypes.LONG),
        ("planes", wintypes.WORD),
        ("bits_per_pixel", wintypes.WORD),
        ("bits", ctypes.c_void_p),
    ]


def _guid(text):
    guid = (ctypes.c_byte * 16)()
    _ole32.CLSIDFromString(ctypes.c_wchar_p(text), guid)
    return guid


def _call(interface, index, *arguments):
    """Appelle la méthode numéro `index` d'une interface COM."""
    table = ctypes.cast(interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    types = [type(argument) if isinstance(argument, ctypes._SimpleCData) else ctypes.c_void_p for argument in arguments]
    method = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *types)(table[index])
    return method(interface, *arguments)


def thumbnail_size(content: bytes, size=256):
    """(largeur, hauteur) de la miniature produite par la DLL pour ce contenu
    de fiche, ou None si elle refuse d'en produire une."""
    library = ctypes.WinDLL(str(DLL_PATH))
    _ole32.CoInitialize(None)
    interfaces = []

    def obtain(call):
        pointer = ctypes.c_void_p()
        result = call(ctypes.byref(pointer))
        if result != 0:
            raise OSError(f"HRESULT 0x{result & 0xFFFFFFFF:08x}")
        interfaces.append(pointer)
        return pointer

    try:
        factory = obtain(
            lambda out: library.DllGetClassObject(
                _guid(config._THUMBNAIL_HANDLER_CLSID), _guid("{00000001-0000-0000-C000-000000000046}"), out
            )
        )
        with_stream = obtain(
            lambda out: _call(factory, 3, None, _guid("{b824b49d-22ac-4161-ac8a-9916e8fa3f7f}"), out)
        )
        provider = obtain(lambda out: _call(with_stream, 0, _guid(config._THUMBNAIL_PROVIDER_SHELLEX_ID), out))
        stream = ctypes.c_void_p(_shlwapi.SHCreateMemStream(content, len(content)))
        interfaces.append(stream)
        if _call(with_stream, 3, stream, wintypes.DWORD(0)) != 0:
            raise OSError("Initialize")
        handle, alpha = wintypes.HANDLE(), ctypes.c_int()
        if _call(provider, 3, wintypes.UINT(size), ctypes.byref(handle), ctypes.byref(alpha)) != 0:
            return None
        bitmap = _Bitmap()
        _gdi32.GetObjectW(handle, ctypes.sizeof(bitmap), ctypes.byref(bitmap))
        _gdi32.DeleteObject(handle)
        return bitmap.width, abs(bitmap.height)
    finally:
        for interface in reversed(interfaces):
            _call(interface, 2)  # Release
        _ole32.CoUninitialize()


def _cover(width, height, image_format="JPEG"):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buffer, image_format)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _report(cover, **fields):
    return json.dumps({**fields, "cover_image_base64": cover}, ensure_ascii=False).encode("utf-8")


class ThumbnailDllTests(DistillatTestCase):
    def test_series_recap_has_a_thumbnail(self):
        path = self.work_dir / "serie.dstl"
        cover = base64.b64decode(_cover(400, 600))
        for covers in ([cover] * 4, [cover, None], [None, None]):
            with self.subTest(len(covers)):
                SeriesRecap("S", [SeriesBook("A", "B", "a.dstl", image) for image in covers]).save(path)
                self.assertEqual(max(thumbnail_size(path.read_bytes())), 256)

    def test_cover_keeps_its_proportions(self):
        self.assertEqual(thumbnail_size(_report(_cover(400, 600))), (170, 256))
        self.assertEqual(thumbnail_size(_report(_cover(600, 300)), size=96), (96, 48))

    def test_small_cover_is_not_enlarged(self):
        self.assertEqual(thumbnail_size(_report(_cover(40, 60))), (40, 60))

    def test_png_cover(self):
        self.assertEqual(thumbnail_size(_report(_cover(100, 1000, "PNG")))[1], 256)

    def test_sample_reports(self):
        for path in (PROJECT_DIR / "Fiches").glob("*.dstl"):
            with self.subTest(path.name):
                self.assertEqual(max(thumbnail_size(path.read_bytes())), 256)

    def test_key_name_inside_the_text_is_ignored(self):
        content = _report(_cover(40, 60), summary_text='voir "cover_image_base64": "AAAA" ici')
        self.assertEqual(thumbnail_size(content), (40, 60))

    def test_unusable_reports_give_no_thumbnail(self):
        for name, content in (
            ("sans couverture", _report(None)),
            ("fichier vide", b""),
            ("pas une fiche", b"\x00\xff" * 500),
            ("base64 invalide", _report("!!!!")),
            ("image invalide", _report(base64.b64encode(b"pas une image").decode("ascii"))),
            ("couverture trop grosse", _report("A" * 20_000_004)),
        ):
            with self.subTest(name):
                self.assertIsNone(thumbnail_size(content))


USER, MACHINE = winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE


class ThumbnailInstallationTests(DistillatTestCase):
    def setUp(self):
        super().setUp()
        self.registry = {}
        self.writes = []
        self.forbidden_hives = set()
        self.source = self.work_dir / "shell_thumbnail" / "bin" / "DistillatThumbs.dll"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"version 1")
        self.target = config.get_thumbnail_handler_dir() / "DistillatThumbs.dll"
        self.patch(config, "get_resource_dir", lambda: self.work_dir)
        self.patch(config, "_registry_string_value", lambda hive, key: self.registry.get((hive, key, None)))
        self.patch(config, "_set_registry_string_value", self.write_registry)
        self.patch(ctypes.windll.shell32, "SHChangeNotify", mock.Mock())

    def write_registry(self, hive, key, name, value):
        if hive in self.forbidden_hives:
            raise PermissionError("accès refusé")
        self.registry[(hive, key, name)] = value
        self.writes.append(hive)

    def launch(self):
        """Simule un lancement de Distillat. Retourne les ruches écrites."""
        self.writes.clear()
        config.ensure_dstl_thumbnail_handler()
        return set(self.writes)

    def test_first_launch_then_nothing_to_do(self):
        self.assertEqual(self.launch(), {USER, MACHINE})
        self.assertEqual(self.target.read_bytes(), b"version 1")
        self.assertIn(str(self.target), self.registry.values())
        self.assertEqual(self.launch(), set())

    def test_without_administrator_rights(self):
        self.forbidden_hives.add(MACHINE)
        self.assertEqual(self.launch(), {USER})
        self.assertEqual(self.launch(), set())
        self.forbidden_hives.clear()
        self.assertEqual(self.launch(), {MACHINE})

    def test_new_dll_replaces_the_old_one_without_touching_the_registry(self):
        self.launch()
        self.source.write_bytes(b"version 2")  # même taille
        self.assertEqual(self.launch(), set())
        self.assertEqual(self.target.read_bytes(), b"version 2")
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_application_folder_can_disappear(self):
        self.launch()
        shutil.rmtree(self.source.parent)
        self.assertEqual(self.launch(), set())
        self.assertTrue(self.target.exists())

    def test_missing_registry_keys_are_written_again(self):
        self.launch()
        self.registry.clear()
        self.assertEqual(self.launch(), {USER, MACHINE})

    def test_registry_failure_does_not_prevent_startup(self):
        self.forbidden_hives.update((USER, MACHINE))
        self.assertEqual(self.launch(), set())

    def test_dll_in_use_is_replaced_then_cleaned_up(self):
        shutil.copyfile(DLL_PATH, self.source)
        self.launch()
        loaded = ctypes.WinDLL(str(self.target))
        try:
            self.source.write_bytes(b"version 2")
            self.launch()
            self.assertEqual(self.target.read_bytes(), b"version 2")
            self.assertEqual(len(list(self.target.parent.glob("*.old"))), 1)
        finally:
            free_library = ctypes.WinDLL("kernel32").FreeLibrary
            free_library.argtypes = [wintypes.HMODULE]
            free_library(loaded._handle)
        self.launch()
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])
