from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any

from .classifier import Classifier
from .db import CATEGORIE_IN_MOVIMENTO, IN_LAVORAZIONE, Database
from .gls import GLSClient
from .shopify import ShopifyClient


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

from .timezones import ROME  # noqa: E402


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def no_events_pickup_state(shipment: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Classifica un tracking GLS senza eventi come attesa fisiologica o anomalia operativa.

    Regola Zuiki:
    - il giorno di creazione del fulfillment: attesa fisiologica di ritiro/presa in carico;
    - fino alle 12:00 del primo giorno lavorativo successivo: ancora fisiologico;
    - oltre tale soglia: va in DA VERIFICARE, perche GLS avrebbe dovuto pubblicare almeno un evento.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(ROME)
    created = _parse_iso(shipment.get("fulfillment_created_at") or shipment.get("order_created_at"))
    if created is None:
        return {
            "pending": False,
            "created_at": None,
            "deadline": None,
            "reason": "Data di creazione spedizione non disponibile",
        }
    created_local = created.astimezone(ROME)
    next_day = created_local.date() + timedelta(days=1)
    while next_day.weekday() >= 5:
        next_day += timedelta(days=1)
    deadline = datetime.combine(next_day, dt_time(hour=12, minute=0), tzinfo=ROME)
    pending = now <= deadline
    return {
        "pending": pending,
        "created_at": created_local.isoformat(timespec="minutes"),
        "deadline": deadline.isoformat(timespec="minutes"),
        "reason": (
            "Tracking appena creato: GLS non ha ancora pubblicato eventi e il collo puo essere ancora in magazzino/in attesa di ritiro."
            if pending else
            "GLS non ha pubblicato alcun evento entro la finestra fisiologica di presa in carico."
        ),
    }


def select_sync_batch(
    targets: list[dict[str, Any]], limit: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Sceglie quante spedizioni interrogare in questa esecuzione.

    Dove la richiesta ha un tempo massimo (deploy serverless) non si possono
    interrogare tutte le spedizioni in un colpo solo. L'ordine e' per ultima
    interrogazione GLS crescente: prima chi non e' mai stato controllato
    (`gls_checked_at` vuoto), poi chi lo e' stato meno di recente. Cosi su piu'
    esecuzioni il turno tocca a tutte, invece di ripassare sempre le stesse.

    Restituisce il lotto da elaborare e l'elenco delle spedizioni rinviate, che
    va comunque registrato per non perderle.
    """
    if limit <= 0 or len(targets) <= limit:
        return targets, []
    ordered = sorted(targets, key=lambda s: str(s.get("gls_checked_at") or ""))
    return ordered[:limit], ordered[limit:]


def technical_error_info(message: str) -> dict[str, Any]:
    raw = str(message or "")
    lower = raw.lower()
    primary = lower.split("fallback pubblico:", 1)[1] if "fallback pubblico:" in lower else lower
    attempts = 1
    m = re.search(r"dopo\s+(\d+)\s+tentativo", lower)
    if m:
        try:
            attempts = max(1, int(m.group(1)))
        except Exception:
            attempts = 1

    if any(x in primary for x in ["http 429", "too many requests"]):
        code = "RATE_LIMIT"
        title = "GLS sta limitando le richieste"
        hint = "Il monitor riduce automaticamente la concorrenza e riprova con attesa progressiva. Se persiste, attendere alcuni minuti e rilanciare la sincronizzazione."
    elif any(x in primary for x in ["timed out", "timeout"]):
        code = "TIMEOUT"
        title = "GLS non ha risposto in tempo"
        hint = "Il monitor riprova automaticamente. Se l'errore persiste, verificare la connessione internet e riprovare piu tardi."
    elif any(x in primary for x in ["http 500", "http 502", "http 503", "http 504"]):
        code = "GLS_TEMPORARY"
        title = "Servizio GLS temporaneamente non disponibile"
        hint = "Errore lato GLS. Il monitor effettua retry automatici; se persiste non serve modificare la pratica, basta riprovare la sincronizzazione."
    elif "http 403" in primary:
        code = "GLS_BLOCKED"
        title = "Accesso al tracking pubblico GLS temporaneamente bloccato"
        hint = "Il fallback pubblico puo bloccare raffiche di richieste. La v2.6 limita le chiamate contemporanee; riprovare dopo qualche minuto se il blocco persiste."
    elif any(x in primary for x in ["non ha restituito eventi", "non ha restituito dati", "spedizione valida"]):
        code = "NO_EVENTS"
        title = "GLS non restituisce eventi per questo tracking"
        hint = "Puo accadere per tracking molto vecchi, non ancora pubblicati o non piu disponibili. Le spedizioni gia chiuse vengono ora escluse dalle sincronizzazioni successive."
    elif any(x in primary for x in ["pagina pubblica gls non interpretabile", "xml tracking gls non valido"]):
        code = "PARSER"
        title = "Formato della risposta GLS non riconosciuto"
        hint = "GLS potrebbe aver modificato la pagina o il formato XML. Il dettaglio dell'errore resta registrato per poter aggiornare il parser senza perdere lo stato precedente."
    elif any(x in primary for x in ["nodename nor servname", "name or service not known", "temporary failure in name resolution", "errno 8", "getaddrinfo failed"]):
        code = "DNS"
        title = "Endpoint GLS non raggiungibile via DNS"
        hint = "Il monitor disattiva temporaneamente l'endpoint XML non raggiungibile e usa il fallback pubblico. Se falliscono entrambi, verificare DNS/rete del Mac."
    elif any(x in primary for x in ["errore rete gls", "connection reset", "remote end closed"]):
        code = "NETWORK"
        title = "Errore di rete verso GLS"
        hint = "Il monitor riprova gli errori transitori. Se persiste, verificare rete/VPN/firewall e rilanciare la sincronizzazione."
    else:
        code = "UNKNOWN"
        title = "Errore tecnico GLS non classificato"
        hint = "Aprire i dettagli dell'errore: il monitor conserva il messaggio reale e il tracking coinvolto. Lo stato spedizione precedente resta invariato."
    return {
        "code": code, "title": title, "hint": hint, "attempts": attempts, "message": raw,
    }


# Quanto uno stato "chiude il discorso". Serve solo a mettere in fila due
# scansioni dello stesso minuto: nella realta' l'annuncio precede l'esito.
# Esiti che chiudono la storia di una spedizione. Dopo uno di questi il collo
# continua a essere scansionato - il reso viaggia all'indietro e GLS lo registra
# a ogni passaggio - ma la pratica e' finita, e quelle scansioni non la
# riaprono.
CATEGORIE_TERMINALI = {"DELIVERED", "RETURN"}

PESI_CONCLUSIVI = {
    "DELIVERED": 3, "RETURN": 3,
    "STORAGE": 2, "REFUSED": 2, "ADDRESS_ERROR": 2, "ABSENT": 2,
    "DELIVERY_RETRY": 2, "ACTION_REQUIRED": 2, "COD_ISSUE": 2,
    "DAMAGE_OR_LOSS": 2, "PICKUP_AT_DEPOT": 2, "RECIPIENT_CLOSED": 2,
    "CARRIER_DELAY": 2,
}


def peso_conclusivo(categoria: str | None) -> int:
    return PESI_CONCLUSIVI.get(categoria or "", 1)


def motivo_spedizione_decaduta(shipment: dict[str, Any]) -> dict[str, str] | None:
    """Dice se una spedizione senza scansioni e' ormai priva di seguito.

    Vale solo per i tracking mai partiti: l'etichetta e' stata creata e poi
    l'ordine e' stato annullato, oppure il collo e' stato affidato a un altro
    corriere. In entrambi i casi GLS non pubblichera' mai nulla.
    """
    if shipment.get("gls_event_at"):
        return None
    corriere = str(shipment.get("replaced_by_carrier") or "").strip()
    if corriere:
        return {
            "categoria": "REPLACED_CARRIER",
            "stato": f"Spedizione affidata a {corriere}",
            "nota": ("L'etichetta GLS e' stata creata ma l'ordine e' partito con un altro "
                     "corriere: questo tracking non avra' seguito."),
        }
    if str(shipment.get("order_cancelled_at") or "").strip():
        return {
            "categoria": "ORDER_CANCELLED",
            "stato": "Ordine annullato su Shopify",
            "nota": ("L'etichetta GLS e' stata creata ma l'ordine e' stato annullato prima "
                     "del ritiro: il collo non e' mai stato affidato al corriere."),
        }
    return None


class SyncEngine:
    def __init__(self, config, db: Database):
        self.config = config
        self.db = db
        self.shopify = ShopifyClient(config)
        self.gls = GLSClient(config)
        self.classifier = Classifier(config.rules_path, db)
        self.lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._progress_lock = threading.Lock()
        self._progress: dict[str, Any] = {
            "running": False,
            "phase": "IDLE",
            "label": "Pronto",
            "processed": 0,
            "total": 0,
            "percent": 0,
            "success": 0,
            "errors": 0,
            "eta_seconds": None,
            "current_tracking": None,
            "pending_pickup": 0,
            "no_event_attention": 0,
            "started_at": None,
            "updated_at": utcnow(),
        }

    @property
    def running(self) -> bool:
        return self.lock.locked()

    def get_progress(self) -> dict[str, Any]:
        with self._progress_lock:
            return dict(self._progress)

    def _set_progress(self, **updates: Any) -> None:
        with self._progress_lock:
            self._progress.update(updates)
            self._progress["updated_at"] = utcnow()

    def _begin_progress(self) -> None:
        self._set_progress(
            running=True,
            phase="STARTING",
            label="Avvio sincronizzazione…",
            processed=0,
            total=0,
            percent=0,
            success=0,
            errors=0,
            eta_seconds=None,
            current_tracking=None,
            pending_pickup=0,
            no_event_attention=0,
            started_at=utcnow(),
        )

    def start_background_scheduler(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._scheduler, name="sync-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _scheduler(self) -> None:
        self._stop.wait(2)
        while not self._stop.is_set():
            try:
                if self.config.mock_mode or (self.config.shopify_configured and self.config.gls_tracking_configured):
                    self.run_sync()
            except Exception:
                pass
            self._stop.wait(self.config.sync_interval_minutes * 60)

    def run_sync_async(self) -> bool:
        if self.running:
            return False
        thread = threading.Thread(target=self.run_sync, name="manual-sync", daemon=True)
        thread.start()
        return True

    def run_sync(self) -> dict[str, Any]:
        if not self.lock.acquire(blocking=False):
            return {"ok": False, "message": "Sincronizzazione gia in corso"}

        self._begin_progress()
        sync_started_monotonic = time.monotonic()
        # Una sincronizzazione interrotta a meta' resterebbe RUNNING per sempre.
        self.db.close_stale_syncs()
        sync_id = self.db.start_sync()
        shopify_orders = 0
        discovered_tracking = 0
        tracking_numbers = 0
        skipped_closed = 0
        carried_open = 0
        gls_success = 0
        gls_errors = 0
        pending_pickup = 0
        no_event_attention = 0

        try:
            if self.config.mock_mode:
                self._set_progress(phase="DEMO", label="Caricamento dati demo…")
                stats = self._sync_mock()
                self.db.finish_sync(sync_id, "OK", discovered_tracking=stats["tracking_numbers"], **stats, message="Modalita demo")
                self._set_progress(
                    running=False, phase="DONE", label="Sincronizzazione completata",
                    processed=stats["tracking_numbers"], total=stats["tracking_numbers"], percent=100,
                    success=stats["gls_success"], errors=0, eta_seconds=0, current_tracking=None,
                )
                return {"ok": True, **stats, "mock": True}

            if not self.config.shopify_configured:
                raise RuntimeError("Shopify non configurato: completa il file .env")
            if not self.config.gls_tracking_configured:
                raise RuntimeError("GLS Track & Trace non configurato: completa il file .env")

            self._set_progress(phase="SHOPIFY", label="Cerco nuove spedizioni GLS su Shopify…")
            orders = self.shopify.list_recent_orders(self._shopify_since())
            shopify_orders = len(orders)

            self._set_progress(phase="FILTERING", label=f"Preparo l'aggiornamento tra {shopify_orders} ordini Shopify…")
            fresh_shipments = self.shopify.extract_gls_shipments(orders)
            discovered_tracking = len(fresh_shipments)
            sostituite = self._chiudi_tracking_sostituiti(orders)
            # Il link di tracking di Shopify anche per le spedizioni aperte piu'
            # vecchie della finestra di lettura: e' quello che apre il dettaglio.
            try:
                self._completa_link_tracking()
            except Exception as exc:  # non deve fermare la sincronizzazione
                print(f"Recupero dei link di tracking non riuscito: {exc}")
            # Un ordine annullato toglie senso alla spedizione: la pratica esce
            # dalla coda qualunque cosa stia facendo il collo, tranne quando e'
            # fermo in giacenza e il rientro non e' ancora stato chiesto.
            annullate = self.db.chiudi_ordini_annullati()
            # Una procedura di giacenza per ordine, sempre: le righe doppie
            # rimaste da regole vecchie si uniscono qui, senza aspettare
            # che qualcuno sistemi l'archivio.
            try:
                self.db.unisci_giacenze_doppie()
            except Exception as exc:  # non deve fermare la sincronizzazione
                print(f"Unione giacenze doppie non riuscita: {exc}")
            if sostituite or annullate:
                self._set_progress(label=(
                    f"Chiuse {sostituite + len(annullate)} pratiche senza seguito "
                    "(ordine annullato o tracking sostituito)\u2026"))
            existing = self.db.tracking_state_map()

            # Aggiornamento incrementale:
            # - tracking nuovo -> sempre interrogato
            # - tracking gia noto ma non finale -> interrogato
            # - tracking finale (consegnato al cliente / rientrato al mittente) -> saltato
            # - tracking aperto piu vecchio del lookback Shopify -> continua a essere interrogato dal DB locale
            targets: list[dict[str, Any]] = []
            target_numbers: set[str] = set()
            fresh_numbers: set[str] = set()
            for shipment in fresh_shipments:
                tracking = str(shipment.get("tracking_number") or "")
                if not tracking:
                    continue
                fresh_numbers.add(tracking)
                state = existing.get(tracking)
                if state and bool(state.get("closed")):
                    skipped_closed += 1
                    continue
                # Una spedizione fresca da Shopify non sa quando e' stata
                # interrogata a GLS: senza questo dato finirebbe sempre in cima
                # alla coda, e chi aspetta da piu' tempo non arriverebbe mai.
                if state and state.get("gls_checked_at"):
                    shipment["gls_checked_at"] = state["gls_checked_at"]
                targets.append(shipment)
                target_numbers.add(tracking)

            for stored in self.db.list_open_shipments_for_sync():
                tracking = str(stored.get("tracking_number") or "")
                if not tracking or tracking in target_numbers:
                    continue
                # Se non compare piu nella finestra Shopify ma non ha ancora un esito finale,
                # rimane attivo e continua a essere monitorato.
                targets.append(stored)
                target_numbers.add(tracking)
                if tracking not in fresh_numbers:
                    carried_open += 1

            targets, rimandate = select_sync_batch(targets, getattr(self.config, "sync_max_tracking", 0))
            budget = getattr(self.config, "sync_time_budget_seconds", 0)
            # Registrate subito: una spedizione rinviata e mai salvata sparirebbe,
            # perche' la ricerca incrementale su Shopify non la ritroverebbe.
            # Solo quelle ancora sconosciute: riscrivere a ogni giro le centinaia
            # gia' note costerebbe piu' tempo di quanto ne resti per GLS.
            self.db.register_pending_shipments(
                [s for s in rimandate if str(s.get("tracking_number") or "") not in existing]
            )
            deferred = len(rimandate)
            tracking_numbers = len(targets)

            if tracking_numbers == 0:
                msg = f"Nessuna spedizione aperta da aggiornare · {skipped_closed} finali escluse"
                self.db.finish_sync(
                    sync_id, "OK", shopify_orders=shopify_orders, discovered_tracking=discovered_tracking,
                    tracking_numbers=0, skipped_closed=skipped_closed, carried_open=carried_open,
                    gls_success=0, gls_errors=0, pending_pickup=0, no_event_attention=0, message=msg,
                )
                self._set_progress(
                    running=False, phase="DONE", label=msg, processed=0, total=0, percent=100,
                    success=0, errors=0, eta_seconds=0, current_tracking=None,
                )
                return {
                    "ok": True, "shopify_orders": shopify_orders, "discovered_tracking": discovered_tracking,
                    "tracking_numbers": 0, "skipped_closed": skipped_closed, "carried_open": carried_open,
                    "gls_success": 0, "gls_errors": 0,
                }

            suffix = f" · {skipped_closed} finali escluse" if skipped_closed else ""
            self._set_progress(
                phase="GLS", label=f"Aggiorno 0 di {tracking_numbers} spedizioni aperte{suffix}",
                total=tracking_numbers, processed=0, percent=0,
            )

            workers = min(self.config.sync_workers, tracking_numbers)
            started_gls = time.monotonic()
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gls-track") as pool:
                future_map = {
                    pool.submit(self.gls.track, shipment["tracking_number"]): shipment
                    for shipment in targets
                }

                processed = 0
                for future in as_completed(future_map):
                    # Oltre il budget si chiude ordinatamente: una sincronizzazione
                    # interrotta d'autorita' lascerebbe la pratica aperta per sempre
                    # e nessun conteggio salvato.
                    if budget and (time.monotonic() - sync_started_monotonic) > budget:
                        annullate = [
                            spedizione for rimasto, spedizione in future_map.items()
                            if rimasto.cancel()
                        ]
                        self.db.register_pending_shipments(
                            [s for s in annullate
                             if str(s.get("tracking_number") or "") not in existing]
                        )
                        deferred += len(annullate)
                        break
                    shipment = future_map[future]
                    self._set_progress(current_tracking=shipment.get("tracking_number"))
                    try:
                        tracked = future.result()
                        self._save_tracking(shipment, tracked)
                        gls_success += 1
                    except Exception as exc:
                        info = technical_error_info(str(exc))
                        if info["code"] == "NO_EVENTS":
                            outcome = self._save_no_events(shipment)
                            if outcome == "PENDING_PICKUP":
                                pending_pickup += 1
                            else:
                                no_event_attention += 1
                        else:
                            gls_errors += 1
                            self._save_gls_error(sync_id, shipment, str(exc))

                    processed += 1
                    elapsed = max(0.01, time.monotonic() - started_gls)
                    rate = processed / elapsed
                    remaining = max(0, tracking_numbers - processed)
                    eta = int(round(remaining / rate)) if rate > 0 else None
                    percent = int(round(processed * 100 / tracking_numbers))
                    self._set_progress(
                        phase="GLS",
                        label=f"Aggiorno {processed} di {tracking_numbers} spedizioni aperte{suffix}",
                        processed=processed, total=tracking_numbers, percent=min(100, percent),
                        success=gls_success, errors=gls_errors, pending_pickup=pending_pickup,
                        no_event_attention=no_event_attention, eta_seconds=eta,
                    )

            status = "OK" if gls_errors == 0 else ("PARTIAL" if (gls_success or pending_pickup or no_event_attention) else "ERROR")
            msg = f"{gls_success} aggiornate · {pending_pickup} in attesa ritiro · {no_event_attention} senza eventi da verificare · {gls_errors} errori tecnici · {skipped_closed} finali escluse"
            if carried_open:
                msg += f" · {carried_open} aperte storiche mantenute"
            if deferred:
                msg += f" · {deferred} rinviate al prossimo giro"
            if budget and (time.monotonic() - sync_started_monotonic) > budget:
                msg += " (tempo massimo raggiunto)"
            self.db.finish_sync(
                sync_id, status, shopify_orders=shopify_orders, discovered_tracking=discovered_tracking,
                tracking_numbers=tracking_numbers, skipped_closed=skipped_closed, carried_open=carried_open,
                gls_success=gls_success, gls_errors=gls_errors, pending_pickup=pending_pickup,
                no_event_attention=no_event_attention, message=msg,
            )
            duration = int(round(time.monotonic() - sync_started_monotonic))
            self._set_progress(
                running=False, phase="DONE", label=f"Sincronizzazione completata in {duration}s",
                processed=tracking_numbers, total=tracking_numbers, percent=100, success=gls_success,
                errors=gls_errors, pending_pickup=pending_pickup, no_event_attention=no_event_attention,
                eta_seconds=0, current_tracking=None,
            )
            return {
                "ok": True, "shopify_orders": shopify_orders, "discovered_tracking": discovered_tracking,
                "tracking_numbers": tracking_numbers, "skipped_closed": skipped_closed, "carried_open": carried_open,
                "gls_success": gls_success, "gls_errors": gls_errors,
                "pending_pickup": pending_pickup, "no_event_attention": no_event_attention,
                "deferred": deferred,
            }
        except Exception as exc:
            self.db.finish_sync(
                sync_id, "ERROR", shopify_orders=shopify_orders, discovered_tracking=discovered_tracking,
                tracking_numbers=tracking_numbers, skipped_closed=skipped_closed, carried_open=carried_open,
                gls_success=gls_success, gls_errors=gls_errors, pending_pickup=pending_pickup,
                no_event_attention=no_event_attention, message=str(exc),
            )
            self._set_progress(
                running=False, phase="ERROR", label=f"Sincronizzazione interrotta: {exc}",
                success=gls_success, errors=gls_errors, eta_seconds=None, current_tracking=None,
            )
            return {"ok": False, "message": str(exc)}
        finally:
            self.lock.release()

    def riclassifica_se_regole_cambiate(self) -> dict[str, Any] | None:
        """Riapplica le regole allo storico, ma solo se sono cambiate dall'ultima volta.

        Le spedizioni chiuse non vengono piu' interrogate: se una regola
        sbagliata ne aveva chiusa una (per esempio "non consegnata" letta come
        consegnata), solo la rilettura dello storico la riapre.
        """
        import hashlib
        from pathlib import Path

        impronta = hashlib.sha256(Path(self.config.rules_path).read_bytes()).hexdigest()[:16]
        if self.db.impostazione("regole_applicate") == impronta:
            return None
        esito = self.reclassify_history()
        self.db.salva_impostazione("regole_applicate", impronta)
        return esito

    def reclassify_history(self) -> dict[str, Any]:
        """Riapplica le regole correnti a tutto lo storico gia' registrato.

        La classificazione di un evento e' la fotografia del momento in cui e'
        stato letto: quando le regole imparano a riconoscere uno stato nuovo,
        gli eventi vecchi restano com'erano. Da li' derivano incoerenze come una
        giacenza che resta aperta su una spedizione gia' rientrata.

        Il lavoro degli operatori non viene toccato: si riscrive solo come il
        monitor legge lo stato GLS.
        """
        eventi = self.db.events_for_reclassification()
        aggiornamenti: list[dict[str, Any]] = []
        ultimo_per_tracking: dict[str, dict[str, Any]] = {}

        for e in eventi:
            classificazione = self.classifier.classify(
                code=e.get("code"), state=e.get("state"), note=e.get("note"),
                event_at=e.get("event_at"),
            )
            if (classificazione.category != (e.get("category") or "")
                    or classificazione.severity != (e.get("severity") or "")):
                aggiornamenti.append({
                    "id": e["id"], "severity": classificazione.severity,
                    "category": classificazione.category, "reason": classificazione.reason,
                })
            # Gli eventi arrivano ordinati per data, ma GLS li data al minuto: due
            # scansioni dello stesso minuto sono indistinguibili sull'orario. Nel
            # dato gia' registrato l'ordine di lettura originale e' perduto, quindi
            # a parita' di minuto vale la sostanza: un esito viene dopo l'annuncio
            # che lo precede.
            corrente = ultimo_per_tracking.get(e["tracking_number"])
            chiave = (
                1 if classificazione.category in CATEGORIE_TERMINALI else 0,
                str(e.get("event_at") or ""),
                peso_conclusivo(classificazione.category),
                int(e["id"]),
            )
            if corrente is None or chiave >= corrente["chiave"]:
                ultimo_per_tracking[e["tracking_number"]] = {
                    "evento": e, "classe": classificazione, "chiave": chiave,
                }

        eventi_aggiornati = self.db.update_event_classifications(aggiornamenti)

        spedizioni_aggiornate = 0
        for tracking, dati in ultimo_per_tracking.items():
            classe = dati["classe"]
            self.db.apply_shipment_classification(
                tracking, classe.severity, classe.category, classe.reason,
                classe.recommended_action, classe.category in CATEGORIE_TERMINALI,
                evento=dati["evento"],
            )
            self.db.reconcile_stock_cases(tracking)
            self.db.reconcile_inconsistencies(tracking)
            spedizioni_aggiornate += 1

        return {
            "ok": True,
            "eventi_esaminati": len(eventi),
            "eventi_riclassificati": eventi_aggiornati,
            "spedizioni_aggiornate": spedizioni_aggiornate,
        }

    def _shopify_since(self) -> str | None:
        """Da quando ricercare su Shopify.

        Dalla seconda sincronizzazione in poi basta cio' che e' cambiato
        dall'ultima, con un margine di sovrapposizione che assorbe ritardi di
        indicizzazione e orologi non allineati. None significa finestra intera:
        e' il caso del primo popolamento.
        """
        # E' solo un'ottimizzazione: qualunque intoppo qui deve ricadere sulla
        # finestra intera, che resta corretta, non far fallire l'intera
        # sincronizzazione.
        try:
            if getattr(self.config, "shopify_full_scan", False):
                return None
            ultima = self.db.last_successful_sync_at()
            if not ultima:
                return None
            momento = _parse_iso(ultima)
            if momento is None:
                return None
            margine = max(0, getattr(self.config, "shopify_overlap_minutes", 60))
            inizio = momento - timedelta(minutes=margine)
            # Oltre la finestra configurata si torna alla ricerca completa:
            # significa che il monitor e' rimasto fermo a lungo.
            giorni = getattr(self.config, "shopify_lookback_days", 21)
            limite = datetime.now(timezone.utc) - timedelta(days=giorni)
            if inizio <= limite:
                return None
            return inizio.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return None

    # Le spedizioni ancora in viaggio si richiedono a GLS dopo questo tempo;
    # quelle consegnate o rese non piu'.
    FRESCHEZZA_ESTERNE = timedelta(hours=2)

    def traccia_esterne(self, numeri: list[str], avanzamento: Any = None) -> dict[str, dict[str, Any]]:
        """Traccia su GLS le spedizioni che il monitor non segue (l'altro negozio).

        Restituisce, per numero, le informazioni nella stessa forma di
        Database.spedizioni_per_contabilita, con in piu' il negozio.
        """
        from .contabilita import ALTRO_NEGOZIO, importo

        avanzamento = avanzamento or (lambda fatte, totale: None)
        numeri = list(dict.fromkeys(n for n in numeri if n))
        salvate = self.db.spedizioni_esterne(numeri)
        adesso = datetime.now(timezone.utc)

        def fresca(riga: dict[str, Any] | None) -> bool:
            if not riga:
                return False
            if riga.get("closed"):
                return True
            quando = _parse_iso(riga.get("aggiornato_il"))
            return bool(quando and adesso - quando < self.FRESCHEZZA_ESTERNE)

        da_chiedere = [n for n in numeri if not fresca(salvate.get(n))]
        if da_chiedere and self.config.gls_tracking_configured and not self.config.mock_mode:
            avanzamento(0, len(da_chiedere))
            workers = max(1, min(self.config.sync_workers, len(da_chiedere)))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gls-esterne") as pool:
                futuri = {pool.submit(self.gls.track, n): n for n in da_chiedere}
                for fatte, futuro in enumerate(as_completed(futuri), start=1):
                    numero = futuri[futuro]
                    try:
                        riga = self._riga_esterna(numero, futuro.result(), importo)
                    except Exception as exc:
                        # Si tiene l'ultimo esito conosciuto, se c'era.
                        riga = {**(salvate.get(numero) or {"numero": numero}), "errore": str(exc)[:300],
                                "aggiornato_il": utcnow()}
                    self.db.salva_spedizione_esterna(riga)
                    salvate[numero] = riga
                    avanzamento(fatte, len(da_chiedere))
        fuori = {}
        for numero, riga in salvate.items():
            if not riga or not riga.get("category"):
                continue
            categoria = riga["category"]
            cod = riga.get("is_cod")
            fuori[numero] = {
                "tracking_number": numero, "order_name": "", "customer_name": "", "category": categoria,
                "gls_status": riga.get("gls_status") or "", "gls_event_at": riga.get("gls_event_at"),
                "closed": bool(riga.get("closed")), "is_cod": None if cod is None else bool(cod),
                "order_cancelled_at": "", "workflow_status": "",
                "giacenze": int(riga.get("giacenze") or 0), "passaggi": int(riga.get("giacenze") or 0),
                "giacenza_aperta": 1 if categoria == "STORAGE" else 0, "negozio": ALTRO_NEGOZIO,
            }
        return fuori

    def _riga_esterna(self, numero: str, tracked: dict[str, Any], importo: Any) -> dict[str, Any]:
        eventi = tracked.get("events") or []
        # Il contrassegno lo dichiara solo il servizio XML; dalla pagina
        # pubblica non si sa.
        is_cod = None
        if tracked.get("tracking_source") == "GLS XML":
            is_cod = bool(importo(tracked.get("cod_amount")) or 0)
        current = self._evento_conclusivo(eventi, bool(is_cod)) or tracked.get("current_event") or {}
        nota = (current.get("note") or "").strip() if current else (tracked.get("note") or "")
        classe = self.classifier.classify(
            code=current.get("code") or tracked.get("code"), state=current.get("state") or tracked.get("status"),
            note=nota, event_at=current.get("event_at"), is_cod=bool(is_cod),
        )
        # Quante volte e' finita ferma in sede: ogni ingresso in giacenza conta uno.
        giacenze, ferma = 0, False
        for evento in eventi:
            in_giacenza = self.classifier.classify(
                code=evento.get("code"), state=evento.get("state"), note=evento.get("note"),
                event_at=evento.get("event_at"), is_cod=bool(is_cod),
            ).category == "STORAGE"
            if in_giacenza and not ferma:
                giacenze += 1
            ferma = in_giacenza
        return {
            "numero": numero, "category": classe.category,
            "gls_status": current.get("state") or tracked.get("status") or "", "gls_note": nota,
            "gls_event_at": current.get("event_at"), "giacenze": giacenze, "is_cod": is_cod,
            "closed": classe.category in CATEGORIE_TERMINALI, "errore": "", "aggiornato_il": utcnow(),
        }

    def _evento_conclusivo(self, eventi: list[dict[str, Any]], is_cod: bool) -> dict[str, Any] | None:
        """L'ultimo evento che dichiara un esito, se c'e' stato.

        Gli eventi sono in ordine di tempo, quindi l'ultimo esito trovato e' il
        piu' recente: se GLS ha prima reso al mittente e poi riconsegnato,
        vince la consegna.
        """
        conclusivo = None
        for evento in eventi:
            classe = self.classifier.classify(
                code=evento.get("code"), state=evento.get("state"),
                note=evento.get("note"), event_at=evento.get("event_at"), is_cod=is_cod,
            )
            if classe.category in CATEGORIE_TERMINALI:
                conclusivo = evento
        return conclusivo

    def _save_tracking(self, shipment: dict[str, Any], tracked: dict[str, Any]) -> None:
        # gls_checked_at viene impostato da upsert_shipment: e' il campo che
        # determina il turno nella coda delle prossime esecuzioni.
        # Di norma la spedizione e' descritta dal suo ultimo evento. Ma quando
        # GLS ha gia' dichiarato un esito, le scansioni successive raccontano il
        # ritorno del collo verso il mittente: prenderle per buone farebbe
        # riaprire una pratica chiusa, mostrandola "disponibile per il ritiro"
        # giorni dopo che era stata resa.
        current = (self._evento_conclusivo(tracked.get("events") or [], bool(shipment.get("is_cod")))
                   or tracked.get("current_event") or {})
        # La nota di testata di GLS resta ferma alla scansione precedente: se la
        # prendessimo quando l'ultimo evento non ne ha una, la spedizione
        # risulterebbe ancora in giacenza per via di un "in attesa di istruzioni"
        # vecchio di un giorno. Vale solo quando non c'e' proprio un evento.
        nota_evento = (current.get("note") or "").strip()
        note_text = nota_evento if current else (tracked.get("note") or "")
        classification = self.classifier.classify(
            code=current.get("code") or tracked.get("code"),
            state=current.get("state") or tracked.get("status"),
            note=note_text,
            event_at=current.get("event_at"),
            is_cod=bool(shipment.get("is_cod")),
        )
        status_text = current.get("state") or tracked.get("status") or ""
        closed = classification.category in {"DELIVERED", "RETURN"}
        row = {
            **shipment,
            "gls_status": status_text,
            "gls_note": note_text,
            "gls_code": current.get("code") or tracked.get("code") or "",
            "gls_location": current.get("location") or "",
            "gls_event_at": current.get("event_at"),
            "gls_destination_depot": tracked.get("destination_depot") or "",
            "gls_destination_city": tracked.get("destination_depot_city") or "",
            "gls_destination_phone": tracked.get("destination_depot_phone") or "",
            "severity": classification.severity,
            "category": classification.category,
            "reason": classification.reason,
            "recommended_action": classification.recommended_action,
            "closed": closed,
            "source": "shopify+gls",
            # Timbro dell'interrogazione appena fatta. Senza questo resterebbe il
            # valore vecchio arrivato con `shipment` e la coda si bloccherebbe
            # sull'ordine del primo giro, saltando sempre le stesse spedizioni.
            "gls_checked_at": datetime.now(timezone.utc).isoformat(),
        }
        self.db.upsert_shipment(row)

        new_event_added = False
        for event in tracked.get("events") or []:
            e_class = self.classifier.classify(
                code=event.get("code"),
                state=event.get("state"),
                note=event.get("note"),
                event_at=event.get("event_at"),
                is_cod=bool(shipment.get("is_cod")),
            )
            inserted = self.db.insert_event(
                {
                    "tracking_number": shipment["tracking_number"],
                    "event_hash": self.gls.event_hash(shipment["tracking_number"], event),
                    "event_at": event.get("event_at"),
                    "code": event.get("code"),
                    "state": event.get("state"),
                    "note": event.get("note"),
                    "location": event.get("location"),
                    "severity": e_class.severity,
                    "category": e_class.category,
                    "reason": e_class.reason,
                    "raw": event,
                }
            )
            new_event_added = new_event_added or inserted

        self.db.reconcile_stock_cases(shipment["tracking_number"])
        # Le incongruenze restano registrate per consultazione, ma non decidono
        # piu' lo stato di una pratica: a guidarla e' l'ultimo stato GLS.
        self.db.reconcile_inconsistencies(shipment["tracking_number"])

        # Una pratica gia' presa in carico non torna indietro da sola: l'operatore
        # ha gia' fatto la sua parte e sta aspettando GLS. Riportarla a DA
        # VERIFICARE cancellerebbe il suo lavoro senza dirgli cosa fare di nuovo.
        # La novita' viene segnalata e resta in evidenza finche' non la legge.
        in_carico = (self.db.get_shipment(shipment["tracking_number"]) or {}).get("workflow_status") in IN_LAVORAZIONE

        if classification.category in {"DELIVERED", "RETURN"}:
            self.db.update_workflow(shipment["tracking_number"], "RESOLVED", None, "Sistema")
        elif in_carico and classification.category in CATEGORIE_IN_MOVIMENTO:
            # Il lavoro dell'operatore ha prodotto il suo effetto: GLS ha rimesso
            # il collo in viaggio. La pratica non ha piu' bisogno di una persona e
            # segue la spedizione. Se la giornata finisce male, il nuovo evento
            # grave la riportera' da capo in DA VERIFICARE.
            self.db.update_workflow(shipment["tracking_number"], "RESOLVED", None, "Sistema")
        elif new_event_added and classification.severity in {"WARNING", "CRITICAL"}:
            if in_carico:
                self.db.segna_novita_gls(shipment["tracking_number"], current.get("event_at"))
            else:
                self.db.update_workflow(shipment["tracking_number"], "NEW", None, "Sistema")

    def _completa_link_tracking(self) -> int:
        gids = self.db.ordini_senza_link_tracking()
        if not gids:
            return 0
        link: dict[str, str] = {}
        letti = []
        for ordine in self.shopify.ordini_per_id(gids):
            letti.append(str(ordine.get("id") or ""))
            for f in ordine.get("fulfillments") or []:
                for t in f.get("trackingInfo") or []:
                    numero = str(t.get("number") or "").strip()
                    url = str(t.get("url") or "").strip()
                    if numero and url.lower().startswith(("https://", "http://")):
                        link.setdefault(numero, url)
        return self.db.salva_link_tracking([g for g in letti if g], link)

    def _chiudi_tracking_sostituiti(self, orders: list[dict[str, Any]]) -> int:
        """Chiude le spedizioni il cui numero non e' piu' sull'ordine Shopify.

        Su Shopify il numero di spedizione si puo' riscrivere sulla stessa
        spedizione: quando il collo passa a un altro corriere, il tracking GLS
        sparisce dall'ordine senza lasciare traccia e resterebbe in coda da noi
        per sempre, in attesa di eventi che GLS non pubblichera' mai.

        Vale solo per i tracking mai partiti: se il collo ha gia' viaggiato la
        sua storia e' reale e va conservata.
        """
        # Alla lettura incrementale si aggiungono gli ordini delle spedizioni
        # ferme senza eventi: il tracking puo' essere stato cambiato giorni fa,
        # e per data non tornerebbero piu' a tiro.
        da_ricontrollare = self.db.ordini_da_ricontrollare()
        letti = {str(o.get("id") or "") for o in orders}
        mancanti = [g for g in da_ricontrollare if g not in letti]
        if mancanti:
            orders = [*orders, *self.shopify.ordini_per_id(mancanti)]

        corrente = self.shopify.tracking_correnti(orders)
        if not corrente:
            return 0
        chiuse = 0
        for gid, spedizioni in self.db.spedizioni_per_ordine(list(corrente)).items():
            dati = corrente.get(gid) or {}
            numeri = dati.get("numeri") or set()
            for spedizione in spedizioni:
                tracking = str(spedizione.get("tracking_number") or "")
                if not tracking or tracking in numeri or spedizione.get("gls_event_at"):
                    continue
                corrieri = dati.get("corrieri_non_gls") or []
                nuovo = corrieri[0] if corrieri else ""
                stato = f"Spedizione affidata a {nuovo}" if nuovo else "Tracking GLS sostituito su Shopify"
                nota = ("Il numero GLS non compare piu' sull'ordine Shopify: il collo e' stato "
                        f"affidato a {nuovo}." if nuovo else
                        "Il numero GLS non compare piu' sull'ordine Shopify: questo tracking "
                        "non avra' seguito.")
                self.db.upsert_shipment({
                    "tracking_number": tracking,
                    "gls_status": stato, "gls_note": nota,
                    "gls_code": "", "gls_location": "", "gls_event_at": None,
                    "severity": "NORMAL", "category": "REPLACED_CARRIER",
                    "reason": nota,
                    "recommended_action": "Nessuna azione: la spedizione non partira'.",
                    "closed": True, "source": "shopify+gls",
                    "replaced_by_carrier": nuovo,
                    "gls_checked_at": datetime.now(timezone.utc).isoformat(),
                })
                self.db.update_workflow(tracking, "RESOLVED", None, "Sistema")
                chiuse += 1
        return chiuse

    def _save_no_events(self, shipment: dict[str, Any]) -> str:
        # Un tracking senza eventi resta una vera pratica Shopify: ordine, cliente e
        # fulfillment devono rimanere associati anche se GLS non ha mai pubblicato
        # una scansione. Se stiamo lavorando su una spedizione storica, completiamo
        # eventuali campi mancanti con quanto gia' presente nel DB.
        tracking = str(shipment.get("tracking_number") or "")
        existing = self.db.get_shipment(tracking)
        merged = dict(existing or {})
        for key, value in shipment.items():
            if value not in (None, "", [], {}):
                merged[key] = value
        merged["tracking_number"] = tracking

        # Una spedizione senza nemmeno una scansione, su un ordine annullato o
        # ripartito con un altro corriere, non partira' mai: GLS non pubblichera'
        # altro e resterebbe in coda per sempre. Si chiude da sola. Se invece il
        # collo ha gia' viaggiato non tocchiamo niente: l'annullamento arriva
        # spesso dopo, a reso concluso, e quella storia va conservata com'e'.
        motivo = motivo_spedizione_decaduta(merged)
        if motivo:
            self.db.upsert_shipment({
                **merged,
                "gls_status": motivo["stato"],
                "gls_note": motivo["nota"],
                "gls_code": "", "gls_location": "", "gls_event_at": None,
                "severity": "NORMAL",
                "category": motivo["categoria"],
                "reason": motivo["nota"],
                "recommended_action": "Nessuna azione: la spedizione non partira'.",
                "closed": True,
                "source": "shopify+gls",
                "gls_checked_at": datetime.now(timezone.utc).isoformat(),
            })
            self.db.update_workflow(tracking, "RESOLVED", None, "Sistema")
            return motivo["categoria"]

        state = no_events_pickup_state(merged)
        if state["pending"]:
            row = {
                **merged,
                "gls_status": "In attesa di presa in carico GLS",
                "gls_note": "Tracking creato; GLS non ha ancora pubblicato eventi. Probabile attesa di ritiro presso il magazzino.",
                "gls_code": "",
                "gls_location": "",
                "gls_event_at": None,
                "severity": "INFO",
                "category": "PENDING_PICKUP",
                "reason": state["reason"],
                "recommended_action": "Nessuna azione: attendere la prima scansione GLS.",
                "closed": False,
                "source": "shopify+gls",
                "gls_checked_at": datetime.now(timezone.utc).isoformat(),
            }
            self.db.upsert_shipment(row)
            return "PENDING_PICKUP"

        row = {
            **merged,
            "gls_status": "Tracking GLS senza eventi · verifica manuale",
            "gls_note": "GLS non ha pubblicato eventi per questo tracking oltre la finestra fisiologica. La pratica resta associata all'ordine Shopify e puo essere lasciata aperta oppure chiusa manualmente dall'operatore.",
            "gls_code": "",
            "gls_location": "",
            "gls_event_at": None,
            "severity": "WARNING",
            "category": "NO_GLS_EVENTS",
            "reason": state["reason"],
            "recommended_action": "Verificare il caso. Se e' un'anomalia nota/non recuperabile puoi impostare la pratica su CHIUSA; altrimenti lasciala aperta in DA VERIFICARE.",
            "closed": False,
            "source": "shopify+gls",
            "gls_checked_at": datetime.now(timezone.utc).isoformat(),
        }
        before_status = (existing or {}).get("gls_status")
        self.db.upsert_shipment(row)
        # La prima volta che diventa un caso operativo, entra in DA VERIFICARE.
        # Se l'operatore lo ha gia' chiuso e GLS continua a restituire esattamente
        # la stessa assenza di eventi, non lo riapriamo ad ogni sincronizzazione.
        if before_status != row["gls_status"]:
            self.db.update_workflow(tracking, "NEW", None, "Sistema")
        return "NO_EVENT_ATTENTION"

    def _save_gls_error(self, sync_id: int, shipment: dict[str, Any], message: str) -> None:
        # Un errore tecnico NON modifica lo stato logistico precedente. Viene pero'
        # registrato separatamente con causa e suggerimento, cosi l'operatore capisce
        # cosa e' successo senza trasformarlo in una falsa anomalia di spedizione.
        info = technical_error_info(message)
        self.db.record_sync_error(
            sync_id, str(shipment.get("tracking_number") or ""),
            error_code=info["code"], error_title=info["title"],
            error_message=info["message"], resolution_hint=info["hint"], attempts=info["attempts"],
        )

    def _sync_mock(self) -> dict[str, int]:
        path = self.config.mock_dir / "demo_shipments.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        total = len(payload)
        for idx, item in enumerate(payload, start=1):
            classification = self.classifier.classify(
                code=item.get("gls_code"),
                state=item.get("gls_status"),
                note=item.get("gls_note"),
                event_at=item.get("gls_event_at"),
                is_cod=bool(item.get("is_cod")),
            )
            item["severity"] = classification.severity
            item["category"] = classification.category
            item["reason"] = classification.reason
            item["recommended_action"] = classification.recommended_action
            item["closed"] = classification.category in {"DELIVERED", "RETURN"}
            item["source"] = "demo"
            self.db.upsert_shipment(item)
            event = {
                "event_at": item.get("gls_event_at"),
                "code": item.get("gls_code"),
                "state": item.get("gls_status"),
                "note": item.get("gls_note"),
                "location": item.get("gls_location"),
            }
            self.db.insert_event(
                {
                    "tracking_number": item["tracking_number"],
                    "event_hash": self.gls.event_hash(item["tracking_number"], event),
                    "event_at": event.get("event_at"),
                    "code": event.get("code"),
                    "state": event.get("state"),
                    "note": event.get("note"),
                    "location": event.get("location"),
                    "severity": classification.severity,
                    "category": classification.category,
                    "reason": classification.reason,
                    "raw": event,
                }
            )
            self.db.reconcile_stock_cases(item["tracking_number"])
            self.db.reconcile_inconsistencies(item["tracking_number"])
            if classification.category in {"DELIVERED", "RETURN"}:
                self.db.update_workflow(item["tracking_number"], "RESOLVED", None, "Sistema")
            self._set_progress(
                phase="DEMO",
                label=f"Caricamento demo {idx} di {total}…",
                processed=idx,
                total=total,
                percent=int(round(idx * 100 / total)) if total else 100,
                success=idx,
            )
        return {
            "shopify_orders": total,
            "tracking_numbers": total,
            "gls_success": total,
            "gls_errors": 0,
        }
