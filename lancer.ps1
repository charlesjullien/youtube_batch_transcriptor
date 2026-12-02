# Lance l'interface. Python 3 doit déjà être installé.
# Depuis le projet déjà cloné :
#   powershell -ExecutionPolicy Bypass -File .\lancer.ps1
# Depuis un autre dossier, le script clone d'abord le dépôt.

$ErrorActionPreference = "Stop"

$RepoUrl = "https://github.com/charlesjullien/youtube_batch_transcriptor.git"
$Address = "http://127.0.0.1:5000"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if ((Test-Path (Join-Path $scriptDir "app.py")) -and (Test-Path (Join-Path $scriptDir "requirements.txt"))) {
    $root = $scriptDir
} else {
    $root = Join-Path (Get-Location) "youtube_batch_transcriptor"
    if (-not (Test-Path (Join-Path $root "app.py"))) {
        Write-Host "Clonage du projet…"
        git clone $RepoUrl $root
    }
}

Set-Location $root

$python = $null
foreach ($candidate in @("py", "python", "python3")) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
        $python = $candidate
        break
    }
}
if (-not $python) {
    Write-Host "Python 3 est introuvable. Installez-le en suivant le README, puis relancez ce script."
    exit 1
}

$venvPython = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "Création de l'environnement…"
    & $python -m venv .venv
    if (-not (Test-Path $venvPython)) {
        Write-Host "Impossible de créer l'environnement. Vérifiez l'installation de Python 3 dans le README."
        exit 1
    }
}

Write-Host "Installation des dépendances…"
& $venvPython -m pip install -r requirements.txt

if (-not (Test-Path ".youtube-browser") -and -not (Test-Path ".youtube-browser-off")) {
    Write-Host ""
    Write-Host "YouTube bloque parfois une vidéo sans cookies de session."
    Write-Host "yt-dlp est la bibliothèque tierce qui lit les liens YouTube, sur cet ordinateur."
    Write-Host "Si vous acceptez, yt-dlp lira les cookies de session du profil indiqué et les enverra à YouTube."
    Write-Host "Ils ne sont pas envoyés à l'auteur de yt-dlp, ni à un service de transcription."
    Write-Host "Les cookies des autres sites sont écartés avant cet envoi."
    Write-Host "Pour un compte peu important, indiquez un profil où seul ce compte est connecté."
    $consent = Read-Host "Passer les cookies de session à yt-dlp ? (o/N)"
    if ($consent -match '^(o|oui|y|yes)$') {
        Write-Host "  1  firefox"
        Write-Host "  2  brave"
        Write-Host "  3  chrome"
        Write-Host "  4  chromium"
        $answer = (Read-Host "Navigateur (numéro ou nom)").Trim().ToLower()
        $browser = switch ($answer) {
            "1" { "firefox" }
            "2" { "brave" }
            "3" { "chrome" }
            "4" { "chromium" }
            "firefox" { "firefox" }
            "brave" { "brave" }
            "chrome" { "chrome" }
            "chromium" { "chromium" }
            "edge" { "edge" }
            "opera" { "opera" }
            "vivaldi" { "vivaldi" }
            "safari" { "safari" }
            default { "" }
        }
        if (-not $browser) {
            Set-Content -Path ".youtube-browser-off" -Value "off" -Encoding utf8
            Write-Host "Navigateur inconnu. Les cookies de session ne seront pas utilisés."
        } else {
            Write-Host "Profil du compte à utiliser."
            Write-Host "Firefox : le chemin « Répertoire racine » affiché dans about:profiles."
            Write-Host "Brave ou Chrome : Default, Profile 1, Profile 2…"
            Write-Host "Entrée : dernier profil ouvert, souvent le compte principal."
            $profile = (Read-Host "Profil").Trim()
            if ($profile.Contains("..") -or $profile.Length -gt 180) {
                Set-Content -Path ".youtube-browser-off" -Value "off" -Encoding utf8
                Write-Host "Ce nom de profil n'est pas accepté. Les cookies de session ne seront pas utilisés."
            } elseif ($profile) {
                Set-Content -Path ".youtube-browser" -Value @($browser, $profile) -Encoding utf8
                Write-Host "yt-dlp lira la session du profil « $profile » dans $browser, sur cet ordinateur."
            } else {
                Set-Content -Path ".youtube-browser" -Value $browser -Encoding utf8
                Write-Host "yt-dlp lira la session du dernier profil $browser ouvert, sur cet ordinateur."
            }
        }
    } else {
        Set-Content -Path ".youtube-browser-off" -Value "off" -Encoding utf8
        Write-Host "Les cookies de session ne seront pas utilisés."
        Write-Host "Pour changer d'avis : supprimez .youtube-browser-off, puis relancez ce script."
    }
}

Write-Host "Ouverture de $Address"
Start-Process powershell -WindowStyle Hidden -ArgumentList "-NoProfile", "-Command", "Start-Sleep -Seconds 1; Start-Process '$Address'"
& $venvPython app.py
