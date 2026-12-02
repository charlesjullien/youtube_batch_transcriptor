"""Extraction des sous-titres d'une playlist YouTube."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

BUCKET_SECONDS = 5
WHISPER_CHUNK_SECONDS = 600
WHISPER_MODELS = ("tiny", "base", "small", "medium", "large-v3")
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{6,128}$")
BROWSER_NAMES = ("firefox", "brave", "chrome", "chromium", "edge", "opera", "vivaldi", "safari")
_BROWSER_FILE = Path(__file__).resolve().parent / ".youtube-browser"
_BROWSER_OFF = Path(__file__).resolve().parent / ".youtube-browser-off"
_SESSION_DOMAINS = (
    "youtube.com",
    "youtube-nocookie.com",
    "youtu.be",
    "googlevideo.com",
    "ytimg.com",
    "ggpht.com",
    "googleapis.com",
)
_GOOGLE_HOSTS = {"google.com", "www.google.com", "accounts.google.com"}
_SECRET_TEXT = re.compile(
    r"(?i)\b(?:cookie|authorization|proxy-authorization)\b\s*[:=].*"
)
TIMESTAMP_RE = re.compile(
    r"(?:(\d{1,3}):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?"
)


class ExtractError(Exception):
    """Erreur montrée telle quelle dans l'interface."""


def safe_filename(title: str, fallback: str) -> str:
    text = (title or "").replace("|", " - ")
    text = re.sub(r'[\\/:*?"<>]+', " ", text)
    text = re.sub(r"[\x00-\x1f]", "", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text or text in {".", ".."}:
        text = fallback
    return text[:140]


def _within_data_dir(data_dir: Path, path: Path) -> Path:
    root = data_dir.resolve()
    resolved = path.resolve()
    if resolved.parent != root:
        raise ExtractError("Nom de dossier invalide.")
    return resolved


def find_playlist_dir(data_dir: Path, playlist_id: str) -> Path | None:
    if not data_dir.exists() or not playlist_id:
        return None
    direct = data_dir / playlist_id
    if direct.is_dir() and (direct / "manifest.json").exists():
        return direct
    for entry in data_dir.iterdir():
        manifest_path = entry / "manifest.json"
        if not entry.is_dir() or not manifest_path.exists():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if manifest.get("id") == playlist_id:
            return entry
    return None


def ensure_playlist_dir(data_dir: Path, playlist_id: str, title: str) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    desired = _within_data_dir(data_dir, data_dir / safe_filename(title, playlist_id))
    existing = find_playlist_dir(data_dir, playlist_id)
    if existing:
        if existing.resolve() != desired and not desired.exists():
            existing.rename(desired)
            return desired
        return existing
    if desired.exists():
        desired = _within_data_dir(data_dir, data_dir / safe_filename(f"{desired.name} ({playlist_id})", playlist_id))
    desired.mkdir(parents=True, exist_ok=True)
    return desired


def find_video_json(directory: Path, video_id: str) -> Path | None:
    legacy = directory / f"{video_id}.json"
    if legacy.exists():
        return legacy
    for path in directory.glob("*.json"):
        if path.name == "manifest.json":
            continue
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if document.get("id") == video_id:
            return path
    return None


def claim_file_stem(directory: Path, title: str, video_id: str, reserved: set[str], current: Path | None = None) -> str:
    occupied = {path.stem.casefold() for path in directory.glob("*.json") if path.name != "manifest.json"}
    occupied.update(reserved)
    if current is not None:
        occupied.discard(current.stem.casefold())
    base = safe_filename(title, video_id)
    stem = base
    if stem.casefold() in occupied or stem.casefold() == "manifest":
        stem = safe_filename(f"{base} ({video_id})", video_id)
    suffix = 2
    while stem.casefold() in occupied or stem.casefold() == "manifest":
        stem = safe_filename(f"{base} ({video_id}) {suffix}", video_id)
        suffix += 1
    reserved.add(stem.casefold())
    return stem


def _rename_pair(json_path: Path, stem: str) -> Path:
    desired = json_path.with_name(f"{stem}.json")
    if desired != json_path:
        txt_path = json_path.with_suffix(".txt")
        json_path.rename(desired)
        if txt_path.exists():
            txt_path.rename(desired.with_suffix(".txt"))
    return desired


def format_hms(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def normalize_text(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = text.replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def _language_rank(lang: str, manual: bool) -> tuple:
    normalized = (lang or "").lower().replace("_", "-")
    base = normalized.split("-")[0]
    if normalized in {"fr", "fr-fr"}:
        lang_rank = 0
    elif base == "fr":
        lang_rank = 1
    else:
        lang_rank = 2
    return (0 if manual else 1, lang_rank, normalized)


def _ranked_formats(formats) -> list[dict]:
    by_ext: dict[str, dict] = {}
    if not isinstance(formats, list):
        return []
    for item in formats:
        if not isinstance(item, dict):
            continue
        ext = (item.get("ext") or "").lower()
        if ext in {"json3", "vtt"} and item.get("url") and ext not in by_ext:
            by_ext[ext] = item
    return [by_ext[ext] for ext in ("json3", "vtt") if ext in by_ext]


def choose_subtitle(info: dict) -> dict | None:
    """Choisit une piste : manuelle avant automatique, français d'abord."""
    candidates = []
    groups = (
        (True, info.get("subtitles") or {}),
        (False, info.get("automatic_captions") or {}),
    )
    for manual, table in groups:
        if not isinstance(table, dict):
            continue
        for lang, formats in table.items():
            ranked = _ranked_formats(formats)
            if not ranked:
                continue
            candidates.append((_language_rank(lang, manual), lang, manual, ranked))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, lang, manual, ranked = candidates[0]
    return {
        "language": lang,
        "source": "manual" if manual else "auto",
        "formats": ranked,
    }


def _overlap_size(previous: str, text: str) -> int:
    limit = min(len(previous), len(text))
    for size in range(limit, 0, -1):
        if previous.endswith(text[:size]):
            return size
    return 0


def dedup_cues(cues: list[tuple[float, str]]) -> list[tuple[float, str]]:
    """Retire les répétitions des sous-titres automatiques cumulatifs."""
    emitted: list[tuple[float, str]] = []
    previous = ""
    for start, raw in cues:
        text = normalize_text(raw)
        if not text:
            continue
        if text == previous:
            continue
        addition = text
        if previous and text.startswith(previous):
            addition = normalize_text(text[len(previous) :])
        else:
            overlap = _overlap_size(previous, text) if previous else 0
            if overlap >= 12 or (overlap >= 4 and overlap >= int(len(text) * 0.6)):
                addition = normalize_text(text[overlap:])
        if addition:
            emitted.append((start, addition))
        previous = text
    return emitted


def parse_json3(payload: str) -> list[tuple[float, str]]:
    data = json.loads(payload.lstrip("\ufeff").strip())
    cues: list[tuple[float, str]] = []
    for event in data.get("events") or []:
        segments = event.get("segs") or []
        if not segments:
            continue
        text = "".join(segment.get("utf8") or "" for segment in segments)
        start = float(event.get("tStartMs") or 0) / 1000
        cues.append((start, text))
    return dedup_cues(cues)


def _parse_timestamp(value: str) -> float:
    value = value.strip().split()[0]
    match = TIMESTAMP_RE.search(value)
    if not match:
        raise ValueError(f"horodatage invalide : {value}")
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    fraction = (match.group(4) or "0").ljust(3, "0")[:3]
    return hours * 3600 + minutes * 60 + seconds + int(fraction) / 1000


def parse_vtt(payload: str) -> list[tuple[float, str]]:
    text = payload.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues: list[tuple[float, str]] = []
    for block in re.split(r"\n\n+", text):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        stamp_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if stamp_index is None:
            continue
        start_raw = lines[stamp_index].split("-->", 1)[0]
        try:
            start = _parse_timestamp(start_raw)
        except ValueError:
            continue
        body = " ".join(lines[stamp_index + 1 :])
        if body:
            cues.append((start, body))
    return dedup_cues(cues)


def parse_subtitle(payload: str, ext: str) -> list[tuple[float, str]]:
    ext = (ext or "").lower()
    if ext == "json3":
        return parse_json3(payload)
    if ext == "vtt":
        return parse_vtt(payload)
    raise ExtractError(f"Format de sous-titres non pris en charge : {ext}")


def bucket_cues(cues: list[tuple[float, str]], bucket: int = BUCKET_SECONDS) -> list[dict]:
    groups: dict[int, list[str]] = {}
    for start, text in cues:
        if start < 0:
            start = 0
        key = int(start // bucket) * bucket
        groups.setdefault(key, []).append(text)
    segments = []
    for key in sorted(groups):
        text = normalize_text(" ".join(groups[key]))
        if text:
            segments.append({"t": key, "text": text})
    return segments


def render_txt(title: str, url: str, segments: list[dict], with_times: bool = True) -> str:
    lines = [title or "", url or "", ""]
    for segment in segments:
        text = segment["text"]
        if with_times:
            lines.append(f"[{format_hms(segment['t'])}] {text}")
        else:
            lines.append(text)
    lines.append("")
    return "\n".join(lines)


def timestamps_hidden(data_dir: Path) -> bool:
    path = data_dir / "settings.json"
    if not path.is_file():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return bool(payload.get("hide_timestamps"))


def rewrite_transcripts(data_dir: Path, hide_timestamps: bool) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    write_json(data_dir / "settings.json", {"hide_timestamps": hide_timestamps})
    if not data_dir.is_dir():
        return
    for entry in data_dir.iterdir():
        if not entry.is_dir():
            continue
        for json_path in entry.glob("*.json"):
            if json_path.name == "manifest.json":
                continue
            try:
                document = json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            segments = document.get("segments")
            if not isinstance(segments, list):
                continue
            json_path.with_suffix(".txt").write_text(
                render_txt(
                    document.get("title") or "",
                    document.get("url") or "",
                    segments,
                    with_times=not hide_timestamps,
                ),
                encoding="utf-8",
            )


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def public_error(text: str) -> str:
    """Retire d'un message tout ce qui ressemble à un cookie ou à un en-tête secret."""
    cleaned = _SECRET_TEXT.sub("…", text or "")
    return cleaned.replace("\n", " ").strip()[:400]


def _browser_lines(path: Path | None = None) -> list[str]:
    file = path or _BROWSER_FILE
    try:
        text = file.read_text(encoding="utf-8").lstrip("\ufeff")
    except OSError:
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


def chosen_browser(path: Path | None = None) -> str | None:
    lines = _browser_lines(path)
    if not lines:
        return None
    name = lines[0].lower()
    return name if name in BROWSER_NAMES else None


def chosen_profile(path: Path | None = None) -> str | None:
    """Nom de profil seulement. Aucun cookie n'est lu ici."""
    lines = _browser_lines(path)
    if len(lines) < 2:
        return None
    profile = lines[1]
    if len(profile) > 180 or any(ord(char) < 32 for char in profile):
        return None
    if ".." in Path(profile).parts:
        return None
    return profile


def _youtube_domain(domain: str) -> bool:
    host = (domain or "").lstrip(".").lower()
    if host in _GOOGLE_HOSTS:
        return True
    return any(host == item or host.endswith("." + item) for item in _SESSION_DOMAINS)


def _keep_session_cookies(ydl: YoutubeDL) -> None:
    """Oublie les cookies des autres sites avant toute requête."""
    if not ydl.params.get("cookiesfrombrowser"):
        return
    try:
        jar = ydl.cookiejar
    except Exception as exc:
        raise ExtractError(
            "Impossible de lire la session du navigateur. "
            "Ouvrez YouTube dans ce navigateur, connectez-vous, puis relancez."
        ) from exc
    for cookie in list(jar):
        if not _youtube_domain(cookie.domain or ""):
            jar.clear(cookie.domain, cookie.path, cookie.name)


@contextmanager
def _youtube(options: dict):
    with YoutubeDL(options) as ydl:
        _keep_session_cookies(ydl)
        yield ydl


class _LazySession:
    """N'ouvre la session du navigateur que si une lecture publique a échoué."""

    def __init__(self) -> None:
        self._ydl: YoutubeDL | None = None

    def __enter__(self) -> "_LazySession":
        return self

    def __exit__(self, *args: object) -> bool:
        self.close()
        return False

    def close(self) -> None:
        if self._ydl is not None:
            self._ydl.close()
            self._ydl = None

    def _open(self) -> YoutubeDL:
        if self._ydl is None:
            self._ydl = YoutubeDL(_ydl_options())
            _keep_session_cookies(self._ydl)
        return self._ydl

    def extract_info(self, url: str, download: bool = False):
        return self._open().extract_info(url, download=download)

    def urlopen(self, url):
        return self._open().urlopen(url)

    @property
    def params(self) -> dict:
        if self._ydl is None:
            return {}
        return self._ydl.params


def _ydl_options() -> dict:
    options = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": True,
        "ignoreerrors": True,
        "retries": 3,
        "extractor_retries": 3,
        "socket_timeout": 30,
    }
    browser = chosen_browser()
    if browser:
        profile = chosen_profile()
        options["cookiesfrombrowser"] = (browser, profile) if profile else (browser,)
    return options


def _is_playlist_url(url: str) -> bool:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/").lower()
    query = parse_qs(parsed.query)
    if path.endswith("/playlist"):
        return True
    return bool(query.get("list")) and not query.get("v")


def _first_info(url: str, **extra: object) -> dict:
    """Lecture sans session, puis avec la session du navigateur si besoin."""
    last_error = ""
    attempts = [True]
    if chosen_browser():
        attempts.append(False)
    for anonymous in attempts:
        options = _ydl_options()
        options["logger"] = _SilentLog()
        options["ignoreerrors"] = False
        options["ignore_no_formats_error"] = True
        if anonymous:
            options.pop("cookiesfrombrowser", None)
        options.update(extra)
        try:
            with _youtube(options) as ydl:
                info = ydl.extract_info(url, download=False)
            if info:
                return info
            errors = getattr(options["logger"], "errors", None)
            if errors:
                last_error = public_error(errors[-1])
        except DownloadError as exc:
            last_error = public_error(str(exc))
    raise ExtractError(last_error or "vidéo inaccessible")


def list_single_video(url: str) -> dict:
    try:
        info = _first_info(url, noplaylist=True)
    except ExtractError as exc:
        raise ExtractError(f"Impossible de lire la vidéo : {exc}") from exc
    if not info:
        raise ExtractError(
            "YouTube n'a pas renvoyé cette vidéo. Le lien est valide, "
            "mais depuis Vercel YouTube bloque la lecture des sous-titres."
        )
    if info.get("_type") in {"playlist", "multi_video"}:
        raise ExtractError("Ce lien ouvre une playlist. Pour une seule vidéo, enlevez le paramètre list=.")
    video_id = str(info.get("id") or "")
    if not SAFE_ID.match(video_id):
        raise ExtractError("Impossible de déterminer l'identifiant de la vidéo.")
    title = info.get("title") or video_id
    watch_url = info.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"
    return {
        "id": video_id,
        "title": title,
        "url": watch_url,
        "videos": [
            {
                "id": video_id,
                "title": title,
                "url": watch_url,
                "duration": _duration_value(info),
            }
        ],
    }


def list_playlist(url: str) -> dict:
    try:
        info = _first_info(url, extract_flat="in_playlist")
    except ExtractError as exc:
        raise ExtractError(f"Impossible de lire la playlist : {exc}") from exc
    if not info or info.get("_type") not in {"playlist", "multi_video"}:
        raise ExtractError("Ce lien n'est ni une playlist ni une vidéo YouTube.")
    playlist_id = str(info.get("id") or "")
    if not SAFE_ID.match(playlist_id):
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        playlist_id = (query.get("list") or [""])[0]
    if not SAFE_ID.match(playlist_id):
        raise ExtractError("Impossible de déterminer l'identifiant de la playlist.")
    videos = []
    for entry in info.get("entries") or []:
        if not entry:
            continue
        video_id = str(entry.get("id") or "")
        if not SAFE_ID.match(video_id):
            continue
        title = entry.get("title") or video_id
        videos.append(
            {
                "id": video_id,
                "title": title,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "duration": _duration_value(entry),
            }
        )
    if not videos:
        raise ExtractError("Cette playlist ne contient aucune vidéo accessible.")
    return {
        "id": playlist_id,
        "title": info.get("title") or playlist_id,
        "url": url,
        "videos": videos,
    }


def _fetch_subtitle(ydl: YoutubeDL, info: dict) -> dict | None:
    choice = choose_subtitle(info)
    if not choice:
        return None
    last_error = None
    for fmt in choice["formats"]:
        try:
            response = ydl.urlopen(fmt["url"])
            payload = response.read().decode("utf-8", errors="replace")
            segments = bucket_cues(parse_subtitle(payload, fmt.get("ext") or ""))
        except Exception as exc:
            last_error = exc
            continue
        if segments:
            return {
                "language": choice["language"],
                "source": choice["source"],
                "segments": segments,
            }
    if last_error:
        raise ExtractError(f"Lecture des sous-titres impossible : {last_error}")
    return None


def whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return False
    return True


_whisper_model = None


def chosen_whisper_model() -> str:
    path = Path(__file__).resolve().parent / ".whisper-model"
    try:
        name = path.read_text(encoding="utf-8").strip()
    except OSError:
        name = ""
    if name in WHISPER_MODELS:
        return name
    return "small"


def _get_whisper_model():
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel

        _whisper_model = WhisperModel(
            chosen_whisper_model(),
            device="cpu",
            compute_type="int8",
            cpu_threads=max(1, (os.cpu_count() or 2) // 2),
            num_workers=1,
        )
    return _whisper_model


def segments_from_words(words: list[tuple[float, str]]) -> list[dict]:
    cues = []
    for start, text in words:
        cleaned = normalize_text(text)
        if cleaned:
            cues.append((max(0.0, float(start)), cleaned))
    return bucket_cues(cues)


_AUDIO_SUFFIXES = {".mp3", ".m4a", ".webm", ".opus", ".ogg", ".wav", ".flac", ".aac"}


def _saved_audio(directory: Path) -> Path | None:
    files = [
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in _AUDIO_SUFFIXES and not path.name.endswith(".part")
    ]
    mp3 = [path for path in files if path.suffix.lower() == ".mp3"]
    found = sorted(mp3 or files)
    return found[0] if found else None


class _SilentLog:
    """Garde l'erreur de yt-dlp sans l'afficher, et sans jamais y mettre un cookie."""

    def __init__(self) -> None:
        self.errors: list[str] = []

    def debug(self, message: str) -> None:
        return None

    def warning(self, message: str) -> None:
        return None

    def error(self, message: str) -> None:
        self.errors.append(str(message))


def _anonymous_player_options() -> dict:
    """Lecture publique. N'ouvre aucun navigateur."""
    options = _ydl_options()
    options.pop("cookiesfrombrowser", None)
    options.update(
        {
            "noplaylist": True,
            "ignoreerrors": False,
            "ignore_no_formats_error": True,
            "extractor_args": {"youtube": {"player_client": ["visionos"]}},
            "logger": _SilentLog(),
        }
    )
    return options


def _read_video(url: str, session: YoutubeDL) -> tuple[dict, dict | None]:
    """Lit une vidéo. La session du navigateur ne sert que si la lecture publique échoue."""
    last_error = ""
    for use_session in (False, True):
        own = None
        trial = session
        if not use_session:
            options = _anonymous_player_options()
            own = YoutubeDL(options)
            trial = own
        try:
            info = trial.extract_info(url, download=False)
            if not info:
                logger = trial.params.get("logger")
                errors = getattr(logger, "errors", None)
                if errors:
                    last_error = public_error(errors[-1])
                continue
            return info, _fetch_subtitle(trial, info)
        except DownloadError as exc:
            last_error = public_error(str(exc))
        finally:
            if own is not None:
                own.close()
    raise ExtractError(last_error or "vidéo inaccessible")


def _audio_options(directory: Path, *, anonymous: bool) -> dict:
    options = _anonymous_player_options() if anonymous else _ydl_options()
    options.update(
        {
            "format": "bestaudio[acodec!=none]/bestaudio/best",
            "outtmpl": str(directory / "audio.%(ext)s"),
            "noplaylist": True,
            "overwrites": True,
            "nopart": True,
            "skip_download": False,
            "ignoreerrors": False,
            "ignore_no_formats_error": False,
        }
    )
    if anonymous:
        options.pop("cookiesfrombrowser", None)
        options["logger"] = _SilentLog()
    return options


def _download_audio(url: str, directory: Path) -> Path:
    """Télécharge seulement l'audio, dans le format fourni par YouTube."""
    attempts = [True]
    if chosen_browser():
        attempts.append(False)
    last_error = "Le son de la vidéo n'a pas pu être récupéré."
    for anonymous in attempts:
        options = _audio_options(directory, anonymous=anonymous)
        try:
            with _youtube(options) as ydl:
                ydl.extract_info(url, download=True)
        except DownloadError as exc:
            last_error = f"Impossible de récupérer le son : {public_error(str(exc))}"
            continue
        audio = _saved_audio(directory)
        if audio is not None:
            return audio
    raise ExtractError(last_error)


def _install_av_open_compat() -> None:
    """PyAV 19 a retiré metadata_errors, que faster-whisper 1.2.1 envoie encore."""
    import av

    if getattr(av, "_yt_open_compat", False):
        return
    original = av.open

    def open_compat(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        except TypeError as exc:
            removed = [name for name in ("metadata_errors", "metadata_encoding") if name in kwargs]
            if not removed or "unexpected keyword argument" not in str(exc):
                raise
            for name in removed:
                kwargs.pop(name, None)
            return original(*args, **kwargs)

    av.open = open_compat
    av._yt_open_compat = True


def _duration_seconds(path: Path) -> float:
    if not shutil.which("ffprobe"):
        return 0.0
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        duration = float(probe.stdout.strip())
    except ValueError:
        duration = 0.0
    if duration > 0:
        return duration
    return path.stat().st_size * 8 / 64000


def _split_audio(audio: Path, directory: Path, seconds: int = WHISPER_CHUNK_SECONDS) -> list[Path]:
    """Découpe le fichier sans le recharger en mémoire. Un seul morceau si ffmpeg échoue."""
    if not shutil.which("ffmpeg"):
        return [audio]
    suffix = audio.suffix or ".mp3"
    completed = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(audio),
            "-f",
            "segment",
            "-segment_time",
            str(seconds),
            "-reset_timestamps",
            "1",
            "-c",
            "copy",
            str(directory / f"part_%03d{suffix}"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    parts = sorted(directory.glob(f"part_*{suffix}"))
    if completed.returncode != 0 or not parts:
        return [audio]
    audio.unlink(missing_ok=True)
    return parts


def _transcribe_file(path: Path) -> tuple[list[tuple[float, str]], str]:
    timed, info = _get_whisper_model().transcribe(
        str(path),
        vad_filter=True,
        word_timestamps=False,
        beam_size=1,
        condition_on_previous_text=False,
    )
    words: list[tuple[float, str]] = []
    for segment in timed:
        if segment.text:
            words.append((float(segment.start), segment.text))
    return words, getattr(info, "language", None) or ""


def _duration_value(info: dict | None) -> float | None:
    if not isinstance(info, dict):
        return None
    value = info.get("duration")
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    return None


class _Progress:
    """Avancement global pondéré par la durée des vidéos."""

    def __init__(self) -> None:
        self.durations: dict[str, float] = {}
        self.done: dict[str, float] = {}

    def set_duration(self, video_id: str, seconds: float | None) -> None:
        if seconds and seconds > 0:
            self.durations[video_id] = float(seconds)

    def set_done(self, video_id: str, seconds: float) -> None:
        limit = self.durations.get(video_id)
        amount = max(0.0, float(seconds))
        if limit is not None:
            amount = min(limit, amount)
        self.done[video_id] = amount

    def finish(self, video_id: str) -> None:
        if video_id in self.durations:
            self.done[video_id] = self.durations[video_id]

    def percent(self) -> int | None:
        total = sum(self.durations.values())
        if total <= 0:
            return None
        done = sum(min(self.durations[video_id], self.done.get(video_id, 0.0)) for video_id in self.durations)
        if done >= total:
            return 100
        return int(100 * done / total)


def transcribe_with_whisper(url: str, on_progress=None) -> dict | None:
    """Télécharge l'audio, le transcrit par morceaux, puis l'efface."""

    def report(message: str, done_seconds: float | None = None) -> None:
        if on_progress:
            on_progress(message, done_seconds)

    _install_av_open_compat()
    directory = Path(tempfile.mkdtemp(prefix="whisper-audio-"))
    try:
        report("Téléchargement du son", 0)
        audio = _download_audio(url, directory)
        size_mo = audio.stat().st_size / (1024 * 1024)
        report(f"Téléchargement du son terminé ({size_mo:.0f} Mo)", 0)
        report("Découpage du son", 0)
        parts = _split_audio(audio, directory)
        words: list[tuple[float, str]] = []
        language = ""
        offset = 0.0
        for index, part in enumerate(parts, start=1):
            report(f"Transcription locale, morceau {index} sur {len(parts)}", offset)
            piece, detected = _transcribe_file(part)
            if detected and not language:
                language = detected
            words.extend((start + offset, text) for start, text in piece)
            step = _duration_seconds(part)
            offset += step if step > 0 else float(WHISPER_CHUNK_SECONDS)
            if part != audio:
                part.unlink(missing_ok=True)
        segments = segments_from_words(words)
        if not segments:
            return None
        return {
            "language": language,
            "source": "whisper",
            "segments": segments,
        }
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _load_cached(json_path: Path) -> dict | None:
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not data.get("segments"):
        return None
    return data


def extract_playlist(
    url: str,
    data_dir: Path,
    force: bool = False,
    on_progress=None,
) -> dict:
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ExtractError("Le lien doit commencer par https://")

    tracker = _Progress()

    def progress(event: dict) -> None:
        event.setdefault("percent", tracker.percent())
        if on_progress:
            on_progress(event)

    progress({"type": "listing", "detail": "Lecture du lien", "percent": 0})
    playlist = list_playlist(url) if _is_playlist_url(url) else list_single_video(url)
    directory = ensure_playlist_dir(data_dir, playlist["id"], playlist["title"])
    reserved: set[str] = set()
    total = len(playlist["videos"])
    for video in playlist["videos"]:
        tracker.set_duration(video["id"], video.get("duration"))
    manifest_videos = []
    progress(
        {
            "type": "start",
            "playlist_id": playlist["id"],
            "playlist_title": playlist["title"],
            "total": total,
            "detail": "Préparation",
        }
    )

    with_times = not timestamps_hidden(data_dir)
    with _LazySession() as ydl:
        for index, video in enumerate(playlist["videos"], start=1):
            cached_json = None if force else find_video_json(directory, video["id"])
            cached_document = _load_cached(cached_json) if cached_json else None
            if force:
                previous = find_video_json(directory, video["id"])
                if previous:
                    previous.with_suffix(".txt").unlink(missing_ok=True)
                    previous.unlink(missing_ok=True)
            name_title = (cached_document or {}).get("title") or video["title"]
            stem = claim_file_stem(directory, name_title, video["id"], reserved, cached_json)
            json_path = directory / f"{stem}.json"
            txt_path = directory / f"{stem}.txt"
            if cached_json and cached_json != json_path:
                cached_json = _rename_pair(cached_json, stem)
            base = {
                "id": video["id"],
                "title": video["title"],
                "url": video["url"],
            }
            progress(
                {
                    "type": "video",
                    "index": index,
                    "total": total,
                    "id": video["id"],
                    "title": video["title"],
                    "status": "downloading",
                    "detail": "Préparation de la vidéo",
                }
            )
            if cached_document and json_path.exists() and txt_path.exists():
                cached = cached_document
                if cached:
                    manifest_videos.append(
                        {
                            **base,
                            "title": cached.get("title") or video["title"],
                            "status": "ok",
                            "language": cached.get("language"),
                            "source": cached.get("source"),
                            "file": stem,
                        }
                    )
                    _write_manifest(directory, playlist, manifest_videos)
                    tracker.finish(video["id"])
                    progress(
                        {
                            "type": "video",
                            "index": index,
                            "total": total,
                            "id": video["id"],
                            "title": video["title"],
                            "status": "cached",
                            "detail": "Déjà extraite",
                        }
                    )
                    continue

            try:
                info, fetched = _read_video(video["url"], ydl)
                if info.get("title"):
                    base["title"] = info["title"]
                tracker.set_duration(video["id"], _duration_value(info))
                progress(
                    {
                        "type": "video",
                        "index": index,
                        "total": total,
                        "id": video["id"],
                        "title": base["title"],
                        "status": "downloading",
                        "detail": "Lecture des sous-titres YouTube",
                    }
                )
                if not fetched and whisper_available():
                    def on_whisper(message: str, done_seconds: float | None = None) -> None:
                        if done_seconds is not None:
                            tracker.set_done(video["id"], done_seconds)
                        progress(
                            {
                                "type": "video",
                                "index": index,
                                "total": total,
                                "id": video["id"],
                                "title": base["title"],
                                "status": "transcribing",
                                "detail": message,
                            }
                        )

                    fetched = transcribe_with_whisper(video["url"], on_progress=on_whisper)
            except Exception as exc:
                if isinstance(exc, ExtractError):
                    reason = public_error(str(exc))
                elif isinstance(exc, DownloadError):
                    reason = public_error(f"Impossible de lire la vidéo : {exc}")
                else:
                    reason = public_error(f"Erreur pendant la transcription : {exc}")
                manifest_videos.append({**base, "status": "error", "reason": reason})
                _write_manifest(directory, playlist, manifest_videos)
                tracker.finish(video["id"])
                progress(
                    {
                        "type": "video",
                        "index": index,
                        "total": total,
                        "id": video["id"],
                        "title": base["title"],
                        "status": "error",
                        "detail": reason,
                    }
                )
                continue

            if not fetched:
                json_path.unlink(missing_ok=True)
                txt_path.unlink(missing_ok=True)
                manifest_videos.append(
                    {**base, "status": "skipped", "reason": "Aucun sous-titre disponible"}
                )
                _write_manifest(directory, playlist, manifest_videos)
                tracker.finish(video["id"])
                progress(
                    {
                        "type": "video",
                        "index": index,
                        "total": total,
                        "id": video["id"],
                        "title": base["title"],
                        "status": "skipped",
                        "detail": "Aucun sous-titre",
                    }
                )
                continue

            reserved.discard(stem.casefold())
            stem = claim_file_stem(directory, base["title"], video["id"], reserved)
            json_path = directory / f"{stem}.json"
            txt_path = directory / f"{stem}.txt"
            document = {
                **base,
                "language": fetched["language"],
                "source": fetched["source"],
                "segments": fetched["segments"],
            }
            write_json(json_path, document)
            txt_path.write_text(
                render_txt(base["title"], base["url"], fetched["segments"], with_times=with_times),
                encoding="utf-8",
            )
            manifest_videos.append(
                {
                    **base,
                    "status": "ok",
                    "language": fetched["language"],
                    "source": fetched["source"],
                    "file": stem,
                }
            )
            _write_manifest(directory, playlist, manifest_videos)
            tracker.finish(video["id"])
            progress(
                {
                    "type": "video",
                    "index": index,
                    "total": total,
                    "id": video["id"],
                    "title": base["title"],
                    "status": "ok",
                    "detail": "Enregistrement",
                }
            )

    manifest = _write_manifest(directory, playlist, manifest_videos)
    progress({"type": "done", "playlist_id": playlist["id"], "detail": "Terminé", "percent": 100})
    return manifest


def _write_manifest(directory: Path, playlist: dict, videos: list[dict]) -> dict:
    manifest = {
        "id": playlist["id"],
        "title": playlist["title"],
        "url": playlist["url"],
        "videos": videos,
    }
    write_json(directory / "manifest.json", manifest)
    return manifest


def normalize_saved_names(data_dir: Path) -> None:
    if not data_dir.exists():
        return
    for entry in list(data_dir.iterdir()):
        manifest_path = entry / "manifest.json"
        if not entry.is_dir() or not manifest_path.exists():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        reserved: set[str] = set()
        changed = False
        for video in manifest.get("videos") or []:
            video_id = str(video.get("id") or "")
            if video.get("status") != "ok" or not SAFE_ID.match(video_id):
                continue
            current = find_video_json(entry, video_id)
            if not current:
                continue
            stem = claim_file_stem(entry, video.get("title") or video_id, video_id, reserved, current)
            renamed = _rename_pair(current, stem)
            if video.get("file") != renamed.stem:
                video["file"] = renamed.stem
                changed = True
        if changed:
            write_json(manifest_path, manifest)
        ensure_playlist_dir(data_dir, str(manifest.get("id") or entry.name), manifest.get("title") or entry.name)


def read_manifest(data_dir: Path, playlist_id: str) -> dict:
    directory = find_playlist_dir(data_dir, playlist_id)
    if not directory:
        raise ExtractError("Playlist introuvable.")
    path = directory / "manifest.json"
    if not path.exists():
        raise ExtractError("Playlist introuvable.")
    return json.loads(path.read_text(encoding="utf-8"))


def read_video(data_dir: Path, playlist_id: str, video_id: str) -> dict:
    directory = find_playlist_dir(data_dir, playlist_id)
    if not directory:
        raise ExtractError("Playlist introuvable.")
    json_path = find_video_json(directory, video_id)
    if not json_path:
        raise ExtractError("Transcription introuvable.")
    return json.loads(json_path.read_text(encoding="utf-8"))


def list_saved_playlists(data_dir: Path) -> list[dict]:
    normalize_saved_names(data_dir)
    if not data_dir.exists():
        return []
    playlists = []
    for entry in sorted(data_dir.iterdir()):
        manifest_path = entry / "manifest.json"
        if not entry.is_dir() or not manifest_path.exists():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        videos = manifest.get("videos") or []
        playlists.append(
            {
                "id": manifest.get("id") or entry.name,
                "title": manifest.get("title") or entry.name,
                "url": manifest.get("url") or "",
                "count": sum(1 for video in videos if video.get("status") == "ok"),
                "total": len(videos),
            }
        )
    return playlists
