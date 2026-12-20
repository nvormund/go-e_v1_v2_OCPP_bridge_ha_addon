# go-e v1_v2 OCPP Bridge

Diese App verbindet einen go-eCharger ueber die lokale HTTP API mit einem externen OCPP-1.6-Backend.

Sie veraendert Home Assistant nicht. Die App laeuft als eigener Container, liest keine Home-Assistant-Tokens und ruft keine Home-Assistant-API auf.

## OCPP-Archiv ab 0.1.6

Nach der Installation unter **Einstellungen → Apps → go-e v1_v2 OCPP Bridge → Weboberfläche öffnen** die Ereignisse ansehen. Zeiten sind UTC. Das Archiv startet automatisch und arbeitet unabhängig von Debug-Modus und `bridge_log_file`.

- Unter `/data/ocpp-history/archive.sqlite` liegen sieben rollierende Tage. Die App löscht abgelaufene Einträge beim Schreiben und während Leerlauf etwa einmal pro Minute. Beim Lesen blendet sie abgelaufene Daten sofort aus. Die Datenbank ist auf 150 MiB begrenzt. Kurz vor dem Limit weichen die ältesten Einträge zuerst. Separate optionale Debugdateien und Backups zählen nicht dazu.
- Die Ereignisansicht zeigt beobachtete Zustandswechsel, Start und Ende der Ladeleistung laut Status, Verbindungsfehler, Fernbefehle und geänderte OCPP-Bestätigungen. Ein erstes Messbild nach dem Start zählt als Ausgangszustand. Vorgänge zwischen zwei Abfragen können fehlen.
- Das vollständige strukturierte Protokoll enthält auch wiederholte Messbilder und OCPP-Aufrufe. `ref` verbindet eine Anfrage mit ihrer Antwort. `confirmed` steht für eine validierte Antwort. Bei Start oder Anmeldung zusätzlich `decision` beachten. Eine fehlende Antwort beweist keine Zustellung.
- Keine Rohpakete, URLs, Zugangsdaten, RFID-Tags oder freien Fehlertexte im Archiv. Messwerte und Zeitpunkte sind privat. Bei einem abrupten Abbruch können noch nicht geschriebene Einträge fehlen.

### Leseschnittstellen

Home-Assistant-Ingress, nur vom Supervisor erreichbar, ohne veröffentlichten Host-Port. `GET /api/events` und `GET /api/logs` liefern JSON mit `records` (neueste zuerst) und `dropped_since_start`. Optionale Parameter sind `start` (inklusive) und `end` (exklusive) als Unix-Sekunden, `limit` (1 bis 200, Standard 50) sowie `before` (letzte gelesene ID für ältere Einträge).

Alternativ über die Home-Assistant-Aktion `hassio.app_stdin` das Feld `app` auf den installierten App-Slug setzen und in `input` folgendes Objekt übergeben.

```json
{"archive":"events","ref":"a0123456789b","limit":10}
```

`archive` akzeptiert `events` oder `logs`. Für jede Abfrage eine neue zwölfstellige hexadezimale Kennung in Kleinbuchstaben wählen. Dieselben optionalen Parameter wie oben als ganze Zahlen verwenden, maximal 50 Zeilen, Standard 20. Im App-Protokoll nach `OCPP-HISTORY a0123456789b` suchen. Die letzte Zeile enthält Anzahl und verworfene Einträge seit dem Start. Angeforderte Kopien unterliegen der Aufbewahrung des Supervisor-Protokolls. Die Abfrage hat keinen Zugriff auf Dateien oder Ladebefehle.

## Fahrzeugstatus bei API v1 ab 0.1.5

Für den konfigurierten Ladeanschluss gelten bei fehlerfreier Wallbox folgende Statusmeldungen.

| go-e | Ohne OCPP-Transaktion | Mit OCPP-Transaktion |
| --- | --- | --- |
| `car=1` | Available | Available |
| `car=2` | Charging bei Freigabe, sonst Preparing | Charging bei Freigabe, sonst Preparing |
| `car=3` | Preparing | SuspendedEV bei Freigabe, sonst SuspendedEVSE |
| `car=4` | Finishing | SuspendedEV bei Freigabe, sonst SuspendedEVSE |

Fehler haben Vorrang (Faulted). Anschluss 0 meldet weiterhin den Stationsstatus Available.
Die Statusmeldung allein ändert weder die Ladefreigabe noch die Transaktion.
Sie wird auch bei deaktivierten periodischen MeterValues gesendet.

## MeterValues ab 0.1.4

**Beim Update startet die App ohne periodische MeterValues**, sofern kein anderer
Modus eingestellt ist. Die Bridge liest die Wallbox weiter aus. BootNotification,
Heartbeat, StatusNotification sowie meterStart und meterStop in Transaktionsnachrichten bleiben erhalten.
Die Freigaben zur Fernsteuerung ändern sich nicht.

| bridge_meter_values_mode | Verhalten |
| --- | --- |
| disabled | Keine MeterValues, auch während einer Transaktion. Startwert für die App. |
| transaction_only | Nur mit einer in der Bridge gespeicherten aktiven OCPP-Transaktions-ID. |
| always | Wie 0.1.3 in jedem Messzyklus, sofern Messwerte vorliegen. |

Eine lokal gestartete Ladung ohne OCPP-Transaktions-ID genügt für
`transaction_only` nicht. Nach einem Neustart zählt auch eine wiederhergestellte ID.
Die Bridge prüft diese ID nicht erneut beim Backend.

### Verbindung testen

1. Zunächst ohne laufenden Ladevorgang testen. `bridge_meter_values_mode: disabled`,
   `bridge_debug_mode: true` und `bridge_debug_close_reason: true` setzen, speichern und die App neu starten.
2. Im App-Protokoll nach `MeterValues mode=disabled` und `Skipping MeterValues mode=disabled` suchen.
   Mindestens zwei Heartbeat-Intervalle beobachten. Bleibt die Sitzung bestehen?
   Werden Statusmeldungen bestätigt? Bei einem Abbruch Zeitpunkt, Code und Schließgrund vergleichen.
   Der Schließgrund wird nur für bekannte Texte angezeigt.
3. Danach nur `bridge_meter_values_mode` auf `transaction_only` ändern und neu starten.
   Im Leerlauf darf kein MeterValues-Aufruf erscheinen. Bei der nächsten OCPP-Transaktion
   die ID aus StartTransaction mit den MeterValues und den CALLRESULT-Antworten abgleichen.
   Nach StopTransaction endet der periodische Versand wieder.

Für weitere Tests unterdrückt `bridge_meter_values_energy_only: true` Strom,
Spannung und Leistung in MeterValues. Fehlt der Energiezähler, entfällt die Nachricht.
`bridge_meter_values_integer_wh: true` rundet nur den übertragenen Wh-Wert.
Beide Optionen sind zunächst aus. Für einen aussagekräftigen Vergleich jeweils nur eine ändern.

## Erste Einrichtung

1. Trage unter **go-e Wallbox** die lokale IP-Adresse der Wallbox ein.
2. Lasse **go-e API-Version** zuerst auf `auto`.
3. Trage unter **OCPP-Backend** die WebSocket-URL und Charge-Point-ID aus deinem Backend ein.
4. Starte mit diesen sicheren Einstellungen:

```yaml
dry_run: true
read_only: true
allow_remote_start: false
allow_remote_stop: true
```

5. Starte die App und pruefe im Backend, ob die Wallbox online ist und Statusmeldungen ankommen.
6. Wenn Status und Messwerte passen, setze `read_only` auf `false`.
7. Fuer echte Steuerung setze `dry_run` auf `false`.
8. Fuer Start per Backend setze zusaetzlich `allow_remote_start` auf `true`.

## Was die Sicherheitsfelder bedeuten

`dry_run`

Wenn aktiv, sendet die App keine Start- oder Stop-Kommandos an die Wallbox.

`read_only`

Wenn aktiv, werden RemoteStart und RemoteStop blockiert. Statusmeldungen bleiben aktiv. Der Versand der Messwerte hängt vom MeterValues-Modus ab.

`allow_remote_start`

Erlaubt RemoteStartTransaction vom Backend. Das wirkt nur, wenn `dry_run` und `read_only` ausgeschaltet sind.

`allow_remote_stop`

Erlaubt RemoteStopTransaction vom Backend. Das wirkt nur, wenn `dry_run` und `read_only` ausgeschaltet sind.

## Messwerte

Bei go-e API v1 werden die Einheiten der Wallbox umgerechnet:

- `eto`: Gesamtzaehler in `0.1 kWh`
- `dws`: Session-Energie in Dezawattsekunden
- `nrg[11]`: Gesamtleistung in `0.01 kW`
- `nrg[4..6]`: Strom je Phase in `0.1 A`

OCPP bekommt `Energy.Active.Import.Register` in Wh, `Power.Active.Import` in W, `Current.Import` in A und `Voltage` in V.

Bei API v1 entspricht `car=1` ohne Fehler dem Status `Available`.
Die Bridge meldet den höchsten gültigen Phasenstrom aus `nrg[4..6]`, auch
bei 0 A. Fehlen alle drei Messwerte, entfällt `Current.Import` für diesen
Zyklus. Das Stromlimit `amp` bleibt im Diagnoseprotokoll sichtbar.

## Fehlerbehebung

Wenn die App im Backend offline wirkt:

- Pruefe, ob die `backend_url` exakt stimmt.
- Pruefe, ob die `charge_point_id` im Backend angelegt ist.
- Pruefe das App-Log in Home Assistant.
- Aktiviere den erweiterten Diagnosemodus wie unten beschrieben.

Wenn die Wallbox nicht gesteuert wird:

- `dry_run` muss `false` sein.
- `read_only` muss `false` sein.
- Fuer Start muss `allow_remote_start` `true` sein.
- Fuer Stop muss `allow_remote_stop` `true` sein.


## Erweiterte Diagnose bei fehlenden oder falschen Status- und Messwerten

In Home Assistant unter Einstellungen > Apps > go-e v1_v2 OCPP Bridge >
Konfiguration diese beiden Einstellungen veraendern (alle anderen Optionen
beibehalten):

```yaml
bridge_log_level: DEBUG
bridge_debug_mode: true
```

Speichern, die App neu starten und das App-Protokoll ab Start bis zu mindestens
zwei vollstaendigen Messwertzyklen ansehen. Den Fehler moeglichst reproduzieren.
Der Diagnosemodus erzwingt DEBUG fuer die Bridge, fuehrt keine zusaetzlichen
Steuerbefehle aus und aendert die Werte nicht. Die Sicherheitsoptionen
`bridge_dry_run`, `bridge_read_only` und die Remote-Freigaben werden nicht
veraendert. Fuer eine reine Telemetriediagnose koennen Testmodus und Nur-Lesen
aktiv bleiben.

Suche im Log nach diesen Meldungen:

| Meldung | Was ist sichtbar? |
| --- | --- |
| `go-e HTTP RX GET /status` bzw. `/api/status` | HTTP-Status und Antwortdauer |
| `go-e HTTP JSON` | Relevante Originalwerte (car, alw, err, eto, dws, nrg, wh, pwr, amp, acu), fehlende Felder |
| `go-e v1 mapped` / `go-e v2 mapped` | Status, berechnete Leistung, Zaehlerstand, Strom, Spannung sowie Quellen der Umrechnung |
| `Status mapping` | Status alt/neu, Connector und vorhandenes ErrorCode-Mapping |
| `MeterValues inputs` / `Register source` | Effektiver Wh-Wert und Transaktionskontext zur Berechnung |
| `MeterValues configured` | Anzahl der Samples und wegen fehlender Werte ausgelassene Measurands |
| `OCPP TX CALL` / `OCPP RX CALLRESULT` | Gesendete/empfangene Nachrichten mit Call-ID, Action, ausgewaehlten Payload-Feldern und Antwortzeit |
| `OCPP RX CALLERROR` | Fehlercode und zugehoerige Action/Call-ID; kein erfolgreiches Acknowledgement |
| `Telemetry cycle ... failed at ...` | Genaue Fehlerphase (HTTP/Parsing, StatusNotification oder MeterValues), Exception-Typ, ggf. HTTP-Status/Fehlercode und Zeit |
| `Bridge state loaded/saved` | Aktive Transaktions-ID und gespeicherter Zaehlerstand |

Ein CALLRESULT zeigt, dass das Backend eine OCPP-Antwort zur Nachricht gesendet
hat. Erst `response validated` zeigt auch erfolgreiche lokale
OCPP-Schemavalidierung. Das bestaetigt noch nicht, dass die Backend-Oberflaeche
den Messwert richtig verarbeitet oder anzeigt.

Die go-e Abfragefrequenz wird weiterhin durch `bridge_meter_interval_seconds`
gesteuert; `goe_poll_interval_seconds` ist reserviert und wird nicht verwendet.
Bei API-Autodetektion zeigt das Log den Versuch mit v2 und einen eventuellen
Rueckfall auf v1. Fuer einen bekannten alten Charger kann `goe_api_version: v1`
zum Vergleich gesetzt werden.

Optional: Unter `bridge_log_file` einen Pfad wie `/data/bridge-debug.log`
eintragen. Die App schreibt dann gleichzeitig ins Home-Assistant-Protokoll und
in eine rotierende Datei (5 MiB je Datei, bis zu drei alte Dateien). Der
`/data`-Ordner ist der persistente Datenordner der App, nicht der
Home-Assistant-Konfigurationsordner. Die App bietet keinen Download-Endpunkt
fuer diese Datei; fuer das Teilen reicht das Home-Assistant-App-Protokoll.

**Datenschutz:** Die Debug-Ansicht ist kein kompletter Mitschnitt. Rohe
Authorization-Header, URL-Pfade/Querys, RFID-Tags, unbekannte Payload-Felder,
freie CALLERROR-Texte und unselektierte go-e API-Felder werden nicht ausgegeben.
Normale UUID-Call-IDs werden sichtbar gelassen, andere Call-IDs gehasht.
Hostnamen/IP-Adressen, Zeitstempel, Messwerte und Transaktions-IDs bleiben
sichtbar. Vor dem Teilen das Log dennoch auf persoenliche Angaben pruefen.
Nicht `options.json`, `bridge_config.yaml` oder `state.json` teilen: diese
koennen sensible Daten enthalten.

Nach der Fehlersuche `bridge_debug_mode: false`, `bridge_log_level: INFO`
setzen und die App erneut starten. Die vorhandenen Logdateien werden dadurch
nicht geloescht.
