<img src="assets/banner.png" width="100%" alt="agent-launcher banner">
<!-- alternate banner: assets/banner-b.png (swap on occasion) -->

# agent-launcher

[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Lizenz: MIT](https://img.shields.io/badge/Lizenz-MIT-yellow.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/Tests-lokale%20Suite%20mit%20Stop%20XFAIL-yellow.svg)]()
[![Provider](https://img.shields.io/badge/Provider-Claude%20%7C%20Codex%20%7C%20agy%20%7C%20Kimi-purple.svg)]()
[![Architektur](https://img.shields.io/badge/Architektur-Provider--Neutral-informational.svg)]()

Startet, verfolgt und steuert kooperativ benannte CLI-Agentenprozesse für
Claude Code, Codex, agy und Kimi — wiederverwendbare, von BACH unabhängige
Bausteine, extrahiert aus BACHs Agent Launcher und über COMAs Sitzungsvertrag
verallgemeinert.

[English version: README.md](README.md) · [Notice](NOTICE) · [Beitragen](CONTRIBUTING.md) · [Sicherheit](SECURITY.md) · [Drittanbieter-Lizenzen](THIRD_PARTY_LICENSES.md) · [Agent-Skill](SKILL.md) · [LLM-Kontext](llms.txt)

## Herkunft und Zuschnitt

Dieses Modul ist aus BACHs Agent Launcher extrahiert
(`system/hub/agent_launcher.py`, 2637 Zeilen), der BACHs persistente
"Boss-Agent"-/"Experten"-Prozesse verwaltet: `bach agent start/stop/status`
plus ein kooperatives Operator-Kontrollprotokoll (steer/pause/resume/checkpoint).

**Im Zuschnitt (portiert, verallgemeinert):**

| Modul | Was es tut | Portiert aus |
|---|---|---|
| `registry.py` | Verfolgt benannte Prozesse in PID-JSON-Dateien mit psutil-Anker für die Erzeugungszeit; `probe_running`, `is_running` und `list_all` lesen ohne Bereinigung und erhalten unklare Belege | `_is_agent_running`/`_load_pid_data`/Status-Listing-Schleife |
| `launcher.py` | Startet einen benannten Providerprozess unter einem nativen Claim pro Name und schreibt den PID-Beleg; Windows-Stop verlangt einen passenden gehaltenen Job-Beleg, POSIX-Stop verlangt einen passenden Session-/Prozessgruppen-Beleg | `_start_agent`/`_stop_agent` |
| `windows_jobs.py` | Erstellt einen frischen benannten Windows-Job, prüft die Host-Mitgliedschaft und bestätigt nach Terminierung null aktive Mitglieder | Neuer OC-B-Fence |
| `providers.py` | Nutzt COMAs interaktive Sitzungs-argv und bietet einen sichtbaren, vertraglich getesteten eingebauten Rückfall; ordnet Provider, CLI-Erkennung und Instruktionsdatei zu | Providerneutrale E01-Erweiterung |
| `control.py` | Dateibasierter kooperativer Kontrollkanal: Steuerungs-Hinweise, Pause-Anfragen, Checkpoint-Bestätigungen — ein autonomer Langläufer lässt sich nicht wie ein API-Call sicher unterbrechen, kann aber gebeten werden, an eigenen sicheren Checkpoints ein paar Dateien zu prüfen | `_read_operator_notes`/`_write_pause_request`/`_write_checkpoint`/die steer/pause/resume/checkpoint/clear-steer-Handler |
| `doctor.py` | Preflight: ist die gewählte Provider-CLI erreichbar, ist das Registry-Verzeichnis beschreibbar | `_doctor_agent`/`_check_claude_cli`/`_check_runtime_dir` |

OC-B-Sicherheitsgrenze: Start und Stop sind pro Name auf demselben lokalen
Registry-Dateisystem exklusiv. Stop erhält alte oder abweichende Belege,
statt eine nackte PID zu signalisieren. Ein providerloser Host wartet jetzt
auf eine vom Parent gehaltene anonyme Pipe, nicht auf einen Dateimarker.
`spawn_named_process()` schreibt
`spawn_record_<nonce>.json` pro Startversuch mit PID und Erzeugungszeit und ruft vor der Freigabe den
optionalen Callback `on_spawn(pid, title, birth)` auf. Unter Windows erstellt
`AgentLauncher` zusätzlich einen frischen Job und ordnet den angehaltenen
Runner vor GO zu. Der Kernel-Fence-Beleg geht direkt an
`on_spawn_fenced(pid, title, birth, fence)` und damit in die benannte Registry,
nicht über eine veränderbare Datei im Arbeitsordner. Der Runner erbt und hält
den Job-Handle nach Ende des Parents; Provider-Kinder erben die
Job-Mitgliedschaft, nicht diesen vererbbaren Handle. Ein bereits vorhandener
Job-Name wird verweigert. `AgentLauncher` schreibt und prüft den benannten
Registry-Beleg vor der Freigabe. Generische Aufrufer mit eigener Registry sollten einen eigenen
dauerhaften Registry-Callback übergeben; der eingebaute Spawn-Beleg registriert
ihre externe Registry nicht. Der Erzeugungszeit-Anker bleibt auch dann Pflicht,
wenn ein generischer Callback Erfolg meldet: fehlende, null, nicht endliche
oder boolesche Werte können den Befehlsrahmen nicht freigeben. Bei ungeprüfter
Erzeugungszeit oder fehlerhaftem Callback wird kein Rahmen gesendet.
Die Erzeugungszeit wird zwischen zwei
Statusprüfungen des ursprünglichen `Popen`-Kindes erfasst; nach dessen Ende
kann ein neuer Prozess mit derselben PID nicht dessen Birth-Beleg werden.
Der Runner quittiert jetzt einen geprüften Parent-Rahmen über eine zweite
geerbte anonyme Pipe und wartet danach auf ein finales GO-Byte des Parents,
bevor irgendein Befehl ausgeführt wird. Der Parent verlangt diesen ACK und
einen lebenden ursprünglichen Host vor GO; fehlender ACK oder GO bleibt
providerlos. Der ACK beweist den Empfang des Rahmens, nicht den tatsächlichen
Provider-Start, dessen Abschluss oder einen sicheren Stop.
Nach GO trägt dieselbe geerbte Runner-Pipe einen getrennten Beleg für das letzte
Kommando. Windows sendet S erst nach `Popen` des letzten Kindprozesses; POSIX
setzt Close-on-Exec auf den Writer, sodass EOF zusammen mit dem weiter lebenden
ursprünglichen Host einen erfolgreichen letzten `exec` belegt. E meldet einen
Exec-Fehler. Fehlt der Beleg, wird `start()` nicht als Erfolg gemeldet und der
providerlose Abbruchpfad nicht betreten: Das Kommando könnte bereits laufen,
sein Registry-Beleg bleibt „pending“. Das beweist den nativen OS-Kommando-Start,
nicht die Bereitschaft des Providers. Unter Windows startet ein `.cmd`-/`.bat`-
Adapter zunächst `cmd.exe`; das eigentliche Ziel dahinter braucht vor dem
Produktiv-Opt-in einen eigenen Host-Beleg.
`cmd.exe` schneidet ein Argument am ersten Zeilenumbruch ab, daher läuft ein mehrzeiliges
Argument nie über den Batch-Adapter: Ein erkannter npm-Shim
(`"%_prog%" "%dp0%\<entry>.js" %*`, z. B. `codex.cmd`) wird direkt als
`node <entry>.js args` gestartet, jedes andere `.cmd`-/`.bat`-Ziel wird vor dem Start mit
`MultilineBatchArgumentError` abgelehnt. Einzeilige Kommandos und native Programme sind
nicht betroffen.
Der Shim-Einstieg muss im Ordner des Shims liegen und node muss eine echte `.exe` sein, sonst wird ebenfalls abgelehnt.
Die Wartefrist für den letzten Beleg ist begrenzt: fünf Sekunden für ein
einzelnes Kommando, 900 Sekunden für eine unterstützte Kommando-Kette wie
Kimi-Boot und anschließendes Continue. Bibliothek und CLI erlauben einen
begrenzten `command_start_timeout` zwischen 0,1 und 3600 Sekunden beziehungsweise
`--command-start-timeout` für den gemessenen Boot-Pfad. Fristablauf bedeutet
unklaren Start, nicht einen belegten Stop von Runner oder letztem Kommando;
denselben benannten Start nicht blind wiederholen.
Ein sofortiger Abbruch nutzt nur unter Windows den gehaltenen `Popen`-Handle.
Auf POSIX endet das providerlose Gate selbst nach begrenzter Wartezeit statt
eines PID-basierten Signals. Dieser Abbruch stoppt keinen freigegebenen Provider.
Unklare Belege bleiben erhalten.
Statusabfragen und Listen löschen bei unklarer
Identität keine PID-Belege.
Ein benannter Beleg bleibt bis zur bestätigten Start-Rückgabe „pending“.
Nach fehlgeschlagener providerloser Freigabe darf ein späterer Named-Start
nur den eigenen Pending-Beleg mit gültigem Erzeugungszeit-Anker bereinigen,
wenn der registrierte Host eindeutig beendet ist oder dieselbe PID jetzt eine
andere Erzeugungszeit trägt. Die Prüfung läuft unter dem Namens-Claim und
sendet kein Prozesssignal. Aktive, beschädigte, ohne Birth-Anker oder mit
unlesbarer Identität versehene Belege bleiben zur manuellen Nachzertifizierung.
Runner-Kopie und Befehlsmanifest im Arbeitsordner
sind nur Belege: Der ausgeführte Python-Code kommt per `-c` vom Parent, und
der geprüfte Befehlsrahmen läuft nur über einen geerbten Windows-Pipe-Handle
oder POSIX-`pass_fds`. Das alte `gate_path`-Feld bleibt für die Forensik,
wird aber nicht mehr zur Freigabe gelesen. Ein Writer mit Zugriff nur auf
diesen Arbeitsordner kann weder durch die Markerdatei noch durch Ersetzen
von Runner/Manifest den Provider freigeben. Veränderbare Instruktionen,
Registry-Dateien, Providerprogramme sowie Eingriffe in Parent oder OS-Handle
sind dadurch nicht geschützt. Ein Provider-Bereitschaftsbeleg für Windows-
Batch-Ziele und produktive Hosts fehlt weiter.
Runner, Befehlsmanifest und Spawn-Beleg haben pro Versuch eindeutige Dateinamen;
ein neuer Start überschreibt keine Evidenz eines früheren Versuchs.
Unter Windows öffnet `stop()` nur den zum Beleg passenden Job wieder,
prüft den lebenden, geburtsgebundenen Host als Mitglied, terminiert den Job
und verlangt null aktive Mitglieder, bevor der PID-Beleg gelöscht oder Erfolg
gemeldet wird. Alte, fehlende, ungültige oder unzugängliche Job-Belege bleiben
zur Nachzertifizierung erhalten. Harmlose native Windows-Tests prüfen den
geerbten Job-Handle sowie einen echten Runner-/Provider-/Kindprozessbaum.
Der Job setzt und prüft KILL_ON_JOB_CLOSE ohne Breakaway-Freigabe. Unter Windows
endete ein ausdrücklicher CreateProcess-Breakaway-Versuch mit Win32-Fehler 5;
beim Verlust des letzten Holders wurde ein gewöhnliches Job-Kind beendet.
Ein späterer `stop()` behielt den veralteten PID-Beleg, statt Erfolg zu melden.
Das ist noch keine Provider- oder Zielhost-Abnahme: Win32_Process.Create erbt
diese Job-Zugehörigkeit nicht. Verschachtelte Jobs, veränderbare Registry-Dateien,
Zielhost-Lebenszyklus und Host-Parität bleiben Release-Gates. Diesen Zweig
nicht produktiv aktivieren.
Auf POSIX speichert `AgentLauncher` vor der Providerfreigabe die frische
Session-/Prozessgruppen-Identität. `stop()` prüft, dass der geburtsgebundene
Host weiterhin dieser Session-Leader ist, signalisiert die gesamte Gruppe mit
SIGTERM und bei Bedarf SIGKILL und verlangt vor dem Löschen des PID-Belegs
eine begrenzte Bestätigung der leeren Gruppe. Fehlende, alte oder veränderte
Gruppen-Belege führen zu einem fail-closed Stop und erhalten den Beleg. Das
schließt späte Nachkommen, die in der Launcher-Session bleiben; ein Provider,
der `setsid()` aufruft oder aus der Session daemonisiert, bleibt ein separates
Provider-Escape-Gate und wird nicht als beendet behauptet.

### Optionale Windows-Belege für Provider-Versuche

`AgentLauncher.start(..., track_provider=True)` aktiviert einen gesonderten,
nur für Windows unterstützten Provider-Startvertrag. Standardmäßig bleibt das
bisherige Startverhalten erhalten. Im Nachweis-Modus liefert der Aufruf eine
Versuchs-ID und einen Providerbeleg mit PID und Erzeugungszeit, exakt
aufgelöstem Arbeitsordner und Programm sowie der stabilen Runner-Identität und
dem Job-Namen. Der Parent prüft das lebende Kind und die Job-Zugehörigkeit von
Runner und Kind. `wait_for_completion(name, attempt_id, timeout=...)` gibt den
passenden terminalen Exit-Beleg zurück, liefert bei einem Aufrufer-Timeout nur
`None` oder wirft `ProviderCompletionUnavailable`, wenn vertrauenswürdige
Abschluss-Evidenz fehlt. Endet der Runner, während ein gültiger Abschlussbeleg
noch gespeichert wird, wartet der Aufruf bis zum Abschluss dieses Schreibens
oder bis zum gesetzten Aufrufer-Timeout. Ein erneuter Aufruf derselben
abgeschlossenen Versuchs-ID liest das Ergebnis; bei möglicher Freigabe ohne
Startbeleg bleibt der Versuch offen und wird nicht erneut gestartet. Nach
einem Stop mit bestätigter leerer Windows-Job-Gruppe verhindert ein dauerhafter
Tombstone auch aus einer neuen Launcher-Instanz einen Neustart mit derselben
Versuchs-ID. Ein neuer Versuch darf denselben Namen verwenden. PID und
Erzeugungszeit des Completion-Produzenten werden vor der Freigabe gespeichert.
Eine andere Launcher-Instanz erkennt einen beendeten oder ersetzten Producer,
schreibt unter dem Namens-Claim den terminalen Zustand `unavailable` und wirft
einen Fehler, statt unbegrenzt zu warten oder einen Aufrufer-Timeout als noch
laufende Speicherung auszugeben.

Der Modus verweigert POSIX vor jedem Start und lehnt undurchsichtige
`.cmd`-/`.bat`-Ziele ab. Belege bestätigen Prozessidentität und Exitcode,
nicht Providerbereitschaft, fachlichen Aufgabenabschluss oder eine Erlaubnis,
externen Zustand zu ändern. Aufrufer ohne `track_provider` behalten das bisherige
Verhalten.

Die Claude-Erkennung nutzt weiter
[`claude-bridge`](https://github.com/open201miles/claude-bridge)s
`find_claude_cli()`. Codex, agy und Kimi verwenden ihren jeweiligen
Programmnamen. [COMA 0.3](https://github.com/open201miles/coma) ist die bevorzugte argv-Autorität. Fehlt COMA oder
seine benötigte API, meldet der Launcher den vertraglich getesteten Rückfall
ausdrücklich mit `[FALLBACK]`. Kimi bleibt ohne `--allow-unverified` gesperrt,
weil bisher nur sein Hilfevertrag geprüft wurde.

### Bewusst außen vor gelassen (bleibt in BACH, nicht portiert)

- **Agenten-Erkennung nach BACHs Ordnerkonvention** (`_scan_agents`) —
  Scan von `agents/` und `agents/_experts/` nach `SKILL.md`-Dateien.
  Aufrufer dieses Moduls liefern den Instruktionstext direkt; sie
  entscheiden selbst, wie sie ihn finden/ablegen.
- **Persona-/Display-Name-Auflösung gegen BACHs Datenbank**
  (`_get_persona_info`, `_resolve_to_technical_name`, `_rename_agent`) —
  liest BACHs `bach_agents`/`bach_experts`-SQLite-Tabellen. Ein generischer
  `display_name`-Parameter ersetzt das.
- **BaseHandler-/i18n-Integration** — BACHs eigene CLI-Framework-Anbindung
  (`bach agent ...`-Subcommand-Verdrahtung, übersetzte Strings via `t()`).
- **Der BACH-gefärbte `CLAUDE.md`-Inhalt** ("Du bist der BACH Agent...",
  "BACH System-Pfad: ...") — Aufrufer liefern ihren eigenen
  Instruktionstext; dieses Modul ergänzt nur den Operator-Kontroll-Block.

### Ebenfalls geprüft und als NICHT überlappend bestätigt (2026-08-18)

Vor dem Bau dieses Moduls wurden zwei ähnlich benannte Dinge im
Modul-Katalog geprüft und ausgeschlossen:

- Read-only-Web-UI-Router für die Modulübersicht (eigener Docstring: *"kein Modul wird gestartet"*). Keinerlei Prozessverwaltung.
- Parallele Schwarm-Runner (z. B. `ClaudeRunner`) — startet viele kurzlebige, parallele `claude`-Aufrufe für Swarm-/Konsens-Experimente. Andere Form (parallele Einmal-Aufrufe, kein persistenter benannter Prozess, den man einmal startet und später wieder aufsucht).

## Architektur & Kooperativer Lebenszyklus

### Komponenten-Architektur

```mermaid
flowchart TD
    Operator["Operator / Aufrufende Anwendung"] -->|"CLI / Python API"| Launcher["AgentLauncher"]
    Launcher -->|"verfolgt PIDs"| Registry["AgentProcessRegistry\n(JSON PID-Einträge)"]
    Launcher -->|"löst argv auf"| Providers["ProviderPlan\n(COMA-Vertrag / Rückfall)"]
    Launcher -->|"verwaltet Out-of-Band-Status"| Control["OperatorControl\n(Dateibasierte kooperative Steuerung)"]
    Launcher -->|"startet & überwacht"| Host["Process Host\n(Konsole / Headless)"]

    subgraph SupportedProviders["Unterstützte Provider-CLIs"]
        P1["Claude Code (CLAUDE.md)"]
        P2["Codex (AGENTS.md)"]
        P3["Gemini / agy (GEMINI.md)"]
        P4["Kimi (AGENTS.md)"]
    end

    Host --> SupportedProviders
    Control -.->|"steer / pause / checkpoint"| SupportedProviders
```

### Sequenz der kooperativen Steuerung

```mermaid
sequenceDiagram
    actor Op as Operator
    participant L as AgentLauncher
    participant R as Registry
    participant C as Kontrolldateien
    participant A as Agentenprozess
    participant J as Windows-Job

    Op->>L: start(name, provider, request)
    L->>C: Instruktionen + Kontrollkanal schreiben
    L->>A: Providerlosen Host starten (strukturierte argv)
    L->>R: PID und Prozessgeburt vor Freigabe registrieren
    L->>A: Geprüften Befehlsrahmen über geerbte Pipe senden
    A-->>L: Rahmen-ACK, dann letzter Kommando-Start-Beleg nach GO
    L-->>Op: StartResult(PID, status)

    loop Autonome Ausführung
        A->>A: Aufgaben & Werkzeugaufrufe abarbeiten
        opt Kooperative Steuerung oder Pause
            Op->>C: add_note() oder request_pause()
            A->>C: sicheren Checkpoint prüfen (notes / pause)
            A->>C: Checkpoint bestätigen
        end
    end

    Op->>L: stop(name)
    alt Windows: passender Job-Beleg und lebender Host
        L->>J: öffnen, Host prüfen, terminieren, leere Membership prüfen
        J-->>L: null aktive Mitglieder
        L->>R: PID austragen
        L-->>Op: Stop mit leerem Job-Beleg
    else POSIX: passender Session-/Prozessgruppen-Beleg
        L->>A: Launcher-Prozessgruppe signalisieren
        A-->>L: leere Gruppe bestätigen
        L->>R: PID austragen
        L-->>Op: Stop mit leerem Gruppen-Beleg
    end
```

## Installation

```bash
pip install -e ".[dev]"
```

## Nutzung

```python
from pathlib import Path
from agent_launcher import AgentLauncher

launcher = AgentLauncher(
    registry_dir=Path.home() / ".agent-launcher" / "registry",
    work_root=Path.home() / ".agent-launcher" / "work",
)

result = launcher.start(
    "researcher",
    prompt_file=Path("AGENTS.md"),
    request="Prüfe die aktuelle Änderung.",
    provider="codex",
    display_name="Researcher",
    cwd=Path.cwd(),
)
print(result.message)  # "Agent 'Researcher' (researcher) started, PID 12345."

# Aus einem anderen Prozess, später:
launcher.control_for("researcher").add_note("Zuerst die Quellen 2024–2026 prüfen.")
launcher.stop("researcher")
```

```bash
agent-launcher doctor --provider codex
python -m agent_launcher --help
agent-launcher start researcher --provider codex --prompt-file AGENTS.md \
  --request "Prüfe die aktuelle Änderung." --cwd . --visible
agent-launcher status
agent-launcher steer researcher "vor dem Weitermachen die Logs prüfen"
agent-launcher pause researcher "wartet auf Nutzereingabe"
agent-launcher resume researcher
agent-launcher checkpoint researcher
agent-launcher stop researcher
```

Die Instruktionsdateien heißen `CLAUDE.md` für Claude, `AGENTS.md` für Codex
und Kimi sowie `GEMINI.md` für agy. Der Launcher kopiert die gewählte Rolle
in das Arbeitsverzeichnis der benannten Sitzung und ergänzt unverändert den
kooperativen Kontrollblock. Das Projektarbeitsverzeichnis wird getrennt
gespeichert und als Prozess-cwd verwendet. Bestehende Claude-Aufrufe mit
positionaler `instructions_file`, Modell, Berechtigungsmodus, maximaler
Rundenzahl, sichtbarem/headless Start und PID-Registry bleiben unterstützt.

## Berechtigungsmodi

| Modus | CLI | Claude | Codex | agy / kimi |
|---|---|---|---|---|
| `restricted` (Standard) | keiner | `--allowedTools Read,Grep,Glob`, Auftrag hinter `--` | normaler interaktiver Lauf | wie bisher |
| `workspace-write` | `--workspace-write` | `--permission-mode acceptEdits --restricted --strict-mcp-config`, `--tools`/`--allowedTools Read,Grep,Glob,Edit,Write`, `--disallowedTools Bash,PowerShell,WebFetch,WebSearch`, Auftrag hinter `--` | `--sandbox workspace-write --ask-for-approval never`, `sandbox_workspace_write.network_access=false`, `writable_roots=[]`, `web_search="disabled"`, `--disable apps plugins remote_plugin browser_use browser_use_external browser_use_full_cdp_access in_app_browser computer_use`, jeder aufgelistete MCP-Server `enabled=false` | abgelehnt (keine belegte Abbildung) |
| `full` | `--full` | `--dangerously-skip-permissions` | `--sandbox danger-full-access --ask-for-approval never` | wie bisher |

`workspace-write` ist der zusätzliche mittlere Modus für Agenten, die Dateien ändern, aber nicht nach außen greifen
dürfen: Schreiben nur im Arbeitsbaum der Sitzung (`--cd`/Arbeitsverzeichnis), Netz aus, kein Freigabedialog, der einen
Headless-Start aufhängt. Der Modus läuft nie über COMA (dort gibt es keinen Vertrag; ein Hinweis sagt das). Claude
bekommt nur Dateiwerkzeuge aus einer festen Allowlist (`Read,Grep,Glob,Edit,Write`): eine vom Aufrufer übergebene
`allowed_tools`-Liste darf sie nur einschränken; jeder andere Name (Bash, PowerShell, WebFetch, WebSearch,
Task/Agent, MCP-Werkzeuge, unbekannte Namen) verweigert den Start, weil Claudes Bash-Sandbox unter nativem Windows
nicht verfügbar ist. Eine Runtime ohne belegte Abbildung
scheitert geschlossen, statt weiter zu laufen als verlangt. `--workspace-write` und `--full` schließen sich aus; der
Standard bleibt unverändert.

Härtung (zweite Prüfung; gegen `claude --help` 2.1.332 und `codex --help`/`codex features list` 0.172.0 belegt):

- `--allowedTools`, `--disallowedTools` und `--tools` sind bei Claude variadisch. Der Auftrag steht deshalb in
  `restricted` und `workspace-write` immer hinter einem `--` (ohne es liest die CLI den Auftrag als Werkzeugnamen und
  startet die Sitzung nie). `full` hat diese Flags nicht und bleibt unverändert.
- Claude `workspace-write` nutzt zusätzlich `--restricted` (keine Befehlswerkzeuge, kein WebFetch, Dateiwerkzeuge auf
  die Arbeitsverzeichnisse beschränkt, Nutzer-/Projekteinstellungen ignoriert) und `--strict-mcp-config` ohne
  `--mcp-config` (keine MCP-Server, die eine Freigabe verlangen würden, die niemand erteilt); `--tools` begrenzt die
  eingebauten Werkzeuge selbst, `--allowedTools` genehmigt nur vorab. `--restricted` entfernt die Befehlswerkzeuge
  „unless --tools names them“ und `--tools` folgt der Allowlist; sie ist deshalb fest (eine Denylist ließ
  `PowerShell` wieder zu: im Live-Test wurde eine Datei außerhalb des Arbeitsbaums geschrieben).
- Eine Headless-Claude-Sitzung kann den Vertrauensdialog des neuen Agentenordners nicht beantworten und würde
  hängen. `claude --help` dokumentiert, dass `-p/--print` diesen Dialog überspringt; headless `workspace-write`
  startet Claude deshalb im Print-Modus (ein Lauf, danach endet der Prozess). Eine sichtbare Sitzung bleibt
  interaktiv: Den Dialog bestätigst du selbst. Den Modus nur in Ordnern nutzen, denen du vertraust.
- Die Codex-Sandbox gilt nur für modellerzeugte Shell-Befehle. In `workspace-write` schaltet der Launcher deshalb auch
  Apps, Plugins, Browser- und Computersteuerung sowie Websuche ab und deaktiviert **jeden** MCP-Server, den
  `codex mcp list --json` für das Startverzeichnis meldet (mit denselben `--disable`-Flags; `-c mcp_servers={}`
  würde nur zusammenführen, nicht leeren). Lässt sich die Liste nicht lesen, wird der Start verweigert.
- Nicht abgedeckt: MCP-Server oder Werkzeuge, die erst nach dem Start auftauchen, Codex' eigenes Werkzeug
  `request_user_input` (eine Sitzung, die es aufruft, wartet auf eine Antwort) und der Vertrauensdialog, den eine
  *sichtbare* (interaktive) Claude-Sitzung in einem neuen Ordner zeigt.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

In einer venv ausführen, in der das Paket (und seine `claude-bridge`-
Abhängigkeit) tatsächlich installiert ist — gegen ein blankes/globales
Python ohne vorheriges `pip install -e .` schlagen 3 Tests beim Sammeln
fehl, weil `claude_bridge` nicht importierbar ist. Prozesstests verwenden
nur kontrollierte Fixtureprogramme und räumen ihre Prozessbäume mit festen
Fristen auf; keine Provider-CLI und kein Modell werden gestartet.

## Lizenz

MIT, siehe [LICENSE](LICENSE).
