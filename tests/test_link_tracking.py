"""Il tasto del tracking nel dettaglio apre il link scritto sull'ordine Shopify."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import app as applicazione
from core.db import Database
from core.sync import SyncEngine

RADICE = Path(__file__).resolve().parents[1]
LINK = "https://www.gls-italy.com/?option=com_gls&view=track_e_trace&mode=search&numero_spedizione=NI665000001"


def spedizione(numero, **extra):
    return {"tracking_number": numero, "order_gid": f"gid://shopify/Order/{numero[-1]}", "order_name": "#1",
            "customer_name": "Cliente", "gls_status": "In transito", "severity": "NORMAL",
            "category": "IN_TRANSIT", "closed": False, **extra}


class FakeShopify:
    def __init__(self, ordini):
        self.ordini = ordini
        self.chiesti = []

    def ordini_per_id(self, gids):
        self.chiesti.extend(gids)
        return [o for o in self.ordini if o["id"] in gids]


class LinkTrackingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "db.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def link(self, numero):
        return self.db.get_shipment(numero).get("tracking_url")

    def test_si_salva_da_shopify_e_non_si_perde(self):
        self.db.upsert_shipment(spedizione("NI665000001", tracking_url_shopify=LINK))
        self.assertEqual(self.link("NI665000001"), LINK)
        # Un aggiornamento dello stato GLS non porta il link: resta quello di prima.
        self.db.upsert_shipment({"tracking_number": "NI665000001", "gls_status": "Consegnata",
                                 "category": "DELIVERED", "closed": True})
        self.assertEqual(self.link("NI665000001"), LINK)
        # Anche la riga riletta dall'archivio e riscritta lo conserva.
        self.db.upsert_shipment(self.db.get_shipment("NI665000001"))
        self.assertEqual(self.link("NI665000001"), LINK)

    def test_le_spedizioni_in_attesa_lo_prendono(self):
        self.db.register_pending_shipments([spedizione("NI665000002", tracking_url_shopify=LINK)])
        self.assertEqual(self.link("NI665000002"), LINK)

    def test_solo_indirizzi_web(self):
        self.db.upsert_shipment(spedizione("NI665000003", tracking_url_shopify="javascript:alert(1)"))
        self.assertEqual(self.link("NI665000003"), "")

    def test_il_dettaglio_usa_il_link_di_shopify(self):
        links = applicazione.AppHandler._links(None, {"tracking_number": "NI665000001", "tracking_url": LINK})
        self.assertEqual(links["gls"], LINK)
        # Senza link resta la ricerca spedizioni di GLS.
        for senza in ("", None):
            links = applicazione.AppHandler._links(None, {"tracking_number": "NI665000001", "tracking_url": senza})
            self.assertIn("gls-group.com", links["gls"])
            self.assertIn("NI665000001", links["gls"])

    def test_recupero_per_le_spedizioni_vecchie(self):
        # Spedizioni entrate prima di questa versione: link mai letto.
        self.db.upsert_shipment(spedizione("NI665000004"))
        self.db.upsert_shipment(spedizione("NI665000005"))
        self.assertIsNone(self.link("NI665000004"))
        cfg = SimpleNamespace(rules_path=RADICE / "config" / "rules.json", gls_public_workers=2,
                              gls_retry_attempts=3, mock_mode=False, shopify_configured=True,
                              gls_tracking_configured=True, sync_workers=2)
        motore = SyncEngine(cfg, self.db)
        motore.shopify = FakeShopify([
            {"id": "gid://shopify/Order/4", "fulfillments": [{"trackingInfo": [{"number": "NI665000004", "url": LINK}]}]},
            {"id": "gid://shopify/Order/5", "fulfillments": [{"trackingInfo": [{"number": "NI665000005", "url": None}]}]},
        ])
        self.assertEqual(motore._completa_link_tracking(), 2)
        self.assertEqual(self.link("NI665000004"), LINK)
        self.assertEqual(self.link("NI665000005"), "")     # letto: Shopify non ne ha uno
        # Al giro dopo non si richiede piu' niente.
        motore.shopify.chiesti.clear()
        self.assertEqual(motore._completa_link_tracking(), 0)
        self.assertEqual(motore.shopify.chiesti, [])


if __name__ == "__main__":
    unittest.main()
