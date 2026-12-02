#!/usr/bin/env bash
# Lance l'interface. Python 3 doit déjà être installé.
# Depuis le projet déjà cloné : ./lancer.sh
# Depuis un autre dossier : ./lancer.sh clone d'abord le dépôt.
set -euo pipefail

REPO_URL="https://github.com/charlesjullien/youtube_batch_transcriptor.git"
ADDRESS="http://127.0.0.1:5000"

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$script_dir/app.py" && -f "$script_dir/requirements.txt" ]]; then
  root="$script_dir"
else
  root="${1:-$PWD/youtube_batch_transcriptor}"
  if [[ ! -f "$root/app.py" ]]; then
    echo "Clonage du projet…"
    git clone "$REPO_URL" "$root"
  fi
  root="$(cd "$root" && pwd)"
fi

cd "$root"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 est introuvable. Installez-le en suivant le README, puis relancez ./lancer.sh"
  exit 1
fi

if [[ ! -x .venv/bin/python ]]; then
  echo "Création de l'environnement…"
  if ! python3 -m venv .venv; then
    echo "Impossible de créer l'environnement. Vérifiez l'installation de Python 3 dans le README."
    exit 1
  fi
fi

echo "Installation des dépendances…"
.venv/bin/python -m pip install -r requirements.txt

offer_whisper() {
  if [[ -f .whisper-model || -f .whisper-declined ]]; then
    return
  fi
  echo
  echo "Certaines vidéos n'ont pas de sous-titres YouTube."
  echo "Whisper peut les transcrire sur cet ordinateur. Le son n'est pas envoyé à un service de transcription."
  echo "Les bibliothèques occupent environ 400 Mo, une seule fois, en plus du modèle choisi."
  echo "Sans carte graphique, une longue vidéo peut prendre autant de temps que sa durée."
  echo
  echo "Choisissez un modèle :"
  echo "  1  tiny       75 Mo"
  echo "  2  base       145 Mo"
  echo "  3  small      480 Mo"
  echo "  4  medium     1,5 Go"
  echo "  5  large-v3   3 Go"
  if [[ ! -t 0 ]]; then
    echo "Pas de terminal interactif : Whisper ne sera pas installé."
    return
  fi
  local answer model
  read -r -p "Numéro ou nom du modèle (Entrée pour ne rien installer) : " answer || answer=""
  answer="$(printf '%s' "$answer" | tr '[:upper:]' '[:lower:]')"
  case "$answer" in
    1|tiny) model="tiny" ;;
    2|base) model="base" ;;
    3|small) model="small" ;;
    4|medium) model="medium" ;;
    5|large-v3|large) model="large-v3" ;;
    *)
      touch .whisper-declined
      echo "Whisper ne sera pas installé. Les vidéos sans sous-titres seront ignorées."
      echo "Pour changer d'avis : supprimez .whisper-declined, puis relancez ./lancer.sh"
      return
      ;;
  esac
  echo "Installation des bibliothèques, puis téléchargement du modèle « ${model} »…"
  if .venv/bin/python -m pip install 'faster-whisper>=1.1.0' \
    && WHISPER_MODEL="$model" .venv/bin/python -c 'import os; from faster_whisper import WhisperModel; WhisperModel(os.environ["WHISPER_MODEL"], device="cpu", compute_type="int8")'; then
    printf '%s\n' "$model" > .whisper-model
    echo "Whisper est prêt avec le modèle « ${model} ». Les vidéos sans sous-titres seront transcrites sur cet ordinateur."
  else
    echo "L'installation de Whisper a échoué. Les sous-titres YouTube fonctionnent quand même."
  fi
}

offer_whisper

offer_youtube_session() {
  if [[ -f .youtube-browser || -f .youtube-browser-off ]]; then
    return
  fi
  echo
  echo "YouTube bloque parfois une vidéo sans cookies de session."
  echo "yt-dlp est la bibliothèque tierce qui lit les liens YouTube, sur cet ordinateur."
  echo "Si vous acceptez, yt-dlp lira les cookies de session du profil indiqué et les enverra à YouTube."
  echo "Ils ne sont pas envoyés à l'auteur de yt-dlp, ni à un service de transcription."
  echo "Les cookies des autres sites sont écartés avant cet envoi."
  echo "Pour un compte peu important, indiquez un profil où seul ce compte est connecté."
  if [[ ! -t 0 ]]; then
    echo "Pas de terminal interactif : les cookies de session ne seront pas utilisés."
    return
  fi
  local consent answer browser profile
  read -r -p "Passer les cookies de session à yt-dlp ? (o/N) : " consent || consent=""
  consent="$(printf '%s' "$consent" | tr '[:upper:]' '[:lower:]')"
  case "$consent" in
    o|oui|y|yes) ;;
    *)
      printf 'off\n' > .youtube-browser-off
      chmod 600 .youtube-browser-off
      echo "Les cookies de session ne seront pas utilisés."
      echo "Pour changer d'avis : supprimez .youtube-browser-off, puis relancez ./lancer.sh"
      return
      ;;
  esac
  echo "  1  firefox"
  echo "  2  brave"
  echo "  3  chrome"
  echo "  4  chromium"
  read -r -p "Navigateur (numéro ou nom) : " answer || answer=""
  answer="$(printf '%s' "$answer" | tr '[:upper:]' '[:lower:]')"
  case "$answer" in
    1|firefox) browser="firefox" ;;
    2|brave) browser="brave" ;;
    3|chrome) browser="chrome" ;;
    4|chromium) browser="chromium" ;;
    edge|opera|vivaldi|safari) browser="$answer" ;;
    *)
      printf 'off\n' > .youtube-browser-off
      chmod 600 .youtube-browser-off
      echo "Navigateur inconnu. Les cookies de session ne seront pas utilisés."
      return
      ;;
  esac
  echo "Profil du compte à utiliser."
  echo "Firefox : le chemin « Répertoire racine » affiché dans about:profiles."
  echo "Brave ou Chrome : Default, Profile 1, Profile 2…"
  echo "Entrée : dernier profil ouvert, souvent le compte principal."
  read -r -p "Profil : " profile || profile=""
  profile="$(printf '%s' "$profile" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if [[ "$profile" == *".."* || ${#profile} -gt 180 ]]; then
    printf 'off\n' > .youtube-browser-off
    chmod 600 .youtube-browser-off
    echo "Ce nom de profil n'est pas accepté. Les cookies de session ne seront pas utilisés."
    return
  fi
  if [[ -n "$profile" ]]; then
    printf '%s\n%s\n' "$browser" "$profile" > .youtube-browser
    echo "yt-dlp lira la session du profil « ${profile} » dans ${browser}, sur cet ordinateur."
  else
    printf '%s\n' "$browser" > .youtube-browser
    echo "yt-dlp lira la session du dernier profil ${browser} ouvert, sur cet ordinateur."
  fi
  chmod 600 .youtube-browser
}

offer_youtube_session

echo "Ouverture de $ADDRESS"
if command -v xdg-open >/dev/null 2>&1; then
  (sleep 1 && xdg-open "$ADDRESS" >/dev/null 2>&1) &
elif command -v open >/dev/null 2>&1; then
  (sleep 1 && open "$ADDRESS" >/dev/null 2>&1) &
else
  echo "Ouvrez $ADDRESS dans votre navigateur."
fi

exec .venv/bin/python app.py
