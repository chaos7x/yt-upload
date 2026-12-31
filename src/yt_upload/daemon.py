"""
Dämon-Modus: Inotify-/Polling-Überwachung des Eingangsverzeichnisses,
Instanz-Lock und periodische Housekeeping-Aufgaben.
"""

import logging
import os
import re
import shutil
import signal
import time

from yt_upload import config
from yt_upload.fileutils import is_file_settled
from yt_upload.healthcheck import write_heartbeat
from yt_upload.pipeline import process_single_file

logger = logging.getLogger(__name__)

try:
    import fcntl
    HAS_FCNTL = True
except ImportError:
    # fcntl ist nur auf Unix verfügbar; auf anderen Plattformen läuft das Skript ohne Lockfile-Schutz weiter.
    HAS_FCNTL = False

# ------------------------------------------------------------------------------
# Inotify Import-Prüfung (Echtzeit-Dateisystemüberwachung unter Linux und
# FreeBSD >= 14.5). Der eigene ctypes-Wrapper wirft ImportError, wenn die libc
# kein inotify bereitstellt (z.B. OpenBSD/macOS) - dann greift Polling.
# ------------------------------------------------------------------------------
try:
    from yt_upload import inotify_tree
    HAS_INOTIFY = True
except ImportError:
    inotify_tree = None
    HAS_INOTIFY = False

# Watch-Mask beschränkt auf die tatsächlich relevanten Events (abgeschlossene
# Schreibvorgänge und Verschiebungen ins Verzeichnis). Ohne diese Einschränkung
# abonniert InotifyTree ALLE Event-Typen, inkl. reiner Verzeichnis-Lesezugriffe
# (IN_OPEN/IN_ACCESS/IN_CLOSE_NOWRITE mit IN_ISDIR) - genau solche Zugriffe
# erzeugt aber find_existing_video() selbst via os.walk() auf dem überwachten
# Baum. Ohne Filterung entsteht dadurch eine sich selbst befeuernde
# Event-Schleife (eigener Scan -> eigene Events -> erneuter Trigger -> ...),
# die unabhängig von echten Video-Uploads dauerhaft CPU verbraucht.
WATCH_MASK = (
    (inotify_tree.IN_CLOSE_WRITE | inotify_tree.IN_MOVED_TO)
    if HAS_INOTIFY else None
)


# ==============================================================================
# INOTIFY & EINGANGSÜBERWACHUNG
# ==============================================================================
# .webm: Matroska-Untermenge ohne Attachments - wird wie .mkv verarbeitet, nur
# ohne eingebettetes Cover (Thumbnail fällt auf ein gerendertes Frame zurück).
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".m4v", ".webm")


def find_existing_video(target_dir=None):
    """
    Sucht rekursiv nach kompatiblen Videodateien im Eingangsverzeichnis.
    Dateien, die in den letzten config.INCOMING_SETTLE_SEC Sekunden noch
    verändert wurden (z.B. gerade hineinkopiert), werden übersprungen - sonst
    griffe der 10-Sekunden-Fallback-Scan im Dämon eine halb kopierte Datei.
    """
    if target_dir is None:
        target_dir = config.IN_DIR
    if not os.path.isdir(target_dir):
        return None
    for root, _, files in os.walk(target_dir):
        for file in files:
            if not file.lower().endswith(VIDEO_EXTENSIONS):
                continue
            path = os.path.join(root, file)
            if not is_file_settled(path):
                logger.debug(f"Datei wird noch geschrieben, übersprungen: {path}")
                continue
            return path
    return None


# Von split_video_if_needed() erzeugte Teile: <stem>_partNN<ext>
_SEGMENT_NAME = re.compile(r"(?P<stem>.+)_part\d{2,}$", re.DOTALL)


def recover_work_files():
    """
    Verschiebt Videos, die ein hart beendeter Lauf (Stromausfall, SIGKILL nach
    dem Stop-Timeout) in WORK_DIR zurückgelassen hat, wieder nach IN_DIR. Nur
    mit gehaltenem Instanz-Lock aufrufen: dann kann dort keine Datei gerade in
    Arbeit sein. Der Segment-Fortschritt liegt weiter in WORK_DIR und wird über
    den Dateinamen wiedergefunden, fertige Teile werden also übersprungen.

    Segmentdateien (_partNN) werden nie einzeln hochgeladen: liegt das Original
    daneben, erzeugt das erneute Splitting sie neu, sonst nur eine Warnung.
    Gibt die Anzahl verschobener Dateien zurück.
    """
    try:
        names = sorted(os.listdir(config.WORK_DIR))
    except OSError:
        return 0

    moved = 0
    for name in names:
        path = os.path.join(config.WORK_DIR, name)
        stem, ext = os.path.splitext(name)
        if name.startswith(".") or not ext.lower().endswith(VIDEO_EXTENSIONS) or os.path.islink(path) or not os.path.isfile(path):
            continue
        segment = _SEGMENT_NAME.match(stem)
        if segment:
            if f"{segment['stem']}{ext}" not in names:
                logger.warning(f"Segmentdatei ohne Original in WORK_DIR, bitte prüfen: {path}")
            continue
        target = os.path.join(config.IN_DIR, name)
        if os.path.lexists(target):
            logger.warning(f"Liegen gebliebene Datei {path} nicht zurückgeholt: Name in IN_DIR bereits vorhanden.")
            continue
        try:
            shutil.move(path, target)
            logger.info(f"🔁 Liegen gebliebene Datei aus WORK_DIR zurück nach IN_DIR verschoben: {name}")
            moved += 1
        except OSError as e:
            logger.error(f"Konnte {path} nicht nach IN_DIR zurückverschieben: {e}")
    return moved


_last_periodic_tasks_run = 0.0


def run_periodic_tasks(min_interval_sec=10):
    """
    Führt config.load_configuration()+write_heartbeat() gedrosselt aus (max. alle
    min_interval_sec Sekunden), statt bei jedem einzelnen inotify-Event.
    Ohne diese Drosselung kann eine Event-Flut (z.B. während eine große Datei
    gerade per rsync/scp nach config.IN_DIR kopiert wird - viele IN_MODIFY-Events pro
    Sekunde) die CPU durch permanentes Config-Neuladen auslasten, obwohl der
    Daemon aus Nutzersicht "idle" ist (noch kein Upload gestartet).
    """
    global _last_periodic_tasks_run
    now = time.monotonic()
    if now - _last_periodic_tasks_run < min_interval_sec:
        return
    _last_periodic_tasks_run = now
    config.load_configuration(log_changes=True)
    write_heartbeat()


# True, wenn wait_for_input() die zuletzt gelieferte Datei über ein
# IN_CLOSE_WRITE/IN_MOVED_TO-Event bekommen hat: der Schreiber hat sie
# geschlossen bzw. fertig hineinverschoben, die Wartezeit
# (INCOMING_SETTLE_SEC) entfällt dann. Funde des Verzeichnis-Scans (Start,
# 10-s-Fallback, Polling ohne inotify) können dagegen noch wachsen.
last_input_from_event = False


def wait_for_input(target_dir=None, inotify_adapter=None):
    if target_dir is None:
        target_dir = config.IN_DIR
    """
    Blockiert den Prozess im Dämonenmodus, bis eine neue Datei per inotify signalisiert
    oder per Polling-Fallback im Eingangsordner gefunden wird.
    """
    global last_input_from_event
    last_input_from_event = False
    # Ändert ein Hot-Reload während des Wartens IN_DIR, kehrt die Funktion mit
    # None zurück, damit run_daemon() das neue Verzeichnis überwacht.
    in_dir_at_start = config.IN_DIR
    config.load_configuration(log_changes=True)

    # Prüfe zuerst, ob bereits verarbeitbare Dateien im Ordner liegen
    existing = find_existing_video(target_dir)
    if existing:
        logger.info(f"Bestehende Datei gefunden: {existing}")
        return existing

    logger.info(f"Warte via inotify auf neue Dateien in {target_dir}...")

    # Fallback-Schleife falls inotify nicht im System geladen ist
    if not HAS_INOTIFY or inotify_adapter is None:
        if not HAS_INOTIFY:
            logger.warning("inotify-Modul nicht verfügbar, nutze Polling-Fallback.")
        while True:
            if shutdown_requested():
                return None
            time.sleep(10)
            if shutdown_requested():
                return None
            config.load_configuration(log_changes=True)
            write_heartbeat()
            if in_dir_at_start != config.IN_DIR:
                return None
            existing = find_existing_video(target_dir)
            if existing:
                return existing

    # Event-Loop für inotify
    while True:
        try:
            # yield_nones=True sorgt dafür, dass die Schleife auch ohne
            # Dateisystem-Events alle timeout_s Sekunden die Kontrolle
            # zurückbekommt (Config-Reload, Heartbeat, Polling-Fallback).
            # Mit yield_nones=False (wie zuvor) wurde der "if event is None"-
            # Zweig unten nie erreicht - totes Coder, das effektiv jede
            # periodische Prüfung während des Wartens verhinderte.
            for event in inotify_adapter.event_gen(yield_nones=True, timeout_s=10):
                if shutdown_requested():
                    return None

                run_periodic_tasks()
                if in_dir_at_start != config.IN_DIR:
                    return None

                if event is None:
                    existing = find_existing_video(target_dir)
                    if existing:
                        logger.info(f"Datei via Fallback-Timer erkannt: {existing}")
                        return existing
                    continue

                (_, type_names, path, filename) = event

                # Zusätzliche Absicherung (falls die installierte inotify-Version
                # mask= ignoriert): reine Verzeichnis-Events sofort verwerfen,
                # bevor unnötige Vergleiche/Logs anfallen.
                if "IN_ISDIR" in type_names:
                    continue

                # Reagiere auf abgeschlossene Schreibvorgänge oder Verschiebungen
                if any(t in type_names for t in ["IN_CLOSE_WRITE", "IN_MOVED_TO"]) and filename.lower().endswith(VIDEO_EXTENSIONS):
                    full_path = os.path.join(path, filename)
                    if os.path.isfile(full_path):
                        logger.info(f"Datei erfolgreich via inotify erkannt: {full_path}")
                        last_input_from_event = True
                        return full_path
        except Exception as e:  # noqa: BLE001 - Sicherheitsnetz für den gesamten Inotify-Loop; die inotify-Bibliothek kann diverse, nicht klar typisierte Fehler werfen
            logger.error(f"Fehler beim Inotify-Observer: {e}")
            if shutdown_requested():
                return None
            time.sleep(5)
            existing = find_existing_video(target_dir)
            if existing:
                return existing


_shutdown_requested = False


def _handle_shutdown_signal(signum, _frame):
    global _shutdown_requested
    logger.info(f"Signal {signal.Signals(signum).name} empfangen, beende nach der aktuellen Datei...")
    _shutdown_requested = True


def install_signal_handlers():
    """
    Registriert SIGTERM/SIGINT für einen sauberen Shutdown. `systemctl stop`
    (und `docker stop`) senden SIGTERM, das Python OHNE eigenen Handler nicht in
    ein KeyboardInterrupt übersetzt - der Prozess würde sofort beendet, ohne der
    aktuell laufenden Datei die Chance zu geben, einen Chunk sauber abzuschließen.
    Registriert denselben Handler auch für SIGINT (Ctrl+C), damit sich beide
    Signale identisch verhalten. Nur aus dem Hauptthread aufrufbar (siehe
    signal.signal()-Doku) - run_daemon() wird ausschließlich von main() so
    aufgerufen, daher hier kein Try/Except-Fallback nötig wie bei HAS_FCNTL/
    HAS_INOTIFY oben.
    """
    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)


def shutdown_requested():
    return _shutdown_requested


_lock_file_handle = None


def acquire_instance_lock():
    """
    Verhindert per exklusivem Filesystem-Lock, dass zwei Instanzen des Skripts
    (z.B. Daemon + Auto-Modus, oder zwei Daemons) gleichzeitig dieselben
    IN_DIR/WORK_DIR-Verzeichnisse bearbeiten und sich Dateien gegenseitig wegschnappen.
    Gibt True zurück, wenn der Lock erfolgreich erworben wurde.

    Die Lock-Datei liegt in WORK_DIR statt im Temp-Verzeichnis: /tmp ist pro
    Container (und pro Host) getrennt, zwei Container auf demselben
    /srv/media-pipeline-Mount hätten sich dort also nie gesehen. Über NFS ist
    flock() je nach Server/Mount-Optionen trotzdem nicht verlässlich.
    """
    global _lock_file_handle

    if not HAS_FCNTL:
        logger.warning("fcntl nicht verfügbar (kein Unix-System) - Lockfile-Schutz übersprungen.")
        return True

    lock_path = os.path.join(config.WORK_DIR, ".yt-upload.lock")
    try:
        # Handle bleibt bewusst für die gesamte Prozesslaufzeit offen, damit der
        # flock() gehalten wird; ein `with`-Block würde ihn sofort wieder
        # schließen und den Lock damit freigeben. "a" statt "w", damit ein
        # abgewiesener zweiter Start die PID der laufenden Instanz nicht leert;
        # gekürzt wird erst, nachdem der Lock tatsächlich erworben wurde.
        _lock_file_handle = open(lock_path, "a")  # noqa: SIM115
        fcntl.flock(_lock_file_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_file_handle.truncate(0)
        _lock_file_handle.write(str(os.getpid()))
        _lock_file_handle.flush()
        return True
    except BlockingIOError:
        from yt_upload import __title__
        logger.error(
            f"Es läuft bereits eine andere Instanz von {__title__} (Lock: {lock_path}). Breche ab."
        )
        return False
    except OSError as e:
        # z.B. WORK_DIR fehlt oder ist nicht beschreibbar - nicht als
        # "andere Instanz läuft" melden, das würde in die falsche Richtung führen.
        logger.error(f"Konnte Lock-Datei {lock_path} nicht anlegen/sperren ({e}). Breche ab.")
        return False


def run_daemon():
    """
    Dauerhafte Überwachung des Eingangsverzeichnisses mittels Inotify (mit
    Polling-Fallback). Läuft bis SIGTERM/SIGINT (siehe install_signal_handlers()):
    eine bereits erkannte Datei wird noch fertig verarbeitet, es wird aber keine
    neue Datei mehr aus IN_DIR entgegengenommen.
    """
    logger.info("Starte Dämon-Modus...")
    install_signal_handlers()

    current_watched_dir = None
    inotify_adapter = None

    try:
        while not shutdown_requested():
            config.load_configuration(log_changes=True)
            write_heartbeat()

            # Bei Pfadänderung inotify Tree neu initialisieren
            if HAS_INOTIFY and current_watched_dir != config.IN_DIR:
                try:
                    logger.info(f"Initialisiere InotifyTree auf: {config.IN_DIR}")
                    inotify_adapter = inotify_tree.InotifyTree(config.IN_DIR, mask=WATCH_MASK)
                    current_watched_dir = config.IN_DIR
                except Exception as e:  # noqa: BLE001 - inotify-Bibliothek hat keine eng gefasste Exception-Hierarchie; jeder Fehler hier soll auf den Polling-Fallback zurückfallen statt den Daemon abzubrechen
                    logger.error(f"Konnte InotifyTree für {config.IN_DIR} nicht initialisieren: {e}")
                    inotify_adapter = None

            input_file = wait_for_input(config.IN_DIR, inotify_adapter=inotify_adapter)
            if input_file:
                try:
                    process_single_file(input_file, args=None, wait_for_settle=not last_input_from_event)
                except Exception as e:  # noqa: BLE001 - z.B. Verschieben nach WORK_DIR nicht möglich (Rechte, Platte voll): weiterlaufen und später erneut versuchen
                    logger.error(f"Datei {input_file} konnte nicht verarbeitet werden, neuer Versuch in 10s: {e}")
                    time.sleep(10)
    except KeyboardInterrupt:
        # Fallback, falls SIGINT ausnahmsweise doch als Exception ankommt (z.B. wenn
        # install_signal_handlers() den Handler aus irgendeinem Grund nicht setzen konnte).
        logger.info("Dämon-Modus beendet (KeyboardInterrupt).")
    else:
        logger.info("Dämon-Modus beendet (Signal empfangen).")
