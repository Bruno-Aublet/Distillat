"""Thread de traitement (extraction EPUB/PDF + appel Gemini) pour ne pas bloquer l'UI."""
from pathlib import Path

from PyQt5.QtCore import QThread, pyqtSignal

from app import config, epub_parser, gemini_client, generation_resume, i18n, instance_lock, pdf_parser
from app.book_report import BookReport
from app.epub_parser import BookContent, Chapter
from app.gemini_client import MODEL_NAME, GeminiError, PartialGenerationError
from app.generation_resume import ResumeState
from app.i18n import tr
from app.quota_tracker import QuotaSnapshot, QuotaTracker


def parse_book(file_path: str, language: str | None = None) -> BookContent:
    suffix = Path(file_path).suffix.lower()
    if suffix == ".pdf":
        return pdf_parser.parse_pdf(file_path, language)
    return epub_parser.parse_epub(file_path, language)


class SummarizeWorker(QThread):
    # Requêtes terminées, nombre total (0 tant qu'il n'est pas connu), message.
    progress = pyqtSignal(int, int, str)
    quota_updated = pyqtSignal(object)  # QuotaSnapshot
    # Livre lu et verrouillé, juste avant les appels à Gemini (première
    # génération comme reprise) : permet d'afficher sa couverture, son titre et
    # son auteur pendant la génération.
    book_loaded = pyqtSignal(object)  # BookContent
    finished_ok = pyqtSignal(object)  # BookReport
    # error_kind ("daily_quota"/"rate_quota"/None) : indépendant de la langue
    # du message, pour que main_window puisse adapter son comportement (ex :
    # proposer une reprise) sans jamais chercher un mot-clé dans le message
    # traduit, ce qui casserait selon la langue de l'UI.
    failed = pyqtSignal(str, object)

    def __init__(
        self,
        book_path: str,
        api_key: str,
        quota_tracker: QuotaTracker,
        profile_id: str | None = None,
        resume_state: ResumeState | None = None,
        model: str = MODEL_NAME,
        parent=None,
    ):
        super().__init__(parent)
        self.book_path = book_path
        self.api_key = api_key
        self.quota_tracker = quota_tracker
        self.profile_id = profile_id
        self.resume_state = resume_state
        self.model = model
        # Hash du livre dont ce worker détient actuellement le verrou de
        # génération (voir instance_lock.acquire_book_lock), None sinon. Lu
        # par main_window après un terminate() (fermeture de la fenêtre en
        # cours de génération), qui court-circuite le finally de run() : le
        # verrou encore détenu est alors libéré depuis le thread UI.
        self.locked_book_hash: str | None = None
        # Hash du livre dont la fiche terminée a été enregistrée en brouillon.
        # Son verrou reste pris : MainWindow le libère avec le brouillon.
        self.draft_book_hash: str | None = None

    def run(self) -> None:
        settings_dir = config.get_settings_dir()
        try:
            self.progress.emit(0, 0, tr("worker_progress.reading_file"))
            # Une reprise garde la langue dans laquelle elle a commencé. Le
            # livre doit aussi être relu dans cette langue : les titres de repli
            # ("Chapitre 1", "Pages 1-20") font partie du texte, donc du hash
            # qui permet de retrouver l'état de reprise.
            # Sans requête déjà faite, elle suit l'interface.
            language = i18n.current_language()
            if self.resume_state is not None and self.resume_state.batches_done:
                language = self.resume_state.language or language
            content = parse_book(self.book_path, language)

            gemini_client.configure(self.api_key)

            def on_progress(done: int, total: int, message: str) -> None:
                self.progress.emit(done, total, message)

            def on_quota_update(snapshot: QuotaSnapshot) -> None:
                self.quota_updated.emit(snapshot)

            book_hash = generation_resume.compute_book_hash(content.full_text)
            stale_state = self.resume_state is not None and self.resume_state.book_hash != book_hash
            if stale_state and language != i18n.current_language():
                # Cet état ne servira pas (voir plus bas) : sa langue non plus.
                language = i18n.current_language()
                content = parse_book(self.book_path, language)
                book_hash = generation_resume.compute_book_hash(content.full_text)

            # Une autre instance de Distillat génère peut-être déjà ce même
            # livre (première génération ou reprise du même état interrompu) :
            # refuser avant tout appel à Gemini, sinon chaque instance
            # consommerait du quota pour produire la même fiche et, en cas de
            # nouvel échec partiel, écraserait tour à tour le même fichier de
            # reprise avec sa propre progression.
            if not instance_lock.acquire_book_lock(book_hash):
                self.failed.emit(tr("worker_errors.book_locked_elsewhere"), "book_locked")
                return
            self.locked_book_hash = book_hash
            self.book_loaded.emit(content)

            resume_summaries = None
            resume_batches_done = 0
            resume_token_count = 0
            # Le modèle d'une reprise en cours prime sur le modèle
            # actuellement actif du profil (self.model) : une génération déjà
            # entamée avec un modèle continue avec ce même modèle jusqu'à son
            # terme, pour ne jamais mélanger dans une même fiche des résumés
            # de chapitres produits par deux modèles différents (2026-07-22).
            effective_model = self.model
            if stale_state and not self.resume_state.batches_done:
                # Livre ou langue changés avant la première réponse : rien à garder.
                generation_resume.clear_draft(settings_dir, self.resume_state.book_hash)
            if stale_state or self.resume_state is None:
                # La fenêtre principale cherche l'état par chemin de fichier :
                # si le texte extrait a changé depuis (fichier modifié, ou
                # extraction améliorée par une nouvelle version), elle peut
                # trouver un état périmé alors qu'un état plus récent existe
                # pour le texte actuel. De même si le livre a été déplacé.
                self.resume_state = generation_resume.load_resume_state(settings_dir, book_hash)
            # Fiche terminée mais pas encore récupérée : rien à reprendre, et à
            # n'effacer que lorsqu'un premier lot l'aura remplacée.
            has_draft = self.resume_state is not None and bool(self.resume_state.report_json)
            if has_draft:
                self.resume_state = None
            if self.resume_state is not None and not self.resume_state.batches_done:
                # Rien n'est encore écrit : le comptage ne sert qu'avec le même
                # modèle, et le découpage qu'avec la même langue.
                if (self.resume_state.model, self.resume_state.language) != (self.model, language):
                    self.resume_state = None
            batches: list = []
            if self.resume_state is not None:
                batches = self.resume_state.batches
                resume_summaries = self.resume_state.chapter_summaries
                resume_batches_done = self.resume_state.batches_done
                resume_token_count = self.resume_state.token_count
                effective_model = self.resume_state.model
                language = self.resume_state.language or language

            def save_progress(
                chapter_summaries: list[tuple[str, str | None]], batches_done: int, batches_total: int, token_count: int
            ) -> None:
                if has_draft and not batches_done:
                    return
                generation_resume.save_resume_state(
                    settings_dir,
                    ResumeState(
                        book_path=self.book_path,
                        book_hash=book_hash,
                        chapter_summaries=chapter_summaries,
                        batches_done=batches_done,
                        batches_total=batches_total,
                        model=effective_model,
                        token_count=token_count,
                        book_title=content.book_title,
                        author=content.author,
                        cover_image=content.cover_image,
                        language=language,
                        batch_prompt=gemini_client.batch_prompt_signature(False, self.profile_id, language),
                        batches=batches,
                    ),
                )

            def save_split(token_count: int, new_batches: list[tuple[list[Chapter], int]]) -> None:
                nonlocal batches
                batches = [
                    [[[chapter.title, chapter.text] for chapter in chapters], tokens]
                    for chapters, tokens in new_batches
                ]
                if not resume_batches_done:
                    # Un lot unique est traité comme un livre non découpé.
                    save_progress([], 0, len(batches) if len(batches) > 1 else 0, token_count)

            # Dès le lancement, comme pour une série : même si rien n'aboutit,
            # le livre se retrouve dans « Reprises en attente ».
            if self.resume_state is None:
                save_progress([], 0, 0, 0)

            result: BookReport = gemini_client.generate_book_report(
                content,
                quota_tracker=self.quota_tracker,
                on_progress=on_progress,
                on_quota_update=on_quota_update,
                profile_id=self.profile_id,
                resume_chapter_summaries=resume_summaries,
                resume_batches_done=resume_batches_done,
                resume_token_count=resume_token_count,
                model=effective_model,
                on_batch_done=save_progress,
                language=language,
                resume_batches=[
                    ([Chapter(title, text) for title, text in chapters], tokens) for chapters, tokens in batches
                ],
                on_ready=save_split,
            )
            # Remplace l'état de reprise par un brouillon de la fiche, effacé
            # quand l'utilisateur la sauvegarde ou l'abandonne : un plantage
            # avant cela ne fait plus perdre les requêtes déjà consommées.
            generation_resume.save_resume_state(
                settings_dir,
                ResumeState(
                    book_path=self.book_path,
                    book_hash=book_hash,
                    chapter_summaries=[],
                    batches_done=1,
                    batches_total=1,
                    model=effective_model,
                    book_title=result.book_title,
                    author=result.author,
                    language=language,
                    report_json=result.to_json(),
                ),
            )
            self.draft_book_hash = book_hash
            self.locked_book_hash = None
            self.finished_ok.emit(result)
        except PartialGenerationError as exc:
            save_progress(exc.chapter_summaries, exc.batches_done, exc.batches_total, exc.token_count)
            self.failed.emit(str(exc), exc.error_kind)
        except GeminiError as exc:
            self.failed.emit(str(exc), exc.error_kind)
        except Exception as exc:  # noqa: BLE001 - on veut afficher toute erreur à l'utilisateur
            self.failed.emit(str(exc), None)
        finally:
            # Libéré après la sauvegarde éventuelle de l'état de reprise
            # ci-dessus : une autre instance qui reprend ce livre lit alors un
            # état déjà à jour. Jamais atteint après un terminate() (fermeture
            # de la fenêtre), cas couvert par main_window via locked_book_hash.
            if self.locked_book_hash is not None:
                instance_lock.release_book_lock(self.locked_book_hash)
                self.locked_book_hash = None
