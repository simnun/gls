#!/usr/bin/env python3
from __future__ import annotations

import base64
import gzip
import hmac
import json
import mimetypes
import os
import re
import signal
import subprocess
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from datetime import datetime, timezone

from core import auth
from core.sync import _parse_iso
from core.config import get_config
from core.wsgi import make_wsgi_app
from core.assistente import Assistente
from core.assistente_ai import Collaboratore
from core.db import Database
from core.timezones import ROME
from core.sync import SyncEngine
from core import contabilita
from core.esporta import righe_giacenze, righe_spedizioni
from core.xlsx_export import build_xlsx

CONFIG = get_config()


class _Pigro:
    """Costruzione differita alla prima richiesta.

    All'import non si deve toccare ne' la rete ne' il disco: su un hosting
    serverless un errore li' fa morire la funzione prima che possa rispondere,
    e si ottiene un 500 generico senza alcuna indicazione della causa.
    """

    def __init__(self, fabbrica):
        self._fabbrica = fabbrica
        self._istanza = None
        self._lock = threading.Lock()

    def risolvi(self):
        if self._istanza is None:
            with self._lock:
                if self._istanza is None:
                    self._istanza = self._fabbrica()
        return self._istanza

    def __getattr__(self, nome):
        return getattr(self.risolvi(), nome)


def _apri_database() -> Database:
    if CONFIG.storage_misconfigured:
        raise RuntimeError(
            "DATABASE_URL non impostata. Su un hosting serverless il disco non "
            "sopravvive alla singola richiesta: senza un database esterno ogni "
            "nota, giacenza e svincolo andrebbe perso. Configura Postgres/Supabase."
        )
    return Database(
        None if CONFIG.uses_postgres else CONFIG.db_path,
        dsn=CONFIG.database_url or None,
    )


DB = _Pigro(_apri_database)
ENGINE = _Pigro(lambda: SyncEngine(CONFIG, DB.risolvi()))
# Senza ANTHROPIC_API_KEY l'assistente continua a rispondere con le sole
# regole: piu' secco, ma il sito non resta muto.
COLLABORATORE = _Pigro(Collaboratore)
ASSISTENTE = _Pigro(lambda: Assistente(DB.risolvi(), collaboratore=COLLABORATORE.risolvi()))


def _senza_credenziali(testo: str) -> str:
    """Toglie le credenziali dagli URL prima di mostrare un messaggio d'errore."""
    return re.sub(r"(://)[^/\s:@]+:[^/\s@]+@", r"\1***:***@", str(testo))


def _versione_online() -> str:
    """Il commit che sta girando, cosi’ com’e’ stato rilasciato.

    La data del file non basta a dire quale versione e’ online: la
    piattaforma puo’ riusare il disco fra un rilascio e l’altro e la data
    resta indietro. Render pubblica il commit in RENDER_GIT_COMMIT: e’ il
    solo dato che dice con certezza che cosa e’ stato messo in linea.
    """
    for nome in ("RENDER_GIT_COMMIT", "SOURCE_VERSION", "VERCEL_GIT_COMMIT_SHA", "GIT_COMMIT"):
        valore = (os.environ.get(nome) or "").strip()
        if valore:
            return valore[:12]
    return ""


def _durate_sync() -> list:
    """Le ultime sincronizzazioni con la loro durata, per vedere se rallentano."""
    try:
        return DB.durate_sync(8)
    except Exception:
        return []


def _momento_build() -> str:
    """Quando e' stata messa online questa versione, in ora italiana.

    Render non espone la data del deploy alle applicazioni, ma ricrea il disco
    a ogni rilascio: la data del file dell'applicazione e' quindi il momento in
    cui questa versione e' arrivata sul server.
    """
    try:
        istante = datetime.fromtimestamp(Path(__file__).stat().st_mtime, tz=timezone.utc)
        return istante.astimezone(ROME).strftime("%d/%m/%Y %H:%M")
    except Exception:
        return ""


# Il monitor vive su Render. La vecchia installazione su Vercel e' rimasta
# collegata al repository e pubblica ogni versione: senza questo blocco
# sincronizzerebbe anche lei sullo stesso database, in parallelo a Render.
# Vercel imposta da solo la variabile VERCEL; MONITOR_DISMESSO vale ovunque.
INDIRIZZO_MONITOR = os.environ.get("MONITOR_INDIRIZZO", "https://gls-monitor.onrender.com").strip()


def _installazione_dismessa() -> bool:
    return bool(os.environ.get("VERCEL") or os.environ.get("MONITOR_DISMESSO"))


PAGINA_DISMESSA = """<!doctype html>
<html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GLS Monitor</title>
<style>
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 16px;
         font: 16px/1.5 -apple-system, system-ui, sans-serif; background: #f5f6f8; color: #172033; }
  main { max-width: 420px; text-align: center; background: #fff; border: 1px solid #e3e6ec;
         border-radius: 12px; padding: 32px 24px; }
  h1 { font-size: 20px; margin: 0 0 8px; }
  p { margin: 0 0 24px; color: #586174; }
  a { display: inline-block; background: #1469c9; color: #fff; text-decoration: none;
      padding: 12px 20px; border-radius: 8px; font-weight: 600; }
</style></head>
<body><main>
  <h1>Il monitor si è spostato</h1>
  <p>Questo indirizzo non è più in uso. GLS Monitor ora è qui:</p>
  <a href="{indirizzo}">Apri GLS Monitor</a>
</main></body></html>
"""


LAVORI_CONTABILI = contabilita.Lavori()


def _analisi_contabile(lavoro: str, nome: str, contenuto: bytes, operatore: str, analisi_id: int | None) -> None:
    """Legge il file, lo confronta con il monitor, salva il riepilogo del mese."""
    aggiorna = LAVORI_CONTABILI.aggiorna
    aggiorna(lavoro, percentuale=1, fase="Apro il file")

    def lettura(fatte: int, totale: int) -> None:
        aggiorna(lavoro, percentuale=1 + 24 * fatte / max(totale, 1),
                 fase=f"Leggo il file: {fatte:,} di {totale:,} righe".replace(",", "."))

    intestazioni, righe = contabilita.leggi_file(nome, contenuto, lettura)
    aggiorna(lavoro, percentuale=26, fase="Carico le spedizioni del monitor")
    monitor = DB.spedizioni_per_contabilita()

    # Quelle che il monitor non segue sono dell'altro negozio: si tracciano
    # su GLS, con lo stesso contratto.
    esterne = contabilita.non_trovate(intestazioni, righe, monitor)
    if esterne:
        def tracciamento(fatte: int, totale: int) -> None:
            aggiorna(lavoro, percentuale=28 + 60 * fatte / max(totale, 1),
                     fase=(f"Traccio su GLS le spedizioni {contabilita.ALTRO_NEGOZIO}: "
                           f"{fatte:,} di {totale:,}").replace(",", "."))

        aggiorna(lavoro, percentuale=28, fase=f"Traccio su GLS le spedizioni {contabilita.ALTRO_NEGOZIO}")
        try:
            monitor = {**monitor, **ENGINE.risolvi().traccia_esterne(esterne, tracciamento)}
        except Exception as exc:  # GLS giu': l'analisi resta utile anche senza
            print(f"[contabilita] tracciamento delle spedizioni esterne non riuscito: {exc}", flush=True)

    def confronto(fatte: int, totale: int) -> None:
        aggiorna(lavoro, percentuale=89 + 5 * fatte / max(totale, 1),
                 fase=f"Confronto con il monitor: {fatte:,} di {totale:,} spedizioni".replace(",", "."))

    aggiorna(lavoro, percentuale=89, fase="Confronto con il monitor")
    analisi = contabilita.analizza(intestazioni, righe, monitor, confronto)
    aggiorna(lavoro, percentuale=95, fase="Preparo il riepilogo")
    schermo = contabilita.per_lo_schermo(analisi, intestazioni)
    mese = contabilita.mese_del_file(intestazioni, righe) or datetime.now(ROME).strftime("%Y-%m")
    breve = contabilita.riepilogo_breve(schermo)
    if analisi_id:
        DB.aggiorna_riepilogo_contabile(analisi_id, breve)
    else:
        analisi_id = DB.salva_analisi_contabile(mese, nome, contenuto, breve, operatore)
    schermo.update({"analisi_id": analisi_id, "mese": mese, "nome_mese": contabilita.nome_mese(mese),
                    "nome_file": nome})
    base = "".join(ch for ch in contabilita.nome_mese(mese) if ch.isalnum() or ch in "-_ ").strip() or "spedizioni"
    aggiorna(lavoro, percentuale=100, fase="Fatto", finito=True, risultato=schermo,
             analisi=(intestazioni, analisi, base))


class AppHandler(BaseHTTPRequestHandler):
    server_version = "GLSExceptionMonitor/1.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stdout.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    SESSION_COOKIE = "gls_session"

    def _client_ip(self) -> str:
        return auth.client_ip_from_headers(self.headers, self.client_address[0] if self.client_address else "")

    def _session_user(self) -> auth.User | None:
        """Operatore della sessione, se il cookie e' valido."""
        if not CONFIG.multi_user:
            return None
        cookies = auth.parse_cookies(self.headers.get("Cookie", ""))
        token = cookies.get(self.SESSION_COOKIE, "")
        if not token:
            return None
        username = auth.read_session(
            token,
            CONFIG.session_secret,
            max_age_seconds=CONFIG.session_max_age,
            client_ip=self._client_ip(),
            bind_ip=CONFIG.session_bind_ip,
        )
        if not username:
            return None
        return CONFIG.dashboard_users.get(username)

    def _set_session_cookie(self, token: str, max_age: int) -> None:
        secure = "; Secure" if self._is_https() else ""
        # Max-Age=0 cancella il cookie.
        self.send_header(
            "Set-Cookie",
            f"{self.SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure}",
        )

    def _is_https(self) -> bool:
        proto = (self.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        return proto == "https" or CONFIG.public_deployment

    def _authorized(self) -> bool:
        if not CONFIG.dashboard_auth_enabled:
            return True
        if self._session_user() is not None:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        if CONFIG.multi_user:
            # Anche via Basic si accede con le credenziali di un operatore.
            try:
                decoded = base64.b64decode(header[6:]).decode("utf-8")
                username, password = decoded.split(":", 1)
            except Exception:
                return False
            return auth.authenticate(CONFIG.dashboard_users, username, password) is not None
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
            user, password = decoded.split(":", 1)
        except Exception:
            return False
        # Confronto a tempo costante: su internet il servizio e' esposto a tentativi ripetuti.
        return (
            hmac.compare_digest(user, CONFIG.dashboard_user)
            and hmac.compare_digest(password, CONFIG.dashboard_password)
        )

    def _cron_authorized(self) -> bool:
        """Vercel Cron si autentica con `Authorization: Bearer $CRON_SECRET`."""
        if not CONFIG.cron_secret:
            return False
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].strip(), CONFIG.cron_secret)

    def _require_auth(self) -> bool:
        if CONFIG.storage_misconfigured:
            self._json(
                {"error": "DATABASE_URL non impostata: il deploy online richiede "
                          "un database esterno.",
                 "hint": "Controlla /api/status."},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return False
        # Un deploy pubblico senza credenziali esporrebbe dati cliente: non si serve nulla.
        if CONFIG.auth_required_but_missing:
            self._json(
                {
                    "error": "Monitor esposto su internet senza credenziali. "
                             "Imposta DASHBOARD_USER e DASHBOARD_PASSWORD e ridistribuisci.",
                },
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return False
        if self._authorized():
            return True
        # Con gli operatori configurati si passa dalla pagina di accesso:
        # il popup del browser non permette di uscire ne' di restare collegati.
        if CONFIG.multi_user:
            if urlparse(self.path).path.startswith("/api/"):
                self._json({"error": "Sessione scaduta o assente", "login_required": True},
                           HTTPStatus.UNAUTHORIZED)
            else:
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/login")
                self.send_header("Content-Length", "0")
                self.end_headers()
            return False
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="GLS Exception Monitor"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    # Sotto questa soglia comprimere costa piu' di quanto rende.
    SOGLIA_COMPRESSIONE = 1024

    def _comprimibile(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _scrivi(self, raw: bytes, intestazioni: list[tuple[str, str]], status: int = 200) -> None:
        """Invia la risposta, compressa quando conviene e il browser la accetta.

        L'elenco spedizioni pesa quasi due megabyte in chiaro e il pannello lo
        ricarica a ogni azione: senza compressione la banda si esaurisce in
        pochi giorni. In gzip lo stesso elenco scende sotto i duecento kilobyte.
        """
        if len(raw) >= self.SOGLIA_COMPRESSIONE and self._comprimibile():
            compresso = gzip.compress(raw, 6)
            if len(compresso) < len(raw):
                raw = compresso
                intestazioni = [*intestazioni, ("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding")]
        self.send_response(status)
        for nome, valore in intestazioni:
            self.send_header(nome, valore)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, payload, status=200) -> None:
        raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._scrivi(raw, [("Content-Type", "application/json; charset=utf-8"),
                           ("Cache-Control", "no-store")], status)

    def _bytes(self, payload: bytes, content_type: str, filename: str | None = None, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_bytes(self, limite: int) -> bytes:
        """Il corpo grezzo della richiesta, per i file caricati."""
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > limite:
            raise ValueError("File troppo grande")
        return self.rfile.read(length) if length else b""

    def _read_json(self, limite: int = 64 * 1024) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > limite:
            raise ValueError("Payload troppo grande")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _risposta_dismessa(self) -> None:
        """Installazione dismessa: nessuna sincronizzazione, solo il rimando a quella vera."""
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            return self._json({"error": "Installazione dismessa: il monitor è su " + INDIRIZZO_MONITOR,
                               "dismessa": True, "indirizzo": INDIRIZZO_MONITOR}, 410)
        corpo = PAGINA_DISMESSA.replace("{indirizzo}", INDIRIZZO_MONITOR).encode("utf-8")
        self.send_response(HTTPStatus.GONE)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(corpo)

    def do_GET(self) -> None:
        if _installazione_dismessa():
            return self._risposta_dismessa()
        try:
            return self._do_GET()
        except Exception as exc:
            return self._json(
                {"error": f"{type(exc).__name__}: {_senza_credenziali(exc)}",
                 "hint": "Controlla /api/status per lo stato della configurazione."},
                500,
            )

    def _do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        # Diagnostica: deve rispondere anche quando la configurazione e' incompleta,
        # altrimenti un guasto all'avvio resta invisibile dall'esterno.
        if path == "/api/status":
            return self._handle_status()
        # Il cron esterno si autentica con CRON_SECRET, non con le credenziali dashboard.
        if path == "/api/cron/sync":
            return self._handle_cron_sync()
        # La pagina di accesso deve essere raggiungibile da chi non e' ancora entrato.
        if path == "/login":
            if CONFIG.multi_user and self._session_user() is not None:
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._serve_static("/login.html")
        # L'icona per la schermata Home: iOS la chiede anche senza sessione.
        if path in {"/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"}:
            return self._serve_static("/apple-touch-icon.png")
        if not self._require_auth():
            return

        # La pagina principale e' la nuova interfaccia; /nuova resta valido per
        # chi l'aveva salvato. La pagina classica rimane su /classica, con gli
        # stessi dati e le funzioni di amministrazione.
        if path in {"", "/", "/nuova", "/nuova/"}:
            return self._serve_static("/nuova.html")
        if path in {"/classica", "/classica/"}:
            return self._serve_static("/index.html")

        if path == "/api/contabilita/elenco":
            return self._json({"analisi": DB.elenco_analisi_contabili()})

        if path.startswith("/api/contabilita/lavoro/"):
            stato = LAVORI_CONTABILI.stato(path.rsplit("/", 1)[-1])
            if stato is None:
                return self._json({"error": "Analisi scaduta: riaprila dall'elenco."}, 404)
            return self._json(stato)

        if path.startswith("/api/contabilita/scarica/"):
            pronta = LAVORI_CONTABILI.analisi(path.rsplit("/", 1)[-1])
            if not pronta:
                return self._json({"error": "Analisi scaduta: riaprila dall'elenco e riscarica."}, 404)
            intestazioni, analisi, nome = pronta
            return self._bytes(
                contabilita.file_analizzato(intestazioni, analisi),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                f"{nome.replace(' ', '_')}_analizzato.xlsx",
            )

        if path == "/api/novita":
            dal = (parse_qs(parsed.query).get("dal") or [""])[0]
            return self._json(DB.novita_dal(dal or None))

        if path == "/api/oggi":
            return self._json(DB.riepilogo_oggi())

        if path == "/api/me":
            user = self._session_user()
            return self._json({
                "authenticated": True,
                "multi_user": CONFIG.multi_user,
                "user": user.public() if user else None,
            })
        if path == "/api/dashboard":
            qs = parse_qs(parsed.query)
            include_closed = (qs.get("include_closed", ["false"])[0].lower() == "true")
            payload = DB.dashboard(include_closed=include_closed)
            payload["sync_running"] = ENGINE.running
            payload["config"] = self._safe_config()
            return self._json(payload)

        if path == "/api/stocks":
            return self._json(DB.stock_history())

        if path == "/api/analisi":
            # Calcolate solo quando qualcuno apre il pannello: prima pesavano
            # su ogni caricamento della dashboard, cioe' ogni trenta secondi
            # per ogni scheda aperta.
            return self._json({"mese": DB.confronto_mensile(), "serie": DB.serie_giornaliera()})

        if path.startswith("/api/stock-case/"):
            try:
                case_id = int(path[len("/api/stock-case/"):].strip("/"))
            except ValueError:
                return self._json({"error": "ID giacenza non valido"}, 400)
            item = DB.stock_case_detail(case_id)
            if not item:
                return self._json({"error": "Giacenza non trovata"}, 404)
            return self._json(item)

        if path.startswith("/api/shipment/"):
            tracking = unquote(path[len("/api/shipment/"):])
            item = DB.get_shipment(tracking)
            if not item:
                return self._json({"error": "Spedizione non trovata"}, 404)
            item["links"] = self._links(item)
            return self._json(item)

        if path == "/api/inconsistencies":
            # Niente riconciliazione qui: la fa gia' la sincronizzazione su ogni
            # spedizione che tocca, e ogni azione operatore sulla propria. Rifarla
            # per tutte a ogni apertura di pagina significa migliaia di query verso
            # il database: in locale su SQLite non si notava, in rete la pagina non
            # arrivava mai a caricarsi.
            return self._json({"items": DB.list_inconsistencies(active_only=True)})

        if path == "/api/inconsistencies/export.xlsx":
            items = DB.list_inconsistencies(active_only=True)
            headers = [
                "Priorita", "Codice incongruenza", "Ordine", "Tracking GLS", "Cliente", "Telefono",
                "Problema", "Dettaglio", "Azione consigliata", "Stato GLS", "Ultimo evento GLS",
                "Ultima attivita operatore", "Operatore", "Data attivita", "Rilevata il"
            ]
            rows = [[
                "MASSIMA", x.get("issue_code") or "", x.get("order_name") or "", x.get("tracking_number") or "",
                x.get("customer_name") or "", x.get("customer_phone") or "", x.get("title") or "",
                x.get("detail") or "", x.get("suggested_action") or "", x.get("gls_status") or x.get("gls_note") or "",
                x.get("gls_event_at") or "", x.get("last_operator_action") or "", x.get("last_operator_name") or "",
                x.get("last_operator_action_at") or "", x.get("detected_at") or ""
            ] for x in items]
            raw = build_xlsx(headers, rows, "Incongruenze GLS")
            return self._bytes(
                raw,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "GLS_incongruenze.xlsx",
            )

        if path == "/api/rules":
            rules = json.loads(CONFIG.rules_path.read_text(encoding="utf-8"))
            return self._json({"rules": rules.get("rules", []), "overrides": DB.list_overrides()})

        if path == "/api/config":
            return self._json(self._safe_config())

        if path == "/api/health":
            return self._json({"ok": True, "sync_running": ENGINE.running, "last_sync": DB.latest_sync()})

        if path == "/api/sync/progress":
            if CONFIG.serverless:
                return self._json(self._progress_from_db())
            return self._json(ENGINE.get_progress())

        if path == "/api/diagnostics":
            result = {
                "shopify": {"configured": CONFIG.shopify_configured},
                "gls": {"tracking_configured": CONFIG.gls_tracking_configured, "list_configured": CONFIG.gls_list_configured},
            }
            if CONFIG.shopify_configured and not CONFIG.mock_mode:
                try:
                    token = ENGINE.shopify.get_token()
                    result["shopify"]["auth_ok"] = bool(token)
                except Exception as exc:
                    result["shopify"]["auth_ok"] = False
                    result["shopify"]["error"] = str(exc)
            if CONFIG.gls_list_configured and not CONFIG.mock_mode:
                try:
                    gls_diag = ENGINE.gls.diagnostics()
                    result["gls"].update(gls_diag)
                except Exception as exc:
                    result["gls"]["list_sped_ok"] = False
                    result["gls"]["error"] = str(exc)
            # ?tracking=NI... interroga GLS in diretta: serve a capire se un evento
            # che si vede sul sito GLS manca perche' l'endpoint non lo restituisce
            # o perche' il monitor non lo ha ancora raccolto.
            tracking = (parse_qs(parsed.query).get("tracking") or [""])[0].strip()
            if tracking and not CONFIG.mock_mode:
                try:
                    tracciato = ENGINE.gls.track(tracking)
                    eventi = tracciato.get("events") or []
                    result["tracking"] = {
                        "numero": tracking,
                        "fonte": tracciato.get("tracking_source"),
                        # Se siamo finiti sul fallback pubblico c'e' un motivo, e
                        # quel motivo spiega perche' mancano eventi che sul sito
                        # GLS si vedono: il canale ufficiale non ha risposto.
                        "motivo_fallback": _senza_credenziali(tracciato.get("xml_fallback_reason") or ""),
                        "eventi_totali": len(eventi),
                        "eventi": [
                            {k: e.get(k) for k in ("event_at", "code", "state", "note", "location")}
                            for e in eventi[-8:]
                        ],
                    }
                except Exception as exc:
                    result["tracking"] = {"numero": tracking, "errore": _senza_credenziali(exc)}
            return self._json(result)

        return self._serve_static(path)

    def do_POST(self) -> None:
        if _installazione_dismessa():
            return self._risposta_dismessa()
        try:
            return self._do_POST()
        except Exception as exc:
            return self._json(
                {"error": f"{type(exc).__name__}: {_senza_credenziali(exc)}",
                 "hint": "Controlla /api/status per lo stato della configurazione."},
                500,
            )

    def _do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/login":
            return self._handle_login()
        if path == "/api/logout":
            return self._handle_logout()

        if not self._require_auth():
            return
        try:
            if path == "/api/open-incognito":
                body = self._read_json()
                tracking = str(body.get("tracking") or "").strip()
                if not tracking:
                    return self._json({"error": "Tracking obbligatorio"}, 400)
                url = "https://gls-group.com/IT/it/servizi-online/ricerca-spedizioni?match=" + quote(tracking) + "&type=NAT"
                if sys.platform != "darwin":
                    return self._json({"error": "Apertura incognito automatica disponibile nella build Mac"}, 400)
                try:
                    subprocess.Popen(
                        ["open", "-na", "Google Chrome", "--args", "--incognito", url],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except Exception as exc:
                    return self._json({"error": f"Impossibile aprire Chrome in incognito: {exc}"}, 500)
                return self._json({"ok": True, "url": url})

            if path == "/api/assistente":
                # Risposta in linguaggio naturale calcolata dal database: il
                # testo e' solo la cornice, i numeri arrivano da una query.
                body = self._read_json()
                domanda = str(body.get("domanda") or "")
                storia = body.get("storia") if isinstance(body.get("storia"), list) else []
                return self._json(ASSISTENTE.rispondi(domanda, storia=storia))

            if path == "/api/maintenance/reclassify":
                # Riapplica le regole correnti allo storico. Serve dopo un
                # cambio di regole: gli eventi conservano la classificazione
                # del momento in cui sono stati letti.
                result = ENGINE.reclassify_history()
                return self._json(result)

            if path == "/api/maintenance/ripristina-lavorazioni":
                # Recupera le pratiche che il sistema aveva riportato a DA
                # VERIFICARE cancellando il lavoro dell'operatore.
                ripristinate = DB.ripristina_lavorazioni_annullate()
                ricalcolate = DB.ricalcola_ultima_attivita()
                concluse = DB.concludi_pratiche_chiuse_senza_eventi()
                annullate = DB.chiudi_ordini_annullati()
                doppie = DB.unisci_giacenze_doppie()
                return self._json({"ok": True, "ripristinate": len(ripristinate),
                                   "giacenze_doppie_unite": doppie,
                                   "attivita_ricalcolate": ricalcolate,
                                   "pratiche_concluse": concluse,
                                   "ordini_annullati_chiusi": len(annullate),
                                   "pratiche": ripristinate[:50]})

            if path == "/api/sync":
                if CONFIG.serverless:
                    result = ENGINE.run_sync()
                    if not result.get("ok", True):
                        return self._json({"ok": False, "message": result.get("message", "")}, 409)
                    return self._json({
                        "ok": True,
                        "done": True,
                        "message": "Sincronizzazione completata",
                        "result": result,
                    })
                started = ENGINE.run_sync_async()
                if not started:
                    return self._json({"ok": False, "message": "Sincronizzazione gia in corso"}, 409)
                return self._json({"ok": True, "message": "Sincronizzazione avviata"}, 202)

            if path == "/api/contabilita/carica":
                # Il file del service arriva cosi' com'e', come corpo della
                # richiesta; l'analisi parte in sottofondo e la pagina ne segue
                # l'avanzamento.
                domanda = parse_qs(parsed.query)
                nome = (domanda.get("nome") or ["file.xlsx"])[0][:120]
                operatore = (domanda.get("operatore") or [""])[0][:60]
                contenuto = self._read_bytes(limite=25 * 1024 * 1024)
                if not contenuto:
                    return self._json({"error": "Il file è vuoto."}, 400)
                lavoro = LAVORI_CONTABILI.avvia(_analisi_contabile, nome, contenuto, operatore, None)
                return self._json({"lavoro": lavoro})

            if path.startswith("/api/contabilita/riapri/"):
                analisi_id = int(path.rsplit("/", 1)[-1])
                salvata = DB.analisi_contabile(analisi_id)
                if not salvata:
                    return self._json({"error": "Analisi non trovata"}, 404)
                lavoro = LAVORI_CONTABILI.avvia(_analisi_contabile, salvata["nome_file"], salvata["contenuto"],
                                                salvata.get("caricato_da") or "", analisi_id)
                return self._json({"lavoro": lavoro})

            if path.startswith("/api/contabilita/elimina/"):
                DB.elimina_analisi_contabile(int(path.rsplit("/", 1)[-1]))
                return self._json({"ok": True})

            if path == "/api/stocks/export.xlsx":
                # Come per le spedizioni: le giacenze filtrate a schermo, in ordine.
                body = self._read_json(limite=8 * 1024 * 1024)
                voluti = []
                for valore in body.get("id") if isinstance(body.get("id"), list) else []:
                    try:
                        voluti.append(int(valore))
                    except (TypeError, ValueError):
                        continue
                per_id = {int(c["id"]): c for c in DB.stock_history()["cases"]}
                casi = [per_id[i] for i in dict.fromkeys(voluti) if i in per_id]
                intestazioni, righe = righe_giacenze(casi, self._links)
                nome = "".join(ch for ch in str(body.get("nome") or "giacenze")
                               if ch.isalnum() or ch in "-_")[:60] or "giacenze"
                oggi = datetime.now(ROME).strftime("%Y-%m-%d")
                return self._bytes(
                    build_xlsx(intestazioni, righe, "Storico giacenze"),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    f"GLS_{nome}_{oggi}.xlsx",
                )

            if path == "/api/shipments/export.xlsx":
                # L'elenco viene dalla pagina, cosi' com'e' filtrato e ordinato a
                # schermo: decine di migliaia di tracking stanno in pochi MB.
                body = self._read_json(limite=8 * 1024 * 1024)
                trackings = body.get("tracking") if isinstance(body.get("tracking"), list) else []
                spedizioni = DB.spedizioni_per_export([str(t) for t in trackings])
                intestazioni, righe = righe_spedizioni(spedizioni, self._links)
                nome = "".join(ch for ch in str(body.get("nome") or "spedizioni")
                               if ch.isalnum() or ch in "-_")[:60] or "spedizioni"
                oggi = datetime.now(ROME).strftime("%Y-%m-%d")
                return self._bytes(
                    build_xlsx(intestazioni, righe, "Spedizioni GLS"),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    f"GLS_{nome}_{oggi}.xlsx",
                )

            if path.startswith("/api/shipment/") and path.endswith("/workflow"):
                tracking = unquote(path[len("/api/shipment/"):-len("/workflow")]).strip("/")
                body = self._read_json()
                DB.update_workflow(
                    tracking,
                    str(body.get("workflow_status") or "").upper(),
                    body.get("operator_note"),
                    str(body.get("operator_name") or "").strip(),
                )
                DB.reconcile_inconsistencies(tracking)
                return self._json({"ok": True})

            if path.startswith("/api/shipment/") and path.endswith("/release-stock"):
                tracking = unquote(path[len("/api/shipment/"):-len("/release-stock")]).strip("/")
                body = self._read_json()
                operator_name = str(body.get("operator_name") or "").strip()
                if not operator_name:
                    return self._json({"error": "Nome operatore obbligatorio"}, 400)
                request_data = {
                    key: value for key, value in body.items()
                    if key not in {"operator_name"}
                }
                release_type = str(body.get("release_type") or "")
                release_labels = {
                    "1": "Riconsegna allo stesso indirizzo",
                    "2": "Consegna a un indirizzo diverso",
                    "3": "Rientro al mittente",
                    "4": "Distruzione",
                    "7": "Ritiro del destinatario presso la sede GLS",
                    "8": "Consegna parziale e rientro",
                    "9": "Consegna parziale e distruzione",
                }
                try:
                    result = ENGINE.gls.release_shipment_stock(tracking, body)
                    success = bool(result["success"])
                    result_text = str(result["result"])
                    raw_response = str(result["raw_response"])
                    release_label = result["release_label"]
                except ValueError:
                    raise
                except Exception as exc:
                    success = False
                    result_text = str(exc)
                    raw_response = ""
                    release_label = release_labels.get(release_type, "Istruzione GLS")
                saved = DB.record_gls_release_request(
                    tracking_number=tracking,
                    release_type=release_type,
                    release_label=release_label,
                    operator_name=operator_name,
                    note=str(body.get("note") or ""),
                    request_data=request_data,
                    gls_success=success,
                    gls_result=result_text,
                    gls_raw_response=raw_response,
                )
                DB.reconcile_inconsistencies(tracking)
                status = 200 if success else 409
                return self._json({
                    "ok": success,
                    "message": result_text,
                    "release": saved,
                    "release_label": release_label,
                }, status)

            if path.startswith("/api/shipment/") and path.endswith("/annulla-azione"):
                # Cancella l'ultima operazione registrata da un operatore, per le
                # volte in cui e' stata segnata per errore: la pratica torna a
                # valere per quello che dice lo storico rimasto.
                tracking = unquote(path[len("/api/shipment/"):-len("/annulla-azione")]).strip("/")
                body = self._read_json()
                try:
                    esito = DB.elimina_azione_operatore(tracking, int(body.get("action_id") or 0))
                except (ValueError, TypeError) as exc:
                    return self._json({"error": str(exc)}, 400)
                return self._json({"ok": True, **esito})

            if path.startswith("/api/shipment/") and path.endswith("/action"):
                tracking = unquote(path[len("/api/shipment/"):-len("/action")]).strip("/")
                body = self._read_json()
                action_type = str(body.get("action_type") or "").upper().strip()
                actions = {
                    "CUSTOMER_MESSAGE": ("Messaggio inviato al cliente", "IN_PROGRESS"),
                    "CUSTOMER_CALLED": ("Cliente chiamato", "IN_PROGRESS"),
                    "GLS_CONTACTED": ("GLS contattato", "IN_PROGRESS"),
                    # Gli svincoli si mandano a GLS via API, dal riquadro giacenza:
                    # i due pulsanti che li segnavano soltanto a mano non ci sono
                    # piu'. Chi lo gestisce fuori dal tool lo registra come nota.
                    "STOCK_MANUAL_HANDLED": ("Giacenza gestita esternamente", "IN_PROGRESS"),
                    # Scrivere una nota e' prendere in carico la pratica, esattamente
                    # come contattare il cliente o la sede GLS: era l'unica azione a
                    # lasciare la pratica fra quelle ancora da verificare.
                    "NOTE": ("Nota operativa", "IN_PROGRESS"),
                    "RESOLVED_MANUALLY": ("Pratica risolta manualmente", "RESOLVED"),
                }
                if action_type not in actions:
                    return self._json({"error": "Azione non valida"}, 400)
                label, default_workflow = actions[action_type]
                workflow = str(body.get("workflow_status") or default_workflow or "").upper().strip() or None
                action = DB.add_operator_action(
                    tracking_number=tracking,
                    action_type=action_type,
                    action_label=label,
                    note=str(body.get("note") or ""),
                    operator_name=str(body.get("operator_name") or "").strip(),
                    workflow_status=workflow,
                )
                DB.reconcile_inconsistencies(tracking)
                return self._json({"ok": True, "action": action})

            if path == "/api/classification":
                body = self._read_json()
                code = str(body.get("event_code") or "").strip()
                severity = str(body.get("severity") or "").upper()
                category = str(body.get("category") or "").upper().strip()
                if not code:
                    return self._json({"error": "event_code obbligatorio"}, 400)
                if severity not in {"NORMAL", "INFO", "WATCH", "WARNING", "CRITICAL"}:
                    return self._json({"error": "severity non valida"}, 400)
                if not category:
                    return self._json({"error": "category obbligatoria"}, 400)
                DB.set_override(
                    code,
                    severity,
                    category,
                    str(body.get("recommended_action") or ""),
                    str(body.get("note") or ""),
                )
                return self._json({"ok": True})

            return self._json({"error": "Endpoint non trovato"}, 404)
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        except Exception as exc:
            return self._json({"error": str(exc)}, 500)

    def _serve_static(self, path: str) -> None:
        if path in {"", "/"}:
            path = "/index.html"
        relative = Path(unquote(path.lstrip("/")))
        if ".." in relative.parts:
            self.send_error(403)
            return
        target = (CONFIG.static_dir / relative).resolve()
        try:
            target.relative_to(CONFIG.static_dir.resolve())
        except ValueError:
            self.send_error(403)
            return
        if not target.exists() or not target.is_file():
            self.send_error(404)
            return
        raw = target.read_bytes()
        content_type, _ = mimetypes.guess_type(str(target))
        tipo = (content_type or "application/octet-stream")
        if content_type and content_type.startswith("text/"):
            tipo += "; charset=utf-8"
        self._scrivi(raw, [("Content-Type", tipo), ("Cache-Control", "no-cache")])

    def _handle_status(self) -> None:
        """Stato dell'installazione, senza rivelare alcun segreto.

        Riporta solo se le varie configurazioni sono presenti e se il database
        risponde: serve a capire perche' il monitor non parte, senza dover
        accedere ai log della piattaforma.
        """
        from core.timezones import tzdata_available

        stato: dict = {
            "ok": True,
            "build": _momento_build(),
            "versione": _versione_online(),
            "python": sys.version.split()[0],
            "tzdata": tzdata_available(),
            "serverless": CONFIG.serverless,
            "storage": "postgres" if CONFIG.uses_postgres else "sqlite",
            "assistente": COLLABORATORE.stato(),
            "sincronizzazioni": _durate_sync(),
            "configurato": {
                "database_url": bool(CONFIG.database_url),
                "operatori": len(CONFIG.dashboard_users),
                "shopify": CONFIG.shopify_configured,
                "gls_tracking": CONFIG.gls_tracking_configured,
                "gls_svincoli": CONFIG.gls_list_configured,
                "cron_secret": bool(CONFIG.cron_secret),
                "mock_mode": CONFIG.mock_mode,
            },
        }
        try:
            DB.risolvi()
            stato["database"] = "raggiungibile"
        except Exception as exc:
            stato["ok"] = False
            stato["database"] = "errore"
            stato["database_errore"] = f"{type(exc).__name__}: {_senza_credenziali(exc)}"[:400]

        if CONFIG.auth_required_but_missing:
            stato["ok"] = False
            stato["avviso"] = "Nessun operatore configurato: imposta DASHBOARD_USERS."
        return self._json(stato, 200 if stato["ok"] else 503)

    def _handle_login(self) -> None:
        if not CONFIG.multi_user:
            return self._json({"error": "Accesso per operatori non configurato"}, 400)
        try:
            body = self._read_json()
        except Exception:
            return self._json({"error": "Richiesta non valida"}, 400)

        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        user = auth.authenticate(CONFIG.dashboard_users, username, password)
        if user is None:
            # Nessun dettaglio su cosa fosse sbagliato: eviterebbe di rivelare
            # quali indirizzi esistono.
            return self._json({"error": "Email o password non corretti"}, 401)

        token = auth.create_session(
            user.username,
            CONFIG.session_secret,
            self._client_ip() if CONFIG.session_bind_ip else "",
        )
        payload = json.dumps({"ok": True, "user": user.public()}, ensure_ascii=False).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        # Senza scadenza esplicita il cookie dura un anno: l'accesso resta
        # valido nel tempo dalla stessa rete.
        self._set_session_cookie(token, CONFIG.session_max_age or 365 * 86400)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle_logout(self) -> None:
        payload = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._set_session_cookie("", 0)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle_cron_sync(self) -> None:
        """Sincronizzazione pianificata, chiamata da un cron esterno."""
        if not (self._cron_authorized() or (not CONFIG.auth_required_but_missing and self._authorized())):
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            result = ENGINE.run_sync()
        except Exception as exc:
            return self._json({"ok": False, "error": str(exc)}, 500)
        return self._json({"ok": bool(result.get("ok", True)), "result": result})

    def _progress_from_db(self) -> dict:
        """Stato ricostruito dall'ultima sincronizzazione registrata.

        In serverless il progresso in memoria non sopravvive alla risposta e ogni
        richiesta puo' finire su un'istanza diversa: la fonte di verita' e' il database.
        """
        last = DB.latest_sync() or {}
        running = str(last.get("status") or "").upper() == "RUNNING"
        # In serverless nessuna sincronizzazione puo' durare piu' del tempo
        # massimo della richiesta: una riga ancora RUNNING oltre quella soglia
        # appartiene a un processo gia' terminato d'autorita'. Segnalarla come
        # attiva farebbe girare all'infinito la barra di avanzamento.
        if running:
            iniziata = _parse_iso(last.get("started_at"))
            limite = max(120, (CONFIG.sync_time_budget_seconds or 60) * 2)
            if iniziata is None or (datetime.now(timezone.utc) - iniziata).total_seconds() > limite:
                running = False
        total = int(last.get("tracking_numbers") or 0)
        success = int(last.get("gls_success") or 0)
        errors = int(last.get("gls_errors") or 0)
        processed = success + errors
        return {
            "running": running,
            "phase": "RUNNING" if running else ("DONE" if last else "IDLE"),
            "label": "Sincronizzazione in corso…" if running else "Pronto",
            "processed": processed,
            "total": total,
            "percent": int(processed * 100 / total) if total else 0,
            "success": success,
            "errors": errors,
            "eta_seconds": None,
            "current_tracking": None,
            "pending_pickup": int(last.get("pending_pickup") or 0),
            "no_event_attention": int(last.get("no_event_attention") or 0),
            "started_at": last.get("started_at"),
            "updated_at": last.get("finished_at") or last.get("started_at"),
        }

    def _safe_config(self) -> dict:
        return {
            "mock_mode": CONFIG.mock_mode,
            "shopify_configured": CONFIG.shopify_configured,
            "gls_tracking_configured": CONFIG.gls_tracking_configured,
            "gls_list_configured": CONFIG.gls_list_configured,
            "gls_release_configured": CONFIG.gls_list_configured and bool(CONFIG.gls_release_endpoint),
            "shopify_shop": CONFIG.shopify_shop if CONFIG.shopify_shop else None,
            "shopify_api_version": CONFIG.shopify_api_version,
            "lookback_days": CONFIG.shopify_lookback_days,
            "sync_interval_minutes": CONFIG.sync_interval_minutes,
            "sync_workers": CONFIG.sync_workers,
            "gls_public_workers": CONFIG.gls_public_workers,
            "gls_retry_attempts": CONFIG.gls_retry_attempts,
            "host": CONFIG.app_host,
            "port": CONFIG.app_port,
            "auth_enabled": CONFIG.dashboard_auth_enabled,
            "serverless": CONFIG.serverless,
            "storage": "postgres" if CONFIG.uses_postgres else "sqlite",
            "native_incognito": sys.platform == "darwin",
            "multi_user": CONFIG.multi_user,
            "current_user": (lambda u: u.public() if u else None)(self._session_user()),
        }

    def _links(self, item: dict) -> dict:
        tracking = item.get("tracking_number") or ""
        # Il link scritto sull'ordine Shopify, quando c'e'; altrimenti la
        # ricerca spedizioni di GLS.
        shopify_tracking = str(item.get("tracking_url") or "").strip()
        gls_url = shopify_tracking if shopify_tracking.lower().startswith(("https://", "http://")) else (
            "https://gls-group.com/IT/it/servizi-online/ricerca-spedizioni"
            f"?match={quote(str(tracking))}&type=NAT"
        )
        shopify_url = None
        customer_url = None
        legacy = item.get("order_legacy_id")
        customer_legacy = item.get("customer_legacy_id")
        if CONFIG.shopify_shop and legacy:
            shopify_url = f"https://admin.shopify.com/store/{CONFIG.shopify_shop}/orders/{legacy}"
        if CONFIG.shopify_shop and customer_legacy:
            customer_url = f"https://admin.shopify.com/store/{CONFIG.shopify_shop}/customers/{customer_legacy}"
        return {"gls": gls_url, "shopify": shopify_url, "shopify_profile": customer_url}


# Applicazione WSGI: e' la forma attesa dal runtime Python di Vercel.
# In locale resta inutilizzata, il server parte da main().
app = make_wsgi_app(AppHandler)
application = app


def main() -> None:
    # In serverless il processo viene congelato dopo ogni risposta: la
    # sincronizzazione periodica la pianifica un cron esterno su /api/cron/sync.
    if CONFIG.auto_sync and not CONFIG.serverless:
        ENGINE.start_background_scheduler()

    server = ThreadingHTTPServer((CONFIG.app_host, CONFIG.app_port), AppHandler)
    # A ogni avvio (cioe' a ogni deploy) lo storico giacenze si rimette in
    # ordine da solo: una procedura per ordine. In sottofondo, per non
    # ritardare la prima pagina.
    def _unisci_giacenze() -> None:
        # Regole cambiate (nuovo deploy): lo storico si rilegge con quelle
        # nuove, cosi' le spedizioni chiuse per errore si riaprono da sole.
        try:
            esito = ENGINE.riclassifica_se_regole_cambiate()
            if esito:
                print(f"Storico riletto con le regole nuove: {esito}")
        except Exception as exc:
            print(f"Rilettura dello storico non riuscita: {_senza_credenziali(exc)}")
        try:
            unite = DB.unisci_giacenze_doppie()
            print(f"Giacenze doppie unite all'avvio: {unite}")
        except Exception as exc:
            print(f"Unione giacenze doppie non riuscita: {_senza_credenziali(exc)}")
    threading.Thread(target=_unisci_giacenze, daemon=True).start()
    print("\nGLS Exception Monitor")
    print(f"Dashboard: http://{CONFIG.app_host}:{CONFIG.app_port}")
    print(f"Modalita: {'DEMO' if CONFIG.mock_mode else 'REALE'}")
    if not CONFIG.mock_mode:
        if not CONFIG.shopify_configured:
            print("ATTENZIONE: Shopify non configurato. Esegui setup.command o compila .env.")
        if not CONFIG.gls_tracking_configured:
            print("ATTENZIONE: GLS non configurato. Esegui setup.command o compila .env.")
    print("Premi Ctrl+C per arrestare.\n")

    def stop_server(signum, frame):
        ENGINE.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, stop_server)
    signal.signal(signal.SIGTERM, stop_server)
    try:
        server.serve_forever()
    finally:
        ENGINE.stop()
        server.server_close()


if __name__ == "__main__":
    main()
