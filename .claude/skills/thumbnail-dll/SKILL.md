---
name: thumbnail-dll
description: Fonctionnement du gestionnaire de miniatures .dstl de l'Explorateur Windows (DLL native shell_thumbnail/DistillatThumbs.dll, enregistrée par config.ensure_dstl_thumbnail_handler()) et marche à suivre pour la modifier, la recompiler et la tester. À utiliser avant toute question ou modification touchant à cette DLL ou à son enregistrement.
---

# Gestionnaire de miniatures .dstl (DistillatThumbs.dll)

Affiche la couverture du livre comme miniature des fiches `.dstl` dans
l'Explorateur Windows. Détail complet dans `ARCHITECTURE.md` (sections
`ensure_dstl_thumbnail_handler()` et `shell_thumbnail/`) : le lire avant de
modifier quoi que ce soit (règle 10 de `CLAUDE.md`).

## Fichiers

- `shell_thumbnail/DistillatThumbs.cpp` : le gestionnaire (C++, COM).
- `shell_thumbnail/DistillatThumbs.def` : exports (`DllGetClassObject`,
  `DllCanUnloadNow`) et `LIBRARY DistillatThumbs`.
- `shell_thumbnail/build_dll.bat` : compilation (MSVC x64, CRT statique).
- `shell_thumbnail/bin/DistillatThumbs.dll` : DLL compilée, **conservée
  dans le dépôt** (choix de l'utilisateur) : le mode développement la trouve
  et `build.py` n'a jamais besoin du compilateur C++.
- `app/config.py` : `ensure_dstl_thumbnail_handler()`,
  `_install_thumbnail_dll()`, `_remove_thumbnail_dll_leftovers()`,
  `get_thumbnail_handler_dir()`, constantes `_THUMBNAIL_*`.
- `main.py` : appelle `config.ensure_dstl_thumbnail_handler()` juste après
  `config.ensure_dstl_file_association()`.
- `distillat.spec` : la DLL est dans `datas` (pas `binaries`, pour qu'UPX ne
  la compresse pas), au chemin `shell_thumbnail/bin`.

## Comment ça marche

### Côté Windows (la DLL)

1. L'Explorateur veut la miniature d'un `.dstl`. Il lit dans le Registre
   `HKCU\Software\Classes\.dstl\ShellEx\{e357fccd-a995-4576-b01f-234630154e96}`
   (identifiant Windows de `IThumbnailProvider`), qui contient le CLSID du
   gestionnaire, puis `CLSID\{CLSID}\InprocServer32`, qui contient le
   **chemin** de la DLL. L'enregistrement COM ne copie jamais la DLL : il
   n'inscrit que son chemin, d'où Windows la charge à chaque fois.
2. Le gestionnaire implémente `IInitializeWithStream` (et non
   `IInitializeWithFile`) : Windows l'exécute donc dans un processus isolé
   (`dllhost.exe`), jamais dans `explorer.exe`. Une fiche piégée ne peut pas
   faire planter l'Explorateur. Ne jamais passer à `IInitializeWithFile` ni
   ajouter `DisableProcessIsolation`.
3. `GetThumbnail(cx)` : lit le flux (plafond 64 Mo), cherche la clé JSON
   `"cover_image_base64"` (ignorée si précédée d'un `\`, c'est-à-dire
   présente dans un texte de la fiche), plafonne à 20 millions de caractères
   (même valeur que `book_report._MAX_COVER_B64_LENGTH`, à garder
   synchronisées), décode le base64 (`CryptStringToBinaryA`) puis l'image
   (WIC, tous formats reconnus par Windows), réduit sans jamais agrandir pour
   que le plus grand côté tienne dans `cx`, renvoie un bitmap 32 bits BGRA
   (`WTSAT_ARGB`).
4. Pas de couverture (`null`), fiche illisible ou hors plafond : `E_FAIL`.
   Windows affiche alors l'icône `.dstl` habituelle. C'est le comportement
   voulu, pas une erreur à corriger.
5. La DLL n'exporte pas `DllRegisterServer` : l'enregistrement est fait côté
   Python, jamais par `regsvr32`.

### Côté Distillat (`ensure_dstl_thumbnail_handler()`)

Appelée à chaque lancement, **en mode compilé comme en développement**
(contrairement à `ensure_dstl_file_association()` : la DLL ne dépend ni de
l'exe ni de Python).

1. Compare (`filecmp.cmp(..., shallow=False)`, simple lecture) la DLL livrée
   (`get_resource_dir()/shell_thumbnail/bin/DistillatThumbs.dll`) et la DLL
   installée (`%APPDATA%\Distillat\shell\DistillatThumbs.dll`).
   Identiques (cas normal) : rien n'est écrit.
2. Différentes ou absente : `_install_thumbnail_dll()` copie la nouvelle
   vers `DistillatThumbs.dll.tmp`, **renomme** l'ancienne en
   `DistillatThumbs.dll.<8 hex>.old` (Windows interdit d'écraser ou de
   supprimer une DLL chargée, mais autorise à la renommer), puis
   `os.replace()` du `.tmp` vers le nom final.
3. `_remove_thumbnail_dll_leftovers()` supprime les `.old` et un `.tmp`
   orphelin, aussitôt si possible, sinon (encore chargés) à un lancement
   suivant. Ils ne s'accumulent pas.
4. Le Registre n'est écrit que si `InprocServer32` ou la clé `ShellEx` sont
   absents ou ne correspondent plus (en pratique : premier lancement), suivi
   de `SHChangeNotify`. Mettre à jour la DLL ne touche jamais au Registre,
   puisque son chemin ne change pas.
5. La classe COM (`CLSID\{...}\InprocServer32`, via
   `_register_thumbnail_class()`) est **aussi** écrite dans
   `HKEY_LOCAL_MACHINE` quand Distillat en a le droit ; sinon l'échec est
   ignoré. Indispensable sur la machine de l'utilisateur : son UAC est
   désactivé (`EnableLUA = 0`), tout tourne avec des droits administrateur,
   et dans ce cas Windows ignore les classes COM de `HKEY_CURRENT_USER`
   (extraction en `REGDB_E_CLASSNOTREG`, `0x80040154`, alors que
   l'association est trouvée). `DisableProcessIsolation` n'y change rien
   (essayé). L'association `.dstl\ShellEx` reste dans `HKEY_CURRENT_USER`
   seulement. Avec UAC activé, que `HKEY_CURRENT_USER` suffise seul n'a pas
   été vérifié.
6. Toute `OSError` est absorbée : commodité, jamais condition de démarrage.

### Invariants à ne jamais casser

- **Nom de fichier fixe** `DistillatThumbs.dll`, jamais versionné (décision
  explicite de l'utilisateur : on ne renomme pas un fichier à chaque mise à
  jour). Une mise à jour est détectée par le contenu, pas par le nom.
- **Emplacement d'installation fixe** `%APPDATA%\Distillat\shell\`
  (sous `get_settings_dir()`), indépendant du dossier de Distillat et du mode
  de lancement (règle 8 de `CLAUDE.md`). Ne jamais enregistrer la DLL
  directement depuis le dossier de l'application : Distillat est distribué
  en zip sans installateur, déplacer le dossier casserait les miniatures.
- **CLSID** `{CFDC04D7-751B-4145-935F-D6D8BFB0A65A}` : identique dans
  `DistillatThumbs.cpp` (`CLSID_DistillatThumbnailProvider`) et
  `app/config.py` (`_THUMBNAIL_HANDLER_CLSID`). Ne jamais le changer (les
  enregistrements existants chez les utilisateurs pointeraient vers un
  CLSID orphelin).
- **x64 et CRT statique** (`/MT`) : l'Explorateur de Windows 64 bits ne
  charge que des DLL 64 bits, et la DLL ne doit dépendre d'aucun runtime
  Visual C++ à installer.
- Le fonctionnement ne doit jamais **exiger** de droits administrateur :
  `HKEY_CURRENT_USER` est toujours écrit, `HKEY_LOCAL_MACHINE` seulement en
  complément quand c'est possible, sans demande d'élévation. Ne jamais écrire
  dans `HKEY_CLASSES_ROOT` directement.

## Modifier la DLL

1. Lire la section `shell_thumbnail/` d'`ARCHITECTURE.md`, puis
   `DistillatThumbs.cpp`.
2. Modifier `DistillatThumbs.cpp`. Pas de tiret cadratin ni demi-cadratin,
   même dans les commentaires (règle 6 de `CLAUDE.md`).
3. Recompiler : `cmd /c "<chemin absolu>\shell_thumbnail\build_dll.bat"`
   (appel par chemin absolu : depuis PowerShell, `cmd /c` ne part pas du
   dossier courant de PowerShell). Prérequis : Visual Studio Build Tools
   avec le composant C++ x64 (présent sur la machine de l'utilisateur,
   localisé via `vswhere`). Viser zéro avertissement (`/W4`). La DLL
   produite remplace directement `shell_thumbnail/bin/DistillatThumbs.dll`.
4. **Rien d'autre à changer** : ni nom de fichier, ni `.def`, ni
   `distillat.spec`, ni `config.py`. Au lancement suivant, Distillat
   détecte que la DLL livrée diffère et la remplace chez l'utilisateur.
5. Tester (voir ci-dessous), puis mettre à jour `ARCHITECTURE.md` si le
   comportement change. `CHANGELOG.md` : uniquement si le changement est
   visible par l'utilisateur, et toujours proposer le texte avant d'écrire.

Si c'est la logique Python (`config.py`) qui change : tests isolés
obligatoires (voir ci-dessous) et mise à jour d'`ARCHITECTURE.md`.

## Tester

**Règle 11 de `CLAUDE.md` : jamais de test sur l'état réel de
l'utilisateur.** Tout se fait dans le scratchpad de la session.

### La DLL seule, sans rien enregistrer

Écrire dans le scratchpad un petit programme C++ qui :
`LoadLibraryW` sur `shell_thumbnail/bin/DistillatThumbs.dll`,
`GetProcAddress("DllGetClassObject")`, `CreateInstance` du CLSID,
`IInitializeWithStream::Initialize` avec `SHCreateStreamOnFileEx` sur un
`.dstl`, `IThumbnailProvider::GetThumbnail(256, ...)`, puis écrit le
`HBITMAP` obtenu en BMP (convertible en PNG avec Pillow pour le visualiser).
Compiler avec `vcvars64.bat` puis
`cl /EHsc /DUNICODE /D_UNICODE test.cpp ole32.lib shlwapi.lib gdi32.lib`.

Cas à couvrir, en générant des fiches de test (Python + Pillow, dans le
scratchpad) à partir d'une fiche d'exemple de `Fiches/` :
- fiche normale : succès, proportions conservées (170x256 pour l'exemple) ;
- couverture `null` : `E_FAIL` ;
- texte de la fiche contenant `"cover_image_base64": "AAAA"` placé avant la
  vraie clé : la vraie couverture doit être trouvée ;
- couverture PNG très haute : succès, plus grand côté = 256 ;
- fichier non JSON, base64 invalide, base64 de plus de 20 millions de
  caractères : `E_FAIL`, sans plantage.

### La logique Python, isolée

Test `unittest` dans le scratchpad qui patche `config.get_settings_dir`,
`config.get_resource_dir` (dossiers temporaires), `_registry_string_value`
et `_set_registry_string_value` (Registre simulé en dictionnaire) et
`ctypes.windll.shell32.SHChangeNotify`. Le Registre simulé distingue les
ruches et peut refuser l'écriture dans `HKEY_LOCAL_MACHINE` (simule un
utilisateur sans droits administrateur). Cas à couvrir : premier lancement
(copie + Registre utilisateur et machine), sans droits administrateur
(utilisateur seul, aucune écriture au lancement suivant), clé machine
ajoutée seule quand les droits apparaissent, lancement suivant sans aucune écriture, DLL modifiée
(même taille ou non) remplacée sans toucher au Registre, dossier de
Distillat supprimé sans effet, clés de Registre disparues réécrites, `.old`
et `.tmp` nettoyés, erreur Registre absorbée, et remplacement d'une vraie
DLL chargée via `ctypes.WinDLL` (le `.old` survit tant qu'elle est chargée,
disparaît après `FreeLibrary`).

### Diagnostic par le vrai mécanisme du Shell (lecture seule)

Si les miniatures n'apparaissent pas, ne pas conclure depuis le seul
Registre. Programme C++ de test dans le scratchpad, sur une **copie** de
fiche :
- `AssocQueryStringW(0, ASSOCSTR_SHELLEXTENSION, L".dstl",
  L"{e357fccd-a995-4576-b01f-234630154e96}", ...)` : doit renvoyer notre
  CLSID (l'association est trouvée) ;
- `IShellItem::BindToHandler(nullptr, BHID_ThumbnailHandler, ...)` et
  `IThumbnailCache::GetThumbnail(item, 256, WTS_EXTRACT |
  WTS_FORCEEXTRACTION, ...)` (`CLSID_LocalThumbnailCache`) : chemin réel de
  l'Explorateur. Comparer avec un `.jpg` pour vérifier que le mécanisme
  général marche. `0x80040154` alors que l'association est trouvée = classe
  COM invisible pour le Shell (voir le point 5 plus haut).
Compiler avec `ole32.lib shell32.lib shlwapi.lib uuid.lib` et inclure
`shlguid.h` pour `BHID_ThumbnailHandler`.

### Essai réel dans l'Explorateur

Écrit dans le vrai `HKCU` et `%APPDATA%` de l'utilisateur : uniquement avec
son accord explicite. Il suffit de lancer Distillat, puis d'ouvrir
`Documents\Distillat\Fiches` en vue "Grandes icônes" (F5 si besoin).
Windows met les miniatures en cache (`thumbcache`) : une miniature déjà
générée par l'ancienne DLL peut persister jusqu'à modification de la fiche
ou nettoyage du cache (Nettoyage de disque, "Miniatures"). La miniature
n'apparaît pas en vues "Liste" et "Détails" : comportement normal.
