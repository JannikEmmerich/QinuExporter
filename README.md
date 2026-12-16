# QinuExporter

Prometheus-Exporter für die Temperaturen von Qinu-Kryostaten. Läuft unter
Windows und Linux mit Python ≥ 3.8 und braucht nur `requests` und
`prometheus_client`.

Bei jedem Scrape fragt der Exporter den Endpunkt `/thermometers` des
Webservers des Gas Handling Systems (GHS) ab und liefert den jeweils neuesten
Messwert jedes Thermometers. Es werden keine alten Werte zwischengespeichert:
Ist der Kryostat nicht erreichbar, meldet `qinu_up` den Wert 0 und es gibt
keine Temperaturen.

## Metriken

| Metrik | Labels | Bedeutung |
| --- | --- | --- |
| `qinu_temperature_kelvin` | `cryostat`, `sensor` | neueste Temperatur des Sensors in Kelvin (`100K`, `20K`, `4K`, `Still`, `MC`, `MC_2`, …) |
| `qinu_up` | `cryostat` | 1, wenn der Kryostat abgefragt werden konnte, sonst 0 |
| `qinu_query_duration_seconds` | `cryostat` | Dauer der Abfrage |

Beispiel:

```
qinu_temperature_kelvin{cryostat="fridge1",sensor="MC"} 0.0123
qinu_temperature_kelvin{cryostat="fridge1",sensor="Still"} 0.812
qinu_up{cryostat="fridge1"} 1.0
```

Sensoren ohne gültigen Zahlenwert (z. B. `null` oder `NaN`) werden weggelassen.

## Installation

### Windows (PowerShell)

```powershell
py -m venv C:\qinu-exporter\venv
C:\qinu-exporter\venv\Scripts\pip install C:\Pfad\zu\QinuExporter
C:\qinu-exporter\venv\Scripts\qinu-exporter --target 192.168.1.10 --once
```

### Linux

```bash
python3 -m venv /opt/qinu-exporter/venv
/opt/qinu-exporter/venv/bin/pip install /pfad/zu/QinuExporter
/opt/qinu-exporter/venv/bin/qinu-exporter --target 192.168.1.10 --once
```

Ohne Installation geht es auch direkt aus dem Repo:

```bash
pip install -r requirements.txt
python qinu_exporter.py --target 192.168.1.10
```

`--once` fragt einmal ab, gibt die Temperaturen aus und beendet sich; damit lässt
sich die Verbindung zum Kryostaten testen.

## Benutzung

```bash
qinu-exporter --target 192.168.1.10
```

Die Metriken stehen dann unter `http://<rechner>:9877/metrics` bereit.

Mehrere Kryostaten mit eigenem Namen (Label `cryostat`):

```bash
qinu-exporter --target fridge1=192.168.1.10 --target fridge2=192.168.1.11
```

Ohne Namen wird die Adresse als Name verwendet.

| Option | Umgebungsvariable | Standard | Bedeutung |
| --- | --- | --- | --- |
| `-t`, `--target [NAME=]HOST` | `QINU_TARGETS` (kommagetrennt) | – | Adresse des GHS-Webservers, mehrfach angebbar |
| `--listen-address` | `QINU_EXPORTER_LISTEN_ADDRESS` | `0.0.0.0` | Adresse, auf der der Exporter lauscht |
| `-p`, `--port` | `QINU_EXPORTER_PORT` | `9877` | Port des Exporters |
| `--timeout` | `QINU_TIMEOUT` | `5` | Timeout in Sekunden für die Abfrage des Kryostaten |
| `--log-level` | `QINU_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` oder `ERROR` |
| `--once` | – | – | einmal abfragen, ausgeben, beenden |

Der Timeout sollte kleiner sein als das `scrape_timeout` von Prometheus
(Standard 10 s).

## Prometheus-Konfiguration

```yaml
scrape_configs:
  - job_name: qinu
    scrape_interval: 15s
    static_configs:
      - targets: ["labor-pc:9877"]
```

Beispiel für Alarmregeln:

```yaml
groups:
  - name: qinu
    rules:
      - alert: QinuUnreachable
        expr: qinu_up == 0
        for: 5m
      - alert: QinuMixingChamberWarm
        expr: qinu_temperature_kelvin{sensor="MC"} > 0.05
        for: 10m
```

In Grafana lassen sich die Werte mit der Einheit „Kelvin“ oder, für die
Mischkammer, mit `* 1000` in mK anzeigen. Wegen des großen Bereichs (300 K bis
10 mK) ist eine logarithmische y-Achse sinnvoll.

## Als Dienst einrichten

### Linux (systemd)

Die Vorlage [`contrib/qinu-exporter.service`](contrib/qinu-exporter.service)
nach `/etc/systemd/system/` kopieren, `ExecStart` anpassen und starten:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now qinu-exporter
```

### Windows (Aufgabenplanung)

In einer PowerShell mit Administratorrechten:

```powershell
$action   = New-ScheduledTaskAction -Execute "C:\qinu-exporter\venv\Scripts\qinu-exporter.exe" -Argument "--target fridge1=192.168.1.10"
$trigger  = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "qinu-exporter" -Action $action -Trigger $trigger -Settings $settings -User "NT AUTHORITY\SYSTEM"
Start-ScheduledTask -TaskName "qinu-exporter"
```

`-ExecutionTimeLimit (New-TimeSpan)` hebt das Standardlimit von 72 Stunden auf,
nach dem Windows die Aufgabe sonst beenden würde.

Damit Prometheus den Exporter von außen erreicht, braucht es eine
Firewall-Regel:

```powershell
New-NetFirewallRule -DisplayName "qinu-exporter" -Direction Inbound -Protocol TCP -LocalPort 9877 -Action Allow
```

## Entwicklung

```bash
pip install -e ".[test]"
pytest
```

Die Tests simulieren den GHS-Webserver lokal und laufen in der CI unter Linux und
Windows.
