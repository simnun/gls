"""La vecchia installazione su Vercel non sincronizza piu': rimanda a Render."""

import io
import json
import os
import unittest
from unittest import mock

import app as applicazione
from core.wsgi import make_wsgi_app


def chiama(metodo, percorso, ambiente_extra=None):
    wsgi = make_wsgi_app(applicazione.AppHandler)
    ambiente = {
        "REQUEST_METHOD": metodo, "PATH_INFO": percorso, "QUERY_STRING": "",
        "SERVER_PROTOCOL": "HTTP/1.1", "wsgi.input": io.BytesIO(b"{}"), "CONTENT_LENGTH": "2",
        "SERVER_NAME": "test", "SERVER_PORT": "80",
    }
    stato = {}
    corpo = b"".join(wsgi(ambiente, lambda s, h, e=None: stato.update(s=s)))
    return stato["s"], corpo


class InstallazioneDismessaTests(unittest.TestCase):
    def test_su_vercel_non_si_sincronizza(self):
        with mock.patch.dict(os.environ, {"VERCEL": "1"}), \
             mock.patch.object(applicazione, "ENGINE") as motore:
            for metodo, percorso in (("GET", "/api/cron/sync"), ("POST", "/api/sync"), ("GET", "/api/dashboard")):
                stato, corpo = chiama(metodo, percorso)
                self.assertTrue(stato.startswith("410"), (percorso, stato))
                self.assertTrue(json.loads(corpo)["dismessa"])
            motore.risolvi.assert_not_called()
            motore.run_sync.assert_not_called()

    def test_su_vercel_la_pagina_rimanda_a_render(self):
        with mock.patch.dict(os.environ, {"VERCEL": "1"}):
            stato, corpo = chiama("GET", "/")
        self.assertTrue(stato.startswith("410"))
        self.assertIn(b"Il monitor si \xc3\xa8 spostato", corpo)
        self.assertIn(b'href="https://gls-monitor.onrender.com"', corpo)

    def test_su_render_tutto_come_prima(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VERCEL", None)
            os.environ.pop("MONITOR_DISMESSO", None)
            stato, corpo = chiama("GET", "/")
        self.assertTrue(stato.startswith("200"))
        self.assertIn(b"/nuova.js", corpo)


if __name__ == "__main__":
    unittest.main()
