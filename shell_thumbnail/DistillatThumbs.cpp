// Gestionnaire de miniatures de l'Explorateur Windows pour les fiches .dstl :
// affiche la couverture du livre (champ "cover_image_base64" de la fiche JSON)
// comme miniature du fichier.
//
// Implemente IInitializeWithStream + IThumbnailProvider : avec ce mode
// d'initialisation, Windows charge la DLL dans un processus isole (dllhost.exe)
// et non dans explorer.exe, si bien qu'une fiche corrompue ou piegee ne peut
// jamais faire planter l'Explorateur.
//
// L'enregistrement dans le Registre (HKCU) est fait par Distillat lui-meme
// (app/config.py, ensure_dstl_thumbnail_handler()), pas par cette DLL : elle
// n'exporte donc que DllGetClassObject et DllCanUnloadNow.
//
// Compilation : build_dll.bat (MSVC x64, CRT statique, aucune dependance au
// runtime Visual C++).

#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <objbase.h>
#include <propsys.h>
#include <thumbcache.h>
#include <wincodec.h>
#include <wincrypt.h>
#include <new>
#include <string>
#include <vector>

// {CFDC04D7-751B-4145-935F-D6D8BFB0A65A} - doit rester identique a
// _THUMBNAIL_HANDLER_CLSID dans app/config.py.
static const CLSID CLSID_DistillatThumbnailProvider = {
    0xcfdc04d7, 0x751b, 0x4145, {0x93, 0x5f, 0xd6, 0xd8, 0xbf, 0xb0, 0xa6, 0x5a}};

// Meme plafond que _MAX_COVER_B64_LENGTH dans app/book_report.py : au-dela, la
// fiche est consideree comme piegee ou corrompue et aucune miniature n'est
// produite (Windows affiche alors l'icone .dstl habituelle).
static const size_t kMaxCoverB64Length = 20000000;

// Taille maximale lue dans le fichier : la couverture plafonnee ci-dessus plus
// une large marge pour le reste de la fiche (resumes, personnages, analyse).
static const ULONGLONG kMaxFileSize = 64ull * 1024 * 1024;

static const char kCoverKey[] = "\"cover_image_base64\"";

static LONG g_moduleRefCount = 0;

static void ModuleAddRef() { InterlockedIncrement(&g_moduleRefCount); }
static void ModuleRelease() { InterlockedDecrement(&g_moduleRefCount); }

// ---------------------------------------------------------------------------
// Lecture et extraction de la couverture
// ---------------------------------------------------------------------------

static HRESULT ReadWholeStream(IStream *stream, std::vector<char> &out) {
    out.clear();
    char buffer[64 * 1024];
    for (;;) {
        ULONG read = 0;
        HRESULT hr = stream->Read(buffer, sizeof(buffer), &read);
        if (FAILED(hr)) {
            return hr;
        }
        if (read == 0) {
            break;
        }
        if (out.size() + read > kMaxFileSize) {
            return E_FAIL;
        }
        out.insert(out.end(), buffer, buffer + read);
        if (hr == S_FALSE) {
            break;
        }
    }
    return S_OK;
}

static bool IsJsonWhitespace(char c) { return c == ' ' || c == '\t' || c == '\r' || c == '\n'; }

// Cherche la cle "cover_image_base64" au niveau JSON (pas a l'interieur d'une
// chaine de texte de la fiche, ou ses guillemets seraient echappes) et copie
// sa valeur base64 dans `base64`. Renvoie false si la cle est absente, vaut
// null, ou depasse le plafond.
static bool ExtractCoverBase64(const std::vector<char> &json, std::string &base64) {
    const size_t keyLength = sizeof(kCoverKey) - 1;
    if (json.size() < keyLength) {
        return false;
    }
    for (size_t i = 0; i + keyLength <= json.size(); ++i) {
        if (memcmp(&json[i], kCoverKey, keyLength) != 0) {
            continue;
        }
        if (i > 0 && json[i - 1] == '\\') {
            continue;
        }
        size_t pos = i + keyLength;
        while (pos < json.size() && IsJsonWhitespace(json[pos])) {
            ++pos;
        }
        if (pos >= json.size() || json[pos] != ':') {
            continue;
        }
        ++pos;
        while (pos < json.size() && IsJsonWhitespace(json[pos])) {
            ++pos;
        }
        if (pos >= json.size() || json[pos] != '"') {
            return false;  // null ou valeur inattendue : pas de couverture.
        }
        ++pos;
        base64.clear();
        while (pos < json.size() && json[pos] != '"') {
            char c = json[pos];
            if (c != '\\') {  // tolere un eventuel "\/" ecrit par un autre outil.
                base64.push_back(c);
                if (base64.size() > kMaxCoverB64Length) {
                    return false;
                }
            }
            ++pos;
        }
        return pos < json.size() && !base64.empty();
    }
    return false;
}

static bool DecodeBase64(const std::string &base64, std::vector<BYTE> &bytes) {
    DWORD size = 0;
    if (!CryptStringToBinaryA(base64.data(), static_cast<DWORD>(base64.size()), CRYPT_STRING_BASE64,
                              nullptr, &size, nullptr, nullptr) ||
        size == 0) {
        return false;
    }
    bytes.resize(size);
    if (!CryptStringToBinaryA(base64.data(), static_cast<DWORD>(base64.size()), CRYPT_STRING_BASE64,
                              bytes.data(), &size, nullptr, nullptr)) {
        return false;
    }
    bytes.resize(size);
    return true;
}

// ---------------------------------------------------------------------------
// Decodage de l'image (WIC) et creation du bitmap
// ---------------------------------------------------------------------------

template <class T>
static void SafeRelease(T *&p) {
    if (p) {
        p->Release();
        p = nullptr;
    }
}

static HRESULT CreateThumbnailBitmap(const std::vector<BYTE> &imageBytes, UINT maxSize, HBITMAP *result) {
    *result = nullptr;

    IWICImagingFactory *factory = nullptr;
    IWICStream *wicStream = nullptr;
    IWICBitmapDecoder *decoder = nullptr;
    IWICBitmapFrameDecode *frame = nullptr;
    IWICBitmapScaler *scaler = nullptr;
    IWICFormatConverter *converter = nullptr;

    HRESULT hr = CoCreateInstance(CLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER,
                                  IID_PPV_ARGS(&factory));
    if (SUCCEEDED(hr)) {
        hr = factory->CreateStream(&wicStream);
    }
    if (SUCCEEDED(hr)) {
        hr = wicStream->InitializeFromMemory(const_cast<BYTE *>(imageBytes.data()),
                                             static_cast<DWORD>(imageBytes.size()));
    }
    if (SUCCEEDED(hr)) {
        hr = factory->CreateDecoderFromStream(wicStream, nullptr, WICDecodeMetadataCacheOnDemand, &decoder);
    }
    if (SUCCEEDED(hr)) {
        hr = decoder->GetFrame(0, &frame);
    }

    UINT width = 0;
    UINT height = 0;
    if (SUCCEEDED(hr)) {
        hr = frame->GetSize(&width, &height);
    }
    if (SUCCEEDED(hr) && (width == 0 || height == 0)) {
        hr = E_FAIL;
    }

    // Reduit l'image pour que son plus grand cote tienne dans maxSize, en
    // gardant les proportions ; jamais d'agrandissement.
    UINT targetWidth = width;
    UINT targetHeight = height;
    if (SUCCEEDED(hr) && (width > maxSize || height > maxSize)) {
        if (width >= height) {
            targetWidth = maxSize;
            targetHeight = static_cast<UINT>((static_cast<ULONGLONG>(height) * maxSize) / width);
        } else {
            targetHeight = maxSize;
            targetWidth = static_cast<UINT>((static_cast<ULONGLONG>(width) * maxSize) / height);
        }
        if (targetWidth == 0) {
            targetWidth = 1;
        }
        if (targetHeight == 0) {
            targetHeight = 1;
        }
    }

    if (SUCCEEDED(hr)) {
        hr = factory->CreateBitmapScaler(&scaler);
    }
    if (SUCCEEDED(hr)) {
        hr = scaler->Initialize(frame, targetWidth, targetHeight, WICBitmapInterpolationModeFant);
    }
    if (SUCCEEDED(hr)) {
        hr = factory->CreateFormatConverter(&converter);
    }
    if (SUCCEEDED(hr)) {
        hr = converter->Initialize(scaler, GUID_WICPixelFormat32bppBGRA, WICBitmapDitherTypeNone, nullptr, 0.0,
                                   WICBitmapPaletteTypeCustom);
    }

    if (SUCCEEDED(hr)) {
        BITMAPINFO bmi = {};
        bmi.bmiHeader.biSize = sizeof(bmi.bmiHeader);
        bmi.bmiHeader.biWidth = static_cast<LONG>(targetWidth);
        bmi.bmiHeader.biHeight = -static_cast<LONG>(targetHeight);  // top-down
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = BI_RGB;

        BYTE *bits = nullptr;
        HBITMAP bitmap = CreateDIBSection(nullptr, &bmi, DIB_RGB_COLORS, reinterpret_cast<void **>(&bits),
                                          nullptr, 0);
        hr = bitmap ? S_OK : E_OUTOFMEMORY;
        if (SUCCEEDED(hr)) {
            const UINT stride = targetWidth * 4;
            hr = converter->CopyPixels(nullptr, stride, stride * targetHeight, bits);
            if (SUCCEEDED(hr)) {
                *result = bitmap;
            } else {
                DeleteObject(bitmap);
            }
        }
    }

    SafeRelease(converter);
    SafeRelease(scaler);
    SafeRelease(frame);
    SafeRelease(decoder);
    SafeRelease(wicStream);
    SafeRelease(factory);
    return hr;
}

// ---------------------------------------------------------------------------
// Objet COM
// ---------------------------------------------------------------------------

class DistillatThumbnailProvider : public IInitializeWithStream, public IThumbnailProvider {
  public:
    DistillatThumbnailProvider() : m_refCount(1), m_stream(nullptr) { ModuleAddRef(); }

    // IUnknown
    IFACEMETHODIMP QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        if (riid == IID_IUnknown || riid == IID_IInitializeWithStream) {
            *ppv = static_cast<IInitializeWithStream *>(this);
        } else if (riid == IID_IThumbnailProvider) {
            *ppv = static_cast<IThumbnailProvider *>(this);
        } else {
            *ppv = nullptr;
            return E_NOINTERFACE;
        }
        AddRef();
        return S_OK;
    }

    IFACEMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_refCount); }

    IFACEMETHODIMP_(ULONG) Release() override {
        ULONG count = InterlockedDecrement(&m_refCount);
        if (count == 0) {
            delete this;
        }
        return count;
    }

    // IInitializeWithStream
    IFACEMETHODIMP Initialize(IStream *stream, DWORD) override {
        if (!stream) {
            return E_INVALIDARG;
        }
        if (m_stream) {
            return HRESULT_FROM_WIN32(ERROR_ALREADY_INITIALIZED);
        }
        m_stream = stream;
        m_stream->AddRef();
        return S_OK;
    }

    // IThumbnailProvider
    IFACEMETHODIMP GetThumbnail(UINT cx, HBITMAP *phbmp, WTS_ALPHATYPE *pdwAlpha) override {
        if (!phbmp || !pdwAlpha) {
            return E_POINTER;
        }
        *phbmp = nullptr;
        *pdwAlpha = WTSAT_UNKNOWN;
        if (!m_stream || cx == 0) {
            return E_UNEXPECTED;
        }

        std::vector<char> json;
        HRESULT hr = ReadWholeStream(m_stream, json);
        if (FAILED(hr)) {
            return hr;
        }

        std::string base64;
        if (!ExtractCoverBase64(json, base64)) {
            return E_FAIL;
        }
        json.clear();
        json.shrink_to_fit();

        std::vector<BYTE> imageBytes;
        if (!DecodeBase64(base64, imageBytes)) {
            return E_FAIL;
        }

        hr = CreateThumbnailBitmap(imageBytes, cx, phbmp);
        if (SUCCEEDED(hr)) {
            *pdwAlpha = WTSAT_ARGB;
        }
        return hr;
    }

  private:
    ~DistillatThumbnailProvider() {
        SafeRelease(m_stream);
        ModuleRelease();
    }

    LONG m_refCount;
    IStream *m_stream;
};

class ClassFactory : public IClassFactory {
  public:
    ClassFactory() : m_refCount(1) { ModuleAddRef(); }

    IFACEMETHODIMP QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        if (riid == IID_IUnknown || riid == IID_IClassFactory) {
            *ppv = static_cast<IClassFactory *>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }

    IFACEMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_refCount); }

    IFACEMETHODIMP_(ULONG) Release() override {
        ULONG count = InterlockedDecrement(&m_refCount);
        if (count == 0) {
            delete this;
        }
        return count;
    }

    IFACEMETHODIMP CreateInstance(IUnknown *outer, REFIID riid, void **ppv) override {
        if (!ppv) {
            return E_POINTER;
        }
        *ppv = nullptr;
        if (outer) {
            return CLASS_E_NOAGGREGATION;
        }
        DistillatThumbnailProvider *provider = new (std::nothrow) DistillatThumbnailProvider();
        if (!provider) {
            return E_OUTOFMEMORY;
        }
        HRESULT hr = provider->QueryInterface(riid, ppv);
        provider->Release();
        return hr;
    }

    IFACEMETHODIMP LockServer(BOOL lock) override {
        if (lock) {
            ModuleAddRef();
        } else {
            ModuleRelease();
        }
        return S_OK;
    }

  private:
    ~ClassFactory() { ModuleRelease(); }

    LONG m_refCount;
};

// ---------------------------------------------------------------------------
// Exports
// ---------------------------------------------------------------------------

BOOL APIENTRY DllMain(HMODULE module, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(module);
    }
    return TRUE;
}

STDAPI DllGetClassObject(REFCLSID rclsid, REFIID riid, void **ppv) {
    if (!ppv) {
        return E_POINTER;
    }
    *ppv = nullptr;
    if (rclsid != CLSID_DistillatThumbnailProvider) {
        return CLASS_E_CLASSNOTAVAILABLE;
    }
    ClassFactory *factory = new (std::nothrow) ClassFactory();
    if (!factory) {
        return E_OUTOFMEMORY;
    }
    HRESULT hr = factory->QueryInterface(riid, ppv);
    factory->Release();
    return hr;
}

STDAPI DllCanUnloadNow() { return g_moduleRefCount == 0 ? S_OK : S_FALSE; }
