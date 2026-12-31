"""
Dateisystem-Helfer: Zielverzeichnisse, eindeutige Pfade, Segment-Fortschritts-
Persistenz und Aufräum-Routinen.

Bewusst getrennt von pipeline.py (statt process_single_file dort mit
reinzupacken), weil sowohl pipeline.py als auch youtube_api.py
(cleanup_generated_thumbnail) diese Funktionen brauchen - ein direktes
pipeline<->youtube_api-Import wäre sonst zirkulär.
"""

import contextlib
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import time

from yt_upload import config

logger = logging.getLogger(__name__)


def seconds_since_last_change(file_path):
    """
    Sekunden seit der letzten Änderung von Inhalt oder Inode (max. aus mtime
    und ctime). ctime zählt mit, weil z.B. `rsync -t`/`cp -p` die mtime am
    Ende auf das alte Quelldatum zurücksetzen - die ctime zeigt trotzdem,
    dass gerade eben noch jemand an der Datei war. None, falls stat() scheitert.
    """
    try:
        st = os.stat(file_path)
    except OSError:
        return None
    now = time.time()
    # Eine mtime in der Zukunft (falsch gestellte Kamera, FAT-Zeitzone) ist kein
    # Hinweis auf einen laufenden Schreibvorgang - die Datei gälte sonst bis
    # dahin als "wird noch geschrieben" und bliebe liegen.
    mtime = st.st_mtime if st.st_mtime <= now else st.st_ctime
    # abs(): liegt auch die ctime in der Zukunft, wurde die Uhr zurückgestellt.
    # Geschrieben wird dann nicht mehr, das würde sie auf jetzt setzen.
    return abs(now - max(mtime, st.st_ctime))


def is_file_settled(file_path, settle_sec=None):
    """
    True, wenn die Datei seit mindestens settle_sec Sekunden (Standard:
    config.INCOMING_SETTLE_SEC) unverändert ist. Eine Datei, die gerade noch
    in IN_DIR kopiert wird, ist es nicht: jeder Schreibvorgang setzt mtime
    neu. Ob ein fremder Prozess sie noch offen hält, lässt sich ohne Zugriff
    auf /proc anderer Nutzer (unter der gehärteten Unit bewusst nicht
    gegeben) nicht zuverlässig prüfen - die Wartezeit ersetzt das.
    """
    if settle_sec is None:
        settle_sec = config.INCOMING_SETTLE_SEC
    if settle_sec <= 0:
        return True
    age = seconds_since_last_change(file_path)
    return age is not None and age >= settle_sec


def ensure_directories():
    """
    Stellt sicher, dass alle notwendigen Zielverzeichnisse auf dem
    Dateisystem existieren - mit explizit 2775 statt sich auf
    os.makedirs()s Standard-Mode zu verlassen: der wird vom Prozess-Umask
    maskiert (Standard-Mode 0o777 z.B. auf 0o755 bei umask 022). Das
    Setgid-Bit selbst wird zwar vom Elternverzeichnis /srv/media-pipeline
    geerbt, das für die media-pipeline-Gruppe eigentlich nötige g+w aber
    nicht - ohne das könnten tw-recorder/fetchbridge (Gruppenmitglieder,
    aber nicht Owner) hier keine Dateien mehr ablegen/verschieben (real auf
    einem tw-recorder-Host gefunden: Kanal-Unterordner standen auf 2755
    statt 2775). Nur beim tatsächlichen Neuanlegen gesetzt, sonst würde
    eine bewusste Admin-Anpassung überschrieben.
    """
    for d in [config.IN_DIR, config.WORK_DIR, config.DONE_DIR, config.CORRUPT_DIR, config.RETRY_DIR]:
        try:
            if os.path.isdir(d):
                continue
            # g+w über ein Umask von 002 beim makedirs() selbst, Setgid erbt
            # das neue Verzeichnis vom Elternverzeichnis: ein chmod(0o2775)
            # allein scheitert unter der systemd-Unit (RestrictSUIDSGID=true
            # lehnt jedes chmod() mit Setgid-Bit per seccomp mit EPERM ab),
            # das Verzeichnis bliebe auf 2755. chmod daher nur als Fallback.
            old_umask = os.umask(0o002)
            try:
                os.makedirs(d, exist_ok=True)
            finally:
                os.umask(old_umask)
            if (os.stat(d).st_mode & 0o7777) != 0o2775:
                try:
                    os.chmod(d, 0o2775)
                except OSError as e:
                    logger.warning(f"Konnte Rechte von {d} nicht auf 2775 setzen: {e}")
        except (PermissionError, OSError) as e:
            sys.stderr.write(f"Warnung: Kann Verzeichnis {d} nicht anlegen ({e}).\n")


def unique_path(directory, filename):
    """
    Generiert einen eindeutigen Dateipfad durch Anhängen von Zählern, falls die Datei existiert.
    Hinweis: Prüfung und späteres Verschieben sind nicht atomar (TOCTOU); das ist unkritisch,
    solange acquire_instance_lock() (Lock-Datei in WORK_DIR) parallele Instanzen verhindert.
    """
    candidate = os.path.join(directory, filename)
    if not os.path.lexists(candidate):
        return candidate

    stem, extension = os.path.splitext(filename)
    counter = 1
    while True:
        candidate = os.path.join(directory, f"{stem}_{counter}{extension}")
        if not os.path.lexists(candidate):
            return candidate
        counter += 1


def resolve_target_path(directory, filename):
    """Bestimmt das Ziel basierend auf der config.ALLOW_OVERWRITE Einstellung."""
    candidate = os.path.join(directory, filename)
    if config.ALLOW_OVERWRITE:
        return candidate
    return unique_path(directory, filename)


def _progress_file_path(work_path):
    """Pfad der Sidecar-JSON-Datei, die bereits erfolgreich hochgeladene Segmente eines Jobs protokolliert."""
    directory = os.path.dirname(work_path)
    filename = os.path.basename(work_path)
    name = f".{filename}.progress.json"
    # Dateisysteme erlauben 255 Bytes pro Name (Umlaute/Emojis zählen mehrfach)
    if len(os.fsencode(f"{name}.tmp")) > 255:
        name = f".{hashlib.sha256(os.fsencode(filename)).hexdigest()}.progress.json"
    return os.path.join(directory, name)


# Reservierter Schlüssel in der Progress-Datei: Split-Länge, mit der die
# protokollierten Segmente erzeugt wurden. Ein Retry splittet damit identisch,
# auch wenn split_hours inzwischen geändert wurde - sonst hätte z.B. _part01
# einen anderen Inhalt als das bereits hochgeladene _part01.
_SEGMENT_TIME_KEY = "__segment_time_sec__"
# Größe des Originals: die Progress-Datei wird nur über den Dateinamen
# gefunden, ein anderes Video mit gleichem Namen darf den Fortschritt des
# ersten nicht übernehmen (seine Teile würden als "schon hochgeladen" übersprungen).
_FILE_SIZE_KEY = "__file_size__"
_META_KEYS = (_SEGMENT_TIME_KEY, _FILE_SIZE_KEY)


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _read_progress_file(work_path):
    progress_path = _progress_file_path(work_path)
    if not os.path.isfile(progress_path):
        return {}
    try:
        with open(progress_path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        size = _file_size(work_path)
        if size is not None and data.get(_FILE_SIZE_KEY, size) != size:
            logger.warning(f"Fortschritt in {progress_path} gehört zu einer anderen Datei gleichen Namens, wird ignoriert.")
            return {}
        return data
    except (OSError, ValueError) as e:  # ValueError: kaputtes JSON oder UTF-8
        logger.warning(f"Konnte Progress-Datei {progress_path} nicht lesen, starte ohne Fortschritt: {e}")
        return {}


def load_segment_progress(work_path):
    """Lädt {segment_dateiname: video_id} bereits erfolgreich hochgeladener Segmente, falls vorhanden."""
    return {k: v for k, v in _read_progress_file(work_path).items() if k not in _META_KEYS}


def load_progress_segment_time(work_path):
    """
    Split-Länge (Sekunden), mit der ein vorheriger, teilweise hochgeladener Lauf
    gesplittet hat, oder None ohne Fortschritt. Progress-Dateien von vor 1.17.0
    enthalten den Wert nicht; sie stammen immer vom festen 10h-Splitting.
    """
    data = _read_progress_file(work_path)
    if not any(k not in _META_KEYS for k in data):
        return None
    value = data.get(_SEGMENT_TIME_KEY, config.LEGACY_SEGMENT_TIME_SEC)
    return value if isinstance(value, int) and value >= 0 else config.LEGACY_SEGMENT_TIME_SEC


def save_segment_progress(work_path, progress, segment_time_sec=None):
    """Persistiert den aktuellen Fortschritt sofort nach jedem erfolgreichen Segment-Upload."""
    data = dict(progress)
    if segment_time_sec is not None:
        data[_SEGMENT_TIME_KEY] = int(segment_time_sec)
        size = _file_size(work_path)
        if size is not None:
            data[_FILE_SIZE_KEY] = size
    _write_progress_file(work_path, data)


def _write_progress_file(work_path, data):
    progress_path = _progress_file_path(work_path)
    # Erst daneben schreiben, dann ersetzen: ein Abbruch mittendrin (Platte
    # voll, Stromausfall) ließe sonst auch den bisherigen Fortschritt verschwinden.
    tmp_path = f"{progress_path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, progress_path)
    except OSError as e:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        logger.warning(f"Konnte Progress-Datei {progress_path} nicht schreiben: {e}")


def clear_segment_progress(work_path):
    """Entfernt die Progress-Datei nach vollständigem Erfolg (oder wenn kein Segment fertig wurde)."""
    progress_path = _progress_file_path(work_path)
    try:
        if os.path.isfile(progress_path):
            os.unlink(progress_path)
    except OSError as e:
        logger.warning(f"Konnte Progress-Datei {progress_path} nicht löschen: {e}")


def move_to_retry(work_path, filename):
    """
    Verschiebt ein Original aus WORK_DIR nach RETRY_DIR und gibt das Ziel zurück.
    Bekommt es dort wegen einer Namenskollision (ALLOW_OVERWRITE=false) einen
    anderen Namen, zieht der Fortschritt mit um - er wird beim nächsten Lauf
    nur über den Dateinamen gefunden, die Segmentnamen sind davon abgeleitet.
    """
    data = _read_progress_file(work_path)
    target = resolve_target_path(config.RETRY_DIR, filename)
    shutil.move(work_path, target)
    old_name, new_name = os.path.basename(work_path), os.path.basename(target)
    if data and new_name != old_name:
        old_stem, new_stem = os.path.splitext(old_name)[0], os.path.splitext(new_name)[0]
        renamed = {(new_stem + k[len(old_stem):] if k.startswith(old_stem) else k): v for k, v in data.items()}
        _write_progress_file(os.path.join(os.path.dirname(work_path), new_name), renamed)
        clear_segment_progress(work_path)
    return target


def cleanup_work_files(work_paths, is_error=False):
    """Löscht temporär erzeugte Arbeits- oder Segmentdateien aus dem WORK-Ordner."""
    log_func = logger.warning if is_error else logger.info
    log_func("Bereinige Dateien des aktuellen Jobs im WORK-Verzeichnis...")
    for item_path in work_paths:
        try:
            if os.path.isfile(item_path) or os.path.islink(item_path):
                os.unlink(item_path)
        except OSError as e:
            logger.error(f"Fehler beim Löschen von {item_path}: {e}")


def requeue_retries():
    """
    Verschiebt alle Dateien aus RETRY_DIR zurück nach IN_DIR, damit Auto-Batch
    oder der Dämon sie erneut versuchen. Gedacht für einen extern getriggerten,
    periodischen Aufruf (siehe yt-upload-retry.timer) - bewusst OHNE eigenen
    Cooldown im Code: ein zu früher Retry (z.B. direkt nach einem
    quotaExceeded, das noch nicht zurückgesetzt ist) scheitert einfach sofort
    wieder, ohne zusätzliches API-Kontingent zu verbrauchen, und landet erneut
    hier - das Timer-Intervall selbst ist die einzige Stellschraube für die
    Kadenz, eine zweite Wartezeit im Code wäre nur doppelte Konfiguration für
    denselben Zweck.

    Ein evtl. vorhandener Segment-Fortschritt bleibt automatisch erhalten: die
    Progress-Sidecar-JSON liegt in WORK_DIR unter demselben Dateinamen (siehe
    _progress_file_path()) und wurde beim Verschieben nach RETRY_DIR nicht mit
    verschoben - load_segment_progress() findet sie beim erneuten Durchlauf
    automatisch wieder, sobald resolve_target_path() denselben WORK_DIR-Pfad
    reproduziert (das Original ist dort ja inzwischen nicht mehr vorhanden).

    Gibt die Anzahl tatsächlich verschobener Dateien zurück.
    """
    if not os.path.isdir(config.RETRY_DIR):
        return 0

    moved = 0
    for filename in sorted(os.listdir(config.RETRY_DIR)):
        if filename.startswith("."):
            continue

        retry_path = os.path.join(config.RETRY_DIR, filename)
        if not os.path.isfile(retry_path):
            continue

        target_path = os.path.join(config.IN_DIR, filename)
        if os.path.lexists(target_path):
            logger.warning(f"Requeue übersprungen: {filename} liegt bereits in IN_DIR (Namenskollision).")
            continue

        try:
            shutil.move(retry_path, target_path)
            logger.info(f"🔁 Requeue: {filename} zurück nach IN_DIR verschoben.")
            moved += 1
        except OSError as e:
            logger.error(f"Requeue fehlgeschlagen für {filename}: {e}")

    return moved


def purge_done(now=None):
    """
    Löscht Dateien aus DONE_DIR, die seit mindestens DONE_RETENTION_DAYS Tagen
    dort liegen (0 = nichts löschen). Wie requeue_retries() für einen extern
    getriggerten, periodischen Aufruf gedacht (siehe yt-upload-purge.timer);
    die Frist steht in der Config, der Timer bestimmt nur, wie oft geprüft wird.

    Maßgeblich ist st_ctime, nicht st_mtime: shutil.move()/os.rename() nach
    DONE_DIR lässt die mtime unverändert (sie zeigt also das Aufnahme- bzw.
    Downloaddatum), setzt aber die ctime neu - auch bei ext4, ZFS, btrfs und
    FreeBSD UFS/ZFS. Eine alte Datei würde mit mtime sonst direkt nach dem
    Upload gelöscht. Spätere chmod/chown setzen die ctime ebenfalls neu, das
    verschiebt das Löschen nur nach hinten, nie nach vorne.

    Nur reguläre Dateien direkt in DONE_DIR (keine Unterverzeichnisse, keine
    Symlinks, keine Dotfiles). CORRUPT_DIR/RETRY_DIR bleiben unangetastet.

    Gibt die Anzahl tatsächlich gelöschter Dateien zurück.
    """
    days = config.DONE_RETENTION_DAYS
    if days <= 0:
        logger.info("DONE_RETENTION_DAYS ist 0 - in DONE_DIR wird nichts gelöscht.")
        return 0
    if not os.path.isdir(config.DONE_DIR):
        return 0

    cutoff = (time.time() if now is None else now) - days * 86400
    deleted = 0
    for filename in sorted(os.listdir(config.DONE_DIR)):
        if filename.startswith("."):
            continue

        path = os.path.join(config.DONE_DIR, filename)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_ctime > cutoff:
            continue

        try:
            os.unlink(path)
            logger.info(f"🗑️ DONE aufgeräumt: {filename} gelöscht (älter als {days} Tage).")
            deleted += 1
        except OSError as e:
            logger.error(f"Löschen fehlgeschlagen für {filename}: {e}")

    return deleted


def cleanup_generated_thumbnail(thumb_path):
    """Löscht automatisch erzeugte Thumbnails aus dem temporären Verzeichnis."""
    if not thumb_path:
        return

    temp_dir = os.path.abspath(tempfile.gettempdir())
    candidate = os.path.abspath(thumb_path)
    # Nur Dateien löschen, die im Temp-Ordner liegen und das Präfix yt_thumb_ tragen
    if os.path.dirname(candidate) != temp_dir or not os.path.basename(candidate).startswith("yt_thumb_"):
        return

    try:
        if os.path.isfile(candidate):
            os.unlink(candidate)
    except OSError as e:
        logger.warning(f"Generiertes Thumbnail kann nicht gelöscht werden ({candidate}): {e}")
