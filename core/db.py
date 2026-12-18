from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .classifier import normalize_text


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


WORKFLOW_ALLOWED = {"NEW", "IN_PROGRESS", "WAITING_CUSTOMER", "WAITING_GLS", "RESOLVED", "IGNORED"}
# Stati in cui un operatore ha la pratica in mano.
IN_LAVORAZIONE = {"IN_PROGRESS", "WAITING_CUSTOMER", "WAITING_GLS"}
# GLS scrive "giacenza" solo per alcune cause, ma quando il collo e' fermo in
# sede lo dice sempre allo stesso modo: chiede istruzioni al mittente. E'
# quella richiesta a distinguere una giacenza da un tentativo che GLS ripete da
# sola ("ritenteremo", "la consegna e' prevista"), dove non c'e' niente da
# svincolare. Riconoscere le parole invece delle categorie fa si' che un testo
# nuovo di GLS venga capito subito, senza aspettare che qualcuno lo classifichi.
MARCATORI_GIACENZA = (
    "programmare la riconsegna",
    "in attesa di istruzioni",
    "istruzioni dal mittente",
    "disponibile per il ritiro",
    "richiesto il ritiro",
)


def apre_giacenza(stato: str | None, nota: str | None = "", categoria: str | None = "") -> bool:
    """Dice se l'evento lascia il collo fermo in sede, in attesa di istruzioni."""
    testo = normalize_text(" ".join(x for x in (stato, nota) if x))
    if any(m in testo for m in MARCATORI_GIACENZA):
        return True
    # Rete di sicurezza: una giacenza dichiarata vale anche se il testo cambia.
    return (categoria or "").upper() == "STORAGE"
# Il collo si sta muovendo verso il cliente: nessun intervento da fare.
CATEGORIE_IN_MOVIMENTO = {"OUT_FOR_DELIVERY", "SCHEDULED", "IN_TRANSIT", "CORRESPONDENT", "SERVICE_AREA"}


def _link_tracking(data: dict[str, Any]) -> str | None:
    """Il link di tracking dell'ordine Shopify, solo se e' un indirizzo web."""
    # Da Shopify arriva sempre (vuoto se l'ordine non ne ha uno); da una riga
    # gia' in archivio puo' essere NULL, cioe' non ancora letto.
    grezzo = data.get("tracking_url_shopify") if "tracking_url_shopify" in data else data.get("tracking_url")
    if grezzo is None:
        return None
    link = str(grezzo).strip()
    return link if link.lower().startswith(("https://", "http://")) else ""


class Database:
    """Memoria del monitor su SQLite (locale) oppure Postgres/Supabase (online).

    Le query restano scritte in dialetto SQLite: quando il backend e' Postgres
    vengono tradotte al volo da core.pgcompat.
    """

    def __init__(self, path: Path | None = None, dsn: str | None = None):
        self.dsn = (dsn or "").strip() or None
        self.path = path
        if self.dsn is None:
            if path is None:
                raise ValueError("Serve un percorso SQLite oppure un DSN Postgres")
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @property
    def is_postgres(self) -> bool:
        return self.dsn is not None

    @contextmanager
    def connect(self):
        if self.dsn is not None:
            from . import pgcompat

            with pgcompat.connection(self.dsn) as conn:
                yield conn
            return

        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS shipments (
                    tracking_number TEXT PRIMARY KEY,
                    order_gid TEXT,
                    order_legacy_id TEXT,
                    order_name TEXT,
                    order_created_at TEXT,
                    fulfillment_created_at TEXT,
                    fulfillment_updated_at TEXT,
                    gls_checked_at TEXT,
                    unread_event_at TEXT,
                    order_cancelled_at TEXT,
                    replaced_by_carrier TEXT,
                    customer_gid TEXT,
                    customer_legacy_id TEXT,
                    customer_name TEXT,
                    customer_email TEXT,
                    customer_phone TEXT,
                    city TEXT,
                    province TEXT,
                    total_amount REAL,
                    currency TEXT,
                    payment_gateways TEXT,
                    is_cod INTEGER NOT NULL DEFAULT 0,
                    shopify_financial_status TEXT,
                    shopify_fulfillment_status TEXT,
                    gls_status TEXT,
                    gls_note TEXT,
                    gls_code TEXT,
                    gls_location TEXT,
                    gls_event_at TEXT,
                    gls_destination_depot TEXT,
                    gls_destination_city TEXT,
                    gls_destination_phone TEXT,
                    severity TEXT NOT NULL DEFAULT 'WATCH',
                    category TEXT NOT NULL DEFAULT 'UNCLASSIFIED',
                    reason TEXT,
                    recommended_action TEXT,
                    workflow_status TEXT NOT NULL DEFAULT 'NEW',
                    workflow_updated_at TEXT,
                    manual_closed_revision INTEGER,
                    tracking_revision INTEGER NOT NULL DEFAULT 0,
                    operator_note TEXT,
                    last_operator_action TEXT,
                    last_operator_action_at TEXT,
                    last_operator_name TEXT,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    last_changed_at TEXT NOT NULL,
                    closed INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'shopify'
                );

                CREATE INDEX IF NOT EXISTS idx_shipments_severity ON shipments(severity);
                CREATE INDEX IF NOT EXISTS idx_shipments_workflow ON shipments(workflow_status);
                CREATE INDEX IF NOT EXISTS idx_shipments_closed ON shipments(closed);
                CREATE INDEX IF NOT EXISTS idx_shipments_event_at ON shipments(gls_event_at);
                CREATE INDEX IF NOT EXISTS idx_shipments_order_created ON shipments(order_created_at);

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tracking_number TEXT NOT NULL,
                    event_hash TEXT NOT NULL UNIQUE,
                    event_at TEXT,
                    code TEXT,
                    state TEXT,
                    note TEXT,
                    location TEXT,
                    severity TEXT,
                    category TEXT,
                    reason TEXT,
                    raw_json TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(tracking_number) REFERENCES shipments(tracking_number) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_events_tracking ON events(tracking_number, event_at DESC);
                CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);

                CREATE TABLE IF NOT EXISTS operator_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tracking_number TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    action_label TEXT NOT NULL,
                    note TEXT,
                    operator_name TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(tracking_number) REFERENCES shipments(tracking_number) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_actions_tracking ON operator_actions(tracking_number, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_actions_created ON operator_actions(created_at DESC);

                CREATE TABLE IF NOT EXISTS stock_cases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tracking_number TEXT NOT NULL,
                    entry_event_hash TEXT NOT NULL UNIQUE,
                    entered_at TEXT,
                    entry_code TEXT,
                    entry_state TEXT,
                    entry_note TEXT,
                    entry_location TEXT,
                    exit_event_hash TEXT,
                    exited_at TEXT,
                    outcome_category TEXT,
                    outcome_state TEXT,
                    outcome_note TEXT,
                    outcome_event_at TEXT,
                    passaggi INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(tracking_number) REFERENCES shipments(tracking_number) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_stock_tracking ON stock_cases(tracking_number, entered_at DESC);
                CREATE INDEX IF NOT EXISTS idx_stock_status ON stock_cases(status, entered_at DESC);

                CREATE TABLE IF NOT EXISTS gls_release_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tracking_number TEXT NOT NULL,
                    stock_case_id INTEGER,
                    release_type TEXT NOT NULL,
                    release_label TEXT NOT NULL,
                    operator_name TEXT,
                    note TEXT,
                    request_json TEXT,
                    gls_success INTEGER NOT NULL DEFAULT 0,
                    gls_result TEXT,
                    gls_raw_response TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(tracking_number) REFERENCES shipments(tracking_number) ON DELETE CASCADE,
                    FOREIGN KEY(stock_case_id) REFERENCES stock_cases(id) ON DELETE SET NULL
                );
                CREATE INDEX IF NOT EXISTS idx_release_tracking ON gls_release_requests(tracking_number, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_release_stock ON gls_release_requests(stock_case_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS inconsistencies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tracking_number TEXT NOT NULL,
                    issue_key TEXT NOT NULL,
                    issue_code TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT,
                    suggested_action TEXT,
                    severity TEXT NOT NULL DEFAULT 'CRITICAL',
                    detected_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    resolved_at TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    context_json TEXT,
                    UNIQUE(tracking_number, issue_key),
                    FOREIGN KEY(tracking_number) REFERENCES shipments(tracking_number) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_incons_active ON inconsistencies(active, last_seen_at DESC);
                CREATE INDEX IF NOT EXISTS idx_incons_tracking ON inconsistencies(tracking_number, active);

                -- Piccole memorie del programma, per esempio quale versione
                -- delle regole e' gia' stata applicata allo storico.
                CREATE TABLE IF NOT EXISTS impostazioni (
                    chiave TEXT PRIMARY KEY,
                    valore TEXT,
                    aggiornato_il TEXT
                );

                CREATE TABLE IF NOT EXISTS code_overrides (
                    event_code TEXT PRIMARY KEY,
                    severity TEXT NOT NULL,
                    category TEXT NOT NULL,
                    recommended_action TEXT,
                    note TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    shopify_orders INTEGER NOT NULL DEFAULT 0,
                    discovered_tracking INTEGER NOT NULL DEFAULT 0,
                    tracking_numbers INTEGER NOT NULL DEFAULT 0,
                    skipped_closed INTEGER NOT NULL DEFAULT 0,
                    carried_open INTEGER NOT NULL DEFAULT 0,
                    gls_success INTEGER NOT NULL DEFAULT 0,
                    gls_errors INTEGER NOT NULL DEFAULT 0,
                    pending_pickup INTEGER NOT NULL DEFAULT 0,
                    no_event_attention INTEGER NOT NULL DEFAULT 0,
                    message TEXT
                );

                CREATE TABLE IF NOT EXISTS sync_errors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sync_id INTEGER NOT NULL,
                    tracking_number TEXT,
                    error_code TEXT NOT NULL,
                    error_title TEXT NOT NULL,
                    error_message TEXT,
                    resolution_hint TEXT,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(sync_id) REFERENCES sync_runs(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_sync_errors_sync ON sync_errors(sync_id, error_code);

                -- Spedizioni dell'altro negozio, che il monitor non segue: le
                -- traccia la contabilita' direttamente su GLS e ne tiene l'esito.
                CREATE TABLE IF NOT EXISTS spedizioni_esterne (
                    numero TEXT PRIMARY KEY,
                    category TEXT,
                    gls_status TEXT,
                    gls_note TEXT,
                    gls_event_at TEXT,
                    giacenze INTEGER NOT NULL DEFAULT 0,
                    is_cod INTEGER,
                    closed INTEGER NOT NULL DEFAULT 0,
                    errore TEXT,
                    aggiornato_il TEXT NOT NULL
                );

                -- Contabilita': il file del service di ogni mese, cosi' com'e'
                -- arrivato, e il riepilogo dell'ultima analisi. Uno per mese.
                CREATE TABLE IF NOT EXISTS analisi_contabili (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mese TEXT NOT NULL UNIQUE,
                    nome_file TEXT NOT NULL,
                    contenuto TEXT NOT NULL,
                    riepilogo TEXT,
                    caricato_da TEXT,
                    caricato_il TEXT NOT NULL,
                    aggiornato_il TEXT NOT NULL
                );
                """
            )
            self._migrate_shipments(conn)
            self._migrate_stock_cases(conn)
            self._migrate_sync_runs(conn)

    @staticmethod
    def _migrate_shipments(conn: Any) -> None:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(shipments)").fetchall()}
        additions = {
            "last_operator_action": "TEXT",
            "last_operator_action_at": "TEXT",
            "last_operator_name": "TEXT",
            "customer_gid": "TEXT",
            "customer_legacy_id": "TEXT",
            "workflow_updated_at": "TEXT",
            "manual_closed_revision": "INTEGER",
            "tracking_revision": "INTEGER NOT NULL DEFAULT 0",
            "fulfillment_created_at": "TEXT",
            "fulfillment_updated_at": "TEXT",
            "gls_checked_at": "TEXT",
            "unread_event_at": "TEXT",
            "order_cancelled_at": "TEXT",
            "replaced_by_carrier": "TEXT",
            "tracking_url": "TEXT",
        }
        for name, decl in additions.items():
            if name not in cols:
                conn.execute(f"ALTER TABLE shipments ADD COLUMN {name} {decl}")

        # v2.7: ogni stato logistico gia esistente vale come prima revisione.
        # Le pratiche che l'operatore aveva gia segnato come chiuse nelle build
        # precedenti vengono considerate risolte sullo stato corrente e non devono
        # continuare a comparire tra le incongruenze storiche.
        conn.execute("UPDATE shipments SET tracking_revision=1 WHERE COALESCE(tracking_revision,0)=0")
        conn.execute(
            """UPDATE shipments
               SET manual_closed_revision=tracking_revision,
                   workflow_updated_at=COALESCE(workflow_updated_at,last_operator_action_at,last_seen_at)
               WHERE workflow_status IN ('RESOLVED','IGNORED')
                 AND manual_closed_revision IS NULL"""
        )
        stamp = utcnow()
        conn.execute(
            """UPDATE inconsistencies
               SET active=0, resolved_at=COALESCE(resolved_at, ?), last_seen_at=?
               WHERE active=1 AND tracking_number IN (
                   SELECT tracking_number FROM shipments WHERE workflow_status IN ('RESOLVED','IGNORED')
               )""",
            (stamp, stamp),
        )

    @staticmethod
    def _migrate_stock_cases(conn: Any) -> None:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(stock_cases)").fetchall()}
        if cols and "outcome_event_at" not in cols:
            conn.execute("ALTER TABLE stock_cases ADD COLUMN outcome_event_at TEXT")
        if cols and "passaggi" not in cols:
            conn.execute("ALTER TABLE stock_cases ADD COLUMN passaggi INTEGER NOT NULL DEFAULT 1")


    @staticmethod
    def _migrate_sync_runs(conn: Any) -> None:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(sync_runs)").fetchall()}
        additions = {
            "discovered_tracking": "INTEGER NOT NULL DEFAULT 0",
            "skipped_closed": "INTEGER NOT NULL DEFAULT 0",
            "carried_open": "INTEGER NOT NULL DEFAULT 0",
            "pending_pickup": "INTEGER NOT NULL DEFAULT 0",
            "no_event_attention": "INTEGER NOT NULL DEFAULT 0",
        }
        for name, decl in additions.items():
            if name not in cols:
                conn.execute(f"ALTER TABLE sync_runs ADD COLUMN {name} {decl}")

    def start_sync(self) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO sync_runs(started_at, status) VALUES(?, 'RUNNING')",
                (utcnow(),),
            )
            return int(cur.lastrowid)

    def finish_sync(
        self,
        sync_id: int,
        status: str,
        *,
        shopify_orders: int = 0,
        discovered_tracking: int = 0,
        tracking_numbers: int = 0,
        skipped_closed: int = 0,
        carried_open: int = 0,
        gls_success: int = 0,
        gls_errors: int = 0,
        pending_pickup: int = 0,
        no_event_attention: int = 0,
        message: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE sync_runs
                SET finished_at=?, status=?, shopify_orders=?, discovered_tracking=?, tracking_numbers=?,
                    skipped_closed=?, carried_open=?, gls_success=?, gls_errors=?, pending_pickup=?,
                    no_event_attention=?, message=?
                WHERE id=?
                """,
                (
                    utcnow(), status, shopify_orders, discovered_tracking, tracking_numbers,
                    skipped_closed, carried_open, gls_success, gls_errors, pending_pickup,
                    no_event_attention, message[:4000], sync_id,
                ),
            )

    def record_sync_error(
        self, sync_id: int, tracking_number: str, *, error_code: str, error_title: str,
        error_message: str, resolution_hint: str, attempts: int = 1,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO sync_errors(
                    sync_id,tracking_number,error_code,error_title,error_message,resolution_hint,attempts,created_at
                ) VALUES(?,?,?,?,?,?,?,?)""",
                (sync_id, tracking_number, error_code, error_title, error_message[:4000],
                 resolution_hint[:2000], max(1, int(attempts or 1)), utcnow()),
            )

    def last_successful_sync_at(self) -> str | None:
        """Inizio dell'ultima sincronizzazione conclusa, anche solo in parte."""
        with self.connect() as conn:
            row = conn.execute(
                """SELECT started_at FROM sync_runs
                   WHERE status IN ('OK','PARTIAL') AND finished_at IS NOT NULL
                   ORDER BY id DESC LIMIT 1"""
            ).fetchone()
            return row["started_at"] if row else None

    def close_stale_syncs(self, older_than_minutes: int = 15) -> int:
        """Chiude le sincronizzazioni rimaste in RUNNING.

        Se il processo viene interrotto a meta' (su serverless capita quando la
        richiesta supera il tempo massimo) la riga resta RUNNING per sempre e
        l'interfaccia continua a mostrare un aggiornamento in corso.
        """
        soglia = (datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes))
        soglia_iso = soglia.isoformat(timespec="milliseconds")
        with self.connect() as conn:
            cur = conn.execute(
                """UPDATE sync_runs SET status='INTERROTTA', finished_at=?,
                   message=COALESCE(message,'Interrotta: tempo massimo della richiesta superato')
                   WHERE status='RUNNING' AND started_at < ?""",
                (utcnow(), soglia_iso),
            )
            return int(cur.rowcount or 0)

    def latest_sync(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
            if not row:
                return None
            result = dict(row)
            # NO_EVENTS non e' un errore tecnico: e' una condizione operativa della spedizione.
            # Versioni precedenti potevano averlo registrato in sync_errors; lo filtriamo qui
            # cosi il banner tecnico mostra solo guasti reali (rete, timeout, 429, parser, ecc.).
            groups = conn.execute(
                """SELECT error_code,error_title,resolution_hint,COUNT(*) AS count,MAX(attempts) AS attempts
                   FROM sync_errors WHERE sync_id=? AND error_code<>'NO_EVENTS'
                   GROUP BY error_code,error_title,resolution_hint
                   ORDER BY count DESC,error_code""",
                (result["id"],),
            ).fetchall()
            samples = conn.execute(
                """SELECT tracking_number,error_code,error_title,error_message,resolution_hint,attempts
                   FROM sync_errors WHERE sync_id=? AND error_code<>'NO_EVENTS'
                   ORDER BY id DESC LIMIT 25""",
                (result["id"],),
            ).fetchall()
            technical_count = conn.execute(
                "SELECT COUNT(*) FROM sync_errors WHERE sync_id=? AND error_code<>'NO_EVENTS'",
                (result["id"],),
            ).fetchone()[0]
            result["gls_errors_reported"] = int(result.get("gls_errors") or 0)
            result["gls_errors"] = int(technical_count or 0)
            result["error_summary"] = [dict(x) for x in groups]
            result["error_samples"] = [dict(x) for x in samples]
            return result

    def durate_sync(self, quante: int = 10) -> list[dict[str, Any]]:
        """Quanto e' durata ogni sincronizzazione recente, in secondi."""
        fuori: list[dict[str, Any]] = []
        with self.connect() as conn:
            righe = conn.execute(
                "SELECT started_at, finished_at, status, tracking_numbers, gls_errors"
                " FROM sync_runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT ?",
                (max(1, quante),),
            ).fetchall()
        for riga in righe:
            inizio, fine = self._parse_dt(riga["started_at"]), self._parse_dt(riga["finished_at"])
            fuori.append({
                "quando": riga["finished_at"],
                "secondi": round((fine - inizio).total_seconds(), 1) if inizio and fine else None,
                "tracking": int(riga["tracking_numbers"] or 0),
                "stato": riga["status"],
            })
        return fuori

    def tracking_state_map(self) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT tracking_number,closed,category,workflow_status,last_seen_at,gls_checked_at FROM shipments"
            ).fetchall()
            return {str(r["tracking_number"]): dict(r) for r in rows}

    def list_open_shipments_for_sync(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                # Prima chi non e' mai stato interrogato (gls_checked_at nullo),
                # poi chi lo e' stato meno di recente: cosi su piu' esecuzioni la
                # copertura arriva a tutte invece di ripassare sempre le stesse.
                "SELECT * FROM shipments WHERE closed=0 "
                "ORDER BY COALESCE(gls_checked_at,'') ASC, COALESCE(gls_event_at,last_seen_at) ASC"
            ).fetchall()
            return [self._shipment_row(dict(r)) for r in rows]

    def impostazione(self, chiave: str) -> str | None:
        with self.connect() as conn:
            riga = conn.execute("SELECT valore FROM impostazioni WHERE chiave=?", (chiave,)).fetchone()
            return riga["valore"] if riga else None

    def salva_impostazione(self, chiave: str, valore: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO impostazioni(chiave, valore, aggiornato_il) VALUES(?,?,?)
                   ON CONFLICT(chiave) DO UPDATE SET valore=excluded.valore, aggiornato_il=excluded.aggiornato_il""",
                (chiave, valore, utcnow()),
            )

    def get_override(self, event_code: str | None) -> dict[str, Any] | None:
        if not event_code:
            return None
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM code_overrides WHERE event_code=?", (event_code,)).fetchone()
            return dict(row) if row else None

    def list_overrides(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM code_overrides ORDER BY event_code").fetchall()
            return [dict(r) for r in rows]

    def set_override(
        self,
        event_code: str,
        severity: str,
        category: str,
        recommended_action: str = "",
        note: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO code_overrides(event_code, severity, category, recommended_action, note, updated_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(event_code) DO UPDATE SET
                  severity=excluded.severity,
                  category=excluded.category,
                  recommended_action=excluded.recommended_action,
                  note=excluded.note,
                  updated_at=excluded.updated_at
                """,
                (event_code, severity, category, recommended_action, note, utcnow()),
            )

    def upsert_shipment(self, data: dict[str, Any]) -> None:
        now = utcnow()
        tracking = data["tracking_number"]
        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT gls_code, gls_status, gls_note, gls_event_at, workflow_status, workflow_updated_at,
                       manual_closed_revision, tracking_revision, operator_note,
                       first_seen_at, last_changed_at, last_operator_action,
                       last_operator_action_at, last_operator_name
                FROM shipments WHERE tracking_number=?
                """,
                (tracking,),
            ).fetchone()
            first_seen = existing["first_seen_at"] if existing else now
            workflow_status = existing["workflow_status"] if existing else data.get("workflow_status", "NEW")
            operator_note = existing["operator_note"] if existing else data.get("operator_note", "")
            changed = True
            if existing:
                changed = (
                    (existing["gls_code"] or "") != (data.get("gls_code") or "")
                    or (existing["gls_status"] or "") != (data.get("gls_status") or "")
                    or (existing["gls_note"] or "") != (data.get("gls_note") or "")
                    or (existing["gls_event_at"] or "") != (data.get("gls_event_at") or "")
                )
            last_changed = now if changed else (existing["last_changed_at"] if existing else now)
            tracking_revision = (int(existing["tracking_revision"] or 0) + (1 if changed else 0)) if existing else 1

            fields = {
                "tracking_number": tracking,
                "order_gid": data.get("order_gid"),
                "order_legacy_id": data.get("order_legacy_id"),
                "order_name": data.get("order_name"),
                "order_created_at": data.get("order_created_at"),
                "fulfillment_created_at": data.get("fulfillment_created_at"),
                "fulfillment_updated_at": data.get("fulfillment_updated_at"),
                "customer_gid": data.get("customer_gid"),
                "customer_legacy_id": data.get("customer_legacy_id"),
                "customer_name": data.get("customer_name"),
                "customer_email": data.get("customer_email"),
                "customer_phone": data.get("customer_phone"),
                "city": data.get("city"),
                "province": data.get("province"),
                "total_amount": data.get("total_amount"),
                "currency": data.get("currency"),
                "payment_gateways": json.dumps(data.get("payment_gateways", []), ensure_ascii=False),
                "is_cod": 1 if data.get("is_cod") else 0,
                "shopify_financial_status": data.get("shopify_financial_status"),
                "shopify_fulfillment_status": data.get("shopify_fulfillment_status"),
                "order_cancelled_at": data.get("order_cancelled_at"),
                "replaced_by_carrier": data.get("replaced_by_carrier"),
                "tracking_url": _link_tracking(data),
                "gls_status": data.get("gls_status"),
                "gls_note": data.get("gls_note"),
                "gls_code": data.get("gls_code"),
                "gls_location": data.get("gls_location"),
                "gls_event_at": data.get("gls_event_at"),
                "gls_destination_depot": data.get("gls_destination_depot"),
                "gls_destination_city": data.get("gls_destination_city"),
                "gls_destination_phone": data.get("gls_destination_phone"),
                "gls_checked_at": data.get("gls_checked_at") or now,
                "severity": data.get("severity", "WATCH"),
                "category": data.get("category", "UNCLASSIFIED"),
                "reason": data.get("reason", ""),
                "recommended_action": data.get("recommended_action", ""),
                "workflow_status": workflow_status,
                "workflow_updated_at": existing["workflow_updated_at"] if existing else data.get("workflow_updated_at"),
                "manual_closed_revision": existing["manual_closed_revision"] if existing else data.get("manual_closed_revision"),
                "tracking_revision": tracking_revision,
                "operator_note": operator_note,
                "last_operator_action": existing["last_operator_action"] if existing else data.get("last_operator_action"),
                "last_operator_action_at": existing["last_operator_action_at"] if existing else data.get("last_operator_action_at"),
                "last_operator_name": existing["last_operator_name"] if existing else data.get("last_operator_name"),
                "first_seen_at": first_seen,
                "last_seen_at": now,
                "last_changed_at": last_changed,
                "closed": 1 if data.get("closed") else 0,
                "source": data.get("source", "shopify"),
            }
            cols = ",".join(fields.keys())
            placeholders = ",".join("?" for _ in fields)
            protected = {
                "tracking_number", "first_seen_at", "workflow_status", "workflow_updated_at",
                "manual_closed_revision", "operator_note",
                "last_operator_action", "last_operator_action_at", "last_operator_name",
            }
            updates = ",".join(
                "tracking_url=COALESCE(excluded.tracking_url, shipments.tracking_url)" if k == "tracking_url"
                else f"{k}=excluded.{k}"
                for k in fields if k not in protected
            )
            conn.execute(
                f"INSERT INTO shipments({cols}) VALUES({placeholders}) "
                f"ON CONFLICT(tracking_number) DO UPDATE SET {updates}",
                tuple(fields.values()),
            )

    # Dati di provenienza Shopify: sono gli unici che un aggiornamento puo'
    # sovrascrivere. Stato GLS, classificazione e lavoro dell'operatore no.
    CAMPI_SHOPIFY_AGGIORNABILI = (
        "order_gid", "order_legacy_id", "order_name", "order_created_at",
        "fulfillment_created_at", "fulfillment_updated_at", "customer_gid",
        "customer_legacy_id", "customer_name", "customer_email", "customer_phone",
        "city", "province", "total_amount", "currency", "payment_gateways",
        "is_cod", "shopify_financial_status", "shopify_fulfillment_status",
        "order_cancelled_at", "replaced_by_carrier", "last_seen_at", "tracking_url",
    )

    @staticmethod
    def _campi_pending(data: dict[str, Any], now: str) -> dict[str, Any]:
        return {
            "tracking_number": str(data.get("tracking_number") or ""),
            "order_gid": data.get("order_gid"),
            "order_legacy_id": data.get("order_legacy_id"),
            "order_name": data.get("order_name"),
            "order_created_at": data.get("order_created_at"),
            "fulfillment_created_at": data.get("fulfillment_created_at"),
            "fulfillment_updated_at": data.get("fulfillment_updated_at"),
            "customer_gid": data.get("customer_gid"),
            "customer_legacy_id": data.get("customer_legacy_id"),
            "customer_name": data.get("customer_name"),
            "customer_email": data.get("customer_email"),
            "customer_phone": data.get("customer_phone"),
            "city": data.get("city"),
            "province": data.get("province"),
            "total_amount": data.get("total_amount"),
            "currency": data.get("currency"),
            "payment_gateways": json.dumps(data.get("payment_gateways", []), ensure_ascii=False),
            "is_cod": 1 if data.get("is_cod") else 0,
            "shopify_financial_status": data.get("shopify_financial_status"),
            "shopify_fulfillment_status": data.get("shopify_fulfillment_status"),
            "order_cancelled_at": data.get("order_cancelled_at"),
            "replaced_by_carrier": data.get("replaced_by_carrier"),
            "tracking_url": _link_tracking(data),
            "gls_status": "In attesa di controllo GLS",
            "gls_note": "Spedizione rilevata su Shopify; il tracking GLS verra' interrogato alla prossima sincronizzazione.",
            "severity": "INFO",
            "category": "PENDING_CHECK",
            "reason": "Non ancora interrogata a GLS",
            "recommended_action": "Nessuna azione: in coda per il controllo automatico.",
            "workflow_status": "NEW",
            "first_seen_at": now,
            "last_seen_at": now,
            "last_changed_at": now,
            "closed": 0,
            "source": data.get("source", "shopify"),
        }

    def register_pending_shipments(self, items: list[dict[str, Any]]) -> int:
        """Registra le spedizioni viste su Shopify ma non ancora interrogate a GLS.

        Senza questo passaggio le spedizioni rinviate per mancanza di tempo
        andrebbero perse: non essendo nel database non verrebbero riprese, e la
        ricerca incrementale su Shopify non le ritroverebbe piu'. Sono proprio le
        piu' vecchie, cioe' quelle dove stanno giacenze e mancate consegne.

        Su una spedizione gia' nota si aggiornano solo i dati Shopify: stato GLS,
        classificazione e lavoro dell'operatore restano intatti. `gls_checked_at`
        resta vuoto finche' non arriva la prima interrogazione vera, ed e' quello
        che manda la spedizione in cima alla coda del prossimo giro.
        """
        if not items:
            return 0
        now = utcnow()
        aggiornamenti = ",".join(
            "tracking_url=COALESCE(excluded.tracking_url, shipments.tracking_url)" if k == "tracking_url"
            else f"{k}=excluded.{k}"
            for k in self.CAMPI_SHOPIFY_AGGIORNABILI
        )
        scritte = 0
        with self.connect() as conn:
            for data in items:
                campi = self._campi_pending(data, now)
                if not campi["tracking_number"]:
                    continue
                colonne = ",".join(campi)
                segnaposto = ",".join("?" for _ in campi)
                conn.execute(
                    f"INSERT INTO shipments({colonne}) VALUES({segnaposto}) "
                    f"ON CONFLICT(tracking_number) DO UPDATE SET {aggiornamenti}",
                    tuple(campi.values()),
                )
                scritte += 1
        return scritte

    def insert_event(self, event: dict[str, Any]) -> bool:
        # DO NOTHING invece di intercettare l'errore di integrita': su Postgres
        # una violazione di vincolo aborta l'intera transazione.
        with self.connect() as conn:
            # Lo stesso evento letto dal canale pubblico e da quello ufficiale ha
            # due impronte diverse, perche' il pubblico non espone il codice GLS.
            # Se ritroviamo il gemello senza codice lo completiamo invece di
            # affiancargli un duplicato nello storico.
            if (event.get("code") or "").strip():
                gemello = conn.execute(
                    "SELECT id FROM events WHERE tracking_number=? AND event_at=? AND state=?"
                    " AND COALESCE(code,'')='' LIMIT 1",
                    (event["tracking_number"], event.get("event_at"), event.get("state")),
                ).fetchone()
                if gemello:
                    completo = conn.execute(
                        "SELECT id FROM events WHERE event_hash=? LIMIT 1",
                        (event["event_hash"],),
                    ).fetchone()
                    if completo:
                        # La versione con codice c'e' gia': il gemello povero e'
                        # solo un doppione da togliere. Riscriverlo con la stessa
                        # impronta violerebbe il vincolo e farebbe fallire l'intero
                        # salvataggio della spedizione.
                        conn.execute("DELETE FROM events WHERE id=?", (gemello["id"],))
                    else:
                        conn.execute(
                            "UPDATE events SET event_hash=?,code=?,note=?,location=?,"
                            "severity=?,category=?,reason=? WHERE id=?",
                            (event["event_hash"], event.get("code"), event.get("note"),
                             event.get("location"), event.get("severity"), event.get("category"),
                             event.get("reason"), gemello["id"]),
                        )
                    return False
            cur = conn.execute(
                """
                INSERT INTO events(
                  tracking_number,event_hash,event_at,code,state,note,location,
                  severity,category,reason,raw_json,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(event_hash) DO NOTHING
                """,
                (
                    event["tracking_number"], event["event_hash"], event.get("event_at"),
                    event.get("code"), event.get("state"), event.get("note"), event.get("location"),
                    event.get("severity"), event.get("category"), event.get("reason"),
                    json.dumps(event.get("raw", {}), ensure_ascii=False), utcnow(),
                ),
            )
            return bool(cur.rowcount)

    def update_workflow(
        self,
        tracking_number: str,
        workflow_status: str,
        operator_note: str | None = None,
        operator_name: str = "",
    ) -> None:
        if workflow_status not in WORKFLOW_ALLOWED:
            raise ValueError("workflow_status non valido")
        with self.connect() as conn:
            current = conn.execute(
                "SELECT workflow_status, operator_note, tracking_revision FROM shipments WHERE tracking_number=?",
                (tracking_number,),
            ).fetchone()
            if not current:
                raise ValueError("Spedizione non trovata")
            now = utcnow()
            is_closed_workflow = workflow_status in {"RESOLVED", "IGNORED"}
            manual_closed_revision = int(current["tracking_revision"] or 0) if is_closed_workflow else None
            if operator_note is None:
                conn.execute(
                    """UPDATE shipments
                       SET workflow_status=?, workflow_updated_at=?, manual_closed_revision=?
                       WHERE tracking_number=?""",
                    (workflow_status, now, manual_closed_revision, tracking_number),
                )
            else:
                conn.execute(
                    """UPDATE shipments
                       SET workflow_status=?, workflow_updated_at=?, manual_closed_revision=?, operator_note=?
                       WHERE tracking_number=?""",
                    (workflow_status, now, manual_closed_revision, operator_note[:4000], tracking_number),
                )
            if is_closed_workflow:
                conn.execute(
                    """UPDATE inconsistencies
                       SET active=0, resolved_at=?, last_seen_at=?
                       WHERE tracking_number=? AND active=1""",
                    (now, now, tracking_number),
                )
                # Pratica chiusa: non resta nessuna novita' da leggere.
                conn.execute(
                    "UPDATE shipments SET unread_event_at=NULL WHERE tracking_number=?",
                    (tracking_number,),
                )
                # Su un tracking che GLS non ha mai mosso, la parola dell'operatore
                # e' l'unica conclusione possibile: non arrivera' nessun evento a
                # dichiararla finita, e la spedizione resterebbe fra le attive per
                # sempre. Dove invece il collo viaggia davvero, resta attiva: la
                # pratica e' chiusa da noi, la spedizione no.
                conn.execute(
                    "UPDATE shipments SET closed=1 WHERE tracking_number=? AND gls_event_at IS NULL",
                    (tracking_number,),
                )
            else:
                # Riaprendo la pratica torna attiva anche la spedizione, ma solo
                # se a chiuderla era stata la mano dell'operatore.
                conn.execute(
                    "UPDATE shipments SET closed=0 WHERE tracking_number=? AND gls_event_at IS NULL",
                    (tracking_number,),
                )

            status_changed = current["workflow_status"] != workflow_status
            note_changed = operator_note is not None and (current["operator_note"] or "") != operator_note
            if status_changed or note_changed:
                parts = []
                if status_changed:
                    parts.append(f"Stato pratica: {current['workflow_status']} → {workflow_status}")
                if note_changed:
                    parts.append("Nota pratica aggiornata")
                self._insert_action_conn(
                    conn,
                    tracking_number=tracking_number,
                    action_type="WORKFLOW",
                    action_label=" · ".join(parts),
                    note=(operator_note or "")[:4000] if note_changed else "",
                    operator_name=operator_name,
                )

    def ripristina_lavorazioni_annullate(self) -> list[dict[str, Any]]:
        """Rimette in lavorazione le pratiche che il sistema aveva riportato indietro.

        Finche' il difetto e' stato attivo, ogni nuovo evento grave riscriveva a
        NEW il lavoro dell'operatore. Qui si recupera solo dove la sequenza e'
        inequivocabile: l'ultimo passaggio scelto da una persona porta in
        lavorazione e dopo di lui hanno scritto soltanto righe di sistema.
        """
        ripristinate: list[dict[str, Any]] = []
        with self.connect() as conn:
            candidate = conn.execute(
                "SELECT tracking_number FROM shipments WHERE workflow_status='NEW' AND closed=0"
            ).fetchall()
            for riga in candidate:
                tracking = riga["tracking_number"]
                azioni = conn.execute(
                    """SELECT action_type, action_label, operator_name FROM operator_actions
                       WHERE tracking_number=? ORDER BY created_at DESC, id DESC LIMIT 20""",
                    (tracking,),
                ).fetchall()
                voluto = None
                for azione in azioni:
                    operatore = (azione["operator_name"] or "").strip().lower()
                    etichetta = azione["action_label"] or ""
                    destinazione = re.search(r"Stato pratica:\s*\w+\s*→\s*(\w+)", etichetta)
                    destinazione = destinazione.group(1) if destinazione else ""
                    if operatore in {"", "sistema"}:
                        # Solo i ritorni automatici a NEW si possono scavalcare.
                        if destinazione == "NEW":
                            continue
                        break
                    if azione["action_type"] == "WORKFLOW":
                        # L'operatore ha scelto lui lo stato: si rispetta quello.
                        if destinazione in IN_LAVORAZIONE:
                            voluto = destinazione
                    else:
                        # Una telefonata, un messaggio, uno svincolo: la pratica
                        # era in lavorazione, anche senza un cambio di stato esplicito.
                        voluto = "IN_PROGRESS"
                    break
                if not voluto:
                    continue
                conn.execute(
                    "UPDATE shipments SET workflow_status=?, workflow_updated_at=? WHERE tracking_number=?",
                    (voluto, utcnow(), tracking),
                )
                self._insert_action_conn(
                    conn,
                    tracking_number=tracking,
                    action_type="WORKFLOW",
                    action_label=f"Stato pratica: NEW → {voluto} · ripristino automatico",
                    note="La pratica era stata riportata indietro dal sistema nonostante il lavoro dell'operatore.",
                    operator_name="Sistema",
                )
                ripristinate.append({"tracking_number": tracking, "workflow_status": voluto})
        return ripristinate

    def elimina_azione_operatore(self, tracking_number: str, action_id: int) -> dict[str, Any]:
        """Cancella l'ultima operazione registrata da un operatore.

        Serve per le azioni fatte per errore: tolta quella, la pratica torna a
        valere per quello che dice lo storico rimasto, cioe' l'ultimo stato GLS
        se non resta nessun intervento.
        """
        with self.connect() as conn:
            azione = conn.execute(
                "SELECT * FROM operator_actions WHERE id=? AND tracking_number=?",
                (action_id, tracking_number),
            ).fetchone()
            if not azione:
                raise ValueError("Operazione non trovata")
            # Le righe del sistema non compaiono nello storico e non contano:
            # la croce sta sull'ultima operazione fatta da una persona, anche se
            # dopo di lei il sistema ha scritto un passaggio di stato.
            ultima = conn.execute(
                """SELECT id FROM operator_actions WHERE tracking_number=?
                   AND LOWER(TRIM(COALESCE(operator_name,''))) NOT IN ('', 'sistema')
                   ORDER BY created_at DESC, id DESC LIMIT 1""",
                (tracking_number,),
            ).fetchone()
            if not ultima or int(ultima["id"]) != int(action_id):
                raise ValueError("Si puo' cancellare solo l'ultima operazione registrata da un operatore")

            conn.execute("DELETE FROM operator_actions WHERE id=?", (action_id,))

            # Lo stato della pratica torna a essere quello che dice cio' che resta.
            rimaste = conn.execute(
                """SELECT action_type, action_label, operator_name, note, created_at
                   FROM operator_actions WHERE tracking_number=?
                   ORDER BY created_at DESC, id DESC LIMIT 20""",
                (tracking_number,),
            ).fetchall()
            umane = [a for a in rimaste
                     if (a["operator_name"] or "").strip().lower() not in {"", "sistema"}]
            stato = "NEW"
            if umane:
                prima = umane[0]
                if prima["action_type"] == "WORKFLOW":
                    trovato = re.search(r"Stato pratica:\s*\w+\s*→\s*(\w+)", prima["action_label"] or "")
                    if trovato and trovato.group(1) in WORKFLOW_ALLOWED:
                        stato = trovato.group(1)
                else:
                    stato = "IN_PROGRESS"

            ultima_umana = umane[0] if umane else None
            conn.execute(
                """UPDATE shipments
                   SET workflow_status=?, workflow_updated_at=?,
                       manual_closed_revision=CASE WHEN ? IN ('RESOLVED','IGNORED')
                                                   THEN manual_closed_revision ELSE NULL END,
                       last_operator_action=?, last_operator_action_at=?, last_operator_name=?
                   WHERE tracking_number=?""",
                (stato, utcnow(), stato,
                 ultima_umana["action_label"] if ultima_umana else None,
                 ultima_umana["created_at"] if ultima_umana else None,
                 ultima_umana["operator_name"] if ultima_umana else None,
                 tracking_number),
            )
            return {"workflow_status": stato,
                    "azioni_rimaste": len(rimaste),
                    "eliminata": azione["action_label"]}

    def ricalcola_ultima_attivita(self) -> int:
        """Riporta l'ultima attivita' di ogni pratica all'ultimo intervento umano.

        Finche' anche le righe di sistema aggiornavano quei campi, in elenco
        compariva "Stato pratica: NEW -> IN_PROGRESS - Sistema" al posto di
        quello che aveva fatto davvero un operatore.
        """
        corrette = 0
        with self.connect() as conn:
            righe = conn.execute(
                "SELECT tracking_number, last_operator_name FROM shipments"
                " WHERE LOWER(TRIM(COALESCE(last_operator_name,'')))='sistema'"
            ).fetchall()
            for riga in righe:
                tracking = riga["tracking_number"]
                ultima = conn.execute(
                    """SELECT action_label, operator_name, created_at FROM operator_actions
                       WHERE tracking_number=?
                         AND LOWER(TRIM(COALESCE(operator_name,''))) NOT IN ('', 'sistema')
                       ORDER BY created_at DESC, id DESC LIMIT 1""",
                    (tracking,),
                ).fetchone()
                conn.execute(
                    """UPDATE shipments
                       SET last_operator_action=?, last_operator_action_at=?, last_operator_name=?
                       WHERE tracking_number=?""",
                    (ultima["action_label"] if ultima else None,
                     ultima["created_at"] if ultima else None,
                     ultima["operator_name"] if ultima else None,
                     tracking),
                )
                corrette += 1
        return corrette

    def concludi_pratiche_chiuse_senza_eventi(self) -> int:
        """Porta fuori dalle attive le spedizioni mai mosse e gia' archiviate.

        Sono pratiche che un operatore aveva chiuso quando la chiusura valeva
        solo per il lavoro interno: la spedizione restava contata fra quelle in
        corso pur non avendo nulla da attendere.
        """
        with self.connect() as conn:
            cur = conn.execute(
                """UPDATE shipments SET closed=1
                   WHERE closed=0 AND gls_event_at IS NULL
                     AND workflow_status IN ('RESOLVED','IGNORED')"""
            )
            return int(cur.rowcount or 0)

    def ordini_senza_link_tracking(self, limite: int = 200) -> list[str]:
        """Gli ordini delle spedizioni aperte di cui non si e' ancora letto il link Shopify."""
        with self.connect() as conn:
            righe = conn.execute(
                """SELECT order_gid, MAX(COALESCE(order_created_at,'')) AS quando FROM shipments
                   WHERE closed=0 AND tracking_url IS NULL AND COALESCE(order_gid,'')<>''
                   GROUP BY order_gid ORDER BY quando DESC LIMIT ?""",
                (limite,),
            ).fetchall()
            return [r["order_gid"] for r in righe]

    def salva_link_tracking(self, order_gids: list[str], link: dict[str, str]) -> int:
        """Scrive il link Shopify (anche vuoto: letto, non c'e') sulle spedizioni degli ordini letti."""
        scritte = 0
        with self.connect() as conn:
            for inizio in range(0, len(order_gids), 500):
                blocco = order_gids[inizio:inizio + 500]
                segnaposti = ",".join("?" for _ in blocco)
                righe = conn.execute(
                    f"""SELECT tracking_number FROM shipments
                        WHERE tracking_url IS NULL AND order_gid IN ({segnaposti})""",
                    blocco,
                ).fetchall()
                for r in righe:
                    conn.execute("UPDATE shipments SET tracking_url=? WHERE tracking_number=?",
                                 (link.get(r["tracking_number"], ""), r["tracking_number"]))
                    scritte += 1
        return scritte

    def ordini_da_ricontrollare(self) -> list[str]:
        """Gli ordini delle spedizioni aperte che non hanno mai avuto un evento.

        Sono le uniche che possono essere state sostituite senza che nessuno se
        ne accorga: se il collo ha gia' viaggiato il tracking e' quello giusto.
        """
        with self.connect() as conn:
            righe = conn.execute(
                """SELECT DISTINCT order_gid FROM shipments
                   WHERE closed=0 AND gls_event_at IS NULL
                     AND COALESCE(order_gid,'')<>''"""
            ).fetchall()
            return [r["order_gid"] for r in righe]

    def spedizioni_per_ordine(self, order_gids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Le spedizioni ancora aperte degli ordini indicati, raggruppate per ordine."""
        gids = [g for g in order_gids if g]
        if not gids:
            return {}
        gruppi: dict[str, list[dict[str, Any]]] = {}
        with self.connect() as conn:
            # A blocchi: un elenco di segnaposto troppo lungo fa rifiutare la query.
            for inizio in range(0, len(gids), 400):
                blocco = gids[inizio:inizio + 400]
                segnaposto = ",".join("?" for _ in blocco)
                righe = conn.execute(
                    f"""SELECT tracking_number, order_gid, order_name, gls_event_at, closed
                        FROM shipments WHERE closed=0 AND order_gid IN ({segnaposto})""",
                    tuple(blocco),
                ).fetchall()
                for riga in righe:
                    gruppi.setdefault(riga["order_gid"], []).append(dict(riga))
        return gruppi

    def segna_novita_gls(self, tracking_number: str, event_at: str | None) -> None:
        """Segnala che GLS ha aggiornato una pratica gia' presa in carico.

        Sostituisce il vecchio ritorno forzato a DA VERIFICARE: il lavoro
        dell'operatore resta, ma la notizia non passa inosservata.
        """
        with self.connect() as conn:
            conn.execute(
                "UPDATE shipments SET unread_event_at=? WHERE tracking_number=?",
                (event_at or utcnow(), tracking_number),
            )

    def add_operator_action(
        self,
        tracking_number: str,
        action_type: str,
        action_label: str,
        note: str = "",
        operator_name: str = "",
        workflow_status: str | None = None,
    ) -> dict[str, Any]:
        if workflow_status and workflow_status not in WORKFLOW_ALLOWED:
            raise ValueError("workflow_status non valido")
        with self.connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM shipments WHERE tracking_number=?", (tracking_number,)
            ).fetchone()
            if not exists:
                raise ValueError("Spedizione non trovata")
            action_id = self._insert_action_conn(
                conn,
                tracking_number=tracking_number,
                action_type=action_type[:50],
                action_label=action_label[:200],
                note=note[:4000],
                operator_name=operator_name[:120],
            )
            if workflow_status:
                current = conn.execute(
                    "SELECT tracking_revision FROM shipments WHERE tracking_number=?",
                    (tracking_number,),
                ).fetchone()
                now = utcnow()
                is_closed_workflow = workflow_status in {"RESOLVED", "IGNORED"}
                manual_closed_revision = int(current["tracking_revision"] or 0) if (current and is_closed_workflow) else None
                conn.execute(
                    """UPDATE shipments
                       SET workflow_status=?, workflow_updated_at=?, manual_closed_revision=?
                       WHERE tracking_number=?""",
                    (workflow_status, now, manual_closed_revision, tracking_number),
                )
                if is_closed_workflow:
                    conn.execute(
                        """UPDATE inconsistencies
                           SET active=0, resolved_at=?, last_seen_at=?
                           WHERE tracking_number=? AND active=1""",
                        (now, now, tracking_number),
                    )
            row = conn.execute("SELECT * FROM operator_actions WHERE id=?", (action_id,)).fetchone()
            return dict(row)

    def _insert_action_conn(
        self,
        conn: Any,
        *,
        tracking_number: str,
        action_type: str,
        action_label: str,
        note: str,
        operator_name: str,
    ) -> int:
        now = utcnow()
        cur = conn.execute(
            """
            INSERT INTO operator_actions(
                tracking_number, action_type, action_label, note, operator_name, created_at
            ) VALUES(?,?,?,?,?,?)
            """,
            (tracking_number, action_type, action_label, note, operator_name, now),
        )
        # Le righe scritte dal sistema restano nel registro ma non sono lavoro di
        # nessuno: non valgono come presa visione della novita' GLS e non devono
        # comparire come "ultima attivita'" nella colonna dell'elenco, dove si
        # cerca cosa ha fatto una persona.
        if (operator_name or "").strip().lower() not in {"", "sistema"}:
            conn.execute(
                "UPDATE shipments SET unread_event_at=NULL,"
                " last_operator_action=?, last_operator_action_at=?, last_operator_name=?"
                " WHERE tracking_number=?",
                (action_label, now, operator_name, tracking_number),
            )
        return int(cur.lastrowid)

    def spedizioni_esterne(self, numeri: list[str]) -> dict[str, dict[str, Any]]:
        """Le spedizioni dell'altro negozio gia' tracciate, per numero."""
        fuori: dict[str, dict[str, Any]] = {}
        with self.connect() as conn:
            for inizio in range(0, len(numeri), 500):
                blocco = numeri[inizio:inizio + 500]
                segnaposti = ",".join("?" for _ in blocco)
                for riga in conn.execute(f"SELECT * FROM spedizioni_esterne WHERE numero IN ({segnaposti})", blocco):
                    fuori[riga["numero"]] = dict(riga)
        return fuori

    def salva_spedizione_esterna(self, riga: dict[str, Any]) -> None:
        campi = ["numero", "category", "gls_status", "gls_note", "gls_event_at", "giacenze", "is_cod", "closed",
                 "errore", "aggiornato_il"]
        valori = [riga.get(c) for c in campi]
        valori[campi.index("giacenze")] = int(riga.get("giacenze") or 0)
        valori[campi.index("closed")] = 1 if riga.get("closed") else 0
        cod = riga.get("is_cod")
        valori[campi.index("is_cod")] = None if cod is None else (1 if cod else 0)
        aggiorna = ",".join(f"{c}=excluded.{c}" for c in campi[1:])
        with self.connect() as conn:
            conn.execute(
                f"""INSERT INTO spedizioni_esterne({",".join(campi)}) VALUES({",".join("?" for _ in campi)})
                    ON CONFLICT(numero) DO UPDATE SET {aggiorna}""",
                valori,
            )

    def salva_analisi_contabile(self, mese: str, nome_file: str, contenuto: bytes,
                                riepilogo: dict[str, Any], operatore: str = "") -> int:
        """Salva il file del mese (lo sostituisce se c'era gia') e il suo riepilogo."""
        import base64

        adesso = utcnow()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO analisi_contabili(mese, nome_file, contenuto, riepilogo, caricato_da,
                                                 caricato_il, aggiornato_il)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(mese) DO UPDATE SET nome_file=excluded.nome_file, contenuto=excluded.contenuto,
                       riepilogo=excluded.riepilogo, caricato_da=excluded.caricato_da,
                       caricato_il=excluded.caricato_il, aggiornato_il=excluded.aggiornato_il""",
                (mese, nome_file, base64.b64encode(contenuto).decode("ascii"),
                 json.dumps(riepilogo, ensure_ascii=False), operatore, adesso, adesso),
            )
            return int(conn.execute("SELECT id FROM analisi_contabili WHERE mese=?", (mese,)).fetchone()["id"])

    def aggiorna_riepilogo_contabile(self, analisi_id: int, riepilogo: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE analisi_contabili SET riepilogo=?, aggiornato_il=? WHERE id=?",
                         (json.dumps(riepilogo, ensure_ascii=False), utcnow(), analisi_id))

    def elenco_analisi_contabili(self) -> list[dict[str, Any]]:
        """Le analisi salvate, dal mese piu' recente; senza il file."""
        with self.connect() as conn:
            righe = conn.execute(
                """SELECT id, mese, nome_file, riepilogo, caricato_da, caricato_il, aggiornato_il
                   FROM analisi_contabili ORDER BY mese DESC"""
            ).fetchall()
        fuori = []
        for riga in righe:
            voce = dict(riga)
            try:
                voce["riepilogo"] = json.loads(voce.get("riepilogo") or "{}")
            except ValueError:
                voce["riepilogo"] = {}
            fuori.append(voce)
        return fuori

    def analisi_contabile(self, analisi_id: int) -> dict[str, Any] | None:
        """Una analisi con il file originale (in byte)."""
        import base64

        with self.connect() as conn:
            riga = conn.execute("SELECT * FROM analisi_contabili WHERE id=?", (analisi_id,)).fetchone()
        if not riga:
            return None
        voce = dict(riga)
        voce["contenuto"] = base64.b64decode(voce["contenuto"])
        return voce

    def elimina_analisi_contabile(self, analisi_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM analisi_contabili WHERE id=?", (analisi_id,))

    def spedizioni_per_contabilita(self) -> dict[str, dict[str, Any]]:
        """Tutte le spedizioni seguite, per numero (solo cifre) del tracking.

        Il file del service scrive il numero senza il prefisso ("665108435"),
        il monitor con ("NI665108435"): si confrontano le cifre.
        """
        with self.connect() as conn:
            righe = conn.execute(
                """SELECT s.tracking_number, s.order_name, s.customer_name, s.category, s.gls_status,
                          s.gls_event_at, s.closed, s.is_cod, s.total_amount, s.currency, s.order_cancelled_at,
                          s.workflow_status,
                          COALESCE(g.giacenze, 0) AS giacenze, COALESCE(g.passaggi, 0) AS passaggi,
                          COALESCE(g.aperte, 0) AS giacenza_aperta
                   FROM shipments s
                   LEFT JOIN (
                       SELECT tracking_number, COUNT(*) AS giacenze, SUM(COALESCE(passaggi, 1)) AS passaggi,
                              SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END) AS aperte
                       FROM stock_cases GROUP BY tracking_number
                   ) g ON g.tracking_number=s.tracking_number"""
            ).fetchall()
        fuori: dict[str, dict[str, Any]] = {}
        for riga in righe:
            info = dict(riga)
            info["is_cod"] = bool(info.get("is_cod"))
            cifre = "".join(ch for ch in str(info["tracking_number"]) if ch.isdigit())
            if cifre:
                fuori[cifre] = info
        return fuori

    def spedizioni_per_export(self, trackings: list[str]) -> list[dict[str, Any]]:
        """Le spedizioni indicate, nell'ordine dato, con giacenze e svincoli contati.

        Serve all'esportazione in Excel di quello che l'operatore ha filtrato a
        schermo: l'elenco arriva dalla pagina, i dati freschi dal database.
        """
        voluti = list(dict.fromkeys(str(t).strip() for t in trackings if str(t or "").strip()))
        trovate: dict[str, dict[str, Any]] = {}
        with self.connect() as conn:
            # A blocchi: una IN con migliaia di valori supera i limiti di SQLite.
            for inizio in range(0, len(voluti), 500):
                blocco = voluti[inizio:inizio + 500]
                segnaposti = ",".join("?" for _ in blocco)
                for riga in conn.execute(
                    f"""SELECT s.*,
                               (SELECT COUNT(*) FROM stock_cases sc
                                WHERE sc.tracking_number=s.tracking_number) AS giacenze,
                               (SELECT COUNT(*) FROM gls_release_requests r
                                WHERE r.tracking_number=s.tracking_number AND r.gls_success=1) AS svincoli
                        FROM shipments s WHERE s.tracking_number IN ({segnaposti})""",
                    blocco,
                ).fetchall():
                    item = self._shipment_row(dict(riga))
                    trovate[item["tracking_number"]] = item
        return [trovate[t] for t in voluti if t in trovate]

    def dashboard(self, include_closed: bool = False) -> dict[str, Any]:
        where = "1=1" if include_closed else "s.closed=0"
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.*,
                       COALESCE(ic.inconsistency_count,0) AS inconsistency_count,
                       COALESCE(ic.inconsistency_titles,'') AS inconsistency_titles,
                       COALESCE(gi.open_stock_cases,0) AS open_stock_cases,
                       COALESCE(sv.release_count,0) AS release_count,
                       COALESCE(sv.release_failed_count,0) AS release_failed_count
                FROM shipments s
                LEFT JOIN (
                    SELECT tracking_number, COUNT(*) AS inconsistency_count,
                           GROUP_CONCAT(title, ' | ') AS inconsistency_titles
                    FROM inconsistencies WHERE active=1
                    GROUP BY tracking_number
                ) ic ON ic.tracking_number=s.tracking_number
                -- Giacenze aperte e svincoli inviati: servono in elenco per
                -- distinguere una pratica gia' lavorata da una ancora intatta.
                -- Aggregati una volta sola, non una query per spedizione.
                LEFT JOIN (
                    SELECT tracking_number, COUNT(*) AS open_stock_cases
                    FROM stock_cases WHERE status='OPEN'
                    GROUP BY tracking_number
                ) gi ON gi.tracking_number=s.tracking_number
                LEFT JOIN (
                    SELECT tracking_number,
                           SUM(CASE WHEN gls_success=1 THEN 1 ELSE 0 END) AS release_count,
                           SUM(CASE WHEN gls_success=1 THEN 0 ELSE 1 END) AS release_failed_count
                    FROM gls_release_requests
                    GROUP BY tracking_number
                ) sv ON sv.tracking_number=s.tracking_number
                WHERE {where}
                ORDER BY
                    CASE WHEN COALESCE(ic.inconsistency_count,0)>0 THEN 6
                         WHEN s.severity='CRITICAL' THEN 5 WHEN s.severity='WARNING' THEN 4
                         WHEN s.severity='WATCH' THEN 3 WHEN s.severity='INFO' THEN 2 ELSE 1 END DESC,
                    CASE s.workflow_status WHEN 'NEW' THEN 0 ELSE 1 END ASC,
                    COALESCE(s.gls_event_at,s.last_seen_at) ASC
                """
            ).fetchall()
            shipments = []
            for r in rows:
                item = self._shipment_row(dict(r))
                # Le incongruenze continuano a essere rilevate e conservate, ma non
                # governano piu' la priorita': la gravita' e' quella dell'ultimo
                # stato GLS, che e' cio' che l'operatore legge in elenco.
                item["inconsistency_count"] = int(item.get("inconsistency_count") or 0)
                item["has_inconsistency"] = item["inconsistency_count"] > 0
                item["effective_severity"] = item.get("severity", "WATCH")
                shipments.append(item)
            counts = {s: 0 for s in ["CRITICAL", "WARNING", "WATCH", "INFO", "NORMAL"]}
            workflow: dict[str, int] = {}
            for item in shipments:
                sev = item.get("effective_severity") or item.get("severity")
                counts[sev] = counts.get(sev, 0) + 1
                workflow[item["workflow_status"]] = workflow.get(item["workflow_status"], 0) + 1
            # Stati GLS attraversati da ogni spedizione, per il filtro "e' passata
            # da". Una sola query aggregata invece di una per spedizione, e in
            # elenco viaggiano solo gli indici di un dizionario condiviso: i testi
            # di GLS sono lunghi e si ripetono su centinaia di righe.
            vocabolario: dict[str, int] = {}
            percorsi: dict[str, list[int]] = {}
            for riga in conn.execute(
                "SELECT tracking_number, state FROM events"
                " WHERE COALESCE(state,'')<>'' GROUP BY tracking_number, state"
            ).fetchall():
                testo = (riga["state"] or "").strip()
                if not testo:
                    continue
                indice = vocabolario.setdefault(testo, len(vocabolario))
                percorsi.setdefault(riga["tracking_number"], []).append(indice)
            for item in shipments:
                item["stati_storico"] = percorsi.get(item["tracking_number"], [])

            unknown = sum(1 for x in shipments if x["category"] == "UNCLASSIFIED")
            pending_actions = sum(1 for x in shipments if x.get("last_operator_action") and x["workflow_status"] not in {"RESOLVED", "IGNORED"})
            # Quante sono le concluse, senza spedirne le righe: i contatori dei
            # tab devono essere giusti anche quando l'elenco non le contiene.
            conteggi = {r["category"]: int(r["quante"]) for r in conn.execute(
                "SELECT category, COUNT(*) AS quante FROM shipments WHERE closed=1 GROUP BY category"
            ).fetchall()}
            return {
                "shipments": shipments,
                "chiuse": {
                    "totale": sum(conteggi.values()),
                    "consegnate": conteggi.get("DELIVERED", 0),
                    "rientrate": conteggi.get("RETURN", 0),
                },
                "stati_gls": sorted(vocabolario, key=vocabolario.get),
                "counts": counts,
                "workflow_counts": workflow,
                "unknown_count": unknown,
                "pending_actions": pending_actions,
                "inconsistency_count": sum(1 for x in shipments if x.get("has_inconsistency")),
                "total_active": sum(1 for x in shipments if not x.get("closed")),
                "giacenze_totali": int((conn.execute(
                    "SELECT COUNT(DISTINCT tracking_number) FROM stock_cases").fetchone() or [0])[0] or 0),
                "last_sync": self.latest_sync(),
            }

    def confronto_mensile(self, oggi: Any = None) -> dict[str, Any]:
        """I numeri del mese accanto a quelli dello stesso tratto di mese prima.

        Il paragone e' fra periodi della stessa lunghezza: dal primo del mese a
        oggi, contro dal primo del mese scorso allo stesso giorno. Confrontare
        dieci giorni con un mese intero farebbe sembrare un crollo quello che
        e' soltanto un mese appena cominciato.
        """
        from .timezones import ROME

        oggi = oggi or datetime.now(ROME).date()
        inizio_ora = oggi.replace(day=1)
        fine_mese_prima = inizio_ora - timedelta(days=1)
        inizio_prima = fine_mese_prima.replace(day=1)
        giorni = (oggi - inizio_ora).days
        fine_prima = min(inizio_prima + timedelta(days=giorni), fine_mese_prima)

        def intervallo(conn, sql, da, a):
            riga = conn.execute(sql, (da.isoformat(), a.isoformat())).fetchone()
            return int((riga[0] if riga else 0) or 0)

        per_categoria = (
            "SELECT COUNT(*) FROM shipments"
            " WHERE category=? AND substr(COALESCE(gls_event_at,''),1,10)>=?"
            " AND substr(COALESCE(gls_event_at,''),1,10)<=?"
        )
        giacenze = (
            "SELECT COUNT(*) FROM stock_cases"
            " WHERE substr(COALESCE(entered_at,created_at),1,10)>=?"
            " AND substr(COALESCE(entered_at,created_at),1,10)<=?"
        )
        with self.connect() as conn:
            def categoria(nome, da, a):
                riga = conn.execute(per_categoria, (nome, da.isoformat(), a.isoformat())).fetchone()
                return int((riga[0] if riga else 0) or 0)
            voci = {
                "consegnate": {"ora": categoria("DELIVERED", inizio_ora, oggi),
                               "prima": categoria("DELIVERED", inizio_prima, fine_prima)},
                "giacenze": {"ora": intervallo(conn, giacenze, inizio_ora, oggi),
                             "prima": intervallo(conn, giacenze, inizio_prima, fine_prima)},
                "rientri": {"ora": categoria("RETURN", inizio_ora, oggi),
                            "prima": categoria("RETURN", inizio_prima, fine_prima)},
            }
        return {
            "voci": voci,
            "giorni": giorni + 1,
            "da": inizio_ora.isoformat(),
            "a": oggi.isoformat(),
            "prima_da": inizio_prima.isoformat(),
            "prima_a": fine_prima.isoformat(),
        }

    def serie_giornaliera(self, giorni: int = 30, oggi: Any = None) -> dict[str, Any]:
        """Consegne ed entrate in giacenza, giorno per giorno.

        I giorni senza eventi tornano a zero e non vengono saltati: una linea
        che salta i buchi racconta un andamento che non c'e' stato.
        """
        from .timezones import ROME

        oggi = oggi or datetime.now(ROME).date()
        inizio = oggi - timedelta(days=max(1, giorni) - 1)
        asse = [(inizio + timedelta(days=i)).isoformat() for i in range((oggi - inizio).days + 1)]
        consegnate = {g: 0 for g in asse}
        giacenze = {g: 0 for g in asse}
        with self.connect() as conn:
            for riga in conn.execute(
                "SELECT substr(COALESCE(gls_event_at,''),1,10) AS giorno, COUNT(*) AS quante"
                " FROM shipments WHERE category='DELIVERED'"
                " AND substr(COALESCE(gls_event_at,''),1,10)>=?"
                " AND substr(COALESCE(gls_event_at,''),1,10)<=? GROUP BY 1",
                (inizio.isoformat(), oggi.isoformat()),
            ).fetchall():
                if riga["giorno"] in consegnate:
                    consegnate[riga["giorno"]] = int(riga["quante"] or 0)
            for riga in conn.execute(
                "SELECT substr(COALESCE(entered_at,created_at),1,10) AS giorno, COUNT(*) AS quante"
                " FROM stock_cases WHERE substr(COALESCE(entered_at,created_at),1,10)>=?"
                " AND substr(COALESCE(entered_at,created_at),1,10)<=? GROUP BY 1",
                (inizio.isoformat(), oggi.isoformat()),
            ).fetchall():
                if riga["giorno"] in giacenze:
                    giacenze[riga["giorno"]] = int(riga["quante"] or 0)
        return {
            "giorni": asse,
            "serie": [
                {"nome": "Consegnate", "valori": [consegnate[g] for g in asse]},
                {"nome": "In giacenza", "valori": [giacenze[g] for g in asse]},
            ],
        }

    def chiudi_ordini_annullati(self) -> list[dict[str, Any]]:
        """Chiude le pratiche il cui ordine su Shopify e' stato annullato.

        Se l'ordine non esiste piu', la spedizione non ha piu' uno scopo: il
        collo tornera' indietro da solo e non c'e' niente da decidere. Resta
        in archivio con l'esito che GLS le ha dato - resa al mittente,
        consegnata, o quello che e' - ma esce dalla coda di lavoro.

        Una sola eccezione, e pesa: se il collo e' fermo in giacenza e nessuno
        ha ancora mandato l'istruzione di rientro, la pratica resta visibile.
        E' l'unico caso in cui non fare niente costa: il pacco rimane in sede
        ad accumulare giorni di deposito finche' qualcuno non dice a GLS di
        riportarlo indietro.
        """
        motivo = "Ordine annullato su Shopify: la pratica non ha piu' seguito."
        azione = "Nessun intervento: l'ordine e' stato annullato."
        with self.connect() as conn:
            righe = conn.execute(
                """
                SELECT tracking_number, order_name, category, gls_status
                FROM shipments s
                WHERE s.closed=0 AND COALESCE(s.order_cancelled_at,'')<>''
                  AND NOT EXISTS (
                      SELECT 1 FROM stock_cases sc
                      WHERE sc.tracking_number=s.tracking_number AND sc.status='OPEN'
                        AND NOT EXISTS (
                            SELECT 1 FROM gls_release_requests r
                            WHERE r.stock_case_id=sc.id AND r.gls_success=1
                        )
                  )
                """
            ).fetchall()
            chiuse = [dict(r) for r in righe]
            for riga in chiuse:
                conn.execute(
                    "UPDATE shipments SET closed=1, reason=?, recommended_action=?"
                    " WHERE tracking_number=?",
                    (motivo, azione, riga["tracking_number"]),
                )
        return chiuse

    def novita_dal(self, dal: str | None, limite: int = 50) -> dict[str, Any]:
        """Le pratiche su cui GLS ha scritto qualcosa dopo `dal`.

        Conta il momento in cui il monitor ha ricevuto l'evento, non l'ora
        scritta da GLS: chi torna al lavoro vuole sapere cosa e' arrivato
        mentre era via, anche se GLS lo ha datato a ieri sera. Accanto allo
        stato nuovo c'e' quello che l'operatore aveva visto l'ultima volta,
        cosi' si capisce subito in che direzione si e' mossa la pratica.
        """
        momento = self._parse_dt(dal) if dal else None
        if momento is None:
            momento = datetime.now(timezone.utc) - timedelta(hours=24)
        soglia = momento.astimezone(timezone.utc).isoformat(timespec="milliseconds")
        with self.connect() as conn:
            toccate = conn.execute(
                """SELECT tracking_number, MAX(created_at) AS arrivato
                   FROM events WHERE created_at > ?
                   GROUP BY tracking_number ORDER BY arrivato DESC LIMIT ?""",
                (soglia, max(1, limite)),
            ).fetchall()
            totale = conn.execute(
                "SELECT COUNT(DISTINCT tracking_number) FROM events WHERE created_at > ?", (soglia,)
            ).fetchone()[0]
            voci: list[dict[str, Any]] = []
            for riga in toccate:
                numero = riga["tracking_number"]
                spedizione = conn.execute(
                    """SELECT tracking_number, order_name, customer_name, city, province, category,
                              severity, closed, workflow_status, is_cod
                       FROM shipments WHERE tracking_number=?""",
                    (numero,),
                ).fetchone()
                if not spedizione:
                    continue
                dopo = conn.execute(
                    """SELECT state, note, category, event_at FROM events
                       WHERE tracking_number=? AND created_at > ?
                       ORDER BY COALESCE(event_at, created_at) DESC, id DESC LIMIT 1""",
                    (numero, soglia),
                ).fetchone()
                prima = conn.execute(
                    """SELECT state, category, event_at FROM events
                       WHERE tracking_number=? AND created_at <= ?
                       ORDER BY COALESCE(event_at, created_at) DESC, id DESC LIMIT 1""",
                    (numero, soglia),
                ).fetchone()
                voce = dict(spedizione)
                voce["closed"] = bool(voce.get("closed"))
                voce["is_cod"] = bool(voce.get("is_cod"))
                voce["arrivato"] = riga["arrivato"]
                voce["dopo"] = dict(dopo) if dopo else None
                voce["prima"] = dict(prima) if prima else None
                voci.append(voce)
        return {"dal": soglia, "totale": int(totale or 0), "pratiche": voci}

    def riepilogo_oggi(self, oggi: Any = None) -> dict[str, Any]:
        """Che cosa ha fatto il team oggi, per la coda che si e' svuotata."""
        from .timezones import ROME

        oggi = oggi or datetime.now(ROME).date()
        inizio = datetime(oggi.year, oggi.month, oggi.day, tzinfo=ROME)
        fine = inizio + timedelta(days=1)
        # Azioni e svincoli sono scritti in UTC; gli eventi GLS in ora italiana.
        da = inizio.astimezone(timezone.utc).isoformat(timespec="milliseconds")
        a = fine.astimezone(timezone.utc).isoformat(timespec="milliseconds")
        giorno = oggi.isoformat()
        with self.connect() as conn:
            per_operatore = [
                {"nome": r["nome"], "pratiche": int(r["pratiche"] or 0)}
                for r in conn.execute(
                    """SELECT COALESCE(NULLIF(operator_name,''), 'Senza nome') AS nome,
                              COUNT(DISTINCT tracking_number) AS pratiche
                       FROM operator_actions WHERE created_at >= ? AND created_at < ?
                       GROUP BY 1 ORDER BY pratiche DESC, nome""",
                    (da, a),
                ).fetchall()
            ]
            gestite = conn.execute(
                """SELECT COUNT(DISTINCT tracking_number) FROM operator_actions
                   WHERE created_at >= ? AND created_at < ?""",
                (da, a),
            ).fetchone()[0]
            svincoli = conn.execute(
                """SELECT COUNT(*) AS tutti,
                          SUM(CASE WHEN gls_success=1 THEN 1 ELSE 0 END) AS accettati
                   FROM gls_release_requests WHERE created_at >= ? AND created_at < ?""",
                (da, a),
            ).fetchone()
            consegnate = conn.execute(
                """SELECT COUNT(*) AS tutte,
                          SUM(CASE WHEN EXISTS (SELECT 1 FROM stock_cases sc
                                                WHERE sc.tracking_number=s.tracking_number)
                              THEN 1 ELSE 0 END) AS dopo_giacenza
                   FROM shipments s
                   WHERE s.category='DELIVERED' AND substr(COALESCE(s.gls_event_at,''),1,10)=?""",
                (giorno,),
            ).fetchone()
        return {
            "giorno": giorno,
            "gestite": int(gestite or 0),
            "per_operatore": per_operatore,
            "svincoli": int((svincoli["tutti"] if svincoli else 0) or 0),
            "svincoli_accettati": int((svincoli["accettati"] if svincoli else 0) or 0),
            "consegnate": int((consegnate["tutte"] if consegnate else 0) or 0),
            "consegnate_dopo_giacenza": int((consegnate["dopo_giacenza"] if consegnate else 0) or 0),
        }

    def get_shipment(self, tracking_number: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM shipments WHERE tracking_number=?", (tracking_number,)).fetchone()
            if not row:
                return None
            item = self._shipment_row(dict(row))
            events = conn.execute(
                "SELECT * FROM events WHERE tracking_number=? ORDER BY COALESCE(event_at,created_at) DESC, id DESC",
                (tracking_number,),
            ).fetchall()
            actions = conn.execute(
                "SELECT * FROM operator_actions WHERE tracking_number=? ORDER BY created_at DESC, id DESC",
                (tracking_number,),
            ).fetchall()
            item["events"] = [dict(e) for e in events]
            item["operator_actions"] = [dict(a) for a in actions]
            stock_rows = conn.execute(
                "SELECT * FROM stock_cases WHERE tracking_number=? ORDER BY COALESCE(entered_at,created_at) DESC, id DESC",
                (tracking_number,),
            ).fetchall()
            stock_cases = []
            for sc in stock_rows:
                case = dict(sc)
                rr = conn.execute(
                    "SELECT * FROM gls_release_requests WHERE stock_case_id=? ORDER BY created_at DESC, id DESC",
                    (case["id"],),
                ).fetchall()
                case["release_requests"] = [dict(r) for r in rr]
                stock_cases.append(case)
            item["stock_cases"] = stock_cases
            issues = conn.execute(
                "SELECT * FROM inconsistencies WHERE tracking_number=? ORDER BY active DESC, detected_at DESC, id DESC",
                (tracking_number,),
            ).fetchall()
            item["inconsistencies"] = [dict(i) for i in issues]
            item["has_inconsistency"] = any(bool(i["active"]) for i in issues)
            item["effective_severity"] = "CRITICAL" if item["has_inconsistency"] else item.get("severity", "WATCH")
            return item

    def events_for_reclassification(self) -> list[dict[str, Any]]:
        """Tutti gli eventi con quanto serve per riapplicare le regole."""
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT id, tracking_number, code, state, note, event_at, severity, category
                   FROM events ORDER BY tracking_number,
                   COALESCE(event_at, created_at) ASC, id ASC"""
            ).fetchall()
            return [dict(r) for r in rows]

    def update_event_classifications(self, aggiornamenti: list[dict[str, Any]]) -> int:
        """Riscrive gravita' e categoria degli eventi, in una sola transazione."""
        if not aggiornamenti:
            return 0
        with self.connect() as conn:
            for a in aggiornamenti:
                conn.execute(
                    "UPDATE events SET severity=?, category=?, reason=? WHERE id=?",
                    (a["severity"], a["category"], a.get("reason", ""), a["id"]),
                )
        return len(aggiornamenti)

    def apply_shipment_classification(
        self, tracking_number: str, severity: str, category: str,
        reason: str, recommended_action: str, closed: bool,
        evento: dict[str, Any] | None = None,
    ) -> None:
        """Aggiorna la classificazione di una spedizione senza toccare altro.

        Lavoro dell'operatore, note e stato pratica restano come sono: qui si
        riscrive solo come il monitor legge lo stato GLS.

        Con `evento` si allinea anche il testo mostrato in elenco. Serve quando
        la spedizione viene descritta da un evento che non e' l'ultimo: senza,
        una pratica classificata come rientro continuerebbe a mostrare a
        schermo la scansione successiva, per esempio "disponibile per il
        ritiro", e chi legge non capirebbe perche' e' fra i rientrati.
        """
        campi = ["severity=?", "category=?", "reason=?", "recommended_action=?", "closed=?"]
        valori: list[Any] = [severity, category, reason, recommended_action, 1 if closed else 0]
        if evento:
            campi += ["gls_status=?", "gls_note=?", "gls_event_at=?", "gls_code=?", "gls_location=?"]
            valori += [
                evento.get("state") or "", evento.get("note") or "",
                evento.get("event_at"), evento.get("code") or "",
                evento.get("location") or "",
            ]
        valori.append(tracking_number)
        with self.connect() as conn:
            conn.execute(
                "UPDATE shipments SET " + ", ".join(campi) + " WHERE tracking_number=?",
                tuple(valori),
            )

    def reconcile_stock_cases(self, tracking_number: str) -> None:
        """Build/refresh stock episodes from the persisted GLS event history.

        entry_event_hash makes the operation idempotent. The first movement after the
        giacenza closes the episode, while the latest event before a later giacenza is
        stored as its outcome. This lets the history answer both "quando è uscita" and
        "che fine ha fatto" (for example, eventually delivered).
        """
        exit_categories = {
            "DELIVERED", "OUT_FOR_DELIVERY", "SCHEDULED", "IN_TRANSIT", "RETURN",
            "CORRESPONDENT", "SERVICE_AREA", "LINEHAUL_DELAY", "LABEL_CREATED",
        }
        with self.connect() as conn:
            events = conn.execute(
                """
                SELECT * FROM events WHERE tracking_number=?
                ORDER BY COALESCE(event_at, created_at) ASC, id ASC
                """,
                (tracking_number,),
            ).fetchall()
            if not events:
                return

            episodes: list[dict[str, Any]] = []
            current: dict[str, Any] | None = None
            for row in events:
                e = dict(row)
                category = (e.get("category") or "").upper()
                if apre_giacenza(e.get("state"), e.get("note"), category):
                    # A new STORAGE after a previous confirmed exit is a new episode.
                    if current is None:
                        current = {"entry": e, "first_exit": None, "final": e}
                    elif current.get("first_exit") is not None:
                        episodes.append(current)
                        current = {"entry": e, "first_exit": None, "final": e}
                    else:
                        current["final"] = e
                    continue

                if current is not None:
                    current["final"] = e
                    if current.get("first_exit") is None and category in exit_categories:
                        current["first_exit"] = e

            if current is not None:
                episodes.append(current)

            # Quando GLS rimanda indietro o consegna il collo, ripete il motivo
            # della giacenza ("rifiutata", "in giacenza...") insieme all'esito,
            # nello stesso minuto; quando il cliente passa a ritirarlo in sede
            # scrive "disponibile per il ritiro" pochi minuti prima di
            # "consegnata". Non sono giacenze nuove ma la fine di quella prima:
            # una "giacenza" che si chiude entro un'ora confluisce nella
            # precedente, che ne prende l'esito.
            episodes = self._unisci_giacenze_lampo(episodes)

            # Un esito finale chiude comunque la giacenza, anche se il singolo
            # evento non risulta fra le categorie di uscita. Succede quando un
            # evento e' stato registrato prima che le regole imparassero a
            # riconoscerlo: la classificazione dell'evento e' una fotografia del
            # momento, mentre la categoria della spedizione e' sempre attuale.
            if episodes:
                riga = conn.execute(
                    "SELECT category, gls_status, gls_note, gls_event_at FROM shipments WHERE tracking_number=?",
                    (tracking_number,),
                ).fetchone()
                categoria = (riga["category"] or "").upper() if riga else ""
                ultimo = episodes[-1]
                if categoria in {"DELIVERED", "RETURN"} and ultimo.get("first_exit") is None:
                    uscita = ultimo.get("final") or ultimo["entry"]
                    if uscita is not ultimo["entry"]:
                        ultimo["first_exit"] = uscita
                # E com'e' finita l'ultima giacenza lo dice l'esito della
                # spedizione, non un passaggio intermedio: dopo "rientro al
                # mittente" GLS crea la spedizione di ritorno, e la giacenza
                # restava "da verificare" anche a collo gia' restituito.
                finale = ultimo.get("final") or {}
                if (categoria in {"DELIVERED", "RETURN"} and ultimo.get("first_exit") is not None
                        and (finale.get("category") or "").upper() not in {"DELIVERED", "RETURN"}):
                    ultimo["final"] = {
                        "category": categoria, "state": riga["gls_status"], "note": riga["gls_note"],
                        "event_at": riga["gls_event_at"] or finale.get("event_at"),
                    }

            # Una sola procedura per spedizione: dalla prima entrata in sede
            # all'esito finale. Se il collo torna in sede dopo una riconsegna
            # fallita la procedura continua, non ne nasce un'altra: chi lavora
            # deve vedere una riga per ordine, con il conto dei passaggi.
            if len(episodes) > 1:
                ultimo = episodes[-1]
                episodes = [{
                    "entry": episodes[0]["entry"], "first_exit": ultimo.get("first_exit"),
                    "final": ultimo.get("final"), "passaggi": len(episodes),
                }]

            now = utcnow()
            for ep in episodes:
                entry = ep["entry"]
                first_exit = ep.get("first_exit")
                final_event = ep.get("final") if first_exit else None
                status = "CLOSED" if first_exit else "OPEN"
                conn.execute(
                    """
                    INSERT INTO stock_cases(
                        tracking_number, entry_event_hash, entered_at, entry_code, entry_state,
                        entry_note, entry_location, exit_event_hash, exited_at, outcome_category,
                        outcome_state, outcome_note, outcome_event_at, passaggi, status, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(entry_event_hash) DO UPDATE SET
                        passaggi=excluded.passaggi,
                        exited_at=excluded.exited_at,
                        exit_event_hash=excluded.exit_event_hash,
                        outcome_category=excluded.outcome_category,
                        outcome_state=excluded.outcome_state,
                        outcome_note=excluded.outcome_note,
                        outcome_event_at=excluded.outcome_event_at,
                        status=excluded.status,
                        updated_at=excluded.updated_at
                    """,
                    (
                        tracking_number,
                        entry.get("event_hash"),
                        entry.get("event_at") or entry.get("created_at"),
                        entry.get("code") or "",
                        entry.get("state") or "",
                        entry.get("note") or "",
                        entry.get("location") or "",
                        first_exit.get("event_hash") if first_exit else None,
                        (first_exit.get("event_at") or first_exit.get("created_at")) if first_exit else None,
                        final_event.get("category") if final_event else None,
                        final_event.get("state") if final_event else None,
                        final_event.get("note") if final_event else None,
                        (final_event.get("event_at") or final_event.get("created_at")) if final_event else None,
                        int(ep.get("passaggi") or 1),
                        status,
                        now,
                        now,
                    ),
                )

            # Allargando le cause che aprono una giacenza, un episodio che prima
            # cominciava da "spedizione in giacenza" ora comincia dall'evento che
            # l'ha causata, giorni prima. La riga vecchia resterebbe aperta per
            # sempre e la stessa giacenza risulterebbe contata due volte.
            attuali = [ep["entry"].get("event_hash") for ep in episodes]
            segnaposto = ",".join("?" for _ in attuali) or "NULL"
            orfane = conn.execute(
                f"""SELECT id FROM stock_cases
                    WHERE tracking_number=? AND entry_event_hash NOT IN ({segnaposto})""",
                (tracking_number, *attuali),
            ).fetchall()
            # Succede anche quando lo stesso evento arriva prima dal canale
            # pubblico e poi da quello ufficiale con il codice: l'impronta cambia
            # e la giacenza viene ricostruita. Gli svincoli gia' inviati passano
            # alla giacenza ricostruita, che e' la stessa: tenere la riga vecchia
            # la faceva comparire due volte nello storico.
            ricostruite = [
                (int(r["id"]), self._parse_dt(r["entered_at"]))
                for r in conn.execute(
                    f"""SELECT id, COALESCE(entered_at, created_at) AS entered_at FROM stock_cases
                        WHERE tracking_number=? AND entry_event_hash IN ({segnaposto})""",
                    (tracking_number, *attuali),
                ).fetchall()
            ] if attuali else []
            for orfana in orfane:
                collegata = conn.execute(
                    "SELECT 1 FROM gls_release_requests WHERE stock_case_id=? LIMIT 1",
                    (orfana["id"],),
                ).fetchone()
                destinazione = self._giacenza_che_la_contiene(conn, orfana["id"], ricostruite) if collegata else None
                if collegata and destinazione is not None:
                    conn.execute("UPDATE gls_release_requests SET stock_case_id=? WHERE stock_case_id=?",
                                 (destinazione, orfana["id"]))
                    conn.execute("DELETE FROM stock_cases WHERE id=?", (orfana["id"],))
                elif collegata:
                    # Nessuna giacenza in cui confluire: si chiude, non si
                    # cancella, cosi' lo storico dello svincolo resta leggibile.
                    conn.execute(
                        """UPDATE stock_cases
                           SET status='CLOSED', exited_at=COALESCE(exited_at,?),
                               outcome_state=COALESCE(outcome_state,'Episodio confluito nella giacenza in corso'),
                               updated_at=?
                           WHERE id=?""",
                        (now, now, orfana["id"]),
                    )
                else:
                    conn.execute("DELETE FROM stock_cases WHERE id=?", (orfana["id"],))

    LAMPO = timedelta(hours=1)

    def _unisci_giacenze_lampo(self, episodi: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Fonde nella giacenza precedente quelle che si chiudono entro un'ora."""
        tenuti: list[dict[str, Any]] = []
        for episodio in episodi:
            uscita = episodio.get("first_exit")
            if tenuti and uscita is not None:
                entrata = self._parse_dt(episodio["entry"].get("event_at") or episodio["entry"].get("created_at"))
                fine = self._parse_dt(uscita.get("event_at") or uscita.get("created_at"))
                if entrata and fine and timedelta(0) <= fine - entrata <= self.LAMPO:
                    tenuti[-1]["final"] = episodio.get("final") or uscita
                    continue
            tenuti.append(episodio)
        return tenuti

    def _giacenza_che_la_contiene(self, conn: Any, orfana_id: int,
                                  ricostruite: list[tuple[int, datetime | None]]) -> int | None:
        """La giacenza ricostruita in cui confluisce una riga rimasta orfana.

        E' l'ultima entrata non dopo quella della riga orfana; se l'orfana e'
        piu' vecchia di tutte, la prima.
        """
        if not ricostruite:
            return None
        riga = conn.execute("SELECT COALESCE(entered_at, created_at) AS entered_at FROM stock_cases WHERE id=?",
                            (orfana_id,)).fetchone()
        entrata = self._parse_dt(riga["entered_at"]) if riga else None
        ordinate = sorted(ricostruite, key=lambda x: (x[1] is None, x[1] or datetime.min.replace(tzinfo=timezone.utc)))
        if entrata is None:
            return ordinate[0][0]
        precedenti = [i for i, quando in ordinate if quando is not None and quando <= entrata]
        return precedenti[-1] if precedenti else ordinate[0][0]

    def unisci_giacenze_doppie(self) -> int:
        """Ripulisce lo storico dalle giacenze comparse due volte.

        Tocca solo le spedizioni con una riga rimasta orfana: chiusa come
        "confluita" da una ricostruzione precedente, o con l'evento di entrata
        che non esiste piu' perche' ha cambiato impronta. Restituisce quante
        righe doppie sono sparite.
        """
        with self.connect() as conn:
            prima = int(conn.execute("SELECT COUNT(*) FROM stock_cases").fetchone()[0] or 0)
            sospette = [r["tracking_number"] for r in conn.execute(
                """SELECT DISTINCT sc.tracking_number FROM stock_cases sc
                   JOIN shipments s ON s.tracking_number=sc.tracking_number
                   WHERE sc.outcome_state='Episodio confluito nella giacenza in corso'
                      OR NOT EXISTS (SELECT 1 FROM events e WHERE e.event_hash=sc.entry_event_hash)
                      OR (s.category IN ('DELIVERED','RETURN') AND sc.status='CLOSED'
                          AND COALESCE(sc.outcome_category,'') NOT IN ('DELIVERED','RETURN'))
                   UNION
                   SELECT tracking_number FROM stock_cases GROUP BY tracking_number HAVING COUNT(*) > 1"""
            ).fetchall()]
        for numero in sospette:
            self.reconcile_stock_cases(numero)
        with self.connect() as conn:
            dopo = int(conn.execute("SELECT COUNT(*) FROM stock_cases").fetchone()[0] or 0)
        return max(0, prima - dopo)

    def reconcile_all_stock_cases(self) -> int:
        """Ricostruisce lo storico giacenze di ogni spedizione che ne ha avute."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT tracking_number FROM events WHERE category='STORAGE'"
                " UNION SELECT DISTINCT tracking_number FROM stock_cases"
            ).fetchall()
        for row in rows:
            self.reconcile_stock_cases(row["tracking_number"])
        return len(rows)

    def _current_stock_case_id_conn(self, conn: Any, tracking_number: str) -> int | None:
        row = conn.execute(
            """
            SELECT id FROM stock_cases WHERE tracking_number=?
            ORDER BY CASE status WHEN 'OPEN' THEN 0 ELSE 1 END, COALESCE(entered_at, created_at) DESC, id DESC
            LIMIT 1
            """,
            (tracking_number,),
        ).fetchone()
        return int(row["id"]) if row else None

    def record_gls_release_request(
        self,
        *,
        tracking_number: str,
        release_type: str,
        release_label: str,
        operator_name: str,
        note: str,
        request_data: dict[str, Any],
        gls_success: bool,
        gls_result: str,
        gls_raw_response: str,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM shipments WHERE tracking_number=?", (tracking_number,)
            ).fetchone()
            if not exists:
                raise ValueError("Spedizione non trovata")
            stock_case_id = self._current_stock_case_id_conn(conn, tracking_number)
            now = utcnow()
            cur = conn.execute(
                """
                INSERT INTO gls_release_requests(
                    tracking_number, stock_case_id, release_type, release_label, operator_name,
                    note, request_json, gls_success, gls_result, gls_raw_response, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    tracking_number, stock_case_id, str(release_type), release_label[:200],
                    operator_name[:120], note[:4000],
                    json.dumps(request_data, ensure_ascii=False), int(bool(gls_success)),
                    gls_result[:1000], gls_raw_response[:8000], now,
                ),
            )
            action_label = (
                f"Istruzione GLS inviata: {release_label}" if gls_success
                else f"Tentativo istruzione GLS fallito: {release_label}"
            )
            self._insert_action_conn(
                conn,
                tracking_number=tracking_number,
                action_type="GLS_RELEASE" if gls_success else "GLS_RELEASE_FAILED",
                action_label=action_label,
                note=note[:4000],
                operator_name=operator_name[:120],
            )
            if gls_success:
                conn.execute(
                    "UPDATE shipments SET workflow_status='IN_PROGRESS' WHERE tracking_number=?",
                    (tracking_number,),
                )
            row = conn.execute("SELECT * FROM gls_release_requests WHERE id=?", (cur.lastrowid,)).fetchone()
            return dict(row)


    @staticmethod
    def _parse_dt(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    def reconcile_inconsistencies(self, tracking_number: str) -> list[dict[str, Any]]:
        """Ricalcola le incongruenze operative per una spedizione.

        Le regole confrontano tracking GLS, istruzioni di svincolo e timeline operatore.
        Le incongruenze attive hanno sempre priorita massima e riaprono una pratica chiusa.
        """
        with self.connect() as conn:
            shipment_row = conn.execute(
                "SELECT * FROM shipments WHERE tracking_number=?", (tracking_number,)
            ).fetchone()
            if not shipment_row:
                return []
            shipment = dict(shipment_row)
            events = [dict(r) for r in conn.execute(
                "SELECT * FROM events WHERE tracking_number=? ORDER BY COALESCE(event_at,created_at) ASC, id ASC",
                (tracking_number,),
            ).fetchall()]
            releases = [dict(r) for r in conn.execute(
                "SELECT * FROM gls_release_requests WHERE tracking_number=? ORDER BY created_at ASC, id ASC",
                (tracking_number,),
            ).fetchall()]
            stock_cases = [dict(r) for r in conn.execute(
                "SELECT * FROM stock_cases WHERE tracking_number=? ORDER BY COALESCE(entered_at,created_at) ASC, id ASC",
                (tracking_number,),
            ).fetchall()]

            now = datetime.now(timezone.utc)
            issues: list[dict[str, Any]] = []

            def add(key: str, code: str, title: str, detail: str, action: str, context: dict[str, Any] | None = None):
                issues.append({
                    "issue_key": key,
                    "issue_code": code,
                    "title": title,
                    "detail": detail,
                    "suggested_action": action,
                    "severity": "CRITICAL",
                    "context": context or {},
                })

            current_category = str(shipment.get("category") or "").upper()
            current_state = shipment.get("gls_status") or shipment.get("gls_note") or "Stato GLS non disponibile"
            current_event_at = self._parse_dt(shipment.get("gls_event_at"))
            open_stock = any(str(x.get("status") or "").upper() == "OPEN" for x in stock_cases)

            # Se l'operatore ha marcato la pratica CHIUSA, la sua decisione prevale
            # sulle incongruenze gia note. La pratica puo riaprirsi solo quando GLS
            # produce un nuovo stato/revisione successivo alla chiusura manuale.
            workflow_status = str(shipment.get("workflow_status") or "NEW").upper()
            tracking_revision = int(shipment.get("tracking_revision") or 0)
            manual_closed_revision = shipment.get("manual_closed_revision")
            if workflow_status in {"RESOLVED", "IGNORED"} and manual_closed_revision is not None:
                try:
                    closed_revision = int(manual_closed_revision)
                except (TypeError, ValueError):
                    closed_revision = tracking_revision
                if tracking_revision <= closed_revision:
                    now_s = utcnow()
                    conn.execute(
                        """UPDATE inconsistencies
                           SET active=0, resolved_at=COALESCE(resolved_at, ?), last_seen_at=?
                           WHERE tracking_number=? AND active=1""",
                        (now_s, now_s, tracking_number),
                    )
                    return []

            # Il tracking dice giacenza ma il nostro episodio di giacenza non e' stato ricostruito.
            # Questo non sostituisce un eventuale elenco proprietario GLS delle giacenze gestibili,
            # ma impedisce che una giacenza sparisca dalla gestione del monitor.
            if current_category == "STORAGE" and not open_stock:
                add(
                    "STORAGE_WITHOUT_CASE",
                    "STORAGE_WITHOUT_CASE",
                    "Giacenza rilevata ma non presente nella gestione giacenze",
                    f"Il tracking GLS risulta in giacenza ({current_state}), ma il monitor non trova una giacenza aperta associata.",
                    "Verificare subito sul portale GLS e segnalare alla sede se la giacenza non risulta gestibile.",
                )

            successful = [r for r in releases if int(r.get("gls_success") or 0) == 1]
            failed = [r for r in releases if int(r.get("gls_success") or 0) == 0]

            if failed and current_category == "STORAGE":
                last_failed = failed[-1]
                msg = str(last_failed.get("gls_result") or "")
                low = msg.lower()
                if any(t in low for t in ["giacenz", "non trov", "non presente", "non gest", "svincol"]):
                    add(
                        f"STOCK_NOT_MANAGEABLE:{last_failed['id']}",
                        "STOCK_NOT_MANAGEABLE",
                        "Giacenza non gestibile via API GLS",
                        f"GLS mantiene la spedizione in giacenza ma il tentativo di gestione API non e' stato accettato: {msg or 'risposta non disponibile'}.",
                        "Esportare/segnalare la pratica a GLS per allineare la giacenza e renderla gestibile.",
                        {"release_id": last_failed["id"]},
                    )

            if successful:
                rel = successful[-1]
                rel_dt = self._parse_dt(rel.get("created_at"))
                release_type = str(rel.get("release_type") or "")
                after_events = []
                if rel_dt:
                    for e in events:
                        edt = self._parse_dt(e.get("event_at") or e.get("created_at"))
                        if edt and edt > rel_dt:
                            after_events.append(e)
                after_categories = [str(e.get("category") or "").upper() for e in after_events]

                # L'operatore ha chiesto riconsegna, GLS avvia invece il rientro.
                if release_type in {"1", "2"} and "RETURN" in after_categories:
                    return_event = next((e for e in after_events if str(e.get("category") or "").upper() == "RETURN"), after_events[-1])
                    add(
                        f"REDELIVERY_BECAME_RETURN:{rel['id']}",
                        "REDELIVERY_BECAME_RETURN",
                        "Rientro al mittente non richiesto",
                        f"Il {rel.get('created_at')} l'operatore {rel.get('operator_name') or '—'} ha richiesto “{rel.get('release_label')}”, ma successivamente GLS ha processato la spedizione come rientro al mittente: {return_event.get('state') or return_event.get('note') or 'RETURN'}.",
                        "Contattare GLS con priorita massima e chiedere blocco/ripristino della consegna.",
                        {"release_id": rel["id"], "event_id": return_event.get("id")},
                    )

                # L'operatore ha chiesto rientro, ma GLS consegna al destinatario.
                if release_type == "3" and "DELIVERED" in after_categories:
                    delivered_event = next((e for e in after_events if str(e.get("category") or "").upper() == "DELIVERED"), after_events[-1])
                    add(
                        f"RETURN_BECAME_DELIVERY:{rel['id']}",
                        "RETURN_BECAME_DELIVERY",
                        "Consegna al cliente dopo richiesta di rientro",
                        f"Era stato richiesto il ritorno al mittente, ma GLS ha poi registrato una consegna al destinatario: {delivered_event.get('state') or 'Consegnata'}.",
                        "Verificare immediatamente con GLS e customer care.",
                        {"release_id": rel["id"], "event_id": delivered_event.get("id")},
                    )

                # Svincolo accettato ma nessun nuovo movimento dopo 12 ore e tracking ancora in giacenza.
                if release_type in {"1", "2"} and rel_dt and current_category == "STORAGE" and not after_events:
                    if (now - rel_dt).total_seconds() >= 12 * 3600:
                        add(
                            f"RELEASE_NOT_ACKNOWLEDGED:{rel['id']}",
                            "RELEASE_NOT_ACKNOWLEDGED",
                            "Svincolo non recepito dal tracking GLS",
                            f"Lo svincolo “{rel.get('release_label')}” e' stato accettato dall'API da oltre 12 ore, ma non risulta alcun nuovo evento GLS e la spedizione e' ancora in giacenza.",
                            "Sollecitare la sede GLS e verificare che la disposizione sia stata presa in carico.",
                            {"release_id": rel["id"]},
                        )

                # Data riconsegna superata senza evidenza di nuova consegna/movimento utile.
                if release_type in {"1", "2"}:
                    try:
                        request = json.loads(rel.get("request_json") or "{}")
                    except Exception:
                        request = {}
                    delivery_date = str(request.get("delivery_date") or "").strip()
                    if delivery_date:
                        try:
                            due = datetime.strptime(delivery_date[:10], "%Y-%m-%d").date()
                            today = datetime.now().date()
                            forward_categories = {"OUT_FOR_DELIVERY", "DELIVERED", "SCHEDULED", "IN_TRANSIT", "CORRESPONDENT"}
                            has_forward = any(c in forward_categories for c in after_categories)
                            if today > due and not has_forward:
                                add(
                                    f"REDELIVERY_DATE_MISSED:{rel['id']}",
                                    "REDELIVERY_DATE_MISSED",
                                    "Riconsegna richiesta ma non avviata",
                                    f"La riconsegna era stata richiesta per il {due.strftime('%d/%m/%Y')}, ma non risultano movimenti GLS coerenti successivi allo svincolo.",
                                    "Sollecitare GLS e verificare la disposizione di riconsegna.",
                                    {"release_id": rel["id"], "delivery_date": delivery_date},
                                )
                        except ValueError:
                            pass

            # Anomalia bloccante che resta ferma per almeno 24 ore senza diventare giacenza/finale.
            blocked_categories = {"ADDRESS_ERROR", "ACTION_REQUIRED", "DELIVERY_FAILURE", "REFUSED", "ABSENT", "COD_ISSUE", "DAMAGE_OR_LOSS"}
            if current_category in blocked_categories and current_event_at:
                age_h = (now - current_event_at).total_seconds() / 3600
                if age_h >= 24:
                    add(
                        f"BLOCKED_NO_STOCK:{shipment.get('gls_code') or shipment.get('gls_event_at') or current_category}",
                        "BLOCKED_NO_STOCK",
                        "Anomalia bloccata senza passaggio in giacenza",
                        f"Lo stato “{current_state}” e' fermo da circa {age_h:.0f} ore e non e' seguito da una giacenza gestibile o da un esito finale.",
                        "Segnalare la spedizione a GLS: il tracking richiede intervento ma la pratica non evolve nella gestione giacenze.",
                    )

            active_keys = {i["issue_key"] for i in issues}
            existing = conn.execute(
                "SELECT * FROM inconsistencies WHERE tracking_number=?", (tracking_number,)
            ).fetchall()
            now_s = utcnow()
            for issue in issues:
                conn.execute(
                    """
                    INSERT INTO inconsistencies(
                        tracking_number, issue_key, issue_code, title, detail, suggested_action,
                        severity, detected_at, last_seen_at, active, context_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,1,?)
                    ON CONFLICT(tracking_number,issue_key) DO UPDATE SET
                        issue_code=excluded.issue_code,
                        title=excluded.title,
                        detail=excluded.detail,
                        suggested_action=excluded.suggested_action,
                        severity=excluded.severity,
                        last_seen_at=excluded.last_seen_at,
                        resolved_at=NULL,
                        active=1,
                        context_json=excluded.context_json
                    """,
                    (
                        tracking_number, issue["issue_key"], issue["issue_code"], issue["title"],
                        issue["detail"], issue["suggested_action"], issue["severity"], now_s, now_s,
                        json.dumps(issue.get("context") or {}, ensure_ascii=False),
                    ),
                )
            for row in existing:
                if row["active"] and row["issue_key"] not in active_keys:
                    conn.execute(
                        "UPDATE inconsistencies SET active=0, resolved_at=?, last_seen_at=? WHERE id=?",
                        (now_s, now_s, row["id"]),
                    )

            if issues:
                # Una NUOVA revisione GLS successiva a una chiusura manuale puo riaprire la pratica.
                # Le incongruenze gia note invece restano risolte finche il tracking non cambia.
                conn.execute(
                    """UPDATE shipments
                       SET workflow_status='NEW', workflow_updated_at=?, manual_closed_revision=NULL
                       WHERE tracking_number=? AND workflow_status IN ('RESOLVED','IGNORED')""",
                    (now_s, tracking_number),
                )

            rows = conn.execute(
                "SELECT * FROM inconsistencies WHERE tracking_number=? AND active=1 ORDER BY detected_at ASC, id ASC",
                (tracking_number,),
            ).fetchall()
            return [dict(r) for r in rows]

    def reconcile_all_inconsistencies(self, only_open: bool = True) -> int:
        """Ricontrolla le incongruenze di tutte le spedizioni.

        E' un'operazione pesante: ogni spedizione richiede una decina di query.
        Va usata nelle manutenzioni, non nelle rotte di lettura, dove basta
        `list_inconsistencies`: la sincronizzazione riconcilia gia' ogni
        spedizione che tocca e ogni azione operatore la propria.
        """
        filtro = " WHERE closed=0" if only_open else ""
        with self.connect() as conn:
            rows = conn.execute(f"SELECT tracking_number FROM shipments{filtro}").fetchall()
        for row in rows:
            self.reconcile_inconsistencies(row["tracking_number"])
        return len(rows)

    def list_inconsistencies(self, active_only: bool = True) -> list[dict[str, Any]]:
        where = "i.active=1 AND s.workflow_status NOT IN ('RESOLVED','IGNORED')" if active_only else "1=1"
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT i.*, s.order_name, s.order_created_at, s.customer_name, s.customer_phone,
                       s.city, s.province, s.gls_status, s.gls_note, s.gls_event_at,
                       s.last_operator_action, s.last_operator_action_at, s.last_operator_name,
                       s.workflow_status, s.is_cod
                FROM inconsistencies i
                JOIN shipments s ON s.tracking_number=i.tracking_number
                WHERE {where}
                ORDER BY i.active DESC, i.detected_at DESC, i.id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def stock_history(self) -> dict[str, Any]:
        """Tutte le giacenze con gli svincoli e le azioni che le riguardano.

        Svincoli e azioni si leggono in due query sole e si accoppiano qui.
        Prima se ne facevano due per ogni giacenza: con qualche centinaio di
        pratiche diventavano quasi mille interrogazioni, ripetute a ogni
        aggiornamento della pagina, sullo stesso database su cui sta
        scrivendo la sincronizzazione.
        """
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT sc.*, s.order_name, s.order_created_at, s.customer_name, s.customer_phone,
                       s.customer_email, s.order_legacy_id, s.city, s.province, s.total_amount, s.currency, s.is_cod, s.gls_status,
                       s.gls_note, s.gls_event_at, s.workflow_status, s.last_operator_action,
                       s.last_operator_action_at, s.last_operator_name, s.closed
                FROM stock_cases sc
                JOIN shipments s ON s.tracking_number=sc.tracking_number
                ORDER BY COALESCE(sc.entered_at, sc.created_at) DESC, sc.id DESC
                """
            ).fetchall()
            svincoli: dict[Any, list[dict[str, Any]]] = {}
            for riga in conn.execute(
                "SELECT * FROM gls_release_requests ORDER BY created_at DESC, id DESC"
            ).fetchall():
                svincoli.setdefault(riga["stock_case_id"], []).append(dict(riga))
            azioni: dict[str, list[dict[str, Any]]] = {}
            for riga in conn.execute(
                "SELECT * FROM operator_actions ORDER BY created_at DESC, id DESC"
            ).fetchall():
                azioni.setdefault(riga["tracking_number"], []).append(dict(riga))

            cases: list[dict[str, Any]] = []
            summary = {"total": 0, "open": 0, "handled": 0, "delivered": 0, "returned": 0, "other": 0}
            for item in self._una_procedura_per_spedizione([dict(r) for r in rows]):
                release_list = sorted(
                    (r for i in item["ids"] for r in svincoli.get(i, [])),
                    key=lambda r: str(r.get("created_at") or ""), reverse=True,
                )
                start = item.get("entered_at") or item.get("created_at")
                end = item.get("exited_at")
                # Stessa finestra di prima: dall'entrata in giacenza all'uscita,
                # o fino a oggi se la giacenza e' ancora aperta.
                action_list = [
                    a for a in azioni.get(item["tracking_number"], [])
                    if a["created_at"] >= start and (not end or a["created_at"] <= end)
                ]
                item["release_requests"] = release_list
                item["operator_actions"] = action_list
                item["handled"] = bool(release_list or action_list)
                item["latest_instruction"] = release_list[0] if release_list else None
                item["latest_action"] = action_list[0] if action_list else None
                outcome = (item.get("outcome_category") or "").upper()
                if item.get("status") == "OPEN":
                    item["outcome_label"] = "Ancora in giacenza"
                elif outcome == "DELIVERED":
                    item["outcome_label"] = "Consegnata"
                elif outcome == "RETURN":
                    item["outcome_label"] = "Rientro al mittente"
                elif outcome in {"OUT_FOR_DELIVERY", "SCHEDULED", "IN_TRANSIT", "CORRESPONDENT", "SERVICE_AREA", "LINEHAUL_DELAY"}:
                    item["outcome_label"] = "Ripartita / riconsegna"
                else:
                    item["outcome_label"] = item.get("outcome_state") or "Esito da verificare"

                summary["total"] += 1
                if item.get("status") == "OPEN": summary["open"] += 1
                if item["handled"]: summary["handled"] += 1
                if outcome == "DELIVERED": summary["delivered"] += 1
                elif outcome == "RETURN": summary["returned"] += 1
                elif item.get("status") != "OPEN": summary["other"] += 1
                cases.append(item)
            return {"summary": summary, "cases": cases}

    def _una_procedura_per_spedizione(self, righe: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Fonde le righe della stessa spedizione in una procedura sola.

        La prima entrata apre la procedura, l'ultima riga dice com'e' finita;
        i passaggi in sede si sommano. Ordine: entrata piu' recente in cima.
        """
        gruppi: dict[str, list[dict[str, Any]]] = {}
        for riga in righe:
            gruppi.setdefault(riga["tracking_number"], []).append(riga)
        minimo = datetime.min.replace(tzinfo=timezone.utc)
        procedure = []
        for gruppo in gruppi.values():
            gruppo.sort(key=lambda r: (self._parse_dt(r.get("entered_at") or r.get("created_at")) or minimo, r["id"]))
            prima, ultima = gruppo[0], gruppo[-1]
            item = dict(prima)
            for campo in ("exit_event_hash", "exited_at", "outcome_category", "outcome_state",
                          "outcome_note", "outcome_event_at", "status"):
                item[campo] = ultima.get(campo)
            item["ids"] = [r["id"] for r in gruppo]
            item["passaggi"] = sum(int(r.get("passaggi") or 1) for r in gruppo)
            procedure.append(item)
        procedure.sort(key=lambda r: (self._parse_dt(r.get("entered_at") or r.get("created_at")) or minimo, r["id"]),
                       reverse=True)
        return procedure

    def stock_case_detail(self, case_id: int) -> dict[str, Any] | None:
        data = self.stock_history()
        for item in data["cases"]:
            if int(case_id) in item.get("ids", [item["id"]]):
                tracking = item["tracking_number"]
                with self.connect() as conn:
                    events = conn.execute(
                        """
                        SELECT * FROM events WHERE tracking_number=?
                        AND COALESCE(event_at,created_at) >= ?
                        ORDER BY COALESCE(event_at,created_at) ASC, id ASC
                        """,
                        (tracking, item.get("entered_at") or item.get("created_at")),
                    ).fetchall()
                item["events_after_stock"] = [dict(e) for e in events]
                return item
        return None

    @staticmethod
    def _shipment_row(item: dict[str, Any]) -> dict[str, Any]:
        try:
            item["payment_gateways"] = json.loads(item.get("payment_gateways") or "[]")
        except Exception:
            item["payment_gateways"] = []
        item["is_cod"] = bool(item.get("is_cod"))
        item["closed"] = bool(item.get("closed"))
        return item
