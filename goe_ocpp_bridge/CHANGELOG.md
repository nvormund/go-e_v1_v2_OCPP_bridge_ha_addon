# Changelog

## 0.1.6

- Automatisches, dauerhaftes OCPP-Archiv mit Ereignisansicht, sieben Tagen Aufbewahrung und 150 MiB Datenbanklimit. Bei hoher Last werden ältere Einträge früher gelöscht.
- Schreibgeschützter Abruf über Home-Assistant-Ingress und gefilterte Abfragen über die App-Standardeingabe.
- Verknüpfte OCPP-Anfragen und Bestätigungen, Messbilder und Fehler ohne Rohpakete oder Zugangsdaten. Die Ladesteuerung bleibt unverändert.

## 0.1.5

- Die go-e API v1 meldet ein wartendes Fahrzeug jetzt am Ladeanschluss als `Preparing`, auch ohne Ladefreigabe. Nach dem Abstecken folgt `Available`.
- Bei `car=4` ohne aktive Transaktion meldet die Bridge `Finishing`. Während einer aktiven Transaktion unterscheidet sie bei beiden Zuständen zwischen `SuspendedEV` und `SuspendedEVSE`.
- Neue Tests prüfen den Steckvorgang über OCPP 1.6 sowie Pausen und Fehlerzustände.

## 0.1.4

- **Beim App-Update beachten** – Periodische MeterValues sind zunächst deaktiviert, auch bei bestehenden Installationen ohne neue Option. Für das Verhalten aus 0.1.3 `always` auswählen.
- `transaction_only` sendet nur mit gespeicherter OCPP-Transaktions-ID. Status, Heartbeat und Start-/Stoppzähler bleiben unabhängig davon aktiv.
- Optional nur das Energieregister und gerundete Wh senden.
- Der Diagnosemodus zeigt bekannte WebSocket-Schließgründe an und blendet unbekannten Freitext aus.

## 0.1.3

- Neuer optionaler Diagnosemodus fuer HTTP/API-Erkennung, Status- und Messwertumrechnung, OCPP-Nachrichten (TX/RX, Call-ID, Laufzeit, CALLERROR), State-Datei und Reconnects.
- Protokollierung ohne rohe Auth-Header, RFID-Tags oder komplette API-Antworten; Logdatei mit Rotation (5 MiB, drei Sicherungen).
- Fehlerphase und Exception-Typ statt potenziell sensibler Exception-Texte; Diagnose-Stack ohne Quellzeilen.
- Sauberes Beenden der Empfangs- und periodischen Tasks bei einem Verbindungsabbruch.
- API v1 meldet bei car=1 ohne Fehler Available. Ein Fehler hat weiter Vorrang.
- API v1 uebertraegt gemessene 0 A korrekt. Fehlen alle Phasenmessungen, entfaellt Current.Import. Das PWM-Limit amp wird nicht als Messwert verwendet.

## 0.1.2

- Vereinfachtes Optionsschema ohne Range-Validatoren, damit Home Assistant die Konfiguration zuverlaessig speichert.

## 0.1.1

- Flache Konfigurationsfelder fuer die Home-Assistant-Oberflaeche.
- Korrekte Repository-URL.

## 0.1.0

- Erste Home-Assistant-App-Version.
- Lokaler Build ohne vorveroeffentlichtes Container-Image.
- Optionen fuer alle Bridge-Konfigurationsfelder.
- Deutsche und englische Beschreibungen fuer die Home-Assistant-Oberflaeche.
