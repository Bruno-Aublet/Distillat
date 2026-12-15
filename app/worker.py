"""Thread de traitement (extraction EPUB/PDF + appel Gemini) pour ne pas bloquer l'UI."""
from pathlib import Path

from PyQt5.QtCore import QThread, pyqtSignal

from app import config, epub_parser, gemini_client, generation_resume, instance_lock, pdf_parser
from app.book_report import BookReport
from app.epub_parser import BookContent
from app.gemini_client import MODEL_NAME, GeminiError, PartialGenerationError
from app.generation_resume import ResumeState
from app.i18n import tr
from app.quota_tracker import QuotaSnapshot, QuotaTracker


def parse_book(file_path: str) -> BookContent:
    suffix = Path(file_path).suffix.lower()
    if suffix == ".pdf":
        return pdf_parser.parse_pdf(file_path)
    return epub_parser.parse_epub(file_path)


class SummarizeWorker(QThread):
    progress = pyqtSignal(int, int, str)
    quota_updated = pyqtSignal(object)  # QuotaSnapshot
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

    def run(self) -> None:
        settings_dir = config.get_settings_dir()
        try:
            self.progress.emit(0, 1, tr("worker_progress.reading_file"))
            content = parse_book(self.book_path)

            gemini_client.configure(self.api_key)

            def on_progress(done: int, total: int, message: str) -> None:
                self.progress.emit(done, total, message)

            def on_quota_update(snapshot: QuotaSnapshot) -> None:
                self.quota_updated.emit(snapshot)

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

            resume_summaries = None
            resume_batches_done = 0
            resume_token_count = 0
            # Le modèle d'une reprise en cours prime sur le modèle
            # actuellement actif du profil (self.model) : une génération déjà
            # entamée avec un modèle continue avec ce même modèle jusqu'à son
            # terme, pour ne jamais mélanger dans une même fiche des résumés
            # de chapitres produits par deux modèles différents (2026-07-22).
            effective_model = self.model
            if self.resume_state is not None and self.resume_state.book_hash != book_hash:
                # La fenêtre principale cherche l'état par chemin de fichier :
                # si le texte extrait a changé depuis (fichier modifié, ou
                # extraction améliorée par une nouvelle version), elle peut
                # trouver un état périmé alors qu'un état plus récent existe
                # pour le texte actuel.
                self.resume_state = generation_resume.load_resume_state(settings_dir, book_hash)
            if self.resume_state is not None:
                resume_summaries = self.resume_state.chapter_summaries
                resume_batches_done = self.resume_state.batches_done
                resume_token_count = self.resume_state.token_count
                effective_model = self.resume_state.model

            def save_progress(
                chapter_summaries: list[tuple[str, str | None]], batches_done: int, batches_total: int, token_count: int
            ) -> None:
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
                    ),
                )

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
            )
            generation_resume.clear_resume_state(settings_dir, book_hash)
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
