"""
YouTube Data API v3 Integration: OAuth-Token-Refresh, Resumable Upload (rohe
REST-API, kein google-api-python-client) und Playlist-Zuweisung.
"""

import contextlib
import json
import logging
import os
import sys
import time
import webbrowser

import requests

from yt_upload import config
from yt_upload.healthcheck import write_heartbeat
from yt_upload.text_utils import (
    get_valid_category_id,
    normalize_recording_date,
    parse_location,
    sanitize_text,
    truncate_title,
)

logger = logging.getLogger(__name__)


def _is_systemd_credential(path: str) -> bool:
    """
    Erkennt, ob path innerhalb des von systemd verwalteten $CREDENTIALS_DIRECTORY
    liegt (LoadCredential=/LoadCredentialEncrypted=, siehe README). Seit systemd
    >= 254.3 werden solche Dateien nicht mehr per klassischem chmod abgesichert,
    sondern per ACL: Owner ist meist root, ein zusätzlicher ACL-Eintrag
    ("user:<dienst-user>:r--") gewährt exklusiv dem Dienst-User Lesezugriff -
    st_mode zeigt dabei bewusst 0440 ("-r--r-----+", das "+" markiert die ACL),
    obwohl kein anderer User tatsächlich lesen kann (siehe
    https://github.com/systemd/systemd/issues/29435). Ein reiner st_mode-Check
    würde 0440 fälschlich als "zu offen" werten. Das CREDENTIALS_DIRECTORY selbst
    ist außerdem ein read-only tmpfs, nur in der Mount-Namespace dieses einen
    Diensts sichtbar - ein chmod-Versuch schlägt dort ohnehin mit EROFS fehl.
    """
    credentials_dir = os.environ.get('CREDENTIALS_DIRECTORY')
    if not credentials_dir:
        return False
    normalized_dir = os.path.abspath(credentials_dir).rstrip(os.sep) + os.sep
    return os.path.abspath(path).startswith(normalized_dir)


def get_access_token(cred_file=None, client_secrets_file=None):
    """
    Generiert mittels Refresh-Token einen frischen OAuth2 Access Token bei Google.
    Liest dazu die Client-Credentials aus der JSON-Datei ein.
    """
    target_cred = cred_file or config.CREDENTIALS_FILE
    if not os.path.exists(target_cred):
        raise FileNotFoundError(f"Credentials-Datei nicht gefunden: {target_cred}")

    # Sicherheits-Check: Datei enthält Client-Secret & Refresh-Token im Klartext,
    # daher sollte sie nicht für Gruppe/Andere lesbar sein. Übersprungen für von
    # systemd verwaltete Credentials (siehe _is_systemd_credential()) - dort ist
    # der Zugriff bereits per ACL abgesichert, ein chmod wäre dort sowohl
    # unwirksam (read-only tmpfs) als auch fachlich falsch (0440 ist der von
    # systemd selbst gesetzte, korrekte Wert).
    if not _is_systemd_credential(target_cred):
        try:
            current_mode = os.stat(target_cred).st_mode
            if current_mode & 0o077:
                try:
                    os.chmod(target_cred, 0o600)
                    logger.warning(f"Credentials-Datei {target_cred} war zu offen berechtigt, auf 600 korrigiert.")
                except OSError as chmod_err:
                    logger.warning(f"Credentials-Datei {target_cred} ist zu offen berechtigt und konnte nicht korrigiert werden: {chmod_err}")
        except OSError:
            pass

    with open(target_cred, encoding="utf-8") as f:
        data = json.load(f)

    client_data = data
    if client_secrets_file:
        with open(client_secrets_file, encoding="utf-8") as f:
            client_data = json.load(f)

    # Extrahiere IDs aus verschiedenen möglichen JSON-Strukturen (installed/web/flat)
    client_id = client_data.get("client_id") or client_data.get("installed", {}).get("client_id") or client_data.get("web", {}).get("client_id")
    client_secret = client_data.get("client_secret") or client_data.get("installed", {}).get("client_secret") or client_data.get("web", {}).get("client_secret")
    refresh_token = data.get("refresh_token")

    if not all([client_id, client_secret, refresh_token]):
        raise ValueError(f"OAuth-Credentials in {target_cred} unvollständig (client_id, client_secret oder refresh_token fehlt).")

    # Sende Token-Refresh Request an Google OAuth 2.0 Endpoint
    token_url = "https://oauth2.googleapis.com/token"
    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }

    res = requests.post(token_url, data=payload, timeout=30)
    if res.status_code != 200:
        try:
            oauth_error = res.json().get("error")
        except (ValueError, AttributeError):
            oauth_error = None

        # invalid_grant heisst: der Refresh-Token wurde von Google widerrufen oder ist
        # abgelaufen (z.B. nach 6 Monaten Inaktivitaet, oder weil die OAuth-App noch im
        # Testing-Modus ist und die 7-Tage-Grenze ueberschritten wurde) - das behebt sich
        # NIE von selbst durch Retrying, sondern erfordert einen manuellen "get-token"-Lauf.
        if oauth_error == "invalid_grant":
            raise RefreshTokenRevokedError(
                f"Refresh-Token in {target_cred} wurde von Google widerrufen oder ist abgelaufen "
                f"(invalid_grant) - 'get-token' erneut ausführen, um die Datei neu zu erzeugen."
            )

        raise TransientUploadError(f"Fehler beim Erneuern des Access Tokens: {res.text}")

    return res.json().get("access_token")


class PermanentUploadError(RuntimeError):
    """Wird bei dauerhaften (nicht behebbaren) API-Fehlern ausgelöst, um sinnloses Retrying zu vermeiden."""


class RefreshTokenRevokedError(PermanentUploadError):
    """
    Der Refresh-Token ist dauerhaft ungültig (Google invalid_grant) - erbt bewusst von
    PermanentUploadError, damit die Chunk-Upload-Retry-Schleife (die PermanentUploadError
    explizit unretried durchreicht) hier nicht 5x sinnlos einen neuen Token anfragt, der
    garantiert wieder denselben Fehler liefert.
    """


class QuotaExceededError(PermanentUploadError):
    """
    Ein externes Zeit-/Kontingent-Limit (tägliches API-Kontingent oder Kanal-Upload-Limit)
    wurde erreicht - KEIN Problem mit der Videodatei selbst, löst sich von allein wieder
    auf (API-Kontingent-Reset Mitternacht Pacific Time bzw. Upload-Limit ~24h später).
    Eigene Klasse, damit pipeline.py eine deswegen fehlgeschlagene Datei nach RETRY_DIR
    statt CORRUPT_DIR verschieben kann.
    """


class AuthorizationError(PermanentUploadError):
    """Zugangsdaten fehlen/sind unbrauchbar oder das Konto darf gerade nicht hochladen (401/403)."""


class SessionExpiredError(PermanentUploadError):
    """Google kennt die Upload-Session nicht mehr (404/410) - nur ein ganz neuer Upload hilft."""


class TransientUploadError(RuntimeError):
    """Netz-/Serverproblem, das auch nach allen Wiederholungen noch bestand."""


# Fehler, die nichts mit der Videodatei zu tun haben: pipeline.py verschiebt
# die Datei dann nach RETRY_DIR statt CORRUPT_DIR.
RETRY_LATER_ERRORS = (
    QuotaExceededError, RefreshTokenRevokedError, AuthorizationError, SessionExpiredError,
    TransientUploadError, requests.exceptions.RequestException,
)


# reason-Werte, die ein Kontingent-/Limit-Problem statt eines Content-Problems anzeigen,
# siehe https://developers.google.com/youtube/v3/docs/errors (videos.insert)
_QUOTA_403_REASONS = {"quotaExceeded"}
_QUOTA_400_REASONS = {"uploadLimitExceeded", "dailyLimitExceeded"}


# Reasons, für die Googles eigener google-api-python-client bei 403 tatsächlich
# retryt (siehe dessen _should_retry_response()) - alles andere (quotaExceeded,
# forbidden, insufficientPermissions, uploadLimitExceeded, forbiddenLicenseSetting,
# forbiddenPrivacySetting, ...) ist KEIN abgelaufener Token und löst sich durch
# Refresh+Retry nicht auf, siehe https://developers.google.com/youtube/v3/docs/errors
_RETRYABLE_403_REASONS = {"userRateLimitExceeded", "rateLimitExceeded"}


# 403-Gründe, die an den Upload-Einstellungen liegen und nicht am Konto
_SETTINGS_403_REASONS = {"forbiddenLicenseSetting", "forbiddenPrivacySetting"}


def _error_class_for_403(reason):
    if reason in _QUOTA_403_REASONS | _QUOTA_400_REASONS:
        return QuotaExceededError
    if reason in _RETRYABLE_403_REASONS:
        return TransientUploadError
    return PermanentUploadError if reason in _SETTINGS_403_REASONS else AuthorizationError


def _parse_api_error(response_text):
    """
    Extrahiert reason/message aus Googles Standard-Fehlerstruktur
    (`{"error": {"errors": [{"reason": ..., "message": ...}], "message": ...}}`).
    Gibt (reason, message) zurück, beides None falls das JSON nicht passt.
    """
    try:
        error_obj = json.loads(response_text).get("error", {})
    except (ValueError, AttributeError):
        return None, None

    reason = None
    errors = error_obj.get("errors")
    if isinstance(errors, list) and errors:
        reason = errors[0].get("reason")

    return reason, error_obj.get("message")


class _UploadProgressBar:
    """
    Live-Fortschrittsbalken auf stderr fuer interaktive Uploads (Vorbild:
    tokland/youtube-upload's progressbar2-Widget aus Percentage/Bar/
    FileTransferSpeed/DataSize/ETA). Bewusst ohne die zusaetzliche
    progressbar2-Dependency von Hand nachgebaut - dieses Projekt haelt sich
    schon bei requests bewusst an minimale, per apt/apk statt PyPI
    installierbare Abhaengigkeiten, und fuer eine reine Terminal-Optik lohnt
    sich das Docker-Paketierungs-Gedoens (3 Dockerfile-Varianten + Bare-Metal)
    nicht. Aktualisiert sich nur bei Chunk-Grenzen (siehe --chunksize) - fuer
    einen glatteren Balken kleinere Chunksize waehlen.
    """

    BAR_WIDTH = 30

    def __init__(self, total_bytes):
        self.total_bytes = total_bytes
        self.start_time = time.monotonic()

    def update(self, uploaded_bytes):
        elapsed = max(time.monotonic() - self.start_time, 0.001)
        speed = uploaded_bytes / elapsed
        pct = min(uploaded_bytes / self.total_bytes, 1.0) if self.total_bytes else 1.0
        filled = int(self.BAR_WIDTH * pct)
        bar = "#" * filled + "-" * (self.BAR_WIDTH - filled)
        remaining_bytes = max(self.total_bytes - uploaded_bytes, 0)
        eta_sec = int(remaining_bytes / speed) if speed > 0 else 0
        eta = f"{eta_sec // 3600:02d}:{eta_sec // 60 % 60:02d}:{eta_sec % 60:02d}"
        sys.stderr.write(
            f"\r[{bar}] {pct * 100:5.1f}% "
            f"{speed / (1024 * 1024):6.2f} MB/s "
            f"{uploaded_bytes / (1024 * 1024):8.1f}/{self.total_bytes / (1024 * 1024):.1f} MB "
            f"ETA {eta}"
        )
        sys.stderr.flush()

    def finish(self):
        self.update(self.total_bytes)
        sys.stderr.write("\n")
        sys.stderr.flush()


def _probe_upload_offset(session, upload_url, access_token, file_size, timeout=60):
    """
    Fragt bei einem unklaren Chunk-Fehler (z.B. "Failed to parse Content-Range
    header" - ein bekannter, gelegentlich transienter Ausrutscher der YouTube-
    API, kein echter Client-Bug) den tatsächlichen Stand der Resumable-Upload-
    Session bei Google ab, statt blind erneut zu senden oder sofort
    aufzugeben: leerer PUT-Body mit `Content-Range: bytes */{file_size}` ist
    laut Google-Doku das vorgesehene Verfahren, um den echten Server-Offset
    zu erfragen. Gibt (video_id, uploaded_bytes) zurück - video_id ist None,
    solange der Upload laut Server noch nicht abgeschlossen ist.
    """
    probe_headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Range": f"bytes */{file_size}",
        "Content-Length": "0",
    }
    probe_res = session.put(upload_url, headers=probe_headers, data=b"", timeout=timeout)

    if probe_res.status_code in (200, 201):
        return probe_res.json().get("id"), file_size

    if probe_res.status_code == 308:
        range_hdr = probe_res.headers.get("Range")
        if range_hdr and "-" in range_hdr:
            try:
                return None, int(range_hdr.split("-")[1]) + 1
            except (ValueError, IndexError):
                pass
        return None, 0

    raise TransientUploadError(f"Status-Check fehlgeschlagen ({probe_res.status_code}): {probe_res.text[:500]}")


def add_video_to_playlist(video_id, playlist_name, access_token, privacy=config.VIDEO_PRIVACY,
                           cred_file=None, client_secrets_file=None):
    """
    Sucht eine Playlist anhand ihres Namens. Erstellt diese, falls nicht vorhanden,
    und fügt das hochgeladene Video hinzu (inkl. Retry-Logik bei temporären API-Fehlern).
    Erneuert den Access-Token automatisch bei 401 (z.B. nach sehr langen Uploads); 403 wird
    separat nach `reason` behandelt (siehe upload_single_video()).
    """
    if not playlist_name or not video_id:
        return False

    headers = {"Authorization": f"Bearer {access_token}"}

    def _refresh_token_if_possible():
        """Versucht, den Token zu erneuern; gibt True zurück, wenn headers aktualisiert wurden."""
        try:
            new_token = get_access_token(cred_file, client_secrets_file)
            headers["Authorization"] = f"Bearer {new_token}"
            return True
        # RuntimeError deckt hier auch RefreshTokenRevokedError/PermanentUploadError ab - ein
        # widerrufener Refresh-Token darf die bereits erfolgreiche Video-Upload-Rückgabe nicht
        # zum Absturz bringen, Playlist-Zuweisung ist rein optional (siehe Docstring oben).
        except (OSError, ValueError, KeyError, RuntimeError, requests.exceptions.RequestException) as e:
            logger.warning(f"Token-Refresh für Playlist-Zuweisung fehlgeschlagen: {e}")
            return False

    try:
        playlist_id = None
        next_page = None
        auth_retry_used = False

        # Durchsuche bestehende Playlists des Nutzers
        list_attempt = 1
        while True:
            list_url = "https://www.googleapis.com/youtube/v3/playlists?part=snippet&mine=true&maxResults=50"
            if next_page:
                list_url += f"&pageToken={next_page}"

            res = requests.get(list_url, headers=headers, timeout=30)

            if res.status_code == 401 and not auth_retry_used:
                logger.warning("Playlist-Abruf: Token abgelaufen, erneuere und versuche erneut...")
                auth_retry_used = True
                if _refresh_token_if_possible():
                    continue
                logger.warning(f"Konnte Playlists nicht abrufen ({res.status_code}): {res.text}")
                return False

            if res.status_code in (429, 500, 502, 503, 504) and list_attempt < 3:
                logger.warning(f"YouTube API meldet {res.status_code} beim Playlist-Abruf. Retry {list_attempt}/3...")
                time.sleep(3 * list_attempt)
                list_attempt += 1
                continue

            if res.status_code == 200:
                data = res.json()
                for item in data.get("items", []):
                    if item["snippet"]["title"].lower() == playlist_name.lower():
                        playlist_id = item["id"]
                        break
                if playlist_id:
                    break
                next_page = data.get("nextPageToken")
                if not next_page:
                    break
            else:
                # 403 hier ist kein automatischer Token-Ablauf mehr (siehe Upload-Pfad) -
                # reason mitloggen statt blind mit neuem Token zu retryen.
                reason, message = _parse_api_error(res.text)
                detail = f"{reason}: {message}" if reason else res.text
                logger.warning(
                    f"Konnte Playlists nicht abrufen ({res.status_code}): {detail}. "
                    f"Video {video_id} wurde '{playlist_name}' nicht zugeordnet."
                )
                # Nicht neu anlegen: die Playlist existiert vermutlich schon
                return False

        # Falls Playlist nicht existiert, erstelle sie neu
        if not playlist_id:
            create_url = "https://www.googleapis.com/youtube/v3/playlists?part=snippet,status"
            create_body = {
                "snippet": {"title": playlist_name, "description": "Automatisch erstellt"},
                "status": {"privacyStatus": privacy}
            }
            create_res = requests.post(create_url, headers=headers, json=create_body, timeout=30)
            if create_res.status_code == 401 and not auth_retry_used:
                logger.warning("Playlist-Erstellung: Token abgelaufen, erneuere und versuche erneut...")
                auth_retry_used = True
                if _refresh_token_if_possible():
                    create_res = requests.post(create_url, headers=headers, json=create_body, timeout=30)
            if create_res.status_code in (200, 201):
                playlist_id = create_res.json().get("id")
            elif create_res.status_code not in (200, 201):
                reason, message = _parse_api_error(create_res.text)
                detail = f"{reason}: {message}" if reason else create_res.text
                logger.warning(f"Konnte Playlist nicht erstellen ({create_res.status_code}): {detail}")

        # Video der Playlist zuweisen
        if playlist_id:
            item_url = "https://www.googleapis.com/youtube/v3/playlistItems?part=snippet"
            item_body = {
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id}
                }
            }

            max_retries = 3
            retry_delay = 3

            for attempt in range(1, max_retries + 1):
                item_res = requests.post(item_url, headers=headers, json=item_body, timeout=30)

                if item_res.status_code == 401 and not auth_retry_used:
                    logger.warning("Playlist-Zuweisung: Token abgelaufen, erneuere und versuche erneut...")
                    auth_retry_used = True
                    if _refresh_token_if_possible():
                        continue

                if item_res.status_code in (200, 201):
                    logger.info(f"Video {video_id} erfolgreich zur Playlist '{playlist_name}' hinzugefügt.")
                    return True

                # 403 ist kein automatischer Token-Ablauf mehr - nur echte Rate-Limits
                # (Google-SDK-Konvention) rechtfertigen Retry, alles andere (quotaExceeded,
                # forbidden, ...) sofort als endgültig behandeln.
                retryable_403 = False
                if item_res.status_code == 403:
                    reason_403, _ = _parse_api_error(item_res.text)
                    retryable_403 = reason_403 in _RETRYABLE_403_REASONS

                if (item_res.status_code in (409, 429, 500, 502, 503, 504) or retryable_403) and attempt < max_retries:
                    logger.warning(
                        f"YouTube API meldet {item_res.status_code} beim Playlist-Assignment. "
                        f"Retry {attempt}/{max_retries} in {retry_delay}s..."
                    )
                    time.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    reason, message = _parse_api_error(item_res.text)
                    detail = f"{reason}: {message}" if reason else item_res.text
                    logger.warning(f"Video konnte Playlist nicht hinzugefügt werden: {detail}")
                    break

    # RuntimeError deckt hier auch RefreshTokenRevokedError/PermanentUploadError ab, falls
    # _refresh_token_if_possible() darüber hinaus doch mal durchschlagen sollte.
    except (requests.exceptions.RequestException, ValueError, KeyError, RuntimeError, OSError) as e:
        logger.error(f"Fehler bei Playlist-API: {e}")
    return False


def _align_to_chunk_unit(uploaded_bytes, file_size):
    """Rundet einen Zwischen-Offset auf die von YouTube geforderte 256-KiB-Grenze ab."""
    if uploaded_bytes < file_size and uploaded_bytes % config.CHUNK_UNIT_BYTES != 0:
        return (uploaded_bytes // config.CHUNK_UNIT_BYTES) * config.CHUNK_UNIT_BYTES
    return uploaded_bytes


def _clean_tags(tags):
    """Säubert Tags (Liste oder Komma-String) und hält YouTubes Limits ein (je 100, gesamt 400 Zeichen)."""
    if isinstance(tags, list):
        tags_list = tags
    elif isinstance(tags, str) and tags:
        tags_list = [t.strip() for t in tags.split(",") if t.strip()]
    else:
        tags_list = []

    final_tags = []
    current_length = 0
    # Zählweise der API: Tags mit Leerzeichen gelten als in Anführungszeichen gesetzt
    quoted_length = 0
    for tag in tags_list:
        sanitized_tag = sanitize_text(str(tag)).strip()
        if not sanitized_tag or len(sanitized_tag) > 100:
            continue
        quoted_cost = len(sanitized_tag) + 1 + (2 if " " in sanitized_tag else 0)
        if current_length + len(sanitized_tag) + 1 <= 400 and quoted_length + quoted_cost <= 500:
            final_tags.append(sanitized_tag)
            quoted_length += quoted_cost
            current_length += len(sanitized_tag) + 1
    return final_tags


def _build_metadata(title, desc, category, tags, rec_date, location, privacy, publish_at,
                    license_type, default_lang, default_audio_lang, embeddable):
    """Baut den Metadaten-Body (snippet/status/recordingDetails) für die Session-Init."""
    snippet = {
        "title": title,
        "description": desc or "",
        "categoryId": str(get_valid_category_id(category) or "22"),
    }

    final_tags = _clean_tags(tags)
    if final_tags:
        snippet["tags"] = final_tags

    if default_lang:
        snippet["defaultLanguage"] = default_lang
    if default_audio_lang:
        snippet["defaultAudioLanguage"] = default_audio_lang

    status = {
        "privacyStatus": privacy,
        "embeddable": embeddable,
        "license": license_type,
    }
    if publish_at:
        status["publishAt"] = publish_at

    metadata_body = {
        "snippet": snippet,
        "status": status,
    }

    recording_details = {}
    if rec_date:
        recording_details["recordingDate"] = normalize_recording_date(rec_date)
    parsed_loc = parse_location(location) if isinstance(location, str) else location
    if parsed_loc:
        recording_details["location"] = parsed_loc
    if recording_details:
        metadata_body["recordingDetails"] = recording_details

    return metadata_body


def _init_upload_session(session, metadata_body, file_size, access_token, cred_file, client_secrets_file):
    """Initialisiert die Resumable-Upload-Session und gibt die Upload-URL zurück."""
    parts = "snippet,status"
    if "recordingDetails" in metadata_body:
        parts += ",recordingDetails"

    init_url = f"https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part={parts}"
    init_headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(file_size),
        "X-Upload-Content-Type": "video/*"
    }

    logger.info("Initialisiere Resumable Upload Session...")

    init_max_retries = 3
    for init_attempt in range(1, init_max_retries + 1):
        try:
            init_res = session.post(init_url, headers=init_headers, json=metadata_body, timeout=60)
        except requests.exceptions.RequestException as e:
            logger.warning(f"Netzwerkfehler bei Session-Init (Versuch {init_attempt}/{init_max_retries}): {e}")
            if init_attempt < init_max_retries:
                time.sleep(2 ** init_attempt)
                continue
            raise TransientUploadError(f"Session-Init nach {init_max_retries} Versuchen fehlgeschlagen: {e}") from e

        if init_res.status_code == 200:
            upload_url = init_res.headers.get("Location")
            if not upload_url:
                raise RuntimeError("Keine Upload-Location im Header erhalten.")
            return upload_url

        is_last_attempt = init_attempt == init_max_retries

        # Token abgelaufen: erneuern und erneut versuchen
        if init_res.status_code == 401 and not is_last_attempt:
            access_token = get_access_token(cred_file, client_secrets_file)
            init_headers["Authorization"] = f"Bearer {access_token}"
            continue

        # 403 ist nicht automatisch ein abgelaufener Token - nur echte Rate-Limits rechtfertigen Retry.
        if init_res.status_code == 403:
            reason, message = _parse_api_error(init_res.text)
            if reason in _RETRYABLE_403_REASONS and not is_last_attempt:
                logger.warning(
                    f"YouTube API meldet Rate-Limit ({reason}) bei Session-Init. "
                    f"Retry {init_attempt}/{init_max_retries} in {2 ** init_attempt}s..."
                )
                time.sleep(2 ** init_attempt)
                continue
            raise _error_class_for_403(reason)(
                f"Nicht behebbarer 403-Fehler bei Session-Init ({reason or 'unbekannt'}): {message or init_res.text[:500]}"
            )

        # Transiente Server-Fehler (inkl. 429 Rate-Limit): mit Backoff erneut versuchen
        if init_res.status_code in (429, 500, 502, 503, 504) and not is_last_attempt:
            logger.warning(
                f"YouTube API meldet {init_res.status_code} bei Session-Init. "
                f"Retry {init_attempt}/{init_max_retries} in {2 ** init_attempt}s..."
            )
            time.sleep(2 ** init_attempt)
            continue

        reason, message = _parse_api_error(init_res.text)
        detail = f"{reason}: {message}" if reason else init_res.text[:500]
        if init_res.status_code == 401:
            error_cls = AuthorizationError
        elif reason in _QUOTA_400_REASONS:
            error_cls = QuotaExceededError
        elif 400 <= init_res.status_code < 500 and init_res.status_code != 429:
            error_cls = PermanentUploadError
        else:
            error_cls = TransientUploadError
        raise error_cls(f"Session-Init fehlgeschlagen ({init_res.status_code}): {detail}")


def _evaluate_chunk_response(put_res, session, upload_url, access_token, file_size,
                             attempt, max_retries):
    """
    Wertet die Antwort auf einen Chunk-PUT aus. Gibt (video_id, uploaded_bytes)
    zurück, wenn der Chunk angekommen ist (video_id ist nur bei abgeschlossenem
    Upload gesetzt). Wirft RuntimeError als Retry-Signal und PermanentUploadError
    (bzw. QuotaExceededError) bei nicht behebbaren Fehlern. 401 behandelt der Aufrufer.
    """
    # 200/201: Upload vollständig abgeschlossen
    if put_res.status_code in (200, 201):
        video_id = put_res.json().get("id")
        logger.info(f"Upload ERFOLGREICH abgeschlossen! Video-ID: {video_id}")
        return video_id, file_size

    # 308: Chunk empfangen, Upload noch unvollständig
    if put_res.status_code == 308:
        # Ohne Range-Header hat der Server laut API-Doku noch nichts gespeichert
        range_hdr = put_res.headers.get("Range")
        new_offset = 0
        if range_hdr and "-" in range_hdr:
            with contextlib.suppress(ValueError, IndexError):
                new_offset = int(range_hdr.split("-")[1]) + 1

        aligned = _align_to_chunk_unit(new_offset, file_size)
        if aligned != new_offset:
            logger.warning(f"Offset korrigiert auf 256-KiB-Grenze: {aligned} Bytes")

        # Fortschritt IMMER auch als Log-Zeile ausgeben, nicht nur über den Live-Balken:
        # Container mit `tty: true` melden isatty()=True auch im Daemon-Betrieb, der
        # \r-Balken landet aber nie im Logger/in `docker logs`.
        pct = (aligned / file_size) * 100
        logger.info(f"Fortschritt: {aligned / (1024 * 1024):.1f} / {file_size / (1024 * 1024):.1f} MB ({pct:.1f}%)")
        return None, aligned

    # 403 ist nicht automatisch ein abgelaufener Token - nur echte Rate-Limits
    # (Google-SDK-Konvention) rechtfertigen Retry.
    if put_res.status_code == 403:
        reason, message = _parse_api_error(put_res.text)
        if reason in _RETRYABLE_403_REASONS:
            raise RuntimeError(f"Rate-Limit ({reason}), versuche erneut...")
        raise _error_class_for_403(reason)(
            f"Nicht behebbarer 403-Fehler ({reason or 'unbekannt'}): {message or put_res.text[:500]}"
        )

    logger.error(
        f"Unerwarteter Status {put_res.status_code} beim Chunk-Upload "
        f"(Versuch {attempt}/{max_retries}): {put_res.text[:500]}"
    )

    # "Failed to parse Content-Range header": bekannter, gelegentlich transienter
    # Ausrutscher der YouTube-API - tatsächlichen Serverstand abfragen und dort weitermachen.
    if put_res.status_code == 400 and "Content-Range" in put_res.text:
        try:
            probe_video_id, probe_uploaded = _probe_upload_offset(
                session, upload_url, access_token, file_size
            )
        except (requests.exceptions.RequestException, RuntimeError) as probe_err:
            logger.warning(f"Status-Check nach Content-Range-Fehler fehlgeschlagen: {probe_err}")
        else:
            if probe_video_id:
                logger.info(f"Upload war laut Status-Check bereits abgeschlossen! Video-ID: {probe_video_id}")
                return probe_video_id, file_size

            aligned = _align_to_chunk_unit(probe_uploaded, file_size)
            logger.warning(
                "Content-Range-Fehler war vermutlich transient - Serverstand laut "
                f"Status-Check: {aligned / (1024 * 1024):.1f} MB. Setze fort..."
            )
            return None, aligned

    # Dauerhafte Client-Fehler (z.B. 400 invalidVideoMetadata/uploadLimitExceeded,
    # 404 Session weg) lassen sich durch Wiederholen nicht beheben.
    if 400 <= put_res.status_code < 500 and put_res.status_code not in (401, 403, 408, 429):
        reason, message = _parse_api_error(put_res.text)
        detail = f"{reason}: {message}" if reason else put_res.text[:500]
        if put_res.status_code in (404, 410):
            error_cls = SessionExpiredError
        else:
            error_cls = QuotaExceededError if reason in _QUOTA_400_REASONS else PermanentUploadError
        raise error_cls(f"Nicht behebbarer Fehler ({put_res.status_code}): {detail}")
    raise RuntimeError(f"Transienter Fehler ({put_res.status_code}), versuche erneut...")


def _upload_chunks(session, upload_url, file_path, file_size, chunksize, access_token,
                   cred_file, client_secrets_file):
    """Überträgt die Datei chunkweise in die Upload-Session und gibt die Video-ID zurück."""
    logger.info(f"Starte Chunk-Upload ({file_size / (1024 * 1024):.2f} MB) mit Chunksize {chunksize / (1024 * 1024):.1f} MB...")

    max_retries = 5
    video_id = None
    uploaded_bytes = 0
    best_offset = 0
    setbacks = 0
    progress_bar = _UploadProgressBar(file_size) if sys.stderr.isatty() else None

    with open(file_path, "rb") as f:
        while video_id is None and uploaded_bytes < file_size:
            chunk_start = uploaded_bytes
            f.seek(chunk_start)
            chunk = f.read(chunksize)
            chunk_end = chunk_start + len(chunk) - 1

            chunk_headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Range": f"bytes {chunk_start}-{chunk_end}/{file_size}",
                "Content-Type": "video/*"
            }

            for attempt in range(1, max_retries + 1):
                try:
                    put_res = session.put(upload_url, headers=chunk_headers, data=chunk, timeout=120)
                    if put_res.status_code == 401:
                        access_token = get_access_token(cred_file, client_secrets_file)
                        chunk_headers["Authorization"] = f"Bearer {access_token}"
                        raise RuntimeError("Token erneuert, versuche Chunk erneut...")
                    video_id, uploaded_bytes = _evaluate_chunk_response(
                        put_res, session, upload_url, access_token, file_size,
                        attempt, max_retries
                    )
                    break

                except PermanentUploadError:
                    raise  # nicht abfangen/retryen - direkt an den Aufrufer durchreichen

                except Exception as e:  # noqa: BLE001 - fängt hier bewusst auch selbst geworfene RuntimeErrors als Retry-Signal ab, nicht nur echte Netzwerkfehler
                    logger.warning(f"Fehler bei Chunk-Upload (Versuch {attempt}/{max_retries}): {e}")
                    time.sleep(2 ** attempt)
            else:
                raise TransientUploadError("Max Retries beim Upload überschritten.")

            # Kommt der Serverstand trotz angenommener Chunks nicht voran, nicht
            # endlos dasselbe senden
            if video_id is None and uploaded_bytes <= chunk_start:
                setbacks += 1
                if setbacks >= max_retries:
                    raise TransientUploadError(f"Upload kommt nicht voran (Serverstand {uploaded_bytes} von {file_size} Bytes).")
                time.sleep(2 ** setbacks)
            elif uploaded_bytes > best_offset:
                best_offset = uploaded_bytes
                setbacks = 0

            write_heartbeat()
            if progress_bar:
                if video_id:
                    progress_bar.finish()
                else:
                    progress_bar.update(uploaded_bytes)

    if video_id is None:
        # Alle Bytes bestätigt, aber keine Video-ID: ohne sie gilt der Upload
        # nicht als gelungen (das Original wanderte sonst nach DONE_DIR).
        video_id, _ = _probe_upload_offset(session, upload_url, access_token, file_size)
        if not video_id:
            raise TransientUploadError("Server hat alle Daten angenommen, aber keine Video-ID geliefert.")
        logger.info(f"Upload laut Status-Check abgeschlossen. Video-ID: {video_id}")

    return video_id


def _set_thumbnail(session, video_id, thumb_path, access_token, cred_file, client_secrets_file):
    """Lädt ein benutzerdefiniertes Thumbnail hoch. Fehler werden nur geloggt (optionaler Schritt)."""
    try:
        logger.info(f"Lade benutzerdefiniertes Thumbnail hoch: {thumb_path}")
        thumb_url = f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={video_id}"
        with open(thumb_path, "rb") as tf:
            thumb_bytes = tf.read()

        for thumb_attempt in (1, 2):
            t_res = session.post(
                thumb_url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "image/jpeg"
                },
                data=thumb_bytes,
                timeout=60
            )
            if t_res.status_code in (200, 201):
                logger.info("Thumbnail erfolgreich gesetzt.")
                return
            if t_res.status_code == 401 and thumb_attempt == 1:
                logger.warning("Thumbnail-Upload: Token abgelaufen, erneuere und versuche erneut...")
                access_token = get_access_token(cred_file, client_secrets_file)
                continue
            # 403 ist kein automatischer Token-Ablauf (z.B. "forbidden", wenn der Kanal
            # nicht für Custom-Thumbnails freigeschaltet ist) - reason mitloggen.
            reason, message = _parse_api_error(t_res.text)
            detail = f"{reason}: {message}" if reason else t_res.text
            logger.warning(f"Thumbnail-Upload fehlgeschlagen ({t_res.status_code}): {detail}")
            return
    # RuntimeError deckt hier auch RefreshTokenRevokedError/PermanentUploadError ab -
    # Thumbnail ist optional, darf den bereits erfolgreichen Upload nicht kippen.
    except (OSError, ValueError, KeyError, RuntimeError, requests.exceptions.RequestException) as te:
        logger.warning(f"Fehler beim Thumbnail-Setzen: {te}")


def upload_single_video(
    file_path,
    title,
    desc,
    category,
    tags,
    rec_date,
    thumb_path,
    playlist_name,
    privacy=config.VIDEO_PRIVACY,
    publish_at=None,
    license_type="youtube",
    location=None,
    default_lang=config.VIDEO_LANGUAGE,
    default_audio_lang=config.VIDEO_LANGUAGE,
    embeddable=config.ALLOW_EMBEDDING,
    cred_file=None,
    client_secrets_file=None,
    chunksize=config.DEFAULT_CHUNKSIZE,
    open_link=False
):
    """
    Führt den eigentlichen Upload über die Resumable Upload HTTP REST API von YouTube durch.
    Überträgt Metadaten, Chunks, gesetzte Thumbnails und verknüpft Playlists.
    """
    if not title:
        title = os.path.splitext(os.path.basename(file_path))[0]
    title = truncate_title(sanitize_text(title), max_length=100)

    if desc:
        desc = desc[:5000]

    if publish_at and privacy != "private":
        logger.info(f"Status wurde für geplanten Upload von '{privacy}' auf 'private' korrigiert.")
        privacy = "private"

    logger.info(f"Lade hoch via native HTTP REST API ({privacy}): {os.path.basename(file_path)}")

    file_size = os.path.getsize(file_path)
    try:
        access_token = get_access_token(cred_file, client_secrets_file)
    except requests.exceptions.RequestException:
        raise
    except (OSError, ValueError) as e:
        raise AuthorizationError(f"Zugangsdaten nicht nutzbar: {e}") from e

    session = requests.Session()

    # Ausrichtung der Chunksize an die von YouTube vorgeschriebene 256-KiB-Grenze
    if chunksize % config.CHUNK_UNIT_BYTES != 0:
        adjusted_chunksize = max(config.CHUNK_UNIT_BYTES, (chunksize // config.CHUNK_UNIT_BYTES) * config.CHUNK_UNIT_BYTES)
        logger.info(f"Chunksize angepasst auf Vielfaches von 256 KiB: {chunksize} -> {adjusted_chunksize} Bytes")
        chunksize = adjusted_chunksize

    metadata_body = _build_metadata(
        title, desc, category, tags, rec_date, location, privacy, publish_at,
        license_type, default_lang, default_audio_lang, embeddable
    )
    logger.debug(f"PAYLOAD DEBUG: {json.dumps(metadata_body, ensure_ascii=False)}")

    upload_url = _init_upload_session(
        session, metadata_body, file_size, access_token, cred_file, client_secrets_file
    )
    video_id = _upload_chunks(
        session, upload_url, file_path, file_size, chunksize, access_token,
        cred_file, client_secrets_file
    )

    # Post-Upload-Schritte: Bei sehr großen Dateien kann der Chunk-Upload allein schon die
    # Token-Lebensdauer (~1h) überschreiten - Token hier proaktiv erneuern.
    try:
        access_token = get_access_token(cred_file, client_secrets_file)
    # RuntimeError deckt hier auch RefreshTokenRevokedError/PermanentUploadError ab - der
    # Video-Upload ist bereits abgeschlossen, Thumbnail/Playlist sind rein optional.
    except (OSError, ValueError, KeyError, RuntimeError, requests.exceptions.RequestException) as refresh_err:
        logger.warning(f"Token-Refresh vor Post-Upload-Schritten fehlgeschlagen, verwende bestehenden Token: {refresh_err}")

    # Das generierte Thumbnail räumt pipeline.py am Ende auf: bei gesplitteten
    # Videos brauchen es auch die folgenden Teile noch.
    if video_id:
        if thumb_path and os.path.exists(thumb_path):
            _set_thumbnail(session, video_id, thumb_path, access_token, cred_file, client_secrets_file)

        if playlist_name:
            add_video_to_playlist(
                video_id, playlist_name, access_token, privacy,
                cred_file=cred_file, client_secrets_file=client_secrets_file
            )

        if open_link:
            v_url = f"https://www.youtube.com/watch?v={video_id}"
            logger.info(f"Öffne Browser-Link: {v_url}")
            # Auf einem Headless-Server ohne Browser wirft dies webbrowser.Error, was
            # den bereits erfolgreichen Upload sonst fälschlich als Fehlschlag markieren würde.
            try:
                webbrowser.open(v_url)
            except (webbrowser.Error, OSError) as e:
                logger.warning(f"Konnte Browser nicht öffnen ({e}): {v_url}")

    return video_id
