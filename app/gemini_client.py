"""Client Gemini : comptage de tokens, résumé/personnages/analyse, sans retry."""
import hashlib
import json
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from app import config
from app import i18n
from app.__version__ import VERSION
from app.book_report import BookReport, Character
from app.epub_parser import Chapter, BookContent
from app.i18n import tr, tr_in
from app.prompts_store import load_custom_prompts
from app.quota_tracker import QuotaSnapshot, QuotaTracker
from app.series_prompts import SERIES_PROMPTS_EN, SERIES_PROMPTS_FR

# gemini-2.5-flash a été retiré pour les nouvelles clés API en juillet 2026,
# avant sa date de dépréciation officielle annoncée. gemini-3.5-flash a été le
# modèle Flash generally available (non-preview) qui lui a succédé, avant
# gemini-3.6-flash, gemini-3.7-flash, gemini-3.8-flash puis gemini-4-hydrogen
# (premier modèle Gemini 4 disponible au palier gratuit, modèle par défaut
# depuis le 2026-11-20). gemini-3.5-flash
# et gemini-3.7-flash ont été dépréciés par Google le 2026-10-08 (requêtes
# redirigées côté serveur vers gemini-3.6-flash et gemini-3.8-flash
# respectivement) et retirés de AVAILABLE_MODELS ci-dessous. Voir
# https://aistudio.google.com/docs/deprecations (anciennement
# https://ai.google.dev/gemini-api/docs/deprecations, qui redirige désormais
# vers la nouvelle adresse) pour suivre les prochaines dépréciations/sorties
# de modèle.
MODEL_NAME = "gemini-4-hydrogen"


@dataclass(frozen=True)
class ModelInfo:
    """Caractéristiques d'un modèle Gemini proposé au choix par profil (voir
    app/config.py, champ "model" du profil). max_input_tokens est la fenêtre
    de contexte du modèle (marge de sécurité sous la vraie limite, pour
    laisser de la place au prompt système et à la réponse) ; c'est
    max_tokens_per_request, et non max_input_tokens, qui doit dimensionner une
    requête envoyée en une fois : une requête de plusieurs centaines de
    milliers de tokens tient dans la fenêtre de contexte mais sature le TPM à
    elle seule et déclenche une erreur 429, même si c'est la toute première
    requête envoyée. max_tokens_per_request garde une marge sous la vraie
    limite TPM constatée (voir aistudio.google.com/rate-limit) pour absorber
    l'écart entre le tokenizer local (count_tokens) et le décompte serveur
    exact.

    thinking_level force le niveau de réflexion envoyé à l'API pour ce
    modèle (thinking_config de GenerateContentConfig) ; None laisse le niveau
    par défaut choisi par Google pour ce modèle (aucun thinking_config
    envoyé)."""

    name: str
    max_input_tokens: int
    max_tokens_per_request: int
    thinking_level: genai_types.ThinkingLevel | None = None


# gemini-3.6-flash, gemini-3.8-flash et gemini-4-hydrogen partagent
# actuellement les mêmes caractéristiques utiles ici (fenêtre de contexte
# 1 048 576 tokens officielle, palier gratuit 5 RPM / 250 000 TPM / 20 RPD
# constaté le 2026-11-20 pour les trois modèles sur
# aistudio.google.com/rate-limit) : les valeurs ci-dessous sont donc
# volontairement identiques pour les trois entrées, pas par oubli. Nuance pour
# gemini-4-hydrogen : sa fenêtre de 1 048 576 tokens est unifiée (entrée,
# réflexion et sortie partagent le même budget, alors que les modèles 3.x
# séparent 1M en entrée et 64K en sortie) ; max_input_tokens=900_000 laisse
# environ 148 000 tokens pour la réflexion et la réponse, au-delà du plafond
# de sortie synchrone de 65 536 tokens, donc la même valeur convient. À revoir
# si un futur modèle aux caractéristiques différentes est ajouté à cette
# liste.
#
# thinking_level=MEDIUM pour gemini-4-hydrogen (2026-11-20, demande de
# l'utilisateur) : Google y règle la réflexion sur "high" par défaut (contre
# "medium" pour gemini-3.8-flash), or les tokens de réflexion sont décomptés
# du même plafond de 65 536 tokens de sortie que la réponse elle-même ; une
# réflexion plus longue réduit d'autant la place restante pour le JSON de la
# fiche, avec un risque de réponse tronquée sur les gros livres (cf. les
# arrêts prématurés déjà rencontrés, voir ARCHITECTURE.md). MEDIUM aligne
# Hydrogen sur le comportement par défaut de gemini-3.8-flash. Les modèles
# 3.x gardent le niveau par défaut de Google (aucun thinking_config envoyé).
AVAILABLE_MODELS: list[ModelInfo] = [
    ModelInfo(name="gemini-3.6-flash", max_input_tokens=900_000, max_tokens_per_request=200_000),
    ModelInfo(name="gemini-3.8-flash", max_input_tokens=900_000, max_tokens_per_request=200_000),
    ModelInfo(
        name="gemini-4-hydrogen",
        max_input_tokens=900_000,
        max_tokens_per_request=200_000,
        thinking_level=genai_types.ThinkingLevel.MEDIUM,
    ),
]


def get_model_info(model_name: str) -> ModelInfo:
    """Résout un nom de modèle vers ses caractéristiques. Repli sur le premier
    modèle de AVAILABLE_MODELS si le nom ne correspond à aucune entrée connue
    (ex. modèle stocké dans un vieux profil, retiré de la liste depuis)."""
    for model_info in AVAILABLE_MODELS:
        if model_info.name == model_name:
            return model_info
    return AVAILABLE_MODELS[0]

ProgressCallback = Callable[[int, int, str], None]
QuotaCallback = Callable[[QuotaSnapshot], None]
# (résumés de chapitres obtenus jusqu'ici, lots faits, lots au total, tokens du texte intégral)
# Compte de tokens, puis lots avec les leurs (aucun : une seule requête).
ReadyCallback = Callable[[int, list[tuple[list[Chapter], int]]], None]
BatchDoneCallback = Callable[[list[tuple[str, str | None]], int, int, int], None]


class GeminiError(Exception):
    """error_kind identifie la nature de l'erreur indépendamment de la langue
    du message ("daily_quota", "rate_quota", "content_blocked",
    "safety_stopped", ou None pour tout autre cas) : l'appelant (main_window) s'appuie dessus pour adapter
    son comportement (ex : proposer une reprise), sans jamais chercher un
    mot-clé dans le message traduit, ce qui casserait selon la langue de
    l'UI."""

    def __init__(self, message: str, error_kind: str | None = None) -> None:
        super().__init__(message)
        self.error_kind = error_kind


class PartialGenerationError(GeminiError):
    """Levée quand un livre découpé en lots échoue après que d'autres lots ont
    déjà été résumés avec succès : porte ce travail déjà accompli pour que
    l'appelant puisse le sauvegarder et proposer une reprise plutôt que de
    tout perdre."""

    def __init__(
        self,
        message: str,
        chapter_summaries: list[tuple[str, str | None]],
        batches_done: int,
        batches_total: int,
        token_count: int,
        error_kind: str | None = None,
    ) -> None:
        super().__init__(message, error_kind=error_kind)
        self.chapter_summaries = chapter_summaries
        self.batches_done = batches_done
        self.batches_total = batches_total
        self.token_count = token_count


@dataclass
class QuotaBlockedInfo:
    """Détail extrait d'une erreur 429 (quota dépassé), quand disponible."""

    quota_id: str | None
    retry_after_seconds: float | None


def _find_error_detail_block(details: object, type_suffix: str) -> dict | None:
    """Le corps JSON brut d'une erreur API (exc.details, un dict) place les
    informations structurées (quota dépassé, délai de nouvelle tentative...)
    dans error.details, une liste de blocs identifiés par leur clé "@type"
    (ex. "type.googleapis.com/google.rpc.QuotaFailure"), pas par un type
    Python dédié comme avec l'ancien SDK (google-generativeai) : ce
    changement de forme (attributs protobuf -> dict JSON générique) est la
    principale différence à gérer lors de la migration vers google-genai."""
    if not isinstance(details, dict):
        return None
    error = details.get("error")
    if not isinstance(error, dict):
        return None
    for block in error.get("details", []):
        if isinstance(block, dict) and str(block.get("@type", "")).endswith(type_suffix):
            return block
    return None


def _extract_quota_blocked_info(exc: genai_errors.APIError) -> QuotaBlockedInfo:
    quota_id: str | None = None
    retry_after_seconds: float | None = None
    try:
        quota_block = _find_error_detail_block(exc.details, "QuotaFailure")
        if quota_block:
            violations = quota_block.get("violations")
            if violations:
                quota_id = violations[0].get("quotaId") or violations[0].get("quotaMetric") or None
        retry_block = _find_error_detail_block(exc.details, "RetryInfo")
        if retry_block:
            retry_delay = retry_block.get("retryDelay")
            if retry_delay:
                # Chaîne au format "6s" ou "6.5s" (protobuf Duration en JSON),
                # jamais d'unité autre que la seconde pour ce champ.
                retry_after_seconds = float(str(retry_delay).rstrip("s"))
    except (AttributeError, IndexError, TypeError, ValueError):
        pass
    return QuotaBlockedInfo(quota_id=quota_id, retry_after_seconds=retry_after_seconds)


def _is_daily_quota(quota_id: str | None) -> bool:
    """Un quota quotidien (RPD) ne se réinitialise qu'à minuit heure du
    Pacifique (Californie), pas à minuit heure locale : retenter dans les
    secondes/minutes qui suivent est voué à l'échec, contrairement à un quota
    par minute (RPM/TPM) qui se libère naturellement en attendant."""
    return bool(quota_id) and "perday" in quota_id.lower()


def _friendly_error_message(exc: Exception) -> tuple[str, str | None]:
    """Traduit une exception technique de l'API Gemini en message compréhensible
    dans la langue actuellement choisie par l'utilisateur, avec le code d'erreur
    d'origine entre parenthèses pour le diagnostic (support, recherche en
    ligne...). Retourne aussi error_kind ("daily_quota"/"rate_quota"/None),
    indépendant de la langue du message : c'est sur cette valeur, et non sur le
    texte traduit, que l'appelant (main_window) doit se baser pour adapter son
    comportement (ex : proposer une reprise).

    google-genai ne distingue les erreurs que par exc.code (l'entier HTTP) et
    deux sous-classes génériques (ClientError pour 4xx, ServerError pour
    5xx) : contrairement à l'ancien SDK, il n'existe plus de classe Python
    dédiée par cas (quota, service indisponible, timeout...), d'où le
    aiguillage explicite sur le code ci-dessous. Une clé API invalide est
    remontée en 400 (pas 401/403 comme avec l'ancien SDK, vérifié
    empiriquement le 2026-07-21), avec le détail structuré
    error.details[].reason == "API_KEY_INVALID" : ce cas est donc identifié
    par ce repère plutôt que par le seul code HTTP, plus fiable qu'un 400 nu
    qui recouvre aussi d'autres erreurs de requête malformée."""
    if isinstance(exc, genai_errors.APIError):
        code = exc.code
        if code == 429:
            blocked_info = _extract_quota_blocked_info(exc)
            if _is_daily_quota(blocked_info.quota_id):
                return tr("gemini_errors.daily_quota_exceeded"), "daily_quota"
            return tr("gemini_errors.rate_quota_exceeded"), "rate_quota"
        if code == 503:
            return tr("gemini_errors.service_unavailable"), None
        if code == 500:
            return tr("gemini_errors.internal_server_error"), None
        if code == 504:
            return tr("gemini_errors.deadline_exceeded"), None
        if code in (401, 403) or _error_reason(exc) == "API_KEY_INVALID":
            return tr("gemini_errors.invalid_api_key"), None
        status_part = f" ({tr('gemini_errors.error_code', code=code)})" if code else ""
        return tr("gemini_errors.generic_api_error", status_part=status_part, error=exc), None
    if isinstance(exc, httpx.HTTPError):
        # Connexion coupée, délai dépassé... : google-genai laisse remonter
        # telles quelles les exceptions de httpx, hors de genai_errors.APIError.
        return tr("gemini_errors.network_error", error=str(exc) or type(exc).__name__), None
    return tr("gemini_errors.generic_api_error", status_part="", error=exc), None


def _error_reason(exc: genai_errors.APIError) -> str | None:
    block = _find_error_detail_block(exc.details, "ErrorInfo")
    return block.get("reason") if block else None


_HTTP_OPTIONS_NO_RETRY = genai_types.HttpOptions(
    retry_options=genai_types.HttpRetryOptions(attempts=1)
)

# Client courant, créé par configure() : un seul Client réutilisé pour tous
# les appels (generate_content/count_tokens), à l'image de l'ancien
# genai.configure() global - google-genai n'a pas d'équivalent module-level,
# le Client est le point d'entrée explicite de toutes les requêtes.
_client: genai.Client | None = None


def configure(api_key: str) -> None:
    global _client
    # attempts=1 (pas de nouvelle tentative automatique) reproduit
    # request_options={"retry": None} de l'ancien SDK : par défaut,
    # google-genai retente lui-même jusqu'à 5 fois sur 408/429/5xx, ce qui
    # reproduirait exactement le bug de comptage caché corrigé le 2026-07-21
    # (voir _call_gemini) si on le laissait activé.
    _client = genai.Client(api_key=api_key, http_options=_HTTP_OPTIONS_NO_RETRY)


def _generation_config(json_mode: bool, model: str) -> genai_types.GenerateContentConfig | None:
    """Config de generate_content pour cet appel : mode JSON forcé si
    json_mode, et niveau de réflexion propre au modèle (ModelInfo.thinking_level)
    s'il en définit un. Le niveau de réflexion n'est appliqué que si le nom
    du modèle correspond exactement à une entrée de AVAILABLE_MODELS :
    get_model_info() retombe sur le premier modèle de la liste pour un nom
    inconnu (ex. modèle retiré stocké dans un vieux profil), dont le réglage
    ne doit pas être appliqué à un autre modèle. None si rien à configurer
    (même comportement qu'avant l'ajout de thinking_level)."""
    kwargs = {}
    if json_mode:
        kwargs["response_mime_type"] = "application/json"
    model_info = get_model_info(model)
    if model_info.name == model and model_info.thinking_level is not None:
        kwargs["thinking_config"] = genai_types.ThinkingConfig(thinking_level=model_info.thinking_level)
    return genai_types.GenerateContentConfig(**kwargs) if kwargs else None

# count_tokens() garde le retry par défaut du SDK (contrairement à
# generate_content, voir _HTTP_OPTIONS_NO_RETRY) : appel gratuit sur un quota
# séparé (voir ARCHITECTURE.md), le laisser retenter un 503 est sans
# conséquence sur le quota RPM/RPD et évite de faire échouer une génération
# pour un simple comptage. Un HttpOptions() vide (sans retry_options) écrase
# ici le retry_options=attempts:1 hérité du Client (configure()), qui
# s'appliquerait sinon à tous les appels y compris celui-ci.
_COUNT_TOKENS_CONFIG = genai_types.CountTokensConfig(http_options=genai_types.HttpOptions())


def count_tokens(text: str, context_label: str = "", model: str = MODEL_NAME) -> int:
    """Appel réseau CountTokens (gratuit, quota séparé de generateContent,
    voir ARCHITECTURE.md). Journalisé comme les appels de génération pour
    pouvoir corréler chaque appel réseau de l'application avec le dashboard
    AI Studio en cas d'écart de compteur."""
    start = time.monotonic()
    _api_call_totals["count_tokens"] += 1
    try:
        result = _client.models.count_tokens(model=model, contents=text, config=_COUNT_TOKENS_CONFIG)
    except Exception as exc:
        _log_api_call(
            f"count_tokens ECHEC contexte={context_label} {type(exc).__name__}: {_one_line(exc)} "
            f"duree={time.monotonic() - start:.1f}s"
        )
        if isinstance(exc, (genai_errors.APIError, httpx.HTTPError)):
            message, error_kind = _friendly_error_message(exc)
            raise GeminiError(message, error_kind=error_kind) from exc
        raise
    _api_call_totals["count_tokens_total_tokens"] += result.total_tokens
    _log_api_call(
        f"count_tokens OK contexte={context_label} total_tokens={result.total_tokens} "
        f"duree={time.monotonic() - start:.1f}s"
    )
    return result.total_tokens


def _cut_text(text: str, part_count: int) -> list[str]:
    """Coupe un texte en morceaux de longueur voisine, de préférence entre deux
    paragraphes, à défaut entre deux mots, sans rien perdre du contenu."""
    parts = []
    start = 0
    for remaining in range(part_count, 1, -1):
        target = start + math.ceil((len(text) - start) / remaining)
        # Coupure cherchée dans la seconde moitié du morceau uniquement, pour
        # ne jamais produire un morceau minuscule.
        earliest = start + (target - start) // 2
        cut = max(text.rfind("\n", earliest, target), text.rfind("\r", earliest, target))
        if cut == -1:
            cut = text.rfind(" ", earliest, target)
        end = cut + 1 if cut != -1 else target
        parts.append(text[start:end])
        start = end
    parts.append(text[start:])
    return [part for part in parts if part.strip()]


def _split_oversized_chapter(chapter: Chapter, tokens: int, max_tokens: int, model: str) -> list[tuple[str, int]]:
    """Découpe le texte d'un chapitre trop long pour une seule requête en
    morceaux qui y tiennent, chacun avec son compte de tokens."""
    # 10 % de marge : le nombre de tokens varie d'un passage à l'autre.
    texts = _cut_text(chapter.text, math.ceil(tokens / (max_tokens * 0.9)))
    parts: list[tuple[str, int]] = []
    for text in texts:
        part_tokens = count_tokens(text, "decoupage_chapitre_trop_long", model=model)
        if part_tokens > max_tokens and len(text) < len(chapter.text):
            parts.extend(_split_oversized_chapter(Chapter(chapter.title, text), part_tokens, max_tokens, model))
        else:
            parts.append((text, part_tokens))
    return parts


def _split_chapters_into_batches(
    chapters: list[Chapter], model: str = MODEL_NAME, language: str | None = None
) -> list[tuple[list[Chapter], int]]:
    """Regroupe les chapitres en lots dont le texte cumulé tient sous
    max_tokens_per_request (voir ModelInfo), la limite de débit par minute du
    palier gratuit du modèle utilisé (et non max_input_tokens, la fenêtre de
    contexte du modèle, bien plus large - un lot dimensionné sur cette
    dernière saturerait le quota TPM à lui seul). Un chapitre dont le texte
    dépasse à lui seul max_tokens_per_request (ex : EPUB dont tout le texte
    tient dans une seule page) est découpé en parties, traitées ensuite comme
    autant de chapitres : envoyé en une fois, il échouerait à chaque essai. Sa
    première partie ouvre toujours un nouveau lot, pour ne pas décaler les lots
    déjà faits d'une reprise enregistrée avant ce découpage (2027-01-02).

    Chaque lot est retourné avec le compte de tokens de son texte source déjà
    calculé ici (estimation du prompt final, qui ajoute aussi les consignes du
    template) : réutilisé tel quel par l'appelant pour créditer le suivi de
    quota si l'appel Gemini correspondant échoue, sans refaire d'appel
    count_tokens (donc sans appel réseau) juste pour ça."""
    max_tokens_per_request = get_model_info(model).max_tokens_per_request
    batches: list[tuple[list[Chapter], int]] = []
    current_batch: list[Chapter] = []
    current_tokens = 0

    for chapter_index, chapter in enumerate(chapters, start=1):
        chapter_tokens = count_tokens(
            chapter.text, f"decoupage_chapitre_{chapter_index}/{len(chapters)}", model=model
        )
        pieces = [(chapter, chapter_tokens)]
        if chapter_tokens > max_tokens_per_request:
            parts = _split_oversized_chapter(chapter, chapter_tokens, max_tokens_per_request, model)
            pieces = [
                (
                    Chapter(
                        tr_in(
                            language,
                            "book_parsers.chapter_part_title",
                            title=chapter.title,
                            part=number,
                            total=len(parts),
                        ),
                        text,
                    ),
                    part_tokens,
                )
                for number, (text, part_tokens) in enumerate(parts, start=1)
            ]
            _log_api_call(f"chapitre_trop_long tokens={chapter_tokens} parties={len(parts)}")
        for index, (piece, piece_tokens) in enumerate(pieces):
            starts_oversized_chapter = len(pieces) > 1 and index == 0
            if current_batch and (
                starts_oversized_chapter or current_tokens + piece_tokens > max_tokens_per_request
            ):
                batches.append((current_batch, current_tokens))
                current_batch = []
                current_tokens = 0
            current_batch.append(piece)
            current_tokens += piece_tokens

    if current_batch:
        batches.append((current_batch, current_tokens))

    return batches


def _one_line(value: object) -> str:
    """Aplatit un texte (ex : message d'exception multiligne) en une seule
    ligne, pour que chaque événement du journal d'appels API tienne sur une
    ligne physique et reste exploitable avec des outils ligne à ligne."""
    return " ".join(str(value).split())


# Totaux d'appels réseau de la génération en cours, restitués dans la ligne
# FIN (ou ECHEC) du journal d'appels API pour comparaison directe avec le
# dashboard AI Studio : "generate_content" (les vrais appels, comptés dans le
# quota RPM/RPD) et "count_tokens" (censés être gratuits et hors quota, mais
# comptés séparément ici précisément pour pouvoir le vérifier si le dashboard
# monte plus vite que les seuls appels de génération). Incrémentés à l'envoi
# (une tentative échouée reste un appel réseau). "count_tokens_total_tokens"
# cumule le volume de texte soumis au comptage (le total_tokens de chaque
# réponse CountTokens réussie) : si ces appels s'avéraient comptés dans le
# TPM du dashboard malgré leur gratuité annoncée, ce cumul donnerait
# directement le volume à comparer avec le graphe TPM. État module partagé
# sans verrou : une seule génération à la fois (un seul SummarizeWorker), et
# seul le thread worker y touche.
_api_call_totals = {"generate_content": 0, "count_tokens": 0, "count_tokens_total_tokens": 0}


def _reset_api_call_totals() -> None:
    for key in _api_call_totals:
        _api_call_totals[key] = 0


def _api_call_totals_summary() -> str:
    return (
        f"appels_generation={_api_call_totals['generate_content']} "
        f"appels_comptage_tokens={_api_call_totals['count_tokens']} "
        f"tokens_soumis_au_comptage={_api_call_totals['count_tokens_total_tokens']}"
    )


def log_api_event(message: str) -> None:
    """Point d'entrée public du journal d'appels API pour les événements émis
    hors de ce module (ex : ligne de démarrage de l'application, écrite par
    main_window) : même fichier, même format ligne à ligne horodatée que les
    événements d'appel écrits ici."""
    _log_api_call(message)



# Nombre de générations ("generation DEBUT") conservées dans
# api_requests.log : au-delà, la plus ancienne est purgée (voir
# _trim_api_requests_log) pour que le fichier reste toujours de taille
# raisonnable à relire ou à transmettre pour diagnostic.
API_REQUESTS_LOG_MAX_GENERATIONS = 5


def _trim_api_requests_log() -> None:
    """Purge la génération la plus ancienne de debug_logs/api_requests.log
    quand le fichier en contient déjà API_REQUESTS_LOG_MAX_GENERATIONS avant
    même de démarrer la nouvelle : chaque génération commence par une ligne
    'generation DEBUT', qui sert de repère de découpage. Ne garde que ce qui
    suit la 2e occurrence de ce repère, supprimant ainsi le bloc complet du
    plus ancien livre (y compris un éventuel 'application DEMARRAGE' initial
    qui le précédait). Best-effort, comme le reste du journal : une erreur
    d'écriture ici ne doit jamais empêcher la génération de démarrer."""
    try:
        log_path = config.get_debug_logs_dir() / "api_requests.log"
        lines = log_path.read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return
    debut_indices = [i for i, line in enumerate(lines) if " generation DEBUT " in line]
    if len(debut_indices) < API_REQUESTS_LOG_MAX_GENERATIONS:
        return
    cutoff = debut_indices[1]
    try:
        log_path.write_text("".join(lines[cutoff:]), encoding="utf-8")
    except OSError:
        pass


def _log_api_call(message: str) -> None:
    """Journal d'appels API : une ligne horodatée par événement (envoi,
    succès, échec de chaque appel réseau à Gemini, y compris les comptages de
    tokens), en append dans debug_logs/api_requests.log. Ajouté le 2026-07-21
    pour diagnostiquer un écart inexpliqué entre le compteur local de
    requêtes quotidiennes et celui du dashboard AI Studio (le dashboard
    comptait environ le double) : ce journal donne la liste exacte et datée
    de ce que l'application a réellement envoyé, à comparer avec le
    dashboard. Purgé au-delà de API_REQUESTS_LOG_MAX_GENERATIONS générations
    (voir _trim_api_requests_log) pour rester exploitable et transmissible
    sans grossir indéfiniment. Écriture best-effort : ne doit jamais faire
    échouer un appel ni la génération.

    Chaque ligne est préfixée par pid=<PID> (2026-07-22, support
    multi-instances, voir app/instance_lock.py) : le fichier est partagé par
    toutes les instances de Distillat lancées sur la machine
    (get_debug_logs_dir() est unique, indépendant du mode de lancement), leurs
    lignes s'entrelacent donc chronologiquement si plusieurs tournent en
    parallèle. Ce préfixe permet de filtrer après coup les lignes d'une seule
    instance (ex. grep "pid=12345") sans avoir à deviner la frontière entre
    deux sessions."""
    try:
        log_path = config.get_debug_logs_dir() / "api_requests.log"
        timestamp = datetime.now().isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as log_file:
            log_file.write(f"{timestamp} pid={os.getpid()} {message}\n")
    except OSError:
        pass


def _call_gemini(
    prompt: str,
    quota_tracker: QuotaTracker,
    json_mode: bool,
    on_quota_update: QuotaCallback | None = None,
    estimated_input_tokens: int = 0,
    context_label: str = "",
    model: str = MODEL_NAME,
) -> tuple[str, str | None]:
    """Effectue un seul appel à l'API Gemini, sans retry automatique : toute
    erreur (quota, service indisponible...) remonte immédiatement sous forme
    de GeminiError avec un message clair, laissant à l'utilisateur le choix
    de relancer la génération en recliquant sur Résumer.

    Le suivi de quota (record_call) est crédité que l'appel réussisse ou
    échoue : Google comptabilise la requête (RPM/RPD) côté serveur dès qu'elle
    est reçue, indépendamment du résultat, donc le suivi local doit faire de
    même pour ne pas diverger du dashboard Google (bug constaté le
    2026-07-21). En cas d'échec, usage_metadata n'existe pas (pas de réponse
    exploitable) : estimated_input_tokens sert alors d'estimation des tokens
    d'entrée envoyés, à charge pour l'appelant de le renseigner via
    count_tokens() sur le prompt (appel gratuit, hors quota RPM/RPD/TPM,
    vérifié empiriquement le 2026-07-21 : le compteur RPD du dashboard Google
    ne bouge pas après un count_tokens). Les tokens de sortie restent à 0
    puisque Gemini n'a rien généré.

    record_call() ne pouvant être crédité qu'une fois l'appel revenu (succès
    ou échec), le compteur RPD/RPM affiché restait figé pendant toute la
    durée de l'appel réseau (jusqu'à plusieurs minutes pour un gros livre),
    au point de sembler ne pas bouger du tout à l'envoi d'une requête sur un
    livre tenant en une seule requête (constaté par l'utilisateur le
    2026-07-21). begin_request()/end_request() encadrent donc tout l'appel
    pour permettre à l'UI d'afficher un indicateur "requête en attente"
    distinct du compteur RPD/RPM lui-même, sans jamais influencer ce dernier."""
    quota_tracker.begin_request()
    if on_quota_update:
        on_quota_update(quota_tracker.snapshot())
    _log_api_call(
        f"generate_content ENVOI contexte={context_label} tokens_entree_estimes={estimated_input_tokens}"
    )
    _api_call_totals["generate_content"] += 1
    start = time.monotonic()
    try:
        try:
            # _HTTP_OPTIONS_NO_RETRY (voir configure()) désactive le retry
            # automatique intégré au SDK (par défaut : nouvelles tentatives
            # silencieuses sur 408/429/5xx). Chaque tentative supplémentaire
            # était une vraie requête comptée par Google (RPM/RPD) mais
            # invisible pour l'application, donc impossible à suivre
            # localement (piste découverte le 2026-07-21 en cherchant un
            # écart entre compteur local et dashboard, avec l'ancien SDK
            # google-generativeai - même risque avec google-genai si le
            # retry par défaut restait actif). Sans lui, un appel applicatif
            # = exactement une requête serveur.
            config = _generation_config(json_mode, model)
            response = _client.models.generate_content(model=model, contents=prompt, config=config)
            usage = response.usage_metadata
            # candidates_token_count peut être None (constaté le 2026-07-21
            # avec google-genai sur une réponse très courte), contrairement à
            # l'ancien SDK qui garantissait toujours un entier : ramené à 0
            # pour ne pas faire échouer le suivi de quota local sur un cas qui
            # n'est pourtant pas une erreur.
            input_tokens = usage.prompt_token_count or 0
            output_tokens = usage.candidates_token_count or 0
            snapshot = quota_tracker.record_call(input_tokens=input_tokens, output_tokens=output_tokens)
            # finish_reason est journalisé systématiquement, même quand text
            # est exploitable : sans ça, une réponse tronquée par la limite de
            # longueur du modèle (MAX_TOKENS) mais non vide (donc acceptée par
            # le `if not text` ci-dessous) ne laissait aucune trace de sa
            # cause réelle, seule l'erreur générique de parsing JSON qui en
            # découlait plus tard était visible (cas vécu le 2026-07-22 sur
            # une consolidation, diagnostiqué a posteriori uniquement grâce au
            # fichier de log brut gemini_unparsable_*.txt).
            finish_reason = response.candidates[0].finish_reason if response.candidates else None
            # finish_message accompagne parfois finish_reason d'un texte
            # explicatif (ex. détail d'un arrêt anormal) : jamais lu jusqu'ici.
            finish_message = response.candidates[0].finish_message if response.candidates else None
            # prompt_feedback porte la cause d'un blocage décidé AVANT toute
            # génération (ex. block_reason="SAFETY" avec le détail des
            # safety_ratings), donc sans aucun candidat ni finish_reason
            # associé : un cas resté invisible jusqu'au 2026-08-01
            # (finish_reason=None sans autre info journalisée, alors que
            # response.prompt_feedback n'était jamais consulté).
            prompt_feedback = getattr(response, "prompt_feedback", None)
            # safety_ratings du candidat (distinct de ceux de prompt_feedback,
            # qui évaluent le prompt d'entrée) : évaluations de sécurité sur
            # la réponse déjà produite, utiles si un candidat existe mais est
            # jugé dangereux a posteriori (contrairement au cas du
            # 2026-08-01, où aucun candidat n'était présent).
            safety_ratings = response.candidates[0].safety_ratings if response.candidates else None
            # thoughts_token_count : tokens de "raisonnement" interne du
            # modèle, non renvoyés en texte mais bien comptés côté quota -
            # peut expliquer un tokens_sortie=0 apparent malgré une requête
            # réellement coûteuse pour Google.
            thoughts_tokens = getattr(usage, "thoughts_token_count", None) or 0
            # traffic_type : type de trafic facturé par Google pour cet appel
            # (attendu constant sur le palier gratuit utilisé par Distillat) -
            # journalisé par précaution, pour détecter tout de suite si un
            # appel basculait un jour de façon inattendue sur un autre palier.
            traffic_type = getattr(usage, "traffic_type", None)
            # model_version/response_id : identifiants renvoyés par l'API,
            # utiles en cas d'échange avec le support Google sur un appel
            # précis, sans usage interne au code.
            model_version = getattr(response, "model_version", None)
            response_id = getattr(response, "response_id", None)
            _log_api_call(
                f"generate_content OK contexte={context_label} tokens_entree={input_tokens} "
                f"tokens_sortie={output_tokens} tokens_reflexion={thoughts_tokens} "
                f"duree={time.monotonic() - start:.1f}s "
                f"requetes_jour={snapshot.requests_today} finish_reason={finish_reason} "
                f"finish_message={finish_message} prompt_feedback={prompt_feedback} "
                f"safety_ratings={safety_ratings} traffic_type={traffic_type} "
                f"model_version={model_version} response_id={response_id}"
            )
            text = response.text
            if not text:
                # response.text vaut None (pas d'exception, contrairement à
                # l'ancien SDK) quand aucun candidat exploitable n'est
                # retourné, notamment si les filtres de sécurité de Gemini
                # ont bloqué la réponse : sans ce cas, l'utilisateur voyait
                # un message technique brut au lieu d'une explication.
                # block_reason (constaté le 2026-08-01, PROHIBITED_CONTENT) :
                # blocage décidé par Gemini avant toute génération, donc SANS
                # candidat ni finish_reason associé (contrairement au cas
                # `finish_reason not in (None, "STOP")` ci-dessous, qui
                # suppose qu'un candidat ait au moins été créé) - un nouveau
                # blocage retenterait indéfiniment le même échec sur le même
                # contenu, error_kind="content_blocked" l'indique à
                # l'appelant (main_window) pour ne pas proposer de reprise.
                block_reason = getattr(prompt_feedback, "block_reason", None) if prompt_feedback else None
                if block_reason:
                    raise GeminiError(
                        tr("gemini_errors.blocked_by_safety_filters"), error_kind="content_blocked"
                    )
                # Limite de longueur atteinte sans aucun texte produit (tout
                # le budget de sortie consommé par la réflexion du modèle) :
                # pas un blocage de contenu, un nouvel essai peut aboutir.
                if finish_reason == "MAX_TOKENS":
                    raise GeminiError(tr("gemini_errors.truncated_response"))
                # SAFETY (constaté le 2026-12-29) : c'est la réponse en cours
                # de rédaction qui a été jugée sensible, pas le contenu
                # envoyé. Elle varie d'un essai à l'autre, donc un nouvel
                # essai peut aboutir, contrairement à "content_blocked".
                if finish_reason == "SAFETY":
                    raise GeminiError(
                        tr("gemini_errors.stopped_by_safety_filters"), error_kind="safety_stopped"
                    )
                if finish_reason not in (None, "STOP"):
                    raise GeminiError(
                        tr("gemini_errors.blocked_by_safety_filters"), error_kind="content_blocked"
                    )
                raise GeminiError(tr("gemini_errors.empty_response"))
            return text, finish_reason
        except genai_errors.APIError as exc:
            snapshot = quota_tracker.record_call(input_tokens=estimated_input_tokens, output_tokens=0)
            _log_api_call(
                f"generate_content ECHEC contexte={context_label} {type(exc).__name__}: {_one_line(exc)} "
                f"duree={time.monotonic() - start:.1f}s requetes_jour={snapshot.requests_today}"
            )
            message, error_kind = _friendly_error_message(exc)
            raise GeminiError(message, error_kind=error_kind) from exc
        except httpx.HTTPError as exc:
            # Une connexion jamais établie n'a pas pu atteindre Google : rien
            # à décompter. Dans les autres cas (coupure ou délai dépassé
            # pendant l'attente de la réponse), la requête est partie et a
            # très probablement été comptabilisée, comme pour une APIError.
            if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                snapshot = quota_tracker.snapshot()
            else:
                snapshot = quota_tracker.record_call(input_tokens=estimated_input_tokens, output_tokens=0)
            _log_api_call(
                f"generate_content ECHEC contexte={context_label} {type(exc).__name__}: {_one_line(exc)} "
                f"duree={time.monotonic() - start:.1f}s requetes_jour={snapshot.requests_today}"
            )
            message, error_kind = _friendly_error_message(exc)
            raise GeminiError(message, error_kind=error_kind) from exc
    finally:
        snapshot = quota_tracker.end_request()
        if on_quota_update:
            on_quota_update(snapshot)


DEFAULT_FULL_REPORT_PROMPT = """Tu es un assistant expert en littérature. Voici le texte intégral d'un livre \
intitulé "{book_title}" de {author}.

Produis TOUJOURS EN FRANÇAIS, quelle que soit la langue originale du texte, les quatre éléments \
suivants. Les quatre sont OBLIGATOIRES et de même importance : ne t'arrête JAMAIS en cours de route \
après avoir produit seulement un, deux ou trois d'entre eux, quel que soit celui après lequel tu \
serais tenté de t'arrêter - tu dois toujours aller jusqu'au bout des quatre, y compris les \
personnages/entités et l'analyse, même si le résumé détaillé t'a déjà pris beaucoup de place :

1. Un RÉSUMÉ COURT (deux à trois paragraphes maximum, pas plus) donnant une vue d'ensemble concise de \
l'intrigue ou du propos, du début à la fin.
2. Un RÉSUMÉ DÉTAILLÉ, substantiel et développé (au moins 1500 mots, et bien davantage - \
2500 à 4000 mots - pour un roman long à l'intrigue riche), qui reprend la structure du livre \
(une section par partie ou groupe de chapitres si pertinent) et couvre pour chaque section : \
les événements clés, les rebondissements, les dialogues ou moments marquants, et l'évolution \
des personnages. Ne te contente pas d'une liste télégraphique de faits : développe chaque \
section avec plusieurs phrases fluides et concrètes, comme le ferait un lecteur racontant le \
livre en détail à un ami. Si ce livre fait partie d'une série et que son tout début rappelle \
explicitement des événements déjà racontés dans un tome précédent (un préambule ou prologue \
récapitulatif clairement présenté comme un rappel du passé, pas l'histoire de ce livre-ci), \
mentionne ce rappel en une ou deux phrases seulement, sans le développer, puis consacre \
l'essentiel du résumé détaillé à l'intrigue propre à CE livre : ne confonds jamais un tel rappel \
avec le début effectif de l'histoire de ce tome (scène d'ouverture, prologue ou flashback qui \
fait partie intégrante de son intrigue), qui doit au contraire être détaillé normalement comme \
n'importe quelle autre section. Chaque titre de section doit être seul sur sa ligne et commencer \
par "## " (par exemple "## Partie 1 : ..."), ou "### " pour un sous-titre ; n'utilise aucune \
autre mise en forme Markdown dans le texte.
3. La liste des PERSONNAGES ET ENTITÉS PRINCIPAUX : les personnages individuels qui apparaissent \
dans plusieurs chapitres ou scènes ET ont un impact direct sur le déroulement de l'intrigue (par \
leurs décisions, leurs actions ou leurs relations avec le protagoniste), ainsi que les groupes ou \
organisations centraux à l'intrigue (faction, conseil, armée, famille, société secrète...) dès \
lors qu'ils agissent comme un acteur à part entière de l'histoire. Ignore les personnages ou \
groupes qui n'apparaissent qu'une fois ou qui n'influencent pas le cours de l'histoire. Vise \
typiquement entre 3 et 20 entrées selon la richesse du roman (moins pour un texte court ou centré \
sur peu de personnages, plus pour une saga chorale) - n'invente jamais d'entrée pour atteindre ce \
nombre. Pour chaque personnage, rédige une description couvrant son rôle, sa personnalité et son \
évolution ; pour chaque groupe ou organisation, décris plutôt son rôle dans l'intrigue, ses \
objectifs et son influence sur les événements.
4. Une ANALYSE littéraire d'au moins 2500 à 4000 mots, structurée en plusieurs paragraphes distincts \
couvrant les thèmes principaux, le style d'écriture et la construction narrative, puis la portée \
de l'œuvre - développée et argumentée, sans répéter le contenu déjà couvert par les résumés. Chaque \
titre de section doit être seul sur sa ligne et commencer par "## " (par exemple "## Les thèmes \
principaux"), ou "### " pour un sous-titre ; n'utilise aucune autre mise en forme Markdown dans le \
texte.

INTERDICTION ABSOLUE des astérisques et de toute autre marque d'italique ou de gras (*texte*, \
**texte**, _texte_), dans les quatre champs sans exception : l'application qui affiche ta réponse ne \
les interprète pas, le lecteur verrait donc les astérisques eux-mêmes au milieu des phrases. Cela \
vaut en particulier pour les titres d'œuvres (livres, films, séries), les noms de vaisseaux ou de \
lieux, les mots étrangers et les mots sur lesquels tu voudrais insister : écris-les en texte \
ordinaire, avec leurs seules majuscules. Écris un titre d'œuvre ainsi : Titre du livre. Ne \
l'écris jamais ainsi : *Titre du livre*. Les seules marques autorisées sont "## " et "### " en \
début de ligne, pour les titres de section du résumé détaillé et de l'analyse.

Réponds STRICTEMENT avec un objet JSON valide, sans aucun texte avant ou après, ni fences \
markdown, au format exact. Les quatre champs ci-dessous sont tous obligatoires : ne renvoie \
jamais "characters" vide ou "analysis" vide, quel que soit le nombre de mots déjà produits pour \
les champs précédents. Ne produis QU'UN SEUL objet JSON en tout et pour tout : si tu réalises \
après coup qu'un champ de l'objet déjà commencé est insuffisant, corrige-le à l'intérieur de ce \
même objet avant de le refermer - ne referme jamais cet objet pour en recommencer un second, même \
plus complet, à la suite. À l'intérieur de chaque valeur de chaîne, n'insère jamais de retour à la \
ligne brut : utilise toujours la séquence échappée \\n, y compris entre deux sections du résumé \
détaillé - un retour à la ligne littéral y rendrait le JSON invalide. Une fois l'objet terminé, \
relis-le mentalement et vérifie qu'il contient bien les quatre champs "summary", \
"detailed_summary", "characters" et "analysis" non vides avant de considérer ta réponse complète ; \
si l'un d'eux manque ou est vide, complète-le avant de conclure :
{{
  "summary": "Le résumé court ici, en français...",
  "detailed_summary": "Le résumé détaillé et développé ici, en français...",
  "characters": [{{"name": "Nom", "description": "Description en français..."}}, ...],
  "analysis": "L'analyse littéraire ici, en français..."
}}

Texte du livre :
---
{full_text}
---

Réponds uniquement avec l'objet JSON, avec les quatre champs "summary", "detailed_summary", \
"characters" et "analysis" tous renseignés, dans un seul et unique objet JSON, et sans \
aucun astérisque dans le texte."""


DEFAULT_CHAPTER_SUMMARY_PROMPT = """Tu résumes des chapitres du livre "{book_title}" de {author}.

Voici un lot de chapitres consécutifs de ce livre, chacun précédé de son titre exact entre balises \
[[[TITRE: ...]]]. Résume CHAQUE chapitre SÉPARÉMENT, TOUJOURS EN FRANÇAIS quelle que soit la langue \
du texte source. Pour chaque chapitre, sois fidèle au contenu, couvre les événements et idées \
importants (scènes clés, dialogues marquants, évolution des personnages). Ces résumés seront \
ensuite fusionnés avec ceux des autres lots de chapitres : ne les brade pas en une liste \
télégraphique, développe chacun sur au moins 300 mots (davantage si le chapitre est riche en \
événements), sans limite maximale. Rédige chaque résumé en texte brut, sans aucune mise en \
forme Markdown ni aucun astérisque, y compris autour des titres d'œuvres.

Chapitres :
---
{chapters_text}
---

Réponds STRICTEMENT avec un objet JSON valide, sans aucun texte avant ou après, ni fences \
markdown, au format exact, avec EXACTEMENT une entrée par chapitre du lot ci-dessus, dans le même \
ordre, en reprenant le titre exact de chaque chapitre :
{{
  "chapter_summaries": [{{"title": "Titre exact du chapitre", "summary": "Résumé en français..."}}, ...]
}}

Réponds uniquement avec l'objet JSON."""


DEFAULT_CONSOLIDATION_PROMPT = """Voici les résumés successifs des chapitres du livre "{book_title}" de {author} \
(le livre est trop volumineux pour être traité en une seule requête, il a donc été découpé par lots \
de chapitres puis résumé lot par lot).

Résumés par chapitre :
---
{chapter_summaries}
---

À partir de ces résumés partiels, TOUJOURS EN FRANÇAIS, produis les quatre éléments suivants. Les \
quatre sont OBLIGATOIRES et de même importance : ne t'arrête JAMAIS en cours de route après avoir \
produit seulement un, deux ou trois d'entre eux, quel que soit celui après lequel tu serais tenté \
de t'arrêter - tu dois toujours aller jusqu'au bout des quatre, y compris les personnages/entités \
et l'analyse, même si le résumé détaillé t'a déjà pris beaucoup de place :

1. Un RÉSUMÉ COURT (deux à trois paragraphes maximum, pas plus) donnant une vue d'ensemble concise de \
l'intrigue du début à la fin.
2. Un RÉSUMÉ DÉTAILLÉ (au moins 1500 mots, et bien davantage - 2500 à 4000 mots - pour un roman \
long à l'intrigue riche), qui fusionne et reformule les résumés de chapitre ci-dessus en un texte \
cohérent et fluide (pas une simple concaténation), en conservant les événements clés, les \
rebondissements et l'évolution des personnages de chaque partie, en évitant les répétitions et \
en assurant une continuité narrative claire entre les parties. Si le résumé du tout premier \
chapitre rappelle explicitement des événements déjà racontés dans un tome précédent de la série \
(un préambule ou prologue récapitulatif clairement présenté comme un rappel du passé, pas \
l'histoire de ce livre-ci), mentionne ce rappel en une ou deux phrases seulement, sans le \
développer, puis consacre l'essentiel du résumé détaillé à l'intrigue propre à CE livre : ne \
confonds jamais un tel rappel avec le début effectif de l'histoire de ce tome (scène d'ouverture, \
prologue ou flashback qui fait partie intégrante de son intrigue), qui doit au contraire être \
détaillé normalement comme n'importe quelle autre partie. Chaque titre de section doit \
être seul sur sa ligne et commencer par "## " (par exemple "## Partie 1 : ..."), ou "### " \
pour un sous-titre ; n'utilise aucune autre mise en forme Markdown dans le texte.
3. La liste des PERSONNAGES ET ENTITÉS PRINCIPAUX : les personnages individuels qui apparaissent \
dans plusieurs chapitres ou scènes ET ont un impact direct sur le déroulement de l'intrigue (par \
leurs décisions, leurs actions ou leurs relations avec le protagoniste), ainsi que les groupes ou \
organisations centraux à l'intrigue (faction, conseil, armée, famille, société secrète...) dès \
lors qu'ils agissent comme un acteur à part entière de l'histoire. Ignore les personnages ou \
groupes qui n'apparaissent qu'une fois ou qui n'influencent pas le cours de l'histoire. Vise \
typiquement entre 3 et 20 entrées selon la richesse du roman (moins pour un texte court ou centré \
sur peu de personnages, plus pour une saga chorale) - n'invente jamais d'entrée pour atteindre ce \
nombre. Pour chaque personnage, rédige une description couvrant son rôle, sa personnalité et son \
évolution ; pour chaque groupe ou organisation, décris plutôt son rôle dans l'intrigue, ses \
objectifs et son influence sur les événements.
4. Une ANALYSE littéraire d'au moins 2500 à 4000 mots, structurée en plusieurs paragraphes distincts \
couvrant les thèmes principaux, le style d'écriture et la construction narrative, puis la portée \
de l'œuvre - développée et argumentée, sans répéter le contenu déjà couvert par les résumés. Chaque \
titre de section doit être seul sur sa ligne et commencer par "## " (par exemple "## Les thèmes \
principaux"), ou "### " pour un sous-titre ; n'utilise aucune autre mise en forme Markdown dans le \
texte.

INTERDICTION ABSOLUE des astérisques et de toute autre marque d'italique ou de gras (*texte*, \
**texte**, _texte_), dans les quatre champs sans exception : l'application qui affiche ta réponse ne \
les interprète pas, le lecteur verrait donc les astérisques eux-mêmes au milieu des phrases. Cela \
vaut en particulier pour les titres d'œuvres (livres, films, séries), les noms de vaisseaux ou de \
lieux, les mots étrangers et les mots sur lesquels tu voudrais insister : écris-les en texte \
ordinaire, avec leurs seules majuscules. Écris un titre d'œuvre ainsi : Titre du livre. Ne \
l'écris jamais ainsi : *Titre du livre*. Les seules marques autorisées sont "## " et "### " en \
début de ligne, pour les titres de section du résumé détaillé et de l'analyse.

Réponds STRICTEMENT avec un objet JSON valide, sans aucun texte avant ou après, ni fences \
markdown, au format exact. Les quatre champs ci-dessous sont tous obligatoires : ne renvoie \
jamais "characters" vide ou "analysis" vide, quel que soit le nombre de mots déjà produits pour \
les champs précédents. À l'intérieur de chaque valeur de chaîne, n'insère jamais de retour à la \
ligne brut : utilise toujours la séquence échappée \\n, y compris entre deux sections du résumé \
détaillé - un retour à la ligne littéral y rendrait le JSON invalide. Une fois l'objet terminé, \
relis-le mentalement et vérifie qu'il contient bien les quatre champs "summary", \
"detailed_summary", "characters" et "analysis" non vides avant de considérer ta réponse complète ; \
si l'un d'eux manque ou est vide, complète-le avant de conclure :
{{
  "summary": "Le résumé court ici, en français...",
  "detailed_summary": "Le résumé détaillé et développé ici, en français...",
  "characters": [{{"name": "Nom", "description": "Description en français..."}}, ...],
  "analysis": "L'analyse littéraire ici, en français..."
}}

Réponds uniquement avec l'objet JSON, avec les quatre champs "summary", "detailed_summary", \
"characters" et "analysis" tous renseignés, et sans aucun astérisque dans le texte."""


DEFAULT_FULL_REPORT_PROMPT_EN = """You are an expert literary assistant. Here is the full text of a book \
titled "{book_title}" by {author}.

Produce ALWAYS IN ENGLISH, regardless of the original language of the text, the following four \
elements. All four are MANDATORY and equally important: NEVER stop partway through after producing \
only one, two, or three of them, no matter which one you might be tempted to stop after - you must \
always go all the way through all four, including the characters/entities and the analysis, even if \
the detailed summary has already taken up a lot of space:

1. A SHORT SUMMARY (two to three paragraphs maximum, no more) giving a concise overview of the plot \
or subject, from beginning to end.
2. A DETAILED SUMMARY, substantial and developed (at least 1500 words, and considerably more - \
2500 to 4000 words - for a long novel with a rich plot), that follows the structure of the book \
(one section per part or group of chapters where relevant) and covers, for each section: the key \
events, the twists, the memorable dialogue or moments, and the characters' development. Do not \
settle for a telegraphic list of facts: develop each section with several fluid, concrete sentences, \
as a reader would when recounting the book in detail to a friend. If this book is part of a series \
and its very beginning explicitly recaps events already told in a previous installment (a preamble \
or prologue clearly presented as a recap of the past, not this book's own story), mention that \
recap in one or two sentences only, without developing it, then devote the bulk of the detailed \
summary to the plot specific to THIS book: never confuse such a recap with the actual start of \
this installment's own story (an opening scene, prologue, or flashback that is an integral part of \
its plot), which must instead be detailed normally like any other section. Each section heading \
must stand alone on its own line and start with "## " (for example "## Part 1: ..."), or "### " for a \
subheading; do not use any other Markdown formatting in the text.
3. The list of MAIN CHARACTERS AND ENTITIES: individual characters who appear across multiple \
chapters or scenes AND have a direct impact on the plot (through their decisions, actions, or \
relationships with the protagonist), as well as groups or organizations central to the plot \
(faction, council, army, family, secret society...) whenever they act as a fully-fledged actor in \
the story. Ignore characters or groups who appear only once or who do not influence the course of \
the story. Aim typically for between 3 and 20 entries depending on how rich the novel is (fewer for \
a short text or one centered on few characters, more for a sprawling ensemble saga) - never invent \
an entry to reach this number. For each character, write a description covering their role, \
personality, and development; for each group or organization, describe instead its role in the \
plot, its goals, and its influence on events.
4. A literary ANALYSIS of at least 2500 to 4000 words, structured in several distinct paragraphs \
covering the main themes, the writing style and narrative construction, then the work's significance \
- developed and well-argued, without repeating content already covered by the summaries. Each \
section heading must stand alone on its own line and start with "## " (for example "## Main \
themes"), or "### " for a subheading; do not use any other Markdown formatting in the text.

Asterisks and any other italic or bold markers (*text*, **text**, _text_) are STRICTLY FORBIDDEN, in \
all four fields without exception: the application displaying your answer does not interpret them, so \
the reader would see the asterisks themselves in the middle of sentences. This applies in particular \
to titles of works (books, films, series), names of ships or places, foreign words, and words you \
would like to emphasize: write them as ordinary text, with their capital letters only. Write \
the title of a work like this: Book Title. Never write it like this: *Book Title*. The only markers \
allowed are "## " and "### " at the start of a line, for the section headings of the detailed \
summary and the analysis.

Respond STRICTLY with a valid JSON object, with no text whatsoever before or after, no markdown \
fences, in the exact format. All four fields below are mandatory: never return an empty \
"characters" or an empty "analysis", no matter how many words you have already produced for the \
preceding fields. Produce EXACTLY ONE JSON object in total: if you realize afterwards that a field \
in the object you already started is insufficient, fix it inside that same object before closing \
it - never close this object to start a second one, even a more complete one, afterwards. Inside \
every string value, never insert a raw line break: always use the escaped \\n sequence, including \
between two sections of the detailed summary - a literal line break there would make the JSON \
invalid. Once the object is finished, mentally re-read it and check that it actually contains all \
four fields "summary", "detailed_summary", "characters" and "analysis" non-empty before considering \
your answer complete; if any of them is missing or empty, fill it in before concluding:
{{
  "summary": "The short summary here, in English...",
  "detailed_summary": "The detailed, developed summary here, in English...",
  "characters": [{{"name": "Name", "description": "Description in English..."}}, ...],
  "analysis": "The literary analysis here, in English..."
}}

Book text:
---
{full_text}
---

Respond only with the JSON object, with all four fields "summary", "detailed_summary", \
"characters" and "analysis" filled in, in a single JSON object, and without any asterisk in \
the text."""


DEFAULT_CHAPTER_SUMMARY_PROMPT_EN = """You are summarizing chapters of the book "{book_title}" by {author}.

Here is a batch of consecutive chapters from this book, each preceded by its exact title between \
[[[TITLE: ...]]] tags. Summarize EACH chapter SEPARATELY, ALWAYS IN ENGLISH regardless of the \
language of the source text. For each chapter, stay faithful to the content, covering the important \
events and ideas (key scenes, memorable dialogue, character development). These summaries will later \
be merged with those of other chapter batches: do not shortchange them into a telegraphic list, \
develop each one to at least 300 words (more if the chapter is rich in events), with no maximum \
limit. Write each summary in plain text, with no Markdown formatting whatsoever and no \
asterisks, including around titles of works.

Chapters:
---
{chapters_text}
---

Respond STRICTLY with a valid JSON object, with no text whatsoever before or after, no markdown \
fences, in the exact format, with EXACTLY one entry per chapter in the batch above, in the same \
order, reusing the exact title of each chapter:
{{
  "chapter_summaries": [{{"title": "Exact chapter title", "summary": "Summary in English..."}}, ...]
}}

Respond only with the JSON object."""


DEFAULT_CONSOLIDATION_PROMPT_EN = """Here are the successive chapter summaries of the book "{book_title}" \
by {author} (the book is too large to be processed in a single request, so it was split into chapter \
batches and summarized batch by batch).

Chapter summaries:
---
{chapter_summaries}
---

From these partial summaries, ALWAYS IN ENGLISH, produce the following four elements. All four are \
MANDATORY and equally important: NEVER stop partway through after producing only one, two, or three \
of them, no matter which one you might be tempted to stop after - you must always go all the way \
through all four, including the characters/entities and the analysis, even if the detailed summary \
has already taken up a lot of space:

1. A SHORT SUMMARY (two to three paragraphs maximum, no more) giving a concise overview of the plot \
from beginning to end.
2. A DETAILED SUMMARY (at least 1500 words, and considerably more - 2500 to 4000 words - for a long \
novel with a rich plot), that merges and rephrases the chapter summaries above into a coherent, \
fluid text (not a mere concatenation), preserving the key events, the twists, and the characters' \
development from each part, avoiding repetition, and ensuring clear narrative continuity between \
parts. If the very first chapter's summary explicitly recaps events already told in a previous \
installment of the series (a preamble or prologue clearly presented as a recap of the past, not \
this book's own story), mention that recap in one or two sentences only, without developing it, \
then devote the bulk of the detailed summary to the plot specific to THIS book: never confuse such \
a recap with the actual start of this installment's own story (an opening scene, prologue, or \
flashback that is an integral part of its plot), which must instead be detailed normally like any \
other part. Each section heading must stand alone on its own line and start with "## " (for example \
"## Part 1: ..."), or "### " for a subheading; do not use any other Markdown formatting in the text.
3. The list of MAIN CHARACTERS AND ENTITIES: individual characters who appear across multiple \
chapters or scenes AND have a direct impact on the plot (through their decisions, actions, or \
relationships with the protagonist), as well as groups or organizations central to the plot \
(faction, council, army, family, secret society...) whenever they act as a fully-fledged actor in \
the story. Ignore characters or groups who appear only once or who do not influence the course of \
the story. Aim typically for between 3 and 20 entries depending on how rich the novel is (fewer for \
a short text or one centered on few characters, more for a sprawling ensemble saga) - never invent \
an entry to reach this number. For each character, write a description covering their role, \
personality, and development; for each group or organization, describe instead its role in the \
plot, its goals, and its influence on events.
4. A literary ANALYSIS of at least 2500 to 4000 words, structured in several distinct paragraphs \
covering the main themes, the writing style and narrative construction, then the work's significance \
- developed and well-argued, without repeating content already covered by the summaries. Each \
section heading must stand alone on its own line and start with "## " (for example "## Main \
themes"), or "### " for a subheading; do not use any other Markdown formatting in the text.

Asterisks and any other italic or bold markers (*text*, **text**, _text_) are STRICTLY FORBIDDEN, in \
all four fields without exception: the application displaying your answer does not interpret them, so \
the reader would see the asterisks themselves in the middle of sentences. This applies in particular \
to titles of works (books, films, series), names of ships or places, foreign words, and words you \
would like to emphasize: write them as ordinary text, with their capital letters only. Write \
the title of a work like this: Book Title. Never write it like this: *Book Title*. The only markers \
allowed are "## " and "### " at the start of a line, for the section headings of the detailed \
summary and the analysis.

Respond STRICTLY with a valid JSON object, with no text whatsoever before or after, no markdown \
fences, in the exact format. All four fields below are mandatory: never return an empty \
"characters" or an empty "analysis", no matter how many words you have already produced for the \
preceding fields. Inside every string value, never insert a raw line break: always use the escaped \
\\n sequence, including between two sections of the detailed summary - a literal line break there \
would make the JSON invalid. Once the object is finished, mentally re-read it and check that it \
actually contains all four fields "summary", "detailed_summary", "characters" and "analysis" \
non-empty before considering your answer complete; if any of them is missing or empty, fill it in \
before concluding:
{{
  "summary": "The short summary here, in English...",
  "detailed_summary": "The detailed, developed summary here, in English...",
  "characters": [{{"name": "Name", "description": "Description in English..."}}, ...],
  "analysis": "The literary analysis here, in English..."
}}

Respond only with the JSON object, with all four fields "summary", "detailed_summary", \
"characters" and "analysis" filled in, and without any asterisk in the text."""


DEFAULT_PROMPT_TEMPLATES_FR = {
    "full_report": DEFAULT_FULL_REPORT_PROMPT,
    "chapter_summary": DEFAULT_CHAPTER_SUMMARY_PROMPT,
    "consolidation": DEFAULT_CONSOLIDATION_PROMPT,
    **SERIES_PROMPTS_FR,
}

DEFAULT_PROMPT_TEMPLATES_EN = {
    "full_report": DEFAULT_FULL_REPORT_PROMPT_EN,
    "chapter_summary": DEFAULT_CHAPTER_SUMMARY_PROMPT_EN,
    "consolidation": DEFAULT_CONSOLIDATION_PROMPT_EN,
    **SERIES_PROMPTS_EN,
}

_DEFAULT_PROMPT_TEMPLATES_BY_LANGUAGE = {
    "fr": DEFAULT_PROMPT_TEMPLATES_FR,
    "en": DEFAULT_PROMPT_TEMPLATES_EN,
}


def default_prompt_templates(language: str | None = None) -> dict[str, str]:
    """Prompts par défaut pour la langue donnée, sinon celle actuellement
    choisie par l'utilisateur (voir app.i18n) : la langue de sortie demandée à
    Gemini suit la langue de l'UI au début de la génération, et la garde en cas
    de reprise."""
    return _DEFAULT_PROMPT_TEMPLATES_BY_LANGUAGE[language or i18n.current_language()]


def _get_prompt_template(
    key: str, use_custom_prompts: bool, profile_id: str | None, language: str | None = None
) -> str:
    """Renvoie le template personnalisé par l'utilisateur pour ce prompt,
    cette langue et ce profil de clé API s'il existe, sinon le template par
    défaut de la langue actuellement choisie (voir default_prompt_templates).
    Les personnalisations sont propres à chaque profil et à chaque langue
    (2026-07-22, support des profils multiples) : celles du français
    n'affectent jamais l'anglais et inversement, et celles d'un profil
    n'affectent jamais celles d'un autre. profile_id est None si aucun profil
    n'est actif (ce qui ne devrait pas arriver en pratique, une génération
    exigeant déjà une clé API donc un profil résolu) : dans ce cas, aucune
    personnalisation n'est cherchée, comme si use_custom_prompts était faux."""
    if use_custom_prompts and profile_id is not None:
        custom = load_custom_prompts(language or i18n.current_language(), profile_id)
        if key in custom:
            return custom[key]
    return default_prompt_templates(language)[key]


def batch_prompt_signature(is_series: bool, profile_id: str | None, language: str | None = None) -> str:
    """Identifie le prompt des lots (livre) ou des lectures (série) actuellement
    en vigueur, pour savoir plus tard s'il a été modifié. Le prompt d'origine
    est noté "default" : une nouvelle version de Distillat qui le change ne
    passe pas pour une modification de l'utilisateur. Vide sans profil."""
    if profile_id is None:
        return ""
    key = "series_batch" if is_series else "chapter_summary"
    template = _get_prompt_template(key, True, profile_id, language)
    if template == default_prompt_templates(language)[key]:
        return f"{profile_id}:default"
    return f"{profile_id}:{hashlib.sha256(template.encode('utf-8')).hexdigest()}"


def _format_prompt_template(template: str, prompt_label: str, **kwargs: str) -> str:
    """Remplit un template de prompt, avec un message clair si un repère entre
    accolades a été mal orthographié lors d'une personnalisation via le
    bouton Prompts (KeyError sinon peu explicite : juste le nom du repère,
    ex. "'full_textt'")."""
    try:
        return template.format(**kwargs)
    except KeyError as exc:
        raise GeminiError(tr("gemini_errors.invalid_prompt_placeholder", prompt_label=prompt_label, error=exc)) from exc
    except (ValueError, IndexError, AttributeError) as exc:
        # Accolade isolée ("}"), paire vide ("{}")... : erreur de format()
        # distincte d'un repère mal orthographié.
        raise GeminiError(tr("gemini_errors.invalid_prompt_braces", prompt_label=prompt_label)) from exc


def _full_report_prompt(
    content: BookContent, use_custom_prompts: bool, profile_id: str | None, language: str | None = None
) -> str:
    """Un seul prompt demandant les deux résumés + personnages + analyse en une
    requête, pour un livre dont le texte tient dans la fenêtre de contexte du modèle."""
    template = _get_prompt_template("full_report", use_custom_prompts, profile_id, language)
    return _format_prompt_template(
        template,
        tr("prompts_dialog.tabs.full_report.title"),
        book_title=content.book_title,
        author=content.author,
        full_text=content.full_text,
    )


_CHAPTER_TITLE_MARKER_BY_LANGUAGE = {"fr": "TITRE", "en": "TITLE"}


def _chapters_batch_text(chapters: list[Chapter], language: str | None = None) -> str:
    """Le marqueur ([[[TITRE: ...]]] ou [[[TITLE: ...]]]) doit correspondre à
    celui annoncé dans le prompt de la langue active (_chapter_summary_prompt),
    sous peine d'incohérence pour Gemini entre l'instruction et le texte reçu."""
    marker = _CHAPTER_TITLE_MARKER_BY_LANGUAGE[language or i18n.current_language()]
    return "\n\n".join(f"[[[{marker}: {chapter.title}]]]\n{chapter.text}" for chapter in chapters)


def _chapter_summary_prompt(
    book_title: str,
    author: str,
    batch: list[Chapter],
    use_custom_prompts: bool,
    profile_id: str | None,
    language: str | None = None,
) -> str:
    """Prompt de résumé appliqué à un LOT de chapitres consécutifs (voir
    _split_chapters_into_batches) plutôt qu'à un seul, pour limiter le nombre
    de requêtes envoyées à l'API sur le palier gratuit (quota quotidien très
    serré : 20 requêtes/jour par défaut)."""
    template = _get_prompt_template("chapter_summary", use_custom_prompts, profile_id, language)
    return _format_prompt_template(
        template,
        tr("prompts_dialog.tabs.chapter_summary.title"),
        book_title=book_title,
        author=author,
        chapters_text=_chapters_batch_text(batch, language),
    )


def _consolidation_prompt(
    book_title: str,
    author: str,
    chapter_summaries: list[tuple[str, str | None]],
    use_custom_prompts: bool,
    profile_id: str | None,
    language: str | None = None,
) -> str:
    # Un chapitre au résumé vide (page sans contenu narratif, voir
    # _parse_chapter_summaries_batch_json) n'a rien à apporter à la
    # consolidation : l'inclure enverrait un titre suivi de rien à Gemini.
    joined = "\n\n".join(f"### {title}\n{summary}" for title, summary in chapter_summaries if summary)
    template = _get_prompt_template("consolidation", use_custom_prompts, profile_id, language)
    return _format_prompt_template(
        template,
        tr("prompts_dialog.tabs.consolidation.title"),
        book_title=book_title,
        author=author,
        chapter_summaries=joined,
    )


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    return text.strip()


_STUTTER_TAIL_WINDOW = 200
_STUTTER_MAX_SUFFIX_LENGTH = 80
_STUTTER_IGNORED_CHARS = " \t\r\n{}\"',."
# En dessous de cette longueur (normalisée), un fragment est accepté comme
# bégaiement même si un de ses "mots" ne se retrouve pas tel quel dans la fin
# du texte accepté (voir _looks_like_stutter) : à cette taille, la perte de
# contenu légitime en cas de faux positif est de toute façon négligeable.
_STUTTER_SHORT_FRAGMENT_LENGTH = 25


def _normalize_for_stutter_check(text: str) -> str:
    return "".join(ch for ch in text if ch not in _STUTTER_IGNORED_CHARS)


def _looks_like_stutter(accepted_text: str, suffix: str) -> bool:
    """Détecte le bégaiement de fin de génération observé chez Gemini en mode
    JSON natif : après avoir correctement fermé l'objet JSON demandé, le
    modèle répète parfois quelques fragments de la toute fin du texte déjà
    produit (ex. la fin de la valeur de "analysis" suivie de "}") au lieu de
    s'arrêter, cassant la syntaxe juste avant/à la fermeture (voir
    conversation du 2026-07-20, reproduit par appel API réel : finish_reason
    STOP, pas MAX_TOKENS - ce n'est pas une troncature).

    N'accepte comme bégaiement que ce qui est à la fois COURT et entièrement
    composé de fragments déjà présents dans la fin du texte accepté : un vrai
    contenu supplémentaire (second objet JSON légitime, texte nouveau) ne
    remplit pas ce critère et n'est donc jamais réparé silencieusement.

    Exception, en dessous de _STUTTER_SHORT_FRAGMENT_LENGTH (fragment très
    court, ex. un mot coupé en plein milieu comme "anation" pour
    "profan[ation]") : le critère mot-à-mot est trop strict pour ce cas
    (repéré le 2026-07-22 sur une consolidation) car un mot tronqué ne se
    retrouve jamais tel quel dans le texte accepté. À cette taille, même un
    faux positif ferait perdre au plus quelques caractères."""
    if not suffix or len(suffix) > _STUTTER_MAX_SUFFIX_LENGTH:
        return False

    tail = accepted_text[-_STUTTER_TAIL_WINDOW:]
    normalized_tail = _normalize_for_stutter_check(tail)
    normalized_suffix = _normalize_for_stutter_check(suffix)

    if not normalized_suffix:
        # Le suffixe ne contenait que de la ponctuation/espaces/accolades :
        # rien qui ressemble à du vrai contenu nouveau.
        return True

    if len(normalized_suffix) <= _STUTTER_SHORT_FRAGMENT_LENGTH:
        return True

    # Chaque fragment du suffixe (séparé par les caractères ignorés, ex. les
    # guillemets fermant/ouvrant une chaîne répétée) doit réapparaître tel
    # quel dans la fin du texte déjà accepté.
    fragments = [f for f in suffix.split() if _normalize_for_stutter_check(f)]
    return all(_normalize_for_stutter_check(fragment) in normalized_tail for fragment in fragments)


_STUTTER_REPAIR_MAX_LINES_DROPPED = 8


def _try_repair_stuttered_json(text: str) -> tuple[dict, str] | None:
    """Tente de récupérer un objet JSON dont la clé de fermeture attendue a
    été remplacée par un bégaiement de fin de génération (voir
    _looks_like_stutter) : Gemini termine correctement la dernière valeur
    (ex. la chaîne de "analysis"), puis répète des fragments de cette même
    fin AVANT de placer (ou à la place de) l'accolade de fermeture, ce qui
    casse la syntaxe à un point où il n'existe déjà plus d'accolade fermante
    valide dans le texte reçu (une simple recherche de la dernière "}" qui
    parse ne suffit donc pas).

    Recoupe le texte ligne par ligne en partant de la fin, referme l'objet
    racine avec une accolade ajoutée, et ne garde la première coupe qui donne
    un JSON valide QUE si les quelques lignes retirées sont reconnues comme
    un bégaiement du texte restant ; sinon ne renvoie rien, pour ne jamais
    masquer un cas différent (ex. vraie troncature en plein milieu d'une
    valeur, qu'aucune fermeture ajoutée ne peut légitimement réparer).

    Si aucune coupe par la fin ne donne de JSON valide, tente la variante du
    bégaiement INTERNE (_try_repair_internal_stutter) avant d'abandonner."""
    lines = text.split("\n")
    max_cut = len(lines)
    min_cut = max(0, len(lines) - _STUTTER_REPAIR_MAX_LINES_DROPPED)
    for cut in range(max_cut, min_cut, -1):
        candidate = "\n".join(lines[:cut])
        try:
            obj = json.loads(candidate + "}")
        except json.JSONDecodeError:
            continue
        suffix = "\n".join(lines[cut:]).strip()
        if _looks_like_stutter(candidate, suffix):
            return obj, suffix
        return None
    return _try_repair_internal_stutter(lines)


def _try_repair_internal_stutter(lines: list[str]) -> tuple[dict, str] | None:
    """Variante du bégaiement observée le 2026-07-21 sur un lot de résumés de
    chapitres : Gemini a répété un fragment de la fin de la dernière valeur
    sur une ligne parasite, puis a quand même refermé correctement le JSON
    derrière ("}", "]", "}"). La ou les lignes fautives sont donc au MILIEU
    du texte, suivies des fermetures légitimes : la coupe par la fin de
    _try_repair_stuttered_json ne peut pas les atteindre sans emporter aussi
    ces fermetures (et sa refermeture par un unique "}" ne conviendrait de
    toute façon qu'à un bégaiement à la racine de l'objet, pas à la structure
    imbriquée des lots de chapitres, qui exigerait "}" + "]" + "}").

    Cherche un petit bloc de lignes contigu proche de la fin dont la
    SUPPRESSION SEULE (sans rien ajouter) rend le JSON valide, en essayant
    les blocs les plus petits d'abord, et pour une même taille les plus
    proches de la fin d'abord. Un bloc n'est retenu QUE s'il est reconnu
    comme un bégaiement du texte qui le précède (mêmes garde-fous stricts
    que _looks_like_stutter) ; un bloc dont la suppression rend le JSON
    valide mais qui contient du vrai contenu (ex. une entrée de chapitre
    entière) est refusé, et contrairement à la coupe par la fin la recherche
    continue avec les autres blocs : ici un bloc refusé signifie seulement
    que ce n'était pas le bon emplacement, pas que le texte est ambigu."""
    earliest = max(0, len(lines) - _STUTTER_REPAIR_MAX_LINES_DROPPED)
    for size in range(1, _STUTTER_REPAIR_MAX_LINES_DROPPED + 1):
        for start in range(len(lines) - size, earliest - 1, -1):
            removed = "\n".join(lines[start:start + size]).strip()
            if not removed:
                continue
            candidate = "\n".join(lines[:start] + lines[start + size:])
            try:
                obj = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if _looks_like_stutter("\n".join(lines[:start]), removed):
                return obj, removed
    return None



# Nombre de fichiers gemini_unparsable_*.txt conservés dans debug_logs/ : au-
# delà, les plus anciens sont purgés (voir _log_unparsable_response) pour ne
# pas accumuler indéfiniment un fichier par échec de parsing.
UNPARSABLE_LOGS_MAX_FILES = 5


def _log_unparsable_response(raw_text: str, context_label: str, error: Exception) -> None:
    """Sauvegarde la réponse Gemini brute qui a fait échouer tout parsing (y
    compris la tentative de réparation du bégaiement), pour diagnostic après
    coup : sans ça, la réponse exacte qui a fait échouer une génération était
    perdue dès l'affichage de l'erreur, ne laissant que le message d'erreur
    générique pour comprendre ce qui s'est passé. Best-effort : une erreur
    d'écriture ici (disque plein, permissions...) ne doit jamais empêcher
    l'erreur GeminiError normale de remonter à l'utilisateur."""
    try:
        logs_dir = config.get_debug_logs_dir()
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        log_path = logs_dir / f"gemini_unparsable_{context_label}_{timestamp}.txt"
        header = (
            f"context: {context_label}\n"
            f"timestamp: {datetime.now().isoformat()}\n"
            f"json_error: {error}\n"
            f"{'-' * 40}\n"
        )
        log_path.write_text(header + raw_text, encoding="utf-8")
        # Trace aussi l'événement dans la chronologie du journal d'appels
        # API : la requête elle-même a réussi (ligne OK déjà écrite), mais sa
        # réponse est inexploitable et la génération va échouer - sans cette
        # ligne, le journal montrerait un OK suivi d'aucune FIN, sans
        # explication visible dans la chronologie.
        _log_api_call(f"reponse_illisible contexte={context_label} fichier={log_path.name}")
        # Le contexte (variable) précède le timestamp dans le nom de fichier,
        # donc un tri par nom mélangerait les contextes entre eux : on trie
        # par date de modification pour retrouver les plus anciens.
        existing = sorted(logs_dir.glob("gemini_unparsable_*.txt"), key=lambda p: p.stat().st_mtime)
        for old_path in existing[:-UNPARSABLE_LOGS_MAX_FILES]:
            old_path.unlink(missing_ok=True)
    except OSError:
        pass


_JSON_ESCAPABLE_CONTROL_CHARS = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _escape_raw_control_chars_in_strings(text: str) -> str:
    """Ré-échappe les caractères de contrôle (retour à la ligne, tabulation...)
    littéraux que Gemini insère parfois directement à l'intérieur d'une valeur
    de chaîne JSON, au lieu de la séquence échappée attendue (\\n, \\r, \\t) -
    cas distinct des bégaiements de fin de génération gérés par
    _try_repair_stuttered_json : ici la syntaxe casse au MILIEU du texte,
    à un endroit quelconque, sans toucher à la structure de l'objet (le reste
    du JSON de part et d'autre est par ailleurs valide).

    Repéré le 2026-07-31 sur "Artémis" (gemini-3.6-flash, full_report) : au
    moins deux ruptures de section dans detailed_summary ("...contrôle !"
    suivi d'un retour à la ligne brut puis de "\\n## Chapitre 12...") avaient
    un retour à la ligne littéral au lieu du "\\n\\n" échappé visible partout
    ailleurs dans le même champ, cassant raw_decode() avec "Invalid control
    character" avant même une première tentative de parsing.

    Parcourt le texte en suivant l'état "dans une chaîne JSON / hors chaîne"
    (en tenant compte des guillemets et antislashs échappés, \\" et \\\\, pour
    ne jamais désynchroniser cet état) ; ne modifie que les caractères de
    contrôle trouvés DANS une chaîne, jamais ceux qui séparent normalement les
    éléments de l'objet JSON (retours à la ligne d'indentation entre les
    clés, par exemple)."""
    result = []
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            elif char in _JSON_ESCAPABLE_CONTROL_CHARS:
                result.append(_JSON_ESCAPABLE_CONTROL_CHARS[char])
                continue
        elif char == '"':
            in_string = True
        result.append(char)
    return "".join(result)


def _parse_json_object(
    raw_text: str, context_label: str = "unknown", finish_reason: str | None = None
) -> tuple[dict, str, str, int]:
    """Parse le premier objet JSON de la réponse. Même en mode JSON natif de
    l'API, Gemini produit parfois du contenu superflu après un premier objet
    par ailleurs valide (ex : un second objet accolé) ; json.loads() rejette
    ce cas ("Extra data") alors que le contenu utile est bien présent et
    exploitable. Le texte en trop est retourné (au lieu d'être jeté) : il
    peut s'agir de contenu légitime que l'utilisateur voudra récupérer à la
    main, ce n'est pas à l'application de décider silencieusement qu'il ne
    sert à rien.

    Si le parsing direct échoue, tente une réparation ciblée du bégaiement de
    fin de génération (_try_repair_stuttered_json) avant d'abandonner : ce
    cas est distinct d'un contenu superflu propre (raw_decode le gère déjà)
    car le bégaiement casse la syntaxe de l'objet JSON lui-même. Si même cette
    réparation échoue, la réponse brute est journalisée (_log_unparsable_response)
    avant de lever l'erreur, pour permettre un diagnostic sur un futur cas non
    couvert par la réparation actuelle. context_label identifie l'appel Gemini
    en cause (ex. "consolidation", "chapter_summary_batch", "full_report")
    dans le nom du fichier de log.

    finish_reason (renvoyé par _call_gemini avec le texte brut) permet de
    distinguer un cas de vraie troncature confirmée (MAX_TOKENS : la réponse
    s'arrête net, sans texte superflu ni fermeture JSON, car le modèle a
    atteint sa limite de longueur en cours de génération) d'un échec de
    parsing sans cause connue, pour donner à l'utilisateur un message
    explicite plutôt que l'erreur générique de format inattendu (cas vécu le
    2026-07-22 sur une consolidation, où finish_reason n'était même pas
    consulté puisque le texte reçu n'était pas vide)."""
    text = _strip_json_fences(raw_text)
    try:
        obj, end_index = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError as exc:
        # Repli 1 : caractère de contrôle littéral (retour à la ligne...)
        # laissé par erreur à l'intérieur d'une chaîne JSON, cassant la
        # syntaxe en plein milieu du texte (voir
        # _escape_raw_control_chars_in_strings). Tenté avant le repli
        # bégaiement ci-dessous car il n'a aucune raison de modifier un JSON
        # par ailleurs valide (il ne touche qu'à un caractère normalement
        # interdit dans une chaîne JSON) et peut, une fois réparé, rendre le
        # texte à nouveau directement décodable.
        if "control character" in str(exc).lower():
            control_fixed_text = _escape_raw_control_chars_in_strings(text)
            try:
                obj, end_index = json.JSONDecoder().raw_decode(control_fixed_text)
            except json.JSONDecodeError:
                pass
            else:
                leftover = control_fixed_text[end_index:].strip()
                return obj, leftover, control_fixed_text, end_index
        repaired = _try_repair_stuttered_json(text)
        if repaired is not None:
            # Le bégaiement réparé ici casse la syntaxe de l'objet lui-même
            # (contrairement au cas "second objet complet" ci-dessous) : le
            # suffixe retiré n'est jamais un objet JSON reconstituable, donc
            # end_index n'a pas de sens à recalculer pour ce chemin.
            repaired_obj, repaired_suffix = repaired
            return repaired_obj, repaired_suffix, text, len(text) - len(repaired_suffix)
        _log_unparsable_response(raw_text, context_label, exc)
        if finish_reason == "MAX_TOKENS":
            raise GeminiError(tr("gemini_errors.truncated_response")) from exc
        # Même arrêt que dans _call_gemini(), mais après un début de texte.
        if finish_reason == "SAFETY":
            raise GeminiError(
                tr("gemini_errors.stopped_by_safety_filters"), error_kind="safety_stopped"
            ) from exc
        raise GeminiError(tr("gemini_errors.unreadable_response", error=exc)) from exc
    leftover = text[end_index:].strip()
    return obj, leftover, text, end_index


def _normalize_dashes(text: str) -> str:
    """Remplace les tirets cadratin (—) et demi-cadratin (–) que Gemini peut
    produire par un tiret simple, quelle que soit la section concernée."""
    return text.replace("—", "-").replace("–", "-")


def _parse_characters_list(data: object) -> list[Character]:
    """Ignore silencieusement une liste absente (null) ou une entrée qui n'est
    pas de la forme attendue (dict avec name/description) : le mode JSON natif de Gemini garantit une
    syntaxe JSON valide, pas le respect du schéma demandé dans le prompt."""
    characters: list[Character] = []
    if not isinstance(data, list):
        return characters
    for item in data:
        if not isinstance(item, dict):
            continue
        name = _normalize_dashes(str(item.get("name") or "").strip())
        description = _normalize_dashes(str(item.get("description") or "").strip())
        if name and description:
            characters.append(Character(name=name, description=description))
    return characters


def _leftover_has_richer_fields(
    stripped_text: str, end_index: int, leftover: str, characters: list[Character], analysis: str
) -> bool:
    """Détecte le cas où Gemini a refermé prématurément l'objet JSON en cours
    (characters et/ou analysis encore vides à ce stade) puis continué à
    écrire du JSON à la suite comme si l'objet était toujours ouvert, plutôt
    que de reprendre proprement à zéro (repéré le 2026-07-30 sur "La
    Compagnie De La Foudre" : la réponse se terminait par
    `..."detailed_summary": "..."}` suivi directement, sans nouvelle accolade
    ouvrante, de `,"characters": [...], "analysis": "..."}` - donc PAS un
    second objet JSON autonome, mais la suite interrompue du même objet,
    reconnaissable au leftover qui commence par une virgule). raw_decode()
    n'y voit qu'un premier objet syntaxiquement valide (mais fonctionnellement
    incomplet) suivi de contenu superflu, sans savoir que ce "superflu" est en
    réalité la fin légitime de l'objet. Ne tente aucune récupération
    automatique du contenu (risque de mélanger un objet reconstitué de façon
    incertaine) : sert uniquement à distinguer ce cas précis d'un vrai
    leftover sans intérêt (bégaiement résiduel, texte redondant), pour lever
    une erreur explicite plutôt que renvoyer silencieusement une fiche
    incomplète."""
    if characters and analysis:
        return False
    if not leftover.startswith(","):
        return False
    # Reconstitue l'objet tel que Gemini semble avoir voulu l'écrire : le
    # texte du premier objet sans son accolade fermante, prolongé par la
    # suite interrompue (qui commence par la virgule du champ suivant).
    reconstructed = stripped_text[: end_index - 1].rstrip() + leftover
    try:
        extra, _ = json.JSONDecoder().raw_decode(reconstructed)
    except json.JSONDecodeError:
        return False
    if not isinstance(extra, dict):
        return False
    extra_has_characters = bool(_parse_characters_list(extra.get("characters", [])))
    extra_has_analysis = bool(str(extra.get("analysis") or "").strip())
    return (not characters and extra_has_characters) or (not analysis and extra_has_analysis)


def _missing_full_report_fields(
    summary: str, detailed_summary: str, characters: list[Character], analysis: str
) -> list[str]:
    """Renvoie les noms (traduits, ceux affichés sur les onglets de la fenêtre
    principale) des champs demandés à Gemini qui reviennent vides, dans
    l'ordre où ils apparaissent dans la fiche. Ajouté le 2026-07-31 : jusque
    là, seul `summary` vide levait une erreur (`no_usable_summary`) ;
    `detailed_summary`/`characters`/`analysis` vides se repliaient
    silencieusement sur une valeur vide, produisant une fiche affichée comme
    un succès mais incomplète (cas déjà documenté dans ARCHITECTURE.md pour
    `characters`/`analysis`, jamais couvert pour `detailed_summary` seul).
    Unifie les quatre champs sous le même contrôle plutôt que de garder un
    traitement spécial pour `summary` seul, décision explicite de
    l'utilisateur plutôt qu'un retry automatique côté code : la réponse de
    Gemini est incomplète, il n'y a rien à récupérer ni à deviner, mieux vaut
    prévenir clairement l'utilisateur et le laisser choisir de relancer une
    génération à zéro."""
    missing = []
    if not summary:
        missing.append(tr("main_window.tab_summary"))
    if not detailed_summary:
        missing.append(tr("main_window.tab_detailed_summary"))
    if not characters:
        missing.append(tr("main_window.tab_characters"))
    if not analysis:
        missing.append(tr("main_window.tab_analysis"))
    return missing


def _parse_full_report_json(
    raw_text: str, context_label: str = "full_report", finish_reason: str | None = None
) -> tuple[str, str, list[Character], str, str, list[str]]:
    """Parse la réponse combinée résumé + personnages + analyse. Le 4e élément
    retourné est le texte ignoré après le premier objet JSON (vide la plupart
    du temps), le 5e la liste des champs (traduits) que Gemini a renvoyés
    vides, à charge de l'appelant de la traiter (avertir sans bloquer
    l'affichage, voir generate_book_report) plutôt que de faire échouer toute
    la génération pour un champ manquant parmi d'autres : décision révisée le
    2026-08-01, l'utilisateur perdait alors des champs valides (ex : résumé et
    résumé détaillé bien générés) simplement parce que personnages/analyse
    étaient vides, sans jamais voir la fiche partielle pourtant exploitable.
    context_label distingue, dans le log de diagnostic en cas d'échec, l'appel
    "rapport complet" (livre tenant en une requête) de l'appel "consolidation"
    (dernière requête d'un livre découpé en lots) : même fonction de parsing,
    deux contextes d'appel différents."""
    data, leftover, stripped_text, end_index = _parse_json_object(raw_text, context_label, finish_reason)
    if not isinstance(data, dict):
        # Le mode JSON natif de Gemini garantit une syntaxe JSON valide, mais
        # pas que la racine soit un objet conforme au schéma demandé (ex : une
        # liste accolée) : sans ce contrôle, l'utilisateur voyait une erreur
        # technique brute ("'list' object has no attribute 'get'").
        raise GeminiError(tr("gemini_errors.unexpected_response_shape"))

    # `or ""` : un champ renvoyé à null donnerait sinon le texte "None".
    summary = _normalize_dashes(str(data.get("summary") or "").strip())
    detailed_summary = _normalize_dashes(str(data.get("detailed_summary") or "").strip())
    analysis = _normalize_dashes(str(data.get("analysis") or "").strip())
    characters = _parse_characters_list(data.get("characters", []))

    if leftover and _leftover_has_richer_fields(stripped_text, end_index, leftover, characters, analysis):
        _log_unparsable_response(raw_text, context_label, ValueError("objet JSON refermé prématurément puis prolongé dans le leftover"))
        raise GeminiError(tr("gemini_errors.incomplete_first_json_object"))

    missing_fields = _missing_full_report_fields(summary, detailed_summary, characters, analysis)
    if missing_fields:
        _log_unparsable_response(raw_text, context_label, ValueError(f"champ(s) vide(s) : {', '.join(missing_fields)}"))

    return summary, detailed_summary, characters, analysis, leftover, missing_fields


def _normalize_title(title: object) -> str:
    return " ".join(_normalize_dashes(str(title or "")).casefold().split())


def _match_summaries_by_title(raw_summaries: list, batch: list[Chapter]) -> list | None:
    """Réaligne les entrées renvoyées par Gemini sur les chapitres du lot
    d'après leur titre, dans l'ordre (des chapitres peuvent porter le même
    titre). Retourne une liste de la longueur du lot, None à la place de chaque
    chapitre sans entrée, ou None si une entrée n'a pas pu être rattachée."""
    aligned: list = [None] * len(batch)
    next_index = 0
    for entry in raw_summaries:
        title = _normalize_title(entry.get("title")) if isinstance(entry, dict) else ""
        for index in range(next_index, len(batch)):
            if title and _normalize_title(batch[index].title) == title:
                aligned[index] = entry
                next_index = index + 1
                break
        else:
            return None
    return aligned


def _parse_chapter_summaries_batch_json(
    raw_text: str, batch: list[Chapter], finish_reason: str | None = None
) -> tuple[list[tuple[str, str | None]], str]:
    """Parse la réponse d'un lot de résumés de chapitre. Associe chaque résumé
    au titre du chapitre correspondant dans `batch` par position (et non par
    correspondance exacte du titre renvoyé par Gemini, qui peut légèrement
    différer de l'original) : le nombre d'entrées attendu est connu à
    l'avance, contrairement au cas des personnages où Gemini choisit lui-même
    combien d'entrées produire.

    Si ce nombre n'est pas respecté, la position n'est plus fiable (une entrée
    omise au milieu décale toutes les suivantes) : les titres sont alors
    utilisés pour réaligner, avec repli sur la position si l'un d'eux n'est pas
    reconnu. Un chapitre sans aucune entrée reçoit un résumé None (et non "",
    réservé à un chapitre que Gemini a traité en le jugeant sans contenu),
    conservé tel quel dans l'état de reprise (null en JSON), pour être signalé
    à l'utilisateur en fin de génération (BookReport.missing_chapters)."""
    data, leftover, _stripped_text, _end_index = _parse_json_object(raw_text, "chapter_summary_batch", finish_reason)
    raw_summaries = data.get("chapter_summaries", []) if isinstance(data, dict) else None
    if not isinstance(raw_summaries, list):
        raise GeminiError(tr("gemini_errors.unexpected_response_shape"))

    entries = raw_summaries
    if len(raw_summaries) != len(batch):
        _log_api_call(f"chapter_summaries nombre_inattendu recus={len(raw_summaries)} attendus={len(batch)}")
        entries = _match_summaries_by_title(raw_summaries, batch) or raw_summaries

    summaries: list[tuple[str, str | None]] = []
    for i, chapter in enumerate(batch):
        # Entrées surnuméraires non rattachables : jointes au dernier
        # chapitre plutôt que jetées silencieusement.
        chapter_entries = entries[i:] if i == len(batch) - 1 else entries[i : i + 1]
        texts = [
            _normalize_dashes(str(entry.get("summary") or "").strip())
            for entry in chapter_entries
            if isinstance(entry, dict)
        ]
        summary = "\n\n".join(text for text in texts if text) if texts else None
        # Un résumé vide est toléré (pas d'erreur) : certains chapitres n'ont
        # aucun contenu narratif à résumer (page "Du même auteur", mentions
        # légales...), Gemini renvoie alors légitimement un résumé vide pour
        # eux plutôt que d'inventer du contenu. Le chapitre est simplement
        # absent des résumés utiles, sans faire échouer tout le lot.
        summaries.append((chapter.title, summary))

    return summaries, leftover


def generate_book_report(
    content: BookContent,
    quota_tracker: QuotaTracker,
    on_progress: ProgressCallback | None = None,
    on_quota_update: QuotaCallback | None = None,
    use_custom_prompts: bool = True,
    profile_id: str | None = None,
    resume_chapter_summaries: list[tuple[str, str | None]] | None = None,
    resume_batches_done: int = 0,
    resume_token_count: int = 0,
    model: str = MODEL_NAME,
    on_batch_done: BatchDoneCallback | None = None,
    language: str | None = None,
    resume_batches: list[tuple[list[Chapter], int]] | None = None,
    on_ready: ReadyCallback | None = None,
) -> BookReport:
    """Génère à la suite le résumé, les fiches personnages et l'analyse littéraire
    du livre. Le résumé est produit directement si le livre tient dans une seule
    requête, ou par découpage en chapitres puis consolidation sinon.

    resume_chapter_summaries/resume_batches_done permettent de reprendre une
    génération en lots interrompue par un échec partiel (voir
    PartialGenerationError) sans reformuler les lots déjà résumés avec
    succès : ignorés si le livre tient en une seule requête. resume_token_count
    évite de recompter les tokens du texte intégral (calcul local, sans appel
    API) si déjà connu d'une reprise précédente : 0 s'il doit être recalculé.

    on_batch_done est appelé après chaque lot résumé avec succès, pour que
    l'appelant puisse sauvegarder aussitôt ce travail : une fermeture ou un
    plantage de l'application ne passe par aucune exception, donc jamais par
    PartialGenerationError.

    on_ready est appelé une fois le livre compté et découpé, juste avant la
    première requête ; resume_batches redonne ces lots, sans rien recompter.

    language est la langue de la fiche (None : celle de l'interface).

    Enveloppe de journalisation autour de _generate_book_report_impl : les
    marqueurs DEBUT/FIN/ECHEC du journal d'appels API délimitent chaque
    génération, avec l'état du compteur local avant/après, l'info de reprise
    éventuelle (des lots déjà faits sont sautés, ce qui explique un nombre de
    requêtes inférieur au nombre de lots annoncé) et les totaux d'appels
    réseau de la génération (appels de génération et appels de comptage de
    tokens comptés séparément, voir _api_call_totals). La ligne ECHEC est
    écrite quelle que soit l'erreur (quota, réponse illisible, bug...) pour
    que ces totaux ne soient jamais perdus - c'est précisément dans les
    générations qui échouent qu'on en a le plus besoin."""
    _reset_api_call_totals()
    _trim_api_requests_log()
    _log_api_call(
        f"generation DEBUT version={VERSION} livre={_one_line(content.book_title)} modele={model} "
        f"reprise_lots_deja_faits={resume_batches_done} "
        f"requetes_jour_avant={quota_tracker.snapshot().requests_today}"
    )
    try:
        result = _generate_book_report_impl(
            content,
            quota_tracker,
            on_progress=on_progress,
            on_quota_update=on_quota_update,
            use_custom_prompts=use_custom_prompts,
            profile_id=profile_id,
            resume_chapter_summaries=resume_chapter_summaries,
            resume_batches_done=resume_batches_done,
            resume_token_count=resume_token_count,
            model=model,
            on_batch_done=on_batch_done,
            language=language,
            resume_batches=resume_batches,
            on_ready=on_ready,
        )
    except Exception:
        _log_api_call(
            f"generation ECHEC livre={_one_line(content.book_title)} "
            f"{_api_call_totals_summary()} "
            f"requetes_jour={quota_tracker.snapshot().requests_today}"
        )
        raise
    _log_api_call(
        f"generation FIN livre={_one_line(content.book_title)} "
        f"{_api_call_totals_summary()} "
        f"requetes_jour={quota_tracker.snapshot().requests_today}"
    )
    return result


def _generate_book_report_impl(
    content: BookContent,
    quota_tracker: QuotaTracker,
    on_progress: ProgressCallback | None = None,
    on_quota_update: QuotaCallback | None = None,
    use_custom_prompts: bool = True,
    profile_id: str | None = None,
    resume_chapter_summaries: list[tuple[str, str | None]] | None = None,
    resume_batches_done: int = 0,
    resume_token_count: int = 0,
    model: str = MODEL_NAME,
    on_batch_done: BatchDoneCallback | None = None,
    language: str | None = None,
    resume_batches: list[tuple[list[Chapter], int]] | None = None,
    on_ready: ReadyCallback | None = None,
) -> BookReport:
    def report(done: int, total: int, message: str) -> None:
        if on_progress:
            on_progress(done, total, message)

    def call(
        prompt: str,
        context_label: str,
        estimated_input_tokens: int = 0,
    ) -> tuple[str, str | None]:
        return _call_gemini(
            prompt,
            quota_tracker=quota_tracker,
            json_mode=True,
            on_quota_update=on_quota_update,
            estimated_input_tokens=estimated_input_tokens,
            context_label=context_label,
            model=model,
        )

    # Une seule requête, sauf découpage en lots ci-dessous.
    total_steps = 1
    if resume_token_count:
        token_count = resume_token_count
    else:
        # Total 0 : nombre de requêtes pas encore connu.
        report(0, 0, tr("gemini_progress.counting_tokens"))
        token_count = count_tokens(content.full_text, "texte_integral", model=model)
    leftovers: list[str] = []
    missing_chapters: list[str] = []

    if token_count <= get_model_info(model).max_tokens_per_request:
        # Cas le plus courant : le texte tient sous la limite de débit par minute
        # (TPM) du palier gratuit, donc les deux résumés, personnages et analyse
        # sont demandés en une seule requête pour limiter la consommation de quota.
        _log_api_call(f"generation MODE une_seule_requete tokens_texte={token_count}")
        if on_ready:
            on_ready(token_count, [])
        report(0, 1, tr("gemini_progress.single_request", token_count=token_count))
        raw_text, finish_reason = call(
            _full_report_prompt(content, use_custom_prompts, profile_id, language),
            "full_report",
            estimated_input_tokens=token_count
        )
        summary_text, detailed_summary_text, characters, analysis_text, leftover, missing_fields = _parse_full_report_json(
            raw_text, finish_reason=finish_reason
        )
        if leftover:
            leftovers.append(leftover)
        was_split = False
        chapter_count = 1
    else:
        # Livre trop volumineux pour tenir dans une seule requête : le livre est
        # réparti en lots de chapitres consécutifs (un lot regroupe autant de
        # chapitres que la fenêtre de contexte du modèle le permet, pour
        # limiter le nombre de requêtes envoyées - le quota quotidien du
        # palier gratuit est très serré, 20 requêtes/jour par défaut). Chaque
        # lot est résumé séparément, puis UNE SEULE requête finale reçoit tous
        # les résumés de chapitre et produit le résumé court, le résumé
        # détaillé, les personnages et l'analyse littéraire.
        batches = resume_batches or _split_chapters_into_batches(content.chapters, model=model, language=language)
        if on_ready:
            on_ready(token_count, batches)

        if len(batches) == 1 and not resume_chapter_summaries:
            # count_tokens(full_text) mesuré en bloc peut dépasser
            # max_tokens_per_request (ModelInfo) alors que la somme des
            # comptages par chapitre (utilisée par
            # _split_chapters_into_batches) tient en un seul lot : écart de
            # mesure du tokenizer, pas un vrai dépassement (max_tokens_per_request
            # garde 50 000 tokens de marge sous la vraie limite TPM de 250 000,
            # largement suffisant pour absorber cet écart et les instructions
            # ajoutées par le prompt full_report).
            # Dans ce cas, traiter comme le mode une seule requête plutôt que
            # d'enchaîner résumé-de-lot puis consolidation : même résultat,
            # une requête Gemini économisée sur un quota quotidien serré.
            _log_api_call(f"generation MODE une_seule_requete_lot_unique tokens_texte={token_count}")
            report(0, 1, tr("gemini_progress.single_request", token_count=token_count))
            raw_text, finish_reason = call(
                _full_report_prompt(content, use_custom_prompts, profile_id, language),
                "full_report",
                estimated_input_tokens=token_count
            )
            summary_text, detailed_summary_text, characters, analysis_text, leftover, missing_fields = _parse_full_report_json(
                raw_text, finish_reason=finish_reason
            )
            if leftover:
                leftovers.append(leftover)
            was_split = False
            chapter_count = 1
            report(1, 1, tr("gemini_progress.done"))
            return BookReport(
                book_title=content.book_title,
                author=content.author,
                summary_text=summary_text,
                detailed_summary_text=detailed_summary_text,
                characters=characters,
                extra_generated_text="\n\n---\n\n".join(leftovers),
                analysis_text=analysis_text,
                cover_image=content.cover_image,
                was_split=was_split,
                chapter_count=chapter_count,
                missing_fields=missing_fields,
                ai_model=model,
            )

        _log_api_call(
            f"generation MODE decoupage_en_lots lots={len(batches)} "
            f"chapitres={len(content.chapters)} tokens_texte={token_count} "
            f"requetes_generation_attendues={len(batches) + 1}"
        )
        total_steps = len(batches) + 1
        start_index = min(resume_batches_done, len(batches))
        report(
            start_index,
            total_steps,
            tr(
                "gemini_progress.book_too_large",
                token_count=token_count,
                batch_count=len(batches),
                chapter_count=len(content.chapters),
            ),
        )

        chapter_summaries: list[tuple[str, str | None]] = list(resume_chapter_summaries or [])
        for i, (batch, batch_tokens) in enumerate(batches[start_index:], start=start_index + 1):
            report(i - 1, total_steps, tr("gemini_progress.summarizing_batch", current=i, total=len(batches)))
            try:
                raw_text, finish_reason = call(
                    _chapter_summary_prompt(
                        content.book_title, content.author, batch, use_custom_prompts, profile_id, language
                    ),
                    f"chapter_summary_batch_{i}/{len(batches)}",
                    estimated_input_tokens=batch_tokens,
                )
                batch_summaries, leftover = _parse_chapter_summaries_batch_json(
                    raw_text, batch, finish_reason=finish_reason
                )
            except GeminiError as exc:
                if chapter_summaries:
                    raise PartialGenerationError(
                        str(exc),
                        chapter_summaries,
                        batches_done=i - 1,
                        batches_total=len(batches),
                        token_count=token_count,
                        error_kind=exc.error_kind,
                    ) from exc
                raise
            if leftover:
                leftovers.append(leftover)
            chapter_summaries.extend(batch_summaries)
            if on_batch_done:
                on_batch_done(list(chapter_summaries), i, len(batches), token_count)
            report(i, total_steps, tr("gemini_progress.batch_summarized", current=i, total=len(batches)))

        report(len(batches), total_steps, tr("gemini_progress.merging_summaries"))
        consolidation_prompt = _consolidation_prompt(
            content.book_title, content.author, chapter_summaries, use_custom_prompts, profile_id, language
        )
        try:
            raw_text, finish_reason = call(
                consolidation_prompt,
                "consolidation",
                estimated_input_tokens=count_tokens(consolidation_prompt, "consolidation", model=model),
            )
            summary_text, detailed_summary_text, characters, analysis_text, leftover, missing_fields = _parse_full_report_json(
                raw_text, "consolidation", finish_reason=finish_reason
            )
        except GeminiError as exc:
            raise PartialGenerationError(
                str(exc),
                chapter_summaries,
                batches_done=len(batches),
                batches_total=len(batches),
                token_count=token_count,
                error_kind=exc.error_kind,
            ) from exc
        if leftover:
            leftovers.append(leftover)

        was_split = True
        chapter_count = len(content.chapters)
        missing_chapters = [title for title, summary in chapter_summaries if summary is None]

    report(total_steps, total_steps, tr("gemini_progress.done"))

    return BookReport(
        book_title=content.book_title,
        author=content.author,
        summary_text=summary_text,
        detailed_summary_text=detailed_summary_text,
        characters=characters,
        extra_generated_text="\n\n---\n\n".join(leftovers),
        analysis_text=analysis_text,
        cover_image=content.cover_image,
        was_split=was_split,
        chapter_count=chapter_count,
        missing_fields=missing_fields,
        missing_chapters=missing_chapters,
        ai_model=model,
    )
