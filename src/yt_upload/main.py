"""CLI-Einstiegspunkt: Argument-Parsing und Moduswahl (Datei/Auto-Batch/Dämon)."""

import argparse
import logging
import os
import sys

from yt_upload import __title__, __version__, config
from yt_upload.daemon import (
    acquire_instance_lock,
    find_existing_video,
    recover_work_files,
    run_daemon,
)
from yt_upload.fileutils import ensure_directories, purge_done, requeue_retries
from yt_upload.healthcheck import run_healthcheck
from yt_upload.logging_setup import setup_logging
from yt_upload.pipeline import process_single_file
from yt_upload.text_utils import truncate_title

logger = logging.getLogger(__name__)


def _parse_bool(value):
    """argparse-Typ-Konverter für explizite Boolean-CLI-Werte (--embeddable=true/false)."""
    normalized = str(value).strip().lower()
    if normalized in ("true", "1", "yes", "on"):
        return True
    if normalized in ("false", "0", "no", "off"):
        return False
    raise argparse.ArgumentTypeError(f"Ungültiger Boolean-Wert: '{value}' (erwartet: true/false)")


def _parse_split_hours_arg(value):
    """argparse-Typ-Konverter für --split-hours: Stunden (3.5 oder 3,5, 0 = aus) -> Sekunden."""
    seconds = config.split_hours_to_sec(value)
    if seconds is None:
        raise argparse.ArgumentTypeError(f"Ungültige Split-Länge: '{value}' (erwartet: Stunden >= 0, z.B. 3.5)")
    return seconds


class _HelpFormatter(argparse.ArgumentDefaultsHelpFormatter):
    """Wie ArgumentDefaultsHelpFormatter, aber ohne "(default: None)".

    Bei den meisten Optionen bedeutet None nicht "aus"/False, sondern "nicht
    gesetzt - Wert kommt aus Container-Metadaten bzw. upload.conf". Da die
    Config beim Parsen noch nicht geladen ist, beschreibt der jeweilige
    Hilfetext diese Fallback-Kette selbst.
    """

    def _get_help_string(self, action):
        if action.default is None:
            return action.help
        return super()._get_help_string(action)


def parse_arguments(argv=None):
    """Initialisiert das Parsing der Kommandozeilenargumente.

    argv=None (Standard) lässt argparse wie gewohnt sys.argv[1:] lesen; ein
    expliziter Wert (z.B. in Tests) überschreibt das, ohne sys.argv patchen
    zu müssen.
    """
    parser = argparse.ArgumentParser(
        description=f"{__title__} v{__version__}",
        formatter_class=_HelpFormatter
    )

    parser.add_argument(
        "files", nargs="*", metavar="file",
        help="Pfad(e) zur/zu den hochzuladenden Videodatei(en) (im manuellen Modus). Bei mehreren "
             "Dateien werden diese nacheinander mit denselben Metadaten hochgeladen (siehe --title-template)."
    )
    parser.add_argument(
        "-f", "--config", metavar="PATH", default=None,
        help="Eigene Config-Datei statt /etc/yt-upload/upload.conf + conf.d (nicht damit gemischt, "
             "Umgebungsvariablen gelten weiterhin). Standard: System-Config"
    )
    parser.add_argument("-a", "--auto", action="store_true", help="Automatischer Batch-Modus für ein Verzeichnis")
    parser.add_argument("-D", "--daemon", action="store_true", help="Dämon-Modus: Dauerhafte inotify-Verzeichnisüberwachung (benötigt zusätzlich das Paket yt-upload-daemon)")
    parser.add_argument("--healthcheck", action="store_true", help="Prüft nur den Heartbeat des laufenden Dämons und beendet sich sofort (für Docker HEALTHCHECK)")
    parser.add_argument("--requeue-retries", action="store_true", help="Verschiebt alle Dateien aus RETRY_DIR zurück nach IN_DIR und beendet sich sofort (für einen periodischen systemd-Timer, siehe yt-upload-retry.timer)")
    parser.add_argument("--purge-done", action="store_true", help="Löscht Dateien, die seit mindestens done_retention_days (Standard: 7, 0 = aus) in DONE_DIR liegen, und beendet sich sofort (für einen periodischen systemd-Timer, siehe yt-upload-purge.timer)")

    parser.add_argument("-t", "--title", help="Video-Titel (Standard: title-Tag der Datei, sonst Dateiname)")
    parser.add_argument(
        "--title-template", default="{title} (Teil {n}/{total})",
        help="Titel-Vorlage bei mehreren Dateien in einem Aufruf (nur wirksam, wenn -t/--title "
             "gesetzt ist). Platzhalter: {title}, {n} (1-basierter Index), {total}"
    )
    desc_group = parser.add_mutually_exclusive_group()
    desc_group.add_argument("-d", "--description", help="Video-Beschreibung (Standard: comment/description-Tag der Datei, sonst default_description aus upload.conf)")
    desc_group.add_argument("--description-file", help="Pfad zu einer Textdatei mit der Video-Beschreibung (alternativ zu -d/--description, gleicher Fallback)")
    parser.add_argument("-c", "--category", help="Kategorie ID oder Name (z.B. Entertainment, Gaming, 22). Standard: genre-Tag der Datei, sonst default_category aus upload.conf")
    parser.add_argument("-v", "--version", action="version", version=f"{__title__} v{__version__}")
    parser.add_argument("--tags", help="Kommagetrennte Liste von Tags (Standard: genre-Tag der Datei, sonst default_tags aus upload.conf)")
    
    parser.add_argument("--privacy", choices=["public", "private", "unlisted"], default=None, help="Sichtbarkeit (Standard: private für Artists aus [force_private], sonst privacy_status aus upload.conf, sonst unlisted; mit --publish-at immer private)")

    parser.add_argument(
        "--split-hours", dest="split_time_sec", type=_parse_split_hours_arg, default=None, metavar="STUNDEN",
        help="Nur für manuell übergebene Dateien: Videos länger als STUNDEN in Teile dieser Länge splitten "
             "(Kommazahl erlaubt, z.B. 3.5). Standard: kein Splitting; split_hours und [split_hours] aus "
             "upload.conf gelten nur für -a/-D"
    )

    parser.add_argument("--thumbnail", help="Pfad zu benutzerdefiniertem Thumbnail-Bild (Standard: eingebettetes Cover, sonst automatisch generiert, falls auto_generate_thumbnail aktiv)")
    parser.add_argument("--playlist", help="Name der Ziel-Playlist (Standard: playlist_name aus upload.conf bzw. Artist bei enable_dynamic_playlists; leer = keine Playlist)")
    parser.add_argument("--publish-at", help="Geplante Veröffentlichung (ISO-Format 8601). Ohne Angabe: sofort gemäß --privacy")
    parser.add_argument("--license", choices=["youtube", "creativeCommon"], default=None, help="Videolizenz (Standard: youtube)")
    parser.add_argument("--location", help="Geo-Koordinaten (Format: 'latitude=50.9,longitude=6.9'). Ohne Angabe: kein Standort")
    parser.add_argument("--recording-date", help="Aufnahmedatum (Standard: RECORDING_START-Tag der Datei (tw-recorder), sonst date-Tag, sonst keins)")

    parser.add_argument("--default-language", default=None, help="Standardsprache des Titels/der Beschreibung (Standard: default_language aus upload.conf, sonst de)")
    parser.add_argument("--default-audio-language", default=None, help="Standardsprache des Audios (Standard: default_language aus upload.conf, sonst de)")
    parser.add_argument("--embeddable", type=_parse_bool, default=None, metavar="{true,false}", help="Einbetten auf externen Seiten erlauben oder verbieten (true/false). Standard: allow_embedding aus upload.conf, sonst true")

    parser.add_argument("--credentials-file", default=None, help="Pfad zur OAuth Credentials JSON (Standard: credentials_file aus upload.conf bzw. CREDENTIALS_FILE, sonst /etc/yt-upload/ bzw. /app/oauth/youtube-upload-credentials.json)")
    parser.add_argument("--client-secrets", help="Pfad zur Google Client Secrets JSON (Standard: client_id/client_secret aus der Credentials-Datei)")
    parser.add_argument("--chunksize", type=int, default=config.DEFAULT_CHUNKSIZE, help="Upload Chunk-Größe in Bytes")
    parser.add_argument("--open-link", action="store_true", help="Nach Upload Video-URL im Standardbrowser öffnen")

    return parser.parse_args(argv)


def _apply_description_file(args):
    """
    Ersetzt args.description durch den Inhalt von args.description_file, falls
    gesetzt (mutually exclusive mit -d/--description, siehe parse_arguments()).
    Bricht mit sys.exit(1) ab, wenn die angegebene Datei nicht existiert.
    """
    if not args.description_file:
        return
    if not os.path.exists(args.description_file):
        logger.error(f"Angegebene Beschreibungsdatei existiert nicht: {args.description_file}")
        sys.exit(1)
    with open(args.description_file, encoding="utf-8") as f:
        args.description = f.read()


def _resolve_file_args(args, index, total):
    """
    Wendet bei mehreren Dateien in einem Aufruf --title-template auf einen
    expliziten -t/--title an (z.B. "Konzert (Teil 2/3)"). Ohne explizit gesetzten
    Titel bleibt args.title unverändert (None), da process_single_file() dann
    ohnehin pro Datei einen eigenen Titel aus Metadaten/Dateiname ableitet - eine
    Nummerierung ergäbe dort keinen Sinn, weil die Titel schon unterschiedlich sind.
    """
    if total <= 1 or not args.title:
        return args
    file_args = argparse.Namespace(**vars(args))
    title = args.title_template.format(title=args.title, n=index + 1, total=total)
    # Über 100 Zeichen (YouTube-Limit) den Titel kürzen, nicht die Nummer am Ende
    overflow = len(title) - 100
    if 0 < overflow < len(args.title) - 3:
        title = args.title_template.format(
            title=truncate_title(args.title, len(args.title) - overflow), n=index + 1, total=total
        )
    file_args.title = title
    return file_args


def main():
    """Hauptablaufsteuerung abhängig von den übergebenen Parametern."""
    # --healthcheck wird bewusst vor jeglicher Config-/Verzeichnis-/Logging-
    # Initialisierung behandelt: der Aufruf soll schnell sein und keine
    # Nebenwirkungen haben, da er typischerweise alle paar Sekunden von einem
    # externen Healthcheck (Docker HEALTHCHECK, Kubernetes livenessProbe)
    # ausgeführt wird.
    args = parse_arguments()
    if args.healthcheck:
        sys.exit(run_healthcheck())

    # Kein Betriebsmodus gewählt (bloßer Aufruf ohne Argumente) - nur die
    # Kurzhilfe ausgeben und beenden, BEVOR Config/Verzeichnisse/Logging
    # initialisiert werden. Ohne diese Prüfung würde ein reiner
    # Hilfe-Aufruf auf Systemen, auf denen IN_DIR/WORK_DIR/etc. (oder die
    # Logdatei) nicht anlegbar sind (z.B. Bare-Metal-Installation ohne
    # gesetztes upload.conf, Aufruf aus einem schreibgeschützten
    # Verzeichnis), unnötige Permission-Warnungen erzeugen.
    if not (args.files or args.auto or args.daemon or args.requeue_retries or args.purge_done):
        print(f"{__title__} v{__version__}\n")
        print("Bitte einen Betriebsmodus wählen:")
        print("  - Einzelne Datei:  yt-upload /pfad/zum/video.mp4")
        print("  - Mehrere Dateien: yt-upload video1.mp4 video2.mp4 ...")
        print("  - Auto-Pipeline:   yt-upload -a")
        print("  - Dämon-Modus:     yt-upload -D (benötigt zusätzlich das Paket yt-upload-daemon)")
        print("  - Retry-Requeue:   yt-upload --requeue-retries (für einen periodischen systemd-Timer)")
        print("  - DONE aufräumen:  yt-upload --purge-done (für einen periodischen systemd-Timer)")
        print("\nNutze -h oder --help für alle Optionen.")
        return

    if args.config:
        if not os.path.isfile(args.config):
            sys.exit(f"Config-Datei nicht gefunden: {args.config}")
        config.use_config_file(args.config)
    else:
        config.load_configuration(log_changes=False)

    # --requeue-retries ist ein eigener, kurzlebiger Modus (wie --healthcheck)
    # ohne Instanz-Lock/Datei-Upload-Logik: er verschiebt nur Dateien zwischen
    # zwei bereits von Auto-Batch/Dämon verwalteten Verzeichnissen und beendet
    # sich danach sofort - typischerweise von einem systemd-Timer aufgerufen.
    if args.requeue_retries:
        setup_logging()
        moved = requeue_retries()
        logger.info(f"Requeue abgeschlossen: {moved} Datei(en) von RETRY_DIR zurück nach IN_DIR verschoben.")
        return

    # --purge-done: ebenso kurzlebig und ohne Instanz-Lock - löscht nur alte
    # Dateien aus DONE_DIR, die der Dämon nach dem Verschieben nie wieder anfasst.
    if args.purge_done:
        setup_logging()
        deleted = purge_done()
        logger.info(f"DONE-Aufräumen abgeschlossen: {deleted} Datei(en) gelöscht.")
        return

    # Nur Auto-Batch (-a) und Dämon (-D) verwalten Dateien über die festen
    # IN_DIR/WORK_DIR/DONE_DIR/CORRUPT_DIR/RETRY_DIR-Verzeichnisse. Der
    # manuelle Datei-Modus verarbeitet die übergebene(n) Datei(en) an Ort und
    # Stelle (process_single_file(..., manage_files=False)) und braucht diese
    # Verzeichnisse daher nicht - wichtig für professionelle CLI-Nutzung, wo
    # weder ein /srv/media-pipeline-Setup noch eine upload.conf existiert.
    if args.auto or args.daemon:
        ensure_directories()

    setup_logging()

    logger.info(f"=== {__title__} v{__version__} gestartet ===")

    # Der Instanz-Lock schützt nur davor, dass sich Auto-Batch und Dämon (die
    # sich IN_DIR/WORK_DIR teilen) gegenseitig Dateien wegschnappen - siehe
    # acquire_instance_lock() in daemon.py. Der manuelle Datei-Modus rührt
    # diese Verzeichnisse gar nicht mehr an (manage_files=False) und darf
    # daher problemlos parallel zu einem laufenden Dämon einen Einzel-Upload
    # fahren, ohne künstlich mit "Es läuft bereits eine andere Instanz"
    # abgewiesen zu werden.
    if args.auto or args.daemon:
        if not acquire_instance_lock():
            sys.exit(1)
        recover_work_files()

    # Modus 1: Manueller Upload einer oder mehrerer angegebener Dateien
    if args.files:
        missing = [f for f in args.files if not os.path.exists(f)]
        if missing:
            for f in missing:
                logger.error(f"Angegebene Datei existiert nicht: {f}")
            sys.exit(1)

        _apply_description_file(args)

        total = len(args.files)
        failed = [
            file_path for index, file_path in enumerate(args.files)
            if not process_single_file(file_path, _resolve_file_args(args, index, total), manage_files=False)
        ]
        # Exit-Code 1, damit z.B. `yt-upload video.mp4 && rm video.mp4` bei
        # einem fehlgeschlagenen Upload nicht das Original löscht.
        if failed:
            logger.error(f"{len(failed)} von {total} Datei(en) nicht hochgeladen: {', '.join(failed)}")
            sys.exit(1)

    # Modus 2: Auto-Batch – verarbeitet alle bereits vorhandenen Dateien nacheinander
    elif args.auto:
        logger.info(f"Starte einmalige Batch-Verarbeitung in {config.IN_DIR}...")
        while True:
            file_to_process = find_existing_video(config.IN_DIR)
            if not file_to_process:
                logger.info("Keine weiteren Dateien im Eingangsverzeichnis gefunden.")
                break
            process_single_file(file_to_process, args=None)

    # Modus 3: Dämonen-Modus – Dauerhafte Überwachung mittels Inotify
    elif args.daemon:
        run_daemon()


if __name__ == "__main__":
    main()
