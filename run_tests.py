"""Lance toute la suite de tests. Ouvrir ce fichier dans VSCode et cliquer sur ▶️ Run.

Durée : environ une minute. Pour un seul fichier de tests :
`python run_tests.py tests/test_dialogs.py`.
Nécessite pytest : `pip install -r requirements-dev.txt`."""
import os
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
VENV_DIR = PROJECT_DIR / ".venv"

if __name__ == "__main__":
    os.chdir(PROJECT_DIR)
    venv_python = VENV_DIR / "Scripts" / "python.exe"
    if venv_python.exists() and Path(sys.prefix).resolve() != VENV_DIR.resolve():
        # Lancé avec un autre Python, où les bibliothèques de Distillat
        # peuvent manquer : relance avec celui du projet.
        sys.exit(subprocess.call([str(venv_python), __file__, *sys.argv[1:]]))

    import pytest

    options = [
        "-v",
        "--tb=short",
        "-ra",
        # Aucun dossier .pytest_cache laissé dans le projet.
        "-p",
        "no:cacheprovider",
        # Sinon, une ligne sans pourcentage pour chaque test à plusieurs cas.
        "-o",
        "verbosity_subtests=0",
    ]
    sys.exit(pytest.main([*(sys.argv[1:] or ["tests"]), *options]))

# Ce que ces tests vérifient, en résumé :
#
# Génération (tests/test_generation.py, Gemini simulé)
# - Une coupure réseau ou une erreur en cours de route : les lots déjà résumés sont gardés, la reprise ne renvoie que le reste
# - Les chapitres omis par Gemini : résumés suivants jamais décalés, chapitres manquants signalés, même après une reprise
# - Les réponses vides, tronquées ou incomplètes ; les accolades mal placées dans un prompt ; les prompts par défaut valides
#
# Réponses et erreurs de Gemini (tests/test_gemini_replies.py, tests/test_gemini_errors.py)
# - Une accolade manquante, une fin répétée, du texte en trop : réparés ; un texte coupé ou nouveau : jamais supprimé en silence
# - Quota dépassé, serveurs surchargés, clé invalide, contenu bloqué : le bon message, et les lots déjà faits gardés
#
# Quota (tests/test_quota.py)
# - La remise à zéro à minuit heure du Pacifique, la fenêtre d'une minute, les compteurs séparés par clé et par modèle
#
# Livres (tests/test_books.py, tests/test_epub.py)
# - Un EPUB complet : ordre des chapitres, table des matières, recherche de la couverture, fichier corrompu ou trop gros
# - Les vrais numéros de page d'un PDF qui contient des pages sans texte, les PDF protégés par mot de passe
# - La couverture SVG d'un EPUB
#
# Fiches (tests/test_reports.py, tests/test_pdf_export.py)
# - Le texte d'une fiche identique après affichage, modification d'un paragraphe et enregistrement
# - Un enregistrement interrompu (fichier bloqué, disque plein) : l'ancienne fiche reste intacte
# - L'export PDF des descriptions très longues, sans texte perdu ni débordement dans la marge
#
# Réglages (tests/test_settings.py, tests/test_first_start.py)
# - La langue au premier démarrage : français, anglais, ou anglais pour toute autre langue
# - Les fichiers d'anciennes versions repris : prompts, quota, reprise d'une génération, fiches d'exemple
# - Un fichier de réglages corrompu mis de côté et signalé, un fichier bloqué jamais écrasé
#
# Interface (tests/test_interface.py, tests/test_dialogs.py, tests/test_drag_and_drop.py)
# - Le glisser-déposer d'un livre ou d'une fiche, refusé pour les autres fichiers et pendant une génération
# - Les boutons bloqués pendant une génération, les avertissements, la couleur du profil selon son modèle
# - Les profils de clé API : ajout, modification, suppression, refus (doublon, profil utilisé ailleurs, génération en cours)
# - Les fenêtres Prompts, Limites de quota, Reprises en attente, Licence, Historique des versions...
# - Les questions posées : fiche non sauvegardée, fermeture pendant une génération, remplacement d'un fichier
# - L'ancien format .distillat.json renommé, les fiches abîmées signalées, la couverture choisie à la main
# - Aucun bouton non traduit, mêmes textes en français et en anglais
#
# Plusieurs instances (tests/test_instances.py, vrais processus)
# - Un profil et un livre jamais pris par deux instances, libérés après une fermeture ou un plantage
# - Les réglages modifiés en même temps tous conservés
# - Une fiche ouverte par double-clic envoyée à une fenêtre libre, les fenêtres qui se préviennent entre elles
#
# Mise à jour (tests/test_updates.py, GitHub simulé)
# - La comparaison des versions, le bandeau et son lien, le silence en cas de problème réseau
#
# Miniatures de l'Explorateur (tests/test_thumbnails.py)
# - La vraie DLL : proportions, fiches abîmées ou sans couverture ; son installation et son remplacement (Registre simulé)
#
# Règles du projet (tests/test_project_rules.py)
# - Le même numéro de version partout, aucun tiret long, une ligne par entrée du changelog, aucun bouton Qt standard
#
# XFAIL dans les résultats : défaut connu de l'application, pas encore corrigé.
#
# Isolation (tests/support.py) : jamais les vrais réglages, les vraies clés API, le réseau, le Registre ni la Corbeille.
