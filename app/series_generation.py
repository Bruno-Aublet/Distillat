"""Génération d'un récapitulatif de série à partir des fiches de ses livres :
texte envoyé à Gemini, requêtes, reprise, et threads de travail."""
import os
from collections.abc import Callable

from PyQt5.QtCore import QThread, pyqtSignal

from app import config, gemini_client, generation_resume, i18n, instance_lock
from app.__version__ import VERSION
from app.book_report import BookReport
from app.gemini_client import GeminiError
from app.generation_resume import ResumeState
from app.i18n import tr, tr_in
from app.quota_tracker import QuotaTracker
from app.series_recap import SeriesJob, SeriesRecap, plan_batches, request_count

# Champ de la réponse de Gemini, et onglet où il s'affiche.
_FULL_FIELDS = {
    "essentials": "tab_essentials",
    "story": "tab_story",
    "characters": "tab_characters",
    "open_threads": "tab_open_threads",
    "analysis": "tab_analysis",
}
_FINAL_FIELDS = {key: tab for key, tab in _FULL_FIELDS.items() if key != "story"}


def report_text(report: BookReport, language: str) -> str:
    """Partie d'une fiche envoyée à Gemini, sans son numéro ni son titre. Le
    résumé court ne sert que si la fiche, ancienne, n'a pas de résumé détaillé."""
    return "\n".join(
        (
            tr_in(language, "series.sent_summary"),
            report.detailed_summary_text or report.summary_text,
            "",
            tr_in(language, "series.sent_characters"),
            _characters_text([vars(character) for character in report.characters]),
            "",
            tr_in(language, "series.sent_analysis"),
            report.analysis_text,
        )
    )


def _characters_text(characters: list[dict]) -> str:
    return "\n".join(f"- {character['name']} : {character['description']}" for character in characters)


def _reports_text(job: SeriesJob, batch: list[int], language: str) -> str:
    return "\n\n".join(
        tr_in(
            language, "series.sent_report", number=index + 1, title=job.books[index].title, author=job.books[index].author
        )
        + "\n"
        + job.books[index].text
        for index in batch
    )


def _part_text(job: SeriesJob, position: int, language: str, complete: bool) -> str:
    """Réponse reçue pour une lecture : tout pour l'assemblage, seulement les
    personnages et les intrigues pour les lectures suivantes."""
    part, batch = job.parts[position], job.batches[position]
    sections = [
        ("sent_characters", _characters_text(part["characters"])),
        ("sent_open_threads", part["open_threads"]),
    ]
    if complete:
        sections = [("sent_story", part["story"]), *sections, ("sent_analysis_notes", part["analysis_notes"])]
    lines = [tr_in(language, "series.sent_books", first=batch[0] + 1, last=batch[-1] + 1)]
    for key, text in sections:
        lines += [tr_in(language, f"series.{key}"), text, ""]
    return "\n".join(lines)


def _parts_text(job: SeriesJob, language: str, complete: bool) -> str:
    return "\n\n".join(_part_text(job, position, language, complete) for position in range(len(job.parts)))


def _parse_reply(raw_text: str, fields, label: str, finish_reason: str | None) -> tuple[dict, str, list[str]]:
    """Champs demandés, texte en trop, et noms des champs laissés vides."""
    data, leftover, _, _ = gemini_client._parse_json_object(raw_text, label, finish_reason)
    if not isinstance(data, dict):
        raise GeminiError(tr("gemini_errors.unexpected_response_shape"))
    reply = {
        key: gemini_client._parse_characters_list(data.get(key))
        if key == "characters"
        else gemini_client._normalize_dashes(str(data.get(key) or "").strip())
        for key in fields
    }
    missing = [key for key in fields if not reply[key]]
    if missing:
        gemini_client._log_unparsable_response(raw_text, label, ValueError(f"champ(s) vide(s) : {', '.join(missing)}"))
        if leftover.startswith(","):
            # Objet refermé trop tôt puis prolongé : le reste est bien là, mais
            # hors du JSON (voir gemini_client._leftover_has_richer_fields()).
            raise GeminiError(tr("gemini_errors.incomplete_first_json_object"))
    return reply, leftover, missing


def generate_series_recap(
    job: SeriesJob,
    quota_tracker: QuotaTracker,
    on_progress: Callable[[int, int, str], None],
    on_quota_update=None,
    on_part_done: Callable[[], None] = lambda: None,
    profile_id: str | None = None,
    model: str = gemini_client.MODEL_NAME,
    language: str | None = None,
) -> SeriesRecap:
    """Une requête si la série tient en une lecture ; sinon une par lecture,
    l'une après l'autre, puis une d'assemblage. Chaque réponse est ajoutée à
    job.parts, suivie d'un appel à on_part_done() : en cas d'échec, relancer
    avec le même `job` ne renvoie que ce qui manque."""
    language = language or i18n.current_language()
    total = request_count(len(job.batches))
    gemini_client._reset_api_call_totals()
    gemini_client._trim_api_requests_log()

    def log(event: str) -> None:
        gemini_client._log_api_call(
            f"generation {event} version={VERSION} serie={gemini_client._one_line(job.series_name)} modele={model} "
            f"livres={len(job.books)} requetes={total} deja_faites={len(job.parts)} "
            f"{gemini_client._api_call_totals_summary()} requetes_jour={quota_tracker.snapshot().requests_today}"
        )

    def ask(key: str, label: str, fields, tokens: int | None, **values) -> tuple[dict, str, list[str]]:
        template = gemini_client._get_prompt_template(key, True, profile_id, language)
        prompt = gemini_client._format_prompt_template(
            template, tr(f"prompts_dialog.tabs.{key}.title"), series_name=job.series_name, **values
        )
        raw_text, finish_reason = gemini_client._call_gemini(
            prompt,
            quota_tracker=quota_tracker,
            json_mode=True,
            on_quota_update=on_quota_update,
            estimated_input_tokens=gemini_client.count_tokens(prompt, label, model=model) if tokens is None else tokens,
            context_label=label,
            model=model,
        )
        return _parse_reply(raw_text, fields, label, finish_reason)

    log("DEBUT")
    try:
        leftovers = []
        if total == 1:
            on_progress(0, 1, tr("series.progress_single"))
            reply, leftover, missing = ask(
                "series_full", "series_full", _FULL_FIELDS, sum(book.tokens for book in job.books),
                reports_text=_reports_text(job, job.batches[0], language),
            )
            leftovers.append(leftover)
            story = reply["story"]
        else:
            for position in range(len(job.parts), len(job.batches)):
                batch = job.batches[position]
                on_progress(
                    position, total, tr("series.progress_reading", first=batch[0] + 1, last=batch[-1] + 1)
                    if len(batch) > 1 else tr("series.progress_reading_one", number=batch[0] + 1),
                )
                part, leftover, missing = ask(
                    "series_batch", f"series_batch_{position + 1}/{len(job.batches)}",
                    ("story", "characters", "open_threads", "analysis_notes"),
                    sum(job.books[index].tokens for index in batch),
                    part=position + 1,
                    part_count=len(job.batches),
                    previous_notes=_parts_text(job, language, complete=False),
                    reports_text=_reports_text(job, batch, language),
                )
                if "story" in missing:
                    # Ces livres manqueraient dans l'histoire, sans que rien ne
                    # puisse les y remettre : autant refaire cette lecture.
                    raise GeminiError(tr("series.error_no_story"))
                part["characters"] = [vars(character) for character in part["characters"]]
                leftovers.append(leftover)
                job.parts.append(part)
                on_part_done()
            on_progress(total - 1, total, tr("series.progress_final"))
            reply, leftover, missing = ask(
                "series_final", "series_final", _FINAL_FIELDS, None,
                part_count=len(job.parts),
                parts_text=_parts_text(job, language, complete=True),
            )
            leftovers.append(leftover)
            story = "\n".join(part["story"] for part in job.parts)
    except Exception:
        log("ECHEC")
        raise
    log("FIN")
    on_progress(total, total, tr("series.progress_done"))
    return SeriesRecap(
        series_name=job.series_name,
        books=list(job.books),
        essentials_text=reply["essentials"],
        story_text=story,
        characters=reply["characters"],
        open_threads_text=reply["open_threads"],
        analysis_text=reply["analysis"],
        ai_model=model,
        extra_generated_text="\n\n---\n\n".join(filter(None, leftovers)),
        missing_fields=[tr(f"series.{_FULL_FIELDS[key]}") for key in missing],
        group_id=job.group_id,
        folder=job.folder,
        previous_path=job.previous_path,
    )


def new_state(job: SeriesJob, model: str, language: str | None = None) -> ResumeState:
    """État de reprise d'un travail pas encore commencé."""
    language = language or i18n.current_language()
    return ResumeState(
        book_path="",
        book_hash=job.compute_hash(language),
        chapter_summaries=[],
        batches_done=len(job.parts),
        batches_total=len(job.batches),
        model=model,
        book_title=job.series_name,
        language=language,
        series=job.to_dict(),
    )


class SeriesWorker(QThread):
    """Même interface que worker.SummarizeWorker, pour la fenêtre principale."""

    progress = pyqtSignal(int, int, str)
    quota_updated = pyqtSignal(object)
    book_loaded = pyqtSignal(object)  # ResumeState
    finished_ok = pyqtSignal(object)  # SeriesRecap
    failed = pyqtSignal(str, object)

    def __init__(self, state: ResumeState, api_key: str, quota_tracker: QuotaTracker, profile_id: str | None, parent=None):
        super().__init__(parent)
        self.state = state
        self.api_key = api_key
        self.quota_tracker = quota_tracker
        self.profile_id = profile_id
        self.locked_book_hash: str | None = None
        self.draft_book_hash: str | None = None

    def run(self) -> None:
        settings_dir, state = config.get_settings_dir(), self.state
        try:
            gemini_client.configure(self.api_key)
            if not instance_lock.acquire_book_lock(state.book_hash):
                self.failed.emit(tr("series.error_locked"), "book_locked")
                return
            self.locked_book_hash = state.book_hash
            # Même série, mêmes fiches, lancée de nouveau : ses requêtes déjà
            # faites ne sont pas refaites.
            saved = generation_resume.load_resume_state(settings_dir, state.book_hash)
            if saved is not None and not saved.report_json and saved.batches_done > state.batches_done:
                saved.series.update({key: state.series[key] for key in ("group_id", "folder", "previous_path")})
                state = self.state = saved
            self.book_loaded.emit(state)
            job = SeriesJob.from_dict(state.series)

            def save_progress() -> None:
                state.batches_done = len(job.parts)
                state.series = job.to_dict()
                state.batch_prompt = gemini_client.batch_prompt_signature(True, self.profile_id, state.language)
                generation_resume.save_resume_state(settings_dir, state)

            # Garde la préparation (nom, livres, ordre) même si la première
            # requête échoue, sans écraser un récapitulatif terminé à récupérer.
            if saved is None or not (saved.report_json or saved.batches_done):
                save_progress()

            result = generate_series_recap(
                job,
                self.quota_tracker,
                on_progress=self.progress.emit,
                on_quota_update=self.quota_updated.emit,
                on_part_done=save_progress,
                profile_id=self.profile_id,
                model=state.model,
                language=state.language,
            )
            # Brouillon, comme pour une fiche (voir worker.SummarizeWorker).
            state.report_json = result.to_json()
            save_progress()
            self.draft_book_hash = state.book_hash
            self.locked_book_hash = None
            self.finished_ok.emit(result)
        except GeminiError as exc:
            self.failed.emit(str(exc), exc.error_kind)
        except Exception as exc:  # noqa: BLE001 - toute erreur doit être affichée
            self.failed.emit(str(exc), None)
        finally:
            if self.locked_book_hash is not None:
                instance_lock.release_book_lock(self.locked_book_hash)
                self.locked_book_hash = None


class ReportCounter(QThread):
    """Lit des fiches et compte leurs tokens auprès de Gemini (gratuit, hors
    quota de génération), pour annoncer le nombre de requêtes."""

    counted = pyqtSignal(str, object)  # chemin, (file_stamp, texte envoyé, tokens)
    failed = pyqtSignal(str)

    def __init__(self, paths: list[str], api_key: str, model: str, language: str, parent=None):
        super().__init__(parent)
        self._paths, self._api_key, self._model, self._language = paths, api_key, model, language

    def run(self) -> None:
        try:
            gemini_client.configure(self._api_key)
            for path in self._paths:
                if self.isInterruptionRequested():
                    return
                stamp = file_stamp(path)
                with open(path, encoding="utf-8") as file:
                    text = report_text(BookReport.from_json(file.read()), self._language)
                tokens = gemini_client.count_tokens(text, "series_report", model=self._model)
                self.counted.emit(path, (stamp, text, tokens))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.failed.emit(f"{os.path.basename(path)} : {exc}")
        except Exception as exc:  # noqa: BLE001 - toute erreur doit être affichée
            self.failed.emit(str(exc))


def file_stamp(path: str) -> tuple | None:
    """Change dès que le fichier est modifié. None s'il a disparu."""
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_mtime_ns, status.st_size


def batches_for(token_counts: list[int], model: str) -> list[list[int]]:
    return plan_batches(token_counts, gemini_client.get_model_info(model).max_tokens_per_request)
