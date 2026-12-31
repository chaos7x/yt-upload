"""
Konfiguration & Standard-Pfade.

Enthält alle Laufzeit-Einstellungen als Modul-Globals sowie load_configuration()
für das Hot-Reload-Verhalten. Andere Module referenzieren diese Werte IMMER als
`config.NAME` (nie `from yt_upload.config import NAME`), damit sie nach einem
erneuten load_configuration()-Aufruf den aktuellen Wert sehen statt einer beim
Import eingefrorenen Kopie.
"""

import configparser
import copy
import glob
import hashlib
import logging
import math
import os
import tempfile

logger = logging.getLogger(__name__)

# ==============================================================================
# KONFIGURATION & STANDARD-PFADE
# Pfade werden primär aus Umgebungsvariablen bezogen oder auf Default-Werte gesetzt.
# ==============================================================================
CONF_PATH = os.environ.get('CONFIG_FILE', '/etc/yt-upload/upload.conf')
CONF_D_DIR = os.environ.get('CONF_D_DIR', os.path.join(os.path.dirname(CONF_PATH), 'conf.d'))
# BASE_DIR zeigt auf das Package-Verzeichnis (yt_upload/); für den bisherigen
# Docker-Log-Fallback (BASE_DIR/upload.log) ist das unkritisch, da dieser Fall
# ohnehin nur bare-metal ohne /log und ohne /var/log-Schreibrechte greift.
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# YouTube Limitierungen & Netzwerk-Chunk-Spezifikationen
# Videos länger als SEGMENT_TIME_SEC werden vor dem Upload verlustfrei in Teile
# dieser Länge gesplittet (0 = nie splitten). Einstellbar per split_hours in
# [settings] bzw. SPLIT_HOURS, siehe _parse_split_hours().
LEGACY_SEGMENT_TIME_SEC = 36000  # fester Wert bis 1.16.x, gilt für alte Progress-Dateien
# Standard 3,5h: YouTubes automatische Transkription ist bei längeren Videos
# unzuverlässig; der Wert wurde durch Tests ermittelt (3h20min noch mit Transkript).
SEGMENT_TIME_SEC = int(3.5 * 3600)
# YouTube lehnt Videos über 12 Stunden ab (verifizierte Konten)
YOUTUBE_MAX_DURATION_SEC = 12 * 3600
CHUNK_UNIT_BYTES = 262144    # 256 KiB Basis-Einheit für Resumable Chunk Uploads (Zwingende YouTube API Vorgabe)
DEFAULT_CHUNKSIZE = 268435456  # 256 MiB Standard-Chunkgröße für den Upload (--chunksize)


def _is_dedicated_mount(path):
    """
    Prüft, ob path ein eigener Mountpoint ist (Docker-Volume/Bind-Mount) statt
    nur ein gewöhnliches Verzeichnis, das das Dockerfile per `mkdir -p` fest
    ins Image gebacken hat (z.B. /log, /videos) - eine reine Existenzprüfung
    kann diese beiden Fälle nicht unterscheiden, da `mkdir -p` das Verzeichnis
    auch ganz ohne jeden Mount anlegt (siehe Bug: /log-Logdatei wurde erzeugt,
    obwohl kein Log-Volume mehr gemountet war). Vergleicht dazu die
    Geräte-ID (st_dev) von path mit der des Root-Dateisystems (/), wie in
    fetchbridge: so wird auch ein Mount erkannt, der weiter oben im Pfad
    liegt als path selbst.
    """
    if not os.path.isdir(path):
        return False
    try:
        return os.stat(path).st_dev != os.stat("/").st_dev
    except OSError:
        return False


# Alle fuenf Verzeichnisse zeigen einheitlich (Docker wie Bare-Metal) in
# denselben /srv/media-pipeline-Namespace statt der inzwischen abgeloesten
# /videos/*-Mountpunkte - IN_DIR (geteilt mit fetchbridge) bleibt dabei bewusst
# im selben Namespace wie WORK_DIR/DONE_DIR/CORRUPT_DIR/RETRY_DIR (nur intern
# von yt-upload genutzt), da ein gemeinsamer Ort fuer saemtliche Pipeline-Daten
# einfacher zu ueberblicken ist als zwei verschiedene Namespaces mit
# unterschiedlicher Herkunft. Das .deb-Postinst legt alle fuenf mit derselben
# gemeinsamen Gruppe an; dass WORK_DIR & Co. damit auch fuer tw-recorder/
# fetchbridge technisch zugreifbar waeren, ist hier bewusst in Kauf genommen
# (keiner der beiden liest/schreibt dort tatsaechlich).
IN_DIR = os.environ.get('IN_DIR') or "/srv/media-pipeline/incoming"
WORK_DIR = os.environ.get('WORK_DIR') or "/srv/media-pipeline/work"
DONE_DIR = os.environ.get('DONE_DIR') or "/srv/media-pipeline/done"
CORRUPT_DIR = os.environ.get('CORRUPT_DIR') or "/srv/media-pipeline/corrupt"
# Für Dateien, bei denen bereits mind. ein Segment erfolgreich hochgeladen wurde, bevor ein Fehler auftrat.
# Getrennt von CORRUPT_DIR, damit kein versehentlicher Doppel-Upload bereits hochgeladener Segmente droht.
RETRY_DIR = os.environ.get('RETRY_DIR') or "/srv/media-pipeline/retry"

DEBUG_MODE = os.environ.get('DEBUG', '').lower() in ('true', 'yes', '1')
os.environ['DEBUG'] = '1' if DEBUG_MODE else '0'

_VALID_LOG_LEVELS = ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')


def _resolve_log_level_name(debug_mode: bool) -> str:
    """
    Ermittelt den LOG_LEVEL-Namen nach Priorität:
    1. LOG_LEVEL (DEBUG/INFO/WARNING/ERROR/CRITICAL, case-insensitive) - die
       flexible Variante, einheitlich mit tw-recorder/fetchbridge.
    2. debug_mode (aus DEBUG=true/yes/1) - reine Kurzform für
       LOG_LEVEL=DEBUG, nur als Default falls LOG_LEVEL NICHT gesetzt ist.
    3. Fallback INFO, auch bei einem ungültigen LOG_LEVEL-Wert (kein
       AttributeError wegen eines Tippfehlers in der ENV).
    """
    default_name = 'DEBUG' if debug_mode else 'INFO'
    name = os.environ.get('LOG_LEVEL', '').strip().upper() or default_name
    return name if name in _VALID_LOG_LEVELS else default_name


LOG_LEVEL_NAME = _resolve_log_level_name(DEBUG_MODE)


def _default_log_file():
    """
    Ermittelt den Standard-Logpfad:
    1. /log/upload.log, falls /log als eigenes Docker-Volume gemountet ist
       (nicht nur als vom Dockerfile angelegtes Verzeichnis vorhanden, siehe
       _is_dedicated_mount())
    2. /var/log/yt-upload/yt-upload.log, falls beschreibbar (FHS-Standard für Bare-Metal-Daemons)
    3. BASE_DIR/upload.log als letzter Fallback (z.B. lokales Testen ohne Root-Rechte)
    """
    if _is_dedicated_mount("/log"):
        return "/log/upload.log"

    var_log_dir = "/var/log/yt-upload"
    try:
        os.makedirs(var_log_dir, exist_ok=True)
        if os.access(var_log_dir, os.W_OK):
            return os.path.join(var_log_dir, "yt-upload.log")
    except OSError:
        pass

    return os.path.join(BASE_DIR, "upload.log")


_env_log_file_override = os.environ.get('LOG_FILE', '').strip()
LOG_FILE = _env_log_file_override or _default_log_file()
# Merkt sich, ob LOG_FILE explizit (ENV oder später Config) gesetzt wurde,
# im Unterschied zur automatischen Pfad-Ermittlung via _default_log_file().
# Wird von logging_setup.setup_logging() genutzt, um den Datei-Handler auch
# ohne Syslog-Daemon zu aktivieren, wenn der Pfad ausdrücklich konfiguriert wurde.
LOG_FILE_EXPLICIT = bool(_env_log_file_override)


def _resolve_credentials_file(in_container: bool) -> str:
    """
    Bare-Metal-Default ist /etc/yt-upload/ (derselbe Ort wie upload.conf),
    nicht BASE_DIR (Installationsort des Python-Packages, z.B.
    site-packages) - dort war die Datei für den dedizierten
    yt-upload-Systemuser weder zuverlässig auffindbar noch beschreibbar.
    get_token.py (get-token) nutzt denselben Default (siehe dortiger
    Kommentar), damit beide Tools ohne manuelle ENV-Konfiguration dieselbe
    Datei meinen.
    """
    default = "/app/oauth/youtube-upload-credentials.json" if in_container else "/etc/yt-upload/youtube-upload-credentials.json"
    return os.environ.get('CREDENTIALS_FILE') or default


CREDENTIALS_FILE = _resolve_credentials_file(os.path.exists("/app/oauth"))


def _default_health_dir() -> str:
    """
    Verzeichnis der Heartbeat-Datei: /var/run/yt-upload, sofern der Init-Dienst
    es angelegt hat (systemd RuntimeDirectory=, init.d bzw. FreeBSD-rc.d per
    install -d). Es gehört dem Dienstuser - ein anderer lokaler User kann die
    Datei dort weder vorab anlegen noch per Symlink unterschieben, anders als
    unter festem Namen im gemeinsamen /tmp. Außerdem findet so auch ein
    manueller `yt-upload --healthcheck` außerhalb des PrivateTmp-Namespace der
    Unit die Datei. /var/run statt /run: unter Linux ein Symlink auf /run,
    unter FreeBSD der übliche Ort. Sonst (Docker, manueller Aufruf) wie bisher
    das Temp-Verzeichnis.
    """
    run_dir = "/var/run/yt-upload"
    return run_dir if os.path.isdir(run_dir) else tempfile.gettempdir()


# Heartbeat-Datei für den Healthcheck (z.B. Docker HEALTHCHECK). Der Dämon
# aktualisiert sie regelmäßig; ein separater, sehr leichtgewichtiger Aufruf
# desselben Skripts (--healthcheck) prüft nur, ob sie frisch genug ist -
# ohne Config zu laden oder Verzeichnisse anzulegen, damit der Healthcheck
# selbst schnell ist und keine Nebenwirkungen hat.
HEALTH_FILE = os.environ.get('HEALTH_FILE', os.path.join(_default_health_dir(), "yt-upload.health"))
# Wie alt die Heartbeat-Datei maximal sein darf, bevor --healthcheck als
# "unhealthy" (Exit-Code 1) gilt. Grosszügig bemessen, da ein einzelner
# Upload-Chunk bei langsamer Verbindung durchaus mehrere Minuten dauern kann.
try:
    HEALTH_STALE_SECONDS = int(os.environ.get('HEALTH_STALE_SECONDS', '300'))
except ValueError:
    logger.warning(f"Ungültiger Wert für HEALTH_STALE_SECONDS ({os.environ['HEALTH_STALE_SECONDS']!r}), nutze 300.")
    HEALTH_STALE_SECONDS = 300

DEFAULT_DESCRIPTION = "Automatischer Upload via Script."
DEFAULT_TAGS = "Upload, Video"
DEFAULT_CATEGORY = "Entertainment"

VIDEO_PRIVACY = "unlisted"   # Mögliche Werte: 'public', 'private', 'unlisted'
VIDEO_LANGUAGE = "de"
ALLOW_EMBEDDING = True
PLAYLIST_NAME = ""

AUTO_GENERATE_THUMBNAIL = True
AUTO_THUMB_MIN_SEC = 15
AUTO_THUMB_MAX_SEC = 120
ALLOW_OVERWRITE = True
DYNAMIC_PLAYLISTS = False
# Startzeit aus dem RECORDING_START-Tag (tw-recorder) als Zeile "Aufnahmestart: ..." der Beschreibung voranstellen
ADD_START_TIME_TO_DESCRIPTION = True
# Mindestalter (in Tagen seit Ankunft in DONE_DIR), ab dem --purge-done eine
# Datei löscht. 0 = nie löschen. Wirkt nur, wenn --purge-done tatsächlich
# aufgerufen wird (yt-upload-purge.timer/-cron, standardmäßig deaktiviert).
DONE_RETENTION_DAYS = 7
# Auto-Batch/Dämon fassen eine Datei in IN_DIR erst an, wenn sie seit so vielen
# Sekunden nicht mehr verändert wurde (mtime/ctime). Schützt große Dateien, die
# gerade noch hineinkopiert werden, davor, halb fertig in CORRUPT_DIR zu landen.
INCOMING_SETTLE_SEC = 60

# Laufzeit-Variablen für Hot-Reload und Zensur-Einstellungen
CURRENT_CONFIG_HASH = ""
ENABLE_DESCRIPTION_CENSOR = os.environ.get('ENABLE_DESCRIPTION_CENSOR', 'false').lower() in ('true', 'yes', '1')
_env_blacklist = os.environ.get('DESCRIPTION_BLACKLIST', '')
DESCRIPTION_BLACKLIST = [w.strip() for w in _env_blacklist.split(',') if w.strip()]
# ARTIST-Tags (z.B. Twitch-Kanal von tw-recorder), deren Videos immer privat hochgeladen werden
FORCE_PRIVATE_ARTISTS = []
# Eigene Split-Länge (Sekunden, 0 = nie splitten) je ARTIST-Tag (kleingeschrieben),
# aus [split_hours] bzw. SPLIT_HOURS_ARTISTS; gilt nur für Auto-Batch und Dämon
SPLIT_HOURS_ARTISTS = {}


def split_hours_to_sec(value):
    """
    Wandelt eine Split-Länge in Stunden (Kommazahl mit Punkt oder Komma erlaubt,
    0 = aus) in Sekunden um. Liefert None bei ungültigem oder negativem Wert.
    """
    try:
        hours = float(str(value).strip().replace(',', '.'))
    except ValueError:
        return None
    if not math.isfinite(hours) or hours < 0:
        return None
    return int(round(hours * 3600))


def _parse_split_hours(value, current_sec, source):
    """
    Wandelt split_hours (Stunden, Kommazahl erlaubt, 0 = aus) in Sekunden um.
    Bei ungültigem oder negativem Wert bleibt current_sec mit Warnung erhalten.
    """
    seconds = split_hours_to_sec(value)
    if seconds is None:
        logger.warning(f"Ungültiger Wert für {source} ({value!r}), behalte {current_sec / 3600:g} h.")
        return current_sec
    return seconds


def _add_artist_split(target, artist, value, source):
    """Trägt eine Artist-Split-Länge in target ein; ungültige Werte werden mit Warnung ignoriert."""
    artist = artist.strip().lower()
    if not artist:
        return
    seconds = split_hours_to_sec(value)
    if seconds is None:
        logger.warning(f"Ungültiger Wert für {source} {artist!r} ({value!r}), Eintrag wird ignoriert.")
        return
    if seconds > YOUTUBE_MAX_DURATION_SEC:
        logger.warning(
            f"{source} {artist!r} = {seconds / 3600:g} liegt über dem YouTube-Limit von 12 Stunden, "
            "längere Teile lehnt YouTube ab."
        )
    target[artist] = seconds


def _get_checked(getter, option, current):
    """Liest einen Bool-/Int-Wert aus [settings]; bei Tippfehlern bleibt current mit Warnung erhalten."""
    try:
        return getter('settings', option, fallback=current)
    except ValueError as e:
        logger.warning(f"Ungültiger Wert für {option}, behalte {current}: {e}")
        return current


# ==============================================================================
# KONFIGURATIONSLADER & DYNAMISCHER HOT-RELOAD
# ==============================================================================
def load_configuration(log_changes=False):
    """
    Lädt die Konfiguration in folgender Hierarchie:
    1. Hardcoded Fallbacks
    2. Haupt-Konfiguration (/etc/yt-upload/upload.conf)
    3. Zusatz-Konfigurationen (/etc/yt-upload/conf.d/*.conf)
    4. Umgebungsvariablen (ergänzend/überschreibend)

    Berechnet einen MD5-Hash der Dateien für automatische Laufzeit-Aktualisierung (Hot-Reload).
    """
    global IN_DIR, WORK_DIR, DONE_DIR, CORRUPT_DIR, RETRY_DIR, LOG_FILE, CREDENTIALS_FILE
    global DEFAULT_DESCRIPTION, DEFAULT_TAGS, DEFAULT_CATEGORY, VIDEO_PRIVACY
    global VIDEO_LANGUAGE, ALLOW_EMBEDDING, PLAYLIST_NAME, AUTO_GENERATE_THUMBNAIL
    global AUTO_THUMB_MIN_SEC, AUTO_THUMB_MAX_SEC, ALLOW_OVERWRITE, DYNAMIC_PLAYLISTS
    global ADD_START_TIME_TO_DESCRIPTION, DONE_RETENTION_DAYS, SEGMENT_TIME_SEC, INCOMING_SETTLE_SEC
    global CURRENT_CONFIG_HASH
    global ENABLE_DESCRIPTION_CENSOR, DESCRIPTION_BLACKLIST, FORCE_PRIVATE_ARTISTS, SPLIT_HOURS_ARTISTS
    global LOG_FILE_EXPLICIT

    in_dir = IN_DIR
    work_dir = WORK_DIR
    done_dir = DONE_DIR
    corrupt_dir = CORRUPT_DIR
    retry_dir = RETRY_DIR
    log_file = LOG_FILE
    log_file_explicit = LOG_FILE_EXPLICIT
    credentials_file = CREDENTIALS_FILE

    default_description = DEFAULT_DESCRIPTION
    default_tags = DEFAULT_TAGS
    default_category = DEFAULT_CATEGORY
    video_privacy = VIDEO_PRIVACY
    video_language = VIDEO_LANGUAGE
    allow_embedding = ALLOW_EMBEDDING
    playlist_name = PLAYLIST_NAME
    auto_generate_thumbnail = AUTO_GENERATE_THUMBNAIL
    auto_thumb_min_sec = AUTO_THUMB_MIN_SEC
    auto_thumb_max_sec = AUTO_THUMB_MAX_SEC
    allow_overwrite = ALLOW_OVERWRITE
    enable_description_censor = ENABLE_DESCRIPTION_CENSOR
    dynamic_playlists = DYNAMIC_PLAYLISTS
    add_start_time_to_description = ADD_START_TIME_TO_DESCRIPTION
    done_retention_days = DONE_RETENTION_DAYS
    incoming_settle_sec = INCOMING_SETTLE_SEC
    segment_time_sec = SEGMENT_TIME_SEC

    combined_blacklist = set(DESCRIPTION_BLACKLIST) if DESCRIPTION_BLACKLIST else set()
    # Anders als die Blacklist bei jedem Laden neu aufgebaut, damit ein aus
    # der Config entfernter Eintrag per Hot-Reload auch wieder wegfällt
    force_private = set()
    split_hours_artists = {}
    broken_file = False

    # interpolation=None: ein "%" (z.B. "100% Gameplay" in default_description)
    # ist sonst ein Syntaxfehler, der beim Auslesen eine Ausnahme wirft
    config = configparser.ConfigParser(interpolation=None)
    config_files = []

    # Prüfe ob Haupt-Konfigurationsdatei existiert
    if os.path.isfile(CONF_PATH):
        config_files.append(CONF_PATH)

    # Scanne conf.d Verzeichnis nach weiteren .conf Dateien
    if os.path.isdir(CONF_D_DIR):
        config_files.extend(sorted(glob.glob(os.path.join(CONF_D_DIR, "*.conf"))))

    # --- Hash-Berechnung für Laufzeit-Erkennung von Änderungen ---
    hasher = hashlib.md5()
    file_list_names = []
    for cfg in config_files:
        try:
            rel_name = os.path.relpath(cfg, os.path.dirname(CONF_PATH)) if CONF_PATH else os.path.basename(cfg)
            file_list_names.append(rel_name)
            hasher.update(cfg.encode())
            hasher.update(str(os.path.getmtime(cfg)).encode())
            with open(cfg, 'rb') as f:
                hasher.update(f.read())
        except OSError:
            pass

    # Protokolliere Änderungen falls sich der Hash unterscheidet
    new_hash = hasher.hexdigest()
    if log_changes and CURRENT_CONFIG_HASH and new_hash != CURRENT_CONFIG_HASH:
        files_str = ", ".join(file_list_names) if file_list_names else "conf.d"
        logger.info(f"🔄 Konfigurationsänderung erkannt (geändert: {files_str}). Synchronisiere...")
    CURRENT_CONFIG_HASH = new_hash

    # --- Step 1: Config-Dateien verarbeiten ---
    # Bewusst einzeln statt config.read(config_files, ...) mit der ganzen
    # Liste auf einmal: ConfigParser.read() bricht beim ersten Parse-Fehler
    # in der Liste komplett ab, wodurch jede DANACH folgende Datei (auch eine
    # gültige!) stillschweigend gar nicht mehr gelesen wird - ein Tippfehler
    # in einer frühen conf.d-Datei würde sonst alle alphabetisch späteren
    # unsichtbar deaktivieren, ohne dass das aus der Warnung ersichtlich wäre.
    if config_files:
        for cfg_file in config_files:
            try:
                # config.read(cfg_file, ...) öffnet die Datei intern und
                # FÄNGT einen dabei auftretenden OSError (z.B. Permission
                # denied, falls eine conf.d-Datei versehentlich dem falschen
                # User/einer falschen Gruppe gehört) STILL AB, ohne ihn je an
                # aufrufenden Code durchzureichen - das except unten würde so
                # einen Fall nie sehen, die Datei würde ohne jede Warnung
                # einfach ignoriert. Mit dem eigenen open() landet ein
                # Berechtigungsfehler dagegen in unserem eigenen except.
                with open(cfg_file, encoding='utf-8') as fp:
                    config.read_file(fp, source=cfg_file)
            except (OSError, configparser.Error, UnicodeDecodeError) as e:
                # Fail-fast statt eines uncaught ParsingError, der den ganzen
                # Dämon abstürzen ließe (z.B. bei einer Zeile ohne "=", einem
                # doppelten Abschnitt oder einer kaputten Zeichenkodierung) -
                # die untenstehenden config.get(fallback=...)-Aufrufe bleiben
                # dann einfach bei ihren aktuellen Werten (Alt-Config bzw.
                # Hardcoded-Defaults beim allerersten Laden), nur diese eine
                # Datei wird übersprungen.
                logger.warning(f"Fehler beim Lesen von {cfg_file}: {e}")
                broken_file = True

        # Fehlt eine Datei wegen eines Fehlers (z.B. gerade erst halb
        # gespeichert), die bisherigen Einträge behalten: sonst würden Videos
        # aus [force_private] bis zur Korrektur nicht-privat hochgeladen.
        if broken_file:
            force_private.update(FORCE_PRIVATE_ARTISTS)
            split_hours_artists.update(SPLIT_HOURS_ARTISTS)

        # Sektion [paths] einlesen
        if 'paths' in config:
            in_dir = config.get('paths', 'in_dir', fallback=in_dir)
            work_dir = config.get('paths', 'work_dir', fallback=work_dir)
            done_dir = config.get('paths', 'done_dir', fallback=done_dir)
            corrupt_dir = config.get('paths', 'corrupt_dir', fallback=corrupt_dir)
            retry_dir = config.get('paths', 'retry_dir', fallback=retry_dir)
            if config.has_option('paths', 'log_file'):
                log_file_explicit = True
            log_file = config.get('paths', 'log_file', fallback=log_file)
            credentials_file = config.get('paths', 'credentials_file', fallback=credentials_file)

        # Sektion [settings] einlesen
        if 'settings' in config:
            default_description = config.get('settings', 'default_description', fallback=default_description)
            default_tags = config.get('settings', 'default_tags', fallback=default_tags)
            default_category = config.get('settings', 'default_category', fallback=default_category)
            video_privacy = config.get('settings', 'privacy_status', fallback=video_privacy)
            video_language = config.get('settings', 'default_language', fallback=video_language)
            allow_embedding = _get_checked(config.getboolean, 'allow_embedding', allow_embedding)
            playlist_name = config.get('settings', 'playlist_name', fallback=playlist_name)
            auto_generate_thumbnail = _get_checked(config.getboolean, 'auto_generate_thumbnail', auto_generate_thumbnail)
            auto_thumb_min_sec = _get_checked(config.getint, 'auto_thumb_min_sec', auto_thumb_min_sec)
            auto_thumb_max_sec = _get_checked(config.getint, 'auto_thumb_max_sec', auto_thumb_max_sec)
            allow_overwrite = _get_checked(config.getboolean, 'allow_overwrite', allow_overwrite)
            enable_description_censor = _get_checked(config.getboolean, 'enable_description_censor', enable_description_censor)
            dynamic_playlists = _get_checked(config.getboolean, 'enable_dynamic_playlists', dynamic_playlists)
            add_start_time_to_description = _get_checked(config.getboolean, 'add_start_time_to_description', add_start_time_to_description)
            done_retention_days = _get_checked(config.getint, 'done_retention_days', done_retention_days)
            incoming_settle_sec = _get_checked(config.getint, 'incoming_settle_seconds', incoming_settle_sec)
            if config.has_option('settings', 'split_hours'):
                segment_time_sec = _parse_split_hours(
                    config.get('settings', 'split_hours'), segment_time_sec, 'split_hours'
                )

        # Sektion [blacklist] einlesen
        if 'blacklist' in config:
            for key in config.options('blacklist'):
                if key.strip() != '__name__':
                    val = config.get('blacklist', key, fallback='true')
                    if val.lower() in ('true', '1', 'yes', 'on', ''):
                        combined_blacklist.add(key.strip().lower())

        # Sektion [force_private] einlesen (Schlüssel = ARTIST-Tag)
        if 'force_private' in config:
            for key in config.options('force_private'):
                val = config.get('force_private', key, fallback='true')
                if val.lower() in ('true', '1', 'yes', 'on', ''):
                    force_private.add(key.strip().lower())

        # Sektion [split_hours] einlesen (Schlüssel = ARTIST-Tag, Wert = Stunden)
        if 'split_hours' in config:
            for key in config.options('split_hours'):
                _add_artist_split(split_hours_artists, key, config.get('split_hours', key), '[split_hours]')

    # --- Step 2: Umgebungsvariablen verarbeiten (Höchste Priorität) ---
    # "or": eine leere Variable (z.B. `IN_DIR=` in .env) gilt als nicht gesetzt
    IN_DIR = os.environ.get('IN_DIR') or in_dir
    WORK_DIR = os.environ.get('WORK_DIR') or work_dir
    DONE_DIR = os.environ.get('DONE_DIR') or done_dir
    CORRUPT_DIR = os.environ.get('CORRUPT_DIR') or corrupt_dir
    RETRY_DIR = os.environ.get('RETRY_DIR') or retry_dir
    if os.environ.get('LOG_FILE'):
        log_file_explicit = True
    LOG_FILE = os.environ.get('LOG_FILE') or log_file
    LOG_FILE_EXPLICIT = log_file_explicit
    CREDENTIALS_FILE = os.environ.get('CREDENTIALS_FILE') or credentials_file

    VIDEO_PRIVACY = os.environ.get('VIDEO_PRIVACY') or video_privacy
    VIDEO_LANGUAGE = os.environ.get('VIDEO_LANGUAGE', video_language)
    PLAYLIST_NAME = os.environ.get('PLAYLIST_NAME', playlist_name)
    DEFAULT_DESCRIPTION = os.environ.get('DEFAULT_DESCRIPTION', default_description)
    DEFAULT_TAGS = os.environ.get('DEFAULT_TAGS', default_tags)
    DEFAULT_CATEGORY = os.environ.get('DEFAULT_CATEGORY', default_category)

    if 'ENABLE_DYNAMIC_PLAYLISTS' in os.environ:
        DYNAMIC_PLAYLISTS = os.environ['ENABLE_DYNAMIC_PLAYLISTS'].lower() in ('1', 'true', 'yes', 'on')
    else:
        DYNAMIC_PLAYLISTS = dynamic_playlists

    if 'ADD_START_TIME_TO_DESCRIPTION' in os.environ:
        ADD_START_TIME_TO_DESCRIPTION = os.environ['ADD_START_TIME_TO_DESCRIPTION'].lower() in ('1', 'true', 'yes', 'on')
    else:
        ADD_START_TIME_TO_DESCRIPTION = add_start_time_to_description

    if 'ENABLE_DESCRIPTION_CENSOR' in os.environ:
        ENABLE_DESCRIPTION_CENSOR = os.environ['ENABLE_DESCRIPTION_CENSOR'].lower() in ('1', 'true', 'yes', 'on')
    else:
        ENABLE_DESCRIPTION_CENSOR = enable_description_censor

    if 'DESCRIPTION_BLACKLIST' in os.environ:
        _env_bl = os.environ['DESCRIPTION_BLACKLIST']
        for w in _env_bl.split(','):
            cleaned = w.strip().lower()
            if cleaned:
                combined_blacklist.add(cleaned)

    DESCRIPTION_BLACKLIST = sorted(combined_blacklist)

    if 'FORCE_PRIVATE_ARTISTS' in os.environ:
        for a in os.environ['FORCE_PRIVATE_ARTISTS'].split(','):
            cleaned = a.strip().lower()
            if cleaned:
                force_private.add(cleaned)
    FORCE_PRIVATE_ARTISTS = sorted(force_private)

    ALLOW_EMBEDDING = allow_embedding
    AUTO_GENERATE_THUMBNAIL = auto_generate_thumbnail
    AUTO_THUMB_MIN_SEC = auto_thumb_min_sec
    AUTO_THUMB_MAX_SEC = auto_thumb_max_sec
    ALLOW_OVERWRITE = allow_overwrite

    if 'DONE_RETENTION_DAYS' in os.environ:
        try:
            done_retention_days = int(os.environ['DONE_RETENTION_DAYS'])
        except ValueError:
            logger.warning(
                f"Ungültiger Wert für DONE_RETENTION_DAYS ({os.environ['DONE_RETENTION_DAYS']!r}), "
                f"behalte {done_retention_days}."
            )
    DONE_RETENTION_DAYS = max(0, done_retention_days)

    if 'INCOMING_SETTLE_SECONDS' in os.environ:
        try:
            incoming_settle_sec = int(os.environ['INCOMING_SETTLE_SECONDS'])
        except ValueError:
            logger.warning(
                f"Ungültiger Wert für INCOMING_SETTLE_SECONDS ({os.environ['INCOMING_SETTLE_SECONDS']!r}), "
                f"behalte {incoming_settle_sec}."
            )
    INCOMING_SETTLE_SEC = max(0, incoming_settle_sec)

    if 'SPLIT_HOURS' in os.environ:
        segment_time_sec = _parse_split_hours(os.environ['SPLIT_HOURS'], segment_time_sec, 'SPLIT_HOURS')
    if segment_time_sec != SEGMENT_TIME_SEC and segment_time_sec > YOUTUBE_MAX_DURATION_SEC:
        logger.warning(
            f"split_hours = {segment_time_sec / 3600:g} liegt über dem YouTube-Limit von 12 Stunden, "
            "längere Teile lehnt YouTube ab."
        )
    SEGMENT_TIME_SEC = segment_time_sec

    # Semikolon als Trenner, da das Komma auch Dezimaltrenner sein darf (2,5)
    if 'SPLIT_HOURS_ARTISTS' in os.environ:
        for entry in os.environ['SPLIT_HOURS_ARTISTS'].split(';'):
            if not entry.strip():
                continue
            artist, sep, value = entry.partition('=')
            if not sep:
                logger.warning(f"Ungültiger Eintrag in SPLIT_HOURS_ARTISTS ({entry.strip()!r}), erwartet artist=stunden.")
                continue
            _add_artist_split(split_hours_artists, artist, value, 'SPLIT_HOURS_ARTISTS')
    SPLIT_HOURS_ARTISTS = split_hours_artists


# Hardcoded-Defaults vor dem ersten Laden festhalten, damit use_config_file()
# eine eigene Config ohne Reste der System-Config laden kann - load_configuration()
# startet sonst immer von den aktuellen Werten (Hot-Reload-Semantik).
_DEFAULTS = copy.deepcopy({name: value for name, value in globals().items() if name.isupper()})


def use_config_file(path):
    """
    -f/--config: Ersetzt die System-Config (upload.conf + conf.d) für diesen
    Prozess durch genau eine eigene Datei. Alle Werte gehen zuerst auf die
    Hardcoded-Defaults zurück, die System-Config wird also nicht mit der
    eigenen gemischt; Umgebungsvariablen gelten weiterhin. Auch ein späterer
    Hot-Reload (Dämon) liest danach nur noch diese Datei.
    """
    global CONF_PATH, CONF_D_DIR
    globals().update(copy.deepcopy(_DEFAULTS))
    CONF_PATH = path
    CONF_D_DIR = ""
    load_configuration(log_changes=False)


# Initiales Laden beim Scriptstart ausführen
load_configuration(log_changes=False)
