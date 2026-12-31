"""FFmpeg/FFprobe-Integration: Metadaten-Extraktion, Thumbnails, Video-Splitting."""

import contextlib
import json
import logging
import os
import re
import subprocess
import tempfile
import time

from yt_upload import config
from yt_upload.healthcheck import write_heartbeat
from yt_upload.text_utils import sanitize_text, truncate_title

logger = logging.getLogger(__name__)


def _run(cmd, check):
    """
    Startet ffmpeg/ffprobe mit Textausgabe. errors="replace": ffmpeg gibt Tags
    und Dateinamen unverändert aus, ein Latin-1-Umlaut darin wäre sonst ein
    UnicodeDecodeError. stdin=DEVNULL: ffmpeg liest sonst Tastendrücke von
    stdin ("q" bricht z.B. das Splitting ab, ohne einen Fehler zu melden) und
    verschluckt in `while read f; do yt-upload "$f"; done` die Dateiliste.
    """
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", check=check)


def is_file_ready_and_valid(file_path, wait_interval=5, max_checks=180):
    """
    Prüft, ob eine Datei vollständig geschrieben wurde (Größenprüfung über Zeit)
    und ob es sich um einen fehlerfreien Video-Stream handelt (mittels ffprobe).
    """
    if not os.path.exists(file_path):
        return False

    last_size = -1
    # Prüfe iterativ, ob die Datei noch von einem externen Prozess geschrieben wird
    for check_num in range(max_checks):
        write_heartbeat()  # die Prüfung kann bis zu 15 min dauern
        try:
            current_size = os.path.getsize(file_path)
        except OSError as e:
            logger.error(f"Fehler bei Dateigrößenprüfung von {file_path}: {e}")
            return False

        if current_size == 0:
            logger.warning(f"Datei ist noch 0 Bytes groß, warte... ({check_num + 1}/{max_checks})")
            time.sleep(wait_interval)
            continue

        if last_size != -1 and current_size == last_size:
            break
        elif last_size != -1:
            logger.info(f"Datei wächst noch ({current_size / (1024 * 1024):.1f} MB)... warte weiter.")

        last_size = current_size
        time.sleep(wait_interval)
    else:
        logger.warning(f"Datei wird nach {max_checks * wait_interval}s noch geschrieben: {os.path.basename(file_path)}")
        return False

    # Integritätsprüfung via ffprobe durchführen
    cmd_check = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path
    ]
    res = _run(cmd_check, check=False)
    if res.returncode != 0:
        logger.warning(f"FFprobe-Check fehlgeschlagen (evtl. unvollständig oder ungültiges Format): {os.path.basename(file_path)}")
        return False

    return True


def _find_image_attachment(streams):
    """
    Liefert den Stream-Index des besten Bild-Attachments (codec_type
    "attachment" mit image/*-Mimetype) oder None. Ein Attachment namens
    "cover.*" (yt-dlp --embed-thumbnail) hat Vorrang vor anderen Bildern.
    """
    candidates = []
    for stream in streams:
        if stream.get("codec_type") != "attachment":
            continue
        tags = {str(k).lower(): str(v) for k, v in stream.get("tags", {}).items()}
        if not tags.get("mimetype", "").lower().startswith("image/"):
            continue
        is_cover = tags.get("filename", "").lower().startswith("cover")
        candidates.append((not is_cover, stream.get("index")))
    candidates = [c for c in candidates if c[1] is not None]
    return min(candidates)[1] if candidates else None


def extract_metadata_and_thumb(file_path):
    """
    Extrahiert eingebettete Tags (Titel, Beschreibung, Künstler etc.) via ffprobe
    sowie embedded Coverart/Thumbnails. Generiert alternativ ein Vorschaubild aus dem Video.
    """
    metadata = {
        "title": None,
        "description": None,
        "purl": None,
        "genre": None,
        "date": None,
        "recording_start": None,
        "artist": None,
        "thumb_path": None,
        "duration": 0,
    }
    streams = []

    # Metadaten aus dem Container via FFprobe extrahieren
    try:
        cmd_probe = [
            "ffprobe",
            "-v", "quiet",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            file_path
        ]
        res = _run(cmd_probe, check=True)
        probe_data = json.loads(res.stdout)
        streams = probe_data.get("streams", [])

        format_info = probe_data.get("format", {})
        tags = {str(k).lower(): v for k, v in format_info.get("tags", {}).items()}

        if "duration" in format_info:
            metadata["duration"] = int(float(format_info["duration"]))

        raw_title = tags.get("title")
        if raw_title:
            metadata["title"] = truncate_title(sanitize_text(raw_title), max_length=100)

        metadata["description"] = tags.get("description") or tags.get("comment")
        metadata["purl"] = tags.get("purl")
        metadata["genre"] = tags.get("genre")
        metadata["date"] = tags.get("date")
        metadata["recording_start"] = tags.get("recording_start")
        metadata["artist"] = sanitize_text(tags.get("artist") or tags.get("album_artist"))

    except (subprocess.SubprocessError, OSError, json.JSONDecodeError, KeyError, ValueError) as e:
        logger.error(f"Fehler beim Auslesen der Metadaten via FFprobe: {e}")

    temp_dir = tempfile.gettempdir()
    pid = os.getpid()
    timestamp = int(time.time() * 1000)
    thumb_path = os.path.join(temp_dir, f"yt_thumb_{pid}_{timestamp}.jpg")
    temp_attach = os.path.join(temp_dir, f"yt_attach_{pid}_{timestamp}.jpg")
    temp_raw = os.path.join(temp_dir, f"yt_attach_{pid}_{timestamp}.raw")

    # Versuche eingebettete Cover-Bilder zu extrahieren. MKV-Bild-Attachments
    # mit JPEG/PNG (z.B. yt-dlp --embed-thumbnail) und MP4-Cover (covr) stellt ffmpeg beide
    # als Videostream mit attached_pic-Disposition bereit: "0:v" minus "0:V"
    # (= alle Videostreams außer echten Videos) greift genau diese. Dekodieren
    # statt -c copy, damit auch PNG/WebP-Cover als JPEG ankommen.
    try:
        cmd_cover = [
            "ffmpeg", "-y", "-i", file_path,
            "-map", "0:v", "-map", "-0:V", "-frames:v", "1", temp_attach
        ]
        _run(cmd_cover, check=False)

        # Bild-Attachments, deren Mimetype ffmpegs Matroska-Demuxer nicht als
        # attached_pic kennt (v.a. image/webp - yt-dlp konvertiert das WebP-
        # Thumbnail von YouTube für .mkv NICHT nach PNG/JPEG), bleiben reine
        # Attachment-Streams und fallen durch "0:v" durch. Diese direkt per
        # -dump_attachment als Rohdatei herausschreiben.
        if not os.path.exists(temp_attach) or os.path.getsize(temp_attach) == 0:
            cover_idx = _find_image_attachment(streams)
            if cover_idx is not None:
                cmd_dump = [
                    "ffmpeg", "-y", f"-dump_attachment:{cover_idx}", temp_raw,
                    "-i", file_path, "-t", "0", "-f", "null", "-"
                ]
                _run(cmd_dump, check=False)
                if os.path.exists(temp_raw) and os.path.getsize(temp_raw) > 0:
                    cmd_dec = ["ffmpeg", "-y", "-i", temp_raw, "-frames:v", "1", temp_attach]
                    _run(cmd_dec, check=False)

        if os.path.exists(temp_attach) and os.path.getsize(temp_attach) > 0:
            cmd_conv = ["ffmpeg", "-y", "-i", temp_attach, "-q:v", "2", thumb_path]
            _run(cmd_conv, check=False)

        # Fallback: Frame an bestimmter Position im Video als Thumbnail rendern
        if (not os.path.exists(thumb_path) or os.path.getsize(thumb_path) == 0) and config.AUTO_GENERATE_THUMBNAIL:
            duration = metadata["duration"]
            
            if duration <= 0:
                seek_sec = config.AUTO_THUMB_MIN_SEC
            elif duration < config.AUTO_THUMB_MIN_SEC:
                seek_sec = max(1, duration // 2)
            else:
                target_sec = config.AUTO_THUMB_MIN_SEC + ((config.AUTO_THUMB_MAX_SEC - config.AUTO_THUMB_MIN_SEC) // 2)
                seek_sec = min(target_sec, max(1, duration - 1))

            logger.info(f"Generiere Auto-Thumbnail bei Sekunde {seek_sec} (Video-Dauer: {duration}s)...")

            cmd_frame = [
                "ffmpeg", "-y",
                "-ss", str(seek_sec),
                "-i", file_path,
                "-frames:v", "1",
                "-q:v", "2",
                thumb_path
            ]
            _run(cmd_frame, check=False)

            if not os.path.exists(thumb_path) or os.path.getsize(thumb_path) == 0:
                logger.warning("Seek fehlgeschlagen, versuche ersten Keyframe zu greifen...")
                cmd_keyframe = [
                    "ffmpeg", "-y",
                    "-discard", "nokey",
                    "-i", file_path,
                    "-frames:v", "1",
                    "-q:v", "2",
                    thumb_path
                ]
                _run(cmd_keyframe, check=False)

        if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
            metadata["thumb_path"] = thumb_path
            logger.info(f"Thumbnail erfolgreich zugewiesen: {thumb_path}")
        else:
            logger.warning("Kein Thumbnail generiert/gefunden. YouTube wird ein automatisches Frame wählen.")

    except (subprocess.SubprocessError, OSError) as e:
        logger.warning(f"Fehler bei der Thumbnail-Extraktion: {e}")
    finally:
        # Aufräumen der temporären Attachment-Dateien
        for tmp in (temp_attach, temp_raw):
            if os.path.exists(tmp):
                with contextlib.suppress(OSError):
                    os.remove(tmp)

    return metadata


def _remove_segments(output_dir, base_name, ext):
    """Löscht die Teile <base_name>_partNN<ext>, aber z.B. nicht <base_name>_party<ext>."""
    pattern = re.compile(re.escape(base_name) + r"_part\d{2,}" + re.escape(ext))
    for item in os.listdir(output_dir):
        if pattern.fullmatch(item):
            stale_segment = os.path.join(output_dir, item)
            try:
                os.remove(stale_segment)
            except OSError as e:
                raise RuntimeError(f"Altes Segment kann nicht gelöscht werden: {stale_segment}") from e


def split_video_if_needed(work_path, output_dir=None, segment_time_sec=None):
    """
    Prüft, ob das Video die Split-Länge (segment_time_sec, Standard
    config.SEGMENT_TIME_SEC aus split_hours, Standard 3,5h) überschreitet. Wenn ja, wird es
    verlustfrei mittels Stream-Copying (-c copy) in mehrere Teile gesplittet.
    0 schaltet das Splitting ab.

    output_dir=None (Standard) schreibt Segmente wie bisher nach config.WORK_DIR
    (Dämon-/Auto-Batch-Modus). Der manuelle CLI-Modus übergibt stattdessen ein
    eigenes, per tempfile.mkdtemp() erzeugtes Verzeichnis, damit die Quelldatei
    dabei nicht angefasst/verschoben werden muss.
    """
    if output_dir is None:
        output_dir = config.WORK_DIR
    if segment_time_sec is None:
        segment_time_sec = config.SEGMENT_TIME_SEC

    try:
        cmd_probe = [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            work_path
        ]
        res = _run(cmd_probe, check=True)
        duration_sec = float(res.stdout.strip())
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        logger.error(f"Fehler bei Dauer-Ermittlung: {e}")
        return [work_path]

    logger.info(f"Videolänge: {int(duration_sec)} Sekunden ({duration_sec / 3600:.2f} Stunden)")

    if segment_time_sec <= 0:
        if duration_sec > config.YOUTUBE_MAX_DURATION_SEC:
            logger.warning(
                "Splitting ist abgeschaltet (split_hours = 0 bzw. manueller Aufruf ohne --split-hours), "
                "YouTube lehnt Videos über 12 Stunden ab."
            )
        return [work_path]

    if duration_sec <= segment_time_sec:
        return [work_path]

    logger.info(f"Video überschreitet {segment_time_sec / 3600:g} Stunden. Starte FFmpeg-Splitting...")
    filename = os.path.basename(work_path)
    base_name, ext = os.path.splitext(filename)
    # Platz für "_partNN": Dateisysteme erlauben 255 Bytes pro Name (Umlaute/Emojis zählen mehrfach)
    max_base = 255 - len(os.fsencode(f"_part000{ext}"))
    if len(os.fsencode(base_name)) > max_base:
        base_name = os.fsencode(base_name)[:max_base].decode("utf-8", "ignore")
    # Ein "%" im Pfad (z.B. "100% Fun.mkv") hält ffmpeg sonst für einen Platzhalter
    segment_pattern = os.path.join(output_dir, base_name).replace("%", "%%") + f"_part%02d{ext.replace('%', '%%')}"

    # Alte Segmente entfernen, falls noch vorhanden
    _remove_segments(output_dir, base_name, ext)

    # Segmentierung verlustfrei mit Stream-Copy ausführen
    cmd_split = [
        "ffmpeg", "-y", "-i", work_path, "-c", "copy", "-map", "0",
        "-avoid_negative_ts", "make_zero", "-f", "segment",
        "-segment_time", str(segment_time_sec), "-reset_timestamps", "1",
        segment_pattern
    ]

    try:
        _run(cmd_split, check=True)
    except subprocess.CalledProcessError as e:
        logger.error(f"FFmpeg Splitting fehlgeschlagen: {e.stderr}")
        # Halbfertige Teile nicht liegen lassen, v.a. wenn die Platte voll war
        with contextlib.suppress(RuntimeError):
            _remove_segments(output_dir, base_name, ext)
        raise

    # Generierte Segmente einsammeln
    created_segments = []
    part_idx = 0
    while True:
        seg_candidate = os.path.join(output_dir, f"{base_name}_part{part_idx:02d}{ext}")
        if os.path.exists(seg_candidate):
            created_segments.append(seg_candidate)
            part_idx += 1
        else:
            break

    if not created_segments:
        raise RuntimeError("FFmpeg hat keine Videosegmente erzeugt.")

    return created_segments

