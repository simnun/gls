"""'Non consegnata' non e' una consegna: la pratica resta aperta, o si riapre."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.classifier import Classifier
from core.db import Database
from core.sync import SyncEngine

RADICE = Path(__file__).resolve().parents[1]


class NonConsegnataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "db.sqlite3")
        self.regole = RADICE / "config" / "rules.json"
        self.classificatore = Classifier(self.regole, self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def categoria(self, testo):
        return self.classificatore.classify(code="", state=testo, note="", event_at=None).category

    def test_le_negazioni_non_sono_consegne(self):
        for testo in ("Spedizione non consegnata", "NON CONSEGNATA - DESTINATARIO ASSENTE",
                      "Collo non consegnato", "La spedizione non è stata consegnata",
                      "Mancata consegna: destinatario assente"):
            self.assertNotEqual(self.categoria(testo), "DELIVERED", testo)
        self.assertEqual(self.categoria("Spedizione non consegnata"), "DELIVERY_FAILURE")

    def test_le_consegne_restano_consegne(self):
        for testo in ("Consegnata", "La spedizione e' stata consegnata.", "Consegnato al destinatario"):
            self.assertEqual(self.categoria(testo), "DELIVERED", testo)
        self.assertEqual(self.categoria("Non siamo riusciti a raggiungerti al primo tentativo di consegna, "
                                        "ritenteremo la consegna nel primo giorno lavorativo disponibile."),
                         "DELIVERY_RETRY")

    def test_la_pratica_chiusa_per_errore_si_riapre_da_sola(self):
        numero = "NI666088385"
        # Com'era archiviata prima della correzione: consegnata e chiusa.
        self.db.upsert_shipment({"tracking_number": numero, "order_name": "#1", "customer_name": "Cliente",
                                 "gls_status": "NON CONSEGNATA", "gls_event_at": "2026-12-18T14:28:00+01:00",
                                 "severity": "NORMAL", "category": "DELIVERED", "closed": True})
        for i, (quando, stato) in enumerate((("2026-12-18T08:33:00+01:00", "Consegna prevista nel corso della giornata odierna."),
                                             ("2026-12-18T14:28:00+01:00", "NON CONSEGNATA"))):
            self.db.insert_event({"tracking_number": numero, "event_hash": f"h{i}", "event_at": quando,
                                  "state": stato, "note": "", "code": "", "location": "Empoli",
                                  "severity": "NORMAL", "category": "DELIVERED" if i else "OUT_FOR_DELIVERY",
                                  "reason": ""})
        cfg = SimpleNamespace(rules_path=self.regole, gls_public_workers=2, gls_retry_attempts=3, mock_mode=False,
                              shopify_configured=True, gls_tracking_configured=True, sync_workers=2)
        motore = SyncEngine(cfg, self.db)
        self.assertIsNotNone(motore.riclassifica_se_regole_cambiate())
        spedizione = self.db.get_shipment(numero)
        self.assertEqual(spedizione["category"], "DELIVERY_FAILURE")
        self.assertFalse(spedizione["closed"])
        # Al riavvio successivo, con le stesse regole, non si rilegge niente.
        self.assertIsNone(motore.riclassifica_se_regole_cambiate())


if __name__ == "__main__":
    unittest.main()
