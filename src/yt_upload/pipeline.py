"""Orchestrierung: process_single_file() steuert eine einzelne Datei durch
Validierung, Metadaten-Extraktion, Splitting, Upload und Aufräumen."""

import datetime
import logging
import os
import shutil
import tempfile

from yt_upload import config
from yt_upload.fileutils import (
    cleanup_generated_thumbnail,
    cleanup_work_files,
    clear_segment_progress,
    is_file_settled,
    load_progress_segment_time,
    load_segment_progress,
    move_to_retry,
    resolve_target_path,
    save_segment_progress,
    seconds_since_last_change,
)
from yt_upload.media import (
    extract_metadata_and_thumb,
    is_file_ready_and_valid,
    split_video_if_needed,
)
from yt_upload.text_utils import (
    censor_text,
    format_recording_datetime,
    format_start_time_line,
    parse_start_time,
    sanitize_text,
    segment_start_time,
    truncate_title,
)
from yt_upload.youtube_api import QuotaExceededError, upload_single_video

logger = logging.getLogger(__name__)


def _quarantine_symlink(file_path, filename):
    """
    Verschiebt einen abgelehnten Symlink nach CORRUPT_DIR, OHNE ihn dabei
    jemals aufzulösen. shutil.move() würde bei einem Dateisystemwechsel
    zwischen IN_DIR und CORRUPT_DIR auf shutil.copy2() zurückfallen, das
    Symlinks standardmäßig dereferenziert (den Inhalt des Linkziels kopiert)
    - genau das Risiko, das process_single_file() mit der vorgelagerten
    is_symlink()-Prüfung eigentlich verhindern soll. os.rename() bewegt den
    Symlink selbst; schlägt das fehl (anderes Dateisystem), wird der Link am
    Ziel identisch nachgebildet statt aufgelöst.
    """
    target_corrupt = resolve_target_path(config.CORRUPT_DIR, filename)
    try:
        os.rename(file_path, target_corrupt)
    except OSError:
        os.symlink(os.readlink(file_path), target_corrupt)
        os.unlink(file_path)
    return target_corrupt


def _arg(args, name, default=None):
    """Liefert args.<name>, falls gesetzt (truthy), sonst default. args darf None sein."""
    value = getattr(args, name, None)
    return value if value else default


def _choose_segment_time(args, meta, manage_files):
    """
    Split-Länge in Sekunden (0 = nicht splitten) für eine neue Verarbeitung:
    --split-hours -> manueller Aufruf ohne --split-hours: nie splitten ->
    [split_hours]-Eintrag für den ARTIST-Tag -> split_hours/SPLIT_HOURS.
    """
    cli_value = getattr(args, "split_time_sec", None)
    if cli_value is not None:
        return cli_value
    if not manage_files:
        # Manueller Datei-Upload: nur splitten, wenn ausdrücklich verlangt
        return 0
    artist = (meta.get("artist") or "").strip().lower()
    if artist and artist in config.SPLIT_HOURS_ARTISTS:
        seconds = config.SPLIT_HOURS_ARTISTS[artist]
        logger.info(f"✂️ Artist '{meta['artist']}' steht in [split_hours]: Split-Länge {seconds / 3600:g} h.")
        return seconds
    return config.SEGMENT_TIME_SEC


def _size_and_mtime(file_path):
    try:
        st = os.stat(file_path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


def _log_not_settled(file_path, filename):
    """Meldet, dass eine Datei noch geschrieben wird, mit dem Zeitpunkt, ab dem sie verarbeitet wird."""
    age = seconds_since_last_change(file_path) or 0.0
    ready_at = datetime.datetime.now().astimezone() + datetime.timedelta(seconds=max(0.0, config.INCOMING_SETTLE_SEC - age))
    logger.info(
        f"⏳ Datei wurde vor {age:.0f}s zuletzt geändert, bleibt bis zur Wartezeit von "
        f"{config.INCOMING_SETTLE_SEC}s in IN_DIR und wird ab ca. {ready_at:%H:%M:%S} verarbeitet "
        f"(sofern sie bis dahin nicht weiter wächst): {filename}"
    )


def process_single_file(file_path, args=None, manage_files=True, wait_for_settle=True):
    """
    Steuert die vollständige Verarbeitung einer Datei:
    1. Validierung
    2. Verschieben nach WORK (nur wenn manage_files=True)
    3. Metadaten-Extraktion & Zensierung
    4. Ggf. Splitting bei Überlänge
    5. Upload aller Teile
    6. Verschieben nach DONE (oder CORRUPT/RETRY bei Fehler; nur wenn manage_files=True)

    manage_files=True (Standard, von Auto-Batch und Dämon verwendet) verwaltet
    die Datei komplett über die festen WORK_DIR/DONE_DIR/CORRUPT_DIR/RETRY_DIR-
    Verzeichnisse, wie es für einen unbeaufsichtigten Lauf nötig ist. Der
    manuelle CLI-Modus (main.py, explizite Datei-Argumente) übergibt
    manage_files=False: die Quelldatei bleibt exakt dort liegen, wo der
    Nutzer sie angegeben hat - ein anwesender Mensch sieht den Erfolg/Fehler
    ohnehin direkt an Exit-Code/Log, ein automatisches Verschieben in eines
    dieser Verzeichnisse wäre nur überraschendes Verhalten. Ein eventuelles
    Splitting bei Überlänge (> split_hours, Standard 3,5h) schreibt seine Segmente in diesem Fall in
    ein per tempfile.mkdtemp() erzeugtes Temp-Verzeichnis statt nach WORK_DIR.

    Gibt True zurück, wenn alle Teile hochgeladen sind, sonst False.
    """
    # Absolut, weil ffmpeg einen relativen Namen wie "S01:E02.mkv" als
    # Protokoll "S01:" liest und einen mit "-" am Anfang als Option.
    file_path = os.path.abspath(file_path)
    filename = os.path.basename(file_path)
    logger.info(f"--- VERARBEITE DATEI: {filename} ---")

    # Symlinks ablehnen, BEVOR irgendeine Funktion die Datei öffnet
    # (is_file_ready_and_valid() ruft ffprobe auf, das dem Link transparent
    # folgen würde). Ein Symlink mit erlaubter Endung (z.B. "video.mp4" ->
    # eine beliebige lesbare Datei) in IN_DIR wäre sonst ein Primitive dafür,
    # beliebigen Dateiinhalt öffentlich zu YouTube hochzuladen.
    if os.path.islink(file_path):
        if manage_files:
            logger.warning(f"⚠️ Symlink wird nicht verarbeitet (Sicherheitsrisiko): {filename}. Verschiebe nach CORRUPT...")
            _quarantine_symlink(file_path, filename)
        else:
            logger.warning(f"⚠️ Symlink wird nicht verarbeitet (Sicherheitsrisiko): {filename}.")
        return False

    # Noch wachsende Datei (z.B. großer Kopiervorgang nach IN_DIR) liegen
    # lassen statt sie als CORRUPT einzustufen: der Dämon bzw. der nächste
    # Auto-Batch-Lauf greift sie erneut, sobald sie INCOMING_SETTLE_SEC lang
    # unverändert ist (find_existing_video() überspringt sie bis dahin).
    # wait_for_settle=False: der Dämon hat die Datei per IN_CLOSE_WRITE/
    # IN_MOVED_TO bekommen, sie ist also fertig geschrieben bzw. per rename
    # komplett hineingeschoben - sofort verarbeiten.
    if manage_files and wait_for_settle and not is_file_settled(file_path):
        _log_not_settled(file_path, filename)
        return False

    # Vorab-Prüfung auf Integrität der Quelldatei
    before = _size_and_mtime(file_path)
    if not is_file_ready_and_valid(file_path):
        if not os.path.exists(file_path):
            # Während der Prüfung verschoben/gelöscht: nichts mehr zu tun
            logger.warning(f"Datei ist inzwischen verschwunden, übersprungen: {filename}")
            return False
        if manage_files and _size_and_mtime(file_path) != before:
            # Während der Prüfung wieder gewachsen: kein Defekt, nur noch nicht fertig
            _log_not_settled(file_path, filename)
            return False
        if manage_files:
            logger.error(f"Datei unvollständig oder ungültig: {filename}. Verschiebe nach CORRUPT...")
            target_corrupt = resolve_target_path(config.CORRUPT_DIR, filename)
            shutil.move(file_path, target_corrupt)
        else:
            logger.error(f"Datei unvollständig oder ungültig: {filename}.")
        return False

    split_temp_dir = None
    split_output_dir = None
    if manage_files:
        work_path = resolve_target_path(config.WORK_DIR, filename)
        logger.info(f"Verschiebe nach WORK: {work_path}")
        shutil.move(file_path, work_path)
    else:
        work_path = file_path
        # Nur bei tatsächlichem Splitting benötigt; wird unten wieder entfernt,
        # falls das Video die Maximallänge gar nicht überschreitet.
        split_temp_dir = tempfile.mkdtemp(prefix="yt-upload-split-")
        split_output_dir = split_temp_dir

    # Ab hier liegt die Datei (manage_files=True) in WORK_DIR, wo sie niemand
    # erneut aufgreift: auch ein Fehler außerhalb des Uploads (z.B. beim
    # Splitting) darf deshalb nicht nach oben durchschlagen.
    meta = {}
    try:
        meta = extract_metadata_and_thumb(work_path)
        return _upload_work_file(file_path, work_path, filename, args, manage_files, meta, split_output_dir)
    except Exception as e:  # noqa: BLE001 - siehe oben, der Dämon soll mit der nächsten Datei weitermachen
        logger.error(f"Verarbeitung von {filename} fehlgeschlagen: {e}")
        if manage_files:
            _move_failed_work_file(work_path, filename)
        return False
    finally:
        cleanup_generated_thumbnail(meta.get("thumb_path"))
        if split_temp_dir:
            shutil.rmtree(split_temp_dir, ignore_errors=True)


def _move_failed_work_file(work_path, filename):
    """Räumt eine Datei nach einem Fehler außerhalb des Uploads aus WORK_DIR: mit Teilfortschritt nach RETRY, sonst nach CORRUPT."""
    try:
        if load_segment_progress(work_path):
            target = move_to_retry(work_path, filename)
        else:
            target = resolve_target_path(config.CORRUPT_DIR, filename)
            shutil.move(work_path, target)
        logger.warning(f"Original verschoben nach: {target}")
    except OSError as e:
        logger.error(f"Konnte {filename} nicht aus WORK verschieben, Datei bleibt dort liegen: {e}")


def _upload_work_file(file_path, work_path, filename, args, manage_files, meta, split_output_dir):
    """Schritte 3-6 von process_single_file(): Metadaten zusammenführen, splitten, hochladen, wegräumen. True bei Erfolg."""
    # Zusammenführen von Argumenten und Container-Metadaten
    # (Reihenfolge jeweils: CLI-Argument -> Container-Metadaten -> config-Default)
    raw_title = _arg(args, "title", meta["title"]) or os.path.splitext(filename)[0]
    raw_desc = _arg(args, "description", meta["description"]) or config.DEFAULT_DESCRIPTION

    raw_desc = sanitize_text(raw_desc)

    if meta.get("purl") and meta["purl"] not in raw_desc:
        raw_desc = f"{raw_desc}\n\nQuelle: {meta['purl']}"

    # Zensur-Filter anwenden
    title_base = censor_text(raw_title)
    desc_base = censor_text(raw_desc)

    category = _arg(args, "category", meta["genre"]) or config.DEFAULT_CATEGORY
    tags = _arg(args, "tags", meta["genre"]) or config.DEFAULT_TAGS
    # Startzeit (RECORDING_START-Tag von tw-recorder) hat Vorrang vor dem reinen
    # DATE-Tag, da sie die Uhrzeit enthält; --recording-date gewinnt immer. Bewusst
    # nicht creation_time: das kann ffmpeg z.B. bei yt-dlp-Downloads aus dem
    # Quellstream mitkopieren und wäre dann keine Aufnahme-Startzeit.
    start_time = parse_start_time(meta.get("recording_start"))
    rec_date_arg = _arg(args, "recording_date")
    rec_date = rec_date_arg or meta["date"]
    thumb_path = _arg(args, "thumbnail", meta["thumb_path"])

    privacy = _arg(args, "privacy")
    if not privacy:
        # [force_private]: z.B. ab-18-Streamer immer privat hochladen, die
        # Altersbeschränkung lässt sich per API nicht setzen (nur in YouTube Studio)
        artist = (meta.get("artist") or "").strip().lower()
        if artist and artist in config.FORCE_PRIVATE_ARTISTS:
            logger.info(f"🔒 Artist '{meta['artist']}' steht in [force_private], lade als 'private' hoch.")
            privacy = "private"
        else:
            privacy = config.VIDEO_PRIVACY
    publish_at = _arg(args, "publish_at")
    license_type = _arg(args, "license", "youtube")
    location = _arg(args, "location")
    default_lang = _arg(args, "default_language", config.VIDEO_LANGUAGE)
    default_audio_lang = _arg(args, "default_audio_language", config.VIDEO_LANGUAGE)
    # embeddable=False ist ein gültiger expliziter Wert, daher Prüfung auf None statt auf Truthiness
    embeddable = getattr(args, "embeddable", None)
    if embeddable is None:
        embeddable = config.ALLOW_EMBEDDING

    target_playlist = _arg(args, "playlist") or (
        meta["artist"] if config.DYNAMIC_PLAYLISTS and meta["artist"] else config.PLAYLIST_NAME
    )

    cred_file = _arg(args, "credentials_file", config.CREDENTIALS_FILE)
    client_secrets = _arg(args, "client_secrets")
    chunksize = _arg(args, "chunksize", config.DEFAULT_CHUNKSIZE)
    open_link = _arg(args, "open_link", False)

    # Ein Retry nach Teil-Upload splittet mit der damals verwendeten Länge,
    # sonst passten die Segmentnamen im Fortschritt nicht mehr zum Inhalt.
    wanted_segment_time = _choose_segment_time(args, meta, manage_files)
    segment_time = load_progress_segment_time(work_path)
    if segment_time is None:
        segment_time = wanted_segment_time
    elif segment_time != wanted_segment_time:
        logger.info(
            f"Fortsetzung eines Teil-Uploads: splitte wie beim ersten Versuch nach "
            f"{segment_time / 3600:g} h statt nach aktuell {wanted_segment_time / 3600:g} h."
        )

    # Splitting-Prüfung ausführen
    segments = split_video_if_needed(work_path, output_dir=split_output_dir, segment_time_sec=segment_time)
    was_split = segments != [work_path]

    # Fortschritt aus einem evtl. vorherigen fehlgeschlagenen Lauf laden (Segment-Dateiname -> Video-ID)
    progress = load_segment_progress(work_path)
    if progress:
        logger.info(f"Bestehender Fortschritt gefunden: {len(progress)} Segment(e) bereits hochgeladen, werden übersprungen.")

    # Segmente nacheinander hochladen
    for idx, seg in enumerate(segments):
        seg_key = os.path.basename(seg)

        if seg_key in progress:
            logger.info(f"Segment {seg_key} bereits hochgeladen (Video-ID {progress[seg_key]}), überspringe.")
            continue

        part_title = title_base
        if len(segments) > 1:
            # Basis kürzen, nicht das Ergebnis: sonst fiele bei langen Titeln gerade die Nummer weg
            suffix = f" (Teil {idx + 1}/{len(segments)})"
            part_title = truncate_title(title_base, 100 - len(suffix)) + suffix

        # Bei Splitting beginnt jedes Segment um idx * segment_time später
        part_desc = desc_base
        part_rec_date = rec_date
        part_start = segment_start_time(start_time, idx, segment_time)
        if part_start:
            if not rec_date_arg:
                part_rec_date = format_recording_datetime(part_start)
            if config.ADD_START_TIME_TO_DESCRIPTION:
                # Vorangestellt statt angehängt: upload_single_video() kürzt auf
                # 5000 Zeichen, eine angehängte Zeile ginge bei langen Texten verloren.
                part_desc = f"{format_start_time_line(part_start)}\n\n{desc_base}"

        try:
            video_id = upload_single_video(
                file_path=seg,
                title=part_title,
                desc=part_desc,
                category=category,
                tags=tags,
                rec_date=part_rec_date,
                thumb_path=thumb_path,
                playlist_name=target_playlist,
                privacy=privacy,
                publish_at=publish_at,
                license_type=license_type,
                location=location,
                default_lang=default_lang,
                default_audio_lang=default_audio_lang,
                embeddable=embeddable,
                cred_file=cred_file,
                client_secrets_file=client_secrets,
                chunksize=chunksize,
                open_link=open_link
            )
            # Fortschritt sofort persistieren, damit bei einem späteren Fehler nichts verloren geht
            progress[seg_key] = video_id
            save_segment_progress(work_path, progress, segment_time)
        except Exception as e:  # noqa: BLE001 - Top-Level-Boundary für den gesamten Segment-Upload; Fehler aus Netzwerk, Dateisystem und API-Logik sollen hier gleichermaßen zu einem sauberen Retry/Corrupt-Handling führen statt den Daemon abstürzen zu lassen
            logger.error(f"Upload-Fehler bei Segment {seg}: {e}")

            if not manage_files:
                # Datei bleibt unangetastet liegen - Fortschritt (falls vorhanden) ist
                # bereits als Sidecar-JSON neben der Originaldatei gespeichert, ein
                # erneuter Aufruf mit derselben Datei setzt automatisch dort fort.
                if progress:
                    logger.warning(
                        f"{len(progress)} von {len(segments)} Segment(en) bereits erfolgreich hochgeladen. "
                        f"Datei bleibt unverändert liegen: {file_path}. Erneuter Aufruf setzt fort."
                    )
                else:
                    logger.error(f"Kein Segment erfolgreich hochgeladen. Datei bleibt unverändert liegen: {file_path}.")
                    clear_segment_progress(work_path)
                if was_split:
                    cleanup_work_files(segments, is_error=True)
            elif progress:
                # Mind. ein Segment wurde bereits erfolgreich hochgeladen: NICHT nach CORRUPT verschieben,
                # sonst gehen Original + Fortschritt-Zuordnung verloren und bereits hochgeladene Segmente
                # würden bei einem erneuten Lauf ein zweites Mal hochgeladen.
                target_retry = move_to_retry(work_path, filename)
                logger.warning(
                    f"{len(progress)} von {len(segments)} Segment(en) bereits erfolgreich hochgeladen. "
                    f"Original nach RETRY statt CORRUPT verschoben, Fortschritt bleibt erhalten: {target_retry}"
                )
                # Nur die noch nicht hochgeladenen Segmente lokal aufräumen; bereits hochgeladene
                # Segment-Dateien können ebenfalls entfernt werden, da das Video schon bei YouTube liegt.
                cleanup_work_files(segments, is_error=True)
            elif isinstance(e, QuotaExceededError):
                # Kein Problem mit der Datei selbst - ein taegliches API-/Kanal-Upload-
                # Kontingent ist aufgebraucht und loest sich von allein wieder auf (Reset
                # Mitternacht Pacific Time bzw. ~24h spaeter). Nach CORRUPT wuerde die Datei
                # faelschlich als dauerhaft fehlerhaft markiert und nie automatisch erneut
                # versucht.
                target_retry = resolve_target_path(config.RETRY_DIR, filename)
                logger.warning(f"Kontingent-Limit erreicht, verschiebe nach RETRY statt CORRUPT: {target_retry}")
                shutil.move(work_path, target_retry)
                cleanup_work_files(segments, is_error=True)
                clear_segment_progress(work_path)
            else:
                target_corrupt = resolve_target_path(config.CORRUPT_DIR, filename)
                shutil.move(work_path, target_corrupt)
                cleanup_work_files(segments, is_error=True)
                clear_segment_progress(work_path)
            return False

    if not manage_files:
        logger.info(f"Verarbeitung erfolgreich. Datei bleibt unverändert liegen: {file_path}")
        if was_split:
            cleanup_work_files(segments)
    else:
        # Bei Erfolg ins DONE-Verzeichnis verschieben
        target_done = resolve_target_path(config.DONE_DIR, filename)
        logger.info(f"Verarbeitung erfolgreich. Verschiebe Original nach DONE: {target_done}")
        shutil.move(work_path, target_done)
        cleanup_work_files(segments)
    clear_segment_progress(work_path)
    return True
