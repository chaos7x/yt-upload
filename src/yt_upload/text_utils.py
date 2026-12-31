"""
Reine Text-/Metadaten-Hilfsfunktionen: Titel, Kategorie-Mapping, Datumsformate,
Sanitizing und Zensur.
"""

import logging
import re
import unicodedata
from datetime import UTC, datetime, timedelta

from yt_upload import config

logger = logging.getLogger(__name__)


def truncate_title(title: str, max_length: int = 100) -> str:
    """Kürzt Titel unter Einhaltung des YouTube-Limits von 100 Zeichen."""
    if not title:
        return ""
    if len(title) <= max_length:
        return title
    return title[: max_length - 3].rstrip() + "..."


# Kategorien mit "assignable": true (videoCategories.list). Die übrigen
# (18, 21, 30-44: Horror, Drama, Family, ...) führt YouTube nur auf, ein Upload
# damit scheitert mit invalidCategoryId.
_ASSIGNABLE_CATEGORY_IDS = {"1", "2", "10", "15", "17", "19", "20", "22", "23", "24", "25", "26", "27", "28", "29"}


def get_valid_category_id(category_input):
    """Mappt Kategorie-Namen auf die offiziellen numerischen YouTube-IDs."""
    if not category_input:
        return "22"

    # Nur vergebene IDs durchreichen: der genre-Tag von tw-recorder ist der
    # Name des Spiels, und das kann auch "2048" heißen.
    if str(category_input).isdigit() and str(category_input) in _ASSIGNABLE_CATEGORY_IDS:
        return str(category_input)

    cat_lower = str(category_input).lower()
    mapping = {
        "film & animation": "1",
        "autos & vehicles": "2",
        "music": "10",
        "pets & animals": "15",
        "sports": "17",
        "short movies": "18",
        "travel & events": "19",
        "gaming": "20",
        "videoblogging": "21",
        "people & blogs": "22",
        "comedy": "23",
        "entertainment": "24",
        "news & politics": "25",
        "howto & style": "26",
        "education": "27",
        "science & technology": "28",
        "nonprofits & activism": "29",
        "movies": "30",
        "anime/animation": "31",
        "action/adventure": "32",
        "classics": "33",
        "documentary": "35",
        "drama": "36",
        "family": "37",
        "foreign": "38",
        "horror": "39",
        "sci-fi/fantasy": "40",
        "thriller": "41",
        "shorts": "42",
        "shows": "43",
        "trailers": "44",
    }

    for key, val in mapping.items():
        if key in cat_lower and val in _ASSIGNABLE_CATEGORY_IDS:
            return val

    return "22"


def normalize_recording_date(value):
    """Konvertiert Datumsangaben in das ISO-8601 UTC-Format für die API."""
    if not value:
        return None

    value = str(value).strip()

    if re.fullmatch(r"\d{8}", value):
        parsed = datetime.strptime(value, "%Y%m%d").replace(tzinfo=UTC)
        return parsed.isoformat().replace("+00:00", "Z")

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        parsed = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
        return parsed.isoformat().replace("+00:00", "Z")

    return value


def usable_tag_date(value):
    """
    DATE-Tag, sofern er ein vollständiges Datum enthält, sonst None. Ein reines
    Jahr ("2023", bei Musikvideos üblich) oder "00000000" lehnt die API als
    invalidRecordingDetails ab - daran soll nicht der ganze Upload scheitern.
    """
    try:
        normalized = normalize_recording_date(value)
    except ValueError:
        normalized = None
    start = parse_start_time(normalized)
    if start is None:
        if value:
            logger.info(f"DATE-Tag '{value}' ist kein vollständiges Datum und wird nicht als Aufnahmedatum verwendet.")
        return None
    # Reines Datum unverändert lassen, das wandelt normalize_recording_date() beim Upload um
    return value if normalized != value.strip() else format_recording_datetime(start)


def parse_start_time(value):
    """
    Wandelt den RECORDING_START-Tag (von tw-recorder, z.B. "2026-10-01T20:15:00Z")
    in ein UTC-datetime um. Ohne Zeitzone wird UTC angenommen. Gibt None
    zurück, wenn der Wert fehlt oder nicht parsebar ist.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).replace(microsecond=0)


def segment_start_time(start, segment_index, segment_time_sec=None):
    """Startzeit von Segment segment_index (0-basiert) bei Splitting nach segment_time_sec
    (Standard config.SEGMENT_TIME_SEC)."""
    if start is None:
        return None
    if segment_time_sec is None:
        segment_time_sec = config.SEGMENT_TIME_SEC
    return start + timedelta(seconds=segment_index * segment_time_sec)


def format_recording_datetime(start):
    """ISO-8601-UTC-Format für recordingDetails.recordingDate (z.B. 2026-10-01T20:15:00Z)."""
    return start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_start_time_line(start):
    """
    Beschreibungszeile mit der Startzeit, in der lokalen Zeitzone des
    Prozesses (TZ-Variable; im Container ohne TZ also UTC), z.B.
    "Aufnahmestart: 01.10.2026 22:15 CEST".
    """
    local = start.astimezone()
    return f"Aufnahmestart: {local.strftime('%d.%m.%Y %H:%M')} {local.tzname() or 'UTC'}"


def sanitize_text(text):
    """
    Entfernt Steuerzeichen und ungültige Klammern (<, >) für die YouTube API,
    bewahrt aber bewusst Zeilenumbrüche (\\n) - mehrzeilige Beschreibungen
    (z.B. von yt-dlp mit --embed-metadata erzeugte Video-Beschreibungen mit
    Absätzen/Links) würden sonst zu einem einzigen Textblock zusammengequetscht.
    unicodedata.category('\\n') ist 'Cc' (Steuerzeichen) und würde ohne
    Sonderbehandlung mitentfernt.
    """
    if not text:
        return text

    # Kurzform <3 in Herz umwandeln
    text = text.replace("<3", "♥")

    # Spitzzeichen für die API entfernen
    text = text.replace("<", "").replace(">", "")

    # Steuerzeichen entfernen (NUL, BEL etc.), \n dabei ausdrücklich erhalten
    # sowie einzelne Surrogates ('Cs'): so stellt Python nicht als UTF-8 lesbare Bytes
    # eines Dateinamens dar, der ohne title-Tag zum Titel wird - die API nimmt sie nicht an.
    cleaned_chars = [c for c in text if c == '\n' or unicodedata.category(c) not in ('Cc', 'Cs')]
    result = ''.join(cleaned_chars)

    # Nur horizontalen Whitespace (Leerzeichen/Tabs/\r) pro Zeile zusammenfassen -
    # \s+ würde \n mit erfassen und die Zeilenumbrüche doch wieder zerstören.
    lines = [re.sub(r'[^\S\n]+', ' ', line).strip() for line in result.split('\n')]
    return '\n'.join(lines).strip()


def parse_location(location_str):
    """Verarbeitet Geokoordinaten aus String-Formaten (latitude=X,longitude=Y)."""
    if not location_str:
        return None
    try:
        parts = dict(item.split('=') for item in location_str.split(','))
        loc = {
            "latitude": float(parts["latitude"]),
            "longitude": float(parts["longitude"])
        }
        if "altitude" in parts:
            loc["altitude"] = float(parts["altitude"])
        return loc
    except (ValueError, KeyError, TypeError) as e:
        # Rohe Koordinaten sind Standortdaten und dürfen laut Logging-Policy nur
        # auf DEBUG-Level erscheinen, nie auf WARNING/INFO oder höher.
        logger.warning(f"Konnte Location-String nicht parsen: {e}")
        logger.debug(f"Fehlerhafter Location-String war: '{location_str}'")
        return None


def censor_text(text: str) -> str:
    """
    Durchsucht den übergebenen Text nach Wörtern aus der Konfigurations-Blacklist
    und ersetzt gefundene Treffer durch Sternchen (*), unter Beibehaltung der Wortlänge.
    """
    if not config.ENABLE_DESCRIPTION_CENSOR or not text:
        return text

    if config.DESCRIPTION_BLACKLIST:
        escaped_words = [re.escape(word) for word in config.DESCRIPTION_BLACKLIST if word.strip()]
        if escaped_words:
            pattern = re.compile(r'(?i)' + '|'.join(escaped_words))

            def replace_match(match):
                matched_str = match.group(0)
                return '*' * len(matched_str)

            text = pattern.sub(replace_match, text)

    return text

