import json, re, time as time_mod, hashlib, hmac, base64, secrets, logging, os, math, shutil, uuid as _uuid, threading, functools
from contextlib import contextmanager
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import quote as urlquote
from html import escape as _html_escape

import pytz, requests, apprise as apprise_lib
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from flask import Flask, jsonify, request, redirect
from werkzeug.exceptions import HTTPException

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)
app = Flask(__name__)
# Request-Größe begrenzen (seit v2.8.40): die größte legitime Nutzlast ist ein Parqet-Bulk-Import,
# der weit unter 1 MB liegt — 2 MB lassen reichlich Luft, verhindern aber Speicher-/Platzmissbrauch.
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

# Per Umgebungsvariable überschreibbar (v2.8.40) — vor allem, damit sich app.py für Tests
# importieren lässt, ohne /data anzulegen. Im Container bleibt der Default /data.
DATA_DIR      = os.environ.get("DATA_DIR", "/data")
DEPOTS_FILE   = os.path.join(DATA_DIR, "depots.json")
WATCHLISTS_FILE = os.path.join(DATA_DIR, "watchlists.json")
NOTIF_FILE     = os.path.join(DATA_DIR, "notifications.json")
SPLITS_FILE    = os.path.join(DATA_DIR, "splits.json")
SETTINGS_FILE  = os.path.join(DATA_DIR, "settings.json")
USERS_FILE     = os.path.join(DATA_DIR, "users.json")
SNAPSHOTS_FILE  = os.path.join(DATA_DIR, "snapshots.json")
HEALTH_FILE     = os.path.join(DATA_DIR, "health.json")
EUR_RATES_FILE  = os.path.join(DATA_DIR, "eur_rates.json")
REALIZED_GAINS_FILE = os.path.join(DATA_DIR, "realized_gains.json")
DIVIDENDS_FILE      = os.path.join(DATA_DIR, "dividends.json")
ISSUES_FILE         = os.path.join(DATA_DIR, "issues.json")   # Hinweis-Center (seit v2.8.47)
XETRA_MAP_FILE      = os.path.join(DATA_DIR, "xetra_map.json")   # Nutzer-Cache, Seed siehe XETRA_SEED_FILE
os.makedirs(DATA_DIR, exist_ok=True)

VERSION           = "2.8.65"   # automatisch aus frontend/changelog.json (scripts/sync-version.py) — nicht von Hand ändern
APP_URL           = os.environ.get("APP_URL", "").rstrip("/")

def _h(value):
    """HTML-Escape für Werte in Mail-Vorlagen (Namen, Ticker, Zeitstempel). None → leer."""
    return "" if value is None else _html_escape(str(value))

def _app_link_html():
    """„→ DepotRadar öffnen“-Link für HTML-Mails; leer ohne APP_URL."""
    return (f'<p style="margin-top:20px"><a href="{_h(APP_URL)}" style="color:#6366f1">'
            '→ DepotRadar öffnen</a></p>') if APP_URL else ""
# Admin-Benutzer (kommaseparierte Namen, dauerhaft gesetzt — anders als die One-Shot-Variablen
# RESET_PIN_USER/DELETE_USER). Admins sehen den kompletten Verlauf und dürfen Benutzer
# anlegen/löschen. Fehlt die Variable, gibt es keine Admins.
ADMIN_USER_NAMES  = {n.strip().lower() for n in os.environ.get("ADMIN_USERS", "").split(",") if n.strip()}

# ── Gesundheits-Statistiken (kumulative Zähler werden in health.json persistiert) ─
APP_START_TIME = time_mod.time()
_health_stats  = {
    "total_refreshes":         0,
    "recent_errors":           [],    # Ring-Buffer, max. 20 Einträge, jetzt mit "source"-Feld
    "cache_hits_total":        0,     # Kumulierte Cache-Hits über alle Zyklen
    "last_refresh_stats":      {"fresh": 0, "cached": 0},  # Letzter Zyklus
    "last_refresh_had_errors": False, # Wird pro Zyklus zurückgesetzt — steuert den Statusdot
    # Pro-Datenquellen-Zähler fürs System-Status-Dashboard (Diagnose-Erweiterung, Sept. 2026).
    # calls/failed sind kumulativ und werden wie die bisherigen total_yahoo_calls/
    # failed_yahoo_calls in health.json persistiert; avg_latency_ms (exponentiell geglättet,
    # alpha=0.2) sowie last_call/last_error sind bewusst In-Memory — ein Live-Bild seit dem
    # letzten Start, analog zu recent_errors/last_refresh_stats.
    "sources": {
        src: {"calls": 0, "failed": 0, "avg_latency_ms": 0.0, "last_call": None, "last_error": None}
        for src in ("yahoo", "frankfurter", "parqet", "openfigi")
    },
}
# Job-Laufzeiten fürs System-Status-Dashboard — rein In-Memory (kein Neustart-Überstehen,
# analog zu recent_errors). Key = Job-Bezeichnung, Value = {last_run, duration_ms, success, detail}.
_job_stats = {}
# Zählt, wie oft file_lock() eine Datei bereits belegt vorfand und warten musste (fürs
# System-Status-Dashboard) — reiner In-Memory-Zähler, kein Neustart-Überstehen nötig.
_lock_contentions = {"count": 0}

# ── Ausfall-Erkennung für Datenquellen (seit v2.8.39) ────────────────────────────
# Nach jedem automatischen Kurs-Refresh-Zyklus wird pro Quelle bewertet, ob sie seit der
# letzten Bewertung überwiegend ausgefallen ist (_evaluate_outages). Erreicht die Zahl der
# aufeinanderfolgenden gestörten Zyklen die Schwelle, geht EINE Push-Meldung an die Admins
# (ADMIN_USERS), beim Ende des Ausfalls eine Entwarnung mit Dauer. Dazu kommt ein Wächter
# gegen Scheduler-Stillstand (stall_watchdog_check). Bewusst Konstanten im Code, nicht über
# die UI einstellbar. Der Zustand liegt nur im Speicher: nach einem Neustart zählt jede
# Quelle bei 0 — im ungünstigsten Fall folgt eine wiederholte Störungsmeldung.
#   threshold — gestörte Zyklen in Folge bis zur Meldung (bei 1 h Refresh-Intervall = Stunden)
#   Info-Quellen (Frankfurter/OpenFIGI) haben Fallbacks (gecachter Kurs / Map), daher später.
_OUTAGE_FAIL_RATIO = 0.5   # Anteil fehlgeschlagener Aufrufe, ab dem ein Zyklus als gestört gilt
_OUTAGE_SOURCES = {
    "yahoo":       {"label": "Yahoo Finance",              "threshold": 3, "icon": "🚨",
                    "impact": "Es werden keine Kurse aktualisiert und keine Alarme ausgelöst."},
    "parqet":      {"label": "Parqet",                     "threshold": 3, "icon": "⚠️",
                    "impact": "Der Depot-Sync schlägt fehl (ohne Token-Ablauf, der wird separat gemeldet)."},
    "frankfurter": {"label": "Frankfurter API (EUR-Kurse)", "threshold": 6, "icon": "ℹ️",
                    "impact": "Die EUR-Umrechnung nutzt den zuletzt gespeicherten bzw. einen statischen Kurs."},
    "openfigi":    {"label": "OpenFIGI",                   "threshold": 6, "icon": "ℹ️",
                    "impact": "XETRA-Vorschläge für unbekannte Aktien fehlen."},
}
# Stillstand-Wächter: Alarm, wenn in der Handelszeit länger als das Doppelte des Refresh-
# Intervalls (mindestens aber _STALL_MIN_SECONDS) kein automatischer Refresh durchgelaufen ist.
_STALL_FACTOR      = 2
_STALL_MIN_SECONDS = 900
_outage_state = {src: {"streak": 0, "since": None, "alerted": False,
                       "base_calls": 0, "base_failed": 0, "base_auth": 0}
                 for src in _OUTAGE_SOURCES}
_stall_state  = {"alerted": False, "since_ts": None, "alert_ts": None}

def _track_source_call(source, latency_ms, error=None, auth_error=False):
    """Zählt einen Aufruf einer externen Datenquelle (yahoo/frankfurter/parqet/openfigi)
    fürs System-Status-Dashboard. Nutzt dieselbe Ring-Buffer-Fehlerliste wie die bisherige
    Yahoo-spezifische Fehlerbehandlung in _fetch_prices (die weiterhin eigenständig bleibt,
    da sie zusätzlich last_refresh_had_errors für den Footer-Statusdot steuert und den
    betroffenen Ticker mitführt). auth_error=True markiert einen Token-/401-Fehler: er zählt
    weiter als fehlgeschlagen (Dashboard), wird von der Ausfall-Erkennung aber ignoriert —
    ein abgelaufenes Token ist kein Ausfall der Quelle und hat seine eigene Meldung."""
    st = _health_stats["sources"].setdefault(
        source, {"calls": 0, "failed": 0, "avg_latency_ms": 0.0, "last_call": None, "last_error": None})
    st["calls"] += 1
    st["last_call"] = _now_iso()
    st["avg_latency_ms"] = round(latency_ms, 0) if st["calls"] == 1 \
        else round(st["avg_latency_ms"] * 0.8 + latency_ms * 0.2, 0)
    if error:
        st["failed"] += 1
        if auth_error:
            st["auth_failed"] = st.get("auth_failed", 0) + 1
        st["last_error"] = str(error)[:160]
        _health_stats["recent_errors"].append({
            "time":   _now_iso(),
            "source": source,
            "ticker": "",
            "reason": str(error)[:120],
        })
        if len(_health_stats["recent_errors"]) > 20:
            _health_stats["recent_errors"] = _health_stats["recent_errors"][-20:]

def _storage_stats():
    """Größen aller JSON-Datendateien im DATA_DIR fürs System-Status-Dashboard — reiner
    Read von os.path.getsize, kein Locking nötig (Momentaufnahme, kein load-modify-save)."""
    try:
        files = []
        for fn in os.listdir(DATA_DIR):
            if not fn.endswith(".json"): continue
            fp = os.path.join(DATA_DIR, fn)
            try: files.append({"name": fn, "bytes": os.path.getsize(fp)})
            except OSError: continue
        files.sort(key=lambda f: f["bytes"], reverse=True)
        return {
            "files":            files[:12],  # größte 12 — mehr wäre nur Rauschen im Dashboard
            "total_bytes":      sum(f["bytes"] for f in files),
            "file_count":       len(files),
            "lock_contentions": _lock_contentions["count"],
        }
    except Exception as e:
        log.warning(f"Storage-Stats fehlgeschlagen: {e}")
        return {"files": [], "total_bytes": 0, "file_count": 0, "lock_contentions": _lock_contentions["count"]}

# ── Fortschritt des manuellen Kurs-Refreshs (In-Memory, Key = Depot-ID) ──────────
# Wird nur vom manuellen "Kurse aktualisieren"-Button befüllt: api_refresh_all reicht
# die Depot-ID als progress_key an _refresh_depot/_fetch_prices durch, der Scheduler
# übergibt keinen Key. Das Frontend pollt GET /api/stocks/refresh-progress parallel
# zum laufenden POST. Rein informativ, wird nicht persistiert.
_refresh_progress = {}

PARQET_API_BASE   = "https://connect.parqet.com"
PARQET_AUTH_URL   = "https://connect.parqet.com/oauth2/authorize"
PARQET_TOKEN_URL  = "https://connect.parqet.com/oauth2/token"

# Bekannte Aktiensplits: ISIN → [(datum_str, multiplikator)]
DEFAULT_SPLITS = [
    {"isin": "US67066G1040", "name": "NVIDIA",          "date": "2024-06-10", "ratio": 10},
    {"isin": "US11135F1012", "name": "Broadcom",         "date": "2024-07-15", "ratio": 10},
    {"isin": "US09857L1089", "name": "Booking Holdings", "date": "2026-04-06", "ratio": 25},
]

def load_splits():
    """Lädt Splits aus data/splits.json. Legt Datei mit Defaults an wenn nicht vorhanden."""
    if not os.path.exists(SPLITS_FILE):
        _save_json(SPLITS_FILE, DEFAULT_SPLITS)
    return _load_json(SPLITS_FILE, DEFAULT_SPLITS)

def save_splits(s): _save_json(SPLITS_FILE, s)

def splits_as_dict():
    """Gibt Splits als Dict {isin: [(date, ratio)]} zurück."""
    result = {}
    for s in load_splits():
        result.setdefault(s["isin"], []).append((s["date"], s["ratio"]))
    return result

# ── Realisierte Gewinne/Verluste & Dividenden (aus Parqet-Sync, seit v2.8.25) ──
# Globale Dateien (analog zu splits.json/notifications.json), Einträge per depot_id
# gefiltert statt eine Datei pro Depot — siehe PROJECT_CONTEXT. Datenquelle ausschließlich
# Parqet-Aktivitäten (type=sell bzw. type=dividend), kein manueller Erfassungsweg.
def load_realized_gains(): return _load_json(REALIZED_GAINS_FILE, [])
def save_realized_gains(data): _save_json(REALIZED_GAINS_FILE, data)
def load_dividends(): return _load_json(DIVIDENDS_FILE, [])
def save_dividends(data): _save_json(DIVIDENDS_FILE, data)



# ── Config ────────────────────────────────────────────────────────
_CFG_DEF = {
    "timezone": "Europe/Berlin",
    "trading":  {"days": [0,1,2,3,4], "start_hour": 8, "start_minute": 0, "end_hour": 23, "end_minute": 0},
    "refresh_interval_seconds": 3600,
}

# ── Eingabe-Validierung (seit v2.8.40) ───────────────────────────
# Die API hat kein Login (siehe Trust-Modell in CURRENT_STATE.md) — umso wichtiger, dass
# freie Textfelder begrenzt und Bezeichner streng geprüft werden, bevor sie gespeichert
# und später im Frontend dargestellt werden. Das Frontend escaped zusätzlich beim Rendern
# (esc()/jsArg()); beides zusammen ist Absicht (Defense in Depth).
# Ticker: Yahoo-Symbole wie BRK-B, EUNL.DE, ^GSPC, GC=F, M&M.NS — keine Quotes/Leerzeichen/<>.
_TICKER_RE = re.compile(r"^[A-Z0-9^][A-Z0-9.\-^=&]{0,19}$")
_ISIN_RE   = re.compile(r"^[A-Z0-9]{12}$")
_CTRL_RE   = re.compile(r"[\x00-\x1f\x7f]")
_MAX_NAME, _MAX_EXCHANGE, _MAX_SECTOR, _MAX_NOTES, _MAX_MENTION = 120, 40, 60, 2000, 100

def _clean_text(v, maxlen):
    """Beliebigen Wert in einen bereinigten Text (ohne Steuerzeichen, getrimmt, gekürzt) wandeln."""
    if v is None: return ""
    return _CTRL_RE.sub("", str(v)).strip()[:maxlen]

def _valid_ticker(v):
    """Gibt den normalisierten (Großbuchstaben) Ticker zurück oder None, wenn er ungültig ist."""
    t = _clean_text(v, 40).upper()
    return t if _TICKER_RE.match(t) else None

def _clean_isin(v):
    """Gültige ISIN (12 Zeichen) in Großbuchstaben, sonst leerer String — ISIN ist optional."""
    i = _clean_text(v, 20).upper()
    return i if _ISIN_RE.match(i) else ""

def _body():
    """JSON-Body als dict; fehlender/kaputter/nicht-objekthafter Body → {} statt 500."""
    b = request.get_json(silent=True)
    return b if isinstance(b, dict) else {}

def _clean_patch_field(key, val):
    """Validiert ein per PATCH änderbares Aktienfeld. Wirft ValueError bei ungültigem Wert."""
    if key == "sector":
        return _clean_text(val, _MAX_SECTOR)
    if key == "notes":   # Zeilenumbrüche/Tabs bleiben erhalten, übrige Steuerzeichen fliegen raus
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", "" if val is None else str(val))[:_MAX_NOTES]
    if key == "ath_alert_enabled":
        return bool(val)
    if key == "bought_levels":
        if not isinstance(val, list) or len(val) > 20:
            raise ValueError("muss eine Liste (max. 20 Einträge) sein")
        levels = []
        for x in val:
            if isinstance(x, bool) or not isinstance(x, int) or not (0 <= x <= 100):
                raise ValueError("Level müssen ganze Zahlen von 0 bis 100 sein")
            levels.append(x)
        return levels
    raise ValueError("Feld nicht erlaubt")

# ── Apprise-URLs: Erlaubnisliste, Maskierung, Auflösung (seit v2.8.40) ───────────
# Apprise kann per json://, xml://, form:// und http(s):// beliebige Requests aus dem
# Container an beliebige Ziele senden (SSRF). Deshalb nur die tatsächlich genutzten Dienste.
# (ntfy und mailtos erlauben weiterhin frei wählbare Hosts — das ist bei selbst gehosteten
# Servern gewollt und im Homelab-Kontext akzeptiert.)
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,100}$")   # Parqet-Client-ID (v2.8.41)
_APPRISE_ALLOWED_SCHEMES = ("discord", "ntfy", "ntfys", "mailtos")
_APPRISE_MAX_URLS, _APPRISE_MAX_LEN = 10, 500
_APPRISE_LABEL = {"discord": "Discord", "ntfy": "ntfy", "ntfys": "ntfy", "mailtos": "E-Mail"}
_MASK = "•••"   # •••
_APPRISE_HINT = "Möglich sind discord://, ntfy://, ntfys:// und mailtos://."

def _apprise_scheme(url):
    m = re.match(r"^\s*([a-z][a-z0-9+.\-]*)://", str(url), re.I)
    return m.group(1).lower() if m else None

def validate_apprise_url(url):
    """Prüft eine neu eingegebene Apprise-URL. Rückgabe: (bereinigte_url, None) oder (None, Fehlertext)."""
    if not isinstance(url, str):
        return None, "URL muss ein Text sein"
    u = url.strip()
    if not u:
        return None, "URL darf nicht leer sein"
    if len(u) > _APPRISE_MAX_LEN or re.search(r"[\x00-\x1f\x7f]", u):
        return None, "URL ist zu lang oder enthält ungültige Zeichen"
    scheme = _apprise_scheme(u)
    if scheme is None:
        return None, f"Ungültige URL. {_APPRISE_HINT}"
    if scheme not in _APPRISE_ALLOWED_SCHEMES:
        return None, f"Dieser Dienst ({scheme}://) ist nicht erlaubt. {_APPRISE_HINT}"
    # Apprise zerlegt einen String mit Komma/Leerzeichen in mehrere URLs — ein Eintrag = eine URL
    if re.search(r"[,;\s]\s*[a-z][a-z0-9+.\-]*://", u[1:], re.I):
        return None, "Pro Eintrag ist nur eine URL erlaubt"
    return u, None

def mask_apprise_url(url):
    """Anzeigeform einer gespeicherten Apprise-URL ohne Zugangsdaten. Rückgabe:
    {"service": Chip-Text, "masked": Text, "allowed": bool}. Bei ntfy/E-Mail bleibt der Host
    sichtbar (kein Geheimnis), Token, Topic und Zugangsdaten werden verdeckt."""
    scheme = _apprise_scheme(url) or "?"
    text   = str(url).strip()
    rest   = text.split("://", 1)[1] if "://" in text else ""
    main, has_query = rest.split("?", 1)[0], "?" in rest
    if scheme == "discord":
        masked = f"discord://{_MASK}/{_MASK}"
    elif scheme in ("ntfy", "ntfys"):
        netloc, _, path = main.partition("/")
        if path.strip("/"):
            masked = f"{scheme}://{netloc.rsplit('@', 1)[-1]}/{_MASK}"
        else:
            masked = f"{scheme}://{_MASK}"   # ntfy://<topic> (ntfy.sh): das Topic ist das Geheimnis
    elif scheme == "mailtos":
        netloc = main.partition("/")[0]
        if "@" in netloc:
            masked = f"mailtos://{_MASK}@{netloc.rsplit('@', 1)[-1]}"
        elif ":" in netloc:
            masked = f"mailtos://{_MASK}"
        else:
            masked = f"mailtos://{netloc}"
    else:
        masked = f"{scheme}://{_MASK}"
    if has_query:
        masked += f"?{_MASK}"
    return {"service": _APPRISE_LABEL.get(scheme, scheme),
            "masked": masked, "allowed": scheme in _APPRISE_ALLOWED_SCHEMES}

def resolve_apprise_url_list(stored, items):
    """Baut aus dem Request-Feld apprise_urls die neue URL-Liste eines Users. Einträge sind
    entweder {"keep": <Index in der gespeicherten Liste>} (unverändert übernehmen, ohne dass
    die URL je zum Client musste) oder ein String (neue URL, wird geprüft).
    Rückgabe: (liste, None) oder (None, Fehlertext)."""
    if not isinstance(items, list):
        return None, "apprise_urls muss eine Liste sein"
    if len(items) > _APPRISE_MAX_URLS:
        return None, f"Maximal {_APPRISE_MAX_URLS} URLs pro Benutzer"
    out = []
    for it in items:
        if isinstance(it, dict) and "keep" in it:
            i = it["keep"]
            if isinstance(i, bool) or not isinstance(i, int) or not (0 <= i < len(stored)):
                return None, "Gespeicherte URL nicht gefunden — bitte das Formular neu öffnen"
            url = stored[i]
        else:
            url, err = validate_apprise_url(it)
            if err: return None, err
        if url not in out:
            out.append(url)
    return out, None

def _public_user(u, channels=None):
    """Benutzer-Objekt für API-Antworten: ohne PIN-Daten und ohne Apprise-URLs im Klartext
    (die enthalten Tokens/Passwörter) — stattdessen maskierte Anzeigeform in gleicher Reihenfolge.
    Seit v2.8.47 trägt jede maskierte URL zusätzlich ihren Versandstatus (Hinweis-Center):
    url_hash, state (ok/warn/error/unknown), last_ok, last_fail, error, consecutive."""
    if channels is None:
        channels = _issues_load()["channels"]
    out = {k: v for k, v in u.items() if k not in ("pin_hash", "pin_salt", "apprise_urls")}
    out.update(get_cross_prefs(u))   # Trendwechsel-Einstellungen inkl. Defaults für Altbestand
    out["has_pin"]             = bool(u.get("pin_hash"))
    out["is_admin"]            = is_admin_user(u)
    out["apprise_urls_masked"] = [{**mask_apprise_url(x), **_channel_status(x, channels)}
                                  for x in (u.get("apprise_urls") or [])]
    return out

# Einheitliche JSON-Fehlerantworten (statt HTML-Fehlerseiten bzw. Stacktrace-losem 500 ohne Body)
_HTTP_ERR_TEXT = {400: "Ungültige Anfrage", 404: "Nicht gefunden", 405: "Methode nicht erlaubt",
                  413: "Anfrage zu groß", 415: "Ungültiger Inhaltstyp (JSON erwartet)"}

@app.errorhandler(HTTPException)
def _handle_http_error(e):
    return jsonify({"error": _HTTP_ERR_TEXT.get(e.code, e.name)}), e.code

@app.errorhandler(Exception)
def _handle_unexpected_error(e):
    log.exception(f"Unbehandelter Fehler in {request.method} {request.path}")
    return jsonify({"error": "Interner Serverfehler"}), 500

# ── File helpers ──────────────────────────────────────────────────
def _safe(s):            return re.sub(r'[^a-z0-9_\-]', '_', s.lower())
def depot_file(d):        return os.path.join(DATA_DIR, f"depot_{_safe(d)}.json")
def depot_backup_file(d): return os.path.join(DATA_DIR, f"depot_{_safe(d)}_backup.json")
def watchlist_file(w):    return os.path.join(DATA_DIR, f"wl_{_safe(w)}.json")

# ── Pro-Datei-Locking ─────────────────────────────────────────────
# Verhindert Lost-Updates zwischen dem Scheduler-Thread (Auto-Refresh, Snapshots,
# Digests) und HTTP-Request-Threads: ohne Lock können beide dieselbe Datei laden,
# unabhängig ändern und speichern — der zweite Save überschreibt den ersten
# komplett, ohne dass ein Fehler sichtbar wird. _save_json selbst ist zwar durch
# atomares os.replace vor kaputten Dateien geschützt, das verhindert aber keine
# verlorenen Änderungen, da die Race schon beim Laden beginnt. Der Lock muss
# daher den gesamten load-modify-save-Block umschließen, nicht nur das Schreiben.
_file_locks = {}
_locks_meta_lock = threading.Lock()

def _lock_for(path):
    """Gibt einen threading.Lock für genau diesen Dateipfad zurück (lazy angelegt).
    Das Meta-Lock schützt nur das Anlegen des Locks selbst, nicht den Dateizugriff."""
    with _locks_meta_lock:
        if path not in _file_locks:
            _file_locks[path] = threading.Lock()
        return _file_locks[path]

@contextmanager
def file_lock(path):
    """Kontextmanager: with file_lock(depot_file(did)): ... umschließt den
    kompletten load-modify-save-Zyklus für genau diese Datei mit einem Lock,
    der pro Dateipfad separat vergeben wird (z.B. pro Depot, nicht global).
    Zählt für das System-Status-Dashboard mit, wie oft der Lock bereits belegt
    war (war schon belegt = ein anderer Thread musste warten) — rein informativ,
    ändert nichts am Locking-Verhalten selbst."""
    lock = _lock_for(path)
    if lock.locked():
        _lock_contentions["count"] += 1
    with lock:
        yield

def depot_lock(depot_id):
    """Ein Lock pro Depot-ID für den Bestand dieses Depots. Seit der Entkopplung von
    Watchlists (Watchlists sind kein Depot-Unterobjekt mehr) deckt dieser Lock nur
    noch die Depot-eigene Bestandsdatei ab — für Watchlists siehe watchlist_lock()."""
    return file_lock(f"depot:{depot_id}")

def watchlist_lock(wl_id):
    """Analog zu depot_lock, aber pro Watchlist-ID — deckt den load-modify-save-Zyklus
    einer einzelnen, jetzt depot-unabhängigen Watchlist ab (Scheduler-Refresh vs.
    HTTP-Routen auf derselben Watchlist)."""
    return file_lock(f"wl:{wl_id}")

def parqet_token_lock(depot_id):
    """Eigener, von depot_lock() bewusst getrennter Lock nur für den Parqet-Token-Refresh.
    _try_refresh_token() kann bei einem 401 auch aus parqet_sync() heraus aufgerufen werden,
    und zwar während dort bereits depot_lock(depot_id) für den Stock-Merge gehalten wird
    (siehe /parqet/sync) — ein gemeinsamer Lock-Namensraum würde in diesem Fall deadlocken,
    da threading.Lock nicht reentrant ist. Der eigentliche Zweck: verhindert, dass zwei
    gleichzeitige Refresh-Versuche für dasselbe Depot (z.B. zwei parallele Sync-Anfragen aus
    unterschiedlichen Browser-Tabs/Geräten, oder — wie am 10.08.2026 real beobachtet — zwei
    401-getriggerte Refreshs innerhalb derselben Sync-Anfrage bei paginierten Aktivitäten)
    denselben, bei Parqet vermutlich rotierenden refresh_token doppelt verwenden — das kann
    serverseitig per Reuse-Detection zur Sperre der gesamten Token-Kette führen. Parqet-
    Refresh-Tokens sind Single-Use und verfallen erst nach 60 Tagen Inaktivität (die früher
    vermutete feste ~2h-Lebensdauer hat sich nicht bestätigt) — gerade wegen Single-Use ist
    der Lock gegen doppelte Verwendung nötig."""
    return file_lock(f"parqet-token:{depot_id}")

def _load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)

def _save_json(path, data):
    """Schreibt atomar: erst in eine eindeutige Temp-Datei im selben Verzeichnis
    (gleiche Filesystem-Partition garantiert atomares os.replace), dann fsync
    vor dem Rename. Verhindert eine kaputte/halb geschriebene JSON-Datei falls
    der Prozess mitten im Schreiben abstürzt oder neu startet."""
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            try: os.remove(tmp)
            except OSError: pass
        raise

def load_stocks(d):       return _load_json(depot_file(d), [])
def save_stocks(d, s):    _save_json(depot_file(d), s)
def load_wl_stocks(w):    return _load_json(watchlist_file(w), [])
def save_wl_stocks(w,s):  _save_json(watchlist_file(w), s)
def load_depots():        return _load_json(DEPOTS_FILE, [])
def save_depots(d):       _save_json(DEPOTS_FILE, d)   # nur noch über update_depots() aufrufen

# Rückgabewert für update_depots: fn hat nichts geändert, Datei nicht schreiben
DEPOTS_UNCHANGED = object()
_depots_tls = threading.local()

def update_depots(fn):
    """load-modify-save von depots.json unter Lock (seit v2.8.64). fn(depots) bekommt die FRISCH
    geladene Liste und ändert sie direkt (Einträge ändern, depots[:] = … zum Filtern, append).
    Rückgabe von fn wird durchgereicht; gibt fn DEPOTS_UNCHANGED zurück, wird nicht gespeichert.
    Wirft fn eine Ausnahme, wird ebenfalls nicht gespeichert.

    Vorher luden 16 Stellen die Liste, änderten ein Depot und schrieben alles zurück — zwei
    gleichzeitige Schreiber (z. B. Token-Refresh im Auto-Sync und Speichern der Depot-
    Einstellungen) überschrieben sich gegenseitig, im schlimmsten Fall mit einem bereits
    verbrauchten Parqet-Refresh-Token. Regeln für fn: kurz halten, keine Netzwerkaufrufe,
    keine Benachrichtigungen und kein verschachteltes update_depots (der Lock ist nicht
    reentrant — ein verschachtelter Aufruf bricht deshalb mit RuntimeError ab statt zu hängen).
    Lock-Reihenfolge: parqet_token_lock bzw. depot_lock → depots.json-Lock, nie umgekehrt."""
    if getattr(_depots_tls, "active", False):
        raise RuntimeError("update_depots darf nicht verschachtelt aufgerufen werden")
    with file_lock(DEPOTS_FILE):
        _depots_tls.active = True
        try:
            depots = load_depots()
            if not isinstance(depots, list): depots = []
            result = fn(depots)
            if result is not DEPOTS_UNCHANGED:
                save_depots(depots)
                return result
            return None
        finally:
            _depots_tls.active = False

def _depot_in(depots, depot_id):
    """Depot mit dieser ID aus einer (in update_depots geladenen) Liste, sonst None."""
    return next((d for d in depots if d.get("id") == depot_id), None)
def load_watchlists():    return _load_json(WATCHLISTS_FILE, [])
def save_watchlists(w):   _save_json(WATCHLISTS_FILE, w)
def load_notifications(): return _load_json(NOTIF_FILE, [])
def load_snapshots():     return _load_json(SNAPSHOTS_FILE, [])
def save_snapshots(s):    _save_json(SNAPSHOTS_FILE, s)

# Seit v2.8.29: einheitliche Wrapper auch für health/eur_rates/xetra_map (vorher
# direkte _load_json/_save_json-Aufrufe verstreut an den jeweiligen Nutzungsstellen).
def load_health():        return _load_json(HEALTH_FILE, {})
def save_health(h):       _save_json(HEALTH_FILE, h)
def load_eur_rates():     return _load_json(EUR_RATES_FILE, {})
def save_eur_rates(r):    _save_json(EUR_RATES_FILE, r)
# XETRA-Mapping (seit v2.8.54): Der Seed liegt fest im Image (backend/xetra_seed.json), der Cache in
# data/xetra_map.json enthält nur eigene und per OpenFIGI gefundene Einträge und hat Vorrang. So
# kommen neue Seed-Einträge mit einem Image-Update an, ohne den Cache der Nutzer zu überschreiben.
# Eine ältere data/xetra_map.json (damals Seed + Cache in einer Datei) bleibt gültig.
XETRA_SEED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "xetra_seed.json")
_xetra_seed_cache = None

def _load_xetra_seed():
    global _xetra_seed_cache
    if _xetra_seed_cache is None:
        try:
            seed = _load_json(XETRA_SEED_FILE, {})
            _xetra_seed_cache = seed if isinstance(seed, dict) else {}
        except Exception as e:
            log.warning(f"XETRA-Seed nicht lesbar ({XETRA_SEED_FILE}): {e}")
            _xetra_seed_cache = {}
    return _xetra_seed_cache

def load_xetra_map():
    m = dict(_load_xetra_seed())
    m.update(_load_json(XETRA_MAP_FILE, {}))
    return m

def save_xetra_map(m):
    """Speichert nur, was vom Seed abweicht (Kommentar-Schlüssel mit '_' bleiben draußen)."""
    seed = _load_xetra_seed()
    _save_json(XETRA_MAP_FILE, {k: v for k, v in m.items()
                                if not str(k).startswith("_") and seed.get(k) != v})

# ── User helpers ──────────────────────────────────────────────────
_PIN_HASH_ITERATIONS = 100_000  # PBKDF2-HMAC-SHA256 Iterationen (seit v2.8.19)

def hash_pin(pin, salt):
    """PBKDF2-HMAC-SHA256 Hash einer PIN mit gegebenem Salt (hex-String)."""
    if not pin: return None
    return hashlib.pbkdf2_hmac("sha256", str(pin).encode(),
                                bytes.fromhex(salt), _PIN_HASH_ITERATIONS).hex()

def set_user_pin(user, pin):
    """Setzt (oder löscht bei leerem/None pin) PIN-Hash + Salt eines Users im neuen Format."""
    if not pin:
        user["pin_hash"] = None
        user["pin_salt"] = None
        return
    salt = secrets.token_hex(16)
    user["pin_hash"] = hash_pin(pin, salt)
    user["pin_salt"] = salt

def verify_user_pin(user, pin):
    """Prüft eine PIN gegen den gespeicherten Hash. Erkennt zusätzlich das alte,
    unsalted SHA256-Format (kein pin_salt vorhanden, Stand vor v2.8.19) und hebt
    bei erfolgreicher Legacy-Verifikation transparent auf PBKDF2+Salt an — der User
    merkt davon nichts, muss die PIN nicht neu setzen.
    Rückgabe: (ok: bool, upgraded: bool) — bei upgraded=True muss der Aufrufer save_users() aufrufen."""
    stored = user.get("pin_hash")
    if not stored: return True, False
    salt = user.get("pin_salt")
    if salt:
        return hmac.compare_digest(hash_pin(str(pin), salt) or "", stored), False
    # Legacy-Format: reines, unsalted SHA256
    if hmac.compare_digest(hashlib.sha256(str(pin).encode()).hexdigest(), stored):
        set_user_pin(user, pin)
        return True, True
    return False, False

def load_users():  return _load_json(USERS_FILE, [])
def save_users(u): _save_json(USERS_FILE, u)

# Defaults für die (seit v2.7.21) userbezogene Wochenbericht-/Tageszusammenfassungs-Zeit.
# Die Aktivierung selbst bleibt weiterhin ausschließlich pro Depot (weekly_digest/daily_ath_digest).
_DIGEST_DAY_DEFAULT         = 6        # 0=Mo … 6=So
_DIGEST_TIME_DEFAULT        = "20:00"
_DAILY_DIGEST_TIME_DEFAULT  = "21:00"

# Nachkauf-Schwelle (🛒): Anteil der wertkleinsten Positionen, die zusätzlich zum
# Kriterium "≥20% unter ATH" als Nachkauf-Kandidat gelten. 0 bedeutet deaktiviert.
# Pro Depot einstellbar (depots.json / PUT /api/depots/<id>); Watchlists nutzen seit
# v2.8.10 immer den Default, siehe _refresh_watchlist.
# MIN/MAX begrenzen die Depot-PUT-Route und müssen mit den min/max-Attributen des
# Schiebereglers #thresholdSlider in index.html übereinstimmen.
_NACHKAUF_THRESHOLD_DEFAULT = 30
_NACHKAUF_THRESHOLD_MIN     = 0
_NACHKAUF_THRESHOLD_MAX     = 50

def depot_nachkauf_threshold(depot):
    """Nachkauf-Schwelle eines Depots; fehlt sie, gilt der Standard. 0 bleibt 0 (= deaktiviert) —
    seit v2.8.62 die einzige Stelle, die das Feld liest (der Wochenbericht machte vorher aus 0 eine 30)."""
    raw = depot.get("nachkauf_threshold")
    try:
        return int(raw) if raw is not None else _NACHKAUF_THRESHOLD_DEFAULT
    except (TypeError, ValueError):
        return _NACHKAUF_THRESHOLD_DEFAULT

def _parse_hhmm(value, fallback):
    try:
        h, m = map(int, str(value).split(":"))
        if 0 <= h <= 23 and 0 <= m <= 59: return h, m
    except Exception:
        pass
    fh, fm = map(int, fallback.split(":"))
    return fh, fm

def get_user_digest_settings(user):
    """Liefert (digest_day, digest_time, daily_digest_time) für einen User inkl. Defaults —
    Sonntag 20:00 für den Wochenbericht, 21:00 für die tägliche Depot-Zusammenfassung."""
    day  = user.get("digest_day", _DIGEST_DAY_DEFAULT)
    try: day = int(day)
    except Exception: day = _DIGEST_DAY_DEFAULT
    if not (0 <= day <= 6): day = _DIGEST_DAY_DEFAULT
    time_  = user.get("digest_time", _DIGEST_TIME_DEFAULT) or _DIGEST_TIME_DEFAULT
    dtime_ = user.get("daily_digest_time", _DAILY_DIGEST_TIME_DEFAULT) or _DAILY_DIGEST_TIME_DEFAULT
    return day, time_, dtime_

def get_depot_user(depot_id):
    for u in load_users():
        if depot_id in u.get("depots", []):
            return u
    return None

def get_watchlist_user(wl_id):
    """Analog zu get_depot_user: erster User, dessen watchlists-Liste diese
    Watchlist-ID enthält (gleiche 'erster Treffer gewinnt'-Logik wie bei Depots)."""
    for u in load_users():
        if wl_id in u.get("watchlists", []):
            return u
    return None

def resolve_notification_settings(depot_id):
    """Liefert (urls, mention, confirm) für ein Depot. Da jedes Depot immer genau
    einem Benutzer gehört (Benutzer sind jetzt Pflicht), kommen diese Werte
    ausschließlich vom zugeordneten User — kein Depot-Fallback mehr nötig.
    Die leeren Defaults greifen nur defensiv falls ein Depot wider Erwarten
    keinem Benutzer zugeordnet ist."""
    user = get_depot_user(depot_id)
    if not user:
        return [], "", False
    return (user.get("apprise_urls", []),
            user.get("notification_mention", ""),
            user.get("notification_confirm", False))

def resolve_watchlist_notification_settings(wl_id):
    """Analog zu resolve_notification_settings, aber für eine (seit der Entkopplung
    eigenständige) Watchlist statt eines Depots."""
    user = get_watchlist_user(wl_id)
    if not user:
        return [], "", False
    return (user.get("apprise_urls", []),
            user.get("notification_mention", ""),
            user.get("notification_confirm", False))

# ── Trendwechsel (Golden/Death Cross) – Benutzer-Einstellungen (seit v2.8.46) ──
_CROSS_CONFIRM_DEFAULT = 2   # Handelstage, die ein Cross bestehen muss, bevor er gemeldet wird
_CROSS_NOTIFY_WINDOW   = 5   # Meldefenster: nur Crosses mit Alter N … N+5 Handelstage (kein Burst bei Erstaktivierung)
_CROSS_DISCOUNT_DAYS   = 30  # Zusatzzeile im Discount-Alarm nur für Crosses, die höchstens so viele Kalendertage alt sind

def get_cross_prefs(user):
    """Trendwechsel-Einstellungen eines Users inkl. Defaults (Digest an, Push aus, Discount-
    Zusatzzeile an, Bestätigung nach 2 Handelstagen). Eine Einstellung gilt für Zusammenfassung,
    Push und Discount-Zeile gleichermaßen. Ohne User (defensiv) → alles aus."""
    if not user:
        return {"cross_digest": False, "cross_push": False, "cross_in_discount": False,
                "cross_confirm_days": _CROSS_CONFIRM_DEFAULT}
    try: days = int(user.get("cross_confirm_days", _CROSS_CONFIRM_DEFAULT))
    except (TypeError, ValueError): days = _CROSS_CONFIRM_DEFAULT
    if days not in (1, 2, 3): days = _CROSS_CONFIRM_DEFAULT
    return {"cross_digest":       bool(user.get("cross_digest", True)),
            "cross_push":         bool(user.get("cross_push", False)),
            "cross_in_discount":  bool(user.get("cross_in_discount", True)),
            "cross_confirm_days": days}

def _validate_cross_confirm_days(v):
    """Bestätigung 1, 2 oder 3 Handelstage; ValueError bei ungültigem Wert."""
    try: d = int(v)
    except (TypeError, ValueError): raise ValueError("Ungültige Bestätigungsdauer")
    if d not in (1, 2, 3): raise ValueError("Ungültige Bestätigungsdauer")
    return d

def load_settings():
    """Einstellungen mit Priorität: settings.json > _CFG_DEF"""
    s = {
        "refresh_interval":      _CFG_DEF["refresh_interval_seconds"],
        "notifications_enabled": True,
        "verlauf_retention_days": 60,
        "timezone":              _CFG_DEF["timezone"],
        "trading":               {
            "days":         list(_CFG_DEF["trading"]["days"]),
            "start_hour":   _CFG_DEF["trading"]["start_hour"],
            "start_minute": _CFG_DEF["trading"].get("start_minute", 0),
            "end_hour":     _CFG_DEF["trading"]["end_hour"],
            "end_minute":   _CFG_DEF["trading"].get("end_minute", 0),
        },
    }
    if os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        for key in ("notifications_enabled", "refresh_interval", "timezone", "next_refresh_ts",
                    "verlauf_retention_days"):
            if key in saved: s[key] = saved[key]
        if "trading" in saved:
            s["trading"].update(saved["trading"])
    s.pop("apprise_urls", None)
    return s

def update_settings_file(fn):
    """load-modify-save von settings.json unter Lock (seit v2.8.62). fn(raw) ändert das ROHE Dict
    aus der Datei — nur die Schlüssel, die sich wirklich ändern sollen. Vorher schrieb save_settings()
    das Ergebnis von load_settings() zurück: das enthält nur bekannte Schlüssel, die Migrations-Marker
    (_migrated_*) gingen bei jedem Auto-Refresh verloren, und Scheduler (next_refresh_ts) und
    Einstellungs-Dialog konnten sich gegenseitig Änderungen überschreiben."""
    with file_lock(SETTINGS_FILE):
        raw = _load_json(SETTINGS_FILE, {})
        if not isinstance(raw, dict): raw = {}
        fn(raw)
        _save_json(SETTINGS_FILE, raw)
    _app_tz_cache["tz"] = None

def save_notifications(n): _save_json(NOTIF_FILE, n)

def add_log(etype, title, body, success=True, depot_id=None, watchlist_id=None, user_id=None, user_name=None, kind=None,
            extra=None):
    entry = {"time": _now().strftime("%d.%m.%Y %H:%M:%S"),
             "type": etype, "title": title, "body": body, "success": success}
    if kind:
        entry["kind"] = kind
    if extra:
        entry.update(extra)   # strukturierte Zusatzfelder (z.B. cross_type/cross_age beim Trendwechsel)
    if depot_id:
        entry["depot_id"] = depot_id
        user = get_depot_user(depot_id)
        if user:
            entry["user_id"]   = user["id"]
            entry["user_name"] = user.get("name", "")
    elif watchlist_id:
        # Watchlists sind entkoppelt und haben kein Depot mehr — Alarme dieser Art
        # tauchen daher bewusst nicht in einer Depot-bezogenen Tages-/Wochenzusammenfassung
        # auf, User-Zuordnung fürs Verlauf-Filter (nach Benutzer) bleibt aber erhalten.
        entry["watchlist_id"] = watchlist_id
        user = get_watchlist_user(watchlist_id)
        if user:
            entry["user_id"]   = user["id"]
            entry["user_name"] = user.get("name", "")
    elif user_id:
        # Für user-weite Log-Einträge ohne einzelnen Depot-/Watchlist-Bezug (z.B. die
        # gebündelte Watchlist-Tageszusammenfassung über mehrere Watchlists hinweg).
        entry["user_id"] = user_id
        if user_name:
            entry["user_name"] = user_name
    # Lock um load-append-save (seit v2.8.62): Scheduler und Requests schreiben parallel, ohne Lock
    # gingen Einträge verloren (der zweite Save überschrieb den ersten). Die User-Auflösung oben
    # läuft bewusst vorher, damit der Lock nur kurz gehalten wird.
    with file_lock(NOTIF_FILE):
        n = load_notifications()
        n.append(entry)
        save_notifications(n)

def get_depot(depot_id):
    """Hilfsfunktion: Gibt Depot-Dict zurück oder None."""
    return next((d for d in load_depots() if d["id"] == depot_id), None)

def get_watchlist(wl_id):
    """Hilfsfunktion: Gibt Watchlist-Dict zurück oder None."""
    return next((w for w in load_watchlists() if w["id"] == wl_id), None)

# Existenzprüfung für IDs aus Requests (seit v2.8.62): load_stocks()/save_stocks() und die Watchlist-
# Pendants legen für JEDE ID eine Datei an (z. B. "null" → depot_null.json). Schreibende Routen prüfen
# deshalb vorab, ob Depot bzw. Watchlist existieren; Nicht-Strings (z. B. Zahl im JSON-Body) gelten
# als unbekannt statt in _safe() einen 500er auszulösen. Nur zur Prüfung — wer danach depots.json
# speichert, lädt frisch (siehe get_depot-Antipattern).
def existing_depot(depot_id):
    return get_depot(depot_id) if isinstance(depot_id, str) and depot_id else None

def existing_watchlist(wl_id):
    return get_watchlist(wl_id) if isinstance(wl_id, str) and wl_id else None

def _name_key(name):
    """Vergleichsschlüssel für Benutzernamen (getrimmt, ohne Groß-/Kleinschreibung)."""
    return str(name or "").strip().lower()

def users_by_name(name, users=None):
    """Alle Benutzer mit diesem Namen (Vergleich über _name_key). Seit v2.8.63 sind Namen beim
    Anlegen/Umbenennen eindeutig; Altbestände mit doppelten Namen liefern hier mehrere Treffer."""
    key = _name_key(name)
    if not key: return []
    return [u for u in (users if users is not None else load_users()) if _name_key(u.get("name")) == key]

def _name_taken(name, users, except_id=None):
    key = _name_key(name)
    return bool(key) and any(_name_key(u.get("name")) == key and u.get("id") != except_id for u in users)

def is_admin_user(user):
    """Admin-Status wird zur Laufzeit aus der ADMIN_USERS-Env-Variable berechnet (Match über
    den Benutzernamen, konsistent mit RESET_PIN_USER/DELETE_USER) — bewusst kein persistiertes
    Feld in users.json, damit keine Migration nötig ist und der Status sich rein deklarativ
    über docker-compose.yml steuern lässt. Kehrseite: wird ein Admin-User umbenannt, muss
    die Env-Variable nachgezogen werden, sonst verliert er die Admin-Rechte. Ist der Name nicht
    eindeutig (Altbestand vor v2.8.63), gilt keiner der Namensvettern als Admin — sonst wären
    beide Admin; warn_duplicate_user_names() meldet das beim Start."""
    if not user: return False
    key = _name_key(user.get("name"))
    return key in ADMIN_USER_NAMES and len(users_by_name(key)) == 1

def is_admin_id(user_id):
    """Wie is_admin_user, aber über die User-ID (für Request-Parameter)."""
    if not user_id: return False
    return is_admin_user(next((u for u in load_users() if u["id"] == user_id), None))

def gen_id(name):
    return f"{re.sub(r'[^a-z0-9]', '_', name.lower())[:20].strip('_')}_{int(time_mod.time())}"

# ── Migration ─────────────────────────────────────────────────────
def reset_pin_from_env():
    """Setzt den PIN eines Users zurück wenn RESET_PIN_USER gesetzt ist."""
    reset_name = os.environ.get("RESET_PIN_USER", "").strip()
    if not reset_name: return
    users   = load_users()
    matches = users_by_name(reset_name, users)
    if not matches:
        log.warning(f"RESET_PIN_USER: User '{reset_name}' nicht gefunden"); return
    if len(matches) > 1:
        log.error(f"RESET_PIN_USER: Name '{reset_name}' ist nicht eindeutig ({len(matches)} Benutzer) — "
                  "nichts geändert. Bitte einen der Benutzer umbenennen."); return
    u = matches[0]
    u["pin_hash"] = None
    u["pin_salt"] = None
    save_users(users)
    log.info(f"PIN für User '{u['name']}' via RESET_PIN_USER zurückgesetzt")

def _delete_user(target, users):
    """Gemeinsame Löschlogik für den DELETE_USER-Env-Mechanismus und die Admin-Route
    (DELETE /api/users/<id>), damit beide Wege nicht auseinanderdriften: entfernt den User
    aus users.json und löscht Depots + Watchlists (inkl. Stock-Dateien), die ausschließlich
    ihm zugeordnet waren; mit anderen Usern geteilte bleiben erhalten. Entfernt außerdem
    seine beiden Digest-Scheduler-Jobs. Der Aufrufer prüft vorab, dass mindestens ein
    Benutzer verbleibt. Gibt (gelöschte Depot-Namen, gelöschte Watchlist-Namen) zurück."""
    target_depots     = set(target.get("depots", []))
    target_watchlists = set(target.get("watchlists", []))
    remaining_users = [u for u in users if u["id"] != target["id"]]
    # Depots/Watchlists die anderen Usern gehören — nicht löschen
    shared_depots     = {did for u in remaining_users for did in u.get("depots", [])}
    shared_watchlists = {wid for u in remaining_users for wid in u.get("watchlists", [])}
    exclusive_depots     = target_depots - shared_depots
    exclusive_watchlists = target_watchlists - shared_watchlists
    # Exklusive Depots löschen
    deleted_depot_names = []
    def _drop_exclusive(depots):
        for did in exclusive_depots:
            depot = _depot_in(depots, did)
            if not depot: continue
            deleted_depot_names.append(depot.get("name", did))
        depots[:] = [d for d in depots if d["id"] not in exclusive_depots]
    update_depots(_drop_exclusive)
    for did in exclusive_depots:
        if os.path.exists(depot_file(did)): os.remove(depot_file(did))
    for nm in deleted_depot_names:
        log.info(f"Depot '{nm}' gelöscht (war exklusiv für '{target['name']}')")
    # Exklusive Watchlists löschen (analog zu Depots eigenständig)
    deleted_wl_names = []
    watchlists = load_watchlists()
    for wid in exclusive_watchlists:
        wl = next((w for w in watchlists if w["id"] == wid), None)
        if not wl: continue
        if os.path.exists(watchlist_file(wid)): os.remove(watchlist_file(wid))
        deleted_wl_names.append(wl.get("name", wid))
        log.info(f"Watchlist '{wl.get('name', wid)}' gelöscht (war exklusiv für '{target['name']}')")
    save_watchlists([w for w in watchlists if w["id"] not in exclusive_watchlists])
    save_users(remaining_users)
    unschedule_user_digest_jobs(target["id"])
    return deleted_depot_names, deleted_wl_names

def delete_user_from_env():
    """Löscht einen User (und seine exklusiven Depots + Watchlists) wenn DELETE_USER gesetzt ist."""
    del_name = os.environ.get("DELETE_USER", "").strip()
    if not del_name: return
    users   = load_users()
    matches = users_by_name(del_name, users)
    if not matches:
        log.warning(f"DELETE_USER: User '{del_name}' nicht gefunden"); return
    if len(matches) > 1:
        log.error(f"DELETE_USER: Name '{del_name}' ist nicht eindeutig ({len(matches)} Benutzer) — "
                  "nichts gelöscht. Bitte einen der Benutzer vorher umbenennen."); return
    target = matches[0]
    if len(users) <= 1:
        # Prüfung bewusst VOR der Löschung — sonst wären die Depot-/Watchlist-Dateien
        # beim Abbruch bereits entfernt, obwohl der User bestehen bleibt.
        log.error("DELETE_USER: Abgebrochen — würde alle Benutzer löschen. Mindestens ein Benutzer muss verbleiben.")
        return
    deleted_depots, deleted_wls = _delete_user(target, users)
    log.info(f"User '{target['name']}' via DELETE_USER gelöscht ({len(deleted_depots)} Depot(s), {len(deleted_wls)} Watchlist(s) entfernt)")

def warn_duplicate_user_names():
    """Meldet beim Start Benutzernamen, die mehrfach vorkommen (Altbestand vor v2.8.63) — für sie
    greifen ADMIN_USERS, RESET_PIN_USER und DELETE_USER nicht, bis einer umbenannt ist."""
    counts = Counter(_name_key(u.get("name")) for u in load_users() if _name_key(u.get("name")))
    for key, n in counts.items():
        if n > 1:
            log.warning(f"Benutzername '{key}' ist {n}× vergeben — ADMIN_USERS/RESET_PIN_USER/DELETE_USER "
                        "wirken für diesen Namen nicht. Bitte einen der Benutzer umbenennen.")

def warn_if_admin_config_off():
    """Startup-Hinweis zur ADMIN_USERS-Konfiguration: ohne die Variable gibt es keine Admins —
    dann sieht jeder Benutzer im Verlauf nur eigene Einträge und niemand kann Benutzer
    anlegen oder über die UI löschen. Warnt außerdem bei Namen, die keinem User entsprechen."""
    users = load_users()
    if not ADMIN_USER_NAMES:
        if users:
            log.warning("ADMIN_USERS ist nicht gesetzt: kein Benutzer hat Admin-Rechte — "
                        "neue Benutzer können nicht angelegt und bestehende nicht über die UI gelöscht werden.")
        return
    known = {u.get("name", "").strip().lower() for u in users}
    for name in sorted(ADMIN_USER_NAMES - known):
        log.warning(f"ADMIN_USERS: '{name}' entspricht keinem vorhandenen Benutzer")

def migrate_if_needed():
    """Stellt sicher dass splits.json existiert. Migriert außerdem einmalig die bisherigen
    globalen Wochenbericht-Einstellungen (digest_day/digest_time aus settings.json) auf alle
    bestehenden User (seit v2.7.21 sind Wochentag/Uhrzeit userbezogen). Ein Marker in
    settings.json verhindert, dass diese Migration bei späteren Neustarts spätere manuelle
    User-Änderungen überschreibt."""
    if not os.path.exists(SPLITS_FILE):
        load_splits()

    if os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    else:
        raw = {}

    if not raw.get("_migrated_user_digest_settings", False):
        legacy_day  = raw.get("digest_day",  _DIGEST_DAY_DEFAULT)
        legacy_time = raw.get("digest_time", _DIGEST_TIME_DEFAULT)
        users = load_users()
        changed = False
        for u in users:
            if "digest_day" not in u:
                u["digest_day"] = legacy_day
                changed = True
            if "digest_time" not in u:
                u["digest_time"] = legacy_time
                changed = True
            if "daily_digest_time" not in u:
                u["daily_digest_time"] = _DAILY_DIGEST_TIME_DEFAULT
                changed = True
        if changed:
            save_users(users)
            log.info("Migration: Wochenbericht-Tag/-Zeit von settings.json auf bestehende User übertragen")

        raw.pop("digest_enabled", None)
        raw.pop("digest_day", None)
        raw.pop("digest_time", None)
        raw["_migrated_user_digest_settings"] = True
        _save_json(SETTINGS_FILE, raw)

    if not raw.get("_migrated_standalone_watchlists", False):
        # Watchlists waren bis v2.7.x/v2.12.x Unterobjekte eines Depots
        # (depot["watchlists"]) mit Datei-Naming wl_<depot>_<wl>.json. Seit der
        # Entkopplung sind sie ein eigenständiges Top-Level-Objekt (watchlists.json,
        # wl_<id>.json) mit direkter User-Zuordnung analog zu Depots. Diese Migration
        # läuft einmalig: bestehende Watchlists werden übernommen, ihre Stock-Dateien
        # umbenannt, und sie erben die Nutzer-Zuordnung ihres bisherigen Eltern-Depots.
        watchlists = load_watchlists()
        users      = load_users()
        def _migrate(depots):
            any_migrated = False
            for depot in depots:
                old_wls = depot.pop("watchlists", None)
                if not old_wls:
                    continue
                owning_user = get_depot_user(depot["id"])
                for wl in old_wls:
                    wl_id    = wl["id"]
                    old_file = os.path.join(DATA_DIR, f"wl_{_safe(depot['id'])}_{_safe(wl_id)}.json")
                    new_file = watchlist_file(wl_id)
                    if os.path.exists(old_file) and not os.path.exists(new_file):
                        os.rename(old_file, new_file)
                    watchlists.append({"id": wl_id, "name": wl["name"]})
                    if owning_user:
                        for u in users:
                            if u["id"] == owning_user["id"]:
                                u.setdefault("watchlists", []).append(wl_id)
                    any_migrated = True
            return True if any_migrated else DEPOTS_UNCHANGED
        any_migrated = bool(update_depots(_migrate))
        if any_migrated:
            save_watchlists(watchlists)
            save_users(users)
            log.info("Migration: bestehende Watchlists von depots.json in eigenständige watchlists.json überführt")
        raw["_migrated_standalone_watchlists"] = True
        _save_json(SETTINGS_FILE, raw)

# ── Discount / Notification logic ─────────────────────────────────
def get_block(d):            return 0 if d < 20 else int(d / 10) * 10
def get_multiplier(d):       return 3 if d >= 60 else (2 if d >= 40 else 1)
def initial_block(cur, ath): return 0 if ath <= 0 else get_block((ath - cur) / ath * 100)

def build_alert_html(stock, label, new_cur, new_ath, d, cb, lp, buy_budget=None,
                     multiplier=1, is_nachkauf=False, is_sector_gap=False, cross_line=""):
    """Baut eine HTML-Version des Discount-Block-Alarms für E-Mail-Versand (analog zum Wochenbericht)."""
    nk_badge = ('<span style="display:inline-block;padding:2px 8px;background:#fef3c7;'
                'color:#92400e;border-radius:4px;font-size:11px;font-weight:600;margin-left:6px">'
                '🛒 Nachkauf-Kandidat</span>') if is_nachkauf else ""
    gap_badge = ('<span style="display:inline-block;padding:2px 8px;background:#e0e7ff;'
                 'color:#3730a3;border-radius:4px;font-size:11px;font-weight:600;margin-left:6px">'
                 '⚖️ Sektor unterrepräsentiert</span>') if is_sector_gap else ""
    cross_badge = ('<span style="display:inline-block;padding:2px 8px;background:#dbeafe;'
                   f'color:#1e40af;border-radius:4px;font-size:11px;font-weight:600;margin-left:6px">{_h(cross_line)}</span>') if cross_line else ""

    buy_html = ""
    if buy_budget:
        qty = calc_buy_quantity(buy_budget, multiplier, new_cur)
        if qty:
            eff_budget = buy_budget * multiplier
            cost       = round(qty * new_cur, 2)
            buy_html = (f'<tr><td style="padding:4px 8px;color:#64748b">Kaufempfehlung</td>'
                        f'<td style="padding:4px 8px;font-weight:600;color:#22c55e">'
                        f'{qty} Stk. (~{cost:.2f} € / Budget {multiplier}×{buy_budget:.0f}={eff_budget:.0f} €)</td></tr>')

    link_html = _app_link_html()

    return f"""<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:600px;margin:0 auto;padding:20px;color:#1e293b">
    <div style="background:#ef4444;color:#fff;padding:16px 20px;border-radius:10px 10px 0 0">
      <h2 style="margin:0;font-size:18px">📉 Discount-Block-Alarm — {_h(label)}</h2>
      <div style="opacity:.85;font-size:13px;margin-top:4px">-{cb}%-Block erreicht</div>
    </div>
    <div style="background:#fff;border:1px solid #e2e8f0;border-top:none;padding:20px;border-radius:0 0 10px 10px">
      <h3 style="margin:0 0 4px">{_h(stock.get('name'))} <span style="color:#94a3b8;font-weight:400;font-size:13px">({_h(stock.get('ticker'))})</span>{nk_badge}{gap_badge}{cross_badge}</h3>
      <table style="width:100%;border-collapse:collapse;margin-top:12px">
        <tr><td style="padding:4px 8px;color:#64748b">Aktueller Kurs</td><td style="padding:4px 8px;font-weight:600">{new_cur:.2f} €</td></tr>
        <tr style="background:#f9fafb"><td style="padding:4px 8px;color:#64748b">ATH</td><td style="padding:4px 8px;font-weight:600">{new_ath:.2f} €</td></tr>
        <tr><td style="padding:4px 8px;color:#64748b">Abstand</td><td style="padding:4px 8px;font-weight:600;color:#ef4444">-{d:.1f}%</td></tr>
        <tr style="background:#f9fafb"><td style="padding:4px 8px;color:#64748b">-{cb}%-Level bei</td><td style="padding:4px 8px;font-weight:600">{lp:.2f} €</td></tr>
        {buy_html}
        <tr><td style="padding:4px 8px;color:#64748b">Kursstand</td><td style="padding:4px 8px;color:#94a3b8;font-size:12px">{_h(stock.get('market_time') or '—')}</td></tr>
      </table>
      {link_html}
    </div>
    <p style="font-size:11px;color:#94a3b8;text-align:center;margin-top:12px">Gesendet von DepotRadar</p>
    </body></html>"""

def check_and_notify(stock, new_cur, new_ath, label="", urls=None, buy_budget=None, is_nachkauf=False, mention="", confirm=False, depot_id=None, watchlist_id=None, is_sector_gap=False, cross_line=""):
    if new_ath <= 0: return stock.get("last_notified_block", 0)
    d  = (new_ath - new_cur) / new_ath * 100
    cb = get_block(d)
    lb = stock.get("last_notified_block", cb)
    pending_key  = f"pending_notify_{cb}"
    # Existiert ein ausstehendes Flag für ein Level <= cb? (z.B. -20% pending, jetzt -33%)
    has_pending  = any(stock.get(f"pending_notify_{lvl}") for lvl in [20, 30, 40, 50, 60, 70, 80, 90] if lvl <= cb)
    if cb > lb and cb >= 20:
        if confirm and not has_pending:
            # Erst-Unterschreitung: Flag setzen, Verlauf-Eintrag, noch nicht senden
            stock[pending_key] = True
            pct_dist = round((new_ath - new_cur) / new_ath * 100, 1)
            add_log("pending_notify",
                    f"[{label}]: {stock['name']} (-{cb}%-Level)",
                    f"Kurs: {new_cur:.2f} EUR | ATH: {new_ath:.2f} EUR | Abstand: -{pct_dist}%\nBest\u00e4tigung beim n\u00e4chsten Refresh erwartet.",
                    success=True, depot_id=depot_id, watchlist_id=watchlist_id)
            return lb  # last_notified_block noch nicht erhöhen
        lp         = round(new_ath * (1 - cb / 100), 2)
        link       = f"\n\n{APP_URL}" if APP_URL else ""
        multiplier = get_multiplier(cb)
        nk_icon    = "🛒 " if is_nachkauf else ""
        gap_icon   = "⚖️ " if is_sector_gap else ""
        # 📉 statt 'ATH-Alarm [label]:' — kürzer erfassbar; Bestand/Beobachtung-Label
        # steht stattdessen als erste Body-Zeile (siehe unten), da es je nach Depot/
        # Watchlist unterschiedlich lang ist und im Titel nur ablenkt.
        title      = f"📉 {nk_icon}{gap_icon}{stock['name']} ({stock['ticker']}) -{cb}%-Block"
        # Kaufempfehlung wenn Budget definiert
        buy_line = ""
        if buy_budget:
            qty = calc_buy_quantity(buy_budget, multiplier, new_cur)
            if qty:
                eff_budget = buy_budget * multiplier
                cost       = round(qty * new_cur, 2)
                buy_line   = (f"\nKaufempfehlung:  {qty} Stk. "
                              f"(~{cost:.2f} EUR / Budget {multiplier}×{buy_budget:.0f}={eff_budget:.0f} EUR)")
        # Body startet mit dem Bestand/Beobachtung-Label (ersetzt die frühere Dopplung
        # von Name/Ticker im Titel), danach optionale Kennzeichen-Zeilen, dann Kennzahlen.
        extra_lines = [label] if label else []
        if is_nachkauf:
            extra_lines.append("🛒 Nachkauf-Kandidat")
        if is_sector_gap:
            extra_lines.append("⚖️ Sektor unterrepräsentiert")
        if cross_line:
            extra_lines.append(cross_line)
        extra_block = ("\n".join(extra_lines) + "\n\n") if extra_lines else ""
        body = (f"{extra_block}"
                f"Aktueller Kurs:  {new_cur:.2f} EUR\n"
                f"ATH:             {new_ath:.2f} EUR\n"
                f"Abstand:         -{d:.1f}%{buy_line}\n"
                f"-{cb}%-Level:    {lp:.2f} EUR\n"
                f"Kursstand:       {stock.get('market_time', '—')}{link}")
        html_body = build_alert_html(stock, label, new_cur, new_ath, d, cb, lp,
                                     buy_budget=buy_budget, multiplier=multiplier, is_nachkauf=is_nachkauf,
                                     is_sector_gap=is_sector_gap, cross_line=cross_line)
        send_apprise(title, body, urls or [], mention=mention, html_body=html_body,
                     depot_id=depot_id, watchlist_id=watchlist_id, kind="discount")
        # Bestätigung abgeschlossen — alle Flags <= cb löschen + Verlauf-Eintrag
        cleared = [lvl for lvl in [20, 30, 40, 50, 60, 70, 80, 90] if lvl <= cb and stock.pop(f"pending_notify_{lvl}", None)]
        if cleared:
            pct_dist = round(d, 1)
            skipped  = [lvl for lvl in cleared if lvl != cb]
            skip_note = (f"\n(Übersprungene Level ohne separate Meldung: "
                         f"{', '.join(f'-{l}%' for l in skipped)})") if skipped else ""
            add_log("pending_confirmed",
                    f"[{label}]: {stock['name']} (-{cb}%-Level)",
                    f"Kurs: {new_cur:.2f} EUR | ATH: {new_ath:.2f} EUR | Abstand: -{pct_dist}%\n"
                    f"Benachrichtigung wurde gesendet.{skip_note}",
                    success=True, depot_id=depot_id, watchlist_id=watchlist_id)
        return cb
    elif cb < lb:
        # Kurs hat sich erholt — alle pending flags löschen
        cancelled = [lvl for lvl in [20, 30, 40, 50, 60, 70, 80, 90] if stock.pop(f"pending_notify_{lvl}", None)]
        if cancelled:
            lvl_str = ", ".join(f"-{lvl}%" for lvl in cancelled)
            add_log("pending_notify",
                    f"↩ Bestätigung abgebrochen [{label}]: {stock['name']}",
                    f"Kurs hat sich erholt — ausstehende Level ({lvl_str}) wurden nicht bestätigt.\n"
                    f"Kurs: {new_cur:.2f} EUR | ATH: {new_ath:.2f} EUR",
                    success=True, depot_id=depot_id, watchlist_id=watchlist_id)
        return cb
    # Ausstehende Flags für Level oberhalb des aktuellen cb bereinigen
    # Tritt auf wenn cb == lb (kein neues Level) aber Kurs zwischenzeitlich über das
    # pending-Level gestiegen ist — Bestätigung wurde nie abgeschlossen.
    cleared_pending = [lvl for lvl in [20, 30, 40, 50, 60, 70, 80, 90]
                       if lvl > cb and stock.pop(f"pending_notify_{lvl}", None)]
    if cleared_pending:
        lvl_str = ", ".join(f"-{lvl}%" for lvl in cleared_pending)
        ath_dist = (new_ath - new_cur) / new_ath * 100 if new_ath else 0
        add_log("pending_notify",
                f"↩ Nicht bestätigt [{label}]: {stock['name']}",
                f"Kurs hat sich vor der Bestätigung erholt — Level ({lvl_str}) nicht bestätigt.\n"
                f"Kurs: {new_cur:.2f} EUR | ATH: {new_ath:.2f} EUR | Abstand: -{ath_dist:.1f}%",
                success=True, depot_id=depot_id, watchlist_id=watchlist_id)
    return lb

# ── Yahoo Finance ─────────────────────────────────────────────────
YH = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
    "Accept": "application/json",
}

_STATIC_EUR_FALLBACK = {"USD":0.92,"GBP":1.17,"CHF":1.05,"JPY":0.0062,
                        "CAD":0.68,"AUD":0.60,"DKK":0.134,"HKD":0.118}

# ── Firmeninfo (Kurzbeschreibung fürs Aktien-Detail-Modal) ─────────
# Ursprünglich über Yahoo quoteSummary/assetProfile geplant — verworfen, da Yahoo dafür seit
# einem Cookie/Crumb-Auth-Umbau einen echten GDPR-Consent-Cookie-Flow (guce.yahoo.com) verlangt,
# der aus Docker/EU-Umgebungen nicht zuverlässig automatisierbar ist (getestet: "Invalid Cookie"
# selbst mit Cookies von finance.yahoo.com bzw. dem funktionierenden chart-Endpoint). Stattdessen
# Wikipedia-REST-API: kein Auth nötig, stabiler, liefert auf Deutsch (Fallback Englisch).
# Wikimedia verlangt einen User-Agent, der die Anwendung benennt und eine Kontaktadresse/URL enthält;
# vorgetäuschte Browser-Kennungen (wie YH) werden bei automatischen Abrufen blockiert bzw. gedrosselt.
WIKI_HEADERS = {
    "User-Agent": f"DepotRadar/{VERSION} (https://github.com/ckbaxter/DepotRadar) python-requests/{requests.__version__}",
    "Accept": "application/json",
}
_company_info_cache = {}   # {name: (summary_or_None, timestamp)} — Cache-Key ist der Firmenname
COMPANY_INFO_TTL     = 24 * 3600  # 24h — Kurzbeschreibungen ändern sich praktisch nie

# ── ETF-Vergleichshistorie (Portfolio-Verlauf-Chart, seit v2.8.32) ─
# Tagesschlusskurse für Vergleichs-ETFs (MSCI World/S&P 500/DAX etc.) über denselben
# auth-freien chart-Endpoint wie fetch_performance. In-Memory-Cache pro Ticker, TTL 24h —
# historische Schlusskurse ändern sich außer dem aktuellsten Handelstag nicht mehr.
_etf_history_cache = {}   # {ticker: (data_or_None, timestamp)} — data = [{"date":..,"close":..}, ...]
ETF_HISTORY_TTL     = 24 * 3600

# Obergrenze der On-Demand-Caches (ETF-/Kursverlauf, Firmeninfo) — seit v2.8.63; vorher wuchsen sie
# mit jedem abgefragten Ticker bzw. Namen unbegrenzt. Beim Überlauf fallen die ältesten Einträge.
_MEM_CACHE_MAX   = 300
_mem_cache_lock  = threading.Lock()

def _cache_store(cache, key, value, limit=_MEM_CACHE_MAX):
    with _mem_cache_lock:
        cache[key] = (value, time_mod.time())
        excess = len(cache) - limit
        if excess > 0:
            for k, _ in sorted(cache.items(), key=lambda kv: kv[1][1])[:excess]:
                cache.pop(k, None)

def fetch_etf_history(ticker):
    """Tagesschlusskurse für einen ETF-Ticker (5 Jahre, wie fetch_performance) — reine
    Rohkurse in der jeweiligen Handelswährung, KEINE EUR-Umrechnung hier (die Vergleichslinien
    im Frontend werden ohnehin auf % seit Periodenbeginn normiert, ein Wechselkursoffset würde
    sich dabei herauskürzen; die empfohlenen Default-ETFs sind zudem EUR-notiert an der XETRA)."""
    cached = _etf_history_cache.get(ticker)
    if cached and (time_mod.time() - cached[1]) < ETF_HISTORY_TTL:
        return cached[0]
    data = None
    try:
        enc = urlquote(ticker)
        url = f"https://query2.finance.yahoo.com/v8/finance/chart/{enc}?range=5y&interval=1d&includePrePost=false"
        r   = requests.get(url, headers=YH, timeout=10); r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        tss    = res.get("timestamp", [])
        closes = res["indicators"]["quote"][0].get("close", [])
        tz     = _app_tz()
        data = []
        for ts, c in zip(tss, closes):
            if c is None: continue
            d = datetime.fromtimestamp(int(ts), tz=tz).strftime("%Y-%m-%d")
            data.append({"date": d, "close": round(float(c), 4)})
    except Exception as e:
        log.warning(f"ETF-Historie '{ticker}': {e}")
    _cache_store(_etf_history_cache, ticker, data)
    return data

# ── Kursverlauf einer einzelnen Aktie (Aktien-Detail-Modal, seit v2.8.44) ──
# Gleicher auth-freier chart-Endpoint und gleiche 5-Jahres-Tagesdaten wie fetch_etf_history, aber
# mit GBp→GBP-Normalisierung und der Handelswährung im Ergebnis: das Frontend zeigt den Verlauf
# bewusst in Originalwährung (keine historische EUR-Umrechnung verfügbar, ein Umrechnen mit dem
# aktuellen Kurs würde den Verlauf verzerren). Eigener In-Memory-Cache, TTL 24h.
_stock_history_cache = {}   # {ticker: (result_or_None, timestamp)} — result = {"currency":..,"data":[..]}
STOCK_HISTORY_TTL     = 24 * 3600

def fetch_stock_history(ticker):
    cached = _stock_history_cache.get(ticker)
    if cached and (time_mod.time() - cached[1]) < STOCK_HISTORY_TTL:
        return cached[0]
    result = None
    try:
        enc = urlquote(ticker)
        url = f"https://query2.finance.yahoo.com/v8/finance/chart/{enc}?range=5y&interval=1d&includePrePost=false"
        r   = requests.get(url, headers=YH, timeout=10); r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        chart_currency = res.get("meta", {}).get("currency", "") or ""
        divisor  = 100.0 if chart_currency == "GBp" else 1.0
        currency = "GBP" if chart_currency == "GBp" else chart_currency
        tss    = res.get("timestamp", [])
        closes = res["indicators"]["quote"][0].get("close", [])
        tz     = _app_tz()
        data = []
        for ts, c in zip(tss, closes):
            if c is None: continue
            d = datetime.fromtimestamp(int(ts), tz=tz).strftime("%Y-%m-%d")
            data.append({"date": d, "close": round(float(c) / divisor, 4)})
        if data:
            result = {"currency": currency, "data": data}
    except Exception as e:
        log.warning(f"Kursverlauf '{ticker}': {e}")
    _cache_store(_stock_history_cache, ticker, result)
    return result

def fetch_company_info(name):
    """Kurze Unternehmensbeschreibung von Wikipedia (zuerst DE, dann EN als Fallback), on-demand
    beim Öffnen des Aktien-Detail-Modals. Sucht per Volltextsuche (list=search) nach dem
    Firmennamen, holt dann den Extract-Text über die REST-Summary-API. Volltextsuche statt
    opensearch (Titel-Präfix-Match), weil Aktiennamen oft Rechtsform-Suffixe tragen ("Apple Inc.",
    "Amazon.com, Inc.", "NVIDIA Corporation") und Wikipedia-Artikel meist ohne diese Suffixe heißen
    ("Apple", "Amazon (Unternehmen)", "Nvidia") — ein reiner Präfix-Match schlägt dann fehl,
    Volltextsuche findet den Artikel trotzdem über die Relevanz-Wertung. Disambiguation-Seiten
    (Mehrdeutigkeit) und Firmen ohne Wikipedia-Artikel liefern None — Frontend zeigt dafür
    einen Hinweistext. Ergebnisse (auch "kein Artikel") werden 24h gecacht, Abruffehler nicht."""
    cached = _company_info_cache.get(name)
    if cached and (time_mod.time() - cached[1]) < COMPANY_INFO_TTL:
        return cached[0]
    summary = None
    failed  = False
    for lang in ("de", "en"):
        try:
            search_url = (f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search"
                          f"&srsearch={urlquote(name)}&srlimit=1&format=json")
            r = requests.get(search_url, headers=WIKI_HEADERS, timeout=10); r.raise_for_status()
            hits = r.json().get("query", {}).get("search") or []
            if not hits: continue
            title = hits[0]["title"]
            sum_url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{urlquote(title)}"
            r2 = requests.get(sum_url, headers=WIKI_HEADERS, timeout=10); r2.raise_for_status()
            j = r2.json()
            if j.get("type") == "disambiguation": continue
            if j.get("extract"):
                summary = j["extract"]
                break
        except Exception as e:
            failed = True
            log.warning(f"Wikipedia-Info für '{name}' ({lang}) nicht abrufbar: {e}")
    # Abruffehler nicht cachen — sonst bliebe die Beschreibung nach einer kurzen Störung 24h leer
    if summary or not failed:
        _cache_store(_company_info_cache, name, summary)
    return summary


# In-Memory-Cache der EUR-Kurse (seit v2.8.63): Frankfurter aktualisiert nur einmal täglich,
# deshalb genügt ein Abruf pro Währung und Stunde statt einer Anfrage pro Aktie bzw. Aktivität.
# Nach einem Fehlschlag wird die Quelle für _EUR_RATE_RETRY_S nicht erneut gefragt.
_EUR_RATE_TTL_S     = 3600
_EUR_RATE_RETRY_S   = 300
_EUR_RATE_URL       = "https://api.frankfurter.dev/v1/latest?base={cur}&symbols=EUR"
_eur_rate_mem       = {}   # currency -> (rate, monotonic_ts)
_eur_rate_fail_ts   = {}   # currency -> monotonic_ts des letzten Fehlschlags
_eur_rate_lock      = threading.Lock()

def _eur_rate_fallback(currency):
    """Kurs ohne API: zuerst eur_rates.json, dann statischer Fallback."""
    cache = load_eur_rates()
    if currency in cache:
        return cache[currency]
    fallback = _STATIC_EUR_FALLBACK.get(currency, 0.92)
    log.warning(f"Frankfurter API nicht erreichbar, kein Cache — statischer Fallback für {currency}: {fallback}")
    return fallback

def get_eur_rate(currency):
    """Gibt EUR-Umrechnungskurs zurück. Normalisiert GBp → GBP automatisch.
    Kurse werden eine Stunde im Speicher gehalten; eur_rates.json wird nur bei
    geändertem Kurs geschrieben. Bei API-Ausfall: zuerst gecachter Kurs aus
    eur_rates.json, dann statischer Fallback."""
    if currency == "EUR": return 1.0
    if currency == "GBp": currency = "GBP"
    currency = str(currency or "").upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        return _STATIC_EUR_FALLBACK.get(currency, 0.92)
    now = time_mod.monotonic()
    with _eur_rate_lock:
        hit = _eur_rate_mem.get(currency)
        if hit and now - hit[1] < _EUR_RATE_TTL_S:
            return hit[0]
        failed_recently = now - _eur_rate_fail_ts.get(currency, -1e9) < _EUR_RATE_RETRY_S
    if failed_recently:
        return hit[0] if hit else _eur_rate_fallback(currency)
    _t0 = time_mod.monotonic()
    try:
        r    = requests.get(_EUR_RATE_URL.format(cur=currency), timeout=8)
        r.raise_for_status()
        rate = float(r.json()["rates"]["EUR"])
        _track_source_call("frankfurter", (time_mod.monotonic() - _t0) * 1000)
    except Exception as e:
        _track_source_call("frankfurter", (time_mod.monotonic() - _t0) * 1000, error=e)
        with _eur_rate_lock:
            _eur_rate_fail_ts[currency] = time_mod.monotonic()
        if hit:
            return hit[0]
        cache = load_eur_rates()
        if currency in cache:
            log.warning(f"Frankfurter API nicht erreichbar — gecachter Kurs für {currency}: {cache[currency]}")
            return cache[currency]
        return _eur_rate_fallback(currency)
    with _eur_rate_lock:
        _eur_rate_mem[currency] = (rate, time_mod.monotonic())
        _eur_rate_fail_ts.pop(currency, None)
    with file_lock(EUR_RATES_FILE):
        cache = load_eur_rates()
        if cache.get(currency) != rate:
            cache[currency] = rate
            save_eur_rates(cache)
    return rate

SECTOR_MAP = {
    # Industrie (spezifisch) → hat Vorrang
    "Semiconductors":                   "🔬 Halbleiter",
    "Semiconductor Equipment & Materials": "🔬 Halbleiter",
    "Biotechnology":                    "🧬 Biotech",
    "Drug Manufacturers—General":       "🏥 Gesundheit",
    "Drug Manufacturers—Specialty & Generic": "🏥 Gesundheit",
    "Pharmaceuticals":                  "🏥 Gesundheit",
    "Auto Manufacturers":               "🚗 Automobil",
    "Auto Parts":                       "🚗 Automobil",
    "Aerospace & Defense":              "🛡️ Rüstung & Sicherheit",
    "REIT":                             "🏠 Immobilien",
    "Real Estate":                      "🏠 Immobilien",
    "Exchange Traded Fund":             "🌐 ETF / Fonds",
    "Asset Management":                 "🏦 Finanzen",
    "Banks—Diversified":                "🏦 Finanzen",
    "Banks—Regional":                   "🏦 Finanzen",
    "Insurance—Life":                   "🏦 Finanzen",
    "Insurance—Diversified":            "🏦 Finanzen",
    # Sektor (Fallback)
    "Technology":                       "💻 Technologie",
    "Healthcare":                       "🏥 Gesundheit",
    "Financial Services":               "🏦 Finanzen",
    "Financial":                        "🏦 Finanzen",
    "Consumer Cyclical":                "🛒 Konsum (zyklisch)",
    "Consumer Defensive":               "🧴 Konsum (defensiv)",
    "Energy":                           "⚡ Energie",
    "Communication Services":           "📡 Kommunikation",
    "Industrials":                      "🏭 Industrie",
    "Basic Materials":                  "⛏️ Rohstoffe",
    "Utilities":                        "💡 Versorger",
}

def fetch_sector_from_yahoo(ticker):
    """Holt Sektor über Yahoo Finance Search-API — kein Crumb nötig."""
    candidates = [ticker]
    if "." in ticker:
        candidates.append(ticker.rsplit(".", 1)[0])
    for t in candidates:
        try:
            url = f"https://query1.finance.yahoo.com/v1/finance/search?q={urlquote(t)}&quotesCount=5&newsCount=0"
            r   = requests.get(url, headers=YH, timeout=10)
            r.raise_for_status()
            quotes = r.json().get("quotes", [])
            # Exakten Ticker-Match bevorzugen, sonst ersten Equity-Eintrag nehmen
            match = next((q for q in quotes if q.get("symbol","").upper() == t.upper()), None)
            if not match:
                match = next((q for q in quotes if q.get("quoteType") == "EQUITY"), None)
            if not match:
                continue
            industry = match.get("industry", "")
            sector   = match.get("sector",   "")
            log.info(f"Sektor-Fetch {t}: industry='{industry}' sector='{sector}'")
            for key in [industry, sector]:
                if key and key in SECTOR_MAP:
                    return SECTOR_MAP[key]
            if industry or sector:
                log.info(f"Kein Mapping für '{industry}'/'{sector}' ({t}) — bitte SECTOR_MAP ergänzen")
                return None
        except Exception as e:
            log.info(f"Sektor-Fetch {t}: {e}")
    return None

def fetch_stock_data(ticker, full_history=False):
    """Aktueller Kurs, ATH und Performance eines Tickers. full_history=True (seit v2.8.63) ermittelt
    das ATH über die gesamte verfügbare Historie (range=max) statt über 10 Jahre — genutzt beim
    Hinzufügen/Importieren, beim Tickerwechsel und in der ATH-Prüfung. Der laufende Refresh bleibt
    bewusst bei 10 Jahren: das gespeicherte ATH wird dort nur nach oben angepasst (max mit dem
    alten Wert), ein plötzlich älteres, höheres Hoch würde sonst für viele Bestandsaktien auf
    einmal Discount-Alarme auslösen. Bestandsaktien lassen sich über die ATH-Prüfung korrigieren."""
    enc  = urlquote(ticker)
    full = ([f"https://query2.finance.yahoo.com/v8/finance/chart/{enc}?range=max&interval=1mo&includePrePost=false",
             f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?range=max&interval=1mo&includePrePost=false"]
            if full_history else [])
    urls = full + [
        f"https://query2.finance.yahoo.com/v8/finance/chart/{enc}?range=10y&interval=1mo&includePrePost=false",
        f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?range=10y&interval=1mo&includePrePost=false",
        f"https://query2.finance.yahoo.com/v8/finance/chart/{enc}?range=5y&interval=1mo",
    ]
    data, last_err = None, "Unbekannter Fehler"
    for url in urls:
        try:
            r = requests.get(url, headers=YH, timeout=15); r.raise_for_status()
            j = r.json()
            if j.get("chart", {}).get("result"): data = j; break
        except Exception as e: last_err = str(e)
    if not data:
        if '404' in last_err:
            raise ValueError(f"Ticker '{ticker}' bei Yahoo Finance nicht gefunden")
        raise ValueError("Yahoo Finance nicht erreichbar (Timeout oder Fehler)")

    result   = data["chart"]["result"][0]; meta = result["meta"]
    currency = meta.get("currency", "USD")
    current  = meta.get("regularMarketPrice") or meta.get("chartPreviousClose")
    if not current: raise ValueError("Kein aktueller Kurs")

    q0         = (result.get("indicators", {}).get("quote") or [{}])[0]
    timestamps = result.get("timestamp") or []
    highs      = [h for h in (q0.get("high")  or []) if h and h > 0]
    closes     = [c for c in (q0.get("close") or []) if c and c > 0]
    if not highs and not closes: raise ValueError("Keine historischen Kurse")
    all_prices = highs + closes
    ath        = max(all_prices)
    # ATH-Datum ermitteln — Index des Maximalwerts in rohen Daten suchen
    ath_date  = None
    raw_high  = q0.get("high")  or []
    raw_close = q0.get("close") or []
    try:
        for raw_arr in [raw_high, raw_close]:
            if not raw_arr or not timestamps: continue
            valid = [(i, v) for i, v in enumerate(raw_arr) if v and v > 0]
            if not valid: continue
            best_i, best_v = max(valid, key=lambda x: x[1])
            if abs(best_v - ath) < 0.01 and best_i < len(timestamps):
                ath_date = datetime.fromtimestamp(timestamps[best_i], tz=pytz.UTC).strftime("%d.%m.%Y")
                break
    except Exception as _e:
        log.debug(f"ATH-Datum nicht ermittelbar: {_e}")

    # GBp (Pence) → GBP normalisieren
    if currency == "GBp":
        current  = float(current) / 100
        ath      = float(ath)     / 100
        currency = "GBP"

    eur     = get_eur_rate(currency)
    cur_eur = round(float(current) * eur, 2)
    ath_eur = round(max(float(ath), float(current)) * eur, 2)
    mt_str  = None
    mt      = meta.get("regularMarketTime")
    if mt:
        try:
            tz     = _app_tz()
            mt_str = datetime.fromtimestamp(int(mt), tz=tz).strftime("%d.%m.%Y %H:%M")
        except: pass

    cur_orig = round(float(current), 2)
    perfs = fetch_performance(ticker, cur_eur, eur)
    return {"current_eur": cur_eur, "current_orig": cur_orig, "ath_eur": ath_eur, "ath_date": ath_date,
            "currency": currency, "market_time": mt_str, **perfs}

def _sma_series(values, k):
    """Einfacher gleitender Durchschnitt über k Werte; Liste gleicher Länge, die ersten k-1 Einträge None."""
    out, running = [], 0.0
    for i, v in enumerate(values):
        running += v
        if i >= k: running -= values[i - k]
        out.append(running / k if i >= k - 1 else None)
    return out

_DIV_WINDOW_DAYS = 365   # Summe der Dividenden je Aktie über die letzten 12 Monate
_DIV_GRACE_DAYS  = 35    # jährliche Zahler, deren Zahlung wenige Tage über 365 Tage zurückliegt, bleiben Zahler

def _dividend_stats(res, now, divisor, eur_rate, current_eur):
    """Dividende je Aktie der letzten 12 Monate (div_12m, EUR) und Rendite in % (div_yield) aus dem
    events.dividends-Block einer Yahoo-chart-Antwort. Fehlt der Block, hat Yahoo keine Zahlung
    gemeldet → 0 (Nicht-Zahler). Liegt die letzte Zahlung knapp außerhalb der 365 Tage
    (jährlicher Zahler, der sich um ein paar Tage verschoben hat), zählt sie als Jahresbetrag, damit
    solche Aktien nicht tagelang aus dem Filter fallen. Gibt bei Fehlern None/None zurück."""
    try:
        events = (res.get("events") or {}).get("dividends") or {}
        pays = []
        for ev in events.values():
            ts, amt = ev.get("date"), ev.get("amount")
            if ts and amt and amt > 0 and ts <= now:
                pays.append((float(ts), float(amt)))
        pays.sort()
        window  = now - _DIV_WINDOW_DAYS * 86400
        recent  = [a for t, a in pays if t >= window]
        if recent:
            total = sum(recent)
        else:
            late = [a for t, a in pays if t >= window - _DIV_GRACE_DAYS * 86400]
            total = late[-1] if late else 0.0
        div_12m = round(total / divisor * eur_rate, 4)
        yield_pct = round(div_12m / current_eur * 100, 2) if current_eur and current_eur > 0 else None
        return {"div_12m": div_12m, "div_yield": yield_pct if total > 0 else 0.0}
    except Exception as e:
        log.debug(f"Dividenden nicht auswertbar: {e}")
        return {"div_12m": None, "div_yield": None}

def fetch_performance(ticker, current_eur, eur_rate):
    """Berechnet 1T/1W/1M/3M/1J/3J Performance sowie 52-Wochen-Hoch/-Tief (week52_high/
    week52_low, seit v2.7.16). perf_1w wird nur noch intern für die Wochenzusammenfassung
    ("Beste/schlechteste Woche") berechnet, ist aber kein Badge mehr im Frontend (siehe
    perfWrap in index.html). Behandelt GBp korrekt. Nutzt für 52W-Hoch/-Tief dieselben
    5-Jahres-Tagesdaten wie die Performance-Berechnung — kein zusätzlicher Yahoo-Call.
    perf_1d nutzt seit v2.7.18 einen festen Kalendertag-Vergleich (letzter Close vor dem
    heutigen Tag in der App-Zeitzone) statt eines rollierenden 24h-Fensters — vorher konnte
    der Wert im Tagesverlauf schon vor Mitternacht auf 0,0% zurückfallen, sobald der (seit
    Handelsschluss eingefrorene) aktuelle Kurs mit dem inzwischen "eingeholten" Referenz-
    Close übereinstimmte. Jetzt bleibt der Wert stabil und wechselt nur um 0 Uhr."""
    try:
        enc = urlquote(ticker)
        # events=div liefert die Dividendenhistorie im selben Call mit (seit v2.8.55, kein Zusatzaufruf)
        url = f"https://query2.finance.yahoo.com/v8/finance/chart/{enc}?range=5y&interval=1d&includePrePost=false&events=div"
        r   = requests.get(url, headers=YH, timeout=10); r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        # GBp-Kurse auf GBP normalisieren (sonst 100x zu hoch)
        chart_currency = res.get("meta", {}).get("currency", "")
        divisor        = 100.0 if chart_currency == "GBp" else 1.0
        tss    = res.get("timestamp", [])
        closes = res["indicators"]["quote"][0].get("close", [])
        now    = time_mod.time()
        targets = {
            "perf_1w": now -   7 * 86400,
            "perf_1m": now -  30 * 86400,
            "perf_3m": now -  90 * 86400,
            "perf_1y": now - 365 * 86400,
            "perf_3y": now - 3 * 365 * 86400,
        }
        result = {}
        week_ref = None
        for key, target_ts in targets.items():
            best, min_diff = None, float("inf")
            for ts, price in zip(tss, closes):
                if ts and price and price > 0 and ts < now - 3600:
                    diff = abs(ts - target_ts)
                    if diff < min_diff:
                        min_diff = diff
                        best     = float(price) / divisor * eur_rate
            result[key] = round((current_eur - best) / best * 100, 1) if best else None
            if key == "perf_1w":
                week_ref = best   # ungerundeter Referenz-Close (EUR) für die Treiber der Woche

        # perf_1d: letzter Close VOR dem heutigen Kalendertag (App-Zeitzone) — fest bis 0 Uhr,
        # kein rollierendes 24h-Fenster mehr (siehe Docstring)
        tz          = pytz.timezone(load_settings().get("timezone", "Europe/Berlin"))
        today_local = datetime.now(tz).date()
        best_1d = None
        for ts, price in zip(tss, closes):
            if ts and price and price > 0 and datetime.fromtimestamp(ts, tz=tz).date() < today_local:
                best_1d = float(price) / divisor * eur_rate  # Liste chronologisch aufsteigend -> letzter Treffer gewinnt
        result["perf_1d"] = round((current_eur - best_1d) / best_1d * 100, 1) if best_1d else None
        # Treiber des Tages (seit v2.8.60): derselbe Referenz-Close in EUR plus das Datum, für das er
        # gilt (App-Zeitzone). Der €-Beitrag je Position wird erst bei Bedarf aus Stückzahl × (Kurs −
        # Referenz) berechnet, damit spätere Stückzahl-Änderungen (Parqet-Sync) nicht veralten. Das
        # Datum verhindert, dass ein Refresh am Wochenende (Referenz = Freitag, Δ = 0) als
        # Tagesbewegung des Freitags gezeigt wird.
        result["day_ref_eur"]  = round(best_1d, 4) if best_1d else None
        result["day_ref_date"] = today_local.isoformat() if best_1d else None
        # Treiber der Woche (seit v2.8.61): dieselbe Referenz wie perf_1w (Schlusskurs, der „jetzt − 7
        # Tage“ am nächsten liegt, in EUR mit konstantem Wechselkurs) plus der Tag der Berechnung. Das
        # Referenzfenster wandert mit jedem Refresh mit; _week_drivers lässt nur Positionen zu, deren
        # Referenz höchstens _WEEK_REF_MAX_AGE_DAYS alt ist, damit sich Wochenbeiträge nicht aus
        # unterschiedlich alten Referenzen mischen.
        result["week_ref_eur"]  = round(week_ref, 4) if week_ref else None
        result["week_ref_date"] = today_local.isoformat() if week_ref else None

        # 52-Wochen-Hoch/-Tief: letzte ~252 Handelstage aus denselben 5J-Tagesdaten
        valid_points = sorted(
            ((ts, price) for ts, price in zip(tss, closes) if ts and price and price > 0 and ts < now - 3600),
            key=lambda x: x[0]
        )
        last_52w = valid_points[-252:]
        if last_52w:
            prices_eur = [p / divisor * eur_rate for _, p in last_52w]
            result["week52_high"] = round(max(prices_eur), 2)
            result["week52_low"]  = round(min(prices_eur), 2)
        else:
            result["week52_high"] = None
            result["week52_low"]  = None

        # SMA50/SMA200 (seit v2.8.45): einfache gleitende Durchschnitte der Tagesschlusskurse aus
        # denselben 5J-Daten (kein zusätzlicher Yahoo-Call), in EUR wie week52_*. Zu wenig Historie
        # (<50 bzw. <200 Handelstage) → None. Golden/Death Cross: letzte Kreuzung SMA50↔SMA200 in
        # den letzten ~252 Handelstagen (Typ + Datum in App-Zeitzone); "ob noch aktuell" entscheidet
        # das Frontend anhand des Datums.
        closes_all = [p / divisor * eur_rate for _, p in valid_points]
        s50  = _sma_series(closes_all, 50)
        s200 = _sma_series(closes_all, 200)
        result["sma50"]  = round(s50[-1], 2)  if s50  and s50[-1]  is not None else None
        result["sma200"] = round(s200[-1], 2) if s200 and s200[-1] is not None else None
        result["sma_cross_type"] = None
        result["sma_cross_date"] = None
        result["sma_cross_age"]  = None   # Handelstage seit der Kreuzung (Basis der Bestätigung, seit v2.8.46)
        sma_tz = pytz.timezone(load_settings().get("timezone", "Europe/Berlin"))
        for i in range(len(closes_all) - 1, max(0, len(closes_all) - 252) - 1, -1):
            if i < 1 or None in (s50[i], s200[i], s50[i-1], s200[i-1]):
                continue
            d_now, d_prev = s50[i] - s200[i], s50[i-1] - s200[i-1]
            if d_prev <= 0 < d_now:
                result["sma_cross_type"] = "golden"
            elif d_prev >= 0 > d_now:
                result["sma_cross_type"] = "death"
            else:
                continue
            result["sma_cross_date"] = datetime.fromtimestamp(int(valid_points[i][0]), tz=sma_tz).strftime("%Y-%m-%d")
            result["sma_cross_age"]  = len(closes_all) - 1 - i
            break

        # Dividenden der letzten 12 Monate (seit v2.8.55) aus den events=div-Daten desselben Calls.
        # Beträge liegen wie die Kurse in der Chart-Währung (GBp → GBP über divisor). 0 = Yahoo kennt
        # keine Zahlung (Nicht-Zahler/Thesaurierer), None = Feld nicht ermittelbar (Fehler).
        result.update(_dividend_stats(res, now, divisor, eur_rate, current_eur))

        return result
    except Exception as e:
        log.warning(f"Performance {ticker}: {e}")
        return {"perf_1d": None, "day_ref_eur": None, "day_ref_date": None,
                "week_ref_eur": None, "week_ref_date": None,
                "perf_1w": None, "perf_1m": None, "perf_3m": None, "perf_1y": None, "perf_3y": None,
                "week52_high": None, "week52_low": None,
                "sma50": None, "sma200": None, "sma_cross_type": None, "sma_cross_date": None, "sma_cross_age": None,
                "div_12m": None, "div_yield": None}

# ── Apprise ───────────────────────────────────────────────────────
EMAIL_PREFIXES = ("mailto://", "mailtos://", "sendgrid://", "sparkpost://", "postmark://", "ses://")

def _is_email_url(u):
    return u.lower().startswith(EMAIL_PREFIXES)

# ── Hinweis-Center (seit v2.8.47) ─────────────────────────────────────────────────
# Macht Fehler und verpasste Läufe in der App sichtbar (Header-Badge, Hinweis-Modal, Banner,
# Statuszeilen im Benutzerprofil, System-Status). Zwei Arten von Hinweisen:
#   • ABGELEITET — keine eigene Buchführung: _collect_issues() berechnet sie bei jedem Aufruf aus
#     Zustand, der ohnehin existiert (needs_reconnect, pending_removed, _outage_state,
#     _stall_state, scheduler.running). Sie lösen sich automatisch auf, sobald der Zustand weg ist.
#   • PERSISTIERT — data/issues.json: pro Apprise-URL der Versandstatus ("channels", nur als Hash
#     der URL, nie im Klartext), pro Job der letzte Erfolg ("jobs", die Scheduler-Jobs liegen im
#     In-Memory-Jobstore, ein während eines Neustarts verpasster Lauf geht sonst unbemerkt
#     verloren) und die zuletzt aktiven/aufgelösten Hinweise ("issues", 24 Std. "Kürzlich behoben").
# Stufen: error (Fehler), warning (Warnung), action (Aktion nötig, z.B. Parqet-Bestätigung).
_NOTIFY_TRANSIENT_THRESHOLD = 2          # vorübergehende Versandfehler in Folge bis zur Warnung
# Wiederholung bei vorübergehenden Versandfehlern (seit v2.8.49): Sekunden bis zum 2. bzw. 3. Versuch.
# Die drei Versuche gelten als EIN Ausfall — der Hinweis erscheint erst nach dem letzten Fehlschlag.
_NOTIFY_RETRY_DELAYS = (300, 300)
_NOTIFY_RETRY_WINDOW = sum(_NOTIFY_RETRY_DELAYS) + 240   # solange gilt eine Wiederholungsserie als "läuft"
_OVERDUE_GRACE_SECONDS      = 30 * 60    # Karenzzeit nach dem Soll-Zeitpunkt eines Digests
_ISSUE_RESOLVED_KEEP        = 24 * 3600  # aufgelöste Hinweise bleiben so lange als "Kürzlich behoben"
_SEVERITY_ORDER             = {"error": 0, "warning": 1, "action": 2}
# Auth-Fehler = Zugangsdaten werden abgelehnt (Passwort/Token abgelaufen) → sofort Fehler, ohne
# Schwelle. Heuristik über den Apprise-Log-Text; im Zweifel gilt ein Fehler als vorübergehend.
_AUTH_ERROR_RE = re.compile(
    r"\b(401|403|530|534|535)\b|authenticat|unauthori[sz]ed|forbidden|credential|"
    r"username and password|app[- ]?specific password|password", re.I)
_JOB_LABEL    = {"daily_ath_digest": "Tageszusammenfassung", "weekly_digest": "Wochenbericht",
                 "parqet_sync": "Automatischer Parqet-Sync"}
_JOB_VIEW_KEY = {"daily_ath_digest": "tages_digest", "weekly_digest": "wochen_digest",
                 "parqet_sync": "parqet_sync"}
# Apprise-LogCapture hängt einen Handler an den globalen Apprise-Logger — gleichzeitige Versände
# würden sich sonst gegenseitig Fehlermeldungen unterschieben. Versände sind selten und kurz.
_apprise_notify_lock = threading.Lock()

_app_tz_cache = {"tz": None, "ts": 0.0}

def _app_tz():
    """Zeitzone aus den App-Einstellungen (kurz gecacht, wird beim Speichern der Einstellungen
    verworfen). Seit v2.8.63 die einzige Zeitquelle für Datum und Uhrzeit — vorher nutzten
    Verlauf, Snapshots und Berichte die Container-Zeitzone (TZ) und konnten so um Mitternacht
    vom Bezugstag abweichen, wenn TZ und Einstellung auseinanderlagen."""
    now = time_mod.monotonic()
    tz  = _app_tz_cache["tz"]
    if tz is not None and now - _app_tz_cache["ts"] < 30:
        return tz
    try: tz = pytz.timezone(load_settings().get("timezone", "Europe/Berlin"))
    except Exception: tz = pytz.timezone("Europe/Berlin")
    _app_tz_cache.update(tz=tz, ts=now)
    return tz

def _now():
    """Aktuelle Ortszeit in der App-Zeitzone als naive datetime (für Datums-Strings und -Vergleiche)."""
    return datetime.now(_app_tz()).replace(tzinfo=None)

def _now_iso():
    """Aktuelle Zeit als ISO-String mit Offset in der App-Zeitzone (eindeutig für Parser und Browser)."""
    return datetime.now(_app_tz()).isoformat(timespec="seconds")

def _ts_iso(ts, tz=None):
    """Epoch-Sekunden → ISO-Zeitstempel in der App-Zeitzone (oder None)."""
    if not ts: return None
    try: return datetime.fromtimestamp(float(ts), tz or _app_tz()).isoformat(timespec="seconds")
    except Exception: return None

def _url_hash(url):
    """Kurzer Hash einer Apprise-URL als Schlüssel im Register — die URL selbst enthält
    Zugangsdaten und wird nie gespeichert oder ausgeliefert."""
    return hashlib.sha1(str(url).encode("utf-8")).hexdigest()[:10]

def _scrub_reason(text):
    """Fehlergrund für Anzeige/Speicherung: URLs entfernen, Whitespace glätten, kürzen."""
    t = re.sub(r"[a-z][a-z0-9+.\-]*://\S+", "<URL>", str(text or ""), flags=re.I)
    return re.sub(r"\s+", " ", t).strip()[:200]

def _capture_reason(log_text):
    """Warn-/Fehlerzeilen aus dem mitgeschnittenen Apprise-Log → ein kurzer Fehlergrund."""
    msgs, details = [], []
    for line in str(log_text or "").splitlines():
        m = re.match(r"^.+? - (?:WARNING|ERROR|CRITICAL) - (.*)$", line)
        if m: msgs.append(m.group(1))
        # Das E-Mail-Plugin meldet bei SMTP-Fehlern nur "Connection error while submitting email"
        # als Warnung; den eigentlichen Grund (z.B. 535 Username and Password not accepted) loggt
        # es ausschließlich auf DEBUG-Ebene — ohne ihn ließe sich ein Auth-Fehler nicht erkennen.
        d = re.match(r"^.+? - DEBUG - Socket Exception: (.*)$", line)
        if d: details.append(d.group(1))
    return _scrub_reason("; ".join(msgs + details))

def _notify_capture(ap, **kw):
    """ap.notify(**kw) plus Fehlergrund aus dem Apprise-Log. Rückgabe: (ok, grund)."""
    ok, text = None, ""
    with _apprise_notify_lock:
        try:
            with apprise_lib.LogCapture(level=logging.DEBUG) as cap:
                ok   = bool(ap.notify(**kw))
                text = cap.getvalue()
        except Exception as e:
            if ok is None:   # Fehler beim Senden selbst → Fehlschlag mit Grund (kein zweiter Versand)
                return False, _scrub_reason(f"{type(e).__name__}: {e}")
    return ok, ("" if ok else _capture_reason(text))

def _issues_load():
    try: d = _load_json(ISSUES_FILE, None)
    except Exception: d = None
    if not isinstance(d, dict): d = {}
    for k in ("channels", "jobs", "issues"):
        if not isinstance(d.get(k), dict): d[k] = {}
    return d

def _issues_update(fn):
    """load-modify-save von issues.json unter Lock (fn(d) bekommt das geladene Dict und darf
    d["_dirty"] = False setzen, wenn nichts geändert wurde). Fehler im Register dürfen nie den
    Versand oder einen Job kippen — sie werden nur geloggt."""
    try:
        with file_lock(ISSUES_FILE):
            d = _issues_load()
            d["_dirty"] = True
            res = fn(d)
            if d.pop("_dirty", True):
                _save_json(ISSUES_FILE, d)
            return res
    except Exception as e:
        log.warning(f"Hinweis-Register: Aktualisierung fehlgeschlagen: {e}")
        return None

def _users_for_url(url):
    return [u["id"] for u in load_users() if url in (u.get("apprise_urls") or [])]

def _channel_retrying(ch, now=None):
    """True, solange für diesen Kanal noch Wiederholungsversuche laufen (Hinweis wird zurückgehalten)."""
    ru = (ch or {}).get("retry_until")
    return bool(ru) and (now or time_mod.time()) < ru

def _channel_status(url, channels):
    """Versandstatus einer gespeicherten URL für die Anzeige. Auth-Fehler → error (rot),
    vorübergehende Fehler → warn (orange), letzter Versand ok → ok, sonst unknown."""
    h    = _url_hash(url)
    base = {"url_hash": h, "state": "unknown", "last_ok": None, "last_fail": None,
            "error": None, "consecutive": 0}
    if _apprise_scheme(url) not in _APPRISE_ALLOWED_SCHEMES: return base
    ch = (channels or {}).get(h)
    if not ch: return base
    cf = ch.get("consecutive_failures", 0)
    base.update(last_ok=_ts_iso(ch.get("last_ok")), last_fail=_ts_iso(ch.get("last_fail")), consecutive=cf)
    if cf > 0:
        base["state"] = "error" if ch.get("error_class") == "auth" else "warn"
        base["error"] = ch.get("last_error")
        if _channel_retrying(ch): base["error"] = f"{base['error'] or 'Versand fehlgeschlagen'} (neuer Versuch folgt)"
    elif ch.get("last_ok"):
        base["state"] = "ok"
    return base

def _issues_record_send(url, ok, reason="", retrying=False):
    """Hält das Ergebnis eines Versands an eine gespeicherte URL fest. Nicht gespeicherte URLs
    (z.B. Test mit neu eingetippter URL) haben keinen Besitzer und werden nicht erfasst.
    retrying=True: ein weiterer Versuch ist geplant — der Fehlschlag wird gezählt, der Hinweis aber
    erst nach dem letzten Versuch fällig (siehe _channel_retrying)."""
    try:
        owners = _users_for_url(url)
        if not owners: return
        h, now = _url_hash(url), time_mod.time()
        cls = None if ok else ("auth" if _AUTH_ERROR_RE.search(reason or "") else
                               ("transient" if reason else "unknown"))
        def upd(d):
            ch = d["channels"].setdefault(h, {"user_ids": [], "last_ok": None, "last_fail": None,
                                              "consecutive_failures": 0, "error_class": None,
                                              "last_error": None, "since": None, "retry_until": None})
            was_failing = ch.get("consecutive_failures", 0) > 0
            ch["user_ids"] = owners
            if ok:
                ch.update(last_ok=now, consecutive_failures=0, error_class=None, last_error=None, since=None,
                          retry_until=None)
            else:
                if not was_failing: ch["since"] = now
                ch.update(last_fail=now, consecutive_failures=ch.get("consecutive_failures", 0) + 1,
                          error_class=cls, last_error=_scrub_reason(reason))
                # retry_until: solange läuft eine Wiederholungsserie, der Hinweis wird zurückgehalten.
                # Nur bei einer frischen Serie setzen — war der Kanal schon gestört, bleibt sein Hinweis sichtbar.
                if retrying:
                    if not was_failing: ch["retry_until"] = now + _NOTIFY_RETRY_WINDOW
                else:
                    ch["retry_until"] = None
            return was_failing
        was_failing = _issues_update(upd)
        if ok and was_failing: _issues_refresh()   # Erholung sofort als "behoben" festhalten
    except Exception as e:
        log.warning(f"Hinweis-Register: Versandstatus nicht erfasst: {e}")

def _job_default():
    return {"last_success": None, "last_attempt": None, "last_error": None, "since_fail": None,
            "watch_since": None, "seen_overdue_for": None}

def _job_record(key, ok, error=None):
    """Hält einen Joblauf fest. key: 'daily_ath_digest:<user_id>', 'weekly_digest:<user_id>' oder 'parqet_sync'."""
    try:
        now = time_mod.time()
        def upd(d):
            j = d["jobs"].setdefault(key, _job_default())
            was_failing = bool(j.get("last_error"))
            j["last_attempt"] = now
            if ok:
                j.update(last_success=now, last_error=None, since_fail=None)
            else:
                if not was_failing: j["since_fail"] = now
                j["last_error"] = _scrub_reason(error or "Fehler")
            return was_failing
        was_failing = _issues_update(upd)
        if ok and was_failing: _issues_refresh()
    except Exception as e:
        log.warning(f"Hinweis-Register: Joblauf nicht erfasst: {e}")

def _tracked_job(prefix, per_user=False):
    """Decorator für Scheduler-Jobs: hält Erfolg bzw. Fehler im Register fest. Rückgabewert False
    = Versand fehlgeschlagen; None/True = Lauf in Ordnung (auch wenn nichts zu senden war).
    Exceptions werden festgehalten und weitergereicht (APScheduler loggt sie wie bisher)."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            key = f"{prefix}:{a[0]}" if (per_user and a) else prefix
            try:
                res = fn(*a, **kw)
            except Exception as e:
                _job_record(key, False, f"{type(e).__name__}: {e}")
                raise
            ok = res is not False
            _job_record(key, ok, None if ok else "Versand fehlgeschlagen")
            return res
        return wrapper
    return deco

def _user_digest_expectations(user, depots):
    """Welche Digests soll dieser User bekommen? [(job-präfix, label, art)]. Nur wenn mindestens
    ein Digest aktiviert ist UND eine gültige Apprise-URL existiert (sonst nichts zu erwarten)."""
    urls = [x for x in (user.get("apprise_urls") or []) if _apprise_scheme(x) in _APPRISE_ALLOWED_SCHEMES]
    if not urls: return []
    mine = [d for d in depots if d["id"] in user.get("depots", [])]
    out = []
    if user.get("daily_watchlist_digest") or any(d.get("daily_ath_digest") for d in mine):
        out.append(("daily_ath_digest", _JOB_LABEL["daily_ath_digest"], "daily"))
    if any(d.get("weekly_digest") for d in mine):
        out.append(("weekly_digest", _JOB_LABEL["weekly_digest"], "weekly"))
    return out

def _expected_last_fire(kind, user, now, tz):
    """Letzter Soll-Zeitpunkt (aware datetime <= now) des Tages- (Mo–Fr) bzw. Wochen-Digests."""
    day, wtime, dtime = get_user_digest_settings(user)
    if kind == "daily":
        h, m = _parse_hhmm(dtime, _DAILY_DIGEST_TIME_DEFAULT); days = {0, 1, 2, 3, 4}
    else:
        h, m = _parse_hhmm(wtime, _DIGEST_TIME_DEFAULT); days = {day}
    for back in range(0, 8):
        d = (now - timedelta(days=back)).date()
        if d.weekday() not in days: continue
        cand = tz.localize(datetime(d.year, d.month, d.day, h, m))
        if cand <= now: return cand
    return None

def _compute_overdue(users, depots, store):
    """Überfällige Digests, rein berechnet: Soll-Zeitpunkt + Karenzzeit überschritten, kein
    Erfolg seit dann, und der Lauf wurde erst nach der ersten Beobachtung erwartet (watch_since,
    gesetzt von _overdue_pass — so löst weder eine frische Installation noch das nachträgliche
    Aktivieren eines Digests einen Fehlalarm für einen Zeitpunkt aus, der vor der Beobachtung lag).
    Am Wochenende entstehen keine neuen Hinweise, weil dann kein Tages-Lauf erwartet wird."""
    tz = _app_tz(); now = datetime.now(tz); now_ts = now.timestamp()
    out = {}
    for u in users:
        for prefix, label, kind in _user_digest_expectations(u, depots):
            exp = _expected_last_fire(kind, u, now, tz)
            if not exp: continue
            exp_ts = exp.timestamp()
            if now_ts < exp_ts + _OVERDUE_GRACE_SECONDS: continue
            key = f"{prefix}:{u['id']}"
            j   = store["jobs"].get(key) or {}
            ws  = j.get("watch_since")
            if ws is None or exp_ts < ws: continue
            if (j.get("last_success") or 0) >= exp_ts - 60: continue
            if j.get("seen_overdue_for") == exp_ts: continue
            out[f"job_overdue:{key}"] = {"key": key, "prefix": prefix, "label": label, "uid": u["id"],
                                          "exp_ts": exp_ts, "exp_text": exp.strftime("%d.%m. %H:%M")}
    return out

def _overdue_pass():
    """Alle 15 Min. (und einmal beim Start): setzt die Beobachtungsbasis (watch_since) für alle
    erwarteten Digests, räumt Register-Einträge gelöschter Benutzer/URLs auf und gleicht die
    Hinweise ab (erkennt aufgelöste Hinweise auch ohne geöffnete App)."""
    try:
        users, depots = load_users(), load_depots()
        now_ts   = time_mod.time()
        expected = {f"{p}:{u['id']}" for u in users for p, _l, _k in _user_digest_expectations(u, depots)}
        uids     = {u["id"] for u in users}
        hashes   = {_url_hash(x) for u in users for x in (u.get("apprise_urls") or [])}
        def upd(d):
            d["_dirty"] = False
            for key in expected:
                j = d["jobs"].setdefault(key, _job_default())
                if j.get("watch_since") is None:
                    j["watch_since"] = now_ts; d["_dirty"] = True
            for key, j in list(d["jobs"].items()):
                prefix, _, uid = key.partition(":")
                if uid and uid not in uids:                       # Benutzer gelöscht
                    del d["jobs"][key]; d["_dirty"] = True
                elif prefix in ("daily_ath_digest", "weekly_digest") and key not in expected \
                        and j.get("watch_since") is not None:     # Digest inzwischen aus → Basis zurücksetzen
                    j["watch_since"] = None; d["_dirty"] = True
            for h in [h for h in d["channels"] if h not in hashes]:   # URL entfernt
                del d["channels"][h]; d["_dirty"] = True
        _issues_update(upd)
        _issues_refresh()
    except Exception as e:
        log.warning(f"Überfällig-Prüfung fehlgeschlagen: {e}")

# ── Versionsprüfung (seit v2.8.51) ───────────────────────────────────────────────────
# Vergleicht die installierten Versionen mit frontend/changelog.json auf main (GitHub). Das Ergebnis
# erscheint als Hinweis (Kategorie "system", nur Admins) und verschwindet, sobald die Version
# nachgezogen ist. Ein fehlgeschlagener Abruf bleibt stumm (Homelab ohne Internet) — es wird nichts
# gemeldet und später erneut versucht. Es gibt bewusst kein Self-Update.
UPDATE_SOURCE_URL    = "https://raw.githubusercontent.com/ckbaxter/DepotRadar/main/frontend/changelog.json"
# Das Backend sieht den Frontend-Ordner nicht (nur nginx) — die installierte Frontend-Version holt es
# deshalb über das Docker-Netzwerk von nginx (Service-Name wie in docker-compose.yml).
FRONTEND_LOCAL_URL   = os.environ.get("FRONTEND_CHANGELOG_URL", "http://nginx/changelog.json")
_UPDATE_INTERVAL_H   = 12          # regulärer Abstand zwischen zwei Prüfungen
_UPDATE_RETRY_MIN    = 60          # nach einem Fehlschlag früher erneut versuchen
_UPDATE_MAX_BYTES    = 2_000_000   # Schutz vor unerwartet großen Antworten
_UPDATE_MAX_ENTRIES  = 40          # so viele neueste Einträge genügen für die Änderungsliste
_UPDATE_MAX_SHOWN    = 3           # Änderungen je Hinweis (Rest als "+ N weitere")
_UPDATE_LOCAL_TTL    = 60          # Sekunden, die die lokale Frontend-Version zwischengespeichert wird
# Seit v2.8.54 sind Frontend (Web-Image) und Backend beides Images: ein Befehl aktualisiert beide.
_UPDATE_CMD          = {"backend":  "docker compose pull && docker compose up -d",
                        "frontend": "docker compose pull && docker compose up -d"}
_SEMVER_RE           = re.compile(r"^\d+\.\d+\.\d+$")
_update_state        = {"remote": None, "local_fe": None, "local_fe_at": 0.0}
_update_lock         = threading.Lock()

def _semver(v):
    """'2.8.51' → (2, 8, 51); alles andere → None."""
    if not isinstance(v, str) or not _SEMVER_RE.match(v): return None
    return tuple(int(x) for x in v.split("."))

def _update_get_json(url, timeout):
    """JSON-Dokument per GET holen (Größe begrenzt). Wirft bei jedem Problem."""
    with requests.get(url, timeout=timeout, stream=True,
                      headers={"User-Agent": f"DepotRadar/{VERSION} (Versionsprüfung)"}) as r:
        r.raise_for_status()
        raw = b""
        for chunk in r.iter_content(65536):
            raw += chunk
            if len(raw) > _UPDATE_MAX_BYTES: raise ValueError("Antwort zu groß")
    return json.loads(raw.decode("utf-8"))

def _update_clean_text(s, limit):
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"

def _update_parse_remote(data):
    """Prüft das Remote-Dokument und reduziert es auf das Nötige. Die Datei gilt als nicht
    vertrauenswürdig: nur Versionen im Format x.y.z, Texte werden gekürzt (das Frontend escaped sie)."""
    if not isinstance(data, dict): raise ValueError("Unerwartetes Format")
    fe, be = data.get("frontend_version"), data.get("backend_version")
    if not (_semver(fe) and _semver(be)): raise ValueError("Versionen fehlen oder sind ungültig")
    entries = []
    for e in (data.get("entries") or [])[:_UPDATE_MAX_ENTRIES]:
        if not isinstance(e, dict): continue
        ch = e.get("changes") if isinstance(e.get("changes"), list) else e.get("items")
        if not isinstance(ch, list): continue
        entries.append({"versions": _update_clean_text(e.get("versions", ""), 120),
                        "changes":  [_update_clean_text(c, 220) for c in ch if isinstance(c, str) and c.strip()]})
    return {"frontend_version": fe, "backend_version": be, "entries": entries}

def _update_check_job():
    """Holt die Remote-Versionen (regulär alle _UPDATE_INTERVAL_H Stunden, siehe start_scheduler).
    Nach einem Fehlschlag wird nach _UPDATE_RETRY_MIN Minuten ein weiterer Versuch geplant. Wirft nie."""
    try:
        remote = _update_parse_remote(_update_get_json(UPDATE_SOURCE_URL, timeout=8))
        with _update_lock: _update_state["remote"] = remote
        _issues_refresh()
        log.info(f"Versionsprüfung: GitHub meldet Backend v{remote['backend_version']} · Frontend v{remote['frontend_version']}")
    except Exception as e:
        log.info(f"Versionsprüfung fehlgeschlagen (wird später wiederholt): {e}")
        try:
            scheduler.add_job(_update_check_job, "date", run_date=datetime.now() + timedelta(minutes=_UPDATE_RETRY_MIN),
                              id="update_check_retry", replace_existing=True, misfire_grace_time=900)
        except Exception as e2:
            log.warning(f"Versionsprüfung: Wiederholung nicht geplant: {e2}")

def _update_local_frontend():
    """Installierte Frontend-Version (aus changelog.json, wie sie nginx ausliefert), kurz zwischen-
    gespeichert. Schlägt der Abruf fehl, bleibt der letzte bekannte Wert — sonst würde ein offener
    Hinweis bei einem kurzen nginx-Aussetzer fälschlich als erledigt gelten."""
    now = time_mod.time()
    with _update_lock:
        if now - _update_state["local_fe_at"] < _UPDATE_LOCAL_TTL: return _update_state["local_fe"]
        _update_state["local_fe_at"] = now   # auch bei Fehlschlag: höchstens ein Abruf je Minute
    try:
        v = _update_get_json(FRONTEND_LOCAL_URL, timeout=2).get("frontend_version")
        if _semver(v):
            with _update_lock: _update_state["local_fe"] = v
    except Exception as e:
        log.debug(f"Versionsprüfung: Frontend-Version nicht lesbar: {e}")
    return _update_state["local_fe"]

def _updates_available():
    """Verfügbare Updates: [{key, label, installed, latest, changes, more, command}] — leer, wenn
    die Prüfung noch nie gelungen ist oder alles aktuell ist. Ist die installierte Version neuer
    als die auf main (Feature-Branch im Test), gibt es keinen Hinweis."""
    remote = _update_state["remote"]
    if not remote: return []
    out = []
    for key, label, installed in (("backend", "Backend", VERSION), ("frontend", "Frontend", _update_local_frontend())):
        inst, latest = _semver(installed), _semver(remote.get(f"{key}_version"))
        if not inst or not latest or latest <= inst: continue
        marker, changes = re.compile(label + r" v(\d+\.\d+\.\d+)"), []
        for e in remote["entries"]:
            m = marker.search(e["versions"])
            if m and _semver(m.group(1)) > inst: changes.extend(e["changes"])
        out.append({"key": key, "label": label, "installed": installed, "latest": remote[f"{key}_version"],
                    "changes": changes[:_UPDATE_MAX_SHOWN], "more": max(0, len(changes) - _UPDATE_MAX_SHOWN),
                    "command": _UPDATE_CMD[key]})
    return out

def _issue_scope_text(affected, names, admin):
    parts = []
    if affected: parts.append(f"Betrifft: {affected}")
    aud = list(names) + (["Admins"] if admin else [])
    if aud: parts.append("sichtbar für " + " und ".join(aud))
    t = " · ".join(parts)
    return (t[:1].upper() + t[1:]) if t else ""

def _collect_issues():
    """Alle aktuell aktiven Hinweise (id → dict), abgeleitet bzw. aus dem Register berechnet.
    Sichtbarkeit steckt je Hinweis in scope = {"user_ids": [...], "admin": bool}."""
    users, depots, store = load_users(), load_depots(), _issues_load()
    uname = {u["id"]: u.get("name", "?") for u in users}
    out = {}

    def add(iid, kind, sev, cat, title, msg, owners=(), admin=False, since=None, affected="",
            actions=(), banner=False, dismissible=False, **extra):
        owners = [o for o in owners if o in uname]
        out[iid] = {"id": iid, "kind": kind, "severity": sev, "category": cat, "title": title,
                    "message": msg, "since": since, "banner": banner, "dismissible": dismissible,
                    "actions": list(actions), "scope": {"user_ids": owners, "admin": bool(admin)},
                    "scope_text": _issue_scope_text(affected, [uname[o] for o in owners], admin), **extra}

    # ── Benachrichtigungen (pro gespeicherter URL, Hash als Schlüssel) ────────────────
    by_hash = {}
    for u in users:
        for url in (u.get("apprise_urls") or []):
            if _apprise_scheme(url) in _APPRISE_ALLOWED_SCHEMES:
                by_hash.setdefault(_url_hash(url), (url, []))[1].append(u["id"])
    for h, (url, owners) in by_hash.items():
        ch = store["channels"].get(h)
        if not ch or ch.get("consecutive_failures", 0) < 1: continue
        auth = ch.get("error_class") == "auth"
        if not auth and _channel_retrying(ch): continue   # Wiederholungen laufen noch
        # Eine abgelaufene retry_until-Marke = abgebrochene Serie (z.B. Neustart) → sofort melden
        if not auth and ch["consecutive_failures"] < _NOTIFY_TRANSIENT_THRESHOLD and not ch.get("retry_until"): continue
        mk, reason = mask_apprise_url(url), ch.get("last_error") or ""
        if auth:
            msg = (f"{mk['masked']} – Zugangsdaten abgelehnt" + (f" ({reason})" if reason else "")
                   + ". Passwort bzw. Token ist vermutlich abgelaufen.")
        else:
            msg = (f"{mk['masked']} – {reason or 'Versand nicht möglich'}. "
                   "Der Versand ist mehrfach fehlgeschlagen; der nächste Versand versucht es erneut.")
        add(f"notify_failed:{h}", "notify_failed", "error" if auth else "warning", "notification",
            f"{mk['service']}-Versand fehlgeschlagen", msg, owners=owners, admin=auth, since=ch.get("since"),
            affected=", ".join(uname.get(o, "?") for o in owners),
            actions=[{"type": "profile"}, {"type": "test"}], banner=auth,
            meta={"consecutive": ch["consecutive_failures"], "last_event": ch.get("last_fail")})
    for u in users:
        urls = [x for x in (u.get("apprise_urls") or []) if _apprise_scheme(x) in _APPRISE_ALLOWED_SCHEMES]
        bad  = [x for x in (u.get("apprise_urls") or []) if _apprise_scheme(x) not in _APPRISE_ALLOWED_SCHEMES]
        if len(urls) >= 2 and all((store["channels"].get(_url_hash(x)) or {}).get("consecutive_failures", 0) >= 1
                                  and not _channel_retrying(store["channels"].get(_url_hash(x)))
                                  for x in urls):
            add(f"notify_all_failed:{u['id']}", "notify_all_failed", "error", "notification",
                "Keine Benachrichtigung zustellbar",
                f"Alle {len(urls)} Benachrichtigungskanäle von {u.get('name','?')} schlagen fehl – aktuell kommt nichts an.",
                owners=[u["id"]], admin=True, affected=u.get("name", "?"), actions=[{"type": "profile"}])
        if bad:
            add(f"url_not_allowed:{u['id']}", "url_not_allowed", "warning", "notification",
                "Nicht mehr unterstützte Benachrichtigungs-URL",
                ", ".join(mask_apprise_url(x)["masked"] for x in bad)
                + " – dieser Dienst wird nicht mehr bedient. URL entfernen und eine erlaubte hinzufügen.",
                owners=[u["id"]], affected=u.get("name", "?"), actions=[{"type": "profile"}])
        if not urls:
            mine = [d for d in depots if d["id"] in u.get("depots", [])]
            if u.get("daily_watchlist_digest") or any(d.get("daily_ath_digest") or d.get("weekly_digest") for d in mine):
                add(f"no_url:{u['id']}", "no_url", "warning", "notification",
                    "Keine Benachrichtigungs-URL hinterlegt",
                    "Zusammenfassungen sind aktiviert, aber es ist keine gültige Apprise-URL hinterlegt – es wird nichts versendet.",
                    owners=[u["id"]], affected=u.get("name", "?"), actions=[{"type": "profile"}])

    # ── Parqet (abgeleitet aus dem Depot-Zustand) ─────────────────────────────────────
    for d in depots:
        pq = d.get("parqet") or {}
        if not pq.get("connected"): continue
        did, dname = d["id"], d.get("name", d["id"])
        owners = [u["id"] for u in users if did in u.get("depots", [])]
        if pq.get("needs_reconnect"):
            add(f"parqet_token:{did}", "parqet_token", "error", "parqet", "Parqet: Verbindung abgelaufen",
                f"Depot „{dname}“ – Token ungültig. Der automatische Sync pausiert, bis neu verbunden wird.",
                owners=owners, admin=True, affected=f"Depot „{dname}“", banner=True, depot_id=did,
                actions=[{"type": "reconnect", "depot_id": did}], job="parqet_sync")
        n_rem, n_mis = len(pq.get("pending_removed") or []), len(pq.get("pending_mismatches") or [])
        new_list = pq.get("pending_new") or []
        n_new = len(new_list)
        if n_rem or n_mis or n_new:
            names = ", ".join(r.get("name", "?") for r in (pq.get("pending_removed") or []))
            parts = []
            if n_rem: parts.append(f"Bei Parqet komplett verkauft, noch im ATH-Tracker: {names}.")
            if n_mis: parts.append(f"{n_mis} Abweichung(en) zwischen Parqet und Bestand zu prüfen.")
            if n_new:
                new_names = ", ".join((n.get("name") or n.get("isin") or "?") for n in new_list[:5])
                if n_new > 5: new_names += f" und {n_new - 5} weitere"
                parts.append(f"Neu bei Parqet, noch nicht im Depot: {new_names}.")
            n_all = n_rem + n_mis + n_new
            add(f"parqet_pending:{did}", "parqet_pending", "action", "parqet",
                f"Parqet: {n_all} {'Eintrag' if n_all == 1 else 'Einträge'} zu bestätigen", " ".join(parts),
                owners=owners, affected=f"Depot „{dname}“", depot_id=did,
                actions=[{"type": "pending", "depot_id": did}])

    # ── Datenquellen, Stillstand, Scheduler (abgeleitet aus dem In-Memory-Zustand) ────
    for src, cfg in _OUTAGE_SOURCES.items():
        s = _outage_state[src]
        if not s["alerted"]: continue
        err = (_health_stats["sources"].get(src) or {}).get("last_error")
        add(f"source_outage:{src}", "source_outage", "error" if src in ("yahoo", "parqet") else "warning",
            "source", f"{cfg['label']}: Abfragen gestört",
            f"In {s['streak']} Refresh-Zyklen in Folge überwiegend fehlgeschlagen. {cfg['impact']}"
            + (f" Letzter Fehler: {err}" if err else ""),
            admin=True, since=s["since"], actions=[{"type": "status"}])
    if _stall_state["alerted"]:
        add("refresh_stall", "refresh_stall", "error", "job", "Kurs-Refresh steht still",
            "In der Handelszeit läuft kein automatischer Refresh mehr durch. Möglicherweise hängt der Scheduler oder ein Datei-Lock.",
            admin=True, since=_stall_state["since_ts"], actions=[{"type": "status"}], job="kurs_refresh")
    if not scheduler.running:
        add("scheduler_stopped", "scheduler_stopped", "error", "job", "Scheduler läuft nicht",
            "Kurs-Refresh und Zusammenfassungen laufen aktuell nicht.", admin=True, actions=[{"type": "status"}])

    # ── Jobs: Fehler und überfällige Läufe (aus dem Register) ─────────────────────────
    for key, j in store["jobs"].items():
        prefix, _, uid = key.partition(":")
        if not j.get("last_error") or prefix not in _JOB_LABEL: continue
        if uid and uid not in uname: continue
        who = f" ({uname[uid]})" if uid else ""
        add(f"job_failed:{key}", "job_failed", "error", "job", f"{_JOB_LABEL[prefix]} fehlgeschlagen",
            f"{_JOB_LABEL[prefix]}{who}: {j['last_error']}", admin=True, since=j.get("since_fail"),
            actions=[{"type": "status"}], job=_JOB_VIEW_KEY[prefix])
    for iid, ov in _compute_overdue(users, depots, store).items():
        add(iid, "job_overdue", "warning", "job", f"{ov['label']} nicht gelaufen",
            f"Geplant für {ov['exp_text']} Uhr ({uname.get(ov['uid'], '?')}) – kein Lauf registriert. "
            "Löst sich beim nächsten erfolgreichen Lauf auf.",
            owners=[ov["uid"]], admin=True, since=ov["exp_ts"], affected=uname.get(ov["uid"], "?"),
            actions=[{"type": "status"}, {"type": "dismiss"}], dismissible=True, job=_JOB_VIEW_KEY[ov["prefix"]])

    # ── Updates (abgeleitet aus dem Versionsvergleich, nur Admins) ────────────────────
    for up in _updates_available():
        add(f"update:{up['key']}", "update_available", "action", "system",
            f"Update verfügbar: {up['label']} v{up['latest']}", f"Installiert ist v{up['installed']}.",
            admin=True, actions=[{"type": "copy"}],
            meta={"latest": up["latest"], "changes": up["changes"], "more": up["more"], "command": up["command"]})
    return out

def _reconcile_issues(active):
    """Gleicht die aktiven Hinweise mit dem Register ab: neue werden angelegt (first_seen),
    verschwundene als aufgelöst markiert (resolved_at), Aufgelöstes nach 24 Std. entfernt.
    Geschrieben wird nur bei einer Änderung. Rückgabe: {id: Register-Eintrag}."""
    now = time_mod.time()
    def upd(d):
        d["_dirty"] = False
        st = d["issues"]
        for iid, it in active.items():
            fields = {k: v for k, v in it.items() if k != "since"}
            cur = st.get(iid)
            if cur and not cur.get("resolved_at"):
                if any(cur.get(k) != v for k, v in fields.items()):
                    cur.update(fields); d["_dirty"] = True
            else:
                st[iid] = {**fields, "first_seen": it.get("since") or now, "resolved_at": None}
                d["_dirty"] = True
        for iid, cur in st.items():
            if iid not in active and not cur.get("resolved_at"):
                cur["resolved_at"] = now; d["_dirty"] = True
        for iid in [i for i, c in st.items() if c.get("resolved_at") and now - c["resolved_at"] > _ISSUE_RESOLVED_KEEP]:
            del st[iid]; d["_dirty"] = True
        return {i: dict(c) for i, c in st.items()}
    return _issues_update(upd) or {}

def _issues_refresh():
    try: _reconcile_issues(_collect_issues())
    except Exception as e: log.warning(f"Hinweis-Abgleich fehlgeschlagen: {e}")

def _issue_public(it):
    now = time_mod.time()
    fs, ra = it.get("first_seen"), it.get("resolved_at")
    return {"id": it["id"], "kind": it["kind"], "severity": it["severity"], "category": it["category"],
            "title": it["title"], "message": it["message"], "scope_text": it.get("scope_text", ""),
            "first_seen": _ts_iso(fs), "resolved_at": _ts_iso(ra),
            "duration_seconds": int((ra or now) - fs) if fs else None,
            "actions": it.get("actions", []), "banner": bool(it.get("banner")),
            "dismissible": bool(it.get("dismissible")), "job": it.get("job"),
            "depot_id": it.get("depot_id"), "meta": it.get("meta")}

def _issue_visible(it, user, admin):
    sc = it.get("scope") or {}
    return user["id"] in sc.get("user_ids", []) or (admin and bool(sc.get("admin")))

@app.route("/api/issues", methods=["GET"])
def api_issues():
    """Hinweis-Center: aktive und kürzlich behobene Hinweise für den anfragenden Benutzer
    (user_id als Parameter — gleiches Vertrauensmodell wie /api/notifications). Admins sehen
    zusätzlich die Admin-Hinweise sowie die Übersicht der Benachrichtigungskanäle."""
    users = load_users()
    user  = next((u for u in users if u["id"] == request.args.get("user_id", "")), None)
    empty = {"active": [], "resolved": [], "counts": {"error": 0, "warning": 0, "action": 0, "total": 0},
             "channels": []}
    if not user: return jsonify(empty)
    admin  = is_admin_user(user)
    active = _collect_issues()
    view   = _reconcile_issues(active)
    if not view and active:   # Register nicht schreibbar → Anzeige trotzdem aus dem Live-Zustand
        view = {i: {**it, "first_seen": it.get("since") or time_mod.time(), "resolved_at": None}
                for i, it in active.items()}
    act = sorted([view[i] for i in active if i in view and _issue_visible(view[i], user, admin)],
                 key=lambda it: (_SEVERITY_ORDER.get(it["severity"], 9), -(it.get("first_seen") or 0)))
    res = sorted([c for i, c in view.items() if i not in active and c.get("resolved_at") and _issue_visible(c, user, admin)],
                 key=lambda it: -(it.get("resolved_at") or 0))
    counts = {s: sum(1 for it in act if it["severity"] == s) for s in ("error", "warning", "action")}
    counts["total"] = len(act)
    channels = []
    if admin:
        chs = _issues_load()["channels"]
        for u in users:
            for url in (u.get("apprise_urls") or []):
                mk = mask_apprise_url(url)
                channels.append({"user": u.get("name", "?"), "service": mk["service"], "masked": mk["masked"],
                                 **_channel_status(url, chs)})
    return jsonify({"active": [_issue_public(i) for i in act], "resolved": [_issue_public(i) for i in res],
                    "counts": counts, "channels": channels})

@app.route("/api/issues/<path:issue_id>/dismiss", methods=["POST"])
def api_issue_dismiss(issue_id):
    """„Gesehen“ — nur für überfällige Läufe (die sich nicht nachholen lassen). Alle anderen
    Hinweise lösen sich von selbst auf, sobald das Problem behoben ist."""
    if not issue_id.startswith("job_overdue:"):
        return jsonify({"error": "Dieser Hinweis lässt sich nicht ausblenden – er löst sich von selbst auf"}), 400
    users = load_users()
    user  = next((u for u in users if u["id"] == str(_body().get("user_id") or "")), None)
    if not user: return jsonify({"error": "Benutzer nicht gefunden"}), 404
    ov = _compute_overdue(users, load_depots(), _issues_load()).get(issue_id)
    if not ov: return jsonify({"ok": True})   # inzwischen erledigt
    if not (user["id"] == ov["uid"] or is_admin_user(user)):
        return jsonify({"error": "Nicht erlaubt"}), 403
    def upd(d):
        d["jobs"].setdefault(ov["key"], _job_default())["seen_overdue_for"] = ov["exp_ts"]
    _issues_update(upd)
    _issues_refresh()
    return jsonify({"ok": True})

def _send_one_url(u, title, body, mention="", html_body=None):
    """Ein einzelner Versand an eine URL. Rückgabe: (ok, grund) — wirft nie."""
    try:
        ap = apprise_lib.Apprise()
        ap.add(u)
        is_discord = u.lower().startswith("discord")
        msg = f"{mention}\n{body}" if (mention and is_discord) else body
        if html_body and _is_email_url(u):
            return _notify_capture(ap, title=title, body=html_body, body_format=apprise_lib.NotifyFormat.HTML)
        return _notify_capture(ap, title=title, body=msg)
    except Exception as e:
        return False, _scrub_reason(f"{type(e).__name__}: {e}")

def _is_retriable(reason):
    """Wiederholen lohnt nur bei vorübergehenden Fehlern; abgelehnte Zugangsdaten bleiben abgelehnt."""
    return not _AUTH_ERROR_RE.search(reason or "")

def _schedule_apprise_retry(ctx):
    """Plant den Versuch Nr. ctx['attempt'] (ab 2) als einmaligen Scheduler-Job. True, wenn geplant.
    Die Jobs liegen im In-Memory-Jobstore — bei einem Neustart gehen offene Wiederholungen verloren;
    der Hinweis erscheint dann nach Ablauf von retry_until trotzdem (siehe _collect_issues)."""
    try:
        idx = ctx["attempt"] - 2
        if idx < 0 or idx >= len(_NOTIFY_RETRY_DELAYS): return False
        run_at = datetime.now() + timedelta(seconds=_NOTIFY_RETRY_DELAYS[idx])
        scheduler.add_job(_apprise_retry_job, "date", run_date=run_at, args=[ctx],
                          id=f"apprise_retry_{_uuid.uuid4().hex[:12]}", misfire_grace_time=900)
        return True
    except Exception as e:
        log.warning(f"Versand-Wiederholung nicht geplant: {e}")
        return False

def _apprise_retry_job(ctx):
    """Wiederholt einen fehlgeschlagenen Versand an EINE URL (nur diese — die anderen URLs haben
    die Nachricht schon bekommen). Verlauf: Erfolg → Eintrag mit demselben Titel (nur der erste
    behält `kind`, damit die Tageszusammenfassung die Meldung genau einmal zählt); endgültiger
    Fehlschlag → ein Fehler-Eintrag. Der Hinweis im Register wird erst nach dem letzten Versuch fällig."""
    try:
        u, n, ep = ctx["url"], ctx["attempt"], ctx["ep"]
        if not _users_for_url(u): return   # URL wurde inzwischen entfernt
        total = len(_NOTIFY_RETRY_DELAYS) + 1
        u_ok, reason = _send_one_url(u, ctx["title"], ctx["body"], ctx["mention"], ctx["html_body"])
        more = False
        if not u_ok and _is_retriable(reason):
            more = _schedule_apprise_retry({**ctx, "attempt": n + 1})
        _issues_record_send(u, u_ok, reason, retrying=more)
        if more: return
        masked = mask_apprise_url(u)["masked"]
        common = dict(depot_id=ctx["depot_id"], watchlist_id=ctx["watchlist_id"])
        if u_ok:
            first = not ep["logged"]; ep["logged"] = True
            add_log(ctx["log_type"], ctx["title"], f"{ctx['body']}\n\n↻ Wiederholung erfolgreich (Versuch {n}/{total}) – {masked}",
                    True, kind=ctx["kind"] if first else None, extra=ctx["log_extra"] if first else None, **common)
        else:
            log.warning(f"Apprise-Versand endgültig fehlgeschlagen ({masked}) nach {n} Versuchen: {reason or 'kein Grund bekannt'}")
            add_log(ctx["log_type"], ctx["title"],
                    f"{ctx['body']}\n\n↻ Endgültig fehlgeschlagen nach {n} Versuchen – {masked}: {reason or 'kein Grund bekannt'}",
                    False, kind=ctx["kind"], extra=ctx["log_extra"], **common)
    except Exception as e:
        log.error(f"Versand-Wiederholung: {e}")

def send_apprise(title, body, urls, mention="", html_body=None, depot_id=None, watchlist_id=None, kind=None,
                 log_type="alert", log_extra=None):
    """log_type steuert den Verlauf-Typ des add_log-Eintrags (Default "alert").
    Testnachrichtigungen übergeben "test", damit sie im Verlauf als ✅ Test erscheinen
    statt wie ein echter Alarm auszusehen — vorher wurde jeder Versand pauschal als
    "alert" geloggt und der Frontend-Typ "test" war faktisch tot."""
    # Nur erlaubte Dienste versenden (v2.8.40): schützt auch vor URLs, die vor der
    # Erlaubnisliste bereits gespeichert wurden — sie werden übersprungen statt gesendet.
    allowed = []
    for u in urls or []:
        if _apprise_scheme(u) in _APPRISE_ALLOWED_SCHEMES:
            allowed.append(u)
        else:
            log.warning(f"Apprise-URL übersprungen (Dienst nicht erlaubt): {mask_apprise_url(u)['masked']}")
    urls = allowed
    if not urls: return False
    try:
        ok, first_ok, pending = True, True, []
        ep = {"logged": False}   # gemeinsamer Zustand der Wiederholungen dieses Versands (siehe _apprise_retry_job)
        for u in urls:
            # Pro URL festhalten, ob und warum der Versand scheitert (Hinweis-Center, seit v2.8.47);
            # eine kaputte URL bricht die übrigen nicht mehr ab.
            u_ok, reason = _send_one_url(u, title, body, mention, html_body)
            retrying = False
            if not u_ok:
                first_ok = False
                log.warning(f"Apprise-Versand fehlgeschlagen ({mask_apprise_url(u)['masked']}): {reason or 'kein Grund bekannt'}")
                # Vorübergehender Fehler (kein Auth-Fehler): später nochmal versuchen (seit v2.8.49).
                # Testnachrichten nie — dort will der Nutzer sofort das echte Ergebnis sehen.
                if log_type != "test" and _is_retriable(reason) and _users_for_url(u):
                    retrying = _schedule_apprise_retry({
                        "url": u, "title": title, "body": body, "mention": mention, "html_body": html_body,
                        "depot_id": depot_id, "watchlist_id": watchlist_id, "kind": kind,
                        "log_type": log_type, "log_extra": log_extra, "attempt": 2, "ep": ep})
                if retrying: pending.append(mask_apprise_url(u)["masked"])
                else: ok = False
            _issues_record_send(u, u_ok, reason, retrying=retrying)
        log_body = body
        if pending:
            mins = max(1, round(_NOTIFY_RETRY_DELAYS[0] / 60))
            log_body = f"{body}\n\n↻ Versand an {', '.join(pending)} fehlgeschlagen – neuer Versuch in {mins} Min."
        add_log(log_type, title, log_body, first_ok, depot_id=depot_id, watchlist_id=watchlist_id, kind=kind, extra=log_extra)
        # True auch, wenn nur Wiederholungen offen sind: die Zustellung ist übergeben, Aufrufer
        # (z.B. Trendwechsel-Dedupe) sollen nicht zusätzlich selbst erneut senden.
        return ok
    except Exception as e:
        log.error(f"Apprise: {e}")
        add_log(log_type, title, body, False, depot_id=depot_id, watchlist_id=watchlist_id, kind=kind, extra=log_extra)
        return False

# ── Stock helpers ─────────────────────────────────────────────────
def _make_stock(data, old=None):
    """
    Erstellt einen aktualisierten Stock-Dict aus frischen Yahoo-Daten.
    Parqet-Felder (isin, buy_price_eur, shares) und user-Felder werden explizit erhalten.
    """
    base = old or {}
    return {
        **base,
        "current_eur":   data["current_eur"],
        "current_orig":  data.get("current_orig"),
        "ath_eur":       max(data["ath_eur"], base.get("ath_eur", 0)),
        "currency":      data["currency"],
        "market_time":   data.get("market_time"),
        "perf_1d":       data.get("perf_1d"),
        "day_ref_eur":   data.get("day_ref_eur"),
        "day_ref_date":  data.get("day_ref_date"),
        "week_ref_eur":  data.get("week_ref_eur"),
        "week_ref_date": data.get("week_ref_date"),
        "perf_1w":       data.get("perf_1w"),
        "perf_1m":       data.get("perf_1m"),
        "perf_3m":       data.get("perf_3m"),
        "perf_1y":       data.get("perf_1y"),
        "perf_3y":       data.get("perf_3y"),
        "week52_high":   data.get("week52_high"),
        "week52_low":    data.get("week52_low"),
        "sma50":          data.get("sma50"),
        "sma200":         data.get("sma200"),
        "sma_cross_type": data.get("sma_cross_type"),
        "sma_cross_date": data.get("sma_cross_date"),
        "sma_cross_age":  data.get("sma_cross_age"),
        "div_12m":        data.get("div_12m"),
        "div_yield":      data.get("div_yield"),
        # Parqet-Felder explizit beibehalten (nicht durch **base überschreiben lassen)
        "isin":          base.get("isin"),
        "buy_price_eur": base.get("buy_price_eur"),
        "shares":        base.get("shares"),
        "updated":       _now().strftime("%d.%m.%Y %H:%M"),
        "ath_date":      data.get("ath_date") if data.get("ath_eur",0) >= base.get("ath_eur",0) else (base.get("ath_date") or data.get("ath_date")),
    }

def _fetch_prices(stocks, price_cache=None, progress_key=None):
    """Phase 1: Kurse holen und Stocks aktualisieren — noch keine Benachrichtigungen.
    Sammelt nebenbei Aktien, die in diesem Durchlauf ein NEUES ATH erreicht haben
    UND dafür den ATH-Alarm aktiviert haben (ath_alert_enabled).
    price_cache: optionaler Dict {ticker: data | {"_error": str}} — wird innerhalb
    eines refresh_all_depots-Zyklus depot-übergreifend geteilt, damit identische
    Ticker nur einmal bei Yahoo abgefragt werden.
    progress_key: optionaler Key (Depot-ID) — wenn gesetzt, wird der Fortschritt pro
    Aktie in _refresh_progress mitgeschrieben (Fortschrittsbalken beim manuellen
    Refresh; der Scheduler übergibt keinen Key)."""
    ok_list, err_list, ath_hits = [], [], []
    if progress_key:
        _refresh_progress[progress_key] = {"done": 0, "total": len(stocks),
                                           "current": "", "active": True}
    for i, s in enumerate(stocks):
        ticker = s["ticker"]
        if progress_key:
            _refresh_progress[progress_key].update(done=i, current=s.get("name", ticker))

        # ── Kurs aus Cache lesen oder frisch von Yahoo holen ──────
        if price_cache is not None and ticker in price_cache:
            cached = price_cache[ticker]
            if isinstance(cached, dict) and "_error" in cached:
                # Fehler aus einem früheren Depot gecacht — nicht wiederholen
                err_list.append(f"{s['name']}: {cached['_error']}")
                continue
            # Cache-Hit mit gültigen Daten — kein Yahoo-Call nötig
            data = cached
            _health_stats["cache_hits_total"] += 1
            _health_stats["last_refresh_stats"]["cached"] += 1
        else:
            # Cache-Miss — Yahoo abfragen
            yh = _health_stats["sources"]["yahoo"]
            yh["calls"] += 1
            _health_stats["last_refresh_stats"]["fresh"] += 1
            _t0 = time_mod.monotonic()
            try:
                data = fetch_stock_data(ticker)
            except Exception as e:
                latency_ms = (time_mod.monotonic() - _t0) * 1000
                log.error(f"{s['name']}: {e}")
                err_list.append(f"{s['name']}: {e}")
                yh["failed"] += 1
                yh["avg_latency_ms"] = round(latency_ms, 0) if yh["calls"] == 1 \
                    else round(yh["avg_latency_ms"] * 0.8 + latency_ms * 0.2, 0)
                yh["last_call"]  = _now_iso()
                yh["last_error"] = str(e)[:160]
                _health_stats["last_refresh_had_errors"] = True
                _health_stats["recent_errors"].append({
                    "time":   _now_iso(),
                    "source": "yahoo",
                    "ticker": ticker,
                    "reason": str(e)[:120],
                })
                # Ring-Buffer: max. 20 Einträge behalten
                if len(_health_stats["recent_errors"]) > 20:
                    _health_stats["recent_errors"] = _health_stats["recent_errors"][-20:]
                if price_cache is not None:
                    price_cache[ticker] = {"_error": str(e)}
                continue
            latency_ms = (time_mod.monotonic() - _t0) * 1000
            yh["avg_latency_ms"] = round(latency_ms, 0) if yh["calls"] == 1 \
                else round(yh["avg_latency_ms"] * 0.8 + latency_ms * 0.2, 0)
            yh["last_call"] = _now_iso()
            if price_cache is not None:
                price_cache[ticker] = data

        # ── Daten auf Stock-Objekt anwenden ───────────────────────
        try:
            old_ath   = float(s.get("ath_eur") or 0)
            stocks[i] = _make_stock(data, s)
            new_ath   = float(stocks[i].get("ath_eur") or 0)
            # old_ath > 0 verhindert einen Fehlalarm beim allerersten Refresh
            # einer neu hinzugefügten Aktie (da hätte sie ja noch gar kein
            # "bisheriges" ATH zum Vergleich)
            if stocks[i].get("ath_alert_enabled") and old_ath > 0 and new_ath > old_ath + 0.001:
                ath_hits.append({**stocks[i], "_prev_ath": old_ath})
            # Sektor auto-holen wenn noch nicht gesetzt
            if not stocks[i].get("sector"):
                sec = fetch_sector_from_yahoo(ticker)
                if sec:
                    stocks[i]["sector"] = sec
                    log.info(f"Sektor gesetzt: {s['name']} → {sec}")
            ok_list.append(s["name"])
        except Exception as e:
            log.error(f"{s['name']}: {e}")
            err_list.append(f"{s['name']}: {e}")
    if progress_key:
        # Schleife fertig — Benachrichtigungen + Save folgen noch (Frontend zeigt
        # in dieser Phase "Speichere…", solange active=True und done==total).
        _refresh_progress[progress_key].update(done=len(stocks), current="")
    return stocks, ok_list, err_list, ath_hits

def build_ath_reached_html(stock, prev_ath):
    """HTML-Version der Neues-ATH-Benachrichtigung, im Stil der anderen Alarm-Mails
    (analog build_alert_html), aber positiv/grün statt rot."""
    link_html = _app_link_html()
    return f"""<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:600px;margin:0 auto;padding:20px;color:#1e293b">
    <div style="background:#22c55e;color:#fff;padding:16px 20px;border-radius:10px 10px 0 0">
      <h2 style="margin:0;font-size:18px">🎉 Neues Allzeithoch</h2>
    </div>
    <div style="background:#fff;border:1px solid #e2e8f0;border-top:none;padding:20px;border-radius:0 0 10px 10px">
      <h3 style="margin:0 0 4px">{_h(stock.get('name'))} <span style="color:#94a3b8;font-weight:400;font-size:13px">({_h(stock.get('ticker'))})</span></h3>
      <table style="width:100%;border-collapse:collapse;margin-top:12px">
        <tr><td style="padding:4px 8px;color:#64748b">Neues ATH</td><td style="padding:4px 8px;font-weight:600;color:#22c55e">{stock['ath_eur']:.2f} €</td></tr>
        <tr style="background:#f9fafb"><td style="padding:4px 8px;color:#64748b">Bisheriges ATH</td><td style="padding:4px 8px;font-weight:600">{prev_ath:.2f} €</td></tr>
        <tr><td style="padding:4px 8px;color:#64748b">Kursstand</td><td style="padding:4px 8px;color:#94a3b8;font-size:12px">{_h(stock.get('market_time') or '—')}</td></tr>
      </table>
      {link_html}
    </div>
    <p style="font-size:11px;color:#94a3b8;text-align:center;margin-top:12px">Gesendet von DepotRadar</p>
    </body></html>"""

def send_ath_alerts(hits, label, urls, mention="", depot_id=None, watchlist_id=None):
    """Sendet für jede Aktie in hits (neues ATH + ath_alert_enabled) eine eigene
    Benachrichtigung. Anders als die Discount-Alarme braucht das keinen
    Bestätigungsmodus — ein neues ATH ist ein eindeutiges, einmaliges Ereignis."""
    if not urls: return
    for s in hits:
        prev_ath = s.get("_prev_ath", 0)
        title = f"🎉 Neues ATH: {s['name']} ({s['ticker']})"
        # Bestand/Beobachtung-Label steht als erste Body-Zeile statt im Titel —
        # gleiches Prinzip wie beim Discount-Alarm (siehe check_and_notify).
        body  = (f"{label}\n\n"
                 f"Neues ATH:      {s['ath_eur']:.2f} EUR\n"
                 f"Bisheriges ATH: {prev_ath:.2f} EUR\n"
                 f"Kursstand:      {s.get('market_time', '—')}")
        html_body = build_ath_reached_html(s, prev_ath)
        try:
            send_apprise(title, body, urls, mention=mention, html_body=html_body,
                         depot_id=depot_id, watchlist_id=watchlist_id, kind="ath")
        except Exception as e:
            log.error(f"ATH-Alarm {s.get('name','?')}: {e}")


# ── Trendwechsel (Golden/Death Cross) ─────────────────────────────
def _cross_confirmed(stock, prefs):
    """True, wenn der Cross der Aktie die konfigurierte Bestätigungsdauer (Handelstage seit
    Kreuzung) erreicht hat. Da sma_cross_* immer die JÜNGSTE Kreuzung beschreibt, ist ein Cross
    mit Alter ≥ N automatisch seit N Tagen nicht wieder gekippt."""
    age = stock.get("sma_cross_age")
    return bool(stock.get("sma_cross_type") and stock.get("sma_cross_date") and age is not None
                and age >= prefs["cross_confirm_days"])

def _cross_discount_line(stock, prefs):
    """Zusatzzeile für den Discount-Alarm ("🔀 Death Cross aktiv (seit 28.09.2026)") — nur wenn
    aktiviert, der Cross bestätigt und höchstens _CROSS_DISCOUNT_DAYS Kalendertage alt ist."""
    if not prefs["cross_in_discount"] or not _cross_confirmed(stock, prefs):
        return ""
    try:
        d = datetime.strptime(stock["sma_cross_date"], "%Y-%m-%d")
    except (TypeError, ValueError):
        return ""
    if (_now() - d).days > _CROSS_DISCOUNT_DAYS:
        return ""
    name = "Golden Cross" if stock["sma_cross_type"] == "golden" else "Death Cross"
    return f"🔀 {name} aktiv (seit {d.strftime('%d.%m.%Y')})"

def _cross_age_text(age):
    return "1 Handelstag" if age == 1 else f"{age} Handelstagen"

def build_cross_html(stock, label, ctype, age):
    """HTML-Version der Trendwechsel-Meldung für E-Mail-Versand."""
    golden = ctype == "golden"
    color  = "#22c55e" if golden else "#ef4444"
    name   = "Golden Cross" if golden else "Death Cross"
    meaning = ("SMA50 hat den SMA200 von unten gekreuzt – ein Hinweis auf einen entstehenden Aufwärtstrend."
               if golden else
               "SMA50 hat den SMA200 von oben gekreuzt – ein Hinweis auf einen entstehenden Abwärtstrend.")
    link_html = _app_link_html()
    s50  = stock.get("sma50");  s200 = stock.get("sma200")
    sma_row = (f'<tr style="background:#f9fafb"><td style="padding:4px 8px;color:#64748b">SMA50 / SMA200</td>'
               f'<td style="padding:4px 8px;font-weight:600">{s50:.2f} € / {s200:.2f} €</td></tr>') if s50 and s200 else ""
    return f"""<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:600px;margin:0 auto;padding:20px;color:#1e293b">
    <div style="background:{color};color:#fff;padding:16px 20px;border-radius:10px 10px 0 0">
      <h2 style="margin:0;font-size:18px">🔀 {name} — {_h(label)}</h2>
      <div style="opacity:.85;font-size:13px;margin-top:4px">bestätigt seit {_cross_age_text(age)}</div>
    </div>
    <div style="background:#fff;border:1px solid #e2e8f0;border-top:none;padding:20px;border-radius:0 0 10px 10px">
      <h3 style="margin:0 0 4px">{_h(stock.get('name'))} <span style="color:#94a3b8;font-weight:400;font-size:13px">({_h(stock.get('ticker'))})</span></h3>
      <p style="margin:8px 0">{meaning}</p>
      <table style="width:100%;border-collapse:collapse;margin-top:12px">
        <tr><td style="padding:4px 8px;color:#64748b">Aktueller Kurs</td><td style="padding:4px 8px;font-weight:600">{stock['current_eur']:.2f} €</td></tr>
        {sma_row}
      </table>
      <p style="font-size:12px;color:#94a3b8;margin-top:16px">Trendindikator, keine Anlageempfehlung.</p>
      {link_html}
    </div>
    <p style="font-size:11px;color:#94a3b8;text-align:center;margin-top:12px">Gesendet von DepotRadar</p>
    </body></html>"""

def check_cross_notify(stock, label, urls, mention, prefs, depot_id=None, watchlist_id=None):
    """Meldet einen frisch bestätigten Golden/Death Cross genau einmal je Kreuzung und gibt den
    neuen Wert für stock["last_notified_cross"] ("typ:datum") zurück.
    - Bestätigung: Alter (Handelstage seit Kreuzung) ≥ cross_confirm_days des Users.
    - Meldefenster: nur bis N + _CROSS_NOTIFY_WINDOW Handelstage — ältere Crosses (z.B. beim
      ersten Start nach dem Update) lösen nichts aus.
    - Mit Push-Schalter: eigene Nachricht (Verlauf-Typ "cross"); schlägt der Versand fehl, bleibt
      der Cross unmarkiert und wird im Fenster erneut versucht.
    - Nur Zusammenfassung: Verlauf-Eintrag ohne Versand — die Tageszusammenfassung wertet
      kind="cross" aus. Ohne Push und ohne Zusammenfassung passiert nichts."""
    prev = stock.get("last_notified_cross")
    if not urls or not (prefs["cross_push"] or prefs["cross_digest"]) or not _cross_confirmed(stock, prefs):
        return prev
    ctype, cdate, age = stock["sma_cross_type"], stock["sma_cross_date"], stock["sma_cross_age"]
    key = f"{ctype}:{cdate}"
    if key == prev or age > prefs["cross_confirm_days"] + _CROSS_NOTIFY_WINDOW:
        return prev
    golden  = ctype == "golden"
    title   = f"🔀 {'Golden' if golden else 'Death'} Cross: {stock['name']} ({stock['ticker']})"
    meaning = ("SMA50 hat den SMA200 von unten gekreuzt" if golden else "SMA50 hat den SMA200 von oben gekreuzt")
    trend   = "Aufwärtstrend" if golden else "Abwärtstrend"
    s50, s200 = stock.get("sma50"), stock.get("sma200")
    sma_line = f"\nSMA50: {s50:.2f} EUR · SMA200: {s200:.2f} EUR" if s50 and s200 else ""
    link     = f"\n\n{APP_URL}" if APP_URL else ""
    body = (f"{label}\n\n"
            f"{meaning} (bestätigt seit {_cross_age_text(age)}) – ein Hinweis auf einen entstehenden {trend}.\n\n"
            f"Kurs: {stock['current_eur']:.2f} EUR{sma_line}\n"
            f"Trendindikator, keine Anlageempfehlung.{link}")
    extra = {"cross_type": ctype, "cross_age": age}
    if prefs["cross_push"]:
        ok = send_apprise(title, body, urls, mention=mention, html_body=build_cross_html(stock, label, ctype, age),
                          depot_id=depot_id, watchlist_id=watchlist_id, kind="cross", log_type="cross", log_extra=extra)
        return key if ok else prev
    add_log("cross", title, body, True, depot_id=depot_id, watchlist_id=watchlist_id, kind="cross", extra=extra)
    return key

# ── Zielkurs (nur Watchlists, seit v2.8.59) ───────────────────────
# Pro Watchlist-Aktie optional `target_price` (EUR). Fällt der Kurs auf oder unter das Ziel, geht
# genau eine Meldung raus (Verlauf-Typ "target"); danach ist das Ziel "ausgelöst"
# (`target_notified`) und wird erst wieder scharf, wenn der Kurs über das Ziel steigt oder das
# Ziel geändert/gelöscht wird. `target_hit_at` merkt sich nur für die Anzeige, seit wann der Kurs
# unter dem Ziel liegt. Die Prüfung nutzt die ohnehin geholten Kurse — kein zusätzlicher Yahoo-Call.
_TARGET_PRICE_MAX = 1_000_000_000

def _clear_target_state(stock):
    stock.pop("target_notified", None)
    stock.pop("target_hit_at", None)

def build_target_html(stock, label, cur, tp, under_pct, ath_dist):
    """HTML-Version der Zielkurs-Meldung für E-Mail-Versand."""
    link_html = _app_link_html()
    under = "genau auf dem Ziel" if cur == tp else f"{under_pct:.1f}% unter dem Ziel"
    ath_row = (f'<tr style="background:#f9fafb"><td style="padding:4px 8px;color:#64748b">Abstand zum ATH</td>'
               f'<td style="padding:4px 8px;font-weight:600">-{ath_dist:.1f}%</td></tr>') if ath_dist is not None else ""
    return f"""<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:600px;margin:0 auto;padding:20px;color:#1e293b">
    <div style="background:#22c55e;color:#fff;padding:16px 20px;border-radius:10px 10px 0 0">
      <h2 style="margin:0;font-size:18px">🎯 Zielkurs erreicht — {_h(label)}</h2>
      <div style="opacity:.85;font-size:13px;margin-top:4px">{under}</div>
    </div>
    <div style="background:#fff;border:1px solid #e2e8f0;border-top:none;padding:20px;border-radius:0 0 10px 10px">
      <h3 style="margin:0 0 4px">{_h(stock.get('name'))} <span style="color:#94a3b8;font-weight:400;font-size:13px">({_h(stock.get('ticker'))})</span></h3>
      <table style="width:100%;border-collapse:collapse;margin-top:12px">
        <tr><td style="padding:4px 8px;color:#64748b">Aktueller Kurs</td><td style="padding:4px 8px;font-weight:600">{cur:.2f} €</td></tr>
        <tr style="background:#f9fafb"><td style="padding:4px 8px;color:#64748b">Zielkurs</td><td style="padding:4px 8px;font-weight:600">{tp:.2f} €</td></tr>
        {ath_row}
        <tr><td style="padding:4px 8px;color:#64748b">Kursstand</td><td style="padding:4px 8px;color:#94a3b8;font-size:12px">{_h(stock.get('market_time') or '—')}</td></tr>
      </table>
      {link_html}
    </div>
    <p style="font-size:11px;color:#94a3b8;text-align:center;margin-top:12px">Gesendet von DepotRadar</p>
    </body></html>"""

def check_target_notify(stock, label, urls, mention="", notify=True, watchlist_id=None):
    """Prüft den Zielkurs einer Watchlist-Aktie und meldet das Erreichen genau einmal.
    - Kurs über dem Ziel: Zustand zurücksetzen (Ziel ist wieder scharf).
    - Kurs auf/unter dem Ziel: `target_hit_at` setzen (Anzeige "seit …"); gesendet wird nur, wenn
      `notify` (Benachrichtigungen der Watchlist an), URLs vorhanden und noch nicht gemeldet.
    - Schlägt der Versand fehl, bleibt `target_notified` ungesetzt: nächster Refresh versucht es erneut.
    Verändert den Stock-Dict direkt; der Aufrufer speichert."""
    try:
        tp  = float(stock.get("target_price") or 0)
        cur = float(stock.get("current_eur"))
    except (TypeError, ValueError):
        return
    if tp <= 0:
        return
    if cur > tp:
        _clear_target_state(stock)
        return
    if not stock.get("target_hit_at"):
        stock["target_hit_at"] = _now().strftime("%d.%m.%Y %H:%M")
    if stock.get("target_notified") or not notify or not urls:
        return
    under_pct = (tp - cur) / tp * 100
    ath       = float(stock.get("ath_eur") or 0)
    ath_dist  = (ath - cur) / ath * 100 if ath > 0 else None
    under     = "Kurs liegt genau auf dem Ziel" if cur == tp else f"{under_pct:.1f}% unter dem Ziel"
    link      = f"\n\n{APP_URL}" if APP_URL else ""
    ath_line  = f"\nATH-Abstand:     -{ath_dist:.1f}%" if ath_dist is not None else ""
    title = f"🎯 Zielkurs erreicht: {stock['name']} ({stock['ticker']})"
    body  = (f"{label}\n\n"
             f"Aktueller Kurs:  {cur:.2f} EUR\n"
             f"Zielkurs:        {tp:.2f} EUR\n"
             f"Abstand:         {under}{ath_line}\n"
             f"Kursstand:       {stock.get('market_time', '—')}{link}")
    ok = send_apprise(title, body, urls, mention=mention,
                      html_body=build_target_html(stock, label, cur, tp, under_pct, ath_dist),
                      watchlist_id=watchlist_id, kind="target", log_type="target",
                      log_extra={"target_price": tp})
    if ok:
        stock["target_notified"] = True

def _send_notifications(stocks, label, urls, buy_budget, nachkauf_set, sector_gap_set=None, mention="", confirm=False, depot_id=None, watchlist_id=None, cross_prefs=None):
    """Phase 2: Benachrichtigungen auslösen nachdem alle Kurse bekannt sind."""
    sector_gap_set = sector_gap_set or set()
    cross_prefs = cross_prefs or get_cross_prefs(None)
    for i, s in enumerate(stocks):
        try:
            is_nk   = s["ticker"] in nachkauf_set
            is_gap  = s["ticker"] in sector_gap_set
            new_blk = check_and_notify(
                s, s["current_eur"], s["ath_eur"],
                label, urls, buy_budget, is_nk, mention, confirm=confirm,
                depot_id=depot_id, watchlist_id=watchlist_id, is_sector_gap=is_gap,
                cross_line=_cross_discount_line(s, cross_prefs)
            )
            stocks[i]["last_notified_block"] = new_blk
        except Exception as e:
            log.error(f"Notify {s.get('name','?')}: {e}")
        try:
            new_cross = check_cross_notify(s, label, urls, mention, cross_prefs,
                                           depot_id=depot_id, watchlist_id=watchlist_id)
            if new_cross is not None:
                stocks[i]["last_notified_cross"] = new_cross
        except Exception as e:
            log.error(f"Cross-Notify {s.get('name','?')}: {e}")
    return stocks

def _refresh_depot(depot, price_cache=None, progress_key=None):
    did       = depot["id"]; dname = depot["name"]
    urls, mention, confirm = resolve_notification_settings(did)
    budget    = depot.get("buy_budget") or None
    threshold = depot_nachkauf_threshold(depot)

    # Der komplette load-modify-save-Zyklus (inkl. der Yahoo-Netzwerk-Calls) läuft
    # unter dem Depot-Lock, damit ein paralleler HTTP-Request auf denselben Bestand
    # (z.B. manueller Stock-Refresh, Parqet-Sync, K-Badge) nicht auf einer veralteten
    # Kopie speichert und so diesen Zyklus überschreibt. Watchlists sind seit der
    # Entkopplung nicht mehr Teil dieses Locks/Zyklus — siehe _refresh_watchlist().
    with depot_lock(did):
        # ── Phase 1: Alle Kurse holen ─────────────────────────────────
        stocks = load_stocks(did)
        stocks, ok, err, ath_hits = _fetch_prices(stocks, price_cache, progress_key)

        # Nachkauf-Set berechnen
        nachkauf_set = calc_nachkauf_set(stocks, threshold)

        # Sektor-Lücke berechnen — Basis ist der eigene Bestand
        sector_gap_set = calc_sector_gap_set(stocks)

        # Benachrichtigungen — nur wenn für dieses Depot aktiviert
        if depot.get("notifications_enabled", True):
            stocks = _send_notifications(stocks, f"Bestand: {dname}", urls, budget, nachkauf_set,
                                          sector_gap_set, mention, confirm, depot_id=did,
                                          cross_prefs=get_cross_prefs(get_depot_user(did)))
            send_ath_alerts(ath_hits, f"Bestand: {dname}", urls, mention, depot_id=did)

        save_stocks(did, stocks)
        return ok, err

def _refresh_watchlist(wl, price_cache=None):
    """Aktualisiert eine einzelne, depot-unabhängige Watchlist. Analog zu
    _refresh_depot, aber ohne Kaufbudget/Sektor-Lücke (keine automatische
    Vergleichsbasis mehr seit der Entkopplung vom Depot) und mit eigenem Lock.
    Die Nachkauf-Schwelle ist für Watchlists nicht einstellbar (Standardwert aus
    calc_nachkauf_set): eine Watchlist enthält in aller Regel keine Positionen mit
    Einstandskurs/Stückzahl, ohne die der Nachkauf-Filter ohnehin nicht greift."""
    wl_id = wl["id"]
    urls, mention, confirm = resolve_watchlist_notification_settings(wl_id)

    with watchlist_lock(wl_id):
        wls = load_wl_stocks(wl_id)
        wls, ok, err, ath_hits = _fetch_prices(wls, price_cache)

        nachkauf_set = calc_nachkauf_set(wls)

        if wl.get("notifications_enabled", True):
            wls = _send_notifications(wls, f"Beobachtung: {wl['name']}", urls, None, nachkauf_set,
                                       None, mention, confirm, watchlist_id=wl_id,
                                       cross_prefs=get_cross_prefs(get_watchlist_user(wl_id)))
            send_ath_alerts(ath_hits, f"Beobachtung: {wl['name']}", urls, mention, watchlist_id=wl_id)

        # Zielkurse prüfen (seit v2.8.59). Der Zustand (target_hit_at/target_notified) wird auch bei
        # ausgeschalteten Benachrichtigungen geführt, gesendet wird dann aber nichts.
        for s in wls:
            try:
                check_target_notify(s, f"Beobachtung: {wl['name']}", urls, mention,
                                    notify=wl.get("notifications_enabled", True), watchlist_id=wl_id)
            except Exception as e:
                log.error(f"Zielkurs {s.get('name','?')}: {e}")

        save_wl_stocks(wl_id, wls)
        return ok, err

def take_snapshot():
    """Erstellt einen täglichen Portfolio-Snapshot (einmal pro Tag beim Auto-Refresh)."""
    today = _now().strftime("%Y-%m-%d")
    snaps = load_snapshots()
    if any(s["date"] == today for s in snaps):
        return  # Heute bereits gespeichert
    depots   = load_depots()
    entry    = {"date": today, "depots": {}}
    has_data = False
    for dc in depots:
        stocks    = load_stocks(dc["id"])
        total_val = 0.0; total_cost = 0.0
        for s in stocks:
            if s.get("current_eur") and s.get("shares"):
                total_val  += s["current_eur"] * s["shares"]
                if s.get("buy_price_eur"):
                    total_cost += s["buy_price_eur"] * s["shares"]
        if total_val > 0:
            entry["depots"][dc["id"]] = {
                "name":  dc["name"],
                "value": round(total_val, 2),
                "cost":  round(total_cost, 2) if total_cost else None,
            }
            has_data = True
    if has_data:
        snaps.append(entry)
        # Max. 5 Jahre aufbewahren
        cutoff = (_now() - timedelta(days=1825)).strftime("%Y-%m-%d")
        snaps  = [s for s in snaps if s["date"] >= cutoff]
        save_snapshots(snaps)
        log.info(f"Portfolio-Snapshot erstellt: {today}")

def refresh_all_depots(trigger="auto"):
    _t0        = time_mod.monotonic()
    depots     = load_depots()
    watchlists = load_watchlists()
    total_ok, total_err = [], []
    _health_stats["total_refreshes"] += 1
    _health_stats["last_refresh_stats"]     = {"fresh": 0, "cached": 0}
    _health_stats["last_refresh_had_errors"] = False  # Pro Zyklus zurücksetzen
    price_cache = {}  # Depot- und Watchlist-übergreifender Kurs-Cache für diesen Zyklus
    for depot in depots:
        ok, err = _refresh_depot(depot, price_cache)
        total_ok += ok; total_err += err
    for wl in watchlists:
        ok, err = _refresh_watchlist(wl, price_cache)
        total_ok += ok; total_err += err
    label = "Automatisch" if trigger == "auto" else "Manuell"
    add_log(f"{trigger}_refresh", f"{label}er Refresh",
            f"Depots: {len(depots)} | Watchlists: {len(watchlists)} | OK: {len(total_ok)} | Fehler: {len(total_err)}",
            len(total_err) == 0)
    if trigger == "auto":
        take_snapshot()
    _persist_health_stats()
    if trigger == "auto":
        # Ausfall-Erkennung nur nach automatischen Zyklen; darf den Refresh nie stören.
        try: _evaluate_outages()
        except Exception as e: log.warning(f"Ausfall-Erkennung fehlgeschlagen: {e}")
    # Job-Statistik fürs System-Status-Dashboard — nur für den automatischen (Scheduler-)Lauf,
    # ein manueller "Kurse aktualisieren"-Klick soll die Job-Zeile nicht verfälschen.
    if trigger == "auto":
        _job_stats["kurs_refresh"] = {
            "last_run":    _now_iso(),
            "duration_ms": round((time_mod.monotonic() - _t0) * 1000),
            "success":     len(total_err) == 0,
            "detail":      f"{len(total_ok)} OK, {len(total_err)} Fehler",
        }

# ── Scheduler ─────────────────────────────────────────────────────
scheduler = BackgroundScheduler(daemon=True)
_last_refresh = None; _start_of_day_done = None

def _restore_health_stats():
    """Lädt persistierte Zähler aus health.json beim Start — damit kumulative Statistiken
    Container-Neustarts überleben. Nur calls/failed pro Datenquelle werden geladen;
    avg_latency_ms/last_call/last_error, recent_errors und last_refresh_stats bleiben
    absichtlich In-Memory. Migration: ein health.json aus der Zeit vor dem sources-Dict
    (nur total_yahoo_calls/failed_yahoo_calls flach) wird automatisch übernommen."""
    persisted = load_health()
    _health_stats["total_refreshes"]  = persisted.get("total_refreshes",  0)
    _health_stats["cache_hits_total"] = persisted.get("cache_hits_total", 0)
    src_persisted = persisted.get("sources", {})
    if not src_persisted and ("total_yahoo_calls" in persisted or "failed_yahoo_calls" in persisted):
        src_persisted = {"yahoo": {"calls":  persisted.get("total_yahoo_calls",  0),
                                    "failed": persisted.get("failed_yahoo_calls", 0)}}
    for src, st in _health_stats["sources"].items():
        p = src_persisted.get(src, {})
        st["calls"]  = p.get("calls",  0)
        st["failed"] = p.get("failed", 0)
    # Ausfall-Erkennung: die eben geladenen kumulativen Zähler sind die Basislinie — sonst
    # würde die erste Bewertung nach dem Start die gesamte Historie als "neue" Aufrufe werten.
    _reset_outage_baselines()

def _reset_outage_baselines():
    """Setzt Zähler-Basislinie und Streak der Ausfall-Erkennung auf den aktuellen Stand."""
    for src in _OUTAGE_SOURCES:
        st = _health_stats["sources"].get(src, {})
        _outage_state[src] = {"streak": 0, "since": None, "alerted": False,
                              "base_calls": st.get("calls", 0), "base_failed": st.get("failed", 0),
                              "base_auth": st.get("auth_failed", 0)}

# ── Ausfall-Erkennung & Admin-Push (seit v2.8.39) ─────────────────
def _fmt_duration(seconds):
    """Menschenlesbare Dauer für Meldungen: '3 h 5 min', '25 min', '1 d 2 h'."""
    total_min = int(seconds // 60)
    if total_min < 1:
        return "weniger als 1 min"
    hours, mins = divmod(total_min, 60)
    days, hours = divmod(hours, 24)
    parts = []
    if days:  parts.append(f"{days} d")
    if hours: parts.append(f"{hours} h")
    if mins and not days: parts.append(f"{mins} min")
    return " ".join(parts)

def _fmt_clock(ts):
    """Uhrzeit (bei anderem Kalendertag mit Datum) eines Epoch-Zeitstempels in der App-Zeitzone."""
    try:
        tz  = pytz.timezone(load_settings().get("timezone", "Europe/Berlin"))
        dt  = datetime.fromtimestamp(ts, tz)
        return dt.strftime("%H:%M") if dt.date() == datetime.now(tz).date() else dt.strftime("%d.%m. %H:%M")
    except Exception:
        return "?"

def _send_admin_alert(title, body):
    """Schickt eine System-Meldung ausschließlich an die Admins (ADMIN_USERS) über deren
    Apprise-URLs — ein einziger Versand über die vereinigten, deduplizierten URLs (gleiche
    Empfänger würden sonst mehrfach benachrichtigt). Ignoriert notifications_enabled, wie
    die Reconnect-Meldung. Verlauf-Typ "system" (bestehendes Label, kein neues nötig).
    Ohne Admin mit URL landet die Meldung nur im Verlauf (success=False, damit sichtbar)."""
    try:
        urls, mentions = [], []
        for u in load_users():
            if not is_admin_user(u): continue
            for url in u.get("apprise_urls", []) or []:
                if url not in urls: urls.append(url)
            m = (u.get("notification_mention") or "").strip()
            if m and m not in mentions: mentions.append(m)
        if urls:
            send_apprise(title, body, urls, mention=" ".join(mentions), log_type="system")
        else:
            add_log("system", title,
                    body + "\n(Kein Admin mit Benachrichtigungs-URL — Meldung nur im Verlauf)", success=False)
    except Exception as e:
        log.error(f"Admin-Meldung fehlgeschlagen: {e}")

def _evaluate_outages():
    """Bewertet nach einem automatischen Refresh-Zyklus jede Datenquelle anhand der Aufrufe
    seit der letzten Bewertung (Differenz der kumulativen calls/failed-Zähler — _fetch_prices
    und die Quellen-Aufrufer bleiben unangetastet). Ein Zyklus gilt als gestört, wenn mindestens
    _OUTAGE_FAIL_RATIO der Aufrufe fehlschlug (und mindestens 2, bzw. bei nur 1 Aufruf dieser —
    ein einzelner toter Ticker ist kein Ausfall). Zyklen ohne Aufrufe der Quelle geben kein
    Urteil ab (Streak bleibt unverändert). Token-/401-Fehler (Parqet) zählen nicht mit.
    Übergänge: Streak erreicht Schwelle → eine Störungsmeldung; danach ein gesunder Zyklus →
    eine Entwarnung mit Dauer. Dazwischen bleibt es still."""
    now = time_mod.time()
    for src, cfg in _OUTAGE_SOURCES.items():
        st = _health_stats["sources"].get(src)
        if not st: continue
        s          = _outage_state[src]
        auth_total = st.get("auth_failed", 0)
        d_calls    = max(0, st["calls"]  - s["base_calls"])
        d_failed   = max(0, st["failed"] - s["base_failed"])
        d_auth     = max(0, auth_total   - s["base_auth"])
        s["base_calls"], s["base_failed"], s["base_auth"] = st["calls"], st["failed"], auth_total
        calls  = d_calls  - d_auth       # 401-Aufrufe weder als Erfolg noch als Fehlschlag werten
        failed = d_failed - d_auth
        if calls <= 0:
            continue
        bad = failed >= min(2, calls) and failed / calls >= _OUTAGE_FAIL_RATIO
        if bad:
            if s["streak"] == 0:
                s["since"] = now
            s["streak"] += 1
            if s["streak"] >= cfg["threshold"] and not s["alerted"]:
                s["alerted"] = True
                err = st.get("last_error") or "unbekannt"
                _send_admin_alert(
                    f"{cfg['icon']} {cfg['label']} gestört",
                    f"{cfg['impact']}\n\n"
                    f"Seit ca. {_fmt_clock(s['since'])} Uhr in {s['streak']} Refresh-Zyklen in Folge "
                    f"überwiegend fehlgeschlagen.\nLetzter Fehler: {err}")
                log.warning(f"Datenquelle {src} gestört seit {_fmt_clock(s['since'])} — Admin-Meldung gesendet")
        else:
            if s["alerted"]:
                _send_admin_alert(
                    f"✅ {cfg['label']} wieder erreichbar",
                    f"Ausfall: {_fmt_duration(now - s['since'])} (seit ca. {_fmt_clock(s['since'])} Uhr).")
                log.info(f"Datenquelle {src} wieder erreichbar")
            s["streak"], s["since"], s["alerted"] = 0, None, False

def stall_watchdog_check():
    """Läuft alle 5 Minuten: erkennt einen stillstehenden Kurs-Refresh, den die Zähler-basierte
    Ausfall-Erkennung nicht sehen kann (sie läuft nur, wenn ein Zyklus überhaupt endet — bei
    hängendem Scheduler oder blockiertem Lock kommt kein Zyklusende mehr). Referenz ist das
    Ende des letzten automatischen Refreshs (_job_stats), frühestens der heutige Beginn der
    Handelszeit bzw. der App-Start — sonst würde der Refresh von gestern Abend morgens als
    Stillstand gelten. Alarm nur in der Handelszeit; die Entwarnung kommt, sobald wieder ein
    Zyklus durchgelaufen ist (auch außerhalb der Handelszeit)."""
    try:
        now  = time_mod.time()
        last = (_job_stats.get("kurs_refresh") or {}).get("last_run")
        last_ts = datetime.fromisoformat(last).timestamp() if last else None
        if _stall_state["alerted"]:
            if last_ts and last_ts > _stall_state["alert_ts"]:
                _send_admin_alert(
                    "✅ Kurs-Refresh läuft wieder",
                    f"Stillstand: {_fmt_duration(last_ts - _stall_state['since_ts'])} "
                    f"(seit ca. {_fmt_clock(_stall_state['since_ts'])} Uhr).")
                log.info("Kurs-Refresh läuft wieder — Stillstand beendet")
                _stall_state.update(alerted=False, since_ts=None, alert_ts=None)
            return
        s = load_settings()
        tz, now_dt, _days, sh, sm, _eh, _em = _parse_trading_config(s)
        if not _is_trading_time():
            return
        interval      = s["refresh_interval"]
        trading_start = tz.localize(datetime(now_dt.year, now_dt.month, now_dt.day, sh, sm)).timestamp()
        ref           = max(t for t in (last_ts, trading_start, APP_START_TIME) if t)
        limit         = max(_STALL_FACTOR * interval, _STALL_MIN_SECONDS)
        if now - ref > limit:
            _stall_state.update(alerted=True, since_ts=ref, alert_ts=now)
            last_txt = f"Letzter Lauf: {_fmt_clock(last_ts)} Uhr." if last_ts else "Seit dem App-Start ist noch kein Lauf beendet worden."
            _send_admin_alert(
                "🚨 Kurs-Refresh steht still",
                f"In der Handelszeit ist seit {_fmt_duration(now - ref)} kein automatischer Refresh mehr "
                f"durchgelaufen (erwartet: alle {_fmt_duration(interval)}).\n{last_txt}\n"
                f"Möglicherweise hängt der Scheduler oder ein Datei-Lock.")
            log.warning("Kurs-Refresh-Stillstand erkannt — Admin-Meldung gesendet")
    except Exception as e:
        log.warning(f"stall_watchdog_check fehlgeschlagen: {e}")

def _persist_health_stats():
    """Schreibt kumulative Zähler atomar in health.json. Wird am Ende jedes
    refresh_all_depots-Aufrufs ausgeführt — einmal pro Zyklus statt pro Aufruf; Frankfurter/
    Parqet/OpenFIGI-Zähler werden dadurch nur bis zum nächsten Kurs-Refresh-Zyklus verzögert
    persistiert, sind aber im laufenden Betrieb (Dashboard) sofort aktuell."""
    save_health({
        "total_refreshes":  _health_stats["total_refreshes"],
        "cache_hits_total": _health_stats["cache_hits_total"],
        "sources": {src: {"calls": st["calls"], "failed": st["failed"]}
                    for src, st in _health_stats["sources"].items()},
    })

def _restore_last_refresh():
    """Liest next_refresh_ts aus settings.json und setzt _last_refresh so dass der
    geplante nächste Refresh korrekt eingehalten wird — auch nach Neustart."""
    global _last_refresh
    try:
        raw      = _load_json(SETTINGS_FILE, {})
        next_ts  = raw.get("next_refresh_ts")
        interval = raw.get("refresh_interval", 3600)
        tz       = pytz.timezone(raw.get("timezone", "Europe/Berlin"))
        now_dt   = datetime.now(tz)
        # Migration: falls next_refresh_ts fehlt, aus last_refresh_ts berechnen
        if not next_ts and raw.get("last_refresh_ts"):
            next_ts = float(raw["last_refresh_ts"]) + interval
            log.info("Migration: next_refresh_ts aus last_refresh_ts berechnet")
        if next_ts:
            next_dt = datetime.fromtimestamp(float(next_ts), tz)
            if next_dt > now_dt:
                # Nächster Refresh liegt in der Zukunft — darauf warten
                _last_refresh = next_dt - timedelta(seconds=interval)
                log.info(f"Nächster Refresh geplant: {next_dt.strftime('%d.%m.%Y %H:%M')}")
            else:
                # Nächster Refresh verpasst — sofort nachholen
                _last_refresh = None
                log.info(f"Geplanter Refresh ({next_dt.strftime('%H:%M')}) verpasst — wird sofort nachgeholt")
        else:
            log.info("Kein gespeicherter Refresh-Zeitpunkt — warte volles Intervall")
    except Exception as e:
        log.warning(f"Konnte Refresh-Zeitpunkt nicht wiederherstellen: {e}")

def cleanup_old_logs():
    """Entfernt Verlauf-Einträge die älter als konfigurierte Tage sind."""
    try:
        s        = load_settings()
        days     = s.get("verlauf_retention_days", 60)
        tz       = pytz.timezone(s.get("timezone", "Europe/Berlin"))
        cutoff   = datetime.now(tz) - timedelta(days=days)

        def is_fresh(n):
            t = n.get("time", "")  # Feld heißt "time" nicht "timestamp"
            if not t: return True
            try:
                entry_dt = tz.localize(datetime.strptime(t, "%d.%m.%Y %H:%M:%S"))
                return entry_dt >= cutoff
            except Exception:
                return True  # bei Parse-Fehler behalten

        with file_lock(NOTIF_FILE):   # gleicher Lock wie add_log (seit v2.8.62)
            notifs  = load_notifications()
            before  = len(notifs)
            notifs  = [n for n in notifs if is_fresh(n)]
            removed = before - len(notifs)
            if removed > 0:
                save_notifications(notifs)
        if removed > 0:
            log.info(f"Verlauf bereinigt: {removed} Einträge älter als {days} Tage entfernt")
    except Exception as e:
        log.warning(f"Verlauf-Bereinigung fehlgeschlagen: {e}")

def _parse_trading_config(s):
    """Extrahiert Handelszeitenfelder aus einem geladenen Settings-Dict.
    Gibt (tz, now, days, sh, sm, eh, em) zurück — zentraler Parsing-Punkt
    für _is_trading_time, trading_window_check und get_next_run_info."""
    tz   = pytz.timezone(s["timezone"]); now = datetime.now(tz)
    t    = s["trading"]; days = t.get("days", [0,1,2,3,4])
    sh   = t.get("start_hour", 8);  sm = t.get("start_minute", 0)
    eh   = t.get("end_hour", 23);   em = t.get("end_minute", 0)
    return tz, now, days, sh, sm, eh, em

def _is_trading_time():
    """Gibt True zurück, wenn wir uns gerade innerhalb der konfigurierten Handelszeit befinden."""
    try:
        _, now, days, sh, sm, eh, em = _parse_trading_config(load_settings())
        now_mins = now.hour * 60 + now.minute
        return now.weekday() in days and sh * 60 + sm <= now_mins <= eh * 60 + em
    except Exception:
        return False

def trading_window_check():
    global _last_refresh, _start_of_day_done
    s                              = load_settings()
    _tz, now, days, sh, sm, eh, em = _parse_trading_config(s)  # tz hier ungenutzt (steckt bereits in now)
    interval   = s["refresh_interval"]
    now_mins   = now.hour * 60 + now.minute
    start_mins = sh * 60 + sm; end_mins = eh * 60 + em
    if now.weekday() not in days or now_mins < start_mins or now_mins > end_mins: return
    today = now.date()
    # Nur next_refresh_ts speichern, nicht das ganze (mit Defaults gemischte) Settings-Dict — sonst
    # gingen Migrations-Marker und parallel im Dialog geänderte Werte verloren (seit v2.8.62).
    if now.hour == sh and now.minute == sm and _start_of_day_done != today:
        _start_of_day_done = today; _last_refresh = now.replace(second=0, microsecond=0)
        _save_next_refresh_ts((_last_refresh + timedelta(seconds=interval)).timestamp())
        cleanup_old_logs(); refresh_all_depots("auto"); return
    if _last_refresh is None or (now - _last_refresh).total_seconds() >= interval:
        _last_refresh = now.replace(second=0, microsecond=0)  # auf volle Minute abrunden → kein Drift
        _save_next_refresh_ts((_last_refresh + timedelta(seconds=interval)).timestamp())
        refresh_all_depots("auto")

def _save_next_refresh_ts(ts):
    update_settings_file(lambda raw: raw.update(next_refresh_ts=ts))

def _next_refresh_dt():
    """Kernlogik von get_next_run_info() — berechnet den Zeitpunkt des nächsten automatischen
    Kurs-Refreshs als zeitzonenbewusstes datetime-Objekt statt als fertig formatierten String.
    get_next_run_info() formatiert das Ergebnis nur noch; das System-Status-Dashboard braucht
    zusätzlich das rohe datetime (als ISO-Zeitstempel für jobs.kurs_refresh.next_run, damit es
    dieselbe fmtDT()-Formatierung im Frontend durchläuft wie die übrigen Jobs). None nur im
    praktisch unerreichbaren Fall, dass `days` leer ist (kein Handelstag konfiguriert)."""
    s                              = load_settings()
    tz, now, days, sh, sm, eh, em = _parse_trading_config(s)
    interval   = s["refresh_interval"]
    start_mins = sh * 60 + sm; end_mins = eh * 60 + em
    if _last_refresh:
        c = _last_refresh + timedelta(seconds=interval)
        c_mins = c.hour * 60 + c.minute
        if c_mins > end_mins or c.weekday() not in days:
            d = c.date()
            for _ in range(1, 8):
                d += timedelta(days=1)
                if d.weekday() in days:
                    return tz.localize(datetime(d.year, d.month, d.day, sh, sm))
        if c_mins < start_mins:
            c = tz.localize(datetime(c.year, c.month, c.day, sh, sm))
        return c
    # Kein letzter Refresh bekannt — falls wir gerade in der Handelszeit sind,
    # now als Referenz nehmen damit das Intervall korrekt berechnet wird
    ref = now
    now_mins = now.hour * 60 + now.minute
    d = now.date()
    for i in range(0, 8):
        check = d if i == 0 else d + timedelta(days=i)
        if check.weekday() in days:
            if i == 0 and start_mins <= now_mins <= end_mins:
                # Mitten in der Handelszeit: Intervall ab jetzt
                return ref + timedelta(seconds=interval)
            if i == 0 and now_mins < start_mins:
                return tz.localize(datetime(check.year, check.month, check.day, sh, sm))
            elif i > 0:
                return tz.localize(datetime(check.year, check.month, check.day, sh, sm))
    return None

def get_next_run_info():
    dt = _next_refresh_dt()
    return dt.strftime("%d.%m.%Y %H:%M") + " Uhr" if dt else "unbekannt"

def _next_depot_parqet_run(pq, tz, now):
    """Nächster automatischer Sync-Zeitpunkt für EIN Depot (pq = depot['parqet']), als
    zeitzonenbewusstes datetime. None wenn kein gültiges Intervall konfiguriert ist. Schaut
    bis zu 8 Tage voraus (deckt auch ein Wochenende ab) — gleiche Fälligkeits-Logik wie
    auto_parqet_sync_check (Mo–Fr, volle Stunde im Intervall-Raster ab der Start-Stunde)."""
    start_h  = pq.get("auto_sync_start_hour", 6)
    end_h    = pq.get("auto_sync_end_hour", 22)
    interval = pq.get("auto_sync_interval_hours", 4)
    if interval <= 0 or end_h < start_h:
        return None
    for day_offset in range(0, 8):
        day = (now + timedelta(days=day_offset)).date()
        if day.weekday() > 4:
            continue
        for hour in range(start_h, end_h + 1):
            if (hour - start_h) % interval != 0:
                continue
            candidate = tz.localize(datetime(day.year, day.month, day.day, hour, 0))
            if candidate > now:
                return candidate
    return None

def _next_parqet_sync_dt():
    """Frühester nächster automatischer Parqet-Sync über ALLE Depots mit aktiviertem
    Auto-Sync — anders als bei den Digest-Jobs ist die Auto-Sync-Konfiguration pro DEPOT
    hinterlegt (depot['parqet'].auto_sync_*), nicht pro User, und Depots können
    unterschiedliche Zeitfenster/Intervalle haben. None, wenn kein verbundenes Depot
    Auto-Sync aktiviert hat."""
    depots = [d for d in load_depots()
              if d.get("parqet", {}).get("connected") and d.get("parqet", {}).get("auto_sync_enabled")]
    if not depots:
        return None
    s   = load_settings()
    tz  = pytz.timezone(s.get("timezone", "Europe/Berlin"))
    now = datetime.now(tz)
    candidates = [dt for dt in (_next_depot_parqet_run(d["parqet"], tz, now) for d in depots) if dt]
    return min(candidates) if candidates else None

def _portfolio_perf_vs_snapshot(depot_id, current_total, target_date):
    """Vergleicht den aktuellen Portfolio-Gesamtwert mit dem jüngsten Snapshot, der
    höchstens am target_date ('YYYY-MM-DD') liegt (Fallback bei Lücken/Handelstage-Konfiguration,
    analog zu nearestClose() im Frontend-ETF-Vergleich — siehe PROJECT_CONTEXT).
    None wenn kein ausreichend alter Snapshot für dieses Depot existiert oder
    current_total 0 ist (z.B. neues Depot ohne Positionen)."""
    if not current_total:
        return None
    candidates = [s for s in load_snapshots()
                  if s["date"] <= target_date and depot_id in s.get("depots", {})]
    if not candidates:
        return None
    ref     = max(candidates, key=lambda s: s["date"])
    ref_val = ref["depots"][depot_id].get("value")
    if not ref_val:
        return None
    delta_eur = current_total - ref_val
    delta_pct = delta_eur / ref_val * 100
    return {"delta_eur": delta_eur, "delta_pct": delta_pct, "ref_date": ref["date"]}

def _weekly_portfolio_perf(depot_id, current_total):
    """Wochenbericht: Vergleich mit dem Snapshot von vor mindestens 7 Tagen."""
    target = (_now() - timedelta(days=7)).strftime("%Y-%m-%d")
    return _portfolio_perf_vs_snapshot(depot_id, current_total, target)

def _daily_portfolio_perf(depot_id, current_total, day=None):
    """Tageszusammenfassung: Vergleich mit dem letzten Snapshot VOR heute. Snapshots entstehen
    nur an den konfigurierten Handelstagen, daher ist die Basis z.B. montags der Freitag —
    der Aufrufer zeigt deshalb das konkrete Datum (ref_date) statt „Vortag“ an.
    day (date/datetime, optional): Bezugstag statt heute — die Berichts-Ansicht nutzt am
    Wochenende den letzten Handelstag, die Basis ist dann der Snapshot vor diesem Tag."""
    target = ((day or _now()) - timedelta(days=1)).strftime("%Y-%m-%d")
    return _portfolio_perf_vs_snapshot(depot_id, current_total, target)

def _last_trading_day(now=None):
    """Letzter Handelstag im Sinne der Digest-Scheduler (Mo–Fr): werktags der aktuelle Tag,
    am Wochenende der Freitag davor. Börsenfeiertage werden bewusst nicht berücksichtigt."""
    d = (now or _now()).date()
    while d.weekday() > 4:
        d -= timedelta(days=1)
    return d

def _depot_total_value(stocks):
    """Aktueller Gesamtwert eines Depots in € (Summe current_eur × shares)."""
    return sum(s["current_eur"] * s["shares"] for s in stocks
               if s.get("current_eur") and s.get("shares"))

_WEEKDAYS_DE_SHORT = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")

def _ref_date_label(ref_date):
    """'2026-10-09' → 'Fr, 09.10.' (Basis-Datum des Portfolio-Vergleichs)."""
    d = datetime.strptime(ref_date, "%Y-%m-%d")
    return f"{_WEEKDAYS_DE_SHORT[d.weekday()]}, {d.strftime('%d.%m.')}"

# ── Treiber des Tages (seit v2.8.60) und der Woche (seit v2.8.61) ─────────────────────────
# Welche Positionen haben die Bewegung des Depots verursacht? Beitrag je Position in € =
# Stückzahl × (aktueller Kurs − Referenz-Close), beides in EUR (Referenz: day_ref_eur bzw.
# week_ref_eur, gesetzt von fetch_performance; Wechselkurs konstant wie bei perf_1d/perf_1w).
# Gemeinsame Basis für die Berichts-Ansicht (volle Listen) und die versendeten Zusammenfassungen
# (Top n). Stückzahl ist die heutige: Käufe/Verkäufe im Zeitraum sind nicht herausgerechnet.
_DRIVERS_DIGEST_TOP = 3   # Positionen je Seite (Verlierer/Gewinner) in der versendeten Zusammenfassung
_WEEK_REF_MAX_AGE_DAYS = 4   # so alt (Kalendertage) darf week_ref_date höchstens sein (Fr → Mo, Feiertag)

def _drivers_calc(stocks, ref_field, date_field, date_ok):
    """Gemeinsamer Kern: zählt nur Positionen mit Stückzahl und Kurs; Positionen, deren Referenz
    (ref_field) fehlt oder deren Referenzdatum (date_field) date_ok nicht besteht, zählen nicht
    mit und stehen in „missing“. Ohne eine einzige verwertbare Position → None. Listen sind nach
    Beitrag sortiert (Verlierer: größter Verlust zuerst, Gewinner: größter Gewinn zuerst);
    Summen aus den gerundeten Einzelbeträgen."""
    rows, missing = [], 0
    for s in stocks:
        shares, cur = s.get("shares"), s.get("current_eur")
        if not shares or not cur or cur <= 0:
            continue
        ref = s.get(ref_field)
        if not ref or ref <= 0 or not date_ok(s.get(date_field)):
            missing += 1
            continue
        rows.append({"name": s.get("name") or s.get("ticker") or "?", "ticker": s.get("ticker", ""),
                     "delta_eur": round(shares * (cur - ref), 2),
                     "pct": round((cur - ref) / ref * 100, 1)})
    if not rows:
        return None
    losers  = sorted((r for r in rows if r["delta_eur"] < 0), key=lambda r: r["delta_eur"])
    winners = sorted((r for r in rows if r["delta_eur"] > 0), key=lambda r: -r["delta_eur"])
    return {"total_eur": round(sum(r["delta_eur"] for r in rows), 2),
            "loss_eur":  round(sum(r["delta_eur"] for r in losers), 2),
            "gain_eur":  round(sum(r["delta_eur"] for r in winners), 2),
            "n": len(rows), "n_flat": len(rows) - len(losers) - len(winners), "missing": missing,
            "losers": losers, "winners": winners}

def _day_drivers(stocks, day):
    """Treiber des Tages für den Bezugstag day (date): Referenz muss genau von diesem Tag stammen
    (day_ref_date), sonst zählt die Position als „missing“."""
    day_iso = day.isoformat()
    return _drivers_calc(stocks, "day_ref_eur", "day_ref_date", lambda d: d == day_iso)

def _week_drivers(stocks, today):
    """Treiber der Woche (Referenz: Schlusskurs rund 7 Tage vor dem Refresh, week_ref_eur). Die
    Referenz wandert mit jedem Refresh mit; gilt nur, wenn week_ref_date höchstens
    _WEEK_REF_MAX_AGE_DAYS Tage vor today liegt (nicht in der Zukunft), sonst „missing“."""
    def _fresh(d):
        try:
            age = (today - datetime.strptime(d, "%Y-%m-%d").date()).days
        except (TypeError, ValueError):
            return False
        return 0 <= age <= _WEEK_REF_MAX_AGE_DAYS
    return _drivers_calc(stocks, "week_ref_eur", "week_ref_date", _fresh)

def _drivers_top(drivers, key, top=_DRIVERS_DIGEST_TOP):
    """Bis zu top Positionen einer Seite; Beträge, die auf 0 € runden, entfallen (sonst „-0 €“)."""
    if not drivers: return []
    return [r for r in drivers[key] if round(r["delta_eur"]) != 0][:top]

def _drivers_text_block(drivers, title="Treiber des Tages"):
    """Textblock „💸 Treiber des Tages“ (bzw. der Woche) für die Zusammenfassungen; leer ohne Treffer.
    Endet mit Leerzeile, damit er direkt hinter die Portfolio-Zeile gehängt werden kann."""
    sides = [(label, _drivers_top(drivers, key))
             for label, key in (("Größte Verlierer", "losers"), ("Größte Gewinner", "winners"))]
    sides = [(label, items) for label, items in sides if items]
    if not sides: return ""
    lines = [f"💸 {title}:"]
    for label, items in sides:
        lines.append(f"{label}:")
        lines += [f"  • {r['name']}  {r['delta_eur']:+.0f} € ({r['pct']:+.1f}%)" for r in items]
    return "\n".join(lines) + "\n\n"

def _drivers_html_block(drivers, title="Treiber des Tages"):
    """HTML-Pendant für die E-Mail-Version (Namen werden maskiert); leer ohne Treffer."""
    parts = []
    for label, key, color in (("Größte Verlierer", "losers", "#dc2626"), ("Größte Gewinner", "winners", "#16a34a")):
        items = _drivers_top(drivers, key)
        if not items: continue
        rows = "".join(f"<li style='padding:2px 0'>{_html_escape(str(r['name']))} "
                       f"<b style='color:{color}'>{r['delta_eur']:+.0f} €</b> ({r['pct']:+.1f}%)</li>"
                       for r in items)
        parts.append(f"<div style='font-size:13px;color:#64748b;margin:8px 0 2px'>{label}</div>"
                     f"<ul style='margin:0;padding-left:20px'>{rows}</ul>")
    if not parts: return ""
    return f"<h3 style='color:#6366f1;margin:0 0 6px'>💸 {title}</h3>" + "".join(parts)

def _build_digest_data(depot, stocks):
    """Berechnet alle für den Wochenbericht benötigten Daten einmalig.
    Wird von build_digest_body und build_digest_html gemeinsam genutzt,
    damit Sektorzählung, Near-Level-Loop und Nachkauf-Kandidaten nicht
    doppelt berechnet werden."""
    kw    = _now().isocalendar()[1]
    name  = depot.get("name", "Depot")
    total = len(stocks)

    # Portfolio-Wochenperformance (Gesamtwert vs. Snapshot vor ~7 Tagen)
    current_total = 0.0
    for s in stocks:
        if s.get("current_eur") and s.get("shares"):
            current_total += s["current_eur"] * s["shares"]
    port_perf = _weekly_portfolio_perf(depot.get("id"), current_total)
    drivers   = _week_drivers(stocks, _now().date())   # Treiber der Woche (seit v2.8.61)

    # ATH-Verteilung
    buckets = {"<20": 0, "20-39": 0, "40-59": 0, ">60": 0}
    for s in stocks:
        cur = s.get("current_eur"); ath = s.get("ath_eur")
        if not cur or not ath or ath == 0: continue
        d = (ath - cur) / ath * 100
        if   d < 20: buckets["<20"]   += 1
        elif d < 40: buckets["20-39"] += 1
        elif d < 60: buckets["40-59"] += 1
        else:        buckets[">60"]   += 1

    # Nachkauf-Kandidaten
    threshold = depot_nachkauf_threshold(depot)   # 0 = deaktiviert (vor v2.8.62 hier fälschlich 30)
    nk_set    = calc_nachkauf_set(stocks, threshold)
    budget    = depot.get("buy_budget")
    nk_items  = []
    for s in stocks:
        if s.get("ticker") not in nk_set: continue
        cur = s.get("current_eur"); ath = s.get("ath_eur")
        if not cur or not ath or ath == 0: continue
        d   = (ath - cur) / ath * 100
        qty = calc_buy_quantity(budget, get_multiplier(d), cur) if budget else None
        nk_items.append({"stock": s, "discount": d, "qty": qty, "cur": cur})

    # Wochenperformance
    perf_list  = [(s, s.get("perf_1w")) for s in stocks if s.get("perf_1w") is not None]
    perf_best  = max(perf_list, key=lambda x: x[1]) if perf_list else None
    perf_worst = min(perf_list, key=lambda x: x[1]) if perf_list else None

    # Nah am nächsten Level (< 3% Puffer)
    near_items = []
    for s in stocks:
        cur = s.get("current_eur"); ath = s.get("ath_eur")
        if not cur or not ath or ath == 0: continue
        d  = (ath - cur) / ath * 100
        lb = s.get("last_notified_block", 0)
        for lvl in [20, 30, 40, 50, 60, 70, 80, 90]:
            if lvl > lb:
                next_price = round(ath * (1 - lvl / 100), 2)
                if 0 < (cur - next_price) / cur * 100 < 3:
                    near_items.append({"name": s["name"], "discount": d,
                                       "lvl": lvl, "next_price": next_price})
                break

    # Sektor-Verteilung
    sector_counts = {}
    for s in stocks:
        sec = s.get("sector")
        if sec: sector_counts[sec] = sector_counts.get(sec, 0) + 1

    return {"kw": kw, "name": name, "total": total, "buckets": buckets,
            "nk_items": nk_items, "perf_best": perf_best, "perf_worst": perf_worst,
            "near_items": near_items, "sector_counts": sector_counts, "port_perf": port_perf,
            "drivers": drivers}


def build_digest_body(depot, stocks):
    """Baut den Digest-Text für ein Depot."""
    if not stocks: return None, None
    d = _build_digest_data(depot, stocks)
    b = d["buckets"]

    title = f"📊 DepotRadar Wochenbericht — KW {d['kw']}"
    dist  = (f"  < 20% unter ATH:  {b['<20']} Aktie(n) ✅\n"
             f"  20–39%:           {b['20-39']} Aktie(n) 🟡\n"
             f"  40–59%:           {b['40-59']} Aktie(n) 🟠\n"
             f"  ≥60%:             {b['>60']} Aktie(n) 🔴")

    nk_lines = ""
    if d["nk_items"]:
        lines = []
        for item in d["nk_items"]:
            qty_str = ""
            if item["qty"]:
                qty_str = f" — {item['qty']} Stk. · ~{round(item['qty'] * item['cur'], 2):.0f} €"
            lines.append(f"  {item['stock']['name']} (-{item['discount']:.1f}%){qty_str}")
        if lines: nk_lines = "\n\n🛒 Nachkauf-Kandidaten:\n" + "\n".join(lines)

    perf_section = ""
    drivers_text = _drivers_text_block(d["drivers"], "Treiber der Woche")
    # Beste/Schlechteste (Prozent) nur noch als Fallback, solange keine Treiber vorliegen
    # (z. B. direkt nach dem Update vor dem ersten Kurs-Refresh, oder Depot ohne Stückzahlen)
    if not drivers_text and d["perf_best"] and d["perf_worst"]:
        best = d["perf_best"]; worst = d["perf_worst"]
        perf_section = ("\n\n🏆 Bester/Schlechtester Performer (Woche):"
                        f"\n  📈 Beste:        {best[0]['name']} {best[1]:+.1f}%"
                        f"\n  📉 Schlechteste: {worst[0]['name']} {worst[1]:+.1f}%")

    near_section = ""
    if d["near_items"]:
        near_section = "\n\n⚠️ Nah am nächsten Level:\n" + "\n".join(
            f"  {it['name']} -{it['discount']:.1f}% (→ -{it['lvl']}%-Block bei {it['next_price']:.2f} €)"
            for it in d["near_items"])

    sector_section = ""
    if d["sector_counts"]:
        parts = " · ".join(f"{k} {v}" for k, v in sorted(d["sector_counts"].items(), key=lambda x: -x[1]))
        sector_section = f"\n\n📂 Sektoren: {parts}"

    port_section = ""
    if d["port_perf"]:
        pp   = d["port_perf"]
        icon = "📈" if pp["delta_pct"] >= 0 else "📉"
        port_section = f"{icon} Portfolio: {pp['delta_pct']:+.1f}% ({pp['delta_eur']:+.0f} €) ggü. Vorwoche\n\n"
    port_section += drivers_text   # Block endet mit Leerzeile; leer ohne Treiber

    link = f"\n\n{APP_URL}" if APP_URL else ""
    body = (f"Depot: {d['name']} ({d['total']} Aktien)\n\n"
            f"{port_section}"
            f"📊 Verteilung:\n{dist}"
            f"{nk_lines}{perf_section}{near_section}{sector_section}{link}")
    return title, body


def build_digest_html(depot, stocks):
    """Baut eine HTML-Version des Digests für E-Mail-Versand."""
    if not stocks: return None
    d = _build_digest_data(depot, stocks)
    b = d["buckets"]

    dist_html = f"""
    <table style="width:100%;border-collapse:collapse;margin-top:8px">
      <tr><td style="padding:4px 8px">✅ &lt; 20% unter ATH</td><td style="padding:4px 8px;font-weight:600;color:#22c55e">{b['<20']}</td></tr>
      <tr style="background:#f9fafb"><td style="padding:4px 8px">🟡 20–39%</td><td style="padding:4px 8px;font-weight:600;color:#eab308">{b['20-39']}</td></tr>
      <tr><td style="padding:4px 8px">🟠 40–59%</td><td style="padding:4px 8px;font-weight:600;color:#f97316">{b['40-59']}</td></tr>
      <tr style="background:#f9fafb"><td style="padding:4px 8px">🔴 ≥60%</td><td style="padding:4px 8px;font-weight:600;color:#ef4444">{b['>60']}</td></tr>
    </table>"""

    nk_html = ""
    if d["nk_items"]:
        rows = []
        for item in d["nk_items"]:
            qty_str = ""
            if item["qty"]:
                qty_str = f" &nbsp;→&nbsp; {item['qty']} Stk. · ~{item['qty'] * item['cur']:.0f} €"
            rows.append(f"<tr><td style='padding:4px 8px'>{_h(item['stock'].get('name'))}</td>"
                        f"<td style='padding:4px 8px;color:#f97316'>-{item['discount']:.1f}%</td>"
                        f"<td style='padding:4px 8px;color:#22c55e'>{qty_str}</td></tr>")
        if rows:
            nk_html = f"""<h3 style="color:#f97316;margin:20px 0 8px">🛒 Nachkauf-Kandidaten</h3>
            <table style="width:100%;border-collapse:collapse">{''.join(rows)}</table>"""

    perf_html = ""
    drivers_html = _drivers_html_block(d["drivers"], "Treiber der Woche")
    if not drivers_html and d["perf_best"] and d["perf_worst"]:   # Fallback, siehe Textversion
        best = d["perf_best"]; worst = d["perf_worst"]
        perf_html = f"""<h3 style="margin:20px 0 8px">🏆 Bester/Schlechtester Performer (Woche)</h3>
        <table style="width:100%;border-collapse:collapse">
          <tr><td style="padding:4px 8px">📈 Beste</td><td style="padding:4px 8px;font-weight:600">{_h(best[0].get('name'))}</td><td style="padding:4px 8px;color:#22c55e">{best[1]:+.1f}%</td></tr>
          <tr style="background:#f9fafb"><td style="padding:4px 8px">📉 Schlechteste</td><td style="padding:4px 8px;font-weight:600">{_h(worst[0].get('name'))}</td><td style="padding:4px 8px;color:#ef4444">{worst[1]:+.1f}%</td></tr>
        </table>"""

    port_html = ""
    if d["port_perf"]:
        pp    = d["port_perf"]
        up    = pp["delta_pct"] >= 0
        icon  = "📈" if up else "📉"
        color = "#4ade80" if up else "#f87171"
        port_html = (f'<div style="font-weight:600;font-size:15px;margin-top:6px;color:{color}">'
                     f'{icon} Portfolio: {pp["delta_pct"]:+.1f}% ({pp["delta_eur"]:+.0f} €) ggü. Vorwoche</div>')

    near_html = ""
    if d["near_items"]:
        rows = [f"<tr><td style='padding:4px 8px'>{_h(it.get('name'))}</td>"
                f"<td style='padding:4px 8px;color:#f97316'>-{it['discount']:.1f}%</td>"
                f"<td style='padding:4px 8px;color:#94a3b8'>→ -{it['lvl']}%-Block bei {it['next_price']:.2f} €</td></tr>"
                for it in d["near_items"]]
        near_html = f"""<h3 style="color:#f59e0b;margin:20px 0 8px">⚠️ Nah am nächsten Level</h3>
        <table style="width:100%;border-collapse:collapse">{''.join(rows)}</table>"""

    sector_html = ""
    if d["sector_counts"]:
        chips = " ".join(f"<span style='display:inline-block;padding:3px 8px;background:#f1f5f9;border-radius:4px;font-size:12px;margin:2px'>{_h(k)} {v}</span>"
                         for k, v in sorted(d["sector_counts"].items(), key=lambda x: -x[1]))
        sector_html = f"""<h3 style="margin:20px 0 8px">📂 Sektoren</h3><div>{chips}</div>"""

    link_html = _app_link_html()

    return f"""<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:600px;margin:0 auto;padding:20px;color:#1e293b">
    <div style="background:#6366f1;color:#fff;padding:16px 20px;border-radius:10px 10px 0 0">
      <h2 style="margin:0;font-size:18px">📊 DepotRadar Wochenbericht — KW {d['kw']}</h2>
      <div style="opacity:.8;font-size:13px;margin-top:4px">Depot: {_h(d['name'])} · {d['total']} Aktien</div>
      {port_html}
    </div>
    <div style="background:#fff;border:1px solid #e2e8f0;border-top:none;padding:20px;border-radius:0 0 10px 10px">
      {drivers_html}
      <h3 style="margin:{'20px' if drivers_html else '0'} 0 8px">📊 ATH-Verteilung</h3>
      {dist_html}
      {nk_html}
      {perf_html}
      {near_html}
      {sector_html}
      {link_html}
    </div>
    <p style="font-size:11px;color:#94a3b8;text-align:center;margin-top:12px">Gesendet von DepotRadar</p>
    </body></html>"""


_DAILY_DIGEST_ATH_RE      = re.compile(r"^🎉 Neues ATH: (.+)$")
_DAILY_DIGEST_DISCOUNT_RE = re.compile(r"^📉 (.+)$")
_DAILY_DIGEST_CROSS_RE    = re.compile(r"^🔀 (?:Golden|Death) Cross: (.+)$")

def _daily_digest_line(entry):
    """Extrahiert eine kompakte, lesbare Zeile aus einem Verlauf-Eintrag für die
    Tageszusammenfassung — nutzt den bereits vorhandenen Titel statt Daten neu zu berechnen."""
    title = entry.get("title", "")
    if entry.get("kind") == "ath":
        m = _DAILY_DIGEST_ATH_RE.match(title)
    elif entry.get("kind") == "cross":
        m = _DAILY_DIGEST_CROSS_RE.match(title)
    else:
        m = _DAILY_DIGEST_DISCOUNT_RE.match(title)
    return m.group(1) if m else title

_DIGEST_LEVEL_RE  = re.compile(r" -(\d+)%-Block$")
_DIGEST_TICKER_RE = re.compile(r"\(([^()]+)\)\s*$")

def _dedupe_digest_lines(entries):
    """Dedupliziert die Zeilen einer Tageszusammenfassung pro Aktie: löst dieselbe Aktie
    am selben Tag mehrfach aus (z.B. Kurs pendelt über eine Blockgrenze, oder erst -40%-
    dann -50%-Block), erscheint sie nur einmal — es gewinnt der tiefste erreichte Block
    (bei Gleichstand der jüngste Alarm), ein (n×)-Suffix zeigt die Gesamtzahl der Alarme.
    ATH-Zeilen haben kein Level und werden rein pro Ticker dedupliziert (nur Zähler).
    Schlüssel ist der Ticker aus der letzten Klammer der Zeile (funktioniert auch bei
    Klammern im Namen wie "Alphabet (Class A) (ABEA.DE)"); falls die Zeile wider Erwarten
    keine Klammer enthält, dient die Zeile selbst als Schlüssel (sicherer Fallback).
    Reihenfolge bleibt die des jeweils ersten Auftretens."""
    grouped, order = {}, []
    for e in entries:
        line = _daily_digest_line(e)
        lm    = _DIGEST_LEVEL_RE.search(line)
        level = int(lm.group(1)) if lm else -1
        base  = line[:lm.start()] if lm else line
        tm    = _DIGEST_TICKER_RE.search(base)
        key   = tm.group(1).strip() if tm else base.strip()
        g = grouped.get(key)
        if g is None:
            grouped[key] = {"line": line, "level": level, "count": 1}
            order.append(key)
        else:
            g["count"] += 1
            if level >= g["level"]:
                g["line"], g["level"] = line, level
    return [grouped[k]["line"] + (f" ({grouped[k]['count']}×)" if grouped[k]["count"] > 1 else "")
            for k in order]

def _cross_digest_rows(entries):
    """Trendwechsel-Einträge (kind="cross") für die Tageszusammenfassung: eine Zeile je Aktie und
    Cross-Typ (mehrfache Einträge am selben Tag, z.B. Push-Retry, werden zusammengeführt).
    Liefert Dicts {"type", "line", "detail"} in Reihenfolge des ersten Auftretens."""
    rows, seen = [], {}
    for e in entries:
        ctype = e.get("cross_type") or ("golden" if str(e.get("title", "")).startswith("🔀 Golden") else "death")
        line  = _daily_digest_line(e)
        key   = (ctype, line)
        if key in seen: continue
        age    = e.get("cross_age")
        detail = ("SMA50 kreuzte SMA200 von unten" if ctype == "golden" else "SMA50 kreuzte SMA200 von oben")
        if isinstance(age, int): detail += f" · bestätigt seit {_cross_age_text(age)}"
        seen[key] = True
        rows.append({"type": ctype, "line": line, "detail": detail})
    return rows

def _cross_text_lines(rows):
    out = []
    for r in rows:
        out.append(f"  • {'Golden Cross' if r['type'] == 'golden' else 'Death Cross'}: {r['line']}")
        out.append(f"      {r['detail']}")
    return out

def _cross_html_rows(rows):
    out = ""
    for r in rows:
        color = "#22c55e" if r["type"] == "golden" else "#ef4444"
        nm    = "Golden Cross" if r["type"] == "golden" else "Death Cross"
        out += (f"<li style='padding:2px 0'><span style='color:{color};font-weight:600'>{nm}</span>: {_h(r['line'])}"
                f"<div style='font-size:12px;color:#64748b'>{_h(r['detail'])}</div></li>")
    return out

_CROSS_DISCLAIMER = "Trendindikator, keine Anlageempfehlung."

def _build_daily_cross_data(depot_id, day=None):
    """Heute erfolgreich verbuchte Trendwechsel (kind="cross") eines Depots — separat von den
    Alarmen, da sie nicht in "Alarm(e)" mitgezählt werden. day (date/datetime, optional):
    Bezugstag statt heute (Berichts-Ansicht am Wochenende)."""
    today = (day or _now()).strftime("%d.%m.%Y")
    return [n for n in load_notifications()
            if n.get("depot_id") == depot_id and n.get("success", True)
            and n.get("kind") == "cross" and n.get("time", "").startswith(today)]

def _build_daily_ath_digest_data(depot_id, day=None):
    """Sammelt alle heute für dieses Depot erfolgreich gesendeten Discount- und
    ATH-Alarme aus notifications.json (per kind-Feld, siehe send_apprise/add_log).
    Kein neues Datenfeld nötig — reine Auswertung des bestehenden Verlaufs.
    day (date/datetime, optional): Bezugstag statt heute (Berichts-Ansicht am Wochenende)."""
    today   = (day or _now()).strftime("%d.%m.%Y")
    entries = [n for n in load_notifications()
               if n.get("depot_id") == depot_id and n.get("success", True)
               and n.get("kind") in ("discount", "ath")
               and n.get("time", "").startswith(today)]
    ath_hits      = [e for e in entries if e["kind"] == "ath"]
    discount_hits = [e for e in entries if e["kind"] == "discount"]
    return ath_hits, discount_hits

_DAILY_NO_ALARMS_TEXT = "Heute gab es keine ATH- oder Discount-Alarme."

def build_daily_ath_digest_body(depot, ath_hits, discount_hits, cross_hits=None, port_perf=None, drivers=None):
    """Baut den Text für die tägliche 21-Uhr-Zusammenfassung. cross_hits (Trendwechsel) wird
    nur übergeben, wenn der User sie in der Zusammenfassung sehen will; sie zählen nicht als Alarm.
    port_perf (aus _daily_portfolio_perf) steht als feste Zeile oben; None → Zeile entfällt.
    drivers (aus _day_drivers, seit v2.8.60) steht als Block „Treiber des Tages“ direkt darunter."""
    name  = depot.get("name", "Depot")
    total = len(ath_hits) + len(discount_hits)
    title = f"🌙 DepotRadar Tageszusammenfassung — {name}"
    cross_rows = _cross_digest_rows(cross_hits or [])
    port_line = ""
    if port_perf:
        icon = "📈" if port_perf["delta_pct"] >= 0 else "📉"
        port_line = (f"{icon} Portfolio: {port_perf['delta_pct']:+.1f}% ({port_perf['delta_eur']:+.0f} €) "
                     f"ggü. {_ref_date_label(port_perf['ref_date'])}\n\n")
    port_line += _drivers_text_block(drivers)   # Block endet mit Leerzeile; leer ohne Treiber
    if total == 0 and not cross_rows:
        return title, f"Depot: {name}\n\n{port_line}{_DAILY_NO_ALARMS_TEXT}"
    lines = [f"Depot: {name}\n\n{port_line}Heute gab es {total} Alarm(e):" if total
             else f"Depot: {name}\n\n{port_line}{_DAILY_NO_ALARMS_TEXT}"]
    if ath_hits:
        lines.append(f"\n🎉 {len(ath_hits)} neue(s) Allzeithoch:")
        lines += [f"  • {ln}" for ln in _dedupe_digest_lines(ath_hits)]
    if discount_hits:
        lines.append(f"\n📉 {len(discount_hits)} Discount-Alarm(e):")
        lines += [f"  • {ln}" for ln in _dedupe_digest_lines(discount_hits)]
    if cross_rows:
        lines.append(f"\n🔀 Trendwechsel SMA50/SMA200 ({len(cross_rows)}):")
        lines += _cross_text_lines(cross_rows)
        lines.append(f"\n{_CROSS_DISCLAIMER}")
    link = f"\n\n{APP_URL}" if APP_URL else ""
    return title, "\n".join(lines) + link

def build_daily_ath_digest_html(depot, ath_hits, discount_hits, cross_hits=None, port_perf=None, drivers=None):
    """HTML-Version der Tageszusammenfassung für E-Mail-Versand (port_perf und drivers wie im Text-Pendant)."""
    name  = depot.get("name", "Depot")
    total = len(ath_hits) + len(discount_hits)
    cross_rows = _cross_digest_rows(cross_hits or [])
    port_html = ""
    if port_perf:
        up    = port_perf["delta_pct"] >= 0
        icon  = "📈" if up else "📉"
        color = "#4ade80" if up else "#f87171"
        port_html = (f'<div style="font-weight:600;font-size:15px;margin-top:6px;color:{color}">'
                     f'{icon} Portfolio: {port_perf["delta_pct"]:+.1f}% ({port_perf["delta_eur"]:+.0f} €) '
                     f'ggü. {_ref_date_label(port_perf["ref_date"])}</div>')
    if total == 0 and not cross_rows:
        body_html = f'<p style="color:#64748b;margin:0">{_DAILY_NO_ALARMS_TEXT}</p>'
    else:
        sections = []
        if ath_hits:
            rows = "".join(f"<li style='padding:2px 0'>{_h(ln)}</li>" for ln in _dedupe_digest_lines(ath_hits))
            sections.append(f"<h3 style='color:#22c55e;margin:16px 0 6px'>🎉 {len(ath_hits)} neue(s) Allzeithoch</h3>"
                            f"<ul style='margin:0;padding-left:20px'>{rows}</ul>")
        if discount_hits:
            rows = "".join(f"<li style='padding:2px 0'>{_h(ln)}</li>" for ln in _dedupe_digest_lines(discount_hits))
            sections.append(f"<h3 style='color:#f97316;margin:16px 0 6px'>📉 {len(discount_hits)} Discount-Alarm(e)</h3>"
                            f"<ul style='margin:0;padding-left:20px'>{rows}</ul>")
        if cross_rows:
            sections.append(f"<h3 style='color:#3b82f6;margin:16px 0 6px'>🔀 Trendwechsel SMA50/SMA200 ({len(cross_rows)})</h3>"
                            f"<ul style='margin:0;padding-left:20px'>{_cross_html_rows(cross_rows)}</ul>"
                            f"<p style='font-size:12px;color:#94a3b8;margin:8px 0 0'>{_CROSS_DISCLAIMER}</p>")
        body_html = "".join(sections)
    drivers_html = _drivers_html_block(drivers)
    if drivers_html:
        body_html = f"<div style='margin-bottom:8px'>{drivers_html}</div>" + body_html
    link_html = _app_link_html()
    return f"""<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:600px;margin:0 auto;padding:20px;color:#1e293b">
    <div style="background:#6366f1;color:#fff;padding:16px 20px;border-radius:10px 10px 0 0">
      <h2 style="margin:0;font-size:18px">🌙 Tageszusammenfassung</h2>
      <div style="opacity:.8;font-size:13px;margin-top:4px">Depot: {_h(name)} · {total} Alarm(e) heute</div>
      {port_html}
    </div>
    <div style="background:#fff;border:1px solid #e2e8f0;border-top:none;padding:20px;border-radius:0 0 10px 10px">
      {body_html}
      {link_html}
    </div>
    <p style="font-size:11px;color:#94a3b8;text-align:center;margin-top:12px">Gesendet von DepotRadar</p>
    </body></html>"""

def _build_daily_watchlist_digest_data(wl_ids, include_cross=False):
    """Sammelt alle heute erfolgreich gesendeten Discount- und ATH-Alarme für die
    übergebenen Watchlist-IDs, gruppiert nach Watchlist-Name. Analog zu
    _build_daily_ath_digest_data, aber über mehrere Watchlists gebündelt — Watchlists
    haben (anders als Depots) keinen eigenen Digest-Schalter, sondern nehmen an einem
    einzigen, gebündelten User-weiten Digest teil (siehe daily_watchlist_digest).
    include_cross: zusätzlich Trendwechsel (kind="cross") unter dem Schlüssel "cross" sammeln."""
    today     = _now().strftime("%d.%m.%Y")
    wl_lookup = {w["id"]: w["name"] for w in load_watchlists() if w["id"] in wl_ids}
    kinds     = ("discount", "ath", "cross") if include_cross else ("discount", "ath")
    entries   = [n for n in load_notifications()
                 if n.get("watchlist_id") in wl_ids and n.get("success", True)
                 and n.get("kind") in kinds
                 and n.get("time", "").startswith(today)]
    grouped = {}
    for e in entries:
        name = wl_lookup.get(e["watchlist_id"], e["watchlist_id"])
        grouped.setdefault(name, {"ath": [], "discount": [], "cross": []})
        grouped[name][e["kind"]].append(e)
    return grouped

def _watchlist_digest_total(grouped):
    """Anzahl Alarme (Discount + ATH) — Trendwechsel zählen bewusst nicht mit."""
    return sum(len(g["ath"]) + len(g["discount"]) for g in grouped.values())

def _watchlist_has_cross(grouped):
    return any(g.get("cross") for g in grouped.values())

def build_daily_watchlist_digest_body(grouped):
    """Baut den Text für die gebündelte tägliche Watchlist-Zusammenfassung eines Users —
    eine einzige Nachricht über alle seine Watchlists hinweg, pro Alarm-Typ nach
    Watchlist-Name gruppiert (erst alle Discount-, dann alle ATH-Gruppen)."""
    total = _watchlist_digest_total(grouped)
    title = "🌙 DepotRadar Tageszusammenfassung — Watchlists"
    has_cross = _watchlist_has_cross(grouped)
    if total == 0 and not has_cross:
        return title, "Heute gab es keine Benachrichtigung für deine Watchlists."
    names = sorted(grouped.keys())
    lines = [f"Heute gab es {total} Alarm(e):" if total else "Heute gab es keine Discount- oder ATH-Alarme."]
    for name in names:
        if grouped[name]["discount"]:
            lines.append(f"\n📉 {name}")
            lines += [f"  • {ln}" for ln in _dedupe_digest_lines(grouped[name]["discount"])]
    for name in names:
        if grouped[name]["ath"]:
            lines.append(f"\n🎉 {name}")
            lines += [f"  • {ln}" for ln in _dedupe_digest_lines(grouped[name]["ath"])]
    if has_cross:
        for name in names:
            rows = _cross_digest_rows(grouped[name].get("cross", []))
            if rows:
                lines.append(f"\n🔀 {name} — Trendwechsel SMA50/SMA200")
                lines += _cross_text_lines(rows)
        lines.append(f"\n{_CROSS_DISCLAIMER}")
    link = f"\n\n{APP_URL}" if APP_URL else ""
    return title, "\n".join(lines) + link

def build_daily_watchlist_digest_html(grouped):
    """HTML-Version der gebündelten Watchlist-Tageszusammenfassung für E-Mail-Versand."""
    total = _watchlist_digest_total(grouped)
    has_cross = _watchlist_has_cross(grouped)
    if total == 0 and not has_cross:
        body_html = '<p style="color:#64748b;margin:0">Heute gab es keine Benachrichtigung für deine Watchlists.</p>'
    else:
        names = sorted(grouped.keys())
        sections = []
        for name in names:
            if grouped[name]["discount"]:
                rows = "".join(f"<li style='padding:2px 0'>{_h(ln)}</li>" for ln in _dedupe_digest_lines(grouped[name]["discount"]))
                sections.append(f"<h3 style='color:#f97316;margin:16px 0 6px'>📉 {_h(name)}</h3>"
                                f"<ul style='margin:0;padding-left:20px'>{rows}</ul>")
        for name in names:
            if grouped[name]["ath"]:
                rows = "".join(f"<li style='padding:2px 0'>{_h(ln)}</li>" for ln in _dedupe_digest_lines(grouped[name]["ath"]))
                sections.append(f"<h3 style='color:#22c55e;margin:16px 0 6px'>🎉 {_h(name)}</h3>"
                                f"<ul style='margin:0;padding-left:20px'>{rows}</ul>")
        if has_cross:
            for name in names:
                rows = _cross_digest_rows(grouped[name].get("cross", []))
                if rows:
                    sections.append(f"<h3 style='color:#3b82f6;margin:16px 0 6px'>🔀 {_h(name)} — Trendwechsel SMA50/SMA200</h3>"
                                    f"<ul style='margin:0;padding-left:20px'>{_cross_html_rows(rows)}</ul>")
            sections.append(f"<p style='font-size:12px;color:#94a3b8;margin:8px 0 0'>{_CROSS_DISCLAIMER}</p>")
        body_html = "".join(sections)
    link_html = _app_link_html()
    return f"""<!DOCTYPE html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:600px;margin:0 auto;padding:20px;color:#1e293b">
    <div style="background:#6366f1;color:#fff;padding:16px 20px;border-radius:10px 10px 0 0">
      <h2 style="margin:0;font-size:18px">🌙 Tageszusammenfassung</h2>
      <div style="opacity:.8;font-size:13px;margin-top:4px">Watchlists · {total} Alarm(e) heute</div>
    </div>
    <div style="background:#fff;border:1px solid #e2e8f0;border-top:none;padding:20px;border-radius:0 0 10px 10px">
      {body_html}
      {link_html}
    </div>
    <p style="font-size:11px;color:#94a3b8;text-align:center;margin-top:12px">Gesendet von DepotRadar</p>
    </body></html>"""

# ── Berichts-Ansicht (Tages-/Wochenbericht direkt in der App) ─────────────────────────────
# Rechnet dieselben Daten wie die versendeten Digests (_build_digest_data bzw. die
# _build_daily_*-Helfer), liefert sie aber strukturiert als JSON — ohne Versand, ohne Log-Eintrag.

def _report_perf(pp):
    """Portfolio-Performance (aus _portfolio_perf_vs_snapshot) als JSON-Dict; None bleibt None."""
    if not pp: return None
    return {"delta_pct": round(pp["delta_pct"], 2), "delta_eur": round(pp["delta_eur"], 2),
            "ref_date": pp["ref_date"], "ref_label": _ref_date_label(pp["ref_date"])}

def build_weekly_report(depot, stocks):
    """Wochenbericht als JSON-Dict (Datenbasis: _build_digest_data, wie der versendete Digest)."""
    d = _build_digest_data(depot, stocks)
    nachkauf = [{"name": it["stock"]["name"], "discount": round(it["discount"], 1), "qty": it["qty"],
                 "est_eur": round(it["qty"] * it["cur"]) if it["qty"] else None}
                for it in d["nk_items"]]
    def _perf_item(pair):
        return {"name": pair[0]["name"], "perf": round(pair[1], 1)} if pair else None
    return {"type": "weekly", "depot_name": d["name"], "total": d["total"], "kw": d["kw"],
            "port_perf": _report_perf(d["port_perf"]), "drivers": d["drivers"],
            "buckets": d["buckets"], "nachkauf": nachkauf,
            "perf_best": _perf_item(d["perf_best"]), "perf_worst": _perf_item(d["perf_worst"]),
            "near": [{"name": it["name"], "discount": round(it["discount"], 1),
                      "lvl": it["lvl"], "next_price": it["next_price"]} for it in d["near_items"]],
            "sectors": [{"name": k, "count": v}
                        for k, v in sorted(d["sector_counts"].items(), key=lambda x: -x[1])],
            "updated": _now().strftime("%H:%M")}

def build_daily_report(depot, stocks, user):
    """Tagesbericht als JSON-Dict. Bezugstag ist heute, am Wochenende der letzte Handelstag
    (Freitag). interim: heute und vor der Versandzeit der Tageszusammenfassung des Users —
    es können noch Alarme dazukommen. Trendwechsel nur, wenn der User sie in der
    Zusammenfassung sehen will (cross_digest), wie im versendeten Digest."""
    now      = _now()
    day      = _last_trading_day(now)
    is_today = day == now.date()
    did      = depot["id"]
    ath_hits, discount_hits = _build_daily_ath_digest_data(did, day)
    cross_rows = (_cross_digest_rows(_build_daily_cross_data(did, day))
                  if get_cross_prefs(user)["cross_digest"] else [])
    port_perf  = _daily_portfolio_perf(did, _depot_total_value(stocks), day)
    drivers    = _day_drivers(stocks, day)
    _wd, _wt, dtime = get_user_digest_settings(user or {})
    dh, dm = _parse_hhmm(dtime, _DAILY_DIGEST_TIME_DEFAULT)
    return {"type": "daily", "depot_name": depot.get("name", "Depot"), "total": len(stocks),
            "day": {"date": day.isoformat(), "label": _ref_date_label(day.isoformat()),
                    "is_today": is_today},
            "interim": is_today and (now.hour, now.minute) < (dh, dm),
            "digest_time": f"{dh:02d}:{dm:02d}",
            "digest_enabled": bool(depot.get("daily_ath_digest", False)),
            "port_perf": _report_perf(port_perf),
            "drivers": drivers,
            "ath": _dedupe_digest_lines(ath_hits),
            "discount": _dedupe_digest_lines(discount_hits),
            "cross": cross_rows, "cross_disclaimer": _CROSS_DISCLAIMER,
            "updated": now.strftime("%H:%M")}

def _digest_send_text(sent, urls):
    """Verlaufstext eines Digest-Versands — spiegelt das tatsächliche Ergebnis von send_apprise."""
    return f"Gesendet an {len(urls)} URL(s)." if sent else f"Versand an {len(urls)} URL(s) fehlgeschlagen."

@_tracked_job("daily_ath_digest", per_user=True)
def send_daily_ath_digests(user_id):
    """Sendet die tägliche Depot-Zusammenfassung (Discount- + ATH-Alarme, auch bei null
    Treffern) für alle Depots eines einzelnen Users, die daily_ath_digest aktiviert haben.
    Seit v2.7.21 ein Job pro User (Uhrzeit ist userbezogen konfigurierbar), daher hier auf
    die Depots des jeweiligen Users beschränkt statt global über alle Depots zu iterieren.
    Sendet seit v2.8.2 zusätzlich eine gebündelte Watchlist-Zusammenfassung (ein Schalter
    pro User statt pro Watchlist, da Watchlists selbst keine Digest-Teilnahme haben)."""
    _t0   = time_mod.monotonic()
    users = load_users()
    user  = next((u for u in users if u["id"] == user_id), None)
    if not user: return
    log.info(f"Tägliche Depot-Zusammenfassung wird versendet (User '{user.get('name','?')}')…")
    all_ok = True   # False, sobald ein Versand scheitert — steuert Job-Status und Hinweis-Center
    depots = load_depots()
    for dc in depots:
        if dc["id"] not in user.get("depots", []): continue
        if not dc.get("daily_ath_digest", False): continue
        did = dc["id"]
        urls, mention, _confirm = resolve_notification_settings(did)
        if not urls: continue
        ath_hits, discount_hits = _build_daily_ath_digest_data(did)
        cross_hits  = _build_daily_cross_data(did) if get_cross_prefs(user)["cross_digest"] else []
        stocks      = load_stocks(did)
        port_perf   = _daily_portfolio_perf(did, _depot_total_value(stocks))
        drivers     = _day_drivers(stocks, _now().date())
        title, body = build_daily_ath_digest_body(dc, ath_hits, discount_hits, cross_hits, port_perf, drivers)
        html_body   = build_daily_ath_digest_html(dc, ath_hits, discount_hits, cross_hits, port_perf, drivers)
        # Verlauf erst NACH dem Versand und mit dessen Ergebnis (seit v2.8.63) — vorher stand hier
        # immer „Gesendet“ mit Erfolg, auch wenn der Versand danach scheiterte.
        sent = send_apprise(title, body, urls, mention=mention, html_body=html_body, depot_id=dc["id"])
        add_log("daily_ath_digest", f"🌙 Tageszusammenfassung [{dc['name']}]",
                f"{_digest_send_text(sent, urls)} ({len(ath_hits) + len(discount_hits)} Alarm(e))",
                success=sent, depot_id=dc["id"])
        if not sent: all_ok = False

    if user.get("daily_watchlist_digest", False):
        wl_ids = user.get("watchlists", [])
        urls   = user.get("apprise_urls", [])
        mention = user.get("notification_mention", "")
        if wl_ids and urls:
            grouped     = _build_daily_watchlist_digest_data(wl_ids, include_cross=get_cross_prefs(user)["cross_digest"])
            title, body = build_daily_watchlist_digest_body(grouped)
            html_body   = build_daily_watchlist_digest_html(grouped)
            total       = _watchlist_digest_total(grouped)
            sent = send_apprise(title, body, urls, mention=mention, html_body=html_body)
            add_log("daily_watchlist_digest", "📋 Watchlist-Tageszusammenfassung",
                    f"{_digest_send_text(sent, urls)} ({total} Alarm(e))",
                    success=sent, user_id=user["id"], user_name=user.get("name", ""))
            if not sent: all_ok = False

    # Job-Statistik fürs System-Status-Dashboard. Läuft pro User (siehe Docstring), die
    # Job-Zeile zeigt daher den zuletzt ausgeführten User-Lauf, nicht "alle User gesammelt".
    _job_stats["tages_digest"] = {
        "last_run":    _now_iso(),
        "duration_ms": round((time_mod.monotonic() - _t0) * 1000),
        "success":     all_ok,
        "detail":      f"User „{user.get('name','?')}\"",
    }
    return all_ok


@_tracked_job("weekly_digest", per_user=True)
def send_weekly_digests(user_id):
    """Sendet den Wochenbericht für alle Depots eines einzelnen Users, die ihn aktiviert
    haben. Seit v2.7.21 ein Job pro User (Wochentag/Uhrzeit sind userbezogen konfigurierbar),
    daher hier auf die Depots des jeweiligen Users beschränkt."""
    _t0   = time_mod.monotonic()
    users = load_users()
    user  = next((u for u in users if u["id"] == user_id), None)
    if not user: return
    log.info(f"Wöchentlicher Digest wird versendet (User '{user.get('name','?')}')…")
    all_ok = True   # False, sobald ein Versand scheitert — steuert Job-Status und Hinweis-Center
    depots = load_depots()
    for dc in depots:
        if dc["id"] not in user.get("depots", []): continue
        if not dc.get("weekly_digest", False): continue
        did = dc["id"]
        urls, mention, _confirm = resolve_notification_settings(did)
        if not urls: continue
        stocks      = load_stocks(did)
        title, body = build_digest_body(dc, stocks)
        if title:
            html_body = build_digest_html(dc, stocks)
            sent = send_apprise(title, body, urls, mention=mention, html_body=html_body, depot_id=dc['id'])
            add_log("digest", f"📊 Wochenbericht [{dc['name']}]",
                    _digest_send_text(sent, urls), success=sent, depot_id=dc['id'])
            if not sent: all_ok = False

    # Job-Statistik fürs System-Status-Dashboard — analog zu send_daily_ath_digests oben.
    _job_stats["wochen_digest"] = {
        "last_run":    _now_iso(),
        "duration_ms": round((time_mod.monotonic() - _t0) * 1000),
        "success":     all_ok,
        "detail":      f"User „{user.get('name','?')}\"",
    }
    return all_ok


# APScheduler day_of_week: 0=Mon … 6=Sun (gleiche Reihenfolge wie unser digest_day 0=Mo…6=So)
_DOW_MAP = {0:"mon",1:"tue",2:"wed",3:"thu",4:"fri",5:"sat",6:"sun"}

def schedule_user_digest_jobs(user):
    """Plant Wochenbericht- und Tageszusammenfassungs-Job für genau einen User anhand seiner
    eigenen digest_day/digest_time/daily_digest_time-Einstellungen (Default: So 20:00 bzw.
    21:00). Die Aktivierung selbst bleibt pro Depot (weekly_digest/daily_ath_digest) — die
    Jobs laufen für jeden User unabhängig davon, ob aktuell ein Depot angehakt ist, und prüfen
    das erst beim Versand (analog zum bisherigen globalen Verhalten)."""
    uid  = user["id"]
    s    = load_settings()
    tz   = pytz.timezone(s.get("timezone", "Europe/Berlin"))
    day, wtime, dtime = get_user_digest_settings(user)
    wh, wm = _parse_hhmm(wtime, _DIGEST_TIME_DEFAULT)
    dh, dm = _parse_hhmm(dtime, _DAILY_DIGEST_TIME_DEFAULT)

    scheduler.add_job(
        send_weekly_digests, CronTrigger(
            day_of_week=_DOW_MAP[day], hour=wh, minute=wm, timezone=tz),
        args=[uid], id=f"weekly_digest_{uid}", replace_existing=True, misfire_grace_time=None)

    scheduler.add_job(
        send_daily_ath_digests,
        CronTrigger(hour=dh, minute=dm, day_of_week="mon-fri", timezone=tz),
        args=[uid], id=f"daily_ath_digest_{uid}", replace_existing=True, misfire_grace_time=None)

    log.info(f"Digest-Jobs für User '{user.get('name','?')}' geplant: "
             f"Wochenbericht {_DOW_MAP[day]} {wh:02d}:{wm:02d}, Tageszusammenfassung {dh:02d}:{dm:02d} (Mo–Fr)")


def unschedule_user_digest_jobs(user_id):
    """Entfernt beide Digest-Jobs eines Users (z.B. bei Löschung)."""
    for job_id in (f"weekly_digest_{user_id}", f"daily_ath_digest_{user_id}"):
        try: scheduler.remove_job(job_id)
        except Exception: pass


def schedule_all_user_digest_jobs():
    """Plant die Digest-Jobs für alle vorhandenen User neu (z.B. beim Start oder wenn sich
    die globale Zeitzone ändert, da die Cron-Trigger daran hängen)."""
    for u in load_users():
        schedule_user_digest_jobs(u)


def auto_parqet_sync_check():
    """Prüft jede Minute (gleiches Muster wie trading_window_check — läuft unabhängig von der
    System-Zeitzone exakt zur konfigurierten App-Zeitzone), ob für ein Depot ein automatischer
    Parqet-Sync fällig ist. Pro Depot konfigurierbar (Depot-Einstellungen → Parqet-Sektion):
    auto_sync_enabled, auto_sync_interval_hours, auto_sync_start_hour/_end_hour. Läuft nur
    Mo–Fr, immer zur vollen Stunde innerhalb des konfigurierten Zeitraums, im gewählten
    Intervall-Raster ab der Start-Stunde (z.B. Start=6, Intervall=4 → 6/10/14/18/22 Uhr)."""
    try:
        s   = load_settings()
        tz  = pytz.timezone(s.get("timezone", "Europe/Berlin"))
        now = datetime.now(tz)
        if now.minute != 0 or now.weekday() > 4:
            return
        # Ab hier läuft die eigentliche stündliche Prüfung (nicht bei jedem Minuten-Tick) —
        # das ist der Zeitpunkt, der fürs System-Status-Dashboard als "Job-Lauf" gilt.
        _t0 = time_mod.monotonic()
        hour = now.hour
        synced, failed, token_expired, last_err = 0, 0, 0, None
        for d in load_depots():
            pq = d.get("parqet", {})
            if not pq.get("connected") or not pq.get("auto_sync_enabled"):
                continue
            start_h  = pq.get("auto_sync_start_hour", 6)
            end_h    = pq.get("auto_sync_end_hour", 22)
            interval = pq.get("auto_sync_interval_hours", 4)
            if interval <= 0 or not (start_h <= hour <= end_h):
                continue
            if (hour - start_h) % interval != 0:
                continue
            try:
                # _parqet_sync_core meldet Fehler als (Antwort, Status) zurück statt zu werfen —
                # seit v2.8.47 wird der Status ausgewertet (vorher zählte nur eine Exception als
                # Fehler). 401 = Token abgelaufen: eigener Hinweis (parqet_token), weder Erfolg
                # noch Fehlschlag des Jobs.
                res    = _parqet_sync_core(d["id"], auto=True)
                status = res[1] if isinstance(res, tuple) and len(res) > 1 else 200
                if status == 401:
                    token_expired += 1
                elif status >= 400:
                    failed += 1
                    body_ = res[0] if isinstance(res[0], dict) else {}
                    last_err = str(body_.get("error") or f"HTTP {status}")
                    log.error(f"Automatischer Parqet-Sync fehlgeschlagen ({d['id']}): {last_err}")
                else:
                    synced += 1
            except Exception as e:
                failed += 1
                last_err = f"{type(e).__name__}: {e}"
                log.error(f"Automatischer Parqet-Sync fehlgeschlagen ({d['id']}): {e}")
        detail = f"{synced} synchronisiert, {failed} Fehler" if (synced or failed) else "kein Depot fällig"
        if token_expired: detail += f", {token_expired} Token abgelaufen"
        _job_stats["parqet_sync"] = {
            "last_run":    _now_iso(),
            "duration_ms": round((time_mod.monotonic() - _t0) * 1000),
            "success":     failed == 0,
            "detail":      detail,
        }
        # Hinweis-Center: Fehler festhalten bzw. nach einem erfolgreichen Lauf auflösen. Läufe ohne
        # fälliges Depot (oder nur mit abgelaufenem Token) ändern den Status nicht.
        if failed:
            _job_record("parqet_sync", False, last_err)
        elif synced:
            _job_record("parqet_sync", True)
    except Exception as e:
        log.warning(f"auto_parqet_sync_check fehlgeschlagen: {e}")


def start_scheduler():
    _restore_health_stats()
    _restore_last_refresh()
    scheduler.add_job(trading_window_check, "cron", minute="*", id="trading_check",
                      replace_existing=True, misfire_grace_time=None)
    scheduler.add_job(auto_parqet_sync_check, "cron", minute="*", id="auto_parqet_sync_check",
                      replace_existing=True, misfire_grace_time=None)
    scheduler.add_job(stall_watchdog_check, "cron", minute="*/5", id="stall_watchdog",
                      replace_existing=True, misfire_grace_time=None)
    # Hinweis-Center (seit v2.8.47): Beobachtungsbasis für überfällige Digests, Aufräumen, Abgleich
    scheduler.add_job(_overdue_pass, "cron", minute="*/15", id="overdue_check",
                      replace_existing=True, misfire_grace_time=None)
    # Versionsprüfung (seit v2.8.51): erste Prüfung kurz nach dem Start, danach alle 12 Stunden
    scheduler.add_job(_update_check_job, "interval", hours=_UPDATE_INTERVAL_H, id="update_check",
                      replace_existing=True, misfire_grace_time=3600,
                      next_run_time=datetime.now() + timedelta(seconds=30))
    schedule_all_user_digest_jobs()
    if not scheduler.running: scheduler.start()
    _overdue_pass()   # einmal sofort: Basis setzen, bevor die erste 15-Minuten-Marke erreicht ist
    log.info("Scheduler gestartet")

# ── Parqet OAuth (PKCE) ───────────────────────────────────────────
_oauth_states = {}

def calc_nachkauf_set(stocks, threshold=_NACHKAUF_THRESHOLD_DEFAULT):
    """
    Berechnet welche Aktien Nachkauf-Kandidaten sind:
    ≥20% unter ATH UND in den unteren threshold% nach Positionswert.
    threshold=0 bedeutet deaktiviert → leeres Set.
    Gibt ein Set von Tickern zurück.
    """
    if not threshold:
        return set()
    with_val = [s for s in stocks
                if s.get("buy_price_eur") and s.get("shares") and s.get("current_eur", 0) > 0]
    if len(with_val) < 2:
        return set()
    values   = sorted(s["current_eur"] * s["shares"] for s in with_val)
    cutoff_i = max(0, math.ceil(len(values) * threshold / 100) - 1)
    cutoff   = values[cutoff_i]
    result   = set()
    for s in with_val:
        pos_val  = s["current_eur"] * s["shares"]
        discount = (s["ath_eur"] - s["current_eur"]) / s["ath_eur"] * 100 if s.get("ath_eur", 0) > 0 else 0
        if discount >= 20 and pos_val <= cutoff:
            result.add(s["ticker"])
    return result

def calc_sector_gap_set(stocks, factor=0.5):
    """
    Diversifikations-Lücke: ermittelt welche Sektoren innerhalb von stocks
    unterrepräsentiert sind, und gibt die Ticker zurück, deren Sektor betroffen ist.
    Ein Sektor gilt als unterrepräsentiert wenn seine Positionsanzahl unter factor
    (Standard 50%) des Durchschnitts liegt. Aktien ohne Sektor werden bei der
    Durchschnittsberechnung ignoriert.
    Basis und Ziel sind immer dieselbe Liste: seit der Entkopplung der Watchlists
    vom Depot (v2.8.0) gibt es keinen Fall mehr, in dem gegen eine fremde Liste
    bewertet wird — Watchlists sind aus den Benachrichtigungen komplett heraus,
    und der Bestand wird gegen sich selbst bewertet. Gibt ein Set von Tickern zurück.
    """
    sectors = [s.get("sector") for s in stocks if s.get("sector")]
    if len(sectors) < 2:
        return set()
    counts    = Counter(sectors)
    avg       = len(sectors) / len(counts)
    underrep  = {sec for sec, cnt in counts.items() if cnt < avg * factor}
    if not underrep:
        return set()
    return {s["ticker"] for s in stocks if s.get("sector") in underrep}

def calc_buy_quantity(budget, multiplier, price):
    """
    Berechnet empfohlene Kaufmenge basierend auf Budget × Multiplikator.
    Erlaubt genau +1 Aktie wenn diese noch innerhalb von 120% des Budgets liegt.
    Gibt None zurück wenn kein Budget definiert oder Preis 0.
    """
    if not budget or not price or price <= 0:
        return None
    effective = budget * multiplier
    qty = int(effective / price)          # floor
    if qty < 1:
        return None
    if (qty + 1) * price <= effective * 1.2:
        qty += 1
    return qty

def get_client_id(depot):
    """Gibt die Parqet Client ID des Depots zurück."""
    return depot.get("parqet_client_id", "").strip()

def pkce_verifier():   return secrets.token_urlsafe(64)
def pkce_challenge(v): return base64.urlsafe_b64encode(hashlib.sha256(v.encode("ascii")).digest()).rstrip(b"=").decode("ascii")

def _try_refresh_token(depot_id, pq):
    """Gibt (new_pq, reason) zurück: new_pq ist bei Erfolg das aktualisierte Parqet-Objekt,
    sonst None. reason ist bei Erfolg None, sonst ein menschenlesbarer Grund für den
    Fehlschlag (z.B. der konkrete HTTP-Fehler von Parqet oder ein Timeout) — wird bis in
    den Verlauf-Eintrag/Push in handle_401() durchgereicht, damit die tatsächliche Ursache
    ohne Docker-Log-Zugriff sichtbar ist, statt nur generisch \"Token abgelaufen\"."""
    if not pq.get("refresh_token"): return None, "Kein Refresh Token vorhanden"
    with parqet_token_lock(depot_id):
        # Innerhalb des Locks IMMER den aktuellsten Stand neu laden, nicht das übergebene
        # (möglicherweise veraltete) pq verwenden — ein paralleler Aufruf könnte den
        # refresh_token zwischenzeitlich schon rotiert haben, während wir auf den Lock warteten.
        depots2 = load_depots()
        depot2  = next((d for d in depots2 if d["id"] == depot_id), None)
        if not depot2: return None, "Depot nicht gefunden"
        current_pq = depot2.get("parqet", {})
        # Falls ein paralleler Aufruf (z.B. Tages-Job vs. zeitgleicher manueller Sync) den
        # Token bereits erneuert hat, während wir gewartet haben: dessen Ergebnis übernehmen,
        # statt denselben (jetzt ungültigen) refresh_token ein zweites Mal zu verwenden.
        if current_pq.get("expires_at", 0) > int(time_mod.time()) + 30:
            return current_pq, None
        rt = current_pq.get("refresh_token")
        if not rt: return None, "Kein Refresh Token vorhanden"
        client_id = get_client_id(depot2)
        if not client_id: return None, "Keine Client ID hinterlegt"
        try:
            r = requests.post(PARQET_TOKEN_URL,
                              data={"grant_type":"refresh_token","refresh_token":rt,"client_id":client_id},
                              timeout=15)
            r.raise_for_status(); tokens = r.json()
            token_fields = {"access_token": tokens["access_token"],
                            "refresh_token": tokens.get("refresh_token", rt),
                            "expires_at": int(time_mod.time()) + tokens.get("expires_in", 3600),
                            "needs_reconnect": False}
            # Nur die Token-Felder in den frisch geladenen Stand übernehmen (seit v2.8.64) — andere
            # Parqet-Felder (pending_*, auto_sync_*, portfolio_*) können sich seit dem Laden oben
            # geändert haben und dürfen nicht mit dem älteren Stand überschrieben werden.
            def _store_tokens(depots):
                d = _depot_in(depots, depot_id)
                if not d: return {**current_pq, **token_fields}
                d["parqet"] = {**(d.get("parqet") or {}), **token_fields}
                return d["parqet"]
            new_pq = update_depots(_store_tokens)
            log.info(f"Parqet Token erneuert: {depot_id}"); return new_pq, None
        except Exception as e:
            log.error(f"Token Refresh fehlgeschlagen: {e}"); return None, str(e)

def parqet_api_get(depot, path, depot_id=None):
    pq    = depot.get("parqet", {}); token = pq.get("access_token", "")
    if not token: raise ValueError("Nicht mit Parqet verbunden")
    _t0 = time_mod.monotonic()
    try:
        r = requests.get(f"{PARQET_API_BASE}{path}",
                         headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                         timeout=15)
        if r.status_code == 401 and depot_id:
            log.warning(f"Parqet 401 — Token-Refresh für {depot_id}")
            new_pq, reason = _try_refresh_token(depot_id, pq)
            if new_pq:
                r = requests.get(f"{PARQET_API_BASE}{path}",
                                 headers={"Authorization": f"Bearer {new_pq['access_token']}", "Accept": "application/json"},
                                 timeout=15)
            else:
                # Grund am Fehler anhängen (statt nur generisch "401") — wird über die bestehende
                # Exception-Kette bis zu handle_401() in _parqet_sync_core() durchgereicht.
                detail = f" — {reason}" if reason else ""
                raise ValueError(f"401 Unauthorized: Token-Refresh fehlgeschlagen{detail}")
        r.raise_for_status()
        result = r.json()
    except Exception as e:
        # 401 (Token abgelaufen/Refresh fehlgeschlagen) ist kein Quellen-Ausfall — siehe
        # _track_source_call. Beide Varianten beginnen mit "401": HTTPError ("401 Client
        # Error: …") und der ValueError oben ("401 Unauthorized: …").
        _track_source_call("parqet", (time_mod.monotonic() - _t0) * 1000, error=e,
                           auth_error=str(e).startswith("401"))
        raise
    _track_source_call("parqet", (time_mod.monotonic() - _t0) * 1000)
    return result

# ── Parqet Split-Berechnung ───────────────────────────────────────
def _split_adj(isin, buy_dt_str, raw_shares):
    """Splitbereinigte Stückzahl: multipliziert Käufe VOR dem Split-Datum mit dem Faktor."""
    adjusted = raw_shares
    buy_date = buy_dt_str[:10]
    for split_date, ratio in splits_as_dict().get(isin, []):
        if buy_date < split_date:
            adjusted *= ratio
    return adjusted

def _fmt_price(v): return f"{v:.2f}" if v is not None else "—"
def _fmt_qty(v):   return f"{v:.6f}".rstrip("0").rstrip(".") if v is not None else "—"

def _names_match(n1, n2):
    """Strenger Namens-Abgleich: erstes signifikantes Wort muss übereinstimmen.
    Punkte werden zu Leerzeichen, generische Suffixe (Inc, Corp, SE...) werden ignoriert.
    Verhindert False-Matches z.B. PayPal vs SAP SE."""
    GENERIC = {"corp", "inc", "ltd", "llc", "plc", "holding", "holdings",
               "group", "company", "international", "global"}
    clean = lambda n: re.sub(r"[^a-z0-9 ]", " ", n.lower())  # Sonderzeichen → Leerzeichen
    sig   = lambda n: [w for w in clean(n).split() if len(w) >= 4 and w not in GENERIC]
    w1, w2 = sig(n1), sig(n2)
    if not w1 or not w2: return False   # kein signifikantes Wort → kein Match
    return w1[0] == w2[0]               # erstes signifikantes Wort muss übereinstimmen

def calculate_holdings(activities):
    """
    Berechnet splitbereinigten Durchschnittspreis und Stückzahl aus Parqet-Aktivitäten.
    Formel: avg = Σ(tatsächlich gezahlter Betrag) ÷ Σ(splitbereinigte Stückzahl)
    Korrekt unabhängig davon ob vor, nach oder beidseitig des Splits gekauft wurde.
    """
    holdings = {}
    for a in sorted(activities, key=lambda a: a.get("datetime", "")):
        asset    = a.get("asset", {}); isin = asset.get("isin")
        if not isin: continue
        atype    = a.get("type", "")
        raw_shrs = float(a.get("shares") or 0)
        price    = float(a.get("price") or 0)
        curr     = a.get("currency", "EUR")
        eur      = get_eur_rate(curr)
        cost_eur = raw_shrs * price * eur
        buy_dt   = a.get("datetime", "")

        if isin not in holdings:
            holdings[isin] = {"isin": isin, "name": asset.get("name", ""),
                              "shares": 0.0, "total_cost": 0.0}
        h = holdings[isin]
        if not h["name"] and asset.get("name"): h["name"] = asset["name"]

        if atype in ("buy", "transfer_in"):
            adj           = _split_adj(isin, buy_dt, raw_shrs)
            h["shares"]     += adj
            h["total_cost"] += cost_eur
        elif atype in ("sell", "transfer_out") and h["shares"] > 0:
            adj        = min(_split_adj(isin, buy_dt, raw_shrs), h["shares"])
            proportion = adj / h["shares"]
            h["shares"]     = max(0, h["shares"] - adj)
            h["total_cost"] = max(0, h["total_cost"] * (1 - proportion))

    return {
        isin: {**h, "avg_price_eur": round(h["total_cost"] / h["shares"], 4)}
        for isin, h in holdings.items()
        if h["shares"] > 0.001
    }

# ── Parqet Routes ─────────────────────────────────────────────────
@app.route("/api/depots/<depot_id>/parqet/connect", methods=["POST"])
def parqet_connect(depot_id):
    depots = load_depots()
    depot  = next((d for d in depots if d["id"] == depot_id), None)
    if not depot: return jsonify({"error": "Depot nicht gefunden"}), 404
    client_id = get_client_id(depot)
    if not client_id:
        return jsonify({"error": "Keine Parqet Client ID hinterlegt — bitte zuerst in den Depot-Einstellungen eintragen"}), 400
    verifier  = pkce_verifier(); challenge = pkce_challenge(verifier)
    state     = secrets.token_urlsafe(16)
    _oauth_states[state] = {"depot_id": depot_id, "verifier": verifier,
                             "client_id": client_id, "ts": int(time_mod.time())}
    for k in [k for k,v in _oauth_states.items() if time_mod.time()-v.get("ts",0)>600]:
        _oauth_states.pop(k, None)
    callback = f"{APP_URL}/api/parqet/callback"
    auth_url = (f"{PARQET_AUTH_URL}?client_id={urlquote(client_id, safe='')}&response_type=code"
                f"&scope=portfolio%3Aread&redirect_uri={urlquote(callback)}"
                f"&code_challenge={challenge}&code_challenge_method=S256&state={state}")
    return jsonify({"auth_url": auth_url})

@app.route("/api/parqet/callback", methods=["GET"])
def parqet_callback():
    code  = request.args.get("code", ""); state = request.args.get("state", "")
    error = request.args.get("error", "")
    if error: return redirect(f"{APP_URL}?parqet_error={urlquote(error)}")
    entry = _oauth_states.pop(state, None)
    if not entry: return redirect(f"{APP_URL}?parqet_error=invalid_state")
    depot_id  = entry["depot_id"]; verifier = entry["verifier"]
    client_id = entry["client_id"]
    callback  = f"{APP_URL}/api/parqet/callback"
    try:
        r = requests.post(PARQET_TOKEN_URL,
                          data={"grant_type":"authorization_code","code":code,
                                "redirect_uri":callback,"client_id":client_id,
                                "code_verifier":verifier}, timeout=15)
        r.raise_for_status(); tokens = r.json()
    except Exception as e:
        log.error(f"Token Exchange: {e}")
        return redirect(f"{APP_URL}?parqet_error=token_exchange_failed")
    def _store_connection(depots):
        for d in depots:
          if d["id"] == depot_id:
              # Bestehende Parqet-Einstellungen übernehmen und nur die Token-Felder ersetzen (seit v2.8.62).
              # Vorher wurde das ganze Objekt neu gebaut — nach „Neu verbinden“ waren damit die Auto-Sync-
              # Einstellungen weg, die parqet_reconnect() eigens aufbewahrt, und der automatische Sync
              # lief unbemerkt nicht mehr. Nach parqet_reconnect() fehlt portfolio_id ohnehin (die App
              # bietet danach die Portfolio-Auswahl an); bei einem direkten Neu-Verbinden bleibt sie.
              pq = {k: v for k, v in (d.get("parqet") or {}).items()
                    if k not in ("access_token", "refresh_token", "expires_at", "needs_reconnect")}
              pq.update({"access_token": tokens["access_token"],
                         "refresh_token": tokens.get("refresh_token"),
                         "expires_at": int(time_mod.time()) + tokens.get("expires_in", 3600),
                         "connected": True})
              pq.setdefault("portfolio_id", None)
              pq.setdefault("last_sync", None)
              d["parqet"] = pq
              return None
        return DEPOTS_UNCHANGED
    update_depots(_store_connection); log.info(f"Parqet verbunden: {depot_id}")
    return redirect(f"{APP_URL}?parqet_connected={depot_id}")

@app.route("/api/depots/<depot_id>/parqet/undo-sync", methods=["POST"])
def parqet_undo_sync(depot_id):
    """Stellt den Depot-Stand vor dem letzten Parqet-Sync wieder her."""
    bak = depot_backup_file(depot_id)
    if not os.path.exists(bak):
        return jsonify({"error": "Kein Backup vorhanden"}), 404
    with depot_lock(depot_id):
        shutil.copy2(bak, depot_file(depot_id))
        os.remove(bak)
    add_log("manual_refresh", "Sync rückgängig gemacht",
            f"Depot {depot_id} auf Stand vor letztem Sync zurückgesetzt", True, depot_id=depot_id)
    log.info(f"Parqet Sync rückgängig: {depot_id}")
    return jsonify({"ok": True})

@app.route("/api/depots/<depot_id>/parqet/disconnect", methods=["POST"])
def parqet_disconnect(depot_id):
    def _drop_parqet(depots):
        d = _depot_in(depots, depot_id)
        if not d or "parqet" not in d: return DEPOTS_UNCHANGED
        d.pop("parqet", None)
    update_depots(_drop_parqet); return jsonify({"ok": True})

@app.route("/api/depots/<depot_id>/parqet/reconnect", methods=["POST"])
def parqet_reconnect(depot_id):
    def _reset_connection(depots):
        for d in depots:
          if d["id"] == depot_id and "parqet" in d:
              old = d["parqet"]
              # Auto-Sync-Konfiguration bewusst über den Reconnect hinweg erhalten — sonst würde
              # ein Token-Reconnect (unabhängiges Problem) den erst hier eingeführten Toggle
              # stillschweigend wieder deaktivieren.
              d["parqet"] = {"connected": False,
                             "auto_sync_enabled": old.get("auto_sync_enabled", False),
                             "auto_sync_interval_hours": old.get("auto_sync_interval_hours", 4),
                             "auto_sync_start_hour": old.get("auto_sync_start_hour", 6),
                             "auto_sync_end_hour": old.get("auto_sync_end_hour", 22)}
              return None
        return DEPOTS_UNCHANGED
    update_depots(_reset_connection); return jsonify({"ok": True})

@app.route("/api/depots/<depot_id>/parqet/status", methods=["GET"])
def parqet_status(depot_id):
    depot = get_depot(depot_id)
    if not depot: return jsonify({"error": "Nicht gefunden"}), 404
    pq = depot.get("parqet", {})
    return jsonify({"connected": pq.get("connected", False), "portfolio_id": pq.get("portfolio_id"),
                    "portfolio_name": pq.get("portfolio_name"),
                    "last_sync": pq.get("last_sync"),
                    "has_client_id": bool(get_client_id(depot)),
                    "needs_reconnect": pq.get("needs_reconnect", False),
                    "auto_sync_enabled": pq.get("auto_sync_enabled", False),
                    "auto_sync_interval_hours": pq.get("auto_sync_interval_hours", 4),
                    "auto_sync_start_hour": pq.get("auto_sync_start_hour", 6),
                    "auto_sync_end_hour": pq.get("auto_sync_end_hour", 22),
                    "pending_removed": pq.get("pending_removed", []),
                    "pending_mismatches": pq.get("pending_mismatches", []),
                    "pending_new": pq.get("pending_new", []),
                    "has_backup": os.path.exists(depot_backup_file(depot_id)),
                    "backup_time": (
                        datetime.fromtimestamp(os.path.getmtime(depot_backup_file(depot_id)))
                        .strftime("%d.%m.%Y %H:%M")
                        if os.path.exists(depot_backup_file(depot_id)) else None
                    )})

@app.route("/api/depots/<depot_id>/parqet/portfolios", methods=["GET"])
def parqet_portfolios(depot_id):
    depot = get_depot(depot_id)
    if not depot or not depot.get("parqet", {}).get("connected"):
        return jsonify({"error": "Nicht verbunden"}), 400
    try:
        raw  = parqet_api_get(depot, "/portfolios", depot_id)
        pf   = (raw if isinstance(raw, list)
                else raw.get("portfolios") or raw.get("items") or raw.get("data")
                or raw.get("result") or raw.get("content") or raw.get("records")
                or ([raw] if "id" in raw else []))
        return jsonify(pf)
    except Exception as e:
        log.error(f"Parqet /portfolios Fehler: {e}")
        return jsonify({"error": str(e)}), 502

@app.route("/api/depots/<depot_id>/parqet/select-portfolio", methods=["POST"])
def parqet_select_portfolio(depot_id):
    body = _body()
    pid  = body.get("portfolio_id")
    # Parqet-Portfolio-IDs sind kurze Kennungen ohne Leer- oder Sonderzeichen
    if not isinstance(pid, str) or not re.fullmatch(r"[A-Za-z0-9_.:\-]{1,100}", pid):
        return jsonify({"error": "portfolio_id erforderlich"}), 400
    if not existing_depot(depot_id): return jsonify({"error": "Depot nicht gefunden"}), 404
    pname = _clean_text(body.get("portfolio_name"), _MAX_NAME) or None
    def _select(depots):
        d = _depot_in(depots, depot_id)
        if not d: return DEPOTS_UNCHANGED
        pq = d.setdefault("parqet", {})
        pq["portfolio_id"]   = pid
        pq["portfolio_name"] = pname  # nur fürs Anzeigen im Status — kein Feld der Parqet-API selbst
    update_depots(_select); return jsonify({"ok": True})

class ParqetIncompleteError(ValueError):
    """Parqet-Aktivitäten möglicherweise unvollständig geladen (Paginierung nicht erkannt)."""

_PARQET_PAGE_LIMIT = 500   # Seitengröße der Activities-Abfrage (laut Parqet-API maximal)
_PARQET_MAX_PAGES  = 100   # Notbremse gegen Endlosschleifen bei fehlerhaftem Cursor
_PARQET_CURSOR_KEYS = ("nextCursor", "next_cursor", "cursor", "next", "nextPageToken", "next_page_token")
_PARQET_CURSOR_CONTAINERS = ("pagination", "meta", "paging", "page", "links")

def _extract_next_cursor(data):
    """Sucht den Cursor der Folgeseite in einer Parqet-Antwort. Bisher wurde nur das Top-Level-
    Feld 'nextCursor' gelesen (bis v2.8.42) — fehlte es oder hieß es anders, endete der Abruf
    stillschweigend nach der ersten Seite. Jetzt: mehrere übliche Feldnamen, auch in
    verschachtelten Objekten (pagination/meta/…). Gibt None zurück, wenn keiner gefunden wird."""
    if not isinstance(data, dict): return None
    for key in _PARQET_CURSOR_KEYS:
        v = data.get(key)
        if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v): return v
    for cont in _PARQET_CURSOR_CONTAINERS:
        c = data.get(cont)
        if isinstance(c, dict):
            for key in _PARQET_CURSOR_KEYS:
                v = c.get(key)
                if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v): return v
    return None

def _paginate_parqet_activities(depot, depot_id, base_url, strict=True):
    """Lädt alle Seiten einer Activities-Abfrage. Gibt (aktivitäten, info) zurück.
    info: pages, cursors_seen, page_sizes, top_level_keys (der ersten Seite), truncated.
    'truncated' = eine Seite hatte genau _PARQET_PAGE_LIMIT Einträge, aber es wurde kein Cursor
    erkannt (oder er wiederholte sich) — die Daten sind dann möglicherweise unvollständig.
    strict=True (Sync): wirft in diesem Fall ParqetIncompleteError, statt mit unvollständigen
    Daten Bestände zu überschreiben. strict=False (Diagnose): liefert, was da ist."""
    acts, cursors, sizes = [], [], []
    top_keys, truncated, cursor, pages = None, False, None, 0
    sep = "&" if "?" in base_url else "?"
    while True:
        url = f"{base_url}{sep}limit={_PARQET_PAGE_LIMIT}"
        if cursor is not None: url += f"&cursor={urlquote(str(cursor), safe='')}"
        data = parqet_api_get(depot, url, depot_id); pages += 1
        page = data.get("activities", data) if isinstance(data, dict) else data
        page = page if isinstance(page, list) else []
        if top_keys is None and isinstance(data, dict): top_keys = sorted(data.keys())
        acts.extend(page); sizes.append(len(page))
        nxt = _extract_next_cursor(data)
        if nxt is None:
            if len(page) >= _PARQET_PAGE_LIMIT: truncated = True
            break
        if str(nxt) in cursors or str(nxt) == str(cursor):
            truncated = True; break   # Cursor wiederholt sich → Endlosschleife verhindern
        cursors.append(str(nxt)); cursor = nxt
        if pages >= _PARQET_MAX_PAGES:
            truncated = True; break
    info = {"pages": pages, "page_sizes": sizes, "cursors_seen": [c[:60] for c in cursors],
            "top_level_keys": top_keys, "truncated": truncated}
    if truncated and strict:
        raise ParqetIncompleteError(
            f"Parqet lieferte {len(acts)} Aktivitäten, aber keine erkennbare Folgeseite "
            f"(Seitengröße {_PARQET_PAGE_LIMIT}, {pages} Seite(n)) — Daten möglicherweise "
            "unvollständig, Sync abgebrochen und nichts überschrieben.")
    return acts, info

def _fetch_all_parqet_activities(depot, depot_id, pid):
    """Lädt alle Parqet-Aktivitäten (buy/sell/transfer/dividend) vollständig paginiert.
    Wirft eine Exception bei Netzwerk- oder API-Fehlern und ParqetIncompleteError, wenn die
    Paginierung nicht zuverlässig erkannt wurde (siehe _paginate_parqet_activities, v2.8.43 —
    zuvor wurden bei genau 500 Treffern ohne 'nextCursor' stillschweigend Aktivitäten
    verworfen und daraus falsche Stückzahlen berechnet).
    dividend seit v2.8.25 ergänzt (für _sync_earnings) — calculate_holdings() ignoriert
    den Typ unverändert (nur buy/sell/transfer_* werden dort behandelt), kein Risiko
    für die bestehende Holdings-Berechnung."""
    acts, _info = _paginate_parqet_activities(depot, depot_id, _parqet_activities_base_url(pid))
    return acts

def _parqet_activities_base_url(pid):
    return (f"/portfolios/{pid}/activities"
            f"?activityType=buy&activityType=sell"
            f"&activityType=transfer_in&activityType=transfer_out"
            f"&activityType=dividend"
            f"&assetType=security")

def _resolve_isin_name(isin):
    """Best-effort Namensauflösung per ISIN. Fallback für Fälle, in denen weder die lokale
    Depot-Aktie (mehr) existiert noch Parqet selbst einen Namen liefert — Parqets
    Activities-Antworten enthalten für Wertpapiere laut offizieller API-Doku nur
    assetIdentifierType/isin, anders als /holdings (das asset.name liefert, aber nur für
    aktuell gehaltene Positionen — bei komplett verkauften/entfernten Positionen hilft das
    also auch nicht). Zwei Versuche nacheinander, dieselben zwei Quellen wie in der
    ISIN-Suche im Hinzufügen-Modal (api_search):
    1) Börse Frankfurt quick_search — für viele deutsche/europäische Listings zuständig
    2) Yahoo Finance search — deckt auch große, primär im Ausland gehandelte Werte ab, bei
       denen Börse Frankfurt keinen Treffer liefert (z.B. wenn dort nur ein selten
       gehandeltes Zweitlisting oder gar kein Eintrag existiert)
    Gibt None bei Fehlschlag beider Versuche zurück, wirft nie."""
    if not isin: return None
    try:
        bh = {"User-Agent":"Mozilla/5.0","Accept":"application/json",
              "Origin":"https://www.boerse-frankfurt.de","Referer":"https://www.boerse-frankfurt.de/"}
        r = requests.get(f"https://api.boerse-frankfurt.de/v1/search/quick_search?searchTerms={urlquote(isin)}&limit=1",
                         headers=bh, timeout=8)
        items = r.json().get("data", [])
        if items and items[0].get("name"):
            return items[0]["name"]
        log.info(f"ISIN-Namensauflösung: Börse Frankfurt kein Treffer für {isin} (Status {r.status_code})")
    except Exception as e:
        log.warning(f"ISIN-Namensauflösung (Börse Frankfurt) fehlgeschlagen für {isin}: {e}")
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v1/finance/search"
                         f"?q={urlquote(isin)}&quotesCount=1&newsCount=0&listsCount=0",
                         headers=YH, timeout=8)
        quotes = r.json().get("quotes", [])
        if quotes:
            name = quotes[0].get("longname") or quotes[0].get("shortname")
            if name: return name
        log.info(f"ISIN-Namensauflösung: auch Yahoo kein Treffer für {isin} (Status {r.status_code})")
    except Exception as e:
        log.warning(f"ISIN-Namensauflösung (Yahoo) fehlgeschlagen für {isin}: {e}")
    return None

_MAX_RESOLVE_ATTEMPTS = 5

def _heal_unresolved_names(entries):
    """Trägt fehlende Namen nach — sowohl bei frisch erzeugten Einträgen ohne lokalen
    Stocks-Match/Parqet-Namen als auch bei älteren, bereits ohne Namen gespeicherten Einträgen
    (z.B. aus der Zeit vor dieser Auflösung, oder von Positionen die schon vor diesem Sync aus
    dem Bestand entfernt wurden). Begrenzter Zähler statt dauerhaftem Boolean-Flag (v2.8.28) —
    damit ein Eintrag, der z.B. nur an einem kurzzeitigen API-Fehlschlag oder einer inzwischen
    verbesserten Auflösungslogik (Yahoo-Fallback ergänzt) scheiterte, bei einem der nächsten
    Syncs noch eine Chance bekommt, statt für immer hängen zu bleiben. Nach _MAX_RESOLVE_ATTEMPTS
    erfolglosen Versuchen wird endgültig aufgegeben (vermutlich delistetes/obskures Papier).
    Gibt zurück, ob sich an der Liste etwas geändert hat (steuert, ob ein Save nötig ist)."""
    changed = False
    for e in entries:
        if e.get("name"): continue
        attempts = e.get("name_resolve_attempts", 0)
        if attempts >= _MAX_RESOLVE_ATTEMPTS: continue
        resolved = _resolve_isin_name(e.get("isin"))
        if resolved:
            e["name"] = resolved
            e.pop("name_resolve_attempts", None)
        else:
            e["name_resolve_attempts"] = attempts + 1
        e.pop("name_unresolved", None)  # Altfeld aus v2.8.26 — durch den Zähler abgelöst
        changed = True
    return changed

def _sync_earnings(depot_id, activities, stocks):
    """Extrahiert Sell- (realisierte G/V) und Dividend-Aktivitäten aus einer per Parqet-Sync
    geladenen Aktivitätenliste und ergänzt realized_gains.json/dividends.json um neue
    Einträge. Dedup über Parqets eigene, global eindeutige Aktivitäts-ID (`id`) — bei jedem
    Sync werden alle Aktivitäten seit Anfang erneut geladen, nicht nur neue. Rein additiv,
    verändert weder stocks noch die Holdings-Berechnung. Gibt (neue_dividenden, neue_realized)
    für den Sync-Verlaufseintrag zurück."""
    isin_lookup = {s.get("isin"): (s.get("ticker", ""), s.get("name", ""))
                   for s in stocks if s.get("isin")}

    # realized_gains.json und dividends.json sind depotübergreifend — eigener Datei-Lock statt
    # nur depot_lock(depot_id), sonst überschreiben sich zwei gleichzeitige Syncs (seit v2.8.63).
    # Lock-Reihenfolge: depot_lock → Datei-Lock; die Namens-PATCH-Routen nehmen nur den Datei-Lock.
    with file_lock(REALIZED_GAINS_FILE):
        realized  = load_realized_gains()
        known_rg  = {e["activity_id"] for e in realized if e.get("activity_id")}
        new_rg    = 0
        for a in activities:
            if a.get("type") != "sell": continue
            aid = a.get("id")
            if not aid or aid in known_rg: continue
            isin          = a.get("asset", {}).get("isin")
            curr          = a.get("currency", "EUR")
            eur           = get_eur_rate(curr)
            ticker, name  = isin_lookup.get(isin, ("", ""))
            gains, gains_net = a.get("realizedGains"), a.get("realizedGainsNet")
            realized.append({
                "id": str(_uuid.uuid4())[:8], "activity_id": aid, "depot_id": depot_id,
                "isin": isin, "ticker": ticker, "name": name or a.get("asset", {}).get("name", ""),
                "sell_datetime": a.get("datetime"), "shares": a.get("shares"), "price": a.get("price"),
                "currency": curr,
                "realized_gains": gains, "realized_gains_net": gains_net,
                "realized_gains_eur":     round((gains or 0) * eur, 2),
                "realized_gains_net_eur": round((gains_net or 0) * eur, 2),
                "avg_holding_period_days": a.get("avgHoldingPeriod"),
            })
            known_rg.add(aid); new_rg += 1
        if _heal_unresolved_names(realized) or new_rg: save_realized_gains(realized)

    with file_lock(DIVIDENDS_FILE):
        dividends = load_dividends()
        known_div = {e["activity_id"] for e in dividends if e.get("activity_id")}
        new_div   = 0
        for a in activities:
            if a.get("type") != "dividend": continue
            aid = a.get("id")
            if not aid or aid in known_div: continue
            isin          = a.get("asset", {}).get("isin")
            curr          = a.get("currency", "EUR")
            eur           = get_eur_rate(curr)
            ticker, name  = isin_lookup.get(isin, ("", ""))
            amount, amount_net = a.get("amount"), a.get("amountNet")
            dividends.append({
                "id": str(_uuid.uuid4())[:8], "activity_id": aid, "depot_id": depot_id,
                "isin": isin, "ticker": ticker, "name": name or a.get("asset", {}).get("name", ""),
                "pay_datetime": a.get("datetime"), "amount": amount, "amount_net": amount_net,
                "tax": a.get("tax"), "fee": a.get("fee"), "currency": curr,
                "amount_eur":     round((amount or 0) * eur, 2),
                "amount_net_eur": round((amount_net if amount_net is not None else amount or 0) * eur, 2),
            })
            known_div.add(aid); new_div += 1

        # Nachtrag für Alt-Einträge ohne amount_net_eur (Stand vor v2.8.30) — die Rohaktivität
        # ist in diesem Sync ohnehin schon geladen, kein zusätzlicher API-Call nötig.
        activities_by_id = {a.get("id"): a for a in activities if a.get("id")}
        backfilled = 0
        for e in dividends:
            if e.get("amount_net_eur") is not None: continue
            raw = activities_by_id.get(e.get("activity_id"))
            if not raw: continue
            amount_net = raw.get("amountNet")
            eur = get_eur_rate(e.get("currency", "EUR"))
            e["amount_net"]     = amount_net
            e["amount_net_eur"] = round((amount_net if amount_net is not None else e.get("amount") or 0) * eur, 2)
            backfilled += 1

        if _heal_unresolved_names(dividends) or new_div or backfilled: save_dividends(dividends)

    return new_div, new_rg


def _parqet_sync_core(depot_id, auto=False):
    """Kernlogik des Parqet-Syncs, unabhängig vom HTTP-Kontext aufrufbar (Route-Wrapper
    parqet_sync() für den manuellen Sync, auto_parqet_sync_check() für den Scheduler-Job).
    Gibt (response_dict, status_code) zurück statt einer Flask-Response — jsonify() braucht
    keinen Request-Kontext, ist aber unnötig, solange wir aus dem Scheduler-Thread aufrufen.
    auto=True aktiviert zwei Dinge, die nur beim Hintergrund-Sync greifen: (1) removed[]/
    mismatches[] werden zusätzlich nach ISIN gemerged in depot["parqet"]["pending_removed"/
    "pending_mismatches"] persistiert, damit sie beim nächsten Besuch nicht verloren gehen
    (beim manuellen Sync zeigt stattdessen sofort das Modal in der laufenden Session), und
    (2) bei komplett entfernten Positionen geht zusätzlich eine Apprise-Push raus — obligatorisch,
    unabhängig von weiteren Schaltern, da dies sonst unbemerkt bleiben könnte."""
    depots = load_depots()
    depot = next((d for d in depots if d["id"] == depot_id), None)
    if not depot or not depot.get("parqet", {}).get("connected"):
        return {"error": "Nicht verbunden"}, 400
    pq = depot["parqet"]; pid = pq.get("portfolio_id")
    if not pid: return {"error": "Kein Portfolio ausgewählt"}, 400

    def handle_401(e):
        def _flag(d2):
            d = _depot_in(d2, depot_id)
            if not d or "parqet" not in d: return DEPOTS_UNCHANGED
            was = d["parqet"].get("needs_reconnect", False)
            d["parqet"]["needs_reconnect"] = True
            return (was, d.get("name", depot_id))
        flagged = update_depots(_flag)
        was_already_flagged, depot_name = flagged if flagged else (True, depot_id)
        # Obligatorische Meldung nur beim Übergang False→True (nicht bei jedem erneuten
        # 401, sonst Spam bei stündlichen Auto-Sync-Versuchen, solange ungelöst) und nur
        # beim automatischen Sync — der manuelle zeigt den Modal-Status ohnehin sofort in
        # der laufenden Session. Analog zum obligatorischen Push bei komplett entfernten
        # Positionen: unabhängig von notifications_enabled, da sonst unbemerkt bleiben
        # könnte, dass der automatische Sync seit dem Token-Ablauf gar nichts mehr tut.
        if auto and not was_already_flagged:
            reason = str(e)
            add_log("system", f"🔒 Parqet-Verbindung getrennt: {depot_name}",
                    f"Token-Erneuerung fehlgeschlagen: {reason}\n\nBitte in den Depot-Einstellungen neu verbinden.",
                    False, depot_id=depot_id)
            urls, mention, _ = resolve_notification_settings(depot_id)
            send_apprise(
                f"🔒 Parqet-Verbindung getrennt — {depot_name}",
                f"Der automatische Sync konnte den Token nicht erneuern: {reason}\n\n"
                "Bitte in den Depot-Einstellungen neu verbinden — bis dahin synchronisiert dieses Depot nicht mehr.",
                urls, mention=mention, depot_id=depot_id)
        return {"error": str(e), "needs_reconnect": True}, 401

    # 1) Holdings → ISIN-Map aufbauen
    try:
        hld = parqet_api_get(depot, f"/portfolios/{pid}/holdings", depot_id)
        pq_holdings = hld.get("items", []) if isinstance(hld, dict) else []
    except Exception as e:
        err = str(e)
        if "401" in err or "Unauthorized" in err: return handle_401(e)
        return {"error": f"Holdings-Fehler: {e}"}, 502

    isin_map = {ph.get("asset", {}).get("isin"): ph.get("asset", {}).get("name", "")
                for ph in pq_holdings if ph.get("asset", {}).get("isin")}

    # Ab hier zwei aufeinanderfolgende load-modify-save-Zyklen auf derselben Depot-Datei
    # (ISIN-Ergänzung, dann der eigentliche Merge) — unter einem gemeinsamen Lock, damit
    # kein anderer Request (oder der Scheduler) dazwischen auf einer alten Kopie speichert.
    with depot_lock(depot_id):
        # 2) Fehlende ISINs in Depot-Aktien ergänzen (strenger Namens-Abgleich)
        stocks = load_stocks(depot_id); enriched = 0
        for s in stocks:
            if s.get("isin"): continue
            for isin, pname in isin_map.items():
                if _names_match(s["name"], pname):
                    s["isin"] = isin; enriched += 1
                    log.info(f"ISIN ergänzt: '{s['name']}' → {isin} (via '{pname}')")
                    break
        if enriched: save_stocks(depot_id, stocks); log.info(f"{enriched} ISINs ergänzt")

        # 3) Aktivitäten laden (paginiert)
        try:
            all_activities = _fetch_all_parqet_activities(depot, depot_id, pid)
        except ParqetIncompleteError as e:
            # Sicherheitsnetz (v2.8.43): unvollständig geladene Aktivitäten würden falsche
            # Stückzahlen/Einstände erzeugen und echte Bestände überschreiben → nichts schreiben.
            # Zusätzlicher Verlaufseintrag, weil der Scheduler den zurückgegebenen Fehler sonst
            # nicht bemerkt (zählt den Lauf als "synchronisiert") und der Abbruch unsichtbar bliebe.
            log.error(f"Parqet-Sync abgebrochen ({depot_id}): {e}")
            add_log("system", f"⚠️ Parqet-Sync abgebrochen: {depot.get('name', depot_id)}",
                    f"{e}\n\nEs wurde nichts geändert.", False, depot_id=depot_id)
            return {"error": f"Parqet API Fehler: {e}"}, 502
        except Exception as e:
            err = str(e)
            if "401" in err or "Unauthorized" in err: return handle_401(e)
            return {"error": f"Parqet API Fehler: {e}"}, 502

        log.info(f"Parqet Sync {depot['name']}: {len(all_activities)} Aktivitäten")

        # 4) Splitbereinigten Einstand berechnen und abgleichen
        holdings = calculate_holdings(all_activities)
        # ISINs, für die überhaupt Aktivitäten bei Parqet vorliegen (auch komplett verkaufte,
        # die calculate_holdings bei Stückzahl 0 bereits herausfiltert) — nötig, um "komplett
        # verkauft" von "nie bei Parqet getrackt" zu unterscheiden.
        isins_with_activity = {a.get("asset", {}).get("isin") for a in all_activities if a.get("asset", {}).get("isin")}
        stocks   = load_stocks(depot_id)
        src = depot_file(depot_id); bak = depot_backup_file(depot_id)
        updated, new_stocks, mismatches, removed = [], [], [], []
        updated_details = []  # Detailzeilen (alt → neu) für den Verlaufseintrag

        # 4a) Bei Parqet komplett verkaufte Positionen erkennen (Stückzahl dort jetzt 0,
        # aber im ATH-Tracker noch vorhanden) → nicht automatisch löschen, nur zur
        # Bestätigung vormerken (siehe apply-removal).
        for s in stocks:
            isin = s.get("isin")
            if isin and isin in isins_with_activity and isin not in holdings:
                removed.append({"isin": isin, "name": s["name"], "ticker": s.get("ticker", ""),
                                "shares": s.get("shares"), "buy_price_eur": s.get("buy_price_eur")})

        for isin, h in holdings.items():
            match = next((s for s in stocks if s.get("isin") == isin), None)
            if match:
                # ISIN stimmt überein → direkt aktualisieren (kein Namens-Check nötig)
                new_price  = h["avg_price_eur"]
                new_shares = round(h["shares"], 6)
                old_price  = match.get("buy_price_eur")
                old_shares = match.get("shares")
                # Nur als geändert markieren wenn sich Werte wirklich unterscheiden
                actually_changed = (
                    round(old_price or 0, 4) != round(new_price or 0, 4) or
                    round(old_shares or 0, 6) != new_shares
                )
                match["buy_price_eur"] = new_price
                match["shares"]        = new_shares
                match["isin"]          = isin
                # Herkunfts-Flag (v2.8.15): Werte kommen von Parqet → P-Badge im Frontend.
                # Bewusst auch bei unveränderten Werten gesetzt, damit Bestandsdaten aus
                # der Zeit vor dem Flag es beim nächsten Sync nachgezogen bekommen.
                match["parqet_synced"] = True
                if actually_changed:
                    # Detailzeile für den Verlauf: nur die Felder, die sich tatsächlich geändert haben
                    parts = []
                    if round(old_price or 0, 4) != round(new_price or 0, 4):
                        parts.append(f"Einstand {_fmt_price(old_price)} → {_fmt_price(new_price)} EUR")
                    if round(old_shares or 0, 6) != new_shares:
                        parts.append(f"Stück {_fmt_qty(old_shares)} → {_fmt_qty(new_shares)}")
                    tick = f" ({match['ticker']})" if match.get("ticker") else ""
                    updated_details.append(f"• {match['name']}{tick}: " + ", ".join(parts))
                    updated.append(match["name"])
                    log.info(f"Sync GEÄNDERT: {match['name']} Einstand={new_price:.2f}€ Stk={new_shares:.4f}")
                else:
                    log.debug(f"Sync unverändert: {match['name']}")
            else:
                new_stocks.append({"isin": isin, "name": h["name"],
                                   "shares": round(h["shares"], 6), "buy_price_eur": h["avg_price_eur"]})

        # Backup nur wenn sich etwas ändert
        if (updated or new_stocks) and os.path.exists(src):
            shutil.copy2(src, bak)
        save_stocks(depot_id, stocks)
        # last_sync/needs_reconnect auf FRISCH geladenem Stand setzen, nicht auf dem ganz zu
        # Beginn von _parqet_sync_core geladenen `depots` — der ist veraltet, falls
        # Schritt 1 oder 3 zwischenzeitlich per 401 einen Parqet-Token-Refresh ausgelöst und
        # bereits gespeichert hat. Parqet-Refresh-Tokens sind Single-Use: würden wir hier den
        # alten `depots`-Stand zurückspeichern, überschreiben wir den frisch rotierten Token
        # wieder mit dem bereits verbrauchten alten — der nächste Sync scheitert dann mit
        # 400 invalid_grant, obwohl der Refresh Sekunden zuvor noch erfolgreich war (genau so
        # am 10.08.2026 real beobachtet: Sync 21:37 erfolgreich inkl. Refresh, Sync 21:58
        # scheitert — 21 Minuten später, weit unter jeder plausiblen Ablauffrist).
        def _store_sync_result(depots_final):
            for d in depots_final:
              if d["id"] == depot_id and "parqet" in d:
                  d["parqet"]["last_sync"] = _now().strftime("%d.%m.%Y %H:%M")
                  d["parqet"].pop("needs_reconnect", None)
                  # Neue Aktien bei Parqet (ISIN noch nicht im Depot) vormerken, damit sie auch nach
                  # einem automatischen Sync oder einem geschlossenen Import-Modal nicht verloren
                  # gehen. Bewusst ERSETZT statt gemerged: die Liste wird bei jedem Sync aus dem
                  # tatsächlichen Stand neu abgeleitet und bereinigt sich damit selbst (importierte
                  # oder inzwischen entfernte Aktien fallen automatisch heraus).
                  d["parqet"]["pending_new"] = new_stocks
                  if auto:
                      # Nur beim automatischen Sync: removed/mismatches zusätzlich nach ISIN
                      # gemerged persistieren (nicht überschreiben — mehrere Auto-Läufe können
                      # zwischen zwei App-Besuchen liegen, bereits gemeldete Fälle bleiben also
                      # bestehen, werden aber nicht dupliziert).
                      pend_rem = {r["isin"]: r for r in d["parqet"].get("pending_removed", [])}
                      for r in removed: pend_rem[r["isin"]] = r
                      d["parqet"]["pending_removed"] = list(pend_rem.values())
                      pend_mis = {m["isin"]: m for m in d["parqet"].get("pending_mismatches", [])}
                      for m in mismatches: pend_mis[m["isin"]] = m
                      d["parqet"]["pending_mismatches"] = list(pend_mis.values())
                  return None
            return DEPOTS_UNCHANGED
        update_depots(_store_sync_result)

        # Erträge (realisierte G/V + Dividenden) — rein additiv, siehe _sync_earnings.
        # Nutzt dieselbe bereits geladene all_activities-Liste, kein zusätzlicher API-Call.
        new_div, new_rg = _sync_earnings(depot_id, all_activities, stocks)

        log_body = f"Aktualisiert: {len(updated)} | Neu: {len(new_stocks)} | Konflikte: {len(mismatches)} | Verkauft: {len(removed)}"
        if new_div or new_rg:
            log_body += f" | Neue Dividenden: {new_div} | Neue realisierte G/V: {new_rg}"
        if updated_details:
            log_body += "\n\nAktualisiert:\n" + "\n".join(updated_details)
        if new_stocks:
            log_body += "\n\nNeu bei Parqet (noch nicht im Depot):\n" + "\n".join(
                f"• {n['name'] or n['isin']} ({n['isin']})" for n in new_stocks)
        # "system" statt "manual_refresh" beim automatischen Sync — analog zum früheren
        # Token-Refresh-Job (v2.8.20), damit im Verlauf klar zwischen Klick und Hintergrund-
        # Lauf unterschieden werden kann, ohne einen neuen Typ/Label/Class-Fall zu brauchen.
        etype = "system" if auto else "manual_refresh"
        title = f"🔗⏱ Automatischer Parqet-Sync: {depot['name']}" if auto else f"Parqet Sync: {depot['name']}"
        add_log(etype, title, log_body, True, depot_id=depot_id)

        # Obligatorische Sofort-Benachrichtigung bei komplett entfernten Positionen — nur beim
        # automatischen Sync, da der manuelle Sync das Modal ohnehin sofort in der laufenden
        # Session zeigt. Unabhängig von notifications_enabled/weitere Schalter (bewusst nicht
        # unterdrückbar), send_apprise() selbst ist ein No-Op ohne konfigurierte Apprise-URLs —
        # der persistierte pending_removed-Eintrag oben bleibt so oder so der garantierte Kanal.
        if auto and removed:
            urls, mention, _ = resolve_notification_settings(depot_id)
            names = ", ".join(r["name"] for r in removed)
            send_apprise(
                f"🔴 Parqet: {len(removed)} Position(en) entfernt — {depot['name']}",
                f"Bei Parqet komplett verkauft, noch im ATH-Tracker: {names}. Bitte in der App bestätigen.",
                urls, mention=mention, depot_id=depot_id)

        return {"ok": True, "updated": updated, "new_stocks": new_stocks, "mismatches": mismatches, "removed": removed}, 200


@app.route("/api/depots/<depot_id>/parqet/sync", methods=["POST"])
def parqet_sync(depot_id):
    result, status = _parqet_sync_core(depot_id, auto=False)
    return jsonify(result), status

# ── Parqet-Diagnose: Bestandsberechnung nachvollziehen (seit v2.8.42) ─────────
# Bewusst standardmäßig AUS: der in v2.8.41 entfernte Debug-Endpoint gab rohe Parqet-Daten
# ohne Authentifizierung preis. Dieser hier antwortet nur dann, wenn PARQET_DEBUG=1 gesetzt
# ist (docker-compose.yml → environment, nach der Diagnose wieder entfernen), ist rein
# lesend und schreibt weder Depots noch Stocks (kein Stale-Object-Risiko beim Token-Refresh).
PARQET_DEBUG = os.environ.get("PARQET_DEBUG", "").strip().lower() in ("1", "true", "yes")
_SYNC_ACTIVITY_TYPES = ("buy", "sell", "transfer_in", "transfer_out", "dividend")

def _replay_holdings(isin, acts):
    """Spielt calculate_holdings() für eine ISIN Schritt für Schritt nach und protokolliert
    je Aktivität Bestand vorher/nachher plus Hinweis, falls sie ignoriert oder gekappt wurde.
    Muss die Logik von calculate_holdings() exakt spiegeln — der Aufrufer vergleicht das
    Endergebnis deshalb mit calculate_holdings() selbst (replay_matches)."""
    steps, shares, cost = [], 0.0, 0.0
    for a in sorted(acts, key=lambda a: a.get("datetime", "")):
        atype  = a.get("type", "")
        raw    = float(a.get("shares") or 0)
        price  = float(a.get("price") or 0)
        curr   = a.get("currency", "EUR")
        dt     = a.get("datetime", "")
        adj    = _split_adj(isin, dt, raw)
        before = shares; note = ""
        if atype in ("buy", "transfer_in"):
            shares += adj
            cost   += raw * price * get_eur_rate(curr)
        elif atype in ("sell", "transfer_out"):
            if shares > 0:
                eff = min(adj, shares)
                if eff < adj:
                    note = f"Verkauf auf Bestand gekappt ({adj:.6f} → {eff:.6f})"
                shares = max(0, shares - eff)
                cost   = max(0, cost * (1 - eff / before))
            else:
                note = "Verkauf IGNORIERT: berechneter Bestand war 0"
        else:
            note = f"Typ '{atype}' fließt nicht in die Bestandsberechnung ein"
        steps.append({"datetime": dt, "type": atype, "currency": curr, "price": price,
                      "raw_shares": raw, "split_adjusted_shares": round(adj, 6),
                      "shares_before": round(before, 6), "shares_after": round(shares, 6),
                      "note": note, "raw": a})
    return steps, shares, cost

def _debug_page_probe(depot, depot_id, base_url):
    """Zeigt die Struktur der ERSTEN Antwortseite, ohne die Aktivitäten selbst auszugeben:
    Top-Level-Felder (Skalare mit Wert, Listen mit Länge, Objekte mit ihren Schlüsseln) — damit
    erkennbar wird, unter welchem Feld Parqet den Cursor der Folgeseite liefert (v2.8.43)."""
    sep = "&" if "?" in base_url else "?"
    data = parqet_api_get(depot, f"{base_url}{sep}limit={_PARQET_PAGE_LIMIT}", depot_id)
    if not isinstance(data, dict):
        return {"response_type": type(data).__name__, "length": len(data) if hasattr(data, "__len__") else None}
    scalars, lists, objects = {}, {}, {}
    for k, v in data.items():
        if isinstance(v, list): lists[k] = len(v)
        elif isinstance(v, dict): objects[k] = sorted(v.keys())
        else: scalars[k] = (v[:80] if isinstance(v, str) else v)
    return {"scalars": scalars, "list_lengths": lists, "object_keys": objects,
            "detected_next_cursor": (str(_extract_next_cursor(data))[:60] if _extract_next_cursor(data) is not None else None)}

@app.route("/api/depots/<depot_id>/parqet/debug-holdings", methods=["GET"])
def parqet_debug_holdings(depot_id):
    """Diagnose für abweichende Stückzahlen nach dem Parqet-Sync: gibt für eine ISIN die
    gespeicherten Werte (aktuell + Backup vor dem letzten Sync), Splits, Parqets eigenen
    Holdings-Eintrag, alle geladenen Aktivitäten samt Rechenweg und einen Abgleich der
    Aktivitätstypen/Paginierung zurück. Aufruf: ?isin=US11135F1012 (nur mit PARQET_DEBUG=1)."""
    if not PARQET_DEBUG:
        return jsonify({"error": "Nicht gefunden"}), 404
    isin = _clean_isin(request.args.get("isin", ""))
    if not isin: return jsonify({"error": "gültige isin erforderlich"}), 400
    depot = get_depot(depot_id)
    if not depot or not depot.get("parqet", {}).get("connected"):
        return jsonify({"error": "Nicht verbunden"}), 400
    pid = depot["parqet"].get("portfolio_id")
    if not pid: return jsonify({"error": "Kein Portfolio ausgewählt"}), 400

    def _stock_view(s):
        return ({k: s.get(k) for k in ("name", "ticker", "isin", "shares", "buy_price_eur", "parqet_synced")}
                if s else None)

    out = {"isin": isin, "version": VERSION}
    cur = next((s for s in load_stocks(depot_id) if s.get("isin") == isin), None)
    out["stored_stock"] = _stock_view(cur)
    bak_path = depot_backup_file(depot_id)
    try:
        bak = next((s for s in _load_json(bak_path, []) if s.get("isin") == isin), None)
        out["backup_stock_before_last_sync"] = _stock_view(bak)
    except Exception as e:
        out["backup_stock_before_last_sync"] = {"error": str(e)}
    out["splits"] = [{"date": d, "ratio": r} for d, r in splits_as_dict().get(isin, [])]

    # Parqets eigener Bestand laut /holdings (Rohdaten des Eintrags zur ISIN)
    try:
        hld = parqet_api_get(depot, f"/portfolios/{pid}/holdings", depot_id)
        items = hld.get("items", []) if isinstance(hld, dict) else []
        out["parqet_holding"] = next((h for h in items if h.get("asset", {}).get("isin") == isin), None)
    except Exception as e:
        out["parqet_holding"] = {"error": str(e)}

    # Struktur der ersten Antwortseite (zeigt den tatsächlichen Cursor-Feldnamen)
    try:
        out["page_probe"] = _debug_page_probe(depot, depot_id, _parqet_activities_base_url(pid))
    except Exception as e:
        out["page_probe"] = {"error": str(e)}

    # Dieselbe Paginierung wie der Sync, aber nicht-strikt: liefert auch bei erkannter
    # Unvollständigkeit Daten (der echte Sync würde in dem Fall abbrechen).
    try:
        all_acts, pinfo = _paginate_parqet_activities(
            depot, depot_id, _parqet_activities_base_url(pid), strict=False)
    except Exception as e:
        out["error"] = f"Parqet API Fehler: {e}"
        return jsonify(out), 502
    out["pagination_sync_fetch"] = {**pinfo, "sync_would_abort": pinfo["truncated"]}
    acts = [a for a in all_acts if a.get("asset", {}).get("isin") == isin]
    steps, replay_shares, replay_cost = _replay_holdings(isin, acts)
    calc = calculate_holdings(acts).get(isin)
    out["activities_sync_fetch_total"] = len(all_acts)
    out["activity_type_counts_sync_fetch"] = {}
    for a in all_acts:
        t = a.get("type", "?"); out["activity_type_counts_sync_fetch"][t] = out["activity_type_counts_sync_fetch"].get(t, 0) + 1
    out["replay"] = {"steps": steps, "final_shares": round(replay_shares, 6),
                     "calculate_holdings_shares": round(calc["shares"], 6) if calc else None,
                     "calculate_holdings_avg_price_eur": calc["avg_price_eur"] if calc else None,
                     "replay_matches": (abs(replay_shares - calc["shares"]) < 1e-9) if calc else (replay_shares <= 0.001)}

    # Typ-/Paginierungs-Gegenprobe ohne activityType-Filter
    try:
        u_acts, u_info = _paginate_parqet_activities(
            depot, depot_id, f"/portfolios/{pid}/activities?assetType=security", strict=False)
        counts = {}
        for a in u_acts:
            t = a.get("type", "?"); counts[t] = counts.get(t, 0) + 1
        out["unfiltered"] = {
            **u_info, "total": len(u_acts), "type_counts": counts,
            "sync_type_count": sum(1 for a in u_acts if a.get("type") in _SYNC_ACTIVITY_TYPES),
            "other_type_activities_for_isin": [a for a in u_acts
                if a.get("asset", {}).get("isin") == isin and a.get("type") not in _SYNC_ACTIVITY_TYPES]}
    except Exception as e:
        out["unfiltered"] = {"error": str(e)}
    return jsonify(out), 200

def _clear_pending_new(depot_id, isins):
    """Entfernt importierte ISINs aus parqet.pending_new. Lädt die Depots unmittelbar vor dem
    Speichern frisch (Stale-Object-Antipattern, siehe Token-Refresh) und wird bewusst erst
    NACH dem depot_lock-Block des Imports aufgerufen."""
    isins = {i for i in isins if i}
    if not isins: return
    def _clear(depots):
        d = _depot_in(depots, depot_id)
        if not d or not d.get("parqet", {}).get("pending_new"): return DEPOTS_UNCHANGED
        d["parqet"]["pending_new"] = [n for n in d["parqet"]["pending_new"] if n.get("isin") not in isins]
    update_depots(_clear)

@app.route("/api/depots/<depot_id>/parqet/apply-removal", methods=["POST"])
def parqet_apply_removal(depot_id):
    """Löscht eine Aktie, die laut Parqet-Sync komplett verkauft wurde, nach expliziter
    Nutzerbestätigung (siehe removed[] in parqet_sync) aus dem Depot."""
    body   = request.get_json() or {}
    isin   = body.get("isin", "")
    with depot_lock(depot_id):
        stocks = load_stocks(depot_id)
        match  = next((s for s in stocks if s.get("isin") == isin), None)
        if not match: return jsonify({"error": "Nicht gefunden"}), 404
        stocks.remove(match); save_stocks(depot_id, stocks)
    # Aus der Pending-Liste des automatischen Syncs entfernen, falls dort vorgemerkt —
    # sonst würde der Badge/das Auto-Open-Modal beim nächsten Besuch erneut auftauchen.
    def _clear_removed(depots):
        d = _depot_in(depots, depot_id)
        if not d or "parqet" not in d: return DEPOTS_UNCHANGED
        d["parqet"]["pending_removed"] = [r for r in d["parqet"].get("pending_removed", []) if r.get("isin") != isin]
    update_depots(_clear_removed)
    add_log("manual_refresh", "Parqet: Position entfernt", f"{match['name']} (verkauft, per Sync bestätigt)",
            True, depot_id=depot_id)
    return jsonify({"ok": True})

@app.route("/api/depots/<depot_id>/parqet/apply-mismatch", methods=["POST"])
def parqet_apply_mismatch(depot_id):
    body = _body()
    isin = _clean_isin(body.get("isin"))
    if not isin: return jsonify({"error": "Ungültige ISIN"}), 400
    try:
        buy_price = float(body.get("buy_price_eur") or 0)
        shares    = float(body.get("shares") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Ungültige Zahl"}), 400
    if not (math.isfinite(buy_price) and math.isfinite(shares)) or buy_price < 0 or shares < 0:
        return jsonify({"error": "Ungültige Zahl"}), 400
    if not existing_depot(depot_id): return jsonify({"error": "Depot nicht gefunden"}), 404
    with depot_lock(depot_id):
        stocks    = load_stocks(depot_id)
        match     = next((s for s in stocks if s.get("isin") == isin), None)
        if not match: return jsonify({"error": "Nicht gefunden"}), 404
        match["buy_price_eur"] = buy_price; match["shares"] = round(shares, 6)
        match["parqet_synced"] = True  # Werte kommen von Parqet (siehe v2.8.15)
        save_stocks(depot_id, stocks)
    # Analog zu apply-removal: aus der Pending-Liste des automatischen Syncs entfernen.
    def _clear_mismatch(depots):
        d = _depot_in(depots, depot_id)
        if not d or "parqet" not in d: return DEPOTS_UNCHANGED
        d["parqet"]["pending_mismatches"] = [m for m in d["parqet"].get("pending_mismatches", []) if m.get("isin") != isin]
    update_depots(_clear_mismatch)
    return jsonify({"ok": True})

@app.route("/api/depots/<depot_id>/parqet/import-bulk", methods=["POST"])
def parqet_import_bulk(depot_id):
    """Importiert mehrere neue Aktien in einem einzigen Schreibvorgang.
    Gibt Ergebnisse als Liste zurück — Index entspricht Input-Index."""
    items  = request.get_json(silent=True)
    if not isinstance(items, list) or not items: return jsonify({"error": "Keine Daten"}), 400
    if len(items) > 500: return jsonify({"error": "Zu viele Einträge (max. 500)"}), 400
    # Unbekannte Depot-ID abweisen: load_stocks()/save_stocks() legen sonst für jede beliebige
    # ID (z. B. "null") stillschweigend eine eigene Bestandsdatei an.
    if not get_depot(depot_id): return jsonify({"error": "Depot nicht gefunden"}), 404
    with depot_lock(depot_id):
        stocks          = load_stocks(depot_id)
        # Backup vor Import anlegen (Import = immer Änderung)
        src = depot_file(depot_id); bak = depot_backup_file(depot_id)
        if os.path.exists(src): shutil.copy2(src, bak)
        existing_isins  = {s.get("isin","").upper() for s in stocks if s.get("isin")}
        existing_ticker = {s["ticker"].upper() for s in stocks}
        results = []
        for item in items:
            if not isinstance(item, dict):
                results.append({"ok": False, "error": "Ungültiger Eintrag"})
                continue
            ticker = _valid_ticker(item.get("ticker")) or ""
            isin   = _clean_isin(item.get("isin"))
            # Duplikat-Check: ISIN oder Ticker bereits vorhanden
            if isin and isin in existing_isins:
                results.append({"ok": False, "skipped": True, "reason": "ISIN bereits im Depot"})
                continue
            if ticker.upper() in existing_ticker:
                # Ticker existiert — ISIN nachträglich ergänzen falls fehlend
                if isin:
                    for s in stocks:
                        if s["ticker"].upper() == ticker.upper() and not s.get("isin"):
                            s["isin"] = isin
                            log.info(f"ISIN nachträglich gesetzt: {ticker} → {isin}")
                            break
                results.append({"ok": False, "skipped": True, "reason": "Ticker bereits im Depot"})
                continue
            if not ticker:
                results.append({"ok": False, "error": "Kein gültiger Ticker"})
                continue
            try:
                try:
                    imp_price = _parse_import_number(item.get("buy_price_eur"), 4)
                    imp_shares = _parse_import_number(item.get("shares"), 6)
                except ValueError as ve:
                    raise ValueError(f"Ungültige Positionsangabe: {ve}")
                data  = fetch_stock_data(ticker, full_history=True)
                stock = _make_stock(data, {
                    "ticker": ticker, "name": _clean_text(item.get("name"), _MAX_NAME),
                    "exchange": _clean_text(item.get("exchange"), _MAX_EXCHANGE),
                    "isin": isin, "buy_price_eur": imp_price,
                    "shares": imp_shares, "last_notified_block": 0,
                    "parqet_synced": True  # Werte kommen von Parqet (siehe v2.8.15)
                })
                stocks.append(stock)
                existing_ticker.add(ticker.upper())
                if isin: existing_isins.add(isin)
                results.append({"ok": True})
            except Exception as e:
                results.append({"ok": False, "error": str(e)})
        save_stocks(depot_id, stocks)
    # Erfolgreich importierte (oder bereits vorhandene) ISINs aus der Vormerkung nehmen
    _clear_pending_new(depot_id, [_clean_isin(it.get("isin")) for it, r in zip(items, results)
                                  if isinstance(it, dict) and (r.get("ok") or r.get("skipped"))])
    return jsonify(results)

@app.route("/api/depots/<depot_id>/parqet/import", methods=["POST"])
def parqet_import_stock(depot_id):
    body      = _body()
    ticker    = _valid_ticker(body.get("ticker"))
    name      = _clean_text(body.get("name"), _MAX_NAME)
    exchange  = _clean_text(body.get("exchange"), _MAX_EXCHANGE)
    isin      = _clean_isin(body.get("isin"))
    try:
        # Fehlende Werte bleiben None (wie beim Sammel-Import), nicht 0 — seit v2.8.63
        buy_price = _parse_import_number(body.get("buy_price_eur"), 4)
        shares    = _parse_import_number(body.get("shares"), 6)
    except ValueError as e:
        return jsonify({"error": f"Ungültige Positionsangabe: {e}"}), 400
    if not ticker or not name: return jsonify({"error": "gültiger ticker und name erforderlich"}), 400
    if not get_depot(depot_id): return jsonify({"error": "Depot nicht gefunden"}), 404
    with depot_lock(depot_id):
        stocks   = load_stocks(depot_id)
        existing = next((s for s in stocks if str(s.get("ticker", "")).upper() == ticker), None)
        if existing:
            # Nur übergebene Werte übernehmen — eine fehlende Angabe überschreibt nichts
            if isin:                  existing["isin"]          = isin
            if buy_price is not None: existing["buy_price_eur"] = buy_price
            if shares is not None:    existing["shares"]        = shares
            existing["parqet_synced"] = True   # Werte kommen von Parqet (wie import-bulk)
            save_stocks(depot_id, stocks)
            imported = ("updated", existing)
        else:
            try: data = fetch_stock_data(ticker, full_history=True)
            except ValueError as e:
                msg = str(e)
                code = 404 if "nicht gefunden" in msg else 502
                return jsonify({"error": msg, "ticker_not_found": code == 404}), code
            except Exception as e: return jsonify({"error": str(e)}), 502
            stock = {**_make_stock(data), "name": name, "ticker": ticker, "exchange": exchange,
                     "isin": isin, "buy_price_eur": buy_price, "shares": shares,
                     "last_notified_block": initial_block(data["current_eur"], data["ath_eur"]),
                     "parqet_synced": True}   # Werte kommen von Parqet (wie import-bulk)
            stocks.append(stock); save_stocks(depot_id, stocks)
            imported = ("added", stock)
    _clear_pending_new(depot_id, [isin])
    return jsonify({"ok": True, "action": imported[0], "stock": imported[1]}), (201 if imported[0] == "added" else 200)

@app.route("/api/depots/<depot_id>/earnings", methods=["GET"])
def get_depot_earnings(depot_id):
    """Liest realisierte G/V + Dividenden für dieses Depot (befüllt ausschließlich durch
    parqet_sync/_sync_earnings). Deckt auch komplett verkaufte, aus dem Bestand entfernte
    Positionen ab, da die Einträge unabhängig von stocks.json fortbestehen. Die Unterscheidung
    Teil-/Komplettverkauf (isin noch in stocks vorhanden?) macht bewusst das Frontend anhand
    des ohnehin geladenen stocksCache, kein zusätzliches Feld nötig."""
    realized  = sorted((e for e in load_realized_gains() if e["depot_id"] == depot_id),
                       key=lambda e: e.get("sell_datetime", ""), reverse=True)
    dividends = sorted((e for e in load_dividends() if e["depot_id"] == depot_id),
                       key=lambda e: e.get("pay_datetime", ""), reverse=True)
    return jsonify({
        "realized_gains": realized,
        "dividends": dividends,
        "total_realized_gains_eur":     round(sum(e.get("realized_gains_eur") or 0 for e in realized), 2),
        "total_realized_gains_net_eur": round(sum(e.get("realized_gains_net_eur") or 0 for e in realized), 2),
        "total_dividends_eur":          round(sum(e.get("amount_eur") or 0 for e in dividends), 2),
        "total_dividends_net_eur":      round(sum(e.get("amount_net_eur") or 0 for e in dividends), 2),
    })

@app.route("/api/depots/<depot_id>/report", methods=["GET"])
def get_depot_report(depot_id):
    """Berichts-Ansicht: ?type=daily|weekly (Default daily). Reine Leseroute — kein Versand,
    kein Verlauf-Eintrag, unabhängig davon, ob der Digest für das Depot aktiviert ist.
    Nur für Depots; Watchlist-IDs liefern 404."""
    kind = request.args.get("type", "daily")
    if kind not in ("daily", "weekly"):
        return jsonify({"error": "type muss daily oder weekly sein"}), 400
    depot = get_depot(depot_id)
    if not depot: return jsonify({"error": "Depot nicht gefunden"}), 404
    stocks = load_stocks(depot_id)
    if kind == "weekly":
        if not stocks:
            return jsonify({"type": "weekly", "depot_name": depot.get("name", "Depot"),
                            "total": 0, "empty": True})
        return jsonify(build_weekly_report(depot, stocks))
    return jsonify(build_daily_report(depot, stocks, get_depot_user(depot_id)))

def _patch_earning_name(depot_id, entry_id, load_fn, save_fn, path):
    """Gemeinsame Logik für die beiden Namens-PATCH-Routen unten. Setzt name manuell und
    entfernt die Auflösungs-Bookkeeping-Felder (name_resolve_attempts, Altfeld name_unresolved)
    — die beschreiben nur den Zustand 'automatische Auflösung (noch) nicht erfolgreich',
    nach manueller Vergabe trifft das nicht mehr zu."""
    name = _clean_text(_body().get("name"), _MAX_NAME)
    if not name: return jsonify({"error": "Name erforderlich"}), 400
    with file_lock(path):
        entries = load_fn()
        entry   = next((e for e in entries if e.get("id") == entry_id and e.get("depot_id") == depot_id), None)
        if not entry: return jsonify({"error": "Nicht gefunden"}), 404
        entry["name"] = name
        entry.pop("name_unresolved", None)
        entry.pop("name_resolve_attempts", None)
        save_fn(entries)
    return jsonify({"ok": True, "name": name})

@app.route("/api/depots/<depot_id>/realized-gains/<entry_id>", methods=["PATCH"])
def patch_realized_gain_name(depot_id, entry_id):
    """Manuelle Namensvergabe für einen realized_gains-Eintrag, dessen automatische Auflösung
    fehlgeschlagen ist (name_unresolved, siehe _heal_unresolved_names)."""
    return _patch_earning_name(depot_id, entry_id, load_realized_gains, save_realized_gains, REALIZED_GAINS_FILE)

@app.route("/api/depots/<depot_id>/dividends/<entry_id>", methods=["PATCH"])
def patch_dividend_name(depot_id, entry_id):
    """Manuelle Namensvergabe für einen dividends-Eintrag, dessen automatische Auflösung
    fehlgeschlagen ist (name_unresolved, siehe _heal_unresolved_names)."""
    return _patch_earning_name(depot_id, entry_id, load_dividends, save_dividends, DIVIDENDS_FILE)


# ── ATH-Prüfung ──────────────────────────────────────────────────
@app.route("/api/depots/<depot_id>/ath-check", methods=["GET"])
def ath_check(depot_id):
    """Vergleicht gespeicherte ATH-Werte mit aktuellen Yahoo-Daten."""
    if not existing_depot(depot_id): return jsonify({"error": "Depot nicht gefunden"}), 404
    try:
        threshold = float(request.args.get("threshold", 5))
    except (TypeError, ValueError):
        return jsonify({"error": "Ungültige Schwelle"}), 400
    if not math.isfinite(threshold) or not 0 <= threshold <= 100:
        return jsonify({"error": "Ungültige Schwelle"}), 400
    threshold /= 100
    stocks    = load_stocks(depot_id)
    results   = []
    for s in stocks:
        try:
            data      = fetch_stock_data(s["ticker"], full_history=True)
            yahoo_ath = data["ath_eur"]
            stored    = s.get("ath_eur", 0)
            if stored <= 0:
                continue
            diff_pct = abs(yahoo_ath - stored) / stored
            if diff_pct > threshold:
                results.append({
                    "ticker":      s["ticker"],
                    "name":        s["name"],
                    "stored_ath":  round(stored, 2),
                    "yahoo_ath":   round(yahoo_ath, 2),
                    "diff_pct":    round(diff_pct * 100, 1),
                    "direction":   "lower" if yahoo_ath < stored else "higher"
                })
        except Exception as e:
            log.warning(f"ATH-Check {s['ticker']}: {e}")
    depots = load_depots()
    depot  = next((d for d in depots if d["id"] == depot_id), {})
    if results:
        add_log("manual_refresh",
                f"ATH-Prüfung: {depot.get('name', depot_id)}",
                f"{len(results)} Abweichung(en) gefunden — " +
                ", ".join(f"{r['name']}: {r['stored_ath']:.2f}→{r['yahoo_ath']:.2f} EUR ({r['direction']})" for r in results),
                True, depot_id=depot_id)
    else:
        add_log("manual_refresh",
                f"ATH-Prüfung: {depot.get('name', depot_id)}",
                "Alle ATH-Werte sind korrekt ✓", True, depot_id=depot_id)
    return jsonify(results)

def _ath_log_text(data):
    """Verlauf-Text einer ATH-Prüfung aus den Client-Daten. Zahlen werden geprüft und Namen
    gekürzt, damit über diese Route kein beliebiger Text (oder ein 500er) im Verlauf landet."""
    items = data.get("items", [])
    if not isinstance(items, list): items = []
    parts = []
    for r in items[:100]:
        try:
            parts.append(f"{_clean_text(r['name'], _MAX_NAME)}: {float(r['stored_ath']):.2f}→{float(r['yahoo_ath']):.2f} EUR")
        except (KeyError, TypeError, ValueError):
            continue
    if parts:
        return f"{len(parts)} Abweichung(en) gefunden — " + ", ".join(parts)
    return "Alle ATH-Werte sind korrekt ✓"

@app.route("/api/depots/<depot_id>/ath-log", methods=["POST"])
def ath_log(depot_id):
    """Schreibt das Ergebnis einer ATH-Prüfung in den Verlauf."""
    data   = _body()
    depots = load_depots()
    depot  = next((d for d in depots if d["id"] == depot_id), {})
    body   = _ath_log_text(data)
    add_log("manual_refresh", f"ATH-Prüfung: {depot.get('name', depot_id)}", body, True, depot_id=depot_id)
    return jsonify({"ok": True})

@app.route("/api/watchlists/<wl_id>/ath-log", methods=["POST"])
def ath_log_watchlist(wl_id):
    """Analog zu ath_log, aber für eine (eigenständige) Watchlist statt eines Depots."""
    data = _body()
    wl   = get_watchlist(wl_id) or {}
    body = _ath_log_text(data)
    add_log("manual_refresh", f"ATH-Prüfung: {wl.get('name', wl_id)}", body, True, watchlist_id=wl_id)
    return jsonify({"ok": True})

@app.route("/api/ath-check-single", methods=["GET"])
def ath_check_single():
    """Gibt den aktuellen Yahoo-ATH für einen einzelnen Ticker zurück."""
    ticker = _valid_ticker(request.args.get("ticker"))
    if not ticker: return jsonify({"error": "ticker fehlt oder ungültig"}), 400
    try:
        data = fetch_stock_data(ticker, full_history=True)
        return jsonify({"ticker": ticker, "yahoo_ath": data["ath_eur"]})
    except Exception as e:
        return jsonify({"ticker": ticker, "error": str(e)}), 502

def _parse_ath_corrections():
    """Liest [{ticker, new_ath}] aus dem Request; ungültige Einträge (fehlender Ticker,
    keine positive endliche Zahl) werden verworfen statt einen 500er auszulösen."""
    raw = request.get_json(silent=True)
    if not isinstance(raw, list): return []
    out = []
    for c in raw[:500]:
        try:
            ath = float(c["new_ath"])
            if isinstance(c["ticker"], str) and math.isfinite(ath) and ath > 0:
                out.append({"ticker": c["ticker"], "new_ath": ath})
        except (KeyError, TypeError, ValueError):
            continue
    return out

@app.route("/api/depots/<depot_id>/ath-correct", methods=["POST"])
def ath_correct(depot_id):
    """Übernimmt korrigierte ATH-Werte in die Depot-Datei."""
    corrections = _parse_ath_corrections()  # [{ticker, new_ath}]
    if not corrections:
        return jsonify({"error": "Keine gültigen Korrekturen übergeben"}), 400
    depots  = load_depots()
    depot   = next((d for d in depots if d["id"] == depot_id), {})
    updated = []
    details = []
    with depot_lock(depot_id):
        stocks  = load_stocks(depot_id)
        for c in corrections:
            for s in stocks:
                if s["ticker"] == c["ticker"]:
                    old_ath = s.get("ath_eur", 0)
                    s["ath_eur"] = round(float(c["new_ath"]), 2)
                    updated.append(s["ticker"])
                    details.append(f"{s['name']}: {old_ath:.2f} → {s['ath_eur']:.2f} EUR")
                    break
        save_stocks(depot_id, stocks)
    if updated:
        add_log("manual_refresh",
                f"ATH-Korrektur: {depot.get('name', depot_id)}",
                f"{len(updated)} Wert(e) korrigiert — " + ", ".join(details),
                True, depot_id=depot_id)
    return jsonify({"updated": updated})

@app.route("/api/watchlists/<wl_id>/ath-correct", methods=["POST"])
def ath_correct_watchlist(wl_id):
    """Analog zu ath_correct, aber für eine (eigenständige) Watchlist statt eines Depots."""
    corrections = _parse_ath_corrections()  # [{ticker, new_ath}]
    if not corrections:
        return jsonify({"error": "Keine gültigen Korrekturen übergeben"}), 400
    wl      = get_watchlist(wl_id) or {}
    updated = []
    details = []
    with watchlist_lock(wl_id):
        stocks = load_wl_stocks(wl_id)
        for c in corrections:
            for s in stocks:
                if s["ticker"] == c["ticker"]:
                    old_ath = s.get("ath_eur", 0)
                    s["ath_eur"] = round(float(c["new_ath"]), 2)
                    updated.append(s["ticker"])
                    details.append(f"{s['name']}: {old_ath:.2f} → {s['ath_eur']:.2f} EUR")
                    break
        save_wl_stocks(wl_id, stocks)
    if updated:
        add_log("manual_refresh",
                f"ATH-Korrektur: {wl.get('name', wl_id)}",
                f"{len(updated)} Wert(e) korrigiert — " + ", ".join(details),
                True, watchlist_id=wl_id)
    return jsonify({"updated": updated})

# ── Splits CRUD ──────────────────────────────────────────────────
@app.route("/api/splits", methods=["GET"])
def get_splits():
    return jsonify(load_splits())

@app.route("/api/splits", methods=["POST"])
def add_split():
    body  = _body()
    isin  = _clean_isin(body.get("isin"))
    name  = _clean_text(body.get("name"), _MAX_NAME)
    date  = _clean_text(body.get("date"), 10)
    ratio = body.get("ratio", 0)
    if not isin or not date or not ratio:
        return jsonify({"error": "gültige isin, date und ratio erforderlich"}), 400
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        return jsonify({"error": "date muss im Format JJJJ-MM-TT angegeben werden"}), 400
    try:
        ratio = float(ratio)
    except (TypeError, ValueError):
        return jsonify({"error": "ratio muss eine Zahl sein"}), 400
    # Reverse Splits (Zusammenlegungen) haben einen Faktor < 1 (z.B. 1:6 → 0.1667) und sind
    # erlaubt — _split_adj multipliziert symmetrisch, die Mathematik stimmt für beide Richtungen.
    # Nur 0/negativ und 1 (kein Split) sind ungültig. Ganzzahlige Faktoren werden als int
    # gespeichert, damit bestehende Einträge und die JSON-Datei sauber lesbar bleiben.
    if ratio <= 0 or ratio == 1:
        return jsonify({"error": "ratio muss > 0 und ≠ 1 sein"}), 400
    if ratio == int(ratio):
        ratio = int(ratio)
    else:
        ratio = round(ratio, 6)
    splits = load_splits()
    # Duplikat prüfen
    if any(s["isin"] == isin and s["date"] == date for s in splits):
        return jsonify({"error": "Split bereits vorhanden"}), 409
    entry = {"isin": isin, "name": name, "date": date, "ratio": ratio}
    splits.append(entry)
    splits.sort(key=lambda s: (s["date"], s["isin"]))
    save_splits(splits)
    return jsonify(entry), 201

@app.route("/api/splits/<isin>/<date>", methods=["DELETE"])
def delete_split(isin, date):
    splits = load_splits()
    new    = [s for s in splits if not (s["isin"] == isin and s["date"] == date)]
    if len(new) == len(splits):
        return jsonify({"error": "Nicht gefunden"}), 404
    save_splits(new)
    return jsonify({"ok": True})

def _resolve_split_source_ticker(ticker):
    """Führt XETRA-/EU-Zweitlistings auf das Original-Listing zurück (z.B. NVD.DE → NVDA).
    Yahoo liefert Split-Events am Heimat-Listing zuverlässiger als an Zweitlistings.
    Rückwärts-Lookup über xetra_map.json: der Map-Key ist der Original-Ticker."""
    xmap = load_xetra_map()
    for orig, entry in xmap.items():
        if isinstance(entry, dict) and entry.get("ticker", "").upper() == ticker.upper():
            return orig
    return ticker

@app.route("/api/splits/suggest", methods=["GET"])
def suggest_splits():
    """Liefert historische Splits eines Tickers von Yahoo als Vorschläge (reiner Read).
    Nutzt den chart-Endpoint mit events=splits über range=max — Monats-Intervall reicht,
    da nur die Split-Events interessieren, nicht die Kurse. Vorhandene splits.json-Einträge
    (gleiche ISIN + Datum) werden mit exists=true markiert, damit das Frontend sie als
    „bereits vorhanden" anzeigen kann statt Duplikate anzubieten."""
    ticker = request.args.get("ticker", "").strip()
    isin   = request.args.get("isin", "").strip()
    if not ticker:
        return jsonify({"error": "ticker erforderlich"}), 400
    src = _resolve_split_source_ticker(ticker)
    enc = urlquote(src)
    urls = [
        f"https://query2.finance.yahoo.com/v8/finance/chart/{enc}?range=max&interval=1mo&events=splits&includePrePost=false",
        f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?range=max&interval=1mo&events=splits&includePrePost=false",
    ]
    result, last_err = None, "Unbekannter Fehler"
    for url in urls:
        try:
            r = requests.get(url, headers=YH, timeout=15); r.raise_for_status()
            j = r.json()
            if j.get("chart", {}).get("result"):
                result = j["chart"]["result"][0]; break
        except Exception as e:
            last_err = str(e)
    if result is None:
        return jsonify({"error": f"Yahoo Finance nicht erreichbar: {last_err}"}), 502

    existing = {(s["isin"], s["date"]) for s in load_splits()}
    suggestions = []
    for ev in (result.get("events", {}).get("splits") or {}).values():
        num, den = ev.get("numerator"), ev.get("denominator")
        ts       = ev.get("date")
        if not num or not den or not ts:
            continue
        ratio = num / den
        if ratio <= 0 or ratio == 1:
            continue
        if ratio == int(ratio):
            ratio = int(ratio)
        else:
            ratio = round(ratio, 6)
        date = datetime.fromtimestamp(ts, tz=pytz.UTC).strftime("%Y-%m-%d")
        suggestions.append({
            "date":    date,
            "ratio":   ratio,
            "label":   f"{num:g}:{den:g}",
            "reverse": ratio < 1,
            "exists":  bool(isin) and (isin, date) in existing,
        })
    suggestions.sort(key=lambda s: s["date"], reverse=True)
    return jsonify({"ticker": ticker, "source_ticker": src, "suggestions": suggestions})

@app.route("/api/splits/stocks-with-isin", methods=["GET"])
def splits_stocks_with_isin():
    """Gibt alle Aktien aus allen Depots und Watchlists zurück die eine ISIN haben."""
    result = {}  # isin → {name, ticker, isin}
    for depot in load_depots():
        for s in load_stocks(depot["id"]):
            if s.get("isin"):
                result[s["isin"]] = {"name": s["name"], "ticker": s["ticker"], "isin": s["isin"]}
    for wl in load_watchlists():
        for s in load_wl_stocks(wl["id"]):
            if s.get("isin"):
                result[s["isin"]] = {"name": s["name"], "ticker": s["ticker"], "isin": s["isin"]}
    return jsonify(sorted(result.values(), key=lambda x: x["name"]))

# ── Depot CRUD ────────────────────────────────────────────────────
@app.route("/api/depots", methods=["GET"])
def get_depots():
    # access_token/refresh_token werden vom Frontend nirgends gelesen (nur intern für die
    # Parqet-API-Calls gebraucht) — hier bewusst rausfiltern, statt sie unnötig im Browser
    # landen zu lassen. Restliche parqet-Felder (connected, last_sync, portfolio_name,
    # needs_reconnect, ...) bleiben erhalten, die braucht das Frontend für Anzeige/Buttons.
    depots = load_depots()
    out = []
    for d in depots:
        d = dict(d)
        if "parqet" in d:
            pq = dict(d["parqet"]); pq.pop("access_token", None); pq.pop("refresh_token", None)
            d["parqet"] = pq
        out.append(d)
    return jsonify(out)

@app.route("/api/depots", methods=["POST"])
def create_depot():
    body = _body(); name = _clean_text(body.get("name"), 60)
    if not name: return jsonify({"error": "Name erforderlich"}), 400
    def _create(depots):
        if any(d["name"].lower() == name.lower() for d in depots):
            return DEPOTS_UNCHANGED
        did = gen_id(name)
        while _depot_in(depots, did): did = f"{did}x"   # gen_id hat Sekunden-Auflösung
        depot = {"id": did, "name": name}
        depots.append(depot)
        return depot
    depot = update_depots(_create)
    if not depot:
        return jsonify({"error": "Name existiert bereits"}), 409
    did = depot["id"]
    if not os.path.exists(depot_file(did)): save_stocks(did, [])
    # Depot dem aktuellen User zuordnen
    user_id = body.get("user_id")
    if user_id:
        users = load_users()
        user  = next((u for u in users if u["id"] == user_id), None)
        if user:
            user.setdefault("depots", []).append(did)
            save_users(users)
    return jsonify(depot), 201

def clear_pending_flags(depot_id):
    """Entfernt alle pending_notify_*-Flags für den Bestand eines Depots. Wird beim
    Umschalten von notifications_enabled aufgerufen, damit ein Flag aus einer früheren
    Phase (z.B. vor dem Deaktivieren) nicht später fälschlich als 'jetzt gerade
    bestätigt' interpretiert wird. Watchlists sind seit der Entkopplung nicht mehr Teil
    dieses Depot-Aufrufs — siehe clear_pending_flags_watchlist()."""
    PENDING_PREFIX = "pending_notify_"
    with depot_lock(depot_id):
        stocks = load_stocks(depot_id)
        changed = False
        for s in stocks:
            for key in [k for k in s if k.startswith(PENDING_PREFIX)]:
                del s[key]; changed = True
        if changed:
            save_stocks(depot_id, stocks)

def clear_pending_flags_watchlist(wl_id):
    """Analog zu clear_pending_flags, aber für eine einzelne, eigenständige Watchlist."""
    PENDING_PREFIX = "pending_notify_"
    with watchlist_lock(wl_id):
        wls = load_wl_stocks(wl_id)
        changed = False
        for s in wls:
            for key in [k for k in s if k.startswith(PENDING_PREFIX)]:
                del s[key]; changed = True
        if changed:
            save_wl_stocks(wl_id, wls)

@app.route("/api/depots/<depot_id>", methods=["PUT"])
def update_depot(depot_id):
    body = _body()
    # Parqet-Client-ID: nur Zeichen, die in einer OAuth-Client-ID vorkommen (Muster wie UUIDs/Slugs).
    # Vor jeder Änderung prüfen, damit bei einem Fehler nichts halb angewendet wird.
    new_client_id = None
    if "parqet_client_id" in body:
        new_client_id = _clean_text(body["parqet_client_id"], 100)
        if new_client_id and not _CLIENT_ID_RE.match(new_client_id):
            return jsonify({"error": "Ungültige Parqet Client ID (erlaubt: Buchstaben, Ziffern, . _ -)"}), 400

    class _Invalid(Exception): pass

    def _apply(depots):
        d = _depot_in(depots, depot_id)
        if not d: return DEPOTS_UNCHANGED
        new_name = _clean_text(body.get("name"), 60) if "name" in body else ""
        if new_name: d["name"] = new_name
        if new_client_id is not None: d["parqet_client_id"] = new_client_id
        if "buy_budget" in body:
            raw = body["buy_budget"]
            try:
                budget = float(raw) if raw else None
            except (TypeError, ValueError):
                raise _Invalid("Ungültiges Kaufbudget")
            if budget is not None and (not math.isfinite(budget) or budget < 0):
                raise _Invalid("Ungültiges Kaufbudget")
            d["buy_budget"] = budget
        if "nachkauf_threshold" in body:
            raw = body["nachkauf_threshold"]
            d["nachkauf_threshold"] = (max(_NACHKAUF_THRESHOLD_MIN, min(_NACHKAUF_THRESHOLD_MAX, int(raw)))
                                       if raw is not None else _NACHKAUF_THRESHOLD_DEFAULT)
        if "weekly_digest" in body:
            d["weekly_digest"] = bool(body["weekly_digest"])
        if "daily_ath_digest" in body:
            d["daily_ath_digest"] = bool(body["daily_ath_digest"])
        # Automatischer Parqet-Sync — liegt unter d["parqet"], da rein Parqet-spezifisch;
        # setdefault statt vorausgesetztem "parqet"-Key, da die Einstellungen theoretisch
        # schon vor dem ersten Connect gespeichert werden könnten (bleiben dann bis zum
        # Connect wirkungslos, da auto_parqet_sync_check() zusätzlich "connected" prüft).
        if any(k in body for k in ("auto_sync_enabled", "auto_sync_interval_hours",
                                    "auto_sync_start_hour", "auto_sync_end_hour")):
            pq = d.setdefault("parqet", {})
            if "auto_sync_enabled" in body:
                pq["auto_sync_enabled"] = bool(body["auto_sync_enabled"])
            if "auto_sync_interval_hours" in body:
                pq["auto_sync_interval_hours"] = max(1, min(23, int(body["auto_sync_interval_hours"] or 4)))
            if "auto_sync_start_hour" in body:
                pq["auto_sync_start_hour"] = max(0, min(23, int(body["auto_sync_start_hour"])))
            if "auto_sync_end_hour" in body:
                pq["auto_sync_end_hour"] = max(0, min(23, int(body["auto_sync_end_hour"])))
        notif_toggled = False
        if "notifications_enabled" in body:
            old_enabled = d.get("notifications_enabled", True)
            new_enabled = bool(body["notifications_enabled"])
            if old_enabled != new_enabled:
                notif_toggled = True
            d["notifications_enabled"] = new_enabled
        out = json.loads(json.dumps(d))
        if isinstance(out.get("parqet"), dict):   # Tokens nie in API-Antworten (wie GET /api/depots)
            out["parqet"].pop("access_token", None); out["parqet"].pop("refresh_token", None)
        return (out, notif_toggled)

    try:
        res = update_depots(_apply)
    except _Invalid as e:
        return jsonify({"error": str(e)}), 400
    except (TypeError, ValueError):
        return jsonify({"error": "Ungültiger Wert"}), 400
    if not res: return jsonify({"error": "Nicht gefunden"}), 404
    d, notif_toggled = res
    if notif_toggled:
        # Tatsächlicher Wechsel (an↔aus) — alte Pending-Flags verwerfen,
        # damit keine veraltete "Bestätigung" beim nächsten Refresh entsteht
        clear_pending_flags(depot_id)
        log.info(f"notifications_enabled für Depot {depot_id} geändert auf {d['notifications_enabled']} — Pending-Flags zurückgesetzt")
    return jsonify(d)

@app.route("/api/depots/<depot_id>", methods=["DELETE"])
def delete_depot(depot_id):
    outcome = {}
    def _delete(depots):
        if len(depots) <= 1:
            outcome["error"] = ("Letztes Depot kann nicht gelöscht werden", 400); return DEPOTS_UNCHANGED
        if not _depot_in(depots, depot_id):
            outcome["error"] = ("Nicht gefunden", 404); return DEPOTS_UNCHANGED
        depots[:] = [d for d in depots if d["id"] != depot_id]
    update_depots(_delete)
    if "error" in outcome:
        msg, code = outcome["error"]
        return jsonify({"error": msg}), code
    if os.path.exists(depot_file(depot_id)): os.remove(depot_file(depot_id))
    # Aus users.json entfernen
    users = load_users()
    changed = False
    for u in users:
        if depot_id in u.get("depots", []):
            u["depots"].remove(depot_id); changed = True
    if changed: save_users(users)
    return jsonify({"ok": True})

# ── Watchlist CRUD (eigenständig, seit Entkopplung vom Depot analog zu Depots
#    direkt Usern zugeordnet statt einem einzelnen Depot untergeordnet) ────────
@app.route("/api/watchlists", methods=["GET"])
def get_watchlists(): return jsonify(load_watchlists())

@app.route("/api/watchlists", methods=["POST"])
def create_watchlist():
    body = _body(); name = _clean_text(body.get("name"), 60)
    if not name: return jsonify({"error": "Name erforderlich"}), 400
    watchlists = load_watchlists()
    if any(w["name"].lower() == name.lower() for w in watchlists):
        return jsonify({"error": "Name existiert bereits"}), 409
    wl_id = gen_id(name); save_wl_stocks(wl_id, [])
    wl = {"id": wl_id, "name": name}
    watchlists.append(wl); save_watchlists(watchlists)
    # Watchlist dem aktuellen User zuordnen — analog zu create_depot
    user_id = body.get("user_id")
    if user_id:
        users = load_users()
        user  = next((u for u in users if u["id"] == user_id), None)
        if user:
            user.setdefault("watchlists", []).append(wl_id)
            save_users(users)
    return jsonify(wl), 201

@app.route("/api/watchlists/<wl_id>", methods=["PUT"])
def update_watchlist(wl_id):
    body = _body(); watchlists = load_watchlists()
    for wl in watchlists:
        if wl["id"] == wl_id:
            new_name = _clean_text(body.get("name"), 60) if "name" in body else ""
            if new_name: wl["name"] = new_name
            notif_toggled = False
            if "notifications_enabled" in body:
                old_enabled = wl.get("notifications_enabled", True)
                new_enabled = bool(body["notifications_enabled"])
                if old_enabled != new_enabled:
                    notif_toggled = True
                wl["notifications_enabled"] = new_enabled
            save_watchlists(watchlists)
            if notif_toggled:
                clear_pending_flags_watchlist(wl_id)
                log.info(f"notifications_enabled für Watchlist {wl_id} geändert auf {wl['notifications_enabled']} — Pending-Flags zurückgesetzt")
            return jsonify(wl)
    return jsonify({"error": "Nicht gefunden"}), 404

@app.route("/api/watchlists/<wl_id>", methods=["DELETE"])
def delete_watchlist(wl_id):
    watchlists = load_watchlists()
    wl = next((w for w in watchlists if w["id"] == wl_id), None)
    if not wl: return jsonify({"error": "Nicht gefunden"}), 404
    with watchlist_lock(wl_id):
        f = watchlist_file(wl_id)
        if os.path.exists(f): os.remove(f)
    save_watchlists([w for w in watchlists if w["id"] != wl_id])
    # Aus users.json entfernen
    users = load_users()
    changed = False
    for u in users:
        if wl_id in u.get("watchlists", []):
            u["watchlists"].remove(wl_id); changed = True
    if changed: save_users(users)
    return jsonify({"ok": True})

def _parse_position_value(val, decimals):
    """Validiert eine manuelle Positionsangabe (Anzahl bzw. Einstandskurs) aus einem
    Request-Body. None oder leerer String → None (Feld nicht gesetzt bzw. löschen),
    sonst positive Zahl, gerundet auf `decimals` Nachkommastellen (gleiche Rundung
    wie die Änderungserkennung im Parqet-Sync: 4 beim Preis, 6 bei der Stückzahl).
    Deutsches Komma wird akzeptiert. Wirft ValueError bei ungültigem Wert."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    try:
        num = float(str(val).strip().replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError("keine gültige Zahl")
    if not math.isfinite(num) or num <= 0:
        raise ValueError("muss größer 0 sein")
    return round(num, decimals)

def _parse_import_number(val, decimals):
    """Wie _parse_position_value, aber 0 ist erlaubt (Parqet liefert z.B. bei geschenkten oder
    übertragenen Positionen einen Einstandskurs von 0). None/leer → None; negativ/unendlich → ValueError."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    try:
        num = float(str(val).strip().replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError("keine gültige Zahl")
    if not math.isfinite(num) or num < 0:
        raise ValueError("darf nicht negativ sein")
    return round(num, decimals)

# ── Stocks (Bestand) ──────────────────────────────────────────────
@app.route("/api/stocks", methods=["GET"])
def api_get_stocks():
    did = request.args.get("depot", ""); depots = load_depots()
    if not did and depots: did = depots[0]["id"]
    return jsonify(load_stocks(did))

@app.route("/api/stocks", methods=["POST"])
def api_add_stock():
    body     = _body()
    did      = _clean_text(body.get("depot"), 80); ticker = _valid_ticker(body.get("ticker"))
    name     = _clean_text(body.get("name"), _MAX_NAME); exchange = _clean_text(body.get("exchange"), _MAX_EXCHANGE)
    isin     = _clean_isin(body.get("isin"))
    if not did or not ticker or not name:
        return jsonify({"error": "depot, gültiger ticker und name erforderlich"}), 400
    # Optionale manuelle Positionsangaben (v2.8.14) — Validierung vor dem Lock
    # und vor dem Yahoo-Call, damit ein Tippfehler nicht erst nach dem Laden auffällt.
    try:
        shares    = _parse_position_value(body.get("shares"), 6)
        buy_price = _parse_position_value(body.get("buy_price_eur"), 4)
    except ValueError as e:
        return jsonify({"error": f"Ungültige Positionsangabe: {e}"}), 400
    if not existing_depot(did): return jsonify({"error": "Depot nicht gefunden"}), 404
    with depot_lock(did):
        stocks = load_stocks(did)
        if any(s["ticker"] == ticker for s in stocks):
            return jsonify({"error": f"{name} bereits im Depot"}), 409
        try: data = fetch_stock_data(ticker, full_history=True)
        except ValueError as e:
            msg = str(e)
            code = 404 if "nicht gefunden" in msg else 502
            return jsonify({"error": msg, "ticker_not_found": code == 404}), code
        except Exception as e: return jsonify({"error": str(e)}), 502
        stock = {**_make_stock(data), "name": name, "ticker": ticker, "exchange": exchange,
                 "isin": isin, "last_notified_block": initial_block(data["current_eur"], data["ath_eur"])}
        if shares    is not None: stock["shares"]        = shares
        if buy_price is not None: stock["buy_price_eur"] = buy_price
        stocks.append(stock); save_stocks(did, stocks); return jsonify(stock), 201

@app.route("/api/stocks/<ticker>", methods=["DELETE"])
def api_delete_stock(ticker):
    did = request.args.get("depot", "")
    if not existing_depot(did): return jsonify({"error": "Depot nicht gefunden"}), 404
    with depot_lock(did):
        save_stocks(did, [s for s in load_stocks(did) if s["ticker"] != ticker.upper()])
    return jsonify({"ok": True})

@app.route("/api/stocks/<ticker>/refresh", methods=["POST"])
def api_refresh_stock(ticker):
    """Manueller Refresh einer einzelnen Bestands-Aktie (↻). Seit v2.8.62 mit derselben
    Benachrichtigungslogik wie der automatische Refresh (_refresh_depot): nichts senden, wenn die
    Benachrichtigungen des Depots aus sind (der Block bleibt dann wie im Auto-Refresh stehen), und
    sonst mit Kaufbudget, 🛒/⚖️, Cross-Zeile und Depot-Zuordnung im Verlauf. Vorher gingen Discount-
    Alarme auch bei ausgeschalteten Benachrichtigungen raus und landeten ohne Benutzer im Verlauf."""
    did   = request.args.get("depot", "")
    depot = existing_depot(did)
    if not depot: return jsonify({"error": "Depot nicht gefunden"}), 404
    label = f"Bestand: {depot['name']}"
    with depot_lock(did):
        stocks = load_stocks(did)
        idx    = next((i for i, s in enumerate(stocks) if s["ticker"] == ticker.upper()), None)
        if idx is None: return jsonify({"error": "Nicht gefunden"}), 404
        try:
            data    = fetch_stock_data(ticker); s = stocks[idx]
            old_ath = float(s.get("ath_eur") or 0)
            stocks[idx] = _make_stock(data, s)
            if depot.get("notifications_enabled", True):
                urls, mention, confirm = resolve_notification_settings(did)
                stocks[idx:idx + 1] = _send_notifications(
                    [stocks[idx]], label, urls, depot.get("buy_budget") or None,
                    calc_nachkauf_set(stocks, depot_nachkauf_threshold(depot)), calc_sector_gap_set(stocks),
                    mention, confirm, depot_id=did, cross_prefs=get_cross_prefs(get_depot_user(did)))
                new_ath = float(stocks[idx].get("ath_eur") or 0)
                if stocks[idx].get("ath_alert_enabled") and old_ath > 0 and new_ath > old_ath + 0.001:
                    send_ath_alerts([{**stocks[idx], "_prev_ath": old_ath}], label, urls, mention, depot_id=did)
            save_stocks(did, stocks)
            add_log("manual_refresh", f"Refresh: {s['name']}", f"Kurs: {data['current_eur']} EUR", True, depot_id=did)
            return jsonify(stocks[idx])
        except Exception as e: return jsonify({"error": str(e)}), 502

@app.route("/api/stocks/refresh-all", methods=["POST"])
def api_refresh_all():
    did = request.args.get("depot", "")
    if did:
        depots = load_depots(); depot = next((d for d in depots if d["id"] == did), None)
        if depot:
            # Fortschritt sofort initialisieren — noch vor dem Depot-Lock in
            # _refresh_depot, damit ein parallel startendes Polling keinen
            # veralteten Stand eines früheren Refreshs sieht.
            _refresh_progress[did] = {"done": 0, "total": 0, "current": "", "active": True}
            try:
                ok, err = _refresh_depot(depot, progress_key=did)
                add_log("manual_refresh", f"Refresh: {depot['name']}",
                        f"OK: {len(ok)} Fehler: {len(err)}", len(err) == 0, depot_id=did)
            finally:
                _refresh_progress[did]["active"] = False
        return jsonify(load_stocks(did))
    refresh_all_depots("manual"); return jsonify({"ok": True})

@app.route("/api/stocks/refresh-progress")
def api_refresh_progress():
    """Fortschritt des laufenden manuellen Refreshs (reiner Read, kein Lock).
    Fail-closed: ohne bekannten Lauf kommt ein inaktiver Null-Zustand zurück."""
    did = request.args.get("depot", "")
    return jsonify(_refresh_progress.get(did)
                   or {"done": 0, "total": 0, "current": "", "active": False})

@app.route("/api/stocks/<ticker>/change-ticker", methods=["POST"])
def change_ticker(ticker):
    did       = request.args.get("depot", ""); body = _body()
    new_tick  = _valid_ticker(body.get("ticker"))
    new_name  = _clean_text(body.get("name"), _MAX_NAME); new_exch = _clean_text(body.get("exchange"), _MAX_EXCHANGE)
    if not new_tick: return jsonify({"error": "Gültiger neuer Ticker erforderlich"}), 400
    with depot_lock(did):
        stocks = load_stocks(did)
        idx    = next((i for i, s in enumerate(stocks) if s["ticker"] == ticker.upper()), None)
        if idx is None: return jsonify({"error": "Nicht gefunden"}), 404
        old = stocks[idx]
        try: data = fetch_stock_data(new_tick, full_history=True)
        except Exception as e: return jsonify({"error": str(e)}), 502
        stocks[idx] = {**_make_stock(data, old), "name": new_name or old["name"], "ticker": new_tick,
                       "exchange": new_exch or old.get("exchange", ""), "last_notified_block": old.get("last_notified_block", 0)}
        save_stocks(did, stocks)
    depots = load_depots()
    depot  = next((d for d in depots if d["id"] == did), {})
    add_log("manual_refresh", f"Ticker geändert: {old['name']} ({depot.get('name', did)})", f"{ticker} → {new_tick}", True, depot_id=did)
    return jsonify(stocks[idx])

@app.route("/api/depots/<depot_id>/stocks/<ticker>", methods=["PATCH"])
def patch_stock(depot_id, ticker):
    """Aktualisiert einzelne Felder eines Stocks direkt in der Depot-Datei."""
    body   = _body()
    with depot_lock(depot_id):
        stocks = load_stocks(depot_id)
        stock  = next((s for s in stocks if s["ticker"] == ticker.upper()), None)
        if not stock: return jsonify({"error": "Aktie nicht gefunden"}), 404
        # Erlaubte Felder die per PATCH gesetzt werden dürfen
        ALLOWED = {"bought_levels", "notes", "sector", "ath_alert_enabled"}
        # Manuelle Positionsangaben (v2.8.14): validiert, explizites null/"" löscht den Wert.
        # Achtung: in Parqet-verbundenen Depots überschreibt der nächste Sync diese Felder
        # wieder mit den Parqet-Daten (bewusste Entscheidung, das Frontend warnt davor).
        POSITION_FIELDS = {"shares": 6, "buy_price_eur": 4}
        for key, val in body.items():
            if key in ALLOWED:
                try: stock[key] = _clean_patch_field(key, val)
                except ValueError as e:
                    return jsonify({"error": f"Ungültiger Wert für {key}: {e}"}), 400
            elif key in POSITION_FIELDS:
                try:
                    stock[key] = _parse_position_value(val, POSITION_FIELDS[key])
                    # Manuell geändert → Werte stammen nicht (mehr) von Parqet;
                    # der nächste Sync setzt das Flag ggf. wieder (und überschreibt die Werte)
                    stock["parqet_synced"] = False
                except ValueError as e:
                    return jsonify({"error": f"Ungültiger Wert für {key}: {e}"}), 400
        save_stocks(depot_id, stocks)
        return jsonify(stock)

@app.route("/api/stocks/<ticker>/move-to-watchlist", methods=["POST"])
def move_to_watchlist(ticker):
    """Verschiebt eine Aktie vom Bestand in eine (seit der Entkopplung eigenständige)
    Watchlist. Locking-Reihenfolge bewusst immer Depot→Watchlist, um mit
    wl_move_to_depot (die beide Locks ebenfalls in dieser Reihenfolge nimmt) keinen
    Deadlock zu riskieren. Seit v2.8.62 werden Depot und Watchlist vorab geprüft — vorher landete
    die Aktie bei einer unbekannten wl_id mit 200 OK in einer verwaisten Datei."""
    body  = _body(); did = body.get("depot_id", ""); wl_id = body.get("wl_id", "")
    if not existing_depot(did):      return jsonify({"error": "Depot nicht gefunden"}), 404
    if not existing_watchlist(wl_id): return jsonify({"error": "Watchlist nicht gefunden"}), 404
    with depot_lock(did), watchlist_lock(wl_id):
        stocks = load_stocks(did); stock = next((s for s in stocks if s["ticker"] == ticker.upper()), None)
        if not stock: return jsonify({"error": "Nicht gefunden"}), 404
        wl_stocks = load_wl_stocks(wl_id)
        if any(s["ticker"] == ticker.upper() for s in wl_stocks):
            return jsonify({"error": "Bereits in dieser Liste"}), 409
        s = dict(stock); s["last_notified_block"] = initial_block(s["current_eur"], s["ath_eur"])
        wl_stocks.append(s); save_wl_stocks(wl_id, wl_stocks)
        save_stocks(did, [s for s in stocks if s["ticker"] != ticker.upper()])
        return jsonify({"ok": True})

# ── Watchlist Stocks ──────────────────────────────────────────────
@app.route("/api/watchlists/<wl_id>/stocks", methods=["GET"])
def wl_get_stocks(wl_id): return jsonify(load_wl_stocks(wl_id))

@app.route("/api/watchlists/<wl_id>/stocks", methods=["POST"])
def wl_add_stock(wl_id):
    body     = _body()
    ticker   = _valid_ticker(body.get("ticker")); name = _clean_text(body.get("name"), _MAX_NAME)
    exchange = _clean_text(body.get("exchange"), _MAX_EXCHANGE); isin = _clean_isin(body.get("isin"))
    if not ticker or not name: return jsonify({"error": "gültiger ticker und name erforderlich"}), 400
    if not existing_watchlist(wl_id): return jsonify({"error": "Watchlist nicht gefunden"}), 404
    with watchlist_lock(wl_id):
        stocks = load_wl_stocks(wl_id)
        if any(s["ticker"] == ticker for s in stocks): return jsonify({"error": "Bereits in dieser Liste"}), 409
        try: data = fetch_stock_data(ticker, full_history=True)
        except ValueError as e:
            msg = str(e)
            code = 404 if "nicht gefunden" in msg else 502
            return jsonify({"error": msg, "ticker_not_found": code == 404}), code
        except Exception as e: return jsonify({"error": str(e)}), 502
        stock = {**_make_stock(data), "name": name, "ticker": ticker, "exchange": exchange,
                 "isin": isin, "last_notified_block": initial_block(data["current_eur"], data["ath_eur"])}
        stocks.append(stock); save_wl_stocks(wl_id, stocks); return jsonify(stock), 201

@app.route("/api/watchlists/<wl_id>/stocks/<ticker>", methods=["PATCH"])
def wl_patch_stock(wl_id, ticker):
    body   = _body()
    with watchlist_lock(wl_id):
        stocks = load_wl_stocks(wl_id)
        stock  = next((s for s in stocks if s["ticker"] == ticker.upper()), None)
        if not stock: return jsonify({"error": "Aktie nicht gefunden"}), 404
        ALLOWED = {"sector", "notes", "ath_alert_enabled"}
        for key, val in body.items():
            if key in ALLOWED:
                try: stock[key] = _clean_patch_field(key, val)
                except ValueError as e:
                    return jsonify({"error": f"Ungültiger Wert für {key}: {e}"}), 400
            elif key == "target_price":
                # Zielkurs in EUR (v2.8.59): positive Zahl, deutsches Komma erlaubt; null/"" löscht ihn.
                # Jede Änderung setzt den Meldezustand zurück, damit das neue Ziel frisch geprüft wird.
                try:
                    new_tp = _parse_position_value(val, 4)
                    if new_tp is not None and new_tp > _TARGET_PRICE_MAX:
                        raise ValueError("Wert zu groß")
                except ValueError as e:
                    return jsonify({"error": f"Ungültiger Wert für {key}: {e}"}), 400
                if new_tp != stock.get("target_price"):
                    _clear_target_state(stock)
                if new_tp is None: stock.pop("target_price", None)
                else:              stock["target_price"] = new_tp
        save_wl_stocks(wl_id, stocks)
        return jsonify(stock)

@app.route("/api/watchlists/<wl_id>/stocks/<ticker>", methods=["DELETE"])
def wl_delete_stock(wl_id, ticker):
    if not existing_watchlist(wl_id): return jsonify({"error": "Watchlist nicht gefunden"}), 404
    with watchlist_lock(wl_id):
        save_wl_stocks(wl_id, [s for s in load_wl_stocks(wl_id) if s["ticker"] != ticker.upper()])
    return jsonify({"ok": True})

@app.route("/api/watchlists/<wl_id>/stocks/<ticker>/refresh", methods=["POST"])
def wl_refresh_stock(wl_id, ticker):
    """Manueller Refresh einer Watchlist-Aktie (↻ und „Kurse aktualisieren“, das in Watchlists pro
    Aktie hierher ruft). Seit v2.8.62 wie _refresh_watchlist: bei ausgeschalteten Benachrichtigungen
    werden keine Discount-/Cross-/ATH-Alarme gesendet (vorher gingen Discount-Alarme trotzdem raus);
    der Zielkurs-Zustand wird wie dort auch dann geführt, gesendet wird aber nichts."""
    wl = existing_watchlist(wl_id)
    if not wl: return jsonify({"error": "Watchlist nicht gefunden"}), 404
    label  = f"Beobachtung: {wl['name']}"
    notify = wl.get("notifications_enabled", True)
    with watchlist_lock(wl_id):
        stocks  = load_wl_stocks(wl_id)
        idx     = next((i for i, s in enumerate(stocks) if s["ticker"] == ticker.upper()), None)
        if idx is None: return jsonify({"error": "Nicht gefunden"}), 404
        try:
            data    = fetch_stock_data(ticker); s = stocks[idx]
            old_ath = float(s.get("ath_eur") or 0)
            stocks[idx] = _make_stock(data, s)
            urls, mention, confirm = resolve_watchlist_notification_settings(wl_id)
            if notify:
                stocks[idx:idx + 1] = _send_notifications(
                    [stocks[idx]], label, urls, None, calc_nachkauf_set(stocks), None, mention, confirm,
                    watchlist_id=wl_id, cross_prefs=get_cross_prefs(get_watchlist_user(wl_id)))
                new_ath = float(stocks[idx].get("ath_eur") or 0)
                if stocks[idx].get("ath_alert_enabled") and old_ath > 0 and new_ath > old_ath + 0.001:
                    send_ath_alerts([{**stocks[idx], "_prev_ath": old_ath}], label, urls, mention, watchlist_id=wl_id)
            try:
                check_target_notify(stocks[idx], label, urls, mention, notify=notify, watchlist_id=wl_id)
            except Exception as e:
                log.error(f"Zielkurs {stocks[idx].get('name','?')}: {e}")
            save_wl_stocks(wl_id, stocks); return jsonify(stocks[idx])
        except Exception as e: return jsonify({"error": str(e)}), 502

@app.route("/api/watchlists/<wl_id>/stocks/<ticker>/move", methods=["POST"])
def wl_move_to_depot(wl_id, ticker):
    """Verschiebt eine Watchlist-Aktie in den Bestand eines Depots. Da Watchlists seit
    der Entkopplung keinem Depot mehr automatisch zugeordnet sind, ist das Ziel-Depot
    jetzt ein Pflichtfeld im Request-Body (Frontend zeigt dafür eine Depot-Auswahl)."""
    body = _body(); depot_id = body.get("depot_id", "")
    if not depot_id: return jsonify({"error": "depot_id erforderlich"}), 400
    # Seit v2.8.62: unbekanntes Ziel-Depot (z. B. "null") bzw. unbekannte Watchlist → 404, statt die
    # Aktie in eine verwaiste depot_<id>.json zu verschieben
    if not existing_depot(depot_id):  return jsonify({"error": "Depot nicht gefunden"}), 404
    if not existing_watchlist(wl_id): return jsonify({"error": "Watchlist nicht gefunden"}), 404
    with depot_lock(depot_id), watchlist_lock(wl_id):
        wl_stocks    = load_wl_stocks(wl_id)
        stock        = next((s for s in wl_stocks if s["ticker"] == ticker.upper()), None)
        if not stock: return jsonify({"error": "Nicht gefunden"}), 404
        depot_stocks = load_stocks(depot_id)
        if any(s["ticker"] == ticker.upper() for s in depot_stocks):
            return jsonify({"error": "Bereits im Depot"}), 409
        s = dict(stock); s["last_notified_block"] = initial_block(s["current_eur"], s["ath_eur"])
        # Zielkurs gibt es nur in Watchlists — im Bestand würde er nirgends geprüft oder angezeigt
        s.pop("target_price", None); _clear_target_state(s)
        depot_stocks.append(s); save_stocks(depot_id, depot_stocks)
        save_wl_stocks(wl_id, [s for s in wl_stocks if s["ticker"] != ticker.upper()])
        return jsonify({"ok": True, "stock": s})

def _xetra_lookup(name, ticker):
    """Sucht XETRA/.DE-Ticker via OpenFIGI für Aktien die nicht in xetra_map.json sind.
    Bereinigt den Yahoo-Longnamen für bessere Trefferquote und schreibt Ergebnis in den Cache,
    damit beim nächsten Aufruf kein API-Call mehr nötig ist."""
    clean = re.sub(r'\b(Inc\.?|Incorporated|Corp\.?|Corporation|Ltd\.?|Limited|PLC|AG|SE|NV|LLC|Co\.?|GmbH)\s*$',
                   '', name.split(',')[0], flags=re.IGNORECASE).strip()
    clean = re.sub(r'\.com\b', '', clean, flags=re.IGNORECASE).strip() or name.split(',')[0].strip()
    headers = {"Content-Type": "application/json"}
    api_key = os.environ.get("OPENFIGI_API_KEY", "")
    if api_key:
        headers["X-OPENFIGI-APIKEY"] = api_key
    _t0 = time_mod.monotonic()
    try:
        r = requests.post("https://api.openfigi.com/v3/search",
                          json={"query": clean, "exchCode": "GY"},
                          headers=headers, timeout=5)
        data = r.json().get("data", [])
    except Exception as e:
        _track_source_call("openfigi", (time_mod.monotonic() - _t0) * 1000, error=e)
        raise
    _track_source_call("openfigi", (time_mod.monotonic() - _t0) * 1000)
    if not data:
        log.info(f"OpenFIGI: kein Treffer für '{clean}'")
        return None
    # Leveraged/inverse Produkte überspringen
    _skip = ("ETF","3X","-3X","2X","-2X","SHORT","BEAR","BULL","ULTRA","TURBO","MINI")
    hit = next((d for d in data if not any(x in d.get("name","").upper() for x in _skip)), None)
    if not hit:
        log.info(f"OpenFIGI: nur Derivate für '{clean}', übersprungen")
        return None
    figi_ticker = hit.get("ticker","")
    if not figi_ticker:
        return None
    entry = {"ticker": f"{figi_ticker}.DE", "name": hit.get("name","").title(), "exchange": "XETRA"}
    # Ergebnis in xetra_map.json cachen — kein zweiter API-Call beim nächsten Mal
    xmap = load_xetra_map()
    xmap[ticker] = entry
    save_xetra_map(xmap)
    log.info(f"OpenFIGI: {ticker} → {entry['ticker']} gecacht in xetra_map.json")
    return entry

# ── Search ────────────────────────────────────────────────────────
@app.route("/api/stocks/<ticker>/info", methods=["GET"])
def api_stock_info(ticker):
    """Kurze Unternehmensbeschreibung fürs Aktien-Detail-Modal (Wikipedia, siehe fetch_company_info),
    on-demand, kein Datei-Schreibzugriff, daher kein depot_lock nötig. Erwartet den Firmennamen als
    Query-Parameter (?name=...), da Wikipedia namensbasiert gesucht wird, nicht über den Ticker."""
    name = _clean_text(request.args.get("name"), _MAX_NAME) or _clean_text(ticker, 40)
    if not name: return jsonify({"summary": None})
    try:
        return jsonify({"summary": fetch_company_info(name)})
    except Exception as e:
        log.warning(f"Firmeninfo '{name}': {e}")
        return jsonify({"summary": None})

@app.route("/api/stocks/<ticker>/history", methods=["GET"])
def api_stock_history(ticker):
    """Kursverlauf (Tagesschlusskurse, 5 Jahre, Originalwährung) fürs Aktien-Detail-Modal, on-demand,
    reiner Read ohne Datei-Schreibzugriff (kein depot_lock nötig), In-Memory gecacht (siehe
    fetch_stock_history). Antwort: {ticker, currency, data:[{date, close}, ...]}."""
    ticker = _valid_ticker(ticker)
    if not ticker: return jsonify({"error": "ticker fehlt oder ungültig"}), 400
    res = fetch_stock_history(ticker)
    if res is None:
        return jsonify({"ticker": ticker, "data": None, "error": "nicht abrufbar"}), 502
    return jsonify({"ticker": ticker, "currency": res["currency"], "data": res["data"]})

@app.route("/api/search", methods=["GET"])
def search_companies():
    _YAHOO_SEARCH_RAW_CAP = 7  # beobachtetes Hardlimit von v1/finance/search, siehe Kommentar unten
    q = request.args.get("q", "").strip()
    if not q: return jsonify([])

    def yahoo(query, count=10):
        url = f"https://query1.finance.yahoo.com/v1/finance/search?q={urlquote(query)}&quotesCount={count}&newsCount=0&listsCount=0"
        r     = requests.get(url, headers=YH, timeout=8); r.raise_for_status()
        quotes = r.json().get("quotes", [])
        items  = [{"name": it.get("longname") or it.get("shortname") or it.get("symbol",""),
                   "ticker": it.get("symbol",""), "exchange": it.get("exchDisp") or it.get("exchange",""),
                   "type": it.get("quoteType",""), "isin": it.get("isin","")}
                  for it in quotes
                  if it.get("quoteType","") in ("EQUITY","ETF","MUTUALFUND","INDEX","CRYPTOCURRENCY")
                  and it.get("symbol")]
        return items, len(quotes)  # len(quotes) = Yahoo-Rohtrefferzahl VOR unserem Typ-Filter

    def bff(term):
        bh = {"User-Agent":"Mozilla/5.0","Accept":"application/json",
              "Origin":"https://www.boerse-frankfurt.de","Referer":"https://www.boerse-frankfurt.de/"}
        r  = requests.get(f"https://api.boerse-frankfurt.de/v1/search/quick_search?searchTerms={urlquote(term)}&limit=6",
                          headers=bh, timeout=8)
        return r.json().get("data", [])

    # WKN: 6 alphanumerische Zeichen
    if re.match(r"^[A-Z0-9]{6}$", q.upper()):
        try:
            res = []
            for item in bff(q.upper()):
                isin = item.get("isin",""); sfx = f"  [WKN {item.get('wkn',q)}]"
                try:
                    yres, _ = yahoo(isin)
                    if yres:
                        for y in yres: y.update({"name": y["name"]+sfx, "isin": isin})
                        res.extend(yres[:3]); continue
                except: pass
                res.append({"name": item.get("name","")+sfx, "ticker": isin,
                            "exchange": "Frankfurt", "type": "ETF", "isin": isin, "no_ticker": True})
            if res: return jsonify(res[:10])
        except Exception as e: log.warning(f"BFF WKN: {e}")

    # ISIN: 2 Buchstaben + 10 Zeichen
    if re.match(r"^[A-Z]{2}[A-Z0-9]{10}$", q.upper()):
        isin = q.upper()
        bff_name, bff_wkn = None, None
        try:
            items = bff(isin)
            if items: bff_name = items[0].get("name",""); bff_wkn = items[0].get("wkn","")
        except Exception as e: log.warning(f"BFF ISIN: {e}")
        for qry in ([bff_name] if bff_name else []) + ([bff_wkn] if bff_wkn else []) + [isin]:
            try:
                yres, _ = yahoo(qry)
                if yres:
                    for y in yres: y["isin"] = isin
                    return jsonify(yres[:10])
            except: pass
        if bff_name:
            sfx = f"  [WKN {bff_wkn}]" if bff_wkn else ""
            return jsonify([{"name": bff_name+sfx, "ticker": isin, "exchange": "Frankfurt",
                             "type": "ETF", "isin": isin, "no_ticker": True}])

    # Allgemeine Suche
    # Sentinel-Signal für "könnte mehr Treffer geben": Yahoo liefert bei
    # v1/finance/search seit unbekanntem Zeitpunkt (Stand Aug 2026) unabhängig
    # vom angefragten quotesCount nie mehr als ~_YAHOO_SEARCH_RAW_CAP Rohtreffer
    # zurück (bestätigt für "apple"/"tesla"/"siemens"/"ishares msci" bei
    # quotesCount=10/20/40 — quotesCount wird also von Yahoo faktisch ignoriert).
    # WICHTIG: die Schwelle muss auf der Yahoo-Rohtrefferzahl (raw_count, vor
    # unserem quoteType-Filter) geprüft werden, nicht auf der bereits gefilterten
    # Liste — sonst kann ein aussortierter Fremdtyp (z.B. FUTURE/OPTION/CURRENCY)
    # die gefilterte Länge unter die Schwelle drücken, obwohl Yahoo selbst am
    # Limit war und es plausibel weitere unangezeigte Treffer gibt (beobachtet
    # bei "msci": 7 Rohtreffer, aber nur 6 nach Typ-Filter — mit der Prüfung auf
    # der gefilterten Liste blieb der Hinweis fälschlich aus).
    try:
        raw_items, raw_count = yahoo(q, count=11)
        more = raw_count >= _YAHOO_SEARCH_RAW_CAP
        res  = raw_items[:10]
        if res:
            # XETRA-Vorschlag: erst xetra_map.json (Cache), dann OpenFIGI-Fallback
            _eur_sfx = (".DE",".AS",".PA",".MI",".MC",".BR",".LS",".HE",".CO",".ST",".OL")
            first_eq = next((r for r in res if r.get("type") in ("EQUITY","ETF")
                             and not any(r["ticker"].endswith(s) for s in _eur_sfx)), None)
            if first_eq:
                xmap  = load_xetra_map()
                xentry = xmap.get(first_eq["ticker"])
                if not xentry:
                    try:
                        xentry = _xetra_lookup(first_eq["name"], first_eq["ticker"])
                    except Exception as xe:
                        log.info(f"OpenFIGI '{first_eq['ticker']}': {xe}")
                if xentry and xentry.get("ticker") and xentry["ticker"] not in {r["ticker"] for r in res}:
                    res = [{**xentry, "type": first_eq["type"], "xetra_suggested": True}] + res
                    log.info(f"XETRA-Vorschlag: {first_eq['ticker']} → {xentry['ticker']}")
            if more:
                # Neutraler Eintrag mit leeren Pflichtfeldern, damit ältere Konsumenten
                # dieser Route (Handelsplatz-Wechsel, Parqet-Import-Suche), die die
                # Antwort weiterhin als reine Trefferliste behandeln, nicht auf undefined
                # Feldern (z.B. ticker.endsWith) stolpern — nur die Haupt-Suche (doSearch)
                # kennt und entfernt diesen Marker vor der Anzeige.
                res.append({"name": "", "ticker": "", "exchange": "", "type": "", "isin": "",
                            "more_results": True})
            return jsonify(res)
    except Exception as e: log.warning(f"Yahoo: {e}")
    return jsonify([])

# ── Settings & Notifications ──────────────────────────────────────
@app.route("/api/settings", methods=["GET"])
def get_settings():
    s = load_settings()
    s["next_refresh"]   = get_next_run_info()
    s["trading_config"] = s["trading"]  # Alias für Frontend-Kompatibilität
    return jsonify(s)

@app.route("/api/settings", methods=["POST"])
def update_settings():
    body = _body(); s = load_settings()
    # Erst komplett validieren, dann übernehmen und speichern (v2.8.40): vorher konnte ein
    # ungültiger Wert (z.B. Intervall 0 oder eine unbekannte Zeitzone) den Scheduler stören.
    try:
        def _ival(key, lo, hi, label):
            try: v = int(body[key] if isinstance(body, dict) and key in body else None)
            except (TypeError, ValueError): raise ValueError(f"{label}: keine ganze Zahl")
            if not lo <= v <= hi: raise ValueError(f"{label}: erlaubt sind {lo} bis {hi}")
            return v
        new = {}
        if "notifications_enabled" in body:
            new["notifications_enabled"] = bool(body["notifications_enabled"])
        if "verlauf_retention_days" in body:
            new["verlauf_retention_days"] = _ival("verlauf_retention_days", 1, 3650, "Verlauf-Aufbewahrung")
        if "refresh_interval" in body:
            new["refresh_interval"] = _ival("refresh_interval", 60, 86400, "Refresh-Intervall (Sekunden)")
        if "timezone" in body:
            tz_name = str(body["timezone"])
            if tz_name not in pytz.all_timezones_set: raise ValueError("Unbekannte Zeitzone")
            new["timezone"] = tz_name
        new_trading = {}
        if "trading" in body:
            t = body["trading"]
            if not isinstance(t, dict): raise ValueError("trading muss ein Objekt sein")
            if "days" in t:
                if not isinstance(t["days"], list) or len(t["days"]) > 7: raise ValueError("Handelstage: ungültige Liste")
                days = []
                for d in t["days"]:
                    try: d = int(d)
                    except (TypeError, ValueError): raise ValueError("Handelstage: ungültiger Wert")
                    if not 0 <= d <= 6: raise ValueError("Handelstage: erlaubt sind 0 (Mo) bis 6 (So)")
                    if d not in days: days.append(d)
                new_trading["days"] = days
            for key, hi in (("start_hour", 23), ("start_minute", 59), ("end_hour", 23), ("end_minute", 59)):
                if key in t:
                    try: v = int(t[key])
                    except (TypeError, ValueError): raise ValueError(f"{key}: keine ganze Zahl")
                    if not 0 <= v <= hi: raise ValueError(f"{key}: erlaubt sind 0 bis {hi}")
                    new_trading[key] = v
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    s.update(new); s["trading"].update(new_trading)
    tz_changed = "timezone" in new and new["timezone"] != load_settings().get("timezone")
    # Nur die geänderten Werte in das Roh-Dict übernehmen (seit v2.8.62, siehe update_settings_file)
    def _apply(raw):
        raw.update(new)
        if new_trading:
            t = raw.get("trading") if isinstance(raw.get("trading"), dict) else {}
            t.update(new_trading); raw["trading"] = t
    update_settings_file(_apply)
    # Wochenbericht/Tageszusammenfassung sind seit v2.7.21 userbezogen (siehe /api/users) —
    # nur bei geänderter Zeitzone müssen die pro-User-Jobs neu geplant werden, da die
    # Cron-Trigger daran hängen.
    if tz_changed: schedule_all_user_digest_jobs()
    return jsonify(s)

@app.route("/api/notifications", methods=["GET"])
def get_notifications():
    """Verlauf. Admins (ADMIN_USERS) sehen alle Einträge; alle anderen nur ihre eigenen plus
    Einträge ohne User-Zuordnung (Systemereignisse, nutzerlose Refresh-Zyklen). Ohne
    user_id-Parameter werden nur nutzerlose Einträge geliefert (fail-closed). Hinweis: das
    ist Komfort-Filterung im Rahmen des bestehenden Trust-Modells ohne Sessions/Tokens —
    der Parameter kommt vom Client und ist keine harte Zugriffskontrolle."""
    entries = list(reversed(load_notifications()))
    user_id = request.args.get("user_id", "").strip()
    if user_id and is_admin_id(user_id):
        return jsonify(entries)
    return jsonify([e for e in entries if not e.get("user_id") or e.get("user_id") == user_id])

@app.route("/api/notifications/test", methods=["POST"])
def test_notification():
    """Testnachricht. Gespeicherte URLs werden nie vom Client geliefert, sondern per Index aus
    dem Profil des Users aufgelöst (`stored`: Liste von Indizes, `user_id`); neu eingetippte
    URLs (`urls`) durchlaufen dieselbe Erlaubnisliste wie beim Speichern."""
    body    = _body()
    mention = _clean_text(body.get("mention"), _MAX_MENTION)
    stored_idx, new_urls = body.get("stored", []), body.get("urls", [])
    if not isinstance(stored_idx, list) or not isinstance(new_urls, list):
        return jsonify({"error": "stored und urls müssen Listen sein"}), 400
    user   = next((u for u in load_users() if u["id"] == str(body.get("user_id") or "")), None)
    stored = (user or {}).get("apprise_urls") or []
    urls = []
    for i in stored_idx:
        if isinstance(i, bool) or not isinstance(i, int) or not (0 <= i < len(stored)):
            return jsonify({"error": "Gespeicherte URL nicht gefunden — bitte das Formular neu öffnen"}), 400
        urls.append(stored[i])
    for u in new_urls:
        clean, err = validate_apprise_url(u)
        if err: return jsonify({"error": err}), 400
        urls.append(clean)
    if not urls: return jsonify({"error": "Keine URLs zum Testen angegeben"}), 400
    if len(urls) > _APPRISE_MAX_URLS: return jsonify({"error": f"Maximal {_APPRISE_MAX_URLS} URLs"}), 400
    link    = f"\n\n{APP_URL}" if APP_URL else ""
    msg     = "DepotRadar Testbenachrichtigung"
    txt     = f"Verbindung funktioniert!{link}"
    ok = send_apprise(msg, txt, urls, mention=mention, log_type="test")
    return jsonify({"ok": ok})

# ── User API ──────────────────────────────────────────────────────
@app.route("/api/users", methods=["GET"])
def api_get_users():
    channels = _issues_load()["channels"]   # einmal laden statt pro Benutzer
    return jsonify([_public_user(u, channels) for u in load_users()])

@app.route("/api/users", methods=["POST"])
def api_create_user():
    body = _body()
    users = load_users()
    # Benutzeranlage nur durch Admins — Ausnahme: der allererste Benutzer (Bootstrap,
    # vor dem Erststart existiert noch niemand, der Admin sein könnte).
    if users and not is_admin_id(body.get("creator_user_id")):
        return jsonify({"error": "Nur Admins können Benutzer anlegen (ADMIN_USERS in docker-compose.yml)"}), 403
    apprise_urls, err = resolve_apprise_url_list([], body.get("apprise_urls", []))
    if err: return jsonify({"error": err}), 400
    name = _clean_text(body.get("name"), _MAX_USER_NAME)
    if not name: return jsonify({"error": "Name erforderlich"}), 400
    if _name_taken(name, users):
        return jsonify({"error": f"Ein Benutzer namens „{name}“ existiert bereits"}), 409
    try:
        pin     = _validate_pin(body.get("pin"))
        depots  = _validate_id_list(body.get("depots", []), {d["id"] for d in load_depots()}, "Depots")
        wls     = _validate_id_list(body.get("watchlists", []), {w["id"] for w in load_watchlists()}, "Watchlists")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    new_user = {
        "id":                    str(_uuid.uuid4())[:8],
        "name":                  name,
        "pin_hash":              None,
        "pin_salt":              None,
        "depots":                depots,
        "watchlists":            wls,
        "apprise_urls":          apprise_urls,
        "notification_mention":  _clean_text(body.get("notification_mention"), _MAX_MENTION),
        "notification_confirm":  bool(body.get("notification_confirm", False)),
        "digest_day":            _DIGEST_DAY_DEFAULT,
        "digest_time":           _DIGEST_TIME_DEFAULT,
        "daily_digest_time":     _DAILY_DIGEST_TIME_DEFAULT,
        "daily_watchlist_digest": bool(body.get("daily_watchlist_digest", False)),
        "cross_digest":          bool(body.get("cross_digest", True)),
        "cross_push":            bool(body.get("cross_push", False)),
        "cross_in_discount":     bool(body.get("cross_in_discount", True)),
        "cross_confirm_days":    _CROSS_CONFIRM_DEFAULT,
    }
    try:
        if "cross_confirm_days" in body: new_user["cross_confirm_days"] = _validate_cross_confirm_days(body["cross_confirm_days"])
        if "digest_day"        in body: new_user["digest_day"]        = _validate_digest_day(body["digest_day"])
        if "digest_time"       in body: new_user["digest_time"]       = _validate_hhmm(body["digest_time"])
        if "daily_digest_time" in body: new_user["daily_digest_time"] = _validate_hhmm(body["daily_digest_time"])
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    set_user_pin(new_user, pin)
    users.append(new_user); save_users(users)
    schedule_user_digest_jobs(new_user)
    return jsonify(_public_user(new_user)), 201

_MAX_USER_NAME = 60
_PIN_RE        = re.compile(r"^\d{4}$")

def _validate_pin(v):
    """PIN: leer/None = keine PIN, sonst genau 4 Ziffern (wie das PIN-Feld der Oberfläche).
    ValueError bei ungültigem Wert."""
    if v is None or v == "": return None
    pin = str(v).strip()
    if not _PIN_RE.match(pin): raise ValueError("Die PIN muss aus genau 4 Ziffern bestehen")
    return pin

def _validate_id_list(v, existing_ids, label):
    """Liste von Depot- bzw. Watchlist-IDs: nur Strings, Duplikate und unbekannte IDs fallen weg.
    ValueError, wenn v keine Liste ist."""
    if not isinstance(v, list) or len(v) > 500:
        raise ValueError(f"{label}: Liste erwartet")
    out = []
    for x in v:
        if isinstance(x, str) and x in existing_ids and x not in out:
            out.append(x)
    return out

def _validate_digest_day(v):
    """Wochentag 0 (Montag) bis 6 (Sonntag); ValueError bei ungültigem Wert."""
    try: d = int(v)
    except (TypeError, ValueError): raise ValueError("Ungültiger Wochentag")
    if not 0 <= d <= 6: raise ValueError("Ungültiger Wochentag")
    return d

def _validate_hhmm(v):
    """Uhrzeit 'HH:MM'; ValueError bei ungültigem Wert."""
    s = str(v).strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59: raise ValueError("Ungültige Uhrzeit")
    return f"{int(m.group(1)):02d}:{m.group(2)}"

@app.route("/api/users/<user_id>", methods=["PATCH"])
def api_update_user(user_id):
    body  = _body()
    users = load_users()
    user  = next((u for u in users if u["id"] == user_id), None)
    if not user: return jsonify({"error": "Nicht gefunden"}), 404
    # Alles validieren, BEVOR etwas am User-Objekt geändert wird — sonst bliebe bei einem
    # Fehler ein halb angewendeter Zustand im Speicher (es wird zwar nur bei Erfolg gespeichert,
    # aber schedule_user_digest_jobs/save laufen nach den Zuweisungen).
    new_urls = None
    if "apprise_urls" in body:
        new_urls, err = resolve_apprise_url_list(user.get("apprise_urls") or [], body["apprise_urls"])
        if err: return jsonify({"error": err}), 400
    try:
        new_day  = _validate_digest_day(body["digest_day"]) if "digest_day" in body else None
        new_dt   = _validate_hhmm(body["digest_time"]) if "digest_time" in body else None
        new_ddt  = _validate_hhmm(body["daily_digest_time"]) if "daily_digest_time" in body else None
        new_ccd  = _validate_cross_confirm_days(body["cross_confirm_days"]) if "cross_confirm_days" in body else None
        new_pin  = _validate_pin(body["pin"]) if "pin" in body else None
        new_deps = (_validate_id_list(body["depots"], {d["id"] for d in load_depots()}, "Depots")
                    if "depots" in body else None)
        new_wls  = (_validate_id_list(body["watchlists"], {w["id"] for w in load_watchlists()}, "Watchlists")
                    if "watchlists" in body else None)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    # Leerer Name bleibt erlaubt (Altbestand: der frühere Standard-User hatte keinen Namen)
    new_name = _clean_text(body["name"], _MAX_USER_NAME) if "name" in body else None
    if new_name and _name_taken(new_name, users, except_id=user_id):
        return jsonify({"error": f"Ein Benutzer namens „{new_name}“ existiert bereits"}), 409
    if new_name is not None:           user["name"]                = new_name
    if "pin"                in body: set_user_pin(user, new_pin)
    if new_deps is not None:           user["depots"]              = new_deps
    if new_wls is not None:            user["watchlists"]          = new_wls
    if new_urls is not None:          user["apprise_urls"]         = new_urls
    if "notification_mention" in body: user["notification_mention"]= _clean_text(body["notification_mention"], _MAX_MENTION)
    if "notification_confirm" in body: user["notification_confirm"]= bool(body["notification_confirm"])
    if "daily_watchlist_digest" in body: user["daily_watchlist_digest"] = bool(body["daily_watchlist_digest"])
    for k in ("cross_digest", "cross_push", "cross_in_discount"):
        if k in body: user[k] = bool(body[k])
    if new_ccd is not None: user["cross_confirm_days"] = new_ccd
    digest_changed = False
    if new_day is not None: user["digest_day"] = new_day; digest_changed = True
    if new_dt  is not None: user["digest_time"] = new_dt; digest_changed = True
    if new_ddt is not None: user["daily_digest_time"] = new_ddt; digest_changed = True
    save_users(users)
    if digest_changed: schedule_user_digest_jobs(user)
    return jsonify(_public_user(user))

@app.route("/api/users/<user_id>", methods=["DELETE"])
def api_delete_user(user_id):
    """Benutzer-Löschung durch einen Admin über die UI. Selbstlöschung ist blockiert (sonst
    sperrt man sich mitten in der Session aus — dafür bleibt der DELETE_USER-Env-Mechanismus),
    ebenso das Löschen des letzten Benutzers. Exklusiv zugeordnete Depots/Watchlists werden
    mitgelöscht, geteilte bleiben erhalten (gleiche Logik wie DELETE_USER, via _delete_user)."""
    body      = request.get_json(silent=True) or {}
    requester = str(body.get("requester_user_id") or "")
    if not is_admin_id(requester):
        return jsonify({"error": "Nur Admins können Benutzer löschen"}), 403
    if requester == user_id:
        return jsonify({"error": "Selbstlöschung über die UI ist nicht möglich — dafür die DELETE_USER-Variable nutzen"}), 400
    users  = load_users()
    target = next((u for u in users if u["id"] == user_id), None)
    if not target:
        return jsonify({"error": "Nicht gefunden"}), 404
    if len(users) <= 1:
        return jsonify({"error": "Der letzte Benutzer kann nicht gelöscht werden"}), 400
    admin = next((u for u in users if u["id"] == requester), None)
    deleted_depots, deleted_wls = _delete_user(target, users)
    parts = []
    if deleted_depots: parts.append(f"Depots entfernt: {', '.join(deleted_depots)}")
    if deleted_wls:    parts.append(f"Watchlists entfernt: {', '.join(deleted_wls)}")
    detail = " · ".join(parts) if parts else "keine exklusiven Depots/Watchlists"
    # Typ "system" ohne User-Zuordnung — für alle im Verlauf sichtbar (Systemereignis)
    add_log("system", f"Benutzer '{target.get('name', '?')}' gelöscht",
            f"Gelöscht durch Admin '{(admin or {}).get('name', '?')}' · {detail}")
    return jsonify({"ok": True, "deleted_depots": deleted_depots, "deleted_watchlists": deleted_wls})

@app.route("/api/users/<user_id>/verify-pin", methods=["POST"])
def api_verify_pin(user_id):
    body  = _body()
    users = load_users()
    user  = next((u for u in users if u["id"] == user_id), None)
    if not user: return jsonify({"ok": False}), 404
    ok, upgraded = verify_user_pin(user, str(body.get("pin", "")))
    if upgraded: save_users(users)
    return jsonify({"ok": ok})

@app.route("/api/snapshots", methods=["GET"])
def api_snapshots():
    return jsonify(load_snapshots())

@app.route("/api/etf-history", methods=["GET"])
def api_etf_history():
    """Tagesschlusskurse für eine Vergleichs-ETF-Linie im Portfolio-Verlauf-Chart.
    ?ticker=EUNL.DE — Rohkurse, In-Memory gecacht (siehe fetch_etf_history)."""
    ticker = _valid_ticker(request.args.get("ticker"))
    if not ticker: return jsonify({"error": "ticker fehlt oder ungültig"}), 400
    data = fetch_etf_history(ticker)
    if data is None:
        return jsonify({"ticker": ticker, "data": None, "error": "nicht abrufbar"}), 502
    return jsonify({"ticker": ticker, "data": data})

def _source_view(name):
    """Baut die Anzeige-Sicht einer einzelnen Datenquelle für /api/health (Erfolgsquote
    aus calls/failed abgeleitet, nicht separat gespeichert)."""
    st = _health_stats["sources"].get(name, {})
    c, f = st.get("calls", 0), st.get("failed", 0)
    return {
        "calls":          c,
        "failed":         f,
        "success_rate":   round((c - f) / c * 100, 1) if c else 100.0,
        "avg_latency_ms": st.get("avg_latency_ms", 0),
        "last_call":      st.get("last_call"),
        "last_error":     st.get("last_error"),
        # Ausfall-Erkennung (v2.8.39): gestörte Zyklen in Folge, Beginn, ob Admin-Meldung raus ist
        "outage": (lambda s, cfg: {
            "streak":    s["streak"],
            "threshold": cfg["threshold"],
            "since":     datetime.fromtimestamp(s["since"]).isoformat(timespec="seconds") if s["since"] else None,
            "alerted":   s["alerted"],
        })(_outage_state[name], _OUTAGE_SOURCES[name]) if name in _OUTAGE_SOURCES else None,
    }

def _job_view(key, next_run=None):
    """Baut die Anzeige-Sicht eines einzelnen Scheduler-Jobs für /api/health. Kein
    last_run bisher (z.B. Job noch nie gelaufen seit App-Start) → alles None/—."""
    j = _job_stats.get(key)
    base = j if j else {"last_run": None, "duration_ms": None, "success": None, "detail": None}
    return {**base, "next_run": next_run}

def _next_job_run(id_prefix):
    """Frühester next_run_time über alle Scheduler-Jobs mit diesem ID-Präfix (für die
    userbezogenen Digest-Jobs, die pro User einen eigenen Job-Namen haben)."""
    times = [j.next_run_time for j in scheduler.get_jobs()
             if j.id.startswith(id_prefix) and j.next_run_time]
    return min(times).isoformat() if times else None

@app.route("/api/health", methods=["GET"])
def health():
    """Liefert Basis-Statusinfos plus Laufzeit-Statistiken für das Gesundheits-Dashboard."""
    depots = load_depots()
    tracked = 0
    for dc in depots:
        tracked += len(load_stocks(dc["id"]))
    for wl in load_watchlists():
        tracked += len(load_wl_stocks(wl["id"]))
    uptime = int(time_mod.time() - APP_START_TIME)
    stats  = _health_stats
    yh     = stats["sources"]["yahoo"]
    total  = yh["calls"]
    failed = yh["failed"]
    lrs = stats["last_refresh_stats"]
    return jsonify({
        "status":               "ok",
        "version":              VERSION,
        "time":                 _now_iso(),
        "next_refresh":         get_next_run_info(),
        "uptime_seconds":       uptime,
        "scheduler_running":    scheduler.running,
        "trading_hours_active": _is_trading_time(),
        "total_refreshes":      stats["total_refreshes"],
        "total_yahoo_calls":    total,
        "failed_yahoo_calls":   failed,
        "success_rate":         round((total - failed) / total * 100, 1) if total else 100.0,
        "tracked_tickers":      tracked,
        "last_refresh":          _last_refresh.isoformat() if _last_refresh else None,
        "recent_errors":         list(reversed(stats["recent_errors"])),
        "last_refresh_had_errors": stats["last_refresh_had_errors"],
        "cache_hits_total":      stats["cache_hits_total"],
        "last_refresh_fresh":   lrs["fresh"],
        "last_refresh_cached":  lrs["cached"],
        # ── Diagnose-Erweiterung (Sept. 2026): Datenquellen einzeln, Scheduler-Jobs, Speicher ──
        "sources": {
            "yahoo":       _source_view("yahoo"),
            "frankfurter": _source_view("frankfurter"),
            "parqet":      _source_view("parqet"),
            "openfigi":    _source_view("openfigi"),
        },
        "jobs": {
            # kurs_refresh: Kurs-Refresh läuft global (nicht pro Depot) nach den Handelszeiten-
            # Einstellungen — _next_refresh_dt() liefert dasselbe Datum wie die "Nächster Refresh"-
            # Kachel oben, jetzt als ISO-Zeitstempel statt fertig formatiertem String.
            # parqet_sync: Auto-Sync ist pro DEPOT konfiguriert (depot["parqet"]), nicht pro
            # User — _next_parqet_sync_dt() sucht über alle Depots mit aktiviertem Auto-Sync den
            # frühesten Termin. Kein Depot mit Auto-Sync aktiv → None (kein Fehler, nur "nichts
            # geplant").
            "kurs_refresh":  _job_view("kurs_refresh",  next_run=(lambda dt: dt.isoformat() if dt else None)(_next_refresh_dt())),
            "parqet_sync":   _job_view("parqet_sync",   next_run=(lambda dt: dt.isoformat() if dt else None)(_next_parqet_sync_dt())),
            "tages_digest":  _job_view("tages_digest",  next_run=_next_job_run("daily_ath_digest_")),
            "wochen_digest": _job_view("wochen_digest", next_run=_next_job_run("weekly_digest_")),
        },
        "storage": _storage_stats(),
        # Stillstand-Wächter (v2.8.39): True, solange ein Refresh-Stillstand gemeldet und noch nicht beendet ist
        "watchdog": {
            "stalled": _stall_state["alerted"],
            "since":   datetime.fromtimestamp(_stall_state["since_ts"]).isoformat(timespec="seconds")
                       if _stall_state["since_ts"] else None,
        },
    })

@app.route("/api/ping", methods=["GET"])
def ping():
    """Schlanker Lebenszeichen-Check für den Docker-HEALTHCHECK (seit v2.8.64): liest keine
    Dateien (anders als /api/health, das alle Depot- und Watchlist-Dateien zählt). 503, wenn
    der Scheduler nicht läuft — dann arbeitet die App zwar, aktualisiert aber nichts mehr."""
    running = bool(scheduler.running)
    return jsonify({"ok": running, "version": VERSION, "scheduler": running}), (200 if running else 503)

@app.route("/api/health/clear-errors", methods=["POST"])
def health_clear_errors():
    """Löscht den Yahoo-Fehler-Ring-Buffer und setzt last_refresh_had_errors zurück.
    Ermöglicht dem Nutzer, quittierte Fehler aus dem Statusdot und dem Log zu entfernen."""
    _health_stats["recent_errors"]           = []
    _health_stats["last_refresh_had_errors"] = False
    add_log("system", "Fehlerlog geleert", "Yahoo-Fehler-Verlauf manuell zurückgesetzt", True)
    return jsonify({"status": "ok"})

if __name__ == "__main__":
    reset_pin_from_env(); delete_user_from_env(); migrate_if_needed(); warn_duplicate_user_names(); warn_if_admin_config_off(); start_scheduler()
    # Produktions-Webserver waitress statt des Flask-Entwicklungsservers (seit v2.8.64).
    # Bewusst EIN Prozess mit mehreren Threads: Scheduler und In-Memory-Zustand (OAuth-States,
    # Ausfall-Erkennung, Fortschritt, Versand-Wiederholungen, Caches) dürfen nur einmal existieren —
    # kein gunicorn mit mehreren Workern. 16 Threads reichen für lange Aufrufe (Sync, Refresh-all)
    # neben dem Polling mehrerer Browser; der Werkzeug-Server lief vorher mit unbegrenzten Threads.
    from waitress import serve
    serve(app, host="0.0.0.0", port=5000, threads=16, ident=None)
