# Finales Konzept: Instagram-to-Mealie

> **Status:** Abgestimmtes Zielkonzept (inkl. umgesetzter Architektur-Verbesserungen)  
> **Ziel:** Zuverlässige, ressourcenschonende Überführung von Instagram-Rezeptposts (Caption-basiert) aus einer bestimmten Saved Collection über eine entfernte Ollama-Instanz (`gemma3:4b`) in eine lokale Mealie-Instanz – lauffähig als Docker-Container oder Home Assistant Add-on, entwickelt im strikten Contract-First-TDD-Verfahren für ein öffentliches GitHub-Repository.

---

## 1. Zentrale Design-Entscheidungen

### 1.1 Abruf einer bestimmten Instagram Saved Collection & Sperrrisiko-Minimierung

**Technischer Weg für gezielte Collections:**
- Während `instaloader` nativ über `:saved` nur *alle* gespeicherten Posts als flachen Stream lädt (ohne Collection-Filter), unterstützt die Python-Bibliothek **`instagrapi`** den gezielten Zugriff auf benannte Saved Collections direkt über die private Instagram-API (`collections()`, `collection_pk_by_name("<name>")`, `collection_medias(collection_pk, amount=...)`).
- *Hinweis zur Wartbarkeit:* Da alle inoffiziellen Instagram-Bibliotheken von internen APIs abhängen, bleibt die Quelle hinter einem abstrakten **`PostSource`-Interface** gekapselt (z. B. `InstagrapiCollectionSource` als Standard, austauschbar gegen einen Fallback-Adapter).

**Warum das Sperrrisiko bei ~10 Posts/Woche sehr gering gehalten werden kann:**
1. **Einmal täglicher Sync-Zyklus:** Bei ca. 10 neuen Rezepten pro Woche reicht ein **einmal täglicher** Abruf (z. B. nachts, konfigurierbar) vollkommen aus.
2. **Paged Fetch + Early-Stop:** Pro Lauf wird nicht die gesamte Collection geladen, sondern nur die erste Seite der neuesten Einträge (z. B. die letzten `20` Posts, konfigurierbar). Sobald ein Post-Code erreicht wird, der bereits in der lokalen Datenbank existiert, bricht der Abruf sofort ab (*Early-Stop*). Im Normalbetrieb entstehen so nur **1–2 API-Requests pro Tag**.
3. **Persistente Session statt Dauer-Login:** Die `instagrapi`-Device- und Session-Daten (`session.json`) werden persistent im Datenverzeichnis gespeichert und wiederverwendet, statt sich bei jedem Lauf neu einzuloggen.
4. **Sicheres Fallback bei Challenge/429:** Tritt beim Sync dennoch ein Rate-Limit (`HTTP 429`), eine Checkpoint-Challenge oder eine abgelaufene Session auf, bricht der Sync-Lauf kontrolliert ab, loggt eine klare Handlungsanweisung (ohne Zugangsdaten zu loggen) und pausiert bis zum nächsten Zyklus oder manuellen Session-Refresh – der Rest des Systems läuft weiter.

---

### 1.2 Zwei strikt getrennte Zyklen (Sync vs. Processing)

Die Entkopplung in zwei unabhängige Prozesse erhöht die Zuverlässigkeit enorm – insbesondere weil Instagram-Verfügbarkeit, lokale Datenablage und der entfernte Ollama-Rechner unterschiedliche Betriebszeiten haben können:

```text
+-----------------------------------------------------------------------+
|  ZYKLUS 1: Instagram Sync (z. B. 1x täglich, konfigurierbar)          |
|  1. Lädt gespeicherte Session -> fragt konfigurierte Collection ab    |
|  2. Fetcht neueste Posts bis zum ersten bereits bekannten Post        |
|  3. Lädt Caption, Autor, URL & Titelbild SOFORT lokal herunter        |
|     (verhindert ablaufende Instagram-CDN-URLs!)                       |
|  4. Speichert neue Posts mit Status = PENDING in SQLite               |
+-----------------------------------+-----------------------------------+
                                    |
                                    v  (SQLite Queue + lokaler Media-Cache)
+-----------------------------------------------------------------------+
|  ZYKLUS 2: Recipe Processor (z. B. alle 10 Min., konfigurierbar)      |
|  1. Prüft SQLite auf genau EINEN Post (PENDING oder RETRY_ELIGIBLE)   |
|     -> Falls leer: sofort beenden (0 Last)                            |
|  2. Health-Check auf Remote-Ollama-Host (GET /api/tags, kurzer Timeout|
|     -> Falls Ollama-Rechner aus/offline: abbrechen OHNE Fehler/Retry! |
|  3. Sequentielle 2-Step-Pipeline mit gemma3:4b (Structured Output)    |
|  4. Export nach Mealie (Schema.org JSON-LD + lokaler Bild-Upload)     |
|  5. Status -> PROCESSED / SKIPPED_NO_RECIPE / FAILED                  |
|  6. Bei Erfolg/Skip: lokales Titelbild aus Cache löschen              |
+-----------------------------------------------------------------------+
```

**Vorteile dieser Trennung:**
- **Kein Datenverlust bei ablaufenden Bild-URLs:** Das Titelbild wird beim täglichen Sync direkt lokal gecacht; selbst wenn der Ollama-Rechner erst Tage später läuft, ist das Bild noch vorhanden.
- **Toleranz gegenüber ausgeschaltetem Ollama-Rechner:** Läuft Ollama auf einem separaten Rechner (z. B. Workstation/Desktop), der nicht 24/7 eingeschaltet ist, wartet der Processing-Zyklus geduldig. Ein nicht erreichbarer Ollama-Host zählt **nicht** als Fehlversuch (`retry_count` bleibt unberührt).
- **Saubere Lastbegrenzung:** Pro Processing-Durchlauf (oder sequentieller Schleife mit Pause) wird maximal ein Rezept verarbeitet.

---

### 1.3 Remote-Ollama-Anbindung (`gemma3:4b` auf separatem Rechner)

Weil Ollama auf einem anderen Rechner im Netzwerk läuft, sind folgende Mechanismen fest eingeplant:
- **Netzwerk-Konfiguration:** `OLLAMA_BASE_URL` (z. B. `http://192.168.1.50:11434` oder Tailscale/WireGuard-Adresse) sowie ein optionaler API-Key/Custom-Header (falls über Reverse Proxy abgesichert).
  - *Betriebshinweis für Doku:* Auf dem Ollama-Rechner muss Ollama für Netzwerkzugriffe gebunden sein (`OLLAMA_HOST=0.0.0.0:11434`) oder hinter einem Reverse Proxy laufen.
- **Zweistufiger Timeout + Pre-Flight-Check:**
  - `OLLAMA_HEALTH_TIMEOUT` (kurz, z. B. `5s`): Prüft via `GET /api/tags`, ob der Host wach ist und das konfigurierte Modell (`gemma3:4b`) verfügbar ist.
  - `OLLAMA_INFERENCE_TIMEOUT` (großzügig, z. B. `300s`): Verhindert Abbrüche bei längeren Rezepten auf langsamer Hardware.
- **Optimierte 2-Step-Pipeline statt 3 Einzelschritten (mit Structured Outputs):**
  - Nutzung des Ollama-`format`-Parameters mit JSON-Schema (aus Pydantic-Modellen via `.model_json_schema()`) und `temperature: 0`.
  - **Schritt 1 (Klassifikation & Extraktion in Originalsprache):**
    - Prüft zunächst `is_recipe: bool` (filtert Video-Teaser wie *„Rezept im Video“*, *„Link in Bio“* oder reine Story-Posts sauber heraus → Status `SKIPPED_NO_RECIPE`).
    - Extrahiert nur bei `is_recipe=true` Titel, Kurzbeschreibung, Zutaten, Zubereitungsschritte, Zeiten, Portionen und Tags in der Originalsprache (vermeidet Informationsverlust und reduziert Halluzinationen bei `gemma3:4b`).
  - **Schritt 2 (Übersetzung nach Deutsch – nur bei Bedarf):**
    - Erkennt Schritt 1 `language != "de"`, werden die bereits strukturierten Felder gezielt ins Deutsche übersetzt. Bei deutschen Rezepten entfällt Schritt 2 komplett (50 % weniger Ollama-Laufzeit).
  - *Konfigurierbare Option:* Per Setting `OLLAMA_PIPELINE_MODE` (`two_step` vs. `one_step`) bleibt auch ein Single-Pass-Modus benchmarkbar.

---

### 1.4 Mealie-Export & Nachvollziehbarkeit

- **Rezeptanlage:** `POST /api/recipes/create/html-or-json` mit einem standardisierten **Schema.org `Recipe` JSON-LD**-Objekt. Mealie übernimmt das interne Parsing von Zutatenmengen, Einheiten und Tags.
- **Titelbild-Upload:** Direkter Upload der lokal zwischengespeicherten Bilddatei per `PUT /api/recipes/{slug}/image` (`multipart/form-data`).
- **Originalquelle als Sicherheitsnetz:** In `orgURL` wird die Instagram-Post-URL hinterlegt; in den Notizen/Beschreibung werden Autor und (konfigurierbar) die Original-Caption gespeichert, damit Übersetzungs- oder Extraktionsfehler jederzeit direkt in Mealie nachgeschlagen werden können.
- **Duplikatsschutz & State-Store (SQLite):**
  - Jeder Post wird anhand seiner stabilen Instagram-`media_id` / `shortcode` eindeutig identifiziert.
  - Zustände: `PENDING`, `PROCESSING`, `PROCESSED`, `SKIPPED_NO_RECIPE`, `FAILED`, `FAILED_PERMANENT` (nach konfigurierbarem `MAX_RETRIES`).
  - Beim Start des Processing-Zyklus werden ggf. abgebrochene `PROCESSING`-Einträge (z. B. nach Container-Restart) sauber auf `PENDING` zurückgesetzt (*Crash Recovery*).

---

## 2. Konfiguration, Deployment & Secret Hygiene

### 2.1 Vollständige Konfigurierbarkeit

Ein zentrales `pydantic-settings`-Konfigurationsmodul liest Werte einheitlich in folgender Priorität:
1. Umgebungsvariablen (Standalone Docker / CLI)
2. `/data/options.json` (Home Assistant Supervisor)
3. Lokale `.env` / YAML-Datei (Entwicklung)

| Bereich | Konfigurierbare Parameter |
| :--- | :--- |
| **Instagram Source** | `IG_USERNAME`, `IG_COLLECTION_NAME`, `IG_SESSION_FILE`, `IG_FETCH_LIMIT_PER_SYNC` (Default: `20`), `IG_SYNC_CRON` / `IG_SYNC_INTERVAL_HOURS` (Default: `24`) |
| **Processor** | `PROCESS_INTERVAL_SECONDS` (Default: `600`), `MAX_RETRIES` (Default: `3`), `RETRY_BACKOFF_MINUTES` |
| **Ollama (Remote)** | `OLLAMA_BASE_URL`, `OLLAMA_MODEL` (Default: `gemma3:4b`), `OLLAMA_TARGET_LANGUAGE` (Default: `de`), `OLLAMA_PIPELINE_MODE` (`two_step` / `one_step`), `OLLAMA_HEALTH_TIMEOUT_S` (Default: `5`), `OLLAMA_INFERENCE_TIMEOUT_S` (Default: `300`) |
| **Mealie** | `MEALIE_BASE_URL`, `MEALIE_API_TOKEN`, `MEALIE_DEFAULT_TAGS`, `MEALIE_INCLUDE_ORIGINAL_CAPTION` (`true`/`false`) |
| **Storage & Logging** | `DATA_DIR` (Default: `/data`), `SQLITE_PATH`, `MEDIA_CACHE_DIR`, `LOG_LEVEL`, `LOG_FORMAT` (`text`/`json`) |

### 2.2 Container & Home Assistant Add-on

- **Standalone Docker:** Schlankes Python-Image (`python:3.12-slim`) mit gemountetem `/data`-Volume für SQLite, Session-Datei und temporären Media-Cache.
- **Home Assistant Add-on (optional):** Dünner Wrapper im selben Repository (oder dediziertes Add-on-Verzeichnis) mit:
  - `repository.yaml` (Root)
  - `homeassistant/config.yaml` (Metadaten, `arch: [amd64, aarch64]`, UI-Konfigurationsschema für alle o. g. Parameter)
  - `homeassistant/Dockerfile` & `run.sh` (startet dieselbe Python-App, die automatisch `/data/options.json` erkennt)
  - Persistentes `/data`-Mapping für `session.json` und `state.sqlite`.
- **Session-Onboarding (wichtig für UX):** Da der erste Instagram-Login (ggf. mit 2FA) nicht blind aus einem Headless-Container heraus zuverlässig funktioniert, wird ein kleines CLI-Hilfskommando vorgesehen (z. B. `python -m instagram_to_mealie login`), mit dem die `session.json` einmalig interaktiv erzeugt und in `/data` abgelegt wird.

### 2.3 Öffentliches GitHub-Repository & Secret Hygiene

- **Striktes `.gitignore`:** `.env`, `*.session`, `session.json`, `*.sqlite`, `*.db`, `data/`, `media_cache/`, `/data/options.json`.
- **Vorlagen & Fixtures:** Nur `.env.example` mit Platzhaltern sowie vollständig synthetische/anonymisierte Test-Fixtures.
- **Automatisierte Checks:**
  - `gitleaks` in Pre-Commit und GitHub Actions CI, um versehentliche Commits von API-Tokens, Session-Cookies oder privaten URLs zu blockieren.
  - Logging-Redaction-Filter für Secrets (`MEALIE_API_TOKEN`, Session-Cookies, Authorization-Header).

---

## 3. Projektstruktur

```text
instagram-to-mealie/
├── .github/
│   └── workflows/
│       └── ci.yml                   # pytest, ruff, mypy, gitleaks
├── src/
│   └── instagram_to_mealie/
│       ├── __init__.py
│       ├── config.py                # Pydantic-Settings (ENV + /data/options.json)
│       ├── models.py                # Domain- & Schema-Modelle (Contracts)
│       ├── logging_utils.py         # Strukturiertes Logging + Secret-Maskierung
│       ├── state/
│       │   ├── base.py              # StateStore Protocol
│       │   └── sqlite_store.py      # Queue, Status-Machine, Crash Recovery
│       ├── sources/
│       │   ├── base.py              # PostSource Protocol
│       │   └── instagrapi_source.py # Collection-Abruf, Early-Stop, Media-Cache
│       ├── llm/
│       │   ├── base.py              # RecipeExtractor Protocol
│       │   ├── ollama_client.py     # Health-Check, Structured Output, 2-Step
│       │   └── prompts.py           # Versionierte System-/Task-Prompts
│       ├── exporters/
│       │   ├── base.py              # RecipeExporter Protocol
│       │   ├── schema_org.py        # Mapping -> Schema.org Recipe JSON-LD
│       │   └── mealie_client.py     # Recipe Create + Image Upload
│       ├── scheduler.py             # Getrennte Loops: Sync-Zyklus & Process-Zyklus
│       └── cli.py                   # Entrypoint: run, sync-once, process-once, login
├── tests/
│   ├── fixtures/                    # Anonymisierte Captions & API-Payloads
│   ├── unit/                        # Deterministische Unit-Tests
│   └── contract/                    # Schema-, Protocol- & API-Contract-Tests
├── evals/                           # Manuelle Prompt-Eval-Suite für lokales gemma3:4b
├── homeassistant/                   # HA Add-on Wrapper (config.yaml, Dockerfile, run.sh)
├── repository.yaml                  # HA Add-on Repository Metadaten
├── Dockerfile
├── .env.example
├── .gitignore
├── pyproject.toml
└── README.md
```

---

## 4. Entwicklungsprozess: Contract-First TDD mit getrennten Agenten

Um Interface-Drift und „Mock-Tautologien“ zwischen getrennt arbeitenden Agenten zu verhindern, folgt jedes Feature einem festen **4-Phasen-Prozess**:

1. **Phase 0 – Feature-Spec & Contracts (vor den Tests):**
   - Festlegen der öffentlichen Schnittstellen (`Protocol`), Pydantic-Modelle, erwarteten Fehlerklassen und Akzeptanzkriterien für das jeweilige Feature.
   - Diese Contract-Definitionen sind für alle nachfolgenden Agenten verbindlich.
2. **Phase 1 – Test-Agent (`Agent A` – Red):**
   - Schreibt ausschließlich Tests in `tests/` (inkl. Edge Cases, Fehlerpfaden wie *Ollama offline*, *HTTP 429*, *`is_recipe=false`*, *Crash Recovery*) gegen die definierten Contracts und realistischen API-Fixtures.
   - Verifiziert vor Übergabe, dass alle neuen Tests fehlschlagen (*Red*).
3. **Phase 2 – Implementierungs-Agent (`Agent B` – Green):**
   - Hat **striktes Schreibverbot auf `tests/`**.
   - Implementiert den Produktionscode in `src/`, bis alle Tests von `Agent A` sowie `ruff` und `mypy` grün sind (*Green*).
   - Stößt `Agent B` auf einen echten Spec-Widerspruch in einem Test, wird dieser gemeldet statt still umgangen.
4. **Phase 3 – Refactoring-Agent (`Agent C` – Refactor):**
   - Optimiert Struktur, Lesbarkeit, Duplikation und Fehlerbehandlung im Produktionscode, **ohne** Test-Assertions zu verändern oder abzuschwächen.
   - Nach dem Refactoring müssen alle Tests, Linter und Type-Checks weiterhin zu 100 % bestehen.
5. **Ergänzend – Prompt-Evaluierung (`evals/`):**
   - Da LLM-Qualität nicht deterministisch per Unit-Test prüfbar ist, wird für die Ollama-Prompts ein separates Eval-Skript mit ~10–15 anonymisierten Beispiel-Captions gepflegt, das gezielt gegen die entfernte `gemma3:4b`-Instanz ausgeführt werden kann.

---

## 5. Vorgeschlagener Feature-Slice-Plan (Inkremente)

Für eine saubere schrittweise Umsetzung im TDD-Multi-Agenten-Verfahren bietet sich folgende Reihenfolge an:

1. **Slice 1 – Projekt-Setup, Contracts & Config:** `pyproject.toml`, Domain-Models, `config.py` (inkl. `/data/options.json`-Support), Secret-Maskierung, CI (`pytest`, `ruff`, `mypy`, `gitleaks`).
2. **Slice 2 – SQLite State Store:** Status-Maschine (`PENDING`, `PROCESSED`, `SKIPPED_NO_RECIPE`, `FAILED`, `FAILED_PERMANENT`), Idempotenz, `retry_count`, Crash Recovery.
3. **Slice 3 – Mealie Exporter & Schema.org Mapper:** Mapping `ExtractedRecipe` → Schema.org JSON-LD, `POST /api/recipes/create/html-or-json`, `PUT /api/recipes/{slug}/image`, Fallback-Notizen.
4. **Slice 4 – Remote Ollama Pipeline:** Health-Check (`/api/tags`), Structured Outputs (`format`-Schema), 2-Step-Extraktion & Übersetzung, Offline-Handling ohne Retry-Verlust.
5. **Slice 5 – Instagram Collection Source (`instagrapi`):** Collection-Abruf per Name, Early-Stop, lokales Caching von Bild + Caption, Session-Handling, CLI-Login-Helper.
6. **Slice 6 – Scheduler & Orchestrierung:** Getrennte Sync- und Process-Zyklen, strikt sequentielle Verarbeitung, CLI-Kommandos (`run`, `sync-once`, `process-once`).
7. **Slice 7 – Docker & Home Assistant Add-on Packaging:** `Dockerfile`, `homeassistant/config.yaml`, `repository.yaml`, Dokumentation (`README.md`).
