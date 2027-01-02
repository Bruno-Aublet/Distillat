# Carte de l'application

Documentation détaillée de l'architecture de Distillat. Référencée depuis
`CLAUDE.md`, qui ne garde qu'un résumé d'une ligne par module. Se reporter
ici pour le détail d'implémentation avant de modifier un module.

## Ce que fait Distillat

Application de bureau Windows (PyQt5) qui génère une fiche de lecture complète
à partir d'un livre `.epub` ou `.pdf`, via l'API Gemini (palier gratuit) :
résumé court, résumé détaillé, personnages/entités principaux et analyse
littéraire, toujours dans la langue actuellement choisie pour l'interface
(français ou anglais, voir `app/i18n.py`) quelle que soit la langue source. La
fiche est éditable dans l'UI, sauvegardable dans un format JSON autonome
(`.dstl`, anciennement `.distillat.json` - voir plus bas) et exportable en PDF avec mise en page éditoriale.

Flux utilisateur type : glisser-déposer un EPUB/PDF -> génération (thread
séparé, avec suivi de quota) -> fiche affichée dans 5 onglets éditables ->
sauvegarde JSON et/ou export PDF.

## Point d'entrée et flux général

- **`main.py`** : point d'entrée. Copie les fiches d'exemple dans le
  dossier normal des fiches (`config.copy_sample_reports()`, voir
  `app/config.py` ci-dessous), enregistre l'association de fichier `.dstl`
  (`config.ensure_dstl_file_association()`) puis le gestionnaire de
  miniatures `.dstl` de l'Explorateur
  (`config.ensure_dstl_thumbnail_handler()`), initialise la langue de l'UI
  (`i18n.init_language()`, avant toute construction de fenêtre puisque tous
  les textes affichés en dépendent), configure l'icône, applique un style
  `QToolTip` global (`app.setStyleSheet(...)`, fond jaune pâle `#ffffe1` avec
  bordure grise) pour que toute info-bulle de l'application garde un
  contraste visible avec le fond des fenêtres au lieu du style par défaut
  hérité du thème système (qui pouvait se fondre avec la couleur de fond de
  l'appli), affiche un splash
  screen (`QSplashScreen`, image `config.get_app_icon_path()` à sa taille
  native 512x512, sans redimensionnement) pendant la construction de
  `MainWindow`, lance `MainWindow`.

  Le splash n'est affiché que juste avant `MainWindow(...)`, une fois établi
  que cette instance va effectivement créer une fenêtre (donc jamais dans les
  cas `route_to_empty_instance()` réussi ou limite de 4 instances atteinte
  ci-dessous, qui rendent la main sans fenêtre) ; il est fermé via
  `splash.finish(window)` dès que `MainWindow` est construite, sans délai
  minimal artificiel.

  Si un chemin de fiche est passé en argument (`sys.argv[1]`, terminant par
  `.dstl` ou `.distillat.json` - cas d'un double-clic Windows sur une fiche,
  voir `config.ensure_dstl_file_association()`), `_detect_report_argument()`
  le détecte et `instance_routing.route_to_empty_instance()` (module
  séparé de `main.py` depuis l'ajout de la bibliothèque, qui s'en sert aussi)
  tente de le transmettre à une
  instance Distillat déjà vivante (`instance_lock.list_alive_instance_pids()`)
  dont l'écran d'accueil est libre, avant de démarrer une nouvelle instance :
  - Réserve chaque PID candidat via
    `instance_lock.acquire_open_target_lock(pid)` (nouveau verrou fichier,
    même mécanique que `acquire_profile_lock`/`acquire_book_lock`) avant de
    l'interroger, pour qu'aucun autre process candidat (double-clic
    quasi-simultané sur un autre fichier) ne puisse cibler la même instance
    en même temps.
  - Interroge cette instance via son canal `QLocalServer` existant (voir
    `main_window._setup_new_instance_channel()`) avec un nouveau message
    `"is_empty?"` : réponse synchrone `"empty"`/`"busy"` selon
    `MainWindow._is_empty_state()` (rien sélectionné, rien affiché, aucune
    génération en cours, aucune reprise en attente sélectionnée), attendue
    via une mini-boucle d'événements locale (`QEventLoop` + timeout
    `_PROBE_TIMEOUT_MS` = 800 ms, pour ne jamais bloquer sur une instance
    injoignable/plantée).
  - Si `"empty"` : envoie `f"open_report:{path}"` sur le même canal, libère
    le verrou, et le nouveau process quitte sans jamais construire de
    `MainWindow`. Sinon, passe au PID suivant.
  - Si aucune instance vide n'est trouvée : si
    `instance_lock.count_alive_instances() >= instance_lock.MAX_INSTANCES`,
    affiche l'avertissement déjà utilisé par
    `main_window._on_new_instance_clicked()` et s'arrête ; sinon démarre
    normalement avec `MainWindow(initial_report_path=path)`, qui charge la
    fiche juste après `_build_ui()` via `_load_report_from_path()` (même
    méthode que le chargement manuel, migration `.distillat.json` incluse).

  Un récapitulatif de série à lancer dans une autre fenêtre suit le même
  chemin : argument `--series=<hash>` (`_detect_series_argument()`), ou messages
  `"can_start_series?"` puis `"start_series:<hash>"` vers une fenêtre vide qui a
  un profil (`instance_routing.route_series_to_free_instance()`). Le contenu
  passe par l'état de reprise enregistré sous ce hash.
- **`app/worker.py`** (`SummarizeWorker`, `QThread`) : exécute extraction du
  livre + appel Gemini hors du thread UI, pour ne pas geler l'interface.
  Émet des signaux Qt (`progress`, `quota_updated`, `book_loaded`,
  `finished_ok`, `failed`) consommés par `MainWindow`. `book_loaded` (ajouté le
  2027-01-02) transmet le `BookContent` une fois le livre lu et son verrou
  obtenu, avant tout appel à Gemini, pour une première génération comme pour
  une reprise. Juste après le calcul du hash du livre (seul
  moment où il est connu pour une première génération, l'extraction ayant
  lieu ici) et avant tout appel à Gemini, `run()` prend le verrou de livre
  (`instance_lock.acquire_book_lock()`, ajouté le 2026-07-22) : si une autre
  instance de Distillat génère déjà ce même livre, la génération échoue
  immédiatement (`failed` avec `error_kind` `"book_locked"`, aucun appel API)
  au lieu de consommer du quota en double pour la même fiche et d'écraser
  tour à tour le même fichier de reprise. Le verrou est libéré dans le
  `finally` de `run()` en cas d'échec (après la sauvegarde éventuelle de
  l'état de reprise) ; en cas de succès, il passe à `MainWindow` avec le
  brouillon de la fiche (`draft_book_hash`, voir `app/generation_resume.py`), et `locked_book_hash` (champ public, `None` hors
  détention) permet à `main_window._confirm_abort_running_generation()` de le
  libérer après un `terminate()`, qui court-circuite ce `finally`.

## Modules `app/`

- **`app/config.py`** : emplacements de stockage persistants, indépendants du
  dossier de l'exécutable (survivent à une réinstallation) :
  - `%APPDATA%\Distillat` (mode compilé comme en développement) pour les
    données techniques (état de quota, limites personnalisées, langue de
    l'UI, prompts personnalisés, derniers dossiers utilisés), et son
    sous-dossier `debug_logs\` (`get_debug_logs_dir()`) pour les réponses
    Gemini brutes journalisées en cas d'échec de parsing JSON non réparable
    (voir `gemini_client._log_unparsable_response()` ci-dessous) et le
    journal d'appels API `api_requests.log` (voir
    `gemini_client._log_api_call()` ci-dessous).
  - `Documents\Distillat\Fiches` (toujours) comme dossier de repli initial
    pour les fiches `.dstl` et les exports PDF, tant qu'aucun
    dossier n'a encore été mémorisé (voir ci-dessous).
  - `get_resource_dir()`/`get_app_icon_path()`/`get_success_sound_path()`/
    `get_mosaicview_logo_path()`/`get_mosaicview_exe_icon_path()` (ces deux
    derniers ajoutés le 2026-08-01 pour `MosaicViewAdDialog`, voir
    `app/main_window.py` ci-dessous) : résolution des ressources embarquées à
    la compilation (icône, son de fin de génération `assets/success.wav`,
    `LICENSE`, `CHANGELOG.md`, logos MosaicView) - même logique
    `sys._MEIPASS` en mode gelé que pour le reste de `get_resource_dir()`,
    pour ne jamais dupliquer leur emplacement selon le mode de lancement.
    Toute nouvelle image sous `icons/` ajoutée par ce biais doit aussi être
    déclarée dans les `datas` de `distillat.spec`, sans quoi elle ne serait
    pas trouvée en mode compilé (fichier absent de `_MEIPASS`).
  - `get_library_path()` : `Documents\Distillat\Bibliotheque\Bibliotheque.dstb`,
    dans tous les modes de lancement. Ne crée ni dossier ni fichier.
    L'extension `.dstb` n'est volontairement pas déclarée dans Windows,
    contrairement à `.dstl` (décision du 2027-01-02) : il n'existe qu'une seule
    bibliothèque, que Distillat trouve et ouvre lui-même, et un double-clic sur
    une copie de sauvegarde laisserait croire que c'est elle qui s'ouvre.
    `get_undo_icon_path()`/`get_redo_icon_path()` : flèches vertes reprises de
    MosaicView (`icons/BTN_Batch_Undo.png`, `BTN_Batch_Redo.png`).
  - `copy_sample_reports()` (appelée depuis `main.py` à chaque démarrage) :
    copie dans `get_reports_dir()` les fiches d'exemple `*.dstl` du
    dossier `Fiches/` du projet, embarqué sous `get_resource_dir()/Fiches` en
    mode compilé (`datas` de `distillat.spec`). Ne copie que les fichiers
    `.dstl` (jamais `Fiches/Couverture.png`, image de travail
    interne non destinée à être distribuée) et n'écrase jamais un fichier déjà
    présent à destination, pour ne jamais perdre une modification que
    l'utilisateur y aurait faite. Si l'utilisateur possède déjà la fiche
    d'exemple sous l'ancien nom `*.distillat.json` (installation antérieure au
    passage à `.dstl`), elle est renommée sur place plutôt que recopiée depuis
    la source, pour éviter tout doublon de la même fiche sous les deux
    extensions (voir la section "Migration `.distillat.json` -> `.dstl`"
    ci-dessous). Une fonction `migrate_legacy_files()`
    (ainsi que `_merge_legacy_settings_files()`,
    `_migrate_legacy_api_key_to_profile()` et
    `_cleanup_legacy_api_key_entry()`) existait jusqu'au 2026-08-04 pour
    migrer les vestiges d'anciennes versions : elle déplaçait notamment sans
    confirmation tout dossier `Fiches` trouvé à côté de l'exécutable (mode
    compilé) vers `get_reports_dir()`. Supprimée ce jour-là (bug signalé par
    l'utilisateur) car elle se déclenchait aussi sur une copie de sauvegarde
    de l'application accompagnée d'une copie du dossier des fiches sur un
    disque externe, déplaçant alors silencieusement des données de
    sauvegarde de l'utilisateur vers `Documents\Distillat\Fiches` dès le
    lancement de cette copie - aucune confirmation, aucune notification.
    N'existe donc plus aucune migration automatique de `Fiches/`,
    `.quota_state.json`, `last_dirs.json`/`prompts.json` legacy ou de
    l'ancienne clé API unique.
  - `ensure_dstl_file_association()` (appelée depuis `main.py`, uniquement en
    mode compilé via `sys.frozen` - jamais en développement) : associe
    l'extension `.dstl` à `Distillat.exe` dans le Registre Windows
    (`HKEY_CURRENT_USER\Software\Classes`, aucun droit administrateur requis,
    contrairement à `HKEY_CLASSES_ROOT`), pour qu'un double-clic sur une
    fiche ouvre directement l'application (voir la logique de routage dans
    `main.py` ci-dessus). N'écrit dans le Registre que si la commande
    d'ouverture actuellement enregistrée (`Distillat.Report\shell\open\command`)
    diffère de la cible (absente, ou pointant vers un ancien emplacement de
    l'exe après déplacement du dossier) : pas de réécriture à chaque
    lancement. Toute erreur d'accès Registre est absorbée silencieusement
    (commodité, jamais bloquant pour le démarrage). Enregistre aussi un type
    MIME dédié (`Content Type` = `application/vnd.distillat.report+json` sur
    la clé `.dstl`, identifiant `vnd.` non déposé auprès de l'IANA) sans
    aucun usage actuel ni par l'application ni par Windows en local (le
    double-clic ne dépend que de l'association d'extension) : anticipation
    d'un éventuel usage web futur.
  - `ensure_dstl_thumbnail_handler()` (appelée depuis `main.py` juste après
    `ensure_dstl_file_association()`, **en mode compilé comme en
    développement**) : enregistre le gestionnaire de miniatures qui affiche
    la couverture du livre comme miniature des `.dstl` dans l'Explorateur
    (DLL native, voir `shell_thumbnail/` ci-dessous). Copie la DLL livrée
    avec l'application (`get_resource_dir()/shell_thumbnail/bin/`) vers
    l'emplacement fixe `get_thumbnail_handler_dir()`
    (`get_settings_dir()/shell`, soit `%APPDATA%\Distillat\shell\`), puis
    écrit dans `HKEY_CURRENT_USER\Software\Classes` (sans droits
    administrateur ; la classe COM est aussi écrite dans
    `HKEY_LOCAL_MACHINE` si possible, voir plus bas) : `CLSID\{CFDC04D7-...}\InprocServer32` = chemin de la
    DLL copiée (`ThreadingModel` = `Apartment`) et
    `.dstl\ShellEx\{e357fccd-a995-4576-b01f-234630154e96}` (identifiant fixe
    de Windows pour `IThumbnailProvider`) = ce CLSID.
    - **Pourquoi une copie vers un emplacement fixe** : l'enregistrement COM
      ne copie pas la DLL dans Windows, il inscrit seulement son chemin
      absolu dans le Registre, d'où l'Explorateur la charge à chaque
      miniature. Enregistrée directement depuis le dossier de Distillat, la
      DLL cesserait de fonctionner dès que l'utilisateur déplace ou remplace
      ce dossier (Distillat est distribué en zip sans installateur). Copiée
      sous `%APPDATA%`, elle est indépendante du dossier de l'application ;
      c'est aussi pourquoi la restriction au mode compilé de
      `ensure_dstl_file_association()` (qui, elle, associe l'exe) ne
      s'applique pas ici.
    - **Nom de fichier fixe** (`_THUMBNAIL_DLL_NAME` =
      `DistillatThumbs.dll`), jamais versionné. À chaque lancement, simple
      **lecture** comparative (`filecmp.cmp(..., shallow=False)`) de la DLL
      livrée et de la DLL installée : identiques (cas normal), rien n'est
      écrit, ni sur disque ni dans le Registre. Différentes (DLL recompilée
      livrée avec une nouvelle version de Distillat),
      `_install_thumbnail_dll()` la remplace sous le même nom, sans toucher
      au Registre puisque le chemin ne change pas. Mettre à jour la DLL se
      résume donc à modifier le C++, relancer `build_dll.bat` et remplacer
      le fichier de `bin/` : aucun nom à changer nulle part.
    - **Remplacement d'une DLL en cours d'utilisation** : une DLL chargée
      par l'Explorateur (ou son processus d'isolation `dllhost.exe`) ne peut
      être ni écrasée ni supprimée, mais Windows autorise à la **renommer**
      (vérifié le 2026-12-13). `_install_thumbnail_dll()` copie donc la
      nouvelle vers `DistillatThumbs.dll.tmp`, renomme l'ancienne en
      `DistillatThumbs.dll.<8 hex>.old`, puis `os.replace()` du `.tmp` vers
      le nom final (jamais de DLL tronquée sous le nom final en cas
      d'interruption). Le processus qui avait chargé l'ancienne continue de
      l'utiliser jusqu'à la libérer : une miniature générée juste après la
      mise à jour peut encore venir de l'ancienne DLL.
      `_remove_thumbnail_dll_leftovers()` supprime ensuite les `.old` et un
      éventuel `.tmp` orphelin, aussitôt si possible, sinon (encore chargée)
      à un lancement suivant.
    - Le Registre n'est écrit qu'au premier lancement, ou si
      `InprocServer32`/la clé `ShellEx` ont disparu ou ne correspondent plus
      (sans recopier une DLL déjà à jour).
    - **Classe COM aussi enregistrée dans `HKEY_LOCAL_MACHINE`** (seulement
      `CLSID\{...}` et `InprocServer32`, via `_register_thumbnail_class()`),
      quand Distillat en a le droit. Bug constaté le 2026-12-13 sur la
      machine de l'utilisateur, dont l'UAC est désactivé (`EnableLUA = 0`,
      tous les processus tournent avec des droits administrateur) :
      l'enregistrement uniquement dans `HKEY_CURRENT_USER` était correct
      (`AssocQueryString` trouvait bien le CLSID, `CoCreateInstance` direct
      réussissait), mais l'extraction de miniature par le Shell
      (`IThumbnailCache::GetThumbnail`, `BindToHandler(BHID_ThumbnailHandler)`)
      échouait en `REGDB_E_CLASSNOTREG` (`0x80040154`) : avec des droits
      administrateur, Windows ignore les classes COM de `HKEY_CURRENT_USER`.
      `DisableProcessIsolation = 1` ne change rien (essayé, puis retiré).
      Avec la classe dans `HKEY_LOCAL_MACHINE`, la miniature est produite ;
      l'association `.dstl\ShellEx` peut rester dans `HKEY_CURRENT_USER`.
      Même constat chez d'autres projets (SumatraPDF #6673, F3D #3569).
      Sans droits administrateur (UAC activé), l'écriture échoue, l'échec
      est ignoré et seul l'enregistrement utilisateur reste ; qu'il suffise
      alors n'a **pas été vérifié** (impossible sur la machine de
      l'utilisateur). Dans ce cas, la tentative d'écriture
      `HKEY_LOCAL_MACHINE` est refaite (et échoue) à chaque lancement, sans
      conséquence. Limite connue : la clé machine pointe vers la DLL dans
      le `%APPDATA%` de l'utilisateur qui a lancé Distillat en dernier ; sur
      une machine partagée par plusieurs comptes administrateurs utilisant
      tous Distillat, chacun la réécrit vers son propre dossier.
    - `_THUMBNAIL_HANDLER_CLSID` doit rester identique à
      `CLSID_DistillatThumbnailProvider` dans `DistillatThumbs.cpp`.
    - Toute erreur (`OSError`) est absorbée silencieusement ; DLL source
      absente = aucune copie (la DLL déjà installée, s'il y en a une, reste
      en service et son enregistrement est toujours vérifié). Aucun désinstalleur : la DLL et les clés
      restent en place si Distillat est supprimé (sans conséquence, les
      miniatures continuent même de s'afficher).
  - Clés API Gemini stockées chiffrées via `keyring` (Gestionnaire
    d'identification Windows), jamais en clair sur disque. Depuis l'ajout du
    support multi-instances (2026-07-22, voir `app/instance_lock.py`
    ci-dessous), plusieurs **profils** nommés peuvent coexister : chaque
    profil (`{"id": <uuid4>, "name": <str>, "model": <str> optionnel}`, sous
    la clé `"api_profiles"` de `settings.json`, `list_profiles()`/
    `save_profiles()`) a sa propre entrée keyring (`gemini_api_key_<id>`,
    `load_profile_api_key()`/
    `save_profile_api_key()`/`delete_profile_api_key()`), distincte pour
    chaque profil. Toutes ces fonctions absorbent `keyring.errors.KeyringError`
    (service indisponible) plutôt que de laisser planter l'application.
    L'ancienne entrée keyring unique (`gemini_api_key`, versions 1.2.3 et
    antérieures) n'est plus migrée automatiquement vers un profil depuis le
    2026-08-04 (voir suppression de `migrate_legacy_files()` ci-dessus), et
    le code qui la lisait a été supprimé le 2026-12-15 : une clé enregistrée
    sous cette ancienne entrée par une très vieille installation, jamais
    relancée depuis l'ajout des profils multiples, y reste sans être
    reprise. `find_profile_by_name(name, exclude_profile_id=None)`/
    `find_profile_by_api_key(api_key, exclude_profile_id=None)` (ajoutées le
    2026-07-22) cherchent un profil existant de même nom, ou de même clé réelle
    (relue via keyring, pas un hash) qu'une valeur candidate ; utilisées par
    `main_window.ProfilesDialog._on_add_clicked()`/`_on_edit_clicked()` pour
    interdire deux profils de même nom ou de même clé (message d'erreur
    nommant le profil déjà concerné), avant tout `save_profile_api_key()`/
    `save_profiles()`. `exclude_profile_id` ignore le profil en cours de
    modification, pour qu'un nom ou une clé laissés inchangés à l'édition ne
    se signalent jamais comme leur propre doublon. `update_profile_model(profile_id, model)`
    (ajoutée le 2026-07-22, choix de modèle Gemini par profil, voir
    `gemini_client.AVAILABLE_MODELS` ci-dessous) change le champ `"model"` d'un
    profil enregistré, même squelette que `rename_profile()` (relecture sous
    verrou inter-processus, tolérant si le profil a disparu). Un profil sans
    ce champ (créé avant cette fonctionnalité) est traité comme utilisant
    `gemini_client.MODEL_NAME` par défaut, résolu via `.get("model", MODEL_NAME)`
    par chaque appelant - aucune migration forcée, le champ s'ajoute
    naturellement à la prochaine édition du profil via l'UI.
  - `load_settings()`/`save_settings(update)` : fonctions génériques centrales
    pour `settings.json` (dossier de config), qui regroupe tous les réglages
    peu fréquemment modifiés (langue de l'UI, prompts personnalisés par
    profil de clé API puis par langue, derniers dossiers utilisés) en un seul
    fichier - à la différence du compteur de quota
    (`.quota_state_<hash>_<modele>.json`, un fichier par clé API depuis le
    2026-07-21, et par modèle depuis le 2026-07-22, voir `quota_tracker.py`
    ci-dessous) ou des limites RPM/TPM/RPD (`quota_limits_<hash>_<modele>.json`,
    même granularité), réécrits bien plus souvent (à
    chaque appel Gemini pour le premier) et donc gardés dans des fichiers
    séparés pour limiter la
    fenêtre d'exposition à une corruption et éviter de réécrire inutilement
    des données volumineuses (les prompts personnalisés) à chaque appel API.
    `save_settings()` fait un cycle lecture-fusion-écriture complet (une clé
    de premier niveau, ex. `"prompts"` ou `"last_dirs"`, n'écrase jamais les
    autres). Depuis l'audit multi-instances du 2026-07-22, ce cycle est
    sérialisé entre processus par `_settings_lock()` (verrou d'un octet du
    fichier dédié `.settings.lock` via `msvcrt.locking`, best-effort : après
    ~10 s d'attente infructueuse, on continue sans verrou plutôt que de
    faire échouer la sauvegarde) et l'écriture est atomique
    (`_write_settings_file()` : fichier temporaire puis
    `os.replace()`) - sans quoi deux instances parallèles se perdaient
    mutuellement des mises à jour (ex. un profil ajouté par l'une effacé par
    la sauvegarde d'un dernier dossier utilisé dans l'autre, son entrée
    keyring devenant orpheline, irrécupérable depuis l'application), et un
    crash en pleine écriture pouvait laisser un settings.json tronqué que
    `load_settings()` lisait ensuite comme `{}` (perte silencieuse de tous
    les réglages et de la liste des profils). Depuis le 2026-12-15 :
    - l'écriture passe par `atomic_write_text(path, text)` (aussi utilisée par
      `generation_resume.save_resume_state()` et `BookReport.save()`), qui
      écrit un fichier temporaire au nom unique et court (`~<id>.tmp`, pour ne
      pas dépasser 260 caractères de chemin), force son écriture sur le disque
      (`fsync`), puis retente `os.replace()`
      pendant 1 s au plus (`_retry_on_permission_error()`) : sous Windows, il
      échoue en `PermissionError` tant qu'un autre processus lit le fichier
      (autre instance, antivirus) ;
    - la relecture préalable à une écriture passe par
      `_load_settings_for_update()`, jamais par `load_settings()` (qui renvoie
      `{}` pour un fichier illisible, ce qui faisait écraser tous les réglages
      et les profils par la seule clé en cours de sauvegarde). Fichier
      inaccessible : `OSError`, rien n'est écrit. Contenu corrompu : le
      fichier est mis de côté sous `settings.json.corrompu_<date>_<id>`
      (jamais relu par l'application, récupérable à la main) avant de
      repartir d'un contenu vide. `take_corrupt_settings_backup()` renvoie
      une seule fois le chemin de cette copie à
      `main_window.warn_if_settings_were_corrupt()`, qui avertit
      l'utilisateur : appelée par `main.py` avant le routage d'une fiche vers
      une autre instance (après lequel le process peut s'arrêter sans
      fenêtre), puis périodiquement par `MainWindow` ;
    - `save_settings()`/`update_settings()` peuvent donc lever `OSError`.
      Absorbée pour les simples commodités (langue, derniers dossiers),
      affichée par `ProfilesDialog` et `PromptsDialog` : une exception non
      interceptée dans un slot PyQt5 ferme l'application. La suppression d'un
      profil retire d'abord le profil de `settings.json`, puis sa clé keyring
      (irréversible).

    `update_settings(mutate)`
    (ajoutée au même moment) : cycle lecture-modification-écriture complet
    sous ce même verrou, pour toute modification qui dépend du contenu
    existant (ajout à une liste, mise à jour d'un sous-dictionnaire) ;
    `mutate(data)` modifie en place le dict fraîchement relu et retourne
    True si quelque chose a réellement changé (False : rien n'est réécrit).
    Utilisée par `_save_last_dir()`, par les mutateurs de profils
    `add_profile()`/`rename_profile()`/`remove_profile()` (à préférer à un
    enchaînement `list_profiles()` puis `save_profiles()` dans l'appelant,
    qui recréerait la fenêtre de mise à jour perdue que le verrou ferme) et
    par `app/prompts_store.py`. Toute nouvelle fonction de persistance
    ajoutée doit passer par `load_settings()`/`save_settings()`/
    `update_settings()` plutôt que de créer un nouveau fichier, sauf besoin
    similaire à celui du quota (écritures très fréquentes ou volume important
    de données peu liées aux autres réglages).
  - `load_language_setting()`/`save_language_setting()` : langue de l'UI
    choisie par l'utilisateur (code `fr`/`en`), sous la clé `"language"` de
    `settings.json`. `None` si aucune langue n'a encore été enregistrée
    (premier démarrage), consommé par `app/i18n.py` pour déclencher la
    détection depuis la langue système dans ce cas précis.
  - `load_last_report_dir()`/`save_last_report_dir()`,
    `load_last_pdf_dir()`/`save_last_pdf_dir()`,
    `load_last_cover_dir()`/`save_last_cover_dir()` et
    `load_last_book_dir()`/`save_last_book_dir()` : dernier dossier utilisé
    respectivement pour une fiche, un export PDF, le choix manuel d'une image
    de couverture et le sélecteur de fichier de la zone de dépôt (mémorisés
    séparément), sous la clé `"last_dirs"` de `settings.json`. Un dossier
    mémorisé qui n'existe plus (supprimé, périphérique amovible débranché...)
    est traité comme absent (`None`), sans jamais lever d'erreur. Consommé par
    `main_window._default_save_dir()` (fiche), `_default_pdf_dir()` (PDF),
    `_on_set_cover_manually()` (couverture) et `DropZone.browse()`
    (zone de dépôt) ; les deux premiers gardent la priorité au dossier de la
    fiche actuellement ouverte si elle en a un. Le dossier est mémorisé à
    chaque sauvegarde/chargement/choix réussi, pas seulement au premier
    usage.
- **`app/instance_lock.py`** (ajouté le 2026-07-22) : verrous
  inter-instances, pour permettre de lancer plusieurs instances de Distillat
  en parallèle (une clé différente chacune, usage régulier prévu par
  l'utilisateur) : verrou par profil de clé API (pour qu'une instance ne
  réutilise pas par erreur un profil déjà actif ailleurs) et verrou par livre
  (voir plus bas). Toute la mécanique est commune (`_acquire_lock()`/
  `_is_locked_elsewhere()`/`_release_lock()`, paramétrées par le chemin du
  fichier de verrou), les fonctions publiques par type de verrou n'étant que
  des façades qui résolvent ce chemin. Un fichier
  `.profile_lock_<id_profil>.json` (dossier `config.get_settings_dir()`)
  contient le PID du processus qui détient le
  verrou, sa date de création (`psutil.Process.create_time()`) et le nom de
  la machine (contenu commun avec les marqueurs d'instance, voir
  `_owner_content()`). `acquire_profile_lock(profile_id)` réussit si le
  fichier est absent, ou si son propriétaire n'est plus vivant
  (`_owner_is_alive()`, basé sur psutil - un simple `os.kill(pid, 0)` n'est
  pas fiable sous Windows contrairement à Unix - détecte ainsi un verrou
  orphelin laissé par une instance qui aurait planté sans le libérer
  proprement, avec deux précautions ajoutées à l'audit du 2026-07-22 : un
  PID réutilisé par Windows pour un processus étranger est démasqué par la
  comparaison des dates de création, plutôt que de laisser le profil marqué
  "utilisé" indéfiniment ; et un fichier venant d'une autre machine -
  hostname différent, cas d'un %APPDATA% itinérant partagé - est considéré
  comme détenu, faute de pouvoir vérifier un processus distant) ; échoue
  sans écraser le verrou si un autre processus vivant le détient déjà. La
  création du fichier de verrou est atomique (`os.O_CREAT | os.O_EXCL`,
  avec boucle de relecture si une autre instance gagne la course - audit du
  2026-07-22) : l'ancien enchaînement lire-vérifier-écrire laissait deux
  instances lancées simultanément lire toutes deux "verrou absent" puis
  s'attribuer toutes deux le même profil, donc la même clé API et le même
  fichier de quota. Cette création atomique ne suffisait pas : une instance
  lisant le verrou pendant qu'une autre le créait le croyait vide ou orphelin,
  le supprimait et prenait sa place (30 à 50 % des demandes simultanées,
  mesuré le 2026-12-15). Prise et relâchement de tout verrou (profil, livre,
  ouverture) passent donc par `_exclusive_access()` (octet verrouillé du
  fichier dédié `.acquire.lock`, libéré par Windows en cas de plantage,
  best-effort après 5 s), et la suppression d'un fichier de verrou est
  retentée pendant 1 s s'il est en cours de lecture par une autre instance
  (`_remove_lock_file()`). `acquire_profile_lock()` échoue aussi (False) si le
  fichier de verrou ne peut pas être réellement écrit sur disque, plutôt
  que de retourner une fausse possession invisible des autres instances.
  `release_profile_lock(profile_id)` ne
  supprime le verrou que s'il appartient bien au processus courant, pour ne
  jamais effacer par erreur celui d'une autre instance qui l'aurait
  entre-temps repris après un crash de la nôtre. `is_profile_locked_elsewhere(profile_id)`
  (ajoutée à l'audit du 2026-07-22) est une simple lecture, sans jamais
  prendre ni relâcher de verrou par effet de bord : utilisée par
  `ProfilesDialog._reload_list()` pour le seul affichage du suffixe "utilisé
  par une autre fenêtre" dans la liste, qui appelait auparavant
  `acquire_profile_lock()`/`release_profile_lock()` par commodité - un
  acquire/release réel, même bref, pouvait perturber une autre instance en
  train de résoudre son propre profil au même instant via
  `_resolve_active_profile()` ci-dessous (lui faisant croire à tort que le
  profil venait d'être libéré puis repris). `acquire_profile_lock()` reste
  utilisé par `main_window.MainWindow._resolve_active_profile()` (attribution
  automatique du premier profil libre au démarrage, parcouru dans l'ordre de
  `config.list_profiles()`) et par `ProfilesDialog` pour les actions qui
  agissent réellement sur un profil (Modifier/Supprimer/Utiliser), et libéré
  dans `MainWindow.closeEvent()`.

  Verrou par livre (`acquire_book_lock()`/`is_book_locked_elsewhere()`/
  `release_book_lock()`, ajouté le 2026-07-22, fichier
  `.book_lock_<hash>.json` où `<hash>` est le SHA-256 du texte extrait, voir
  `generation_resume.compute_book_hash()`) : garantit que deux instances ne
  génèrent jamais la fiche du même livre en même temps, qu'il s'agisse de
  deux premières générations lancées en parallèle ou de la reprise du même
  état interrompu depuis plusieurs fenêtres (chacune consommerait sinon du
  quota pour produire une fiche identique et, en cas de nouvel échec partiel,
  réécrirait tour à tour le même fichier `.generation_resume_<hash>.json`
  avec sa propre progression, en "dernier qui écrit gagne"). Pris par
  `SummarizeWorker.run()` juste après le calcul du hash et avant tout appel à
  Gemini, libéré dans son `finally` en cas d'échec, par
  `MainWindow._discard_draft()` en cas de succès (ou par
  `main_window._confirm_abort_running_generation()` après un `terminate()`) ;
  `is_book_locked_elsewhere()` (lecture seule, mêmes raisons que
  `is_profile_locked_elsewhere()`) sert au rafraîchissement en direct de
  `PendingResumesDialog` et au refus anticipé de `_on_summarize_clicked()`
  quand un état de reprise fournit déjà le hash. Un crash laisse un verrou
  orphelin, démasqué comme pour les profils par `_owner_is_alive()`.
  Depuis le 2026-08-01, ce même verrou est aussi pris plus tôt qu'avant, dès
  la simple sélection d'un livre correspondant à un état de reprise en
  attente (`MainWindow._lock_selected_resume_state()`, appelée par
  `_on_file_selected()`) et non plus seulement au clic sur "Résumer" : sans
  cela, deux instances pouvaient sélectionner le même livre en attente sans
  aucun avertissement tant qu'aucune n'avait lancé sa génération. Relâché par
  `MainWindow._release_selection_lock()` (retrait du fichier, sélection d'un
  autre fichier, fermeture de la fenêtre) ou juste avant `worker.start()`
  dans `_on_summarize_clicked()` - le worker reprend alors aussitôt le même
  verrou de son propre côté (`acquire_book_lock()`, même PID donc succès
  immédiat), sans jamais laisser de fenêtre où le livre apparaîtrait
  déverrouillé entre les deux. Voir aussi le paragraphe dédié dans
  `MainWindow` plus bas pour `pending_resumes_button` et le message
  `"resumes_changed"` diffusé sur le canal `QLocalServer`/`QLocalSocket`.

  Verrou de réservation d'ouverture (`acquire_open_target_lock(pid)`/
  `release_open_target_lock(pid)`, ajouté avec l'ouverture par double-clic
  d'un `.dstl`, fichier `.open_target_lock_<pid>.json`) : même mécanique que
  les deux verrous ci-dessus, mais réserve non pas une ressource applicative
  (profil, livre) mais le droit exclusif, pour un process candidat de
  `main.py`, d'interroger puis éventuellement de router un fichier vers
  l'instance de ce PID. Pris juste avant d'envoyer `"is_empty?"` sur son
  canal `QLocalServer`, relâché aussitôt après (que la réponse soit
  `"empty"`, `"busy"`, ou un timeout) : empêche deux fichiers `.dstl`
  ouverts en rafale de cibler la même instance vide en même temps, ce qui
  aurait pu lui faire recevoir deux chemins différents avec un résultat final
  dépendant de l'ordre d'arrivée. Voir la logique complète dans `main.py`
  ci-dessus et le protocole `"is_empty?"`/`"open_report:<chemin>"` du canal,
  détaillé dans la section `MainWindow` plus bas.

  Mécanisme distinct (ajouté le 2026-07-22 avec le bouton "nouvelle
  instance" du header de `MainWindow`, à droite du titre) : comptage des
  instances Distillat vivantes, indépendant du profil - une instance sans
  profil actif (aucun profil libre, ou aucun profil encore créé) ne détient
  aucun verrou de profil, donc serait invisible à un comptage basé
  uniquement sur `acquire_profile_lock()`. Un fichier `.instance_<pid>.json`
  par instance (`register_instance()`, appelée dans `MainWindow.__init__()`
  juste après la construction de `quota_tracker` ; `unregister_instance()`,
  appelée dans `closeEvent()`) contient les mêmes informations de
  propriétaire que les verrous de profil (PID, date de création, machine).
  `list_alive_instance_pids()` (ajoutée le 2026-07-30) parcourt tous ces
  fichiers, ne retient que les PID dont le propriétaire est vivant (même
  `_owner_is_alive()` que ci-dessus, donc robuste lui aussi à la réutilisation
  d'un PID), et supprime au passage les marqueurs orphelins trouvés (instance
  qui a planté sans se désinscrire) plutôt que de les laisser s'accumuler
  indéfiniment - même esprit que `gemini_client._trim_api_requests_log()`.
  `count_alive_instances()` n'est plus qu'une façade `len(list_alive_instance_pids())` :
  la liste des PID (pas seulement leur nombre) est nécessaire depuis le
  2026-07-30 pour cibler les canaux `QLocalServer` de chaque instance à
  notifier lors de l'ouverture d'une nouvelle fenêtre (voir
  `local_server_name_for_pid()` ci-dessous et le paragraphe dédié dans
  `MainWindow` plus bas). `MAX_INSTANCES = 4` (plafond fixe, pas un réglage
  utilisateur) : vérifié par `MainWindow._on_new_instance_clicked()` avant de
  lancer un nouveau processus, avec un message si la limite est atteinte ; ce
  n'est pas une contrainte de ressource par compte Google comme pour les
  profils, juste un plafond d'ergonomie pour ne pas se retrouver avec un
  nombre de fenêtres difficilement gérable à l'écran.

  `local_server_name_for_pid(pid)` (ajoutée le 2026-07-30) : nom déterministe
  du canal `QLocalServer`/`QLocalSocket` d'une instance (`"Distillat_instance_<pid>"`),
  utilisé par `MainWindow` pour que chaque fenêtre écoute son propre canal et
  que le bouton "nouvelle instance" notifie explicitement les autres fenêtres
  vivantes qu'un lancement démarre ou se termine (voir le paragraphe dédié
  dans `MainWindow` plus bas) - à la place d'un fichier de verrou partagé
  entre process, dont une première tentative s'est révélée sujette à
  plusieurs conditions de course non résolues (verrous orphelins mal
  détectés à cause de processus "lanceurs" `python.exe` d'un venv qui se
  terminent avant le vrai enfant, comptage lu par plusieurs process avant
  qu'aucun marqueur n'existe encore).

- **`app/i18n.py`** : internationalisation (français/anglais). Traductions
  chargées depuis `locales/fr.json`/`locales/en.json` (clés imbriquées par
  fenêtre/module, `.format()` pour les portions dynamiques - même mécanisme
  que les prompts Gemini), embarqués à la compilation comme `LICENSE` (voir
  `distillat.spec`). `detect_system_language()` implémente la logique en 3 cas
  de la règle 7 de `CLAUDE.md`. `init_language()` (appelé une seule fois par
  `main.py`, avant toute construction de fenêtre) charge la langue déjà
  enregistrée (`config.load_language_setting()`) ou la détecte depuis le
  système au premier démarrage. `set_language()` bascule l'état global
  (`_current_language`/`_current_translations`) et permet un changement à
  chaud sans redémarrage : `main_window.MainWindow.retranslate_ui()` réapplique
  alors tous les textes statiques déjà construits. `tr(key, **kwargs)` résout
  une clé (ex. `"main_window.save_button"`) dans la langue actuellement
  chargée ; toutes les clés existent dans les 2 langues dès leur création,
  donc pas de mécanisme de repli par clé manquante. `tr_in(language, key,
  **kwargs)` (2027-01-02) fait de même dans une langue donnée, pour les textes
  qui suivent la langue de la fiche et non celle de l'interface.
  `install_qt_menu_translator(app)` (appelé par `main.py` juste après la
  création de `QApplication`) installe un `QTranslator` qui traduit les menus
  contextuels intégrés de Qt (Annuler/Copier/Coller des champs de texte,
  adresse d'un lien, champs numériques, barres de défilement), sinon affichés
  en anglais. Ses textes viennent de la section `qt_menus` de
  `locales/*.json`, dont les clés sont les textes anglais d'origine de Qt (à
  ne pas modifier, `&` compris). Il ne couvre que les classes listées dans
  `_QT_MENU_CONTEXTS` : les boutons standard Qt restent non traduits, la
  règle 3 de `CLAUDE.md` s'applique toujours.

- **`app/epub_parser.py`** : extrait texte + table des matières d'un EPUB via
  `ebooklib`/`BeautifulSoup`. Découpe par chapitre (titre pris dans la TOC, ou
  un titre de repli traduit à défaut) ; extrait la couverture. Titre absent ou
  vide : nom du fichier, comme pour un PDF. `_get_authors()` garde tous les
  auteurs, séparés par des virgules, sauf ceux dont l'EPUB précise un autre rôle
  que `aut` (attribut `opf:role` en EPUB 2, `<meta property="role">` en EPUB 3) ;
  si aucun auteur ne reste, tous les noms sont gardés (2027-01-02). Retourne
  un `BookContent` (titre, auteur, texte intégral, liste de `Chapter`,
  couverture). `_check_uncompressed_size()` (appelée en tout premier par
  `parse_epub()`, ajoutée à l'audit de sécurité du 2026-07-22) lit uniquement
  le répertoire central du zip (aucune décompression, coût quasi nul) et
  refuse avec un message traduit tout EPUB dont la somme des tailles
  décompressées déclarées dépasse `_MAX_UNCOMPRESSED_EPUB_BYTES` (500 Mo,
  très au-dessus de tout livre légitime) : sans ce plafond, une "bombe zip"
  (fichier minuscule sur disque, gigantesque décompressé) épuisait la mémoire,
  `ebooklib` chargeant tout le contenu en mémoire. Le contrôle est fiable
  (zipfile, utilisé par `ebooklib`, refuse de lire au-delà de la taille
  déclarée d'une entrée : mentir sur les tailles ne le contourne pas), et un
  fichier illisible ou qui n'est pas un vrai zip est laissé passer tel quel,
  `read_epub()` levant alors sa propre erreur comme avant. `read_epub()` passe explicitement `options={"ignore_ncx":
  False}` pour continuer à s'appuyer sur le NCX (table des matières EPUB2)
  même sur les versions récentes d'`ebooklib` (0.20+) où ce comportement n'est
  plus le défaut ; à ne pas retirer sans vérifier que la table des matières
  reste correctement extraite sur des EPUB2 legacy n'ayant pas de Navigation
  Document EPUB3. `read_epub()` est appelé dans un `try/except
  (zipfile.BadZipFile, KeyError)` (ajouté le 2026-07-31) : un EPUB dont le
  manifeste interne (`content.opf`) référence une ressource absente de
  l'archive fait lever à `ebooklib`/`zipfile` une `KeyError` brute au message
  technique (ex. "There is no item named '...' in the archive"), remplacée
  ici par un message traduit (`epub_parser.corrupted_archive`) invitant à
  retélécharger ou réparer le fichier - EPUB corrompu/mal formé, pas un bug
  Distillat.
  Deux pièges d'`ebooklib` contournés le 2026-12-15 : le texte est lu dans
  `item.content` (page d'origine), jamais `get_content()`, qui reconstruit la
  page en perdant le texte placé avant la première balise de `<body>` ; et
  `book.toc` est un `Link` seul, non itérable, quand la table des matières NCX
  est vide. `_html_to_text()` décode donc elle-même la page (UTF-8, sinon
  l'encodage déclaré) et ignore le `<title>` de l'en-tête.
  `_find_cover_image_bytes()` (beaucoup d'EPUB ne taguent pas proprement leur
  couverture) essaie dans l'ordre : type `ITEM_COVER`, métadonnée OPF
  `<meta name="cover">` (rangée par `ebooklib` sous "meta" et non "cover",
  donc jamais reconnue avant le 2026-12-15 ; ignorée si elle désigne une page
  au lieu d'une image), nom/id d'image contenant "cover", nom d'image
  commençant par "fc" ou contenant "front" (convention "front cover"/"rear
  cover" rencontrée sur certains EPUB, ex. constaté le 2026-07-22 sur un EPUB
  nommant ses images `fc_750px.jpg`/`rc_750px.jpg` sans aucune des 3 premières
  stratégies applicable), puis deux replis ajoutés le 2026-07-23 pour les EPUB
  sans métadonnée ni nom de fichier exploitable : la première image trouvée
  dans un document XHTML dont le nom/id contient "cover" (motif EPUB3 où la
  couverture est une page XHTML dédiée, image encapsulée plutôt que déclarée
  comme item image nu), puis en tout dernier recours la première image
  trouvée dans le premier document du spine (hors nav), à l'instar de ce que
  fait un lecteur EPUB classique (la couverture est presque toujours la
  première page visuelle du livre). Ces deux derniers replis passent par
  `_first_image_in_document()`, qui résout le `src`/`href` relatif trouvé
  dans le HTML par rapport au dossier du document via `posixpath` (le href
  d'une image dans le XHTML est relatif au fichier XHTML qui la référence,
  pas à la racine de l'EPUB), puis recherche l'item correspondant via
  `book.get_item_with_href()` ; l'attribut `xlink:href` des images SVG est
  aussi reconnu (`html.parser` le garde sous ce nom, distinct de `href`,
  2026-12-15). Si toutes les stratégies échouent, la fiche
  reste sans couverture automatique mais l'utilisateur peut en définir une
  manuellement depuis l'UI (voir `main_window.py` ci-dessous).

- **`app/pdf_parser.py`** : extrait le texte d'un PDF via `pypdf`, page par
  page ; les PDF n'ayant pas de structure de chapitres fiable, le texte est
  découpé arbitrairement par blocs de 20 pages contenant du texte
  (`PAGES_PER_CHAPTER` ; les titres "Pages X-Y" portent les numéros réels des
  pages, celles sans texte étant écartées sans décaler la suite, 2026-12-15) pour
  réutiliser le même traitement par lots qu'un gros EPUB. La couverture est
  la première page du PDF rendue en image (via `pypdfium2`), quel que soit son
  contenu réel. Un PDF protégé par mot de passe lève le message traduit
  `pdf_parser.password_protected` (2026-12-15). Retourne aussi un
  `BookContent`.

- **`app/cover_image.py`** : redimensionne (max 600px de large) et recompresse
  en JPEG (qualité 85) les images de couverture avant stockage, pour éviter des
  fiches JSON inutilement lourdes. `shrink_cover_image()` absorbe
  `UnidentifiedImageError`/`OSError`/`Image.DecompressionBombError` (renvoie
  les bytes d'origine) : une couverture illisible ou piégée ne doit jamais
  faire échouer tout le parsing du livre. `cover_thumbnail()` produit la petite
  version (400 px de haut) gardée par la bibliothèque, ou `None` si l'image est
  illisible.

- **`shell_thumbnail/`** (gestionnaire de miniatures `.dstl` de
  l'Explorateur, C++ natif, enregistré par
  `config.ensure_dstl_thumbnail_handler()` ci-dessus) :
  - `DistillatThumbs.cpp` : objet COM implémentant `IInitializeWithStream`
    + `IThumbnailProvider`. Choix délibéré de `IInitializeWithStream`
    (plutôt que `IInitializeWithFile`) : Windows exécute alors le
    gestionnaire dans un processus isolé (`dllhost.exe`), jamais dans
    `explorer.exe`, si bien qu'une fiche corrompue ou piégée ne peut pas
    faire planter l'Explorateur. Lit le fichier (plafond 64 Mo), cherche la
    clé JSON `"cover_image_base64"` (ignorée si ses guillemets sont échappés,
    c'est-à-dire si elle apparaît dans un texte de la fiche), applique le
    même plafond de 20 millions de caractères que
    `book_report.MAX_COVER_B64_LENGTH`, décode le base64
    (`CryptStringToBinaryA`) puis l'image via WIC (JPEG et tout autre format
    reconnu par Windows, au cas où une couverture n'aurait pas été
    recompressée par `shrink_cover_image()`), la réduit (jamais
    d'agrandissement) pour que son plus grand côté tienne dans la taille
    demandée en gardant les proportions, et renvoie un bitmap 32 bits.
    Fiche sans couverture (`null`), illisible ou hors plafond : échec
    (`E_FAIL`), Windows affiche alors l'icône `.dstl` habituelle. N'exporte
    que `DllGetClassObject`/`DllCanUnloadNow` (pas de `DllRegisterServer` :
    l'enregistrement est fait côté Python).
  - `DistillatThumbs.def` : exports et nom de la bibliothèque
    (`LIBRARY DistillatThumbs`).
  - `build_dll.bat` : compile en x64 (obligatoire pour l'Explorateur 64
    bits) avec CRT statique (`/MT`, aucune dépendance au runtime Visual
    C++), en localisant MSVC via `vswhere`. Fichiers intermédiaires dans
    `%TEMP%`.
  - `bin/DistillatThumbs.dll` : DLL compilée, **conservée dans le dépôt**
    (choix de l'utilisateur, 2026-12-13) pour que le mode développement la
    trouve et que `build.py` n'ait jamais besoin du compilateur C++. Déclarée
    dans les `datas` de `distillat.spec` (et non `binaries`, pour qu'UPX ne
    la compresse pas), au même chemin relatif `shell_thumbnail/bin/`.
  - La miniature n'apparaît que dans les vues "Icônes moyennes" et plus
    grandes et dans le volet de visualisation ; Windows met les miniatures en
    cache (`thumbcache`), une couverture modifiée peut donc continuer
    d'afficher l'ancienne image un moment.

- **`app/gemini_client.py`** (coeur de la génération) : utilise le SDK
  `google-genai` (migré depuis `google-generativeai` le 2026-07-21, dépôt
  d'origine archivé par Google au profit de ce SDK unifié - voir
  `CHANGELOG.md`). Un seul `genai.Client` module-level (`configure()`), créé
  avec la clé API et `_HTTP_OPTIONS_NO_RETRY` ; pas d'équivalent du
  `genai.configure()` global de l'ancien SDK, ni de `GenerativeModel` par
  appel : `model=` est passé explicitement à chaque appel
  (`_client.models.generate_content(...)`/`count_tokens(...)`), résolu depuis
  le paramètre `model` propagé de bout en bout (voir ci-dessous), avec
  `MODEL_NAME` comme valeur par défaut.
  - `MODEL_NAME = "gemini-4-hydrogen"` (`gemini-3.7-flash` jusqu'au 2026-11-20,
    `gemini-3.6-flash` jusqu'au 2026-08-23, `gemini-3.5-flash` jusqu'au
    2026-07-23)
    reste la valeur par défaut/de rétrocompatibilité, mais depuis le
    2026-07-22 (choix de modèle Gemini par profil, voir `app/config.py`
    ci-dessus) le modèle réellement utilisé est
    choisissable par profil et propagé en paramètre explicite `model: str`
    à travers toute la chaîne d'appel (`main_window` -> `worker.SummarizeWorker`
    -> `gemini_client.generate_book_report()`/`_generate_book_report_impl()`
    -> `_call_gemini()`/`count_tokens()`/`_split_chapters_into_batches()`),
    même mécanisme que `profile_id` pour la résolution des prompts
    personnalisés - pas de variable globale mutable, pas de singleton.
    `AVAILABLE_MODELS: list[ModelInfo]` est le registre centralisé des
    modèles proposés au choix (`ModelInfo(name, max_input_tokens,
    max_tokens_per_request)`), résolu par nom via `get_model_info(name)`
    (repli sur le premier élément de la liste si le nom stocké dans un vieux
    profil ne correspond à aucune entrée connue, ex. modèle retiré depuis).
    Ajouter ou retirer un modèle proposé se limite à modifier cette liste :
    `gemini-3.6-flash`, `gemini-3.8-flash` et `gemini-4-hydrogen` (ajouté le
    2026-11-20) y partagent aujourd'hui les mêmes valeurs
    (`max_input_tokens=900_000`, `max_tokens_per_request=200_000`), par choix
    documenté en commentaire (fenêtre de contexte et quotas gratuits
    5 RPM / 250 000 TPM / 20 RPD identiques vérifiés le 2026-11-20), pas par
    oubli - à revoir si un futur modèle aux caractéristiques différentes est
    ajouté. `gemini-4-hydrogen` a une fenêtre de 1 048 576 tokens unifiée
    (entrée, réflexion et sortie partagent le même budget), contrairement aux
    modèles 3.x : `max_input_tokens=900_000` y laisse environ 148 000 tokens
    pour la réflexion et la réponse, au-delà de son plafond de sortie
    synchrone de 65 536 tokens. Les autres changements d'API de Gemini 4
    (paramètres `temperature`/`top_p`/`top_k` ignorés, niveau de réflexion
    `minimal` refusé, cache explicite non supporté) ne concernent pas
    Distillat, qui n'envoie que `response_mime_type="application/json"` et,
    pour les modèles qui le définissent, un niveau de réflexion.
    `ModelInfo.thinking_level` (ajouté le 2026-11-20, `None` par défaut =
    niveau choisi par Google, aucun `thinking_config` envoyé) force ce niveau
    via `_generation_config(json_mode, model)`, qui construit la
    `GenerateContentConfig` de chaque appel `generate_content` (remplace
    l'ancienne constante `_JSON_GENERATION_CONFIG`). Seul
    `gemini-4-hydrogen` le définit (`ThinkingLevel.MEDIUM`, demande de
    l'utilisateur) : Google y règle la réflexion sur `high` par défaut
    (contre `medium` pour `gemini-3.8-flash`), or les tokens de réflexion
    sont décomptés du même plafond de 65 536 tokens de sortie que la
    réponse, d'où un risque de fiche JSON tronquée sur les gros livres. Le
    niveau n'est appliqué que si le nom du modèle correspond exactement à
    une entrée de la liste (jamais via le repli de `get_model_info()` sur un
    nom inconnu).
    `gemini-3.5-flash` et `gemini-3.7-flash`, dépréciés par Google le
    2026-10-08 (requêtes redirigées côté serveur vers `gemini-3.6-flash` et
    `gemini-3.8-flash` respectivement, sans coupure de l'endpoint), ont été
    retirés de la liste le 2026-11-20. Un profil encore enregistré avec l'un
    d'eux continue de fonctionner (le nom est envoyé tel quel à l'API, qui
    redirige), `get_model_info()` retombe sur le premier élément de la liste
    et le label du profil actif passe en orange (modèle différent de
    `MODEL_NAME`, voir `main_window.py`). Page officielle à surveiller pour
    la disponibilité et la dépréciation des modèles Gemini (déclenche la mise
    à jour de `AVAILABLE_MODELS`/`MODEL_NAME`) :
    https://aistudio.google.com/docs/deprecations (anciennement
    https://ai.google.dev/gemini-api/docs/deprecations, qui y redirige
    désormais) - surveillée via une alerte externe VisualPing (pas de
    vérification automatique dans l'application). Le mode JSON forcé
    (`response_mime_type="application/json"`, pour fiabiliser le JSON en
    sortie) est un `genai_types.GenerateContentConfig` passé en paramètre
    `config=` de chaque appel de génération (construit par
    `_generation_config(json_mode, model)`, qui y ajoute aussi le niveau de
    réflexion propre au modèle s'il en définit un, voir ci-dessus), pas un
    modèle séparé comme avec l'ancien SDK.
  - `generate_book_report()` est le point d'entrée : compte les tokens du
    texte intégral, puis deux cas selon ce compte, plus un repli particulier
    au sein du second (voir plus bas) :
    - **Texte tient dans `max_tokens_per_request` du `ModelInfo` résolu (200k
      pour les trois modèles actuels)** : un seul appel
      combiné demandant résumé court + détaillé + personnages + analyse en
      JSON (`_full_report_prompt`, prompt par défaut `full_report`).
    - **Texte trop long** : `_split_chapters_into_batches()` répartit les
      chapitres en lots consécutifs tenant chacun sous `max_tokens_per_request`
      (le plus de chapitres possible par lot, pour limiter le nombre de
      requêtes - le quota RPD du palier gratuit est très serré). Chaque lot
      est résumé en un appel JSON (`_chapter_summary_prompt`, prompt par
      défaut `chapter_summary`, un résumé par chapitre du lot dans la
      réponse ; un résumé vide est toléré sans erreur - chapitre sans contenu
      narratif, ex. "Du même auteur" - et simplement absent de la
      consolidation). Une seule requête finale (`_consolidation_prompt`,
      prompt par défaut `consolidation`) reçoit ensuite tous les résumés de
      chapitre et produit en une fois résumé court + détaillé + personnages +
      analyse - jamais le texte intégral, déjà couvert par ces résumés. Il
      n'y a pas de troisième cas ni de découpage séparé pour
      personnages/analyse : cette simplification est volontaire, voir
      l'historique de conversation du 2026-07-19 si une réintroduction de
      complexité est envisagée.
      - **Chapitre trop long (2027-01-02)** : un chapitre dépassant à lui seul
        `max_tokens_per_request` (ex. EPUB dont tout le texte tient dans une
        page) est découpé par `_split_oversized_chapter()` en parties titrées
        "... (partie 1/3)", traitées ensuite comme des chapitres. Coupure entre
        deux paragraphes, à défaut entre deux mots (`_cut_text()`) ; une partie
        encore trop longue est redécoupée. Avant, il partait en une seule
        requête, refusée à chaque essai (429). Sa première partie ouvre
        toujours un nouveau lot : ne pas la joindre au lot précédent, ce qui
        décalerait les lots déjà faits d'une reprise enregistrée avant ce
        découpage.
      - **Chapitres omis par Gemini (2026-12-15)** : si un lot renvoie un
        nombre d'entrées différent du nombre de chapitres,
        `_parse_chapter_summaries_batch_json()` réaligne par titre
        (`_match_summaries_by_title()`), avec repli sur la position si un
        titre n'est pas reconnu. Un chapitre sans entrée reçoit un résumé
        `None` (à distinguer de `""`, chapitre traité mais sans contenu
        narratif), conservé dans l'état de reprise (`null`) et listé en fin de
        génération dans `BookReport.missing_chapters` (jamais persisté),
        affiché en avertissement par `main_window._on_finished_ok()`. Choix
        d'avertir plutôt que d'échouer : un nouvel essai coûterait une requête
        sur un quota serré, sans garantie de résultat.
      - **Repli si un seul lot** : `count_tokens(full_text)` (mesuré en bloc,
        décide du cas ci-dessus) et la somme des `count_tokens(chapter.text)`
        (mesurée chapitre par chapitre par `_split_chapters_into_batches()`)
        peuvent diverger légèrement selon le découpage soumis au tokenizer,
        pour un même texte au caractère près (`full_text` n'est que la
        concaténation des `chapter.text`, voir `epub_parser.parse_epub()`).
        Un livre tout juste au-dessus de 200k tokens en comptage bloc peut
        donc voir ses chapitres tenir malgré tout en un seul lot une fois
        comptés séparément puis additionnés. Si `_split_chapters_into_batches()`
        ne produit qu'un seul lot **et** qu'aucune reprise n'est en cours
        (`resume_chapter_summaries` vide - une reprise implique
        `batches_total >= 2`, voir plus bas, donc ce cas ne peut de toute
        façon pas coexister avec un lot unique), `generate_book_report()`
        traite ce lot comme le cas "une seule requête" ci-dessus
        (`_full_report_prompt` sur `full_text`) plutôt que d'enchaîner
        résumé-de-lot puis consolidation séparée : même texte envoyé au
        final, une requête Gemini économisée. Aucun risque de dépassement
        TPM introduit par ce repli : `max_tokens_per_request` (200k) garde
        déjà 50k tokens de marge sous la vraie limite TPM (250k), largement
        suffisante pour couvrir l'écart de comptage et les instructions
        ajoutées par `_full_report_prompt`. Décidé en conversation le
        2026-07-22 suite à un livre affichant "lot de chapitres 1/1" dans
        l'UI - comportement correct mais déroutant sans cette explication.
    - **`max_tokens_per_request` (200k) vs `max_input_tokens` (900k) du `ModelInfo` résolu** : ne
      pas confondre les deux (bug corrigé le 2026-07-19, à l'époque constantes
      globales `MAX_TOKENS_PER_REQUEST`/`MAX_INPUT_TOKENS`, devenues champs de
      `ModelInfo` le 2026-07-22). `max_input_tokens`
      documente la fenêtre de contexte du modèle (limite haute, rarement
      atteinte) ; `max_tokens_per_request` est la vraie contrainte
      opérationnelle, calée avec marge sous la limite de débit par minute
      (TPM) du palier gratuit constatée sur le dashboard AI Studio - c'est
      elle qui dimensionne un appel unique, sous peine de saturer le TPM à
      elle seule dès le premier appel même sans historique de requêtes.
    - **Reprise après échec partiel** : si un lot échoue (quota, réponse
      illisible...) après qu'au moins un lot a déjà été résumé avec succès,
      `generate_book_report()` lève `PartialGenerationError` (sous-classe de
      `GeminiError` portant `chapter_summaries`/`batches_done`/
      `batches_total`/`token_count`) au lieu de laisser filer l'erreur brute
      et perdre ce travail. Les paramètres
      `resume_chapter_summaries`/`resume_batches_done`/`resume_token_count`
      permettent de reprendre à partir d'un lot donné sans reformuler les
      précédents ; `resume_token_count` (2026-08-07) évite en particulier de
      recompter les tokens du texte intégral du livre (`count_tokens()`,
      dont le résultat conditionne le
      découpage en lots et l'affichage de progression) à chaque reprise,
      puisqu'il est déjà connu depuis la tentative précédente, et
      `resume_batches` (2027-01-02) de recompter chaque chapitre. Voir
      `app/generation_resume.py` (persistance de cet état
      dans `.generation_resume_<hash>.json`, un fichier par livre, dossier de
      config, lié au livre par hash SHA-256 du texte extrait) et
      `app/worker.py`/`app/main_window.py` (sauvegarde sur échec, proposition
      de reprise au clic sur "Résumer" si le fichier sélectionné correspond,
      et au démarrage de l'application via `PendingResumesDialog` si un ou
      plusieurs livres sont en attente). Depuis le 2026-12-15, l'état est
      aussi sauvegardé après chaque lot réussi (paramètre `on_batch_done` de
      `generate_book_report()`, fourni par `SummarizeWorker.run()`) : une
      fermeture ou un plantage de l'application ne passe par aucune
      exception, donc jamais par `PartialGenerationError`. L'état est remplacé
      par un brouillon en fin de génération réussie, reprise ou non (voir
      `app/generation_resume.py`). Depuis le 2026-07-22 (choix de modèle
      par profil), `ResumeState`/le JSON persisté incluent aussi le modèle
      utilisé pour cette génération (`model`, repli sur `MODEL_NAME` si absent
      d'un ancien fichier) : `worker.SummarizeWorker.run()` fait primer ce
      modèle d'origine sur le modèle actuellement actif du profil dès qu'une
      reprise correspond au livre en cours, pour ne jamais mélanger dans une
      même fiche des résumés de chapitres produits par deux modèles
      différents - le modèle actif du profil ne s'applique qu'à la prochaine
      génération lancée sur un livre neuf, sans reprise en attente. Depuis le
      2026-08-07, `ResumeState`/le JSON persisté incluent aussi `token_count`
      (0 par défaut si absent d'un ancien fichier, auquel cas
      `_generate_book_report_impl()` le recalcule comme avant plutôt que
      d'utiliser un 0 littéral).
  - `_call_gemini()` effectue un seul appel, sans retry automatique (voir
    historique de conversation du 2026-07-19 : c'est un choix délibéré,
    l'utilisateur doit recliquer lui-même sur "Résumer") : toute erreur API
    (quota RPM/TPM, quota RPD quotidien, service indisponible/erreur
    serveur/timeout (503/500/504), clé invalide (400 avec
    `error.details[].reason == "API_KEY_INVALID"`, ou 401/403)) échoue
    immédiatement. `google-genai` ne distingue plus ces cas par une classe
    Python dédiée par erreur (contrairement à l'ancien SDK
    `google-generativeai` : `ResourceExhausted`/`ServiceUnavailable`/etc.) :
    seulement deux sous-classes génériques de `genai_errors.APIError`
    (`ClientError` pour 4xx, `ServerError` pour 5xx), toutes deux exposant
    `exc.code` (l'entier HTTP) et `exc.details` (le corps JSON brut de
    l'erreur) ; `_friendly_error_message()` aiguille donc explicitement sur
    `exc.code`, et `_extract_quota_blocked_info()`/`_error_reason()` cherchent
    dans `exc.details["error"]["details"]` les blocs identifiés par leur clé
    `"@type"` (`QuotaFailure` pour le `quotaId` distinguant quota
    journalier/par minute, `RetryInfo` pour le délai de nouvelle tentative,
    `ErrorInfo` pour le `reason` d'une clé invalide) - vérifié empiriquement
    contre de vraies erreurs 429/400 le 2026-07-21 lors de la migration.
    Une réponse sans texte avec `finish_reason` `MAX_TOKENS` (budget de sortie
    consommé par la réflexion) lève `gemini_errors.truncated_response`, jamais
    le message de blocage de contenu (2026-12-15).
    Les erreurs réseau (connexion coupée, délai dépassé) ne sont pas des
    `APIError` : `google-genai` laisse remonter les exceptions `httpx`
    (`httpx.HTTPError`), converties depuis le 2026-12-15 en `GeminiError`
    (`gemini_errors.network_error`) par `_call_gemini()` et `count_tokens()`.
    Sans cette conversion, elles échappaient au `except GeminiError` qui
    produit `PartialGenerationError` et les lots déjà résumés étaient perdus.
    La requête est comptée par `record_call()`, sauf si la connexion n'a
    jamais été établie (`ConnectError`/`ConnectTimeout`).
    "Sans retry" vaut aussi au niveau du SDK : le `Client` est créé
    (`configure()`) avec `_HTTP_OPTIONS_NO_RETRY`
    (`HttpRetryOptions(attempts=1)`), car `google-genai` retente sinon
    lui-même jusqu'à 5 fois sur 408/429/5xx par défaut (contrairement à
    l'ancien SDK, ce comportement est ici documenté et configurable
    explicitement, plutôt qu'un comportement caché découvert dans le code
    source du paquet installé) - chaque tentative supplémentaire était une
    vraie requête comptée par Google (RPM/RPD) mais invisible pour
    l'application et son suivi de quota (découvert le 2026-07-21 en
    cherchant un écart entre compteur local et dashboard AI Studio avec
    l'ancien SDK ; même risque avec le nouveau si le retry par défaut restait
    actif). Ne pas retirer ce paramètre du `Client`. `count_tokens()` garde
    en revanche le retry par défaut du SDK, via `_COUNT_TOKENS_CONFIG`
    (`CountTokensConfig(http_options=HttpOptions())`, qui écrase le
    `retry_options` hérité du `Client` pour cet appel précis) : appel gratuit
    hors quota, le laisser retenter un 503 est sans conséquence et évite de
    faire échouer une génération pour un simple comptage.
    `quota_tracker.record_call()` est appelé aussi bien en cas de succès
    qu'en cas d'échec de cet appel (bug corrigé le 2026-07-21) : Google
    comptabilise la requête côté serveur (RPM/RPD) dès qu'elle est reçue,
    qu'elle réussisse ou échoue ensuite, donc le suivi local doit faire de
    même sous peine de diverger du dashboard AI Studio - c'est précisément ce
    qui se produisait avant ce correctif à chaque échec en cours de
    génération d'un livre en plusieurs lots. En cas d'échec, il n'y a pas de
    `response.usage_metadata` exploitable : les tokens d'entrée réellement
    envoyés sont alors estimés via `count_tokens()` sur le prompt
    (`estimated_input_tokens`, transmis par l'appelant : `token_count` déjà
    calculé pour le cas single-request, tokens du lot déjà calculés par
    `_split_chapters_into_batches()` pour un lot, ou un appel `count_tokens()`
    dédié pour la requête de consolidation, dont le prompt n'a pas de
    comptage préexistant) ; les tokens de sortie restent à 0, Gemini n'ayant
    rien généré. Voir aussi `app/quota_tracker.py` ci-dessous : `count_tokens()`
    lui-même est un appel gratuit sur un quota séparé, jamais compté dans le
    RPD/RPM suivi ici (vérifié empiriquement le 2026-07-21 : le RPD affiché
    par le dashboard AI Studio ne bouge pas après un appel `count_tokens()`),
    donc l'utiliser pour cette estimation ne coûte jamais de quota
    supplémentaire. `record_call()` n'étant crédité qu'au retour de l'appel
    réseau (succès ou échec), le compteur RPD/RPM affiché restait figé
    pendant toute la durée de cet appel (jusqu'à plusieurs minutes pour un
    gros livre), au point de sembler ne pas bouger du tout à l'envoi d'une
    requête sur un livre tenant en une seule requête (constaté par
    l'utilisateur le 2026-07-21). `quota_tracker.begin_request()` (juste
    avant `model.generate_content()`) et `end_request()` (dans un `finally`
    couvrant tout l'appel, y compris la validation de `response.text`) encadrent
    donc l'appel pour incrémenter/décrémenter `QuotaSnapshot.requests_in_flight`,
    un compteur strictement affiché (indicateur « (+N en cours) » à côté du
    compteur de requêtes du jour dans `main_window._update_quota_display()`),
    qui n'influence jamais `requests_today`/`_recent_calls` : seul
    `record_call()` fait foi pour le quota réel. L'accès à
    `response.text` est protégé contre le
    `ValueError` d'une réponse bloquée par les filtres de sécurité de Gemini
    (message dédié). `_friendly_error_message()`
    traduit chaque cas dans la langue actuellement choisie pour l'UI (via
    `tr()`, voir `app/i18n.py`) avec le code d'erreur d'origine entre
    parenthèses, en invitant à recliquer sur "Résumer" quand pertinent.
    Retourne aussi `error_kind` (`"daily_quota"`/`"rate_quota"`/`None`),
    indépendant de la langue du message : `main_window._on_failed()` s'appuie
    dessus (via le signal `SummarizeWorker.failed`, qui transmet désormais
    `(message, error_kind)`) pour adapter son comportement (ex : proposer une
    reprise), jamais en cherchant un mot-clé dans le message traduit, ce qui
    casserait selon la langue active.
  - **Journal d'appels API** (`_log_api_call()`, ajouté le 2026-07-21 pour
    diagnostiquer un écart inexpliqué entre le compteur local de requêtes
    quotidiennes et celui du dashboard AI Studio) : chaque appel réseau à
    Gemini écrit une ligne horodatée (ISO, en append, jamais écrasé) dans
    `debug_logs/api_requests.log`, préfixée par `pid=<PID>` juste après le
    timestamp (ajouté le 2026-07-22, support multi-instances) : ce fichier
    est partagé par toutes les instances de Distillat lancées sur la machine
    (`get_debug_logs_dir()` est unique, indépendant du mode de lancement,
    voir règle 8 de `CLAUDE.md`), leurs lignes s'entrelacent donc
    chronologiquement si plusieurs tournent en parallèle (usage prévu, voir
    `app/instance_lock.py`) ; ce préfixe, ajouté une seule fois dans
    `_log_api_call()` (donc sur chaque ligne sans avoir à modifier chacun des
    appelants), permet de filtrer après coup les lignes d'une seule instance
    (`grep "pid=12345"`). Événements consignés : paires
    `ENVOI`/`OK` (ou `ECHEC` avec le type d'exception) de chaque
    `generate_content` avec contexte (`full_report`,
    `chapter_summary_batch_i/N`, `consolidation`), tokens, durée et compteur
    `requetes_jour` après enregistrement ; chaque `count_tokens` (contexte
    `texte_integral`, `decoupage_chapitre_i/N` ou `consolidation`) ;
    `generation DEBUT`/`MODE`/`FIN`/`ECHEC` (marqueurs écrits par
    `generate_book_report()`, devenu une enveloppe de journalisation autour
    de `_generate_book_report_impl()` qui porte la logique) avec le numéro de
    version de l'application (`app.__version__.VERSION`, ajouté le
    2026-07-22 sur la ligne `generation DEBUT` - déjà présent par ailleurs sur
    `application DEMARRAGE`, voir plus bas), l'info de
    reprise, le mode retenu (`une_seule_requete` ou `decoupage_en_lots` avec
    `requetes_generation_attendues`) et les totaux `_api_call_totals`
    (appels de génération et de comptage séparés, plus le cumul
    `tokens_soumis_au_comptage`, remis à zéro à chaque DEBUT - état module
    sans verrou, valide car une seule génération à la fois) ;
    `reponse_illisible` (écrit par `_log_unparsable_response()`, avec le nom
    du fichier de réponse brute correspondant) ; et `application DEMARRAGE`
    (écrit par `main_window` via le point d'entrée public `log_api_event()`,
    avec version, nom de machine (`platform.node()`, pour attribuer son
    origine à un log recueilli sur un autre PC), nom du profil de clé API
    attribué à cette instance par `_resolve_active_profile()` (`"(aucun)"` si
    aucun profil n'a pu être attribué) et compteur quotidien rechargé - le
    pid, qui distingue déjà deux instances via le préfixe systématique décrit
    plus haut, n'a plus besoin d'être répété dans le message lui-même depuis
    le 2026-07-22). Jamais le contenu des prompts ni des réponses (volumineux
    et dérivé du livre traité, donc plus sensible que des métadonnées).
    Écriture best-effort (`except OSError: pass`) : ne doit jamais faire
    échouer un appel ni une génération. Purgé par `_trim_api_requests_log()`
    (ajouté le 2026-07-21) : au démarrage d'une génération (marqueur
    `generation DEBUT`), si le fichier contient déjà
    `API_REQUESTS_LOG_MAX_GENERATIONS` (5) occurrences de ce marqueur, tout ce
    qui précède la 2e occurrence est supprimé (donc le bloc complet du plus
    ancien livre, y compris un éventuel `application DEMARRAGE` initial qui le
    précédait) - le fichier ne contient donc jamais plus de 5 générations
    passées à la fois. Choix délibérément petit (le fichier doit rester
    collable tel quel dans une conversation pour diagnostic), au prix de ne
    couvrir qu'un historique court plutôt que toute la phase de diagnostic.
  - `_parse_json_object()` utilise `json.JSONDecoder().raw_decode()` (pas
    `json.loads()`) pour tolérer du contenu superflu après le premier objet
    JSON valide ; ce surplus est renvoyé séparément (`leftover`), jamais jeté
    silencieusement, et remonté jusqu'à `BookReport.extra_generated_text`.
    Renvoie aussi le texte complet nettoyé des fences (`stripped_text`) et la
    position de fin du premier objet (`end_index`), utilisés par
    `_leftover_has_richer_fields()` ci-dessous (4-uplet
    `(obj, leftover, stripped_text, end_index)`, les deux derniers champs
    ignorés par `_parse_chapter_summaries_batch_json()`, seul autre
    appelant). Si `raw_decode()` échoue, `_try_repair_stuttered_json()` tente une
    réparation ciblée d'un cas distinct et repéré le 2026-07-20 sur la requête
    de consolidation (`_consolidation_prompt`, la plus longue en sortie) :
    Gemini termine correctement la dernière valeur JSON puis, avant de placer
    l'accolade de fermeture, répète parfois quelques fragments de la toute
    fin du texte déjà produit (`finish_reason` reste `STOP`, confirmé par
    appel API réel : ce n'est pas une troncature par `max_output_tokens`,
    jamais fixé explicitement dans `_get_json_model()`). La réparation
    recoupe le texte ligne par ligne en partant de la fin (au plus
    `_STUTTER_REPAIR_MAX_LINES_DROPPED` lignes retirées), referme l'objet
    avec `}`, et ne retient une coupe que si `_looks_like_stutter()` reconnaît
    le texte retiré comme un bégaiement (court, et entièrement composé de
    fragments déjà présents dans la fin du texte accepté) ; sinon aucune
    réparation n'est tentée et l'erreur `GeminiError` normale remonte, pour ne
    jamais masquer un cas différent (ex. une vraie troncature en plein milieu
    d'une valeur). Si aucune coupe par la fin ne donne de JSON valide,
    `_try_repair_internal_stutter()` tente une seconde variante, repérée le
    2026-07-21 sur un lot de résumés de chapitres
    (`gemini_unparsable_chapter_summary_batch_20260721_164455_360147.txt`) :
    Gemini avait répété un fragment de la fin de la dernière valeur sur une
    ligne parasite puis avait quand même refermé correctement le JSON derrière
    (`}` + `]` + `}`), plaçant la ligne fautive au milieu du texte, hors de
    portée d'une coupe par la fin (qui emporterait aussi les fermetures
    légitimes ; et la refermeture par un unique `}` ne conviendrait de toute
    façon qu'à un bégaiement à la racine, pas à la structure imbriquée des
    lots de chapitres). Cette variante cherche un petit bloc de lignes contigu
    dans les `_STUTTER_REPAIR_MAX_LINES_DROPPED` dernières lignes dont la
    suppression seule (sans rien ajouter) rend le JSON valide, blocs les plus
    petits puis les plus proches de la fin d'abord, et ne retient un bloc que
    si `_looks_like_stutter()` le reconnaît comme un bégaiement du texte qui
    le précède ; contrairement à la coupe par la fin, un bloc refusé
    n'interrompt pas la recherche (il signifie seulement que ce n'était pas le
    bon emplacement). `_looks_like_stutter()` exige normalement que chaque
    mot du texte retiré se retrouve tel quel dans la fin du texte accepté,
    sauf en dessous de `_STUTTER_SHORT_FRAGMENT_LENGTH` (25 caractères
    normalisés) où le fragment est accepté sans cette correspondance
    mot-à-mot : ajouté le 2026-07-22 après un cas où Gemini avait coupé un
    mot en plein milieu dans son bégaiement (`"anation culturelle."` pour la
    fin de `"...profanation scientifique."`,
    `gemini_unparsable_consolidation_20260722_100958_322453.txt`), un mot
    tronqué ne pouvant par nature jamais se retrouver tel quel dans le texte
    déjà accepté. Dans les deux variantes, le texte de bégaiement retiré
    est renvoyé comme `leftover` (donc conservé dans
    `BookReport.extra_generated_text`, jamais jeté silencieusement). Si même
    ces réparations échouent, `_log_unparsable_response()`
    sauvegarde la réponse brute complète (avec le contexte d'appel -
    `"consolidation"`, `"chapter_summary_batch"` ou `"full_report"`, passé en
    paramètre `context_label` à travers `_parse_full_report_json()`/
    `_parse_chapter_summaries_batch_json()` - et l'erreur JSON rencontrée) dans
    un fichier distinct sous `config.get_debug_logs_dir()`
    (`%APPDATA%\Distillat\debug_logs\`, un fichier par échec, jamais écrasé),
    ajouté le 2026-07-21 après un premier cas de bégaiement non couvert par la
    réparation ci-dessus où la réponse brute avait été perdue dès l'affichage
    de l'erreur, empêchant tout diagnostic a posteriori. Écriture best-effort
    (`except OSError: pass`) : ne doit jamais empêcher la `GeminiError`
    normale de remonter à l'utilisateur. Purgé juste après l'écriture (même
    2026-07-21) : les fichiers `gemini_unparsable_*.txt` du dossier sont
    triés par date de modification, et seuls les `UNPARSABLE_LOGS_MAX_FILES`
    (5) plus récents sont conservés, les plus anciens étant supprimés
    (`unlink(missing_ok=True)`, best-effort comme le reste).
  - `_leftover_has_richer_fields()` (ajouté le 2026-07-30) détecte un cas
    distinct des bégaiements ci-dessus, repéré ce jour-là sur "La Compagnie
    De La Foudre" (gemini-3.6-flash, requête `full_report` en un seul appel) :
    Gemini a refermé l'objet JSON avec `characters`/`analysis` encore vides à
    ce stade (`raw_decode()` y voit donc un premier objet syntaxiquement
    valide, contrairement aux cas de bégaiement qui cassent la syntaxe), puis
    a continué à écrire ces deux champs à la suite comme si l'objet était
    resté ouvert, sans nouvelle accolade ouvrante - reconnaissable au
    `leftover` qui commence directement par une virgule
    (`,"characters": [...], "analysis": "..."}`). Ce contenu, le seul
    réellement utile, était donc entièrement relégué dans `leftover` /
    `BookReport.extra_generated_text` au lieu de remplir la fiche, laissant
    les onglets Personnages et Analyse vides sans qu'aucune erreur ne le
    signale (fiche affichée comme un succès). Appelée depuis
    `_parse_full_report_json()` uniquement (pas
    `_parse_chapter_summaries_batch_json()`, non concernée par ce schéma de
    champs) quand `characters` et/ou `analysis` sont vides dans l'objet
    retenu ET que `leftover` commence par une virgule : reconstitue l'objet
    tel que Gemini semble avoir voulu l'écrire (`stripped_text[:end_index-1]`
    - le premier objet sans son accolade fermante - concaténé avec
    `leftover`) et vérifie par un nouveau `raw_decode()` qu'il contient bien
    un `characters`/`analysis` non vide que le premier objet retenu n'avait
    pas. Si oui, `_parse_full_report_json()` lève
    `GeminiError(tr("gemini_errors.incomplete_first_json_object"))` (loggée au
    passage via `_log_unparsable_response()`, pour permettre le même
    diagnostic a posteriori que les autres réponses inexploitables) plutôt que
    de renvoyer silencieusement une fiche incomplète ; comme toute
    `GeminiError`, elle invite à recliquer sur "Résumer" et, si elle survient
    en fin de découpage en lots (requête de consolidation), est transformée en
    `PartialGenerationError` par le `except GeminiError` englobant de
    `_generate_book_report_impl()` (reprise possible sans reformuler les lots
    déjà résumés, même mécanisme que tout autre échec de consolidation).
    Aucune tentative de récupération automatique du contenu mieux formé : le
    risque de mélanger deux objets incohérents entre eux (ex. un
    `detailed_summary` d'une variante avec des `characters` de l'autre) a été
    jugé plus problématique qu'une régénération. Le prompt `full_report`
    (`DEFAULT_FULL_REPORT_PROMPT`/`_EN`) interdit en plus désormais
    explicitement de refermer puis prolonger l'objet JSON, pour réduire la
    fréquence du problème à la source plutôt que de compter uniquement sur ce
    filet de sécurité côté code.
  - `_call_gemini()` renvoie désormais un tuple `(text, finish_reason)` (et
    non plus seulement `text`), `finish_reason` étant celui du premier
    candidat (`response.candidates[0].finish_reason`, `None` si aucun
    candidat). Il est systématiquement journalisé dans `api_requests.log` sur
    la ligne `generate_content OK`, même quand `text` est exploitable (donc
    même en dehors du cas `if not text` qui gérait déjà le blocage par
    filtres de sécurité) : ajouté le 2026-07-22 après un cas
    (`gemini_unparsable_consolidation_20260722_110125_965039.txt`) où la
    réponse de consolidation s'arrêtait net après la valeur de `"analysis"`
    (aucune accolade fermante, aucun contenu superflu - donc ni un cas géré
    par `_try_repair_stuttered_json()`, ni un simple contenu superflu géré par
    `raw_decode()`), sans qu'aucune trace de `finish_reason` n'ait été
    conservée pour confirmer une troncature par `MAX_TOKENS` : seule l'erreur
    générique de parsing JSON était visible a posteriori. `finish_reason` est
    transmis à `_parse_json_object()` (et par elle à
    `_parse_full_report_json()`/`_parse_chapter_summaries_batch_json()`, qui
    le reçoivent aussi en paramètre) : si le parsing direct ET les deux
    réparations de bégaiement échouent, et que `finish_reason == "MAX_TOKENS"`,
    le message d'erreur dédié `gemini_errors.truncated_response` est levé
    (réponse coupée par la limite de longueur du modèle) au lieu du message
    générique `gemini_errors.unreadable_response` - qui reste utilisé pour
    tout échec de parsing sans cette confirmation.
  - **`prompt_feedback` non journalisé (constaté le 2026-08-01)** : sur un lot
    de résumés de chapitres (`chapter_summary_batch_2/2`, livre "Mortelle
    Séduction", gemini-3.6-flash), `generate_content` a renvoyé deux fois de
    suite (tentatives distinctes, reprise via `reprise_lots_deja_faits`) une
    réponse avec `tokens_sortie=0` et `finish_reason=None` (donc
    `response.candidates` vide ou sans candidat exploitable), en ~11s au lieu
    des dizaines de secondes habituelles pour ce contexte - message affiché à
    l'utilisateur : `gemini_errors.empty_response` (`finish_reason` valant
    `None` ne remplit pas la condition `not in (None, "STOP")` qui déclenche
    `blocked_by_safety_filters`, voir ci-dessus). Le journal ne contenait
    alors aucune autre information exploitable pour comprendre la cause :
    `response.prompt_feedback` (où l'API place la cause d'un blocage décidé
    *avant* toute génération, ex. `block_reason` et `safety_ratings`,
    distinct de `candidates[].finish_reason` qui suppose qu'un candidat ait
    été produit) n'était jusqu'ici jamais consulté ni journalisé. Il est
    désormais ajouté à la ligne `generate_content OK` d'`api_requests.log`,
    aux côtés de `finish_reason` (`getattr(response, "prompt_feedback",
    None)`, best-effort comme le reste du logging), dans un premier temps
    sans changer le comportement utilisateur (le message restait
    `empty_response`), le temps d'observer un cas réel. À cette
    occasion, un passage en revue de tous les champs disponibles sur
    `GenerateContentResponse`/`Candidate`/`usage_metadata` côté SDK
    `google-genai` (au-delà de `finish_reason`/`prompt_feedback` ci-dessus) a
    ajouté à la même ligne `generate_content OK`, toujours en lecture seule
    (`getattr`, best-effort, aucun changement de comportement) : `finish_message`
    (texte explicatif accompagnant parfois `finish_reason`, sur le candidat) ;
    `safety_ratings` du candidat (évaluations de sécurité sur la réponse déjà
    produite, distinct de celui de `prompt_feedback` qui évalue le prompt
    d'entrée - utile si un candidat existe mais est jugé dangereux a
    posteriori, contrairement au cas du 2026-08-01 où `candidates` était
    vide) ; `usage.thoughts_token_count` (tokens de raisonnement interne du
    modèle, non renvoyés en texte mais comptés côté quota, peut expliquer un
    `tokens_sortie=0` apparent malgré une requête réellement coûteuse) ;
    `usage.traffic_type` (type de trafic facturé par Google, journalisé par
    précaution pour détecter un jour un basculement inattendu hors du palier
    gratuit) ; `response.model_version`/`response.response_id` (identifiants
    bruts de l'appel, utiles en cas d'échange avec le support Google, sans
    usage interne au code). Les autres champs du SDK (`citation_metadata`,
    `grounding_metadata`, `avg_logprobs`, `logprobs_result`,
    `url_context_metadata`, tout ce qui touche au *tool use*/*context
    caching*/aux modalités non textuelles) ont été délibérément laissés de
    côté : soit sans rapport plausible avec un échec de génération, soit
    couvrant des fonctionnalités que Distillat n'utilise pas, pour ne pas
    diluer le journal (voir la contrainte de taille de
    `_trim_api_requests_log()` plus haut).

    Le cas s'est reproduit une 3e fois le jour même (toujours le même lot
    2/2 du même livre) : `prompt_feedback` a effectivement livré la cause,
    confirmant l'hypothèse ci-dessus - `block_reason=<BlockedReason.PROHIBITED_CONTENT:
    'PROHIBITED_CONTENT'>`, une catégorie de blocage plus stricte que les
    `HARM_CATEGORY_*` habituelles, non réglable via `safety_settings` côté
    API (contrairement aux catégories à seuil ajustable) : il n'existe donc
    aucun moyen, ni côté prompt (reformuler, préciser "c'est une fiction")
    ni côté configuration de l'API, de faire accepter ce contenu par
    Gemini - un nouvel essai sur ce même passage échoue nécessairement de
    la même façon à chaque fois, ce n'est pas un aléa. `_call_gemini()` lève
    désormais `GeminiError(tr("gemini_errors.blocked_by_safety_filters"),
    error_kind="content_blocked")` dès que `prompt_feedback.block_reason`
    est renseigné, en plus du cas déjà couvert (`finish_reason not in
    (None, "STOP")` sur un candidat produit mais jugé dangereux a
    posteriori) qui porte désormais le même `error_kind`. Le message
    `gemini_errors.blocked_by_safety_filters` (`locales/fr.json`/`en.json`)
    a été reformulé en conséquence : affirmatif plutôt qu'hypothétique
    ("probablement"), et précise explicitement qu'aucun contournement
    n'est possible depuis Distillat, pour ne plus laisser croire qu'un
    nouvel essai pourrait suffire. `main_window._on_failed()` traite ce
    nouvel `error_kind` comme `"book_locked"` (voir plus haut) : le
    suffixe invitant à reprendre la génération interrompue
    (`main_window.resume_hint_suffix`) n'est plus ajouté au message pour
    ce cas, contradictoire avec "un nouvel essai donnera le même
    résultat". Décision explicite de l'utilisateur : la sauvegarde de
    l'état de reprise elle-même (`generation_resume.save_resume_state()`,
    appelée par `worker.py` pour tout `PartialGenerationError` sans
    distinction d'`error_kind`) n'a volontairement pas été touchée -
    seul le message affiché change, le fichier de reprise reste créé et
    reste consultable/déclenchable manuellement depuis "Reprises en
    attente" si l'utilisateur le souhaite malgré tout (ex. pour retenter
    après une modification manuelle du livre source).

    **Cas `SAFETY` distingué (2026-12-29)** : un lot du livre "Mausolée"
    (gemini-4-hydrogen) s'est arrêté avec `finish_reason=SAFETY`, sans texte
    ni `prompt_feedback`, après 158 s (contre ~11 s pour le blocage
    ci-dessus). C'est a priori la réponse en cours de rédaction qui est jugée
    sensible, pas le contenu envoyé : comme elle varie d'un essai à l'autre,
    un nouvel essai peut aboutir. `_call_gemini()` lève donc, pour ce seul
    `finish_reason`, `gemini_errors.stopped_by_safety_filters` avec
    `error_kind="safety_stopped"`, pour lequel `main_window._on_failed()`
    propose la reprise (introduction `main_window.resume_wait_hint_safety`).
    Si la réponse contient un début de texte, `_call_gemini()` la renvoie
    telle quelle et c'est `_parse_json_object()` qui lève cette même erreur
    (au lieu de `unreadable_response`) lorsque le JSON coupé est illisible,
    comme pour `MAX_TOKENS` (cas simulé en test, jamais constaté en réel).
    `prompt_feedback.block_reason` et les autres `finish_reason` anormaux
    (hors `MAX_TOKENS`) gardent `content_blocked` et son message définitif.
  - `_normalize_dashes()` : remplace systématiquement les tirets cadratin/
    demi-cadratin produits par Gemini par un tiret simple.
  - `default_prompt_templates()` (3 clés : `full_report`, `chapter_summary`,
    `consolidation`) : renvoie le jeu de prompts par défaut de la langue
    actuellement choisie pour l'UI (`DEFAULT_PROMPT_TEMPLATES_FR`/`_EN`,
    sélectionné via `i18n.current_language()`). Le prompt anglais est rédigé
    nativement (pas une traduction mot à mot du français) et verrouille la
    sortie en anglais ("ALWAYS IN ENGLISH"), symétrique au "TOUJOURS EN
    FRANÇAIS" du prompt français : la langue de sortie demandée à Gemini suit
    la langue de l'UI au début de la génération, conservée en cas de reprise
    (paramètre `language`, voir `ResumeState`). Les deux jeux de
    prompts ont exactement les mêmes placeholders `.format()` (ex.
    `{book_title}`, `{full_text}`, `{chapter_summaries}`) : à vérifier à
    chaque modification d'un des deux prompts, sous peine de `KeyError` selon
    la langue de la fiche. `_get_prompt_template()` renvoie le prompt personnalisé
    par l'utilisateur pour cette langue (via `app/prompts_store.py`) s'il
    existe, sinon le défaut de cette langue. `_format_prompt_template()`
    centralise l'appel à `.format()` pour les 3 prompts et traduit un
    `KeyError` (repère mal orthographié dans un prompt personnalisé, ex.
    `{full_textt}`) en `GeminiError` nommant le prompt et le repère en cause ;
    une accolade isolée ou mal formée (`ValueError`/`IndexError`/
    `AttributeError`) donne `gemini_errors.invalid_prompt_braces` (2026-12-15).
  - **Titres de section non formatés dans l'analyse (constaté le 2026-08-01)** :
    la consigne "chaque titre de section doit être seul sur sa ligne et
    commencer par `## `/`### `" n'était donnée dans les 4 templates par défaut
    que pour l'élément 2 (résumé détaillé), pas pour l'élément 4 (analyse).
    Gemini produisait donc les titres de section de l'analyse en texte brut,
    sans aucun préfixe Markdown : `_to_display_markdown()`/`QTextEdit.setMarkdown()`
    (voir `app/main_window.py` ci-dessous) rendait alors chacune de ces lignes
    comme un item de liste numérotée plutôt qu'un titre stylé, affichant "1."
    en boucle devant chaque titre au lieu d'une hiérarchie de titres correcte.
    La même consigne de formatage que l'élément 2 a été ajoutée à l'élément 4
    dans les 4 templates par défaut (`DEFAULT_FULL_REPORT_PROMPT`/`_EN` et
    `DEFAULT_CONSOLIDATION_PROMPT`/`_EN`).
  - **Astérisques autour des titres d'œuvres (constaté le 2026-12-31 avec
    gemini-4-hydrogen)** : malgré "n'utilise aucune autre mise en forme
    Markdown", Gemini écrivait `*Titre*`, affiché tel quel. Les 4
    mêmes templates ont donc un paragraphe dédié juste avant le format JSON
    (interdiction dans les quatre champs, exemple correct et interdit) et un
    rappel dans la phrase finale ; les 2 prompts `chapter_summary` l'interdisent
    aussi. Interpréter `*texte*` à l'affichage a été écarté par l'utilisateur
    (toujours un cas non prévu, voir `_set_display_text()`).
  - **Arrêt prématuré sans erreur (constaté le 2026-07-22 avec gemini-3.6-flash)** :
    `DEFAULT_FULL_REPORT_PROMPT`/`_EN` et `DEFAULT_CONSOLIDATION_PROMPT`/`_EN`
    demandent 4 éléments (`summary`, `detailed_summary`, `characters`,
    `analysis`) dans un seul objet JSON, mais seul `summary` était vérifié
    comme obligatoire par `_parse_full_report_json()` (`if not summary: raise
    GeminiError(...)`) - `detailed_summary`/`characters`/`analysis` se
    repliaient silencieusement sur une valeur vide si absents, sans lever
    d'erreur. Un livre généré avec gemini-3.6-flash a ainsi produit un JSON
    syntaxiquement valide et un `finish_reason` normal (pas de troncature),
    mais avec `characters: []` et `analysis: ""`, après un `detailed_summary`
    deux fois plus long que la normale (comparé au même livre généré avec
    gemini-3.5-flash) : le modèle s'est arrêté de lui-même après le second
    élément plutôt que de produire les quatre, sans que rien dans le code ne
    détecte ni ne signale ce cas. Les 4 templates par défaut ont été renforcés
    en conséquence : une consigne générale ("les quatre sont OBLIGATOIRES...
    ne t'arrête JAMAIS en cours de route", volontairement non ciblée sur un
    champ précis pour ne pas laisser croire qu'un arrêt après un autre champ
    serait acceptable) ajoutée après l'énumération des 4 éléments, et un
    rappel similaire juste avant/dans le bloc JSON attendu. Cette consigne ne
    s'applique qu'aux prompts par défaut : un prompt personnalisé par
    l'utilisateur (voir `app/prompts_store.py`) qui remplacerait un de ces 4
    templates n'en bénéficie pas automatiquement.

    Sur le moment, aucun garde-fou côté code (retry automatique si
    `characters`/`analysis` reviennent vides) n'avait été ajouté, décision
    explicite de l'utilisateur - à reconsidérer si le comportement se
    reproduisait malgré le renforcement du prompt. C'est arrivé le 2026-07-31
    (voir le cas "Artémis" ci-dessous, une manifestation différente du même
    risque de fond : une réponse par ailleurs syntaxiquement valide mais
    fonctionnellement incomplète), d'où l'ajout de
    `_missing_full_report_fields()` : vérifie, une fois les 4 champs extraits
    dans `_parse_full_report_json()`, lesquels sont vides (`summary`,
    `detailed_summary`, `characters` et `analysis` traités de façon
    identique désormais, plus de traitement spécial pour `summary` seul),
    nommant le ou les champs manquants avec les libellés d'onglet déjà connus
    de l'utilisateur (`main_window.tab_summary`/`tab_detailed_summary`/
    `tab_characters`/`tab_analysis`, réutilisés tels quels plutôt que
    dupliqués sous une autre forme). La clé de traduction `no_usable_summary`,
    devenue inutile (`summary` vide est désormais couvert par
    `empty_report_fields` comme les 3 autres champs), a été retirée de
    `locales/fr.json`/`en.json`.

    Jusqu'au 2026-08-01, `_parse_full_report_json()` levait directement
    `GeminiError(tr("gemini_errors.empty_report_fields", ...))` dès qu'au
    moins un champ était vide, rejetant toute la fiche (aucun `BookReport`
    construit, donc aucun onglet affiché, même pour les champs par ailleurs
    bien générés) : constaté trompeur en pratique sur un cas réel où
    `summary`/`detailed_summary` avaient été produits normalement mais
    `characters`/`analysis` étaient vides - le message ne citait que ces deux
    champs, mais l'utilisateur voyait les 4 onglets vides sans aucun moyen de
    savoir que 2 d'entre eux avaient pourtant été générés avec succès.
    `_parse_full_report_json()` ne lève donc plus d'erreur pour ce cas : elle
    renvoie en plus la liste des champs manquants (`missing_fields`),
    propagée jusqu'au `BookReport` retourné (nouveau champ
    `BookReport.missing_fields: list[str]`, jamais persisté ni sérialisé,
    comme `extra_generated_text`). `main_window._on_finished_ok()` affiche
    donc toujours la fiche, même partielle, puis un `QMessageBox.warning`
    (titre `main_window.warning_title`, nouveau) listant les champs vides
    s'il y en a - à la place du `QMessageBox.critical` bloquant d'avant, qui
    empêchait tout affichage. Toujours pas de retry automatique côté code : la
    réponse de Gemini reste incomplète pour les champs cités, rien à deviner
    de façon fiable à leur sujet, mais les champs valides ne sont plus
    sacrifiés avec eux. Le seul cas qui reste bloquant (rejet total, voir le
    cas "Compagnie de la Foudre" ci-dessous) est le bégaiement JSON détecté
    par `_leftover_has_richer_fields()` : protection distincte, contre un
    contenu potentiellement récupérable mais mal interprété, pas de simples
    champs vides. Comme toute `GeminiError` restante (bégaiement, réponse
    illisible...), ce mécanisme profite du mécanisme existant qui la
    transforme en `PartialGenerationError` quand elle survient en fin de
    consolidation (reprise possible sans reformuler les lots déjà résumés) ;
    ce n'est en revanche plus le cas pour de simples champs vides, qui
    n'interrompent plus la génération.
    Le marqueur de titre de chapitre inséré par `_chapters_batch_text()`
    (`[[[TITRE: ...]]]`/`[[[TITLE: ...]]]`) suit aussi la langue de la fiche, pour
    rester cohérent avec celui annoncé dans le prompt de résumé de lot.
  - **Résumé détaillé écrasé par le rappel du tome précédent (constaté le
    2026-07-30 sur le tome 2 d'une série, gemini-3.6-flash)** : contrairement
    au cas ci-dessus, le JSON produit était complet et syntaxiquement valide
    (les 4 champs bien remplis, `finish_reason` normal), mais `detailed_summary`
    faisait environ 2200 caractères contre 2500 pour `summary` - une
    inversion anormale vu que le prompt vise au moins 1500 mots pour le
    détaillé contre 2-3 paragraphes pour le court. Le texte produit ne
    couvrait que le préambule récapitulatif du tome 1 présent en tout début
    de ce livre, sans jamais aborder l'intrigue propre au tome 2 : le modèle
    a traité ce rappel comme le contenu principal à détailler plutôt que
    comme un simple repère de contexte. `DEFAULT_FULL_REPORT_PROMPT`/`_EN` et
    `DEFAULT_CONSOLIDATION_PROMPT`/`_EN` précisent désormais, dans l'énoncé du
    point RÉSUMÉ DÉTAILLÉ, qu'un tel rappel explicite d'un tome précédent (un
    préambule/prologue clairement présenté comme un rappel du passé) doit
    être mentionné en une ou deux phrases seulement puis suivi de l'essentiel
    du résumé consacré à l'intrigue de CE livre - en insistant explicitement
    pour ne jamais confondre ce rappel avec une scène d'ouverture, un
    prologue ou un flashback faisant partie intégrante de l'histoire du tome
    en cours (qui doit au contraire rester détaillé normalement) : formulation
    volontairement prudente pour ne pas faire sous-traiter par erreur un vrai
    début d'intrigue original sous prétexte qu'il se trouve en tout début de
    livre. Comme pour le cas ci-dessus, aucun garde-fou côté code (ex.
    comparaison de longueur entre `summary`/`detailed_summary`) n'a été
    ajouté à ce stade - régénération de la fiche du tome concerné confirmée
    suffisante après ce renforcement du prompt, sans qu'on sache si le
    problème est systématique sur ce type de préambule ou un aléa ponctuel du
    modèle. `DEFAULT_CHAPTER_SUMMARY_PROMPT`/`_EN` n'a volontairement pas été
    modifié : il résume chaque chapitre indépendamment (y compris un premier
    chapitre qui serait un vrai résumé du tome précédent), ce qui reste fidèle
    à son contenu ; c'est la consolidation (ou l'appel unique) qui doit doser
    l'espace qui lui est consacré dans le résultat final.
  - **Retour à la ligne brut cassant le JSON en plein milieu (constaté le
    2026-07-31 sur "Artémis" d'Andy Weir, gemini-3.6-flash, `full_report`)** :
    troisième mode de défaillance, distinct des deux ci-dessus. Contrairement
    au bégaiement de fin de génération et à l'arrêt prématuré, la cassure ne
    survient pas en fin de réponse mais au MILIEU du champ `detailed_summary`,
    à chaque transition de section : Gemini a inséré un caractère de contrôle
    littéral (retour à la ligne brut) juste avant un `\n` échappé, au lieu
    d'écrire simplement `\n\n` échappé comme partout ailleurs dans le même
    champ (`..."contrôle !"` suivi d'un vrai saut de ligne puis de
    `\n## Chapitre 12...`, motif répété une seconde fois plus loin dans la
    même réponse). Un caractère de contrôle littéral dans une chaîne JSON
    étant syntaxiquement invalide (RFC 8259), `raw_decode()` échoue
    immédiatement avec `json.JSONDecodeError: Invalid control character`,
    avant même de produire un premier objet exploitable : aucune des
    réparations existantes (`_try_repair_stuttered_json`,
    `_leftover_has_richer_fields`) ne pouvait s'appliquer, toutes deux conçues
    pour une cassure en fin de réponse. `_escape_raw_control_chars_in_strings()`
    répare désormais ce cas : appelée depuis `_parse_json_object()` comme
    premier repli (avant la réparation de bégaiement), uniquement quand le
    message de `JSONDecodeError` contient "control character". Elle parcourt
    le texte en suivant l'état "dans une chaîne JSON / hors chaîne" (en tenant
    compte des guillemets et antislashs échappés, `\"` et `\\`, pour ne jamais
    désynchroniser cet état) et ré-échappe tout `\n`/`\r`/`\t` littéral
    rencontré DANS une chaîne, sans jamais toucher aux retours à la ligne
    d'indentation légitimes entre les champs de l'objet (ceux-là sont hors
    chaîne). Ne modifie jamais un JSON par ailleurs valide (n'est tentée
    qu'après un premier échec de `raw_decode()`, jamais avant). Validée sur le
    fichier de diagnostic réel de ce cas (les 4 champs se parsent alors
    correctement, `characters` et `analysis` non vides) et sur des cas
    synthétiques (JSON déjà valide inchangé, échappements imbriqués,
    indentation hors chaîne préservée, cas limite antislash immédiatement
    suivi d'un retour à la ligne brut). En complément, les 4 templates par
    défaut (`full_report`/`consolidation`, FR/EN) précisent désormais
    explicitement de toujours utiliser la séquence échappée `\n` dans les
    valeurs de chaîne (jamais de retour à la ligne brut, y compris entre deux
    sections du résumé détaillé), et demandent une relecture finale de
    l'objet JSON une fois terminé pour vérifier que les 4 champs sont bien
    tous non vides avant de conclure - renforcement de prompt en plus de la
    réparation côté code, à la manière du cas d'arrêt prématuré ci-dessus.

- **`app/prompts_store.py`** : persistance des prompts personnalisés sous la
  clé `"prompts_by_profile"` de `settings.json` (lectures via
  `config.load_settings()`, écritures via `config.update_settings()` -
  relecture et fusion sous le verrou inter-processus de settings.json depuis
  l'audit du 2026-07-22, pour ne jamais écraser les personnalisations
  sauvées au même moment par une autre instance pour un autre profil),
  imbriqués par profil de clé API PUIS par langue
  (`{"<id_profil>": {"fr": {...}, "en": {...}}, ...}`, 2026-07-22, support des
  profils multiples) : personnaliser un prompt pour un profil ne doit jamais
  affecter un autre profil, et dans un profil donné, personnaliser un prompt
  dans une langue ne doit jamais affecter l'autre, sous peine de mélanger un
  texte français et une consigne de sortie anglaise (ou l'inverse) dès que
  l'utilisateur change la langue de l'UI (bug vécu le 2026-07-20, avant cette
  séparation par langue - le même risque existerait entre profils sans la
  séparation ajoutée le 2026-07-22). `load_custom_prompts(language,
  profile_id)`/`save_custom_prompts(language, prompts, profile_id)`/
  `reset_custom_prompt(language, key, profile_id)` prennent désormais toutes
  un `profile_id` obligatoire (résolu par l'appelant depuis
  `MainWindow.active_profile`, jamais `None` en pratique puisqu'une fenêtre
  Prompts ne s'ouvre que si un profil est actif, voir `main_window.py`
  ci-dessous) ; `gemini_client._get_prompt_template()` accepte `profile_id:
  str | None` et se rabat sur les prompts par défaut si `None` (ne devrait
  pas arriver en production, une génération exigeant déjà une clé API donc un
  profil résolu). `_migrate_legacy_global_prompts_to_profile(profile_id)`
  reprend l'ancienne personnalisation globale (stockée sous l'ancienne clé
  `"prompts"`, avant l'introduction des profils multiples) dans le PREMIER
  profil qui la consulte ou la modifie (typiquement le profil "Défaut" créé
  manuellement par l'utilisateur, la migration automatique depuis
  l'ancienne clé API unique n'existant plus depuis le 2026-08-04), puis VIDE aussitôt
  l'ancienne clé `"prompts"` globale (`save_settings({"prompts_by_profile":
  ..., "prompts": {}})`) : cette migration ne doit s'appliquer qu'une seule
  fois tous profils confondus, jamais par profil - la vider empêche qu'un
  second profil, consulté après le premier mais lui non plus jamais encore
  présent dans `"prompts_by_profile"`, hérite à tort de la même donnée
  globale que le premier (bug constaté et corrigé le 2026-07-22 pendant les
  tests de ce chantier : sans le vidage, deux profils distincts se
  retrouvaient avec exactement la même personnalisation "héritée"). Un ancien
  stockage à
  plat par langue (format antérieur à l'introduction du bilinguisme, avant
  même l'existence de `settings.json`) reste migré silencieusement vers le
  français (`_LEGACY_FORMAT_LANGUAGE`, seule langue de l'application à cette
  époque) à la première lecture, désormais à l'intérieur des données d'un
  profil plutôt qu'à la racine. Une clé absente pour une langue donnée
  signifie "utiliser le prompt par défaut de cette langue". `PROMPT_KEYS` doit
  rester synchronisé avec les clés de `default_prompt_templates()`.
  `save_custom_prompts()` compare chaque prompt reçu au défaut actuel
  (`gemini_client.default_prompt_templates()`, importé localement dans la
  fonction pour éviter un import circulaire avec `gemini_client.py`, qui
  importe déjà `prompts_store`) et n'écrit sur disque que les valeurs qui en
  diffèrent réellement : bug corrigé le 2026-07-22, valider la fenêtre
  "Prompts" (`PromptsDialog`) sans avoir rien modifié gravait auparavant une
  copie complète et figée des 3 prompts par défaut du moment, qui divergeait
  ensuite silencieusement de tout futur changement de ces prompts par défaut
  dans le code (`load_custom_prompts()` préfère toujours la version sur
  disque). `reset_custom_prompt()` efface immédiatement et définitivement, sur
  disque, la personnalisation d'un seul prompt/langue/profil (sans toucher aux
  deux autres clés, à l'autre langue, ni à un autre profil) : appelée par le
  bouton "Réinitialiser ce prompt" de `PromptsDialog`, indépendamment du
  bouton Sauvegarder/Annuler de la fenêtre - un reset est une action
  immédiate et permanente, pas une simple modification du texte affiché en
  attente de validation.

- **`app/generation_resume.py`** (`ResumeState`) : persistance de l'état
  intermédiaire d'une génération en lots interrompue par un échec partiel
  (voir `gemini_client.PartialGenerationError`) dans
  `.generation_resume_<hash>.json` (dossier de config, comme
  `quota_limits.json`). Un fichier par livre interrompu (nommé d'après
  `compute_book_hash()`, SHA-256 du texte extrait) : plusieurs livres peuvent
  donc être en attente de reprise simultanément, chacun dans son propre
  fichier. `load_all_resume_states()` liste tous les états en attente (utilisé
  au démarrage par `PendingResumesDialog`) ; `load_resume_state()` en cible un
  seul par son hash. Le hash sert aussi, comme avant, à vérifier qu'un état
  sauvegardé correspond bien au livre actuellement chargé avant de proposer
  une reprise, pas seulement au chemin de fichier (qui pourrait avoir changé
  de contenu entre-temps). `MainWindow` cherchant l'état par chemin,
  `SummarizeWorker.run()` le recharge par hash si celui reçu ne correspond pas
  au texte extrait (2026-12-15). L'ancien format à fichier unique
  (`.generation_resume.json`, sans hash dans le nom) est migré
  automatiquement vers le nouveau format au premier chargement suivant la
  mise à jour, pour ne pas perdre silencieusement une reprise déjà en attente
  chez un utilisateur (`_migrate_legacy_resume_state()`). `clear_resume_state()`
  (appelée par le bouton "Supprimer" de `PendingResumesDialog`) envoie le
  fichier à la corbeille Windows via `send2trash()` plutôt que de le supprimer
  définitivement (`unlink()`), pour laisser une chance de récupération en cas
  de clic accidentel (changement du 2026-07-21) ; `send2trash()` lève
  `FileNotFoundError` sur un fichier absent (contrairement à
  `unlink(missing_ok=True)`), d'où la vérification `exists()` préalable.
  La reprise du même état (ou la génération du même livre) depuis plusieurs
  instances de Distillat en parallèle est empêchée par le verrou de livre
  (2026-07-22, voir `app/instance_lock.py` et `app/worker.py`) : sans lui,
  chaque instance réécrivait tour à tour ce même fichier avec sa propre
  progression en cas de nouvel échec partiel.
  Depuis le 2027-01-02, l'état contient aussi `book_title`, `author` et
  `cover_image` (`cover_image_base64` dans le JSON), pour afficher le livre dès
  sa sélection sans relire le fichier source. Absents d'un état plus ancien
  (livre alors non affiché avant le clic sur "Résumer") ; une couverture abîmée
  est ignorée sans faire perdre les lots déjà résumés.
  `language` (2027-01-02) : langue dans laquelle la génération a commencé, et se
  termine même si l'interface a changé de langue (prompts, titres de repli,
  repère des chapitres). `SummarizeWorker.run()` relit aussi le livre dans cette
  langue : les titres de repli ("Chapitre 1", "Pages 1-20") font partie du texte
  haché, donc un changement de langue faisait sinon repartir la génération de
  zéro sans prévenir. Vide dans un état plus ancien : langue de l'interface.
  **Dès le lancement (2027-01-02)** : pour un livre aussi, l'état est écrit
  avant la première requête, puis complété une fois le livre compté et découpé
  (`on_ready` de `generate_book_report()`) : `token_count`, et `batches` (titre,
  texte et tokens de chaque lot), pour ne rien recompter ni redécouper à la
  relance. `batches_total` vaut 0 pour un livre en une seule requête. Tant
  qu'aucun lot n'est fait, le modèle du profil et la langue de l'interface au
  moment de relancer s'appliquent : avec un autre modèle ou une autre langue,
  tout est recompté. Un brouillon pas encore récupéré n'est jamais écrasé par
  un état sans lot fait. L'état est aussi cherché par hash si le livre a été
  déplacé, sans quoi ce premier enregistrement effacerait ses lots déjà faits.
  **Brouillon (2027-01-02)** : à la fin d'une génération, `SummarizeWorker`
  remplace l'état de reprise par la fiche terminée (`report_json`, même fichier,
  aussi pour un livre en une seule requête), pour qu'un plantage avant la
  sauvegarde ne fasse pas perdre les requêtes consommées.
  `MainWindow._discard_draft()` l'efface (`clear_draft()`, sans Corbeille)
  quand la fiche est sauvegardée, fermée ou remplacée. Le verrou du livre
  reste pris tant que le brouillon existe (`worker.draft_book_hash`, puis
  `MainWindow._draft_book_hash`), pour qu'une autre instance ne puisse ni le
  récupérer ni le supprimer. Après un plantage, il apparaît dans
  `PendingResumesDialog`, même si le livre source a disparu, et
  `_recover_draft()` l'affiche dès que le livre est sélectionné. Limites : il
  contient la fiche telle que générée, sans les modifications faites ensuite,
  ni les avertissements de fin de génération (champs ou chapitres manquants).
  `_find_resume_state_for()` ignore les brouillons : rien à reprendre.
  **Récapitulatif de série** : même fichier, avec `series` rempli
  (`SeriesJob.to_dict()` : texte des fiches et réponses déjà reçues, donc
  reprise possible même si les fiches ont disparu). Écrit dès le lancement,
  avant la première requête : un échec garde au moins la préparation (nom,
  livres, ordre). `requests_total` donne le
  nombre de requêtes dans les deux cas.
  **Prompt modifié entre-temps** : `batch_prompt` retient quel prompt a servi
  aux requêtes gardées (`gemini_client.batch_prompt_signature()` : profil, puis
  `default` ou l'empreinte du texte personnalisé). S'il a changé au moment de
  reprendre, `MainWindow._ask_about_modified_prompt()` propose de continuer, de
  tout recommencer (`_restart_from_scratch()`) ou d'annuler. Aucune question si
  seul le prompt final a changé (pas encore utilisé), si le profil actif n'est
  plus le même, si une nouvelle version de Distillat a changé le prompt
  d'origine, ou si l'état est plus ancien que ce champ.

- **`app/quota_tracker.py`** (`QuotaTracker`) : suivi *local* et *estimatif*
  des quotas Gemini (RPM/TPM sur fenêtre glissante de 60s, RPD persisté par
  date dans `.quota_state_<hash>_<modele>.json`, un fichier par (clé API,
  modèle) - voir plus bas). Les limites par défaut (`DEFAULT_RPM/TPM/RPD_LIMIT`)
  sont ajustables par l'utilisateur via l'UI et stockées dans
  `quota_limits_<hash>_<modele>.json`, même granularité
  (`quota_limits_path_for_key()`, même principe que
  `daily_state_path_for_key()`, 2026-07-22, support des profils multiples puis
  du choix de modèle par profil) :
  deux comptes Google avec des paliers différents (gratuit standard,
  payant...), ou deux modèles utilisés avec la même clé, peuvent ainsi avoir
  des limites configurées différemment, plutôt
  que de partager un seul fichier global. `model_slug(model)` normalise le nom
  du modèle pour un nom de fichier sûr (les points de "gemini-3.5-flash" ne
  posent pas problème sur Windows, mais sont remplacés par des tirets par
  cohérence). `QuotaTracker.quota_limits_path`
  (nouveau champ, `None` tant qu'aucun contexte (clé, modèle) n'a encore été
  sélectionné via `switch_context()`) est rebasculé et migré
  (`_migrate_legacy_quota_limits_if_needed()`,
  reprise une seule fois de l'ancien fichier unique `quota_limits.json`, ou du
  fichier par clé sans modèle `quota_limits_<hash>.json` (avant le
  2026-07-22, seulement si le modèle sélectionné est celui par défaut), vers
  le fichier (clé, modèle) qui l'utilise en premier après cette mise à jour,
  même mécanisme que
  `_migrate_legacy_daily_state_if_needed()`) à chaque appel à
  `switch_context()`, en même temps que `daily_state_path`. `load_quota_limits(limits_path)`/
  `save_quota_limits(limits_path, ...)` prennent désormais directement le
  chemin du fichier concerné plutôt qu'un `settings_dir` + résolution
  implicite : à l'appelant (`main_window._on_edit_quota_limits()`) d'utiliser
  `quota_tracker.quota_limits_path`, `None` (donc aucune édition possible,
  message dédié affiché) si aucun profil n'est encore actif dans cette
  instance. Ne reflète que ce que *cette* application a envoyé (faussé si la
  même clé est utilisée ailleurs).
  `record_call()` (thread worker) et `snapshot()`/`reload_limits()` (thread
  UI, dont un timer périodique) accèdent au même état : `_lock`
  (`threading.Lock`, non réentrant) protège toute méthode qui le touche -
  ajouter une méthode publique en tenant compte de ça. Le "jour" utilisé pour
  le suivi du RPD (`_pacific_today()`) est calculé en heure du Pacifique
  (`zoneinfo.ZoneInfo("America/Los_Angeles")`, dépendance `tzdata` nécessaire
  sur Windows), jamais en heure locale de l'utilisateur : c'est à minuit
  heure du Pacifique que Google réinitialise réellement ce quota côté
  serveur, pas à minuit heure locale (bug corrigé le 2026-07-21, le suivi se
  basait auparavant sur `date.today()`, l'heure système Windows).
  `record_call()` doit être appelé dès le retour de l'appel réseau à Gemini,
  succès ou échec (voir `app/gemini_client.py::_call_gemini()` ci-dessus) :
  avant le correctif du 2026-07-21, seul un appel réussi incrémentait
  `_requests_today`/`_recent_calls`, désynchronisant le compteur RPD/RPM
  local de celui du dashboard AI Studio à chaque échec en cours de route
  (constaté par l'utilisateur : compteur local à 3 quand le dashboard
  affichait 6, après plusieurs échecs sur un livre en plusieurs lots) - ne
  jamais réintroduire un appel à `record_call()` conditionné à la réussite de
  `generate_content()`. À distinguer de `count_tokens()`
  (`_client.models.count_tokens()`, utilisé par `count_tokens()` du même
  module et par `_split_chapters_into_batches()`) : cet appel est gratuit et
  compté sur un quota séparé (3000 requêtes/minute, propre à `countTokens`),
  jamais sur le RPD/RPM/TPM suivi ici - vérifié empiriquement le 2026-07-21
  (appel réel `count_tokens()` sur le compte de développement : le RPD du
  dashboard AI Studio n'a pas bougé), confirmant la documentation officielle
  ([Firebase AI Logic - Count Tokens](https://firebase.google.com/docs/ai-logic/count-tokens),
  qui documente ce produit précis, pas directement l'API Gemini/AI Studio
  utilisée ici par clé API - aucune page officielle équivalente trouvée pour
  cette dernière). Re-vérifié empiriquement après la migration vers
  `google-genai` (2026-07-21) : 15 appels `count_tokens()` en rafale sur le
  compte de développement n'ont provoqué aucune erreur 429, alors que le
  quota `generate_content` de ce même compte est limité à 5 requêtes/minute -
  confirme que `count_tokens()` reste bien hors de ce quota avec le nouveau
  SDK. Il ne faut donc jamais faire remonter les appels `count_tokens()` dans
  `record_call()`/`QuotaSnapshot`, et il est acceptable d'en faire un
  supplémentaire (ex. pour estimer les tokens d'un prompt avant un échec
  potentiel) sans crainte de consommer le quota journalier serré à 20
  requêtes/jour par défaut.
  `begin_request()`/`end_request()` (ajoutés le 2026-07-21) maintiennent un
  compteur séparé `_requests_in_flight`, exposé en lecture seule via
  `QuotaSnapshot.requests_in_flight` : uniquement un indicateur d'affichage
  (« (+N en cours) » à côté du compteur de requêtes du jour, voir
  `main_window._update_quota_display()`) signalant qu'une requête a été
  envoyée à Gemini et n'a pas encore reçu de réponse, pendant que
  `record_call()` (qui, lui, fait foi pour le quota réel RPD/RPM) n'a pas
  encore pu être crédité faute de réponse. Ne jamais laisser ce compteur
  influencer `requests_today`/`_recent_calls` ni les limites affichées.
  **Isolation par clé API** (`switch_api_key()`, ajoutée le 2026-07-21,
  renommée `switch_context()` le 2026-07-22 pour aussi isoler par modèle) :
  avant ce fix, `daily_state_path` était un chemin fixe unique
  (`.quota_state.json`), donc changer de clé API en cours de journée
  (bouton **Clé API**, ou en testant plusieurs comptes Google) continuait de
  lire/écrire le même fichier, mélangeant silencieusement la consommation de
  deux comptes distincts dans le même compteur affiché - constaté en testant
  avec un second compte pour contourner un quota journalier atteint sur le
  premier. `api_key_hash()` (SHA-256 tronqué à 8 caractères, jamais la clé en
  clair - même dérivation que le hash déjà journalisé par `main_window` dans
  `api_requests.log`, `cle_api_hash=...`) et `daily_state_path_for_key()`
  dérivent un fichier `.quota_state_<hash>_<modele>.json` par (clé, modèle)
  depuis l'introduction du choix de modèle par profil (2026-07-22) : chaque
  modèle utilisé avec une même clé a ses propres compteurs, même si
  `gemini-3.6-flash`, `gemini-3.8-flash` et `gemini-4-hydrogen` partagent
  aujourd'hui les mêmes limites.
  `switch_context(api_key, model)` : no-op si ni le hash ni le modèle n'ont
  changé depuis le dernier appel (ou l'initialisation) ; sinon réinitialise
  tout l'état en
  mémoire (tokens cumulés, fenêtre glissante RPM, `_requests_in_flight` -
  aucun sens pour un autre contexte), pointe `daily_state_path` vers le
  fichier du nouveau contexte, migre une seule fois soit l'ancien fichier
  unique `.quota_state.json`, soit le fichier par clé sans modèle
  `.quota_state_<hash>.json` (avant le 2026-07-22, uniquement si le modèle
  sélectionné est celui par défaut `MODEL_NAME`, seul modèle ayant pu produire
  ce fichier) s'ils existent encore et que le nouveau fichier n'existe
  pas (`_migrate_legacy_daily_state_if_needed()`, `Path.replace()`), puis
  recharge le compteur RPD persistant de ce fichier. Appelée par
  `main_window` : à la construction de `MainWindow` si une clé est déjà
  enregistrée (sinon l'affichage resterait sur le tracker construit avec un
  chemin provisoire `.quota_state_pending.json` jusqu'au premier lancement),
  dans `_on_summarize_clicked()` juste après `_ensure_api_key()` (avant de
  créer le `SummarizeWorker`, avec le modèle résolu du profil actif), et dans
  `_prompt_for_api_key()` juste après
  l'enregistrement d'une nouvelle clé (avec rafraîchissement immédiat de
  l'affichage via `_update_quota_display()`, sans attendre la prochaine
  génération).

- **`app/update_checker.py`** : vérification de la disponibilité d'une
  nouvelle version de Distillat via l'API GitHub Releases
  (`Bruno-Aublet/Distillat`), au démarrage uniquement (pas de menu "À propos"
  dans cette application, contrairement à d'autres projets de l'auteur).
  `check_for_updates_on_startup()` lance la requête réseau dans un
  `threading.Thread` daemon (ne retarde jamais l'affichage de la fenêtre) et
  compare les versions via `packaging.version.Version` ; silencieux en cas
  d'erreur réseau, d'absence de mise à jour, ou de tag GitHub malformé
  (`_is_newer()` retourne `False` sans lever). Seule une mise à jour trouvée
  a un effet visible : appel de `main_window.show_update_banner()`.
  `releases_page_url()` (lien « Téléchargement » du bandeau de mise à jour et
  du footer), `repo_page_url()` (lien « Code source » du footer) et
  `project_site_url()` (lien « Page web » du footer, ajouté le 2026-07-22,
  vers https://bruno-aublet.github.io/Distillat/, la landing page du projet
  hébergée via GitHub Pages) exposent chacun une simple constante d'URL, sans
  appel réseau.

- **`app/book_report.py`** (`BookReport`, `Character`) : structure de données
  centrale de la fiche + sérialisation JSON (`to_json`/`from_json`/`save`/`load`,
  `FILE_FORMAT_VERSION = 3`). `extra_generated_text` existe uniquement en
  mémoire (jamais persisté, ni JSON ni PDF) : contenu superflu généré par
  Gemini, à la disposition de l'utilisateur via l'UI mais pas de la fiche.
  `missing_fields` (ajouté le 2026-08-01, même philosophie que
  `extra_generated_text` : jamais persisté ni sérialisé) porte les libellés
  d'onglet des champs que Gemini a renvoyés vides lors de cette génération,
  affichés une seule fois en avertissement par `main_window._on_finished_ok()`
  juste après affichage de la fiche - voir `app/gemini_client.py` ci-dessous
  pour le détail du changement de comportement (fiche partielle affichée au
  lieu d'un rejet total).
  `ai_model` (ajouté avec le passage à `FILE_FORMAT_VERSION = 3`, contrairement
  aux deux champs ci-dessus persisté dans le JSON) porte le nom du modèle
  Gemini ayant généré la fiche (ex. `"gemini-2.5-flash"`), renseigné aux deux
  sites de construction de `BookReport` dans `generate_book_report()`
  (`app/gemini_client.py`, paramètre `model` déjà disponible aux deux
  `return BookReport(...)`) : simple mention de transparence sur l'origine IA
  du contenu (jamais présentée comme une certification légale type C2PA),
  affichée en pied de page par `pdf_export.export_book_report_to_pdf()` si non
  vide. Chaîne vide (`""`, jamais `None`) pour une fiche antérieure à ce champ
  ou de provenance inconnue - `from_json()` retombe sur `data.get("ai_model", "")`,
  même logique de compatibilité ascendante que `detailed_summary_text`.
  `ensure_ai_model_mentioned()` renseigne `ai_model` avec la mention générique
  `tr("book_report.legacy_ai_model")` ("Gemini (modèle exact non
  enregistré)") si vide, et retourne `True` dans ce cas (`False` si le champ
  était déjà renseigné, pour signaler à l'appelant si une réécriture du
  fichier est nécessaire) : appelée lors de la migration `.distillat.json`
  -> `.dstl` (voir section dédiée ci-dessous), pour qu'aucune fiche produite
  par Distillat ne reste sans mention d'origine IA une fois migrée, même une
  fiche générée avant l'ajout de ce champ.
  `save()` écrit de façon atomique (`config.atomic_write_text()`,
  2026-12-15) : une interruption laisse intacte la fiche existante.
  `from_json()`/`load()` ne réécrivent jamais le fichier source (même si la
  couverture est recompressée au passage, en mémoire uniquement) : une
  simple lecture ne doit jamais modifier le fichier lu. La couverture base64
  d'une fiche chargée est plafonnée à `MAX_COVER_B64_LENGTH` (20 millions de
  caractères, soit ~15 Mo décodés - très au-dessus de toute couverture
  légitime) avant décodage : au-delà, elle est ignorée et la fiche se charge
  sans couverture plutôt que de décoder en mémoire le blob démesuré d'un
  fichier `.dstl` (ou l'ancien `.distillat.json`) piégé ou corrompu (audit de sécurité du
  2026-07-22), même philosophie que `shrink_cover_image()` (une couverture
  inutilisable ne fait jamais échouer le chargement).
  `sanitize_filename()` nettoie un titre de livre pour en faire un nom de
  fichier Windows valide, par exclusion (retire uniquement les caractères
  réellement interdits par Windows `< > : " / \ | ? *` et les caractères de
  contrôle) et non par liste blanche : tout le reste, y compris la
  ponctuation peu courante (`&`, `#`, `@`...) et les accents, est conservé.
  Utilisée à la fois pour le nom de fichier de la fiche JSON (`save()`) et
  pour celui de l'export PDF (`main_window.py`). Retombe sur `fallback`
  (résolu via `tr("book_report.fallback_filename")` si non fourni
  explicitement, jamais figé en français : le paramètre par défaut ne peut
  pas appeler `tr()` au chargement du module, avant que la langue soit
  initialisée) pour un nom réservé Windows (`CON`, `NUL`, `COM1`...) ou se
  terminant par un point/espace après nettoyage.

### Migration `.distillat.json` -> `.dstl`

Extension des fiches changée de `.distillat.json` à `.dstl` (plus courte),
sans changement du format JSON lui-même (mêmes clés, même mécanique de
sérialisation), si ce n'est le complément de `ai_model` décrit plus bas.
L'ancien format reste reconnu indéfiniment en lecture
(`main_window.LEGACY_REPORT_EXTENSION`), migré vers le nouveau via deux
mécanismes complémentaires, tous deux dans `app/main_window.py` :
- **Au fil de l'eau** : `_load_report_from_path()` détecte une fiche ouverte
  (chargement ou glisser-déposer) sous l'ancien nom et appelle
  `_migrate_legacy_report(legacy_path, result)` (`result` : l'objet
  `BookReport` déjà chargé), qui la renomme sur place (`Path.rename`, jamais
  de perte si la cible est inaccessible : le chemin d'origine reste utilisé
  et un avertissement est affiché plutôt que de bloquer le chargement),
  informe l'utilisateur par popup, puis propose `_offer_bulk_migration()`.
- **En masse, sur confirmation explicite** : `_offer_bulk_migration()` pose
  la question oui/non (jamais automatique sans accord explicite), fait
  choisir un dossier via `QFileDialog.getExistingDirectory` (pré-rempli avec
  le dossier de la fiche qui vient d'être migrée), puis parcourt
  récursivement (`Path.rglob`) tous les `*.distillat.json` du dossier choisi
  pour les renommer en `.dstl`. Ne jamais écraser un `.dstl` déjà existant du
  même nom (comptabilisé comme erreur dans le résumé final plutôt qu'écrasé
  silencieusement).

Les deux mécanismes appellent aussi `BookReport.ensure_ai_model_mentioned()`
sur chaque fiche renommée avec succès, et réenregistrent le fichier `.dstl`
si le champ vient d'être complété (voir la section `book_report.py`
ci-dessus) : la migration d'extension est le meilleur moment pour garantir
que toute fiche produite par Distillat porte une mention d'origine IA, même
approximative pour les fiches générées avant l'ajout de ce champ. Côté
migration en masse, une fiche dont le JSON ne peut pas être relu/réécrit
après le renommage (fichier corrompu, erreur disque) reste comptée en succès
pour le renommage lui-même : seule la complétion de `ai_model` échoue
silencieusement dans ce cas, sans jamais faire remonter d'erreur au résumé
final ni annuler le renommage déjà effectué.

`config.copy_sample_reports()` applique le même principe anti-doublon pour
les fiches d'exemple : si l'utilisateur possède déjà `X.distillat.json` mais
pas encore `X.dstl` côté `get_reports_dir()`, elle renomme l'existant plutôt
que de copier une nouvelle fois depuis la source (qui distribue désormais ses
fiches d'exemple en `.dstl`), pour ne jamais aboutir à un doublon de la même
fiche d'exemple sous les deux extensions.

Les deux fiches d'exemple du dossier `Fiches/` du projet portent un `ai_model`
qui mentionne explicitement Claude (Anthropic), pas Gemini : leur contenu a
été rédigé manuellement comme démonstration, jamais généré via l'API Gemini
de Distillat - `ai_model` reflète honnêtement cette origine plutôt que de
laisser croire à une génération réelle.

- **Récapitulatif de série** : résumé d'une série écrit **à partir des fiches
  seulement**, jamais des livres. Cinq modules :
  - **`app/series_recap.py`** : données, sans interface ni Gemini.
    `SeriesRecap` est enregistré en `.dstl` avec `"report_type":
    "series_recap"` ; `load_report()` rend une `BookReport` ou un `SeriesRecap`
    selon cette étiquette. Pas de clé `short_summary`, ce qui fait refuser le
    fichier par les versions de Distillat qui ne connaissent pas les séries. Les
    couvertures sont sous `"cover"`, jamais `cover_image_base64` : la DLL de
    miniatures prendrait la première venue pour celle du fichier. Cette clé, à la
    racine, ne contient que l'image de l'Explorateur (`thumbnail_image()` :
    éventail et bandeau « SÉRIE », dans la langue de l'interface), écrite par
    `save()` et jamais relue par Distillat. Les livres sont
    retenus par nom de fichier, sans dossier, pour ne pas écrire le nom de
    l'utilisateur Windows dans un fichier qui peut être partagé. `SeriesJob` est
    le travail en cours (livres, paquets, réponses reçues).
  - `plan_batches()` : 10 livres au plus par requête, moins si les fiches sont
    trop grosses, jamais une fiche coupée. Un seul paquet : une requête. Sinon
    une par paquet, l'une après l'autre, plus une finale (`request_count()`).
  - **`app/series_generation.py`** : `generate_series_recap()` envoie à chaque
    paquet les personnages et les intrigues des réponses précédentes
    (`{previous_notes}`). « L'histoire » n'est pas réécrite par la dernière
    requête : l'application met bout à bout celles des paquets.
    `SeriesWorker` a les mêmes signaux que `SummarizeWorker`, et reprend seul
    les requêtes déjà réussies du même récapitulatif (mêmes textes, même ordre,
    même nom, même langue). `ReportCounter` compte les tokens avant le
    lancement (gratuit chez Gemini, hors quota de requêtes).
  - **`app/series_prompts.py`** : les trois prompts par défaut, dans chaque
    langue. Validés par l'utilisateur : ne pas les modifier sans son accord.
  - **`app/series_window.py`** (`SeriesWindow`) : préparation (nom, ordre des
    livres à la souris, ajout, retrait, nombre de requêtes). Les fiches sont
    relues si elles ont changé depuis leur décompte, y compris au lancement.
    Non modale. Se ferme quand le récapitulatif démarre, reste ouverte si le
    lancement est refusé. Après `setMovement(Static)`, `_CoverList` doit
    réautoriser le dépôt sur son `viewport()`, sinon aucun livre ne peut être
    déplacé (bug corrigé le 2027-01-02).
  - **`app/cover_wheel.py`** (`CoverWheel`) : roue des couvertures de l'onglet
    Couverture. Une place vide sépare le dernier livre du premier et ne s'arrête
    jamais au centre. Contient aussi les dessins partagés : numéro rouge et
    mention en diagonale.

- **`app/library.py`** (`Library`) : bibliothèque de fiches, un fichier à part
  entière (SQLite, `.dstb`) **qui ne dépend pas des fiches** : un livre y reste
  même si son `.dstl` a disparu. Garde titre, auteur, couverture réduite et
  emplacement, jamais le texte de la fiche. Aucune interface.
  - **Ne supprime, ne déplace et ne renomme jamais un fichier de fiche**
    (exigence ferme de l'utilisateur). Enlever un livre met `removed` à 1 : la
    ligne est gardée pour reconnaître plus tard une fiche « enlevée
    auparavant », et la remettre dans les groupes où elle était.
  - `_open()` : une transaction par opération, fichier aussitôt refermé
    (plusieurs fenêtres, fichier copiable à tout moment). Toute erreur devient
    `LibraryError` ; un fichier illisible n'est jamais écrasé.
  - `read_report()` lit une fiche (empreinte SHA-256 du fichier, et le reste
    seulement si ce contenu est inconnu). `sort_reports()` répartit les fiches
    lues : nouvelles, enlevées auparavant, déjà présentes (même fichier ou
    contenu identique), déplacées (contenu identique dont l'ancien fichier
    n'existe plus : seul l'emplacement est mis à jour). `add()` ajoute, et
    retient les dossiers pour « Chercher de nouvelles fiches ».
  - Sous-groupes : `groups.parent_id`, un seul niveau. Un nom n'est unique que
    parmi les groupes principaux, ou les sous-groupes d'un même groupe.
  - Groupe automatique (`_automatic_group()`) : le premier sous-dossier sous
    `get_reports_dir()` ou un dossier ajouté ; si la fiche est plus bas, le
    dossier qui la contient devient un sous-groupe (les niveaux intermédiaires
    sont ignorés). Sans sous-dossier : l'auteur, sinon aucun groupe.
    `groups.auto_key` garde
    ce nom d'origine après un renommage ; un groupe supprimé (`deleted`) n'est
    jamais recréé. Un groupe vide reste dans la liste.
  - Un livre peut être dans plusieurs groupes et sous-groupes (table
    `memberships`) : le déposer sur un groupe l'y **ajoute**, sans le retirer
    des autres. Être dans un sous-groupe, c'est être dans son groupe principal,
    qu'il y ait ou non une ligne pour celui-ci ; `_leave()` en crée une quand
    un livre sort de son dernier sous-groupe. Compteurs sans doublon.
  - `delete_group()` supprime aussi les sous-groupes (avertissement dans
    `LibraryWindow._delete_group()`). Les livres restent dans leurs autres
    groupes ; ceux d'un sous-groupe supprimé seul, dans son groupe principal.
  - Format du fichier : `PRAGMA user_version`, conversions dans `_open()`. La
    version 1 (un seul groupe par livre) est convertie à la première ouverture,
    comme la version 2 (sans séries).
  - Récapitulatifs de série : des livres comme les autres, signalés par la table
    `series` (à part, pour que `cover` reste la dernière colonne de `books`) et
    comptés séparément (`Group.series_count`). Leur image est un éventail de
    trois couvertures (`series_recap.fan_image()`, PNG transparent). `add()` les
    place dans le groupe d'où ils ont été lancés (`group_id`).
  - Annuler/refaire : `_undoable()` compare les lignes avant et après l'action
    et ne retient que les colonnes changées, pour ne pas défaire au passage une
    mise à jour faite entre-temps par une sauvegarde. En mémoire seulement,
    volontairement : perdu à la fermeture de Distillat.
  - La colonne `cover` doit rester la dernière de sa table, et aucune requête ne
    doit parcourir `books` une fois par groupe : SQLite relirait toutes les
    images (0,6 s par rafraîchissement pour 330 livres, mesuré le 2027-01-02).

- **`app/library_window.py`** (`LibraryWindow`) : fenêtre de la bibliothèque.
  - Sans parent, sinon Windows la garderait toujours devant la fenêtre
    principale ; `MainWindow.closeEvent()` la ferme donc explicitement. L'objet
    `Library` appartient à `MainWindow`, pour qu'annuler/refaire survive à la
    fermeture de cette fenêtre.
  - `_ShelfView` : `QListWidget` en mode icônes. Les planches sont peintes sous
    les livres, une par rangée, y compris dans un groupe vide. `_BookDelegate`
    pose le bas de chaque couverture sur la planche.
  - `_GroupTree` : groupes et sous-groupes. Les traits vers les sous-groupes
    sont dessinés dans `drawBranches()`, le style de Windows n'en ayant plus.
    Groupes repliés retenus tant que la fenêtre est ouverte.
  - Glisser-déposer : des livres vers `_GroupTree` (type MIME interne), des
    fiches ou des dossiers depuis l'Explorateur vers la fenêtre, toujours
    acceptés en **copie** (en déplacement, l'Explorateur pourrait effacer le
    fichier d'origine). Le traitement est différé après le dépôt, comme dans
    `DropZone`.
  - Touche Suppr ou Retour arrière sur les étagères : enlève du seul groupe ou sous-groupe
    affiché, ou de la bibliothèque dans « Tous les livres ». Enlever de la
    bibliothèque demande toujours confirmation. Chaque ajout ou suppression est
    confirmé dans `status_label`, à écrire **après** `_change()`. Annuler et
    refaire aussi : `_describe_change()` compare la bibliothèque avant et après.
  - Séries : premières de leur groupe, avec un bandeau rouge dessiné par
    `_BookDelegate` (donc traduit). Les boutons « Récapitulatif de série... » et
    « Mettre à jour le récapitulatif » appellent `prepare_series`, fourni par
    `MainWindow`. Pour une mise à jour, chaque livre est retrouvé par son nom de
    fichier, puis par son titre et son auteur.
  - `ScanWorker` lit les fiches hors du thread d'interface ; les écritures se
    font dans le thread d'interface.
  - Importe `main_window` comme module (et réciproquement) : importer des noms
    créerait une importation circulaire.
  - Côté `MainWindow` : `_on_open_library_report()` (fichier absent, génération
    en cours : autre fenêtre libre ou nouvelle, limite de 4),
    `_record_in_library()` après chaque sauvegarde (un échec n'annule jamais la
    sauvegarde, une fiche enlevée exprès n'est pas remise), et message
    `"library_changed"` envoyé aux autres instances.

- **`app/pdf_export.py`** : export de la fiche en PDF via ReportLab (pas de
  dépendance système, contrairement à WeasyPrint). Style éditorial
  navy/gold : bandeaux de titre de section (`_TagHeading`), lettrine
  dessinée à la main sur le premier paragraphe de chaque section
  (`_DropCapBlock`/`_dropcap_flowables`, justification calculée mot à mot).
  `_body_flowables()` interprète le texte stocké ligne par ligne : une ligne
  `### `/`## `/`# ` devient un titre stylé, tout le reste est un paragraphe de
  corps (le tout premier reçoit la lettrine). Couverture = première page du
  PDF source si présente. Un chapitre par `PageBreak`.
  `_description_parts()` découpe en plusieurs lignes de tableau la description
  d'un personnage plus haute qu'une page, qui faisait sinon échouer tout
  l'export (`LayoutError`) ; ne pas utiliser `splitInRow` de ReportLab à la
  place, qui boucle sans fin sur certaines longueurs (2026-12-15).
  `export_series_recap_to_pdf()` : première page avec toutes les couvertures
  numérotées (`_CoverGrid`, autant de colonnes qu'il en faut) et la liste des
  livres, puis les cinq parties. Partie commune avec les fiches : `_build_pdf()`.
  `_footer_factory(book_title, ai_model)` dessine le pied de page
  (`onLaterPages`, absent de la première page) : nom du livre à gauche
  (raccourci par `_shorten_to_width()` s'il atteignait le numéro de page),
  numéro de page à droite, et depuis l'ajout de ce paramètre une troisième
  ligne centrée sous le séparateur, en italique très petit (6.5pt, couleur
  atténuée `INK_MUTED`) - `tr("pdf_export.ai_generated_footer",
  model=ai_model)` (ex. « Généré par IA (nom du modèle) ») si `ai_model` est
  renseigné, sinon `tr("pdf_export.ai_generated_footer_unknown_model")`
  (« Généré par IA », sans nom de modèle) - discrète mais visible à la
  lecture, systématiquement présente (contrairement à la mention dans les
  métadonnées ci-dessous, absente si `ai_model` est vide) pour qu'un PDF
  exporté par Distillat porte toujours cette mention visuelle, y compris pour
  une fiche résiduelle jamais passée par la migration qui renseigne
  normalement `ai_model` (voir `ensure_ai_model_mentioned()` plus haut). Vient
  en complément, pas en remplacement, de la mention dans les métadonnées du
  document via le
  paramètre `keywords=` de `SimpleDocTemplate` dans
  `export_book_report_to_pdf()`
  (`tr("pdf_export.ai_generated_keywords", model=result.ai_model)` si
  `ai_model` n'est pas vide, chaîne vide sinon), propriété PDF standard
  `/Keywords` consultable via les propriétés du fichier dans un lecteur PDF,
  celle-ci jamais imprimée ni affichée à la lecture du document.

  ReportLab n'écrit que le dictionnaire `/Info` classique (titre, auteur,
  mots-clés ci-dessus), lisible par `pypdf`/Adobe Acrobat mais jamais affiché
  par l'onglet Détails des propriétés Windows (Explorateur), qui ne lit que
  les métadonnées **XMP** (bloc XML/RDF séparé, absent des PDF ReportLab par
  défaut) - constaté en conditions réelles : Titre, Auteurs et Mots clés
  restaient vides dans cette fenêtre alors que `pypdf` les lisait
  correctement dans le même fichier. `export_book_report_to_pdf()` rouvre
  donc le PDF juste après `document.build(...)` avec **pikepdf** (bibliothèque
  basée sur qpdf, wheels Windows autonomes) : `pdf.open_metadata()` (context
  manager) puis assignation de `dc:title`/`dc:creator`/`pdf:Keywords` (mêmes
  valeurs que le `/Info` déjà écrit, `pdf:Keywords` omis si `ai_model` est
  vide), `pdf.save(output_path, ...)` avec `allow_overwriting_input=True`
  (nécessaire pour réécrire le chemin qu'on vient d'ouvrir). Le `/Info`
  classique n'est ni retiré ni modifié : XMP s'ajoute en plus, les deux
  systèmes coexistent. Toute erreur pikepdf est absorbée silencieusement
  (`try/except Exception: pass`) : le PDF de base, avec `/Info` déjà correct,
  existe déjà à ce stade et reste utilisable même si l'ajout XMP échoue -
  jamais bloquant pour l'export dans son ensemble. Aucun PDF déjà généré
  n'est jamais retouché après coup : l'écriture XMP fait partie de la même
  passe d'export que la génération initiale.

- **`app/main_window.py`** (le plus gros fichier) : toute l'UI.
  - `MainWindow` : fenêtre principale, zone de glisser-déposer (`DropZone`,
    accepte EPUB/PDF à résumer ou `.dstl`/`.distillat.json` à recharger), sélecteur de
    langue (`QComboBox` dans l'en-tête, voir `app/i18n.py`) et rappel discret
    sous l'en-tête indiquant la langue de sortie des fiches générées
    (`output_language_hint_label`), boutons de gestion de fiche
    (Charger/Sauvegarder/Fermer/Exporter PDF), 5 onglets de résultat
    (Couverture, Résumé court, Résumé détaillé, Personnages, Analyse),
    affichage de quota en temps réel, chrono écoulé pendant la génération,
    bandeau de mise à jour disponible (`update_banner_label`, masqué par
    défaut, voir `app/update_checker.py`), label du profil de clé API actif
    (`active_profile_label`, à côté du bouton "Profils") : affiche depuis le
    2026-07-22 le nom du profil et le modèle Gemini actuellement utilisé
    (`profile.get("model", MODEL_NAME)`) sur deux lignes distinctes (`\n`
    dans la clé de traduction `main_window.active_profile_label`, `Qt.AlignCenter`),
    rafraîchi par `_update_profile_label()` à chaque changement de profil
    actif ou de modèle via la fenêtre **Profils**. Depuis le 2026-08-23, si le
    modèle du profil actif diffère de `MODEL_NAME` (modèle par défaut actuel,
    ex. un profil resté sur `gemini-3.6-flash` ou `gemini-3.8-flash` après
    l'ajout de `gemini-4-hydrogen`, ou sur un modèle retiré depuis de la
    liste comme `gemini-3.7-flash`). Cette règle suppose que `MODEL_NAME` est
    toujours le modèle le plus récent de `AVAILABLE_MODELS` (le tooltip
    affirme que le profil "n'utilise pas le modèle le plus récent") : un
    modèle plus récent que `MODEL_NAME` ajouté sans en faire le défaut serait
    signalé à tort comme obsolète (constaté le 2026-11-20 en ajoutant
    `gemini-4-hydrogen` avec `gemini-3.8-flash` encore par défaut, résolu en
    faisant de `gemini-4-hydrogen` le nouveau défaut), le label passe en couleur orange (`#b36b00`, via
    `_set_profile_label_color()` qui modifie la `QPalette` du label plutôt
    que son `styleSheet` - une feuille de style Qt sur le widget se propage
    aussi à son tooltip, ce qui aurait teinté le texte de l'info-bulle en
    orange) et affiche un tooltip explicatif
    (`main_window.active_profile_outdated_model_tooltip`) invitant à changer
    de modèle dans **Profils**. Ce tooltip s'affiche sans le délai de survol
    par défaut de Qt (~700ms) grâce à `_InstantTooltipFilter` (event filter
    installé sur `active_profile_label`), qui déclenche `QToolTip.showText()`
    dès `QEvent.Enter` plutôt que d'attendre `QEvent.ToolTip` (émis par Qt
    seulement après le délai natif, donc inefficace pour un affichage
    instantané même intercepté) et masque le tooltip explicitement sur
    `QEvent.Leave`. Depuis le 2026-12-15 (choix de l'utilisateur), le label est
    vert (`#2ea04f`) quand le profil utilise `MODEL_NAME`, et gris (`#555555`)
    seulement sans profil actif.
  - `setMinimumSize(400, 300)` (appelé dans `__init__`, avant
    `_size_to_available_screen()` qui dimensionne/positionne la fenêtre à
    l'ouverture) : sans cet appel, Qt calcule automatiquement une taille
    minimale à partir du contenu du layout (header, onglets...), assez
    grande pour empêcher Windows Snap de réduire la fenêtre à 1/4 d'écran
    sur certains moniteurs (constaté le 2026-07-22). Cette valeur volontai-
    rement petite ne réorganise jamais le contenu du layout : en dessous de
    sa taille confortable habituelle, le contenu peut se chevaucher ou être
    partiellement coupé (comportement standard d'une fenêtre Qt redimen-
    sionnée sous sa taille naturelle), et retrouve son affichage normal dès
    qu'elle est réagrandie. Exception : la couverture se réduit au lieu de
    recouvrir le titre (voir `CoverLabel`).
  - Taille d'ouverture (`_size_to_available_screen()`) : 820 x 1000, limitée à
    la place disponible à l'écran. Hauteur passée de 950 à 1000 le 2027-01-02,
    pour que la couverture garde sa taille normale avec `steps_bar` affichée.
  - `_resolve_active_profile()` (appelée dans `__init__`, juste après la
    construction de `self.quota_tracker`) : attribue à cette instance le
    premier profil de `config.list_profiles()` (dans l'ordre
    d'enregistrement) dont `instance_lock.acquire_profile_lock()` réussit ET
    dont la clé API est réellement lisible via keyring, bascule aussitôt
    `quota_tracker.switch_context()` dessus (avec le modèle du profil, voir
    ci-dessus). Un profil dont le verrou est
    acquis mais dont la clé n'est pas lisible (Gestionnaire d'identification
    Windows indisponible pour cette entrée précise) libère aussitôt son
    verrou et cède la place au profil suivant plutôt que de rester
    "actif" sans clé utilisable (corrigé à l'audit du 2026-07-22 : le garder
    ainsi bloquait ce profil pour toute autre instance sans qu'aucune
    génération ne soit possible avec lui depuis celle-ci). Si des profils
    existent mais sont tous verrouillés par d'autres instances ou sans clé
    lisible, `self.active_profile` reste `None` sans qu'aucun avertissement ne
    s'affiche au démarrage (un `QMessageBox` ouvert dans `__init__()`, donc
    avant `window.show()` dans `main.py`, apparaissait avant même la fenêtre
    principale - déroutant, corrigé le 2026-07-22) : l'utilisateur en est
    informé seulement s'il en a réellement besoin, via `ProfilesDialog`
    (ouvert par `_ensure_api_key()` au clic sur "Résumer"), qui affiche déjà
    quels profils sont occupés (`locked_suffix`). `closeEvent()` libère le
    verrou du profil actif (`instance_lock.release_profile_lock()`) à la
    fermeture propre de la fenêtre. L'appel `_ensure_api_key(prompt_if_missing=False)`
    fait auparavant dans `__init__()` quand `self.active_profile` restait
    `None` a été retiré (audit du 2026-07-22) : sans effet dans ce cas précis
    (la fonction retourne immédiatement `None` sans aucun effet de bord),
    c'était un appel mort.
  - Ligne du fichier sélectionné (`file_label` + `remove_file_button`,
    construits dans `_setup_ui()`, mis à jour dans `_on_file_selected()`,
    `_on_remove_file_clicked()` et `retranslate_ui()`) : le nom de fichier
    affiché passe systématiquement par `_truncate_filename_for_display()`
    (tronque la fin au-delà de 60 caractères et ajoute « (...) », jamais le
    début) pour éviter qu'un nom long ne fasse passer la ligne sur 2 lignes
    ou ne soit coupé en début de nom par le centrage du label ; le nom
    complet reste consultable via `file_label.setToolTip()`. Le style du
    bouton "Retirer" doit rester synchronisé manuellement (`font-size`,
    `font-weight`) avec celui de `file_label`, les deux stylesheets étant
    définis indépendamment. `file_label` est une instance de `ClickableLabel`
    (sous-classe de `QLabel` qui déclenche un callback au clic gauche quand
    `set_click_enabled(True)` a été appelé) : un clic ouvre l'Explorateur
    Windows sur le fichier sélectionné via
    `subprocess.Popen(f'explorer /select,"{chemin}"')`
    (`show_in_explorer()`, appelée par
    `_on_open_selected_file_in_explorer()`). Le clic n'est activé que
    lorsqu'un fichier est effectivement sélectionné (`set_click_enabled(True)`
    dans `_on_file_selected()`, `set_click_enabled(False)` dans
    `_on_remove_file_clicked()`). Point d'attention : passer la commande à
    `Popen` comme une seule chaîne (et non comme une liste d'arguments) est
    volontaire - `explorer.exe` a un parsing d'arguments non standard et
    n'interprète correctement `/select,"chemin"` que comme un seul token brut
    sur la ligne de commande ; passé en liste (`["explorer", "/select,",
    chemin]`), `list2cmdline` insère un espace entre `/select,` et le chemin
    qui fait échouer la sélection (l'Explorateur s'ouvre alors sur "Ce PC"
    plutôt que sur le dossier du fichier).
  - `set_app_icon()` / `show_information()` (2027-01-02) : icône de
    l'application dans les messages d'information et les questions, à utiliser
    à la place de `QMessageBox.information()` et de
    `setIcon(QMessageBox.Question)`. Les avertissements et les erreurs gardent
    volontairement les icônes de Windows, pour rester reconnaissables.
  - `_DisabledReasonFilter` : au survol d'un bouton grisé de la fenêtre
    principale, explique pourquoi il l'est (`MainWindow._disabled_reason()`,
    textes `main_window.disabled_reasons`). Calculé au survol, jamais posé avec
    `setToolTip()` : tout nouveau bouton pouvant être grisé est à ajouter à
    `_disabled_reasons`.
  - `_show_file_saved_message()` : confirmation après l'enregistrement d'une
    fiche ou l'export PDF. Le chemin affiché est un lien qui appelle
    `show_in_explorer()` sans fermer la fenêtre. Point d'attention :
    `QMessageBox` active `openExternalLinks` sur son label interne
    (`qt_msgbox_label`) ; il faut le désactiver pour recevoir
    `linkActivated`. Le chemin est échappé (`html.escape()`), le texte étant
    en HTML. Icône, texte et bouton sont centrés l'un sous l'autre, en
    replaçant les widgets internes de `QMessageBox` dans sa grille, à faire
    en dernier : Qt refait cette grille si l'icône ou le texte informatif
    change ensuite. Réenregistrer la fiche ouverte affiche toujours un simple
    message, sans chemin. `note` : phrase ajoutée sous le chemin (ajout à la
    bibliothèque).
  - `AutoHeightTextEdit` (sous-classe de `QTextEdit` utilisée pour la
    description de chaque personnage dans `_populate_characters_tab()`) :
    ajuste sa hauteur (`setFixedHeight`) à la taille réelle de son contenu via
    `_adjust_height()`, normalement déclenché par son propre `resizeEvent`.
    Ce déclenchement ne suffit pas lorsqu'une fiche déjà affichée est
    remplacée par une autre (`_populate_characters_tab()` rappelée sur une
    fenêtre déjà stabilisée) : la fenêtre ne change alors pas de taille, donc
    aucun `resizeEvent` ne survient sur les nouveaux widgets de description
    après leur `setPlainText()`, qui restent bloqués à la hauteur par défaut
    de `QTextEdit` et deviennent scrollables individuellement malgré
    `setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)`. Seule la toute
    première ouverture d'une fiche échappait à ce bug, la construction
    initiale de la fenêtre déclenchant naturellement un `resizeEvent` en
    cascade. Corrigé le 2026-08-06 par un appel explicite à
    `description_input._adjust_height()` juste après `setPlainText()`, en
    plus du `resizeEvent` existant (toujours utile pour les redimensionnements
    de fenêtre ultérieurs).
  - `_on_finished_ok()` (connectée à `SummarizeWorker.finished_ok`) joue un
    petit son via `winsound.PlaySound(str(config.get_success_sound_path()),
    winsound.SND_FILENAME | winsound.SND_ASYNC)` juste après l'affichage de la
    fiche (`_display_book_report()`), pour signaler la fin de génération sans
    devoir garder l'oeil sur l'application (ajouté le 2026-07-22). `SND_ASYNC`
    pour ne pas bloquer l'UI le temps de la lecture.
  - Le sélecteur de langue est désactivé pendant une génération, comme le
    bouton Prompts (2026-12-15) : les lots restants partiraient sinon avec les
    prompts de la nouvelle langue.
  - `_on_language_changed()` (connecté à `currentIndexChanged` du sélecteur,
    APRÈS l'initialisation de l'index courant pour ne pas se déclencher à la
    construction) appelle `i18n.set_language()` + `config.save_language_setting()`
    puis `retranslate_ui()`, qui réapplique tous les textes **statiques**
    (titres, labels fixes, placeholders, titres d'onglets, boutons) sur les
    widgets déjà construits, sans reconstruire l'UI ni toucher à l'état
    dynamique actuellement affiché (fiche en cours, statut de génération...)
    qui se retraduit de lui-même à sa prochaine mise à jour naturelle : un
    changement de langue à chaud, sans redémarrage, mais aussi sans le risque
    de régression d'un rebuild complet de `_build_ui()` en cours de session.
    Piège rencontré ici avec `self.characters_placeholder` (le texte d'aide
    affiché dans l'onglet Personnages tant qu'aucune fiche n'est chargée) :
    `_clear_result_tabs()` (appelée à la fermeture d'une fiche) recréait un
    nouveau `QLabel` identique visuellement mais dans une variable locale
    jamais réassignée à `self.characters_placeholder`, qui restait donc
    pointer vers l'ancien widget entre-temps détruit par `deleteLater()` via
    `_clear_characters_tab()`. `retranslate_ui()` plantait alors
    (`RuntimeError: wrapped C/C++ object of type QLabel has been deleted`) au
    changement de langue suivant, uniquement après avoir fermé/retiré au
    moins une fiche depuis le lancement de l'application - corrigé le
    2026-08-06 en réassignant bien `self.characters_placeholder` au nouveau
    `QLabel` dans `_clear_result_tabs()`. À garder en tête pour tout futur
    widget recréé dynamiquement puis retraduit par `retranslate_ui()` : la
    référence `self.xxx` doit toujours pointer vers le widget réellement
    présent dans le layout, jamais vers une variable locale de substitution.
  - `_on_new_instance_clicked()` (bouton dans le header, à droite immédiate
    du titre "Distillat" - ajouté le 2026-07-22) : lance une nouvelle
    instance de Distillat via `subprocess.Popen()`, après vérification de
    `instance_lock.count_alive_instances() < instance_lock.MAX_INSTANCES`
    (message dédié si la limite est atteinte, sans lancer de processus).
    Résolution du chemin selon le mode (`getattr(sys, "frozen", False)`,
    même marqueur que partout ailleurs dans `app/config.py`) : en mode
    compilé, `sys.executable` pointe déjà sur `Distillat.exe`
    (`subprocess.Popen([sys.executable])`) ; en développement, il pointe sur
    l'interpréteur Python du venv, à qui il faut passer le chemin de
    `main.py` en argument (`config.get_app_dir() / "main.py"`, qui résout
    déjà correctement la racine du projet en dev). Ne précise jamais `cwd=` :
    `Popen` hérite du répertoire de travail du parent, et aucune fonction de
    résolution de chemin du projet n'en dépend. Ne vérifie PAS au préalable
    qu'un profil de clé API sera disponible pour la nouvelle instance : celle-
    ci affichera elle-même l'avertissement déjà existant
    (`_resolve_active_profile()`) si aucun profil n'est libre, pour ne pas
    dupliquer cette logique ici - seul le nombre d'instances est vérifié en
    amont, puisque ce n'est pas une ressource par compte Google mais un
    simple plafond d'ergonomie.
  - Positionnement en cascade des nouvelles fenêtres (`_size_to_available_screen()`,
    ajouté le 2026-07-30) : une nouvelle instance apparaissait auparavant
    exactement à la même position que les fenêtres déjà ouvertes (calcul de
    centrage fixe), la masquant totalement. Un décalage de `cascade_step = 40`
    pixels (horizontal et vertical) est désormais appliqué, multiplié par
    `instance_lock.count_alive_instances()` lu à cet instant précis - AVANT
    l'appel à `instance_lock.register_instance()` plus loin dans `__init__()`,
    ce qui donne directement le rang de cette instance parmi celles déjà
    ouvertes sans compter la sienne. Le décalage est borné
    (`min(offset, available.width()/height() - width/height)`) pour ne
    jamais sortir de l'écran disponible quand plusieurs instances
    s'accumulent, retombant alors sur le bord de l'écran plutôt que de
    dériver hors champ.
  - Blocage global du bouton pendant qu'un lancement est en cours (ajouté le
    2026-07-30, remplace une première tentative par fichier de verrou
    partagé entre process qui s'est révélée sujette à plusieurs conditions
    de course non résolues - voir historique de `app/instance_lock.py` :
    verrous orphelins mal détectés à cause de processus "lanceurs"
    `python.exe` d'un venv qui se terminent avant le vrai enfant, comptage
    lu par plusieurs process avant qu'aucun marqueur n'existe encore). Le
    nouveau mécanisme n'utilise plus aucun fichier partagé entre process, uniquement
    des canaux `QLocalServer`/`QLocalSocket` (module `PyQt5.QtNetwork`)
    annoncés explicitement entre fenêtres :
    - `_setup_new_instance_channel()` (appelée dans `__init__()`, juste après
      `instance_lock.register_instance()`) ouvre un `QLocalServer` propre à
      cette instance, nommé via `instance_lock.local_server_name_for_pid(os.getpid())`
      (`"Distillat_instance_<pid>"`). `QLocalServer.removeServer(server_name)`
      est appelé avant `listen()` pour nettoyer un éventuel canal fantôme
      laissé par un crash antérieur (recommandation de la documentation Qt).
    - Chaque message transporte un contenu texte réel (`"starting"` ou
      `"ready"`, lu via `readyRead` puis `socket.readAll()`) : une première
      version ne transmettait qu'une connexion sans contenu et traitait
      toute connexion entrante comme "ready", ce qui réactivait par erreur
      le bouton des autres fenêtres au lieu de le désactiver (bug "le
      blocage n'est pas global" du 2026-07-30).
    - `_broadcast_new_instance_starting()` (appelée en tête de
      `_on_new_instance_clicked()`, avant `subprocess.Popen()`) désactive le
      bouton de cette fenêtre puis envoie `"starting"` (via
      `_send_instance_message()`) à chaque autre instance vivante
      (`instance_lock.list_alive_instance_pids()`), qui désactive alors le
      sien à réception (`_on_instance_message()`).
    - `_announce_ready_to_all_instances()` (appelée en toute fin de
      `__init__()`, après `_build_ui()`) réactive directement le bouton de
      cette fenêtre puis diffuse `"ready"` à toutes les autres instances
      vivantes, qui réactivent alors le leur.
    - Le bouton démarre désactivé dès sa création dans `_build_ui()`
      (`setEnabled(False)`), le temps que l'instance ait fini de s'initialiser
      et d'ouvrir son propre canal.
    - `_send_instance_message(pid, message)` : `QLocalSocket.connectToServer()`
      est asynchrone, l'écriture n'a lieu qu'au signal `connected` (jamais
      immédiatement après l'appel) ; une instance injoignable (fermée
      entre-temps, canal pas encore ouvert) est ignorée silencieusement via
      `errorOccurred`.
    - `closeEvent()` ferme le serveur (`self._new_instance_server.close()`)
      à la fermeture propre de la fenêtre, en plus de
      `instance_lock.unregister_instance()`.
    - `instance_lock.list_alive_instance_pids()` (nouvelle fonction, dont
      `count_alive_instances()` n'est plus qu'une façade `len(...)`) expose
      la liste des PID plutôt que leur seul nombre, nécessaire pour cibler
      les canaux à notifier.
    - Depuis le 2026-08-01, ce même canal transporte aussi un troisième
      message, `"resumes_changed"` (`_on_instance_message()` appelle alors
      `_refresh_pending_resumes_button()`), diffusé par
      `_broadcast_resumes_changed()` à chaque acquisition ou relâchement du
      verrou de sélection sur un livre en attente (voir
      `_lock_selected_resume_state()`/`_release_selection_lock()` et le
      paragraphe `pending_resumes_button` plus bas) : chaque fenêtre
      rafraîchit alors instantanément son bouton "Reprises en attente" sans
      aucun polling, un premier essai à base de `QTimer` (1 s, sur le modèle
      de `PendingResumesDialog._refresh_locked_states()`) s'étant révélé trop
      lent à l'usage (délai perceptible avant qu'une autre fenêtre ne se
      grise). Le `QTimer` de `pending_resumes_button` (voir plus bas) reste
      néanmoins en place, à un intervalle bien plus large (15 s) : il ne sert
      plus que de filet de secours pour l'unique cas non couvert par ce
      canal, une instance injoignable au moment de la diffusion.
    - Deux derniers messages, ajoutés avec l'ouverture par double-clic d'un
      `.dstl` (voir `main.py` ci-dessus) : `"is_empty?"`, envoyé par un
      process candidat pour savoir si cette instance est un écran d'accueil
      libre - `_on_instance_message()` répond alors immédiatement
      `b"empty"`/`b"busy"` **sur ce même socket** (seul cas du canal avec
      réponse synchrone, tous les autres messages étant fire-and-forget)
      selon `_is_empty_state()` (`selected_book_path`, `selected_series`,
      `last_result` et `_selection_locked_book_hash` tous à `None`, et aucune
      génération en cours : `worker` garde la dernière génération même
      terminée, tester `worker is None` rendait la fenêtre occupée pour
      toujours, corrigé le 2027-01-02), puis appelle
      `socket.disconnectFromServer()` explicitement plutôt que d'attendre la
      fermeture naturelle du socket par l'émetteur. Et
      `f"open_report:{path}"`, envoyé une fois qu'un process candidat a reçu
      `"empty"` : l'instance qui le reçoit appelle directement
      `self._load_report_from_path(path)` (même méthode que le chargement
      manuel, migration `.distillat.json` -> `.dstl` incluse) puis se met au
      premier plan (`self.raise_()`/`self.activateWindow()`). Aucune
      confirmation de perte de fiche non sauvegardée n'est nécessaire ici :
      le message n'est envoyé qu'après confirmation `"empty"` par le sondage,
      donc rien à perdre côté de cette instance.
  - Dialogues : `ProfilesDialog` (gestion des profils de clé API - ajout,
    renommage, modification de la clé, suppression, sélection du profil
    actif de cette instance via le bouton "Utiliser" ou un double-clic sur le
    profil, tous deux reliés à `_on_use_clicked()` ; remplace l'ancien
    `ApiKeyDialog` à clé unique depuis le support multi-instances du
    2026-07-22, voir `app/instance_lock.py` et le paragraphe clé API de
    `app/config.py` plus haut ; `ProfileEditDialog`, sous-dialogue
    nom+clé, factorise le champ clé avec bouton oeil via `_ApiKeyInputRow`).
    Utiliser/Modifier/Supprimer sont désactivés tant qu'aucun profil n'est
    sélectionné dans `list_widget` (`_on_selection_changed()`, basé sur
    `selectedItems()`, jamais `currentItem()`/`currentRowChanged` : bug
    corrigé le 2026-07-22, ces derniers restaient positionnés sur le premier
    profil même sans sélection utilisateur réelle - à l'ouverture parce que
    `QListWidget` sélectionne automatiquement la première ligne dès qu'un
    item y est ajouté, et ensuite parce qu'un clic dans une zone vide de
    la liste ne change pas `currentRow`/`currentItem` par défaut - si bien
    que les trois boutons restaient actifs et agissaient sur ce premier
    profil sans que rien ne soit visiblement sélectionné). `_reload_list()`
    force `clearSelection()` + `setCurrentRow(-1)` après chaque
    remplissage ; `list_widget` est une `_DeselectableListWidget`
    (`QListWidget` dont `mousePressEvent()` vide la sélection quand le clic
    ne tombe sur aucun item) pour permettre explicitement à l'utilisateur de
    revenir à "aucune sélection" après en avoir choisi une.
    Quatre garde-fous avant qu'Ajouter/Modifier/Supprimer/Utiliser n'écrive
    quoi que ce soit : (1) `config.find_profile_by_name()`/`find_profile_by_api_key()`
    refusent un nom ou une clé déjà pris par un autre profil (message nommant
    le profil déjà concerné) ; (2) `instance_lock.acquire_profile_lock()`
    refuse d'agir sur un profil actuellement verrouillé par une autre
    instance (sauf s'il s'agit du profil actif de cette instance-ci) - et le
    verrou ainsi pris est conservé pendant toute la durée du sous-dialogue
    d'édition ou de la confirmation de suppression, puis relâché dans un
    `finally` (audit du 2026-07-22 : le relâcher aussitôt après le test
    laissait une autre instance s'attribuer ce profil pendant que le
    dialogue restait ouvert, la validation écrasant ou supprimant alors la
    clé d'un profil devenu actif ailleurs) ; (3) le
    paramètre `generation_in_progress` (calculé dans `_on_edit_api_key()` via
    `self.worker is not None and self.worker.isRunning()`, transmis au
    constructeur) refuse de modifier/supprimer le profil actif de cette
    instance tant qu'une génération tourne avec lui ; (4) le même
    `generation_in_progress` refuse aussi de changer de profil actif (bouton
    "Utiliser") tant qu'une génération tourne (audit du 2026-07-22 : le
    `switch_context()` immédiat aurait crédité les requêtes restantes de la
    génération en cours au compteur du nouveau compte, et le verrou de
    l'ancien profil aurait été libéré alors que sa clé restait activement
    utilisée par le worker). Si la clé du profil choisi via "Utiliser" n'est
    pas lisible (Gestionnaire d'identification Windows indisponible),
    `active_profile` est quand même mis à jour vers ce profil (le choix de
    l'utilisateur est respecté) mais `quota_tracker.switch_context()` n'est
    pas appelé : le suivi de quota affiché reste sur son état actuel plutôt
    que d'être signalé comme basculé sans que le compteur affiché ne
    corresponde réellement au nouveau profil actif. Ajouter/Modifier/Supprimer écrivent la liste
    des profils via `config.add_profile()`/`rename_profile()`/
    `remove_profile()` (relecture et réécriture sous le verrou
    inter-processus de settings.json, voir `app/config.py` ci-dessus),
    jamais via un enchaînement `list_profiles()` + `save_profiles()` dans le
    dialogue. `QuotaLimitsDialog`, `PromptsDialog` (deux
    gros boutons, « Un livre » en bleu et « Une série » en rouge, jamais
    affichés ensemble, voir `_PROMPT_FAMILIES` ; un
    onglet par clé de `default_prompt_templates()`, un bouton de
    réinitialisation par onglet, n'affecte que cet onglet et efface
    immédiatement la personnalisation correspondante sur disque via
    `prompts_store.reset_custom_prompt()`, voir plus haut - la police
    Courier New de chaque zone de saisie est fixée via
    `document().setDefaultFont()` + repaint forcé du viewport, pas seulement
    `setFont()`/`setFontFamily()` : sur certaines machines, l'affichage ne se
    synchronisait pas avec l'état logique du widget sans ce repaint explicite,
    bug constaté le 2026-07-20), `ExtraTextDialog`
    (non modale, pour le contenu superflu de Gemini), `LicenseDialog`,
    `ChangelogDialog` (affiche `CHANGELOG.md` via `setMarkdown()` pour un
    rendu mis en forme plutôt que les balises brutes, même mécanisme de
    résolution de chemin que `LicenseDialog` via `config.get_resource_dir()`,
    bundlé à la compilation via `distillat.spec` ; police jugée trop petite,
    corrigée le 2026-08-06 via `_scale_markdown_font_size()` - `setMarkdown()`
    fixe une taille de police explicite en points sur chaque fragment de
    texte généré (titres, code inline, corps), ce qui rend `setStyleSheet()`
    sur le widget et `document().setDefaultFont()` tous deux sans aucun effet
    visible sur ce texte, contrairement à un `QTextEdit` rempli normalement
    via `setPlainText()`. Seule solution qui fonctionne réellement :
    parcourir chaque fragment du document après `setMarkdown()` et multiplier
    explicitement sa taille de police existante par un facteur, pour
    l'agrandir tout en conservant la hiérarchie visuelle voulue par Markdown
    - titres toujours proportionnellement plus grands que le corps ;
    `_space_changelog_versions()` agrandit ensuite l'espace au-dessus de
    chaque titre de version), `QuotaHelpDialog` (texte statique fixe,
    sans jargon technique, expliquant le fonctionnement des quotas/requêtes
    Gemini au public non technique : ouverte via le bouton `?` placé à gauche
    de `status_label`, ajouté le 2026-07-21), `MosaicViewAdDialog` (ajouté le
    2026-08-01 : présente MosaicView, une autre application de bureau de
    l'utilisateur, à la demande explicite de celui-ci - deux logos
    `config.get_mosaicview_logo_path()`/`get_mosaicview_exe_icon_path()`
    redimensionnés à 96x96, un titre, une description reprenant le contenu
    réel de la landing page du projet (jamais inventée), puis pour chacun des
    deux liens une légende traduite - "Page de présentation"/"Téléchargement"
    - suivie de l'URL elle-même affichée en clair comme texte du bouton
    cliquable, plutôt qu'un libellé générique masquant l'URL réelle, à la
    demande explicite de l'utilisateur ; largeur fixe à 420px
    (`setFixedWidth`) mais hauteur calculée dynamiquement via
    `layout.heightForWidth(420)` puis `self.resize(420, hauteur)`, plutôt que
    `self.adjustSize()` : `adjustSize()` s'appuie sur le `sizeHint()` du
    layout, qui pour un `QLabel` avec `setWordWrap(True)` ignore la largeur
    imposée par le parent et retourne la taille "sur une seule ligne, non
    repliée" - la hauteur de fenêtre calculée était alors bien trop petite et
    tronquait le texte de description, silencieusement (aucune barre de
    défilement, le contenu débordait juste hors de la fenêtre). `heightForWidth()`
    donne au contraire la hauteur réelle une fois le texte replié à la
    largeur fixée, et reste calculé dynamiquement à chaque ouverture : la
    hauteur s'adapte donc correctement à la longueur du texte traduit, quelle
    que soit la langue active - bug corrigé le 2026-08-06). Tous ces dialogues utilisent un
    `QPushButton`/`QDialogButtonBox.addButton(tr(...), <Role>)` construit à la
    main pour chacun de leurs boutons (Fermer/OK/Annuler/Sauvegarder/Réinitialiser),
    traduit via `tr()`, plutôt que les rôles standard `QDialogButtonBox.Ok`/
    `.Cancel`/`.Close`/etc. : ces boutons standards Qt restent affichés en
    anglais même en français faute de `QTranslator` Qt installé pour cette
    locale (bug constaté le 2026-07-21 sur Fermer/OK, puis à nouveau le
    2026-07-22 sur `PromptsDialog.Cancel`, l'ancien `ApiKeyDialog.Ok/.Cancel` et
    `QuotaLimitsDialog.Ok/.Cancel` : voir règle 3 de `CLAUDE.md`, interdiction
    permanente des rôles standard `QDialogButtonBox` non traduits). Dans
    `PromptsDialog`, le bouton "Sauvegarder" (`AcceptRole`) reste désactivé
    tant qu'aucun onglet n'a un texte différent de son état initial (chargé à
    l'ouverture, personnalisé ou par défaut) ; chaque bouton "Réinitialiser ce
    prompt" reste désactivé tant que le texte affiché de son onglet égale
    déjà le prompt par défaut actuel - suivi via `textChanged` sur chaque
    `QTextEdit` (`_on_text_changed()`), et `_save_button`/les `QTextEdit` sont
    construits avant la boucle sur les onglets pour que
    `_on_text_changed()` (appelé dès la construction de chaque onglet) puisse
    déjà s'appuyer dessus. `status_label`
    affiche désormais un texte de repos (`main_window.idle_status`) plutôt que
    de rester vide en l'absence de traitement en cours (auparavant vide, ce
    qui isolait visuellement ce bouton `?` sans texte à côté). Le footer de
    `MainWindow` propose aussi, à droite du copyright, les liens « Code
    source » (`update_checker.repo_page_url()`), « Téléchargement »
    (`update_checker.releases_page_url()`, déjà utilisé par le bandeau de mise
    à jour), « Changelog », « Page web » (`update_checker.project_site_url()`,
    vers la landing page du projet, ajouté le 2026-07-22), « Contact » (ajouté
    le 2026-08-06, `_on_open_mail()`, ouvre le client mail par défaut vers
    l'adresse de contact du projet avec l'objet "Distillat" prérempli, via un
    lien `mailto:` ; adresse construite dynamiquement par concaténation
    depuis le 2026-08-07 plutôt qu'écrite en chaîne littérale, pour limiter
    sa collecte par des robots de scraping qui aspirent des adresses email en
    clair dans le code source public du dépôt - sans effet contre une lecture
    humaine du code, qui reste open source) et, ajouté le 2026-08-01, « Publicité éhontée »
    (`_on_show_mosaicview_ad()`, ouvre `MosaicViewAdDialog` décrit plus haut) -
    tous ouverts directement via `webbrowser.open()` sauf le dernier, via une
    fenêtre modale. Comme tout texte affiché, chaque bouton de ce footer doit
    être réappliqué dans `_retranslate_ui()` au changement de langue à chaud :
    un bouton ajouté au footer sans y être ajouté reste figé dans la langue de
    sa création (bug constaté une première fois le 2026-07-22 sur
    `project_site_link_button`, puis à nouveau le 2026-08-01 sur
    `mosaicview_ad_button` lors de son ajout - même oubli reproduit deux fois
    de suite sur un nouveau bouton de ce même footer, à surveiller
    particulièrement pour tout futur ajout ; le bouton « Contact » y a bien été
    ajouté dès sa création le 2026-08-06).
    `PendingResumesDialog` (appelé par `_offer_pending_resumes()`, invoqué
    depuis `main.py` juste après `window.show()` - et non depuis
    `MainWindow.__init__()` - pour que la fenêtre principale soit déjà visible
    avant l'apparition de ce dialogue modal, bug corrigé le 2026-07-21) liste
    dans un `QListWidget` tous les livres ayant un état de reprise en attente
    (`generation_resume.load_all_resume_states()`) ; une entrée dont le
    fichier livre n'existe plus (déplacé/supprimé) est affichée en rouge avec
    un suffixe traduit et son bouton "Reprendre la sélection" reste désactivé
    (seul "Supprimer" reste possible pour elle), sauf pour un brouillon, qui
    contient déjà la fiche terminée (ligne en vert, bouton "Récupérer la
    fiche", et introduction propre aux brouillons si la liste n'a rien d'autre). Un `QTimer` d'une seconde
    (`_refresh_locked_states()`, ajouté le 2026-07-22) surveille en direct
    les verrous de livre (`instance_lock.is_book_locked_elsewhere()`, lecture
    seule) : une reprise démarrée entre-temps dans une autre instance est
    affichée en gris avec un suffixe "(en cours dans une autre fenêtre)" et
    ses boutons "Reprendre la sélection" ET "Supprimer" sont désactivés,
    l'inverse (verrou libéré, instance qui a planté) la rendant à nouveau
    sélectionnable sans rouvrir le dialogue ; `_on_resume_clicked()`/
    `_on_delete_clicked()` revérifient de plus le verrou de façon synchrone
    au clic (le timer peut ne pas avoir encore relevé un verrou tout juste
    posé). Ce marquage n'est qu'une aide visuelle : la vraie protection est
    le verrou (voir `app/instance_lock.py`), pris soit par
    `SummarizeWorker.run()` (livre redéposé à la main puis "Résumer" direct,
    sans passer par ce dialogue), soit dès la sélection elle-même via
    `MainWindow._lock_selected_resume_state()` (depuis le 2026-08-01, voir le
    paragraphe dédié plus haut sur le verrou par livre) - il n'existe donc
    plus, contrairement à avant cette date, de fenêtre de temps non protégée
    entre la sélection ici et le clic sur "Résumer". Le focus par défaut est
    explicitement placé sur "Fermer" (`setFocus()` + `setAutoDefault(False)`
    sur les trois boutons) plutôt que de laisser Qt le donner par défaut au
    premier bouton focusable de la ligne, qui est "Supprimer" : un appui
    malencontreux sur la barre espace supprimerait sinon un état de reprise
    (bug corrigé le 2026-07-21). Le livre choisi est seulement chargé via
    `_on_file_selected()` ; la génération n'est pas relancée automatiquement
    (bug corrigé le 2026-07-21 : appeler aussi `_on_summarize_clicked()` ici
    provoquait un doublon, cf. ci-dessous). L'utilisateur reclique donc
    lui-même sur "Résumer", qui reprend alors silencieusement la génération
    interrompue si `_find_resume_state_for()` trouve un état correspondant
    (voir `app/generation_resume.py`). Une boîte de dialogue "Reprendre la
    génération interrompue ?" (Reprendre/Repartir de zéro) existait ici pour
    demander confirmation avant de reprendre, mais fermer cette boîte avec la
    croix de la fenêtre relançait quand même la génération en mode reprise
    (comme si "Reprendre" avait été cliqué) au lieu de n'engager aucune
    génération : plutôt que corriger ce cas particulier, la boîte elle-même a
    été supprimée le 2026-07-21 ("Résumer" reprend désormais
    directement quand un état de reprise existe, sauf si le prompt a été
    modifié depuis, voir `app/generation_resume.py` ; sinon, pour repartir de
    zéro, supprimer l'état de reprise via le bouton "Supprimer" de
    `PendingResumesDialog` avant de relancer "Résumer").
    Jusqu'au 2026-07-31, `PendingResumesDialog` n'était accessible qu'une
    fois, au démarrage (`_offer_pending_resumes()` appelée depuis
    `main.py`) : refuser d'y donner suite ("Fermer") ne laissait alors plus
    aucun moyen d'y revenir avant de relancer l'application. Depuis le
    2026-08-01, `pending_resumes_button` (placé dans `action_row`, à côté de
    "Résumer", `stretch=0` avec `QSizePolicy.Maximum` pour ne pas s'étirer
    contrairement à "Résumer" en `stretch=1`) rouvre `_offer_pending_resumes()`
    à tout moment de la session. Actif seulement s'il existe au moins un état
    de reprise non verrouillé ailleurs (`_refresh_pending_resumes_button()`) :
    si tous les livres en attente sont actuellement verrouillés dans une
    autre instance, le dialogue n'offrirait aucune action possible (ni
    reprendre, ni supprimer), donc autant griser le bouton plutôt que
    l'ouvrir pour rien. Toujours grisé aussi pendant une génération dans cette
    fenêtre (`drop_zone.busy`, 2026-12-15) : l'état du livre en cours,
    sauvegardé après chaque lot, y serait sinon proposé à la reprise ou à la
    suppression. Ce rafraîchissement est déclenché sans délai à
    chaque changement local (sélection/retrait d'un livre dans cette même
    fenêtre) et par le message `"resumes_changed"` reçu d'une autre instance
    (voir le paragraphe dédié au canal `QLocalServer`/`QLocalSocket` plus
    haut) ; le `QTimer` de secours à 15 s ne couvre plus que le cas d'une
    instance injoignable au moment de cette diffusion.
  - **Raccourcis clavier (2027-01-02)** : Ctrl+S clique sur
    `save_report_button` (donc sans effet s'il est grisé), Ctrl+O appelle
    `DropZone.browse()` (livre ou fiche, refusé pendant une génération), Ctrl+F
    ouvre `FindBar`, qui cherche dans les champs de l'onglet affiché
    (`_searchable_fields()`, aucun pour Couverture). Le surlignage utilise
    `setExtraSelections()`, qui ne modifie ni le texte ni `_report_dirty`.
    `FindBar` garde des références aux champs des personnages : toujours
    appeler `close_search()` avant de les recréer.
  - **Édition et round-trip du texte** (point sensible, voir bug corrigé le
    2026-07-19) : le texte stocké utilise une ligne = un paragraphe ou un
    titre `#`/`##`/`###`. Pour l'affichage, `_set_display_text()` insère un
    bloc Qt par ligne non vide, en ne stylant que les titres (plus de `#`
    visibles, même rendu qu'avec `setMarkdown()`). **Ne pas revenir à
    `setMarkdown()`** (utilisé jusqu'au 2026-12-15) : il interprétait aussi le
    reste du texte (tiret de dialogue, "1984. " en début de ligne,
    astérisques, balises HTML...), caractères alors perdus à la sauvegarde ou
    à l'export suivant même sans aucune édition, et une ligne `***` décalait
    tous les titres suivants. De même, la mention "aucun résumé détaillé" est
    un placeholder du champ (`_update_detailed_summary_placeholder()`), jamais
    son contenu, qui serait enregistré dans la fiche. Conséquence assumée : un `**gras**` produit par
    Gemini malgré la consigne des prompts s'affiche tel quel. Pour resynchroniser une
    édition utilisateur vers `last_result`
    (`_sync_edits_to_last_result()`, appelée avant toute sauvegarde/export) :
    **ne jamais utiliser `toMarkdown()`** (Qt y recoupe artificiellement les
    lignes trop longues autour de 80 colonnes, un wrap purement visuel sans
    rapport avec la vraie structure - a causé un bug de titre coupé en deux
    avec lettrine parasite). Utiliser `toPlainText()` (un vrai retour à la
    ligne par paragraphe/titre réel, jamais de wrap artificiel) et
    `_from_display_plain_text()`, qui réassocie chaque bloc affiché au
    préfixe `#`/`##`/`###` du bloc correspondant dans le texte source
    d'origine (par position), pour ne reporter que les vraies éditions ; un
    bloc non modifié reprend sa ligne source telle quelle (`toPlainText()`
    remplace les espaces insécables par des espaces simples).
    Limite connue et acceptée (évaluée le 2026-07-19, correction jugée trop
    risquée pour le bénéfice) : ajouter/supprimer un paragraphe entier décale
    ce mappage positionnel et peut faire hériter un paragraphe du préfixe
    d'un titre voisin, ou l'inverse.
  - `CoverLabel` (`cover_label`, 2027-01-02) : 220 x 320 au plus, se réduit sans
    déformer l'image quand la hauteur manque. La fenêtre a un minimum explicite
    (400 x 300), donc Qt la laisse plus petite que son contenu : avec une taille
    fixe, la couverture débordait sur le titre dès l'apparition de `steps_bar`.
  - `cover_label` (onglet Couverture) a un menu contextuel (clic droit,
    `_on_cover_context_menu()`) proposant "Définir la couverture..."
    (`_on_set_cover_manually()`), qu'une couverture ait déjà été trouvée
    automatiquement ou non : ouvre un sélecteur de fichier (dossier initial
    mémorisé séparément, voir `config.load_last_cover_dir()` ci-dessus), passe
    l'image choisie par `cover_image.shrink_cover_image()` (même traitement
    que les couvertures extraites automatiquement) et remplace
    `last_result.cover_image`, marque `_report_dirty = True`. Ajouté le
    2026-07-22 pour les livres dont l'extraction automatique échoue
    (couverture non taguée proprement dans le fichier source, voir
    `epub_parser.py` ci-dessus) sans devoir régénérer toute la fiche.
  - `_display_book_in_progress()` (connectée à `SummarizeWorker.book_loaded`,
    ajoutée le 2027-01-02) : affiche pendant la génération la couverture, le
    titre et l'auteur du livre sur l'onglet Couverture, avec la mention
    `main_window.cover_in_progress` en rouge et en diagonale, dessinée par
    `cover_wheel.draw_diagonal_stamp()` sur l'image affichée seulement (jamais sur
    `cover_image`, donc jamais dans la fiche ni le PDF). Sans couverture, la
    mention barre le cadre vide. `last_result` reste `None` : titre et auteur
    sont en lecture seule, une modification serait perdue à l'affichage de la
    fiche terminée. `_display_book_report()` remplace cet affichage en cas de
    succès et rend les champs à nouveau modifiables. En cas d'échec sans reprise
    possible (erreur 503 par exemple), `_refresh_unfinished_book()` (appelée par
    `_on_failed()`) garde le livre affiché, en lecture seule, avec la mention
    `main_window.cover_failed` (« ÉCHEC ») à la place de « EN COURS »,
    grâce à `_generation_book`, que `_clear_result_tabs()` remet à `None`. Le bouton
    "Retirer" est désactivé pendant la génération : il viderait cet affichage
    sans arrêter la génération.
  - `GenerationStepsBar` (`steps_bar`, sous `status_label`, ajoutée le
    2027-01-02) : un segment par requête de génération, alimentée par
    `SummarizeWorker.progress` (requêtes terminées, total, message). Livre
    découpé : N lots de chapitres, puis le segment séparé de la requête finale
    (toujours unique). Un total de 0 signifie « pas encore connu » (lecture du
    fichier, comptage des tokens) et laisse la barre inchangée : ne pas émettre
    1 à la place, ce qui effacerait les lots déjà faits affichés dès le clic
    lors d'une reprise. Masquée hors génération, sauf après un échec : elle
    reste alors affichée, segment en cours en rouge, jusqu'à la prochaine action
    (livre, fiche, nouvelle génération). Échec `"book_locked"` : masquée, aucune
    requête n'ayant été tentée.
  - `_clear_result_tabs()` vide les onglets et revient toujours sur l'onglet
    Couverture (choix ou retrait d'un livre, lancement ou échec d'une
    génération, fermeture d'une fiche...), pour ne jamais rester sur un onglet
    vide. Ouvrir une fiche, de n'importe quelle façon, affiche aussi l'onglet
    Couverture (`_load_report_from_path()`). Les autres
    onglets sont grisés (`_set_report_tabs_enabled()`) au démarrage et à chaque
    vidage, puis tous réactivés par `_display_book_report()`, même si une
    section de la fiche est vide : elle doit rester modifiable.
  - `_display_pending_resume()` (ajoutée le 2027-01-02) : même affichage, avec
    `main_window.cover_to_resume` en orange, pour un livre sélectionné en
    attente de reprise et non traité par une autre instance. Appelée à la
    sélection du livre, après un échec, à la fermeture d'une fiche, au
    changement de langue (qui vide le cadre de couverture) et après une
    suppression dans `PendingResumesDialog`. Au clic sur "Résumer",
    `_display_book_in_progress()` reçoit directement le `ResumeState`, sans
    attendre la relecture du livre.
  - Récapitulatifs de série : `_set_series_mode()` passe des onglets d'une fiche
    à ceux d'une série (un de plus, et la roue à la place de la couverture).
    `last_result` est alors un `SeriesRecap`. `selected_series` (un
    `ResumeState`) est à une série ce que `selected_book_path` est à un livre.
    `_on_launch_series()` démarre dans cette fenêtre, ou dans une autre si elle
    génère déjà (fenêtre vide, sinon nouvelle ; messages si les 4 fenêtres ou
    tous les profils sont pris). Sauvegarde : un récapitulatif qui en remplace un
    autre a son propre avertissement (`_confirm_replace_recap()`), à la place de
    celui de Windows. Si le nom par défaut est déjà pris, « (2) », « (3) »... est
    proposé pour garder les deux, sauf pour une mise à jour (`previous_path`).
  - `_report_dirty` + `_confirm_discard_unsaved_report()` : protège contre la
    perte d'une fiche modifiée non sauvegardée (nouveau fichier, fermeture de
    fiche, fermeture de l'application). `_confirm_abort_running_generation()`
    protège séparément contre la fermeture de l'application pendant qu'un
    `SummarizeWorker` tourne encore (sinon : QThread détruit actif).
    Une fiche jamais sauvegardée (`_last_report_source_path` à `None`) a ses
    propres textes (`never_saved_*`) : c'est toute la fiche qui serait perdue,
    et non de simples modifications.
    `_on_summarize_clicked()` doit remettre `last_result`/`_report_dirty` à
    `None`/`False` AVANT `_clear_result_tabs()` (dont le `clear()` des
    QTextEdit émet `textChanged`), sous peine de marquer à tort la fiche
    précédente comme modifiée.

## Outils de développement (`Tools/`)

Dossier non versionné (`.gitignore`), pour des scripts jetables/utilitaires
réutilisables d'une session à l'autre, sans rapport avec le build ou la
distribution de l'application (voir `build.py`/`distillat.spec` pour ça).

- **`Tools/estimate_tokens.py`** : estime, pour un livre donné (EPUB/PDF), le
  nombre de tokens et le découpage en lots qu'obtiendrait
  `generate_book_report()`, sans lancer de génération complète (donc sans
  consommer le quota RPD réel). Réutilise `worker.parse_book()` et
  `gemini_client.count_tokens()`/`_split_chapters_into_batches()` - à tenir
  synchronisé si la logique de découpage change. Fait un vrai appel réseau
  `count_tokens()` (gratuit, hors quota, voir plus haut) avec la clé API déjà
  enregistrée dans l'application. Usage :
  `python Tools/estimate_tokens.py "chemin/vers/livre.epub"`.

## Tests automatisés (`tests/`)

Ajoutés le 2026-12-15, lancés par `pytest` (`requirements-dev.txt`, comme
MosaicView) et écrits en classes `unittest.TestCase`. Non inclus dans
l'exécutable. À lancer avec
**`run_tests.py`**, à la racine (bouton Run de VSCode, ou
`python run_tests.py`, suivi au besoin d'un seul module, ex.
`tests/test_dialogs.py`) : il se relance avec le Python de `.venv` s'il a été
démarré avec un autre. Le résumé de ce que vérifient les tests, en commentaire
à la fin de ce fichier, est à compléter avec tout nouveau test.

- **`tests/support.py`** : isolation, à importer **en premier** dans chaque
  fichier de test, avant tout module de `app/`. Redirige `%APPDATA%` et le
  dossier utilisateur vers un dossier temporaire, remplace le keyring par un
  dictionnaire, bloque les connexions réseau, l'écriture dans le Registre et
  l'ouverture du navigateur, et remplace `send2trash()` par une suppression
  simple (sinon les fichiers de test iraient dans la vraie Corbeille) ;
  s'arrête si le dossier de réglages n'est pas le dossier temporaire (voir la
  règle 11 de `CLAUDE.md`). Fournit `DistillatTestCase` (réglages vidés avant
  chaque test, `patch()`, `generate()` pour une génération complète,
  `record_messages()` et `answer_question()` pour les `QMessageBox`,
  `open_main_window()`) et `FakeGemini`.
- **`test_generation.py`** (lots, reprise, réponses de Gemini, prompts),
  **`test_reports.py`** (enregistrement, conservation du texte),
  **`test_settings.py`** (`settings.json`), **`test_books.py`** (PDF, EPUB),
  **`test_pdf_export.py`**, **`test_interface.py`** (fenêtre principale,
  parité des traductions), **`test_dialogs.py`** (fenêtres secondaires,
  questions posées à l'utilisateur, boutons tous traduits),
  **`test_updates.py`** (nouvelle version, GitHub simulé).
- **`test_gemini_replies.py`** (réparation du JSON),
  **`test_gemini_errors.py`** (erreurs de l'API, lots conservés),
  **`test_quota.py`** (horloge simulée), **`test_epub.py`** (EPUB fabriqués
  par le test), **`test_first_start.py`** (langue initiale, fichiers
  d'anciennes versions), **`test_drag_and_drop.py`** (`DropZone`),
  **`test_library.py`** (bibliothèque et sa fenêtre),
  **`test_series.py`** (récapitulatif de série),
  **`test_project_rules.py`** (règles de `CLAUDE.md` : version, tirets,
  changelog, boutons Qt).
- `@unittest.expectedFailure` (affiché `XFAIL`) signale un défaut connu de
  l'application, pas encore corrigé : retirer la marque en le corrigeant.
- **`test_thumbnails.py`** : appelle la vraie DLL livrée
  (`shell_thumbnail/bin/`) via ses interfaces COM, sans l'enregistrer, puis
  teste son installation avec un Registre simulé.
- **`test_instances.py`** : lance de vrais processus Distillat (fenêtres
  invisibles, dossier temporaire partagé via `DISTILLAT_TESTS_DIR`), pilotés
  par `instance_process.py` qui évalue des expressions reçues sur son entrée
  standard. C'est la partie la plus longue (environ 1 minute).

Non couverts : le vrai Gemini, l'exécutable compilé, l'affichage des
miniatures par l'Explorateur lui-même, le lancement réel d'une nouvelle
instance par le bouton dédié.

## Page web du projet (`index.html`)

Landing page du projet, hébergée via GitHub Pages à
https://bruno-aublet.github.io/Distillat/ (lien "Page web" du footer de
l'application, voir `update_checker.project_site_url()` ci-dessus). Fichier
généré par l'outil de publication d'artefact ("Claude Design"), jamais écrit
ni édité à la main directement : toute modification de contenu (textes,
mise en page, images) doit repasser par une nouvelle génération/publication
de cet outil, puis un remplacement complet du fichier dans le projet.

Depuis le 2026-08-08, `index.html` est au format "dc-runtime" (composant
`<x-dc>` avec template déclaratif `sc-if`/`sc-for`/`{{ ... }}` et logique
`Component extends DCLogic` dans un `<script type="text/x-dc" data-dc-script>`,
runtime JS générique embarqué en toute fin de fichier) plutôt que l'ancien
bundler auto-extractible basé sur `<script type="__bundler/template">`
utilisé jusqu'ici (piège aujourd'hui obsolète, qui ne s'applique donc plus).
Le vrai `<head>` du document est le bloc `<helmet>...</helmet>` juste après
`<x-dc>` (favicon, meta, polices, styles responsive) : le `<head>` HTML
visible tout en haut du fichier n'existe que pour le rendu du thumbnail de
chargement (`#__bundler_thumbnail`) avant l'hydratation JS. Les deux
copies d'écran de la section héro (`assets/distillat-app-fr.png`,
`assets/distillat-app-en.png`, sélectionnées selon `isFr`/`isEn` dans
`renderVals()`) sont des fichiers du dépôt (dossier `assets/`), chargées via
leur URL GitHub raw plutôt qu'encodées en base64 dans la page comme
auparavant, ce qui allège nettement le fichier.
