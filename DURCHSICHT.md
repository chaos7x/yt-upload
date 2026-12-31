# Durchsicht von yt-upload auf Fehler

Stand: 2026-12-31, Ausgangspunkt v1.19.1. Gesucht wurden normale Fehler (falsche Ergebnisse,
Datenverlust, fehlende Fehlerbehandlung, Sonderfälle), kein Stil und kein Umbau.
Fehler in Abhängigkeiten sind ausgenommen. Jeder behobene Fehler hat einen eigenen Commit
mit einem Test, der vorher scheiterte.

| Teil | Dateien | Stand |
|---|---|---|
| 1. Dateiablauf und Datenverlust | `pipeline.py`, `fileutils.py`, `main.py` | erledigt |
| 2. Videos prüfen und splitten | `media.py` | erledigt |
| 3. YouTube-Zugriff | `youtube_api.py` | erledigt |
| 4. Dämon und inotify | `daemon.py`, `inotify_tree.py`, `healthcheck.py` | erledigt |
| 5. Konfiguration, Logging, Texte | `config.py`, `logging_setup.py`, `text_utils.py` | erledigt |
| 6. Einrichtung und Pakete | `get_token.py`, `debian/`, `freebsd/`, `entrypoint.sh`, Build-Skripte | erledigt |

## Behobene Fehler

### Teil 1: Dateiablauf und Datenverlust

| Commit | Was war falsch | Wen trifft es |
|---|---|---|
| `3346380` | Ein Fehler beim Splitting beendete den Dämon, das Video blieb in work | Dämon, lange Videos |
| `72afc0b` | Nach Absturz oder Stopp blieben Videos für immer in work. Sie gehen beim Start zurück nach incoming (mit Marc abgestimmt) | Dämon, `-a` |
| `6874614` | Der Fortschritt eines anderen Videos gleichen Namens wurde übernommen, Teile wurden nie hochgeladen | wiederkehrende Dateinamen |
| `71f7219` | Beim Umbenennen in retry ging der Fortschritt verloren, Teile wurden doppelt hochgeladen | `allow_overwrite=false` |
| `1589119` | Abbruch beim Schreiben hinterließ eine kaputte Progress-Datei | alle mit Splitting |
| `a505d7f` | Das Thumbnail war nach Teil 1 gelöscht | alle mit Splitting |
| `d92b6a2` | "(Teil n/m)" wurde bei langen Titeln abgeschnitten | lange Titel |
| `d01c710` | Verschwand eine Datei während der Prüfung, stürzte der Dämon ab | Dämon |
| `2ad7978` | Dateinamen über 240 Bytes scheiterten an Progress- und Teildateien | lange Namen, Umlaute |
| `170ebd5` | Dateien mit Änderungsdatum in der Zukunft blieben liegen | Kopien von anderen Rechnern |
| `418b117` | Ein fehlgeschlagener manueller Upload endete mit Exit-Code 0 | Skripte |

### Teil 2: Videos prüfen und splitten

| Commit | Was war falsch | Wen trifft es |
|---|---|---|
| `0340acd` | Splitting von `video.mkv` löschte fremde Dateien wie `video_party.mkv` | manuelle Uploads |
| `5560ff7` | Latin-1-Umlaute in Tags oder Namen ließen ffprobe-Aufrufe abstürzen | alte Dateien |
| `fc1e1b2` | Ein "%" im Dateinamen ließ das Splitting scheitern | alle mit Splitting |
| `34708de` | Relative Namen wie `S01:E02.mkv` oder `-intro.mkv` galten als defekt | manuelle Uploads |
| `a585008` | ffmpeg las die Standardeingabe mit und schluckte z.B. Zeilen einer Shell-Schleife | Skripte |

### Teil 3: YouTube-Zugriff

| Commit | Was war falsch | Wen trifft es |
|---|---|---|
| `a240ab1` | Netz-, Server- und Login-Fehler schickten heile Videos nach corrupt. Sie gehen jetzt nach retry (mit Marc abgestimmt) | alle |
| `c63a399` | Ein Upload ohne Bestätigung oder ohne Video-ID galt als Erfolg | alle |
| `916f18b` | Scheiterte der Abruf der Playlists, wurde eine doppelte angelegt | Playlist-Nutzer |
| `cff833e` | Ein unvollständiger DATE-Tag ("2023") verhinderte den Upload | Dateien aus anderen Quellen |
| `c7adfa6` | Manche Genre-Tags ergaben eine Kategorie, die YouTube ablehnt | Dateien mit Genre-Tag |
| `0fcfb79` | Anführungszeichen fehlten bei der Tag-Länge, Restzeit über 24 h war falsch | viele Tags, langsame Leitung |

### Teil 4: Dämon und inotify

| Commit | Was war falsch | Wen trifft es |
|---|---|---|
| `90f4c27` | Ein fehlgeschlagenes Verschieben nach work beendete den Dämon | Rechtefehler, volle Platte |
| `671215d` | Dateien in neu angelegten Ordnern wurden nicht sofort gemeldet, Überlauf und Watch-Limit blieben unbemerkt | Dämon |
| `c18cf01` | Bei gleichzeitig eintreffenden Dateien gingen Ereignisse verloren | Dämon |
| `670ba6b` | Ein per Hot-Reload geändertes `in_dir` wurde nicht überwacht | Dämon |
| `38647a4` | Kein Heartbeat während der Dateiprüfung, Docker hielt den Dämon für tot | Docker |

### Teil 5: Konfiguration, Logging, Texte

| Commit | Was war falsch | Wen trifft es |
|---|---|---|
| `5635378` | Bei einer kaputten Config fiel `[force_private]` weg, Videos wären öffentlich geworden | `[force_private]`-Nutzer |
| `a8c6d18` | Ein "%" in der Config beendete yt-upload. `%%` gilt jetzt wörtlich als zwei Zeichen | alle |
| `cb75de6` | Tippfehler bei Zahlen und Schaltern beendeten das Programm, jetzt gibt es eine Warnung | alle |
| `6658672` | Leere Umgebungsvariablen überschrieben die Config, "on" galt als aus | vor allem Docker |
| `ced5445` | Ein fremder Prozessname mit abgeschnittenem Umlaut verhinderte den Start | alle |
| `cf80b91` | Nicht lesbare Bytes im Dateinamen gelangten in den Titel | Latin-1-Dateinamen |

### Teil 6: Einrichtung und Pakete

| Commit | Was war falsch | Wen trifft es |
|---|---|---|
| `b9b7306` | Ein zweites `start` startete einen zweiten Dämon, `restart` startete einen gestoppten Dienst nicht | Systeme ohne systemd |
| `adafb51` | `systemctl stop` brach auch ffmpeg ab, das heile Video landete in corrupt | systemd |
| `118cb06` | `docker run IMAGE -v` brach ab | Docker |
| `7f73794` | Eine vorhandene Credentials-Datei behielt zu offene Rechte | get-token |

### Nachtrag (1.19.3)

| Was war falsch | Wen trifft es |
|---|---|
| Ein Heartbeat aus der Zukunft (Uhr zurückgestellt) galt als gesund, auch bei totem Dämon | vor allem Docker |
| Nach dem Zurückstellen der Uhr blieben Dateien in incoming liegen, bis die alte Zeit wieder erreicht war | Dämon, `-a` |

## Verdacht, nicht belegt und nicht geändert

- Nach einem Verbindungsabbruch wird der letzte Block ohne vorherige Statusabfrage erneut gesendet. Google empfiehlt die Abfrage, ein doppelter Upload ist denkbar.
- `allow_overwrite=true` überschreibt gleichnamige Dateien auch in corrupt und retry. Das ist womöglich so gewollt.
- Während eines langen Splittings und bei sehr langsamen Uploads (256-MB-Block über 300 s) fehlt der Heartbeat, Docker könnte den Container für tot halten.
- Aus der Config entfernte Schlüssel fallen erst nach einem Neustart auf den Standard zurück.
- `privacy_status` wird nicht geprüft, ein Tippfehler geht so an YouTube.
- Künstlernamen mit ":" in `[force_private]` und `[split_hours]` werden am Doppelpunkt abgeschnitten.
- Thumbnails über 2 MB oder im PNG-Format werden als JPEG gesendet.
- Eine leere Datei kann den Dämon bis zu 15 Minuten aufhalten.
- Lässt sich eine Datei dauerhaft nicht verschieben, warten die anderen.
- Legt root per Kommandozeile `upload.log` an, kann der Dienst nicht hineinschreiben. Zwei Prozesse, die dieselbe Logdatei rotieren, können sich stören.

## Ungeprüft

- Verhalten gegen das echte YouTube, die Tests bilden die API nach. Die Liste der erlaubten Kategorien stammt aus einer Quelle von 2017.
- Betrieb auf echtem systemd, Devuan und FreeBSD. Das init.d-Skript lief mit echtem `start-stop-daemon`, aber umgebogenen Pfaden. Bei `KillMode=mixed` prüft der Test nur die Einstellung.

## Werkzeuge

- ruff ohne Meldung.
- mypy: 3 Meldungen, alle harmlos (zwei fehlende Typangaben, ein optionaler Import).
- pylint: keine weiteren Fehler. Ein Hinweis auf fehlendes Encoding führte zu `ced5445`.
