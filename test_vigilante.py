import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch, Mock
from urllib.error import HTTPError

import fuentes as f
import vigilante as v


class Lecturas(unittest.TestCase):
    def setUp(self):
        self.row = dict(id="1888888888888888888", author=dict(screen_name="Demo", id="10"), text="Ejemplo")

    def test_fuente(self):
        other = dict(self.row, id="123", author=dict(screen_name="otro"))
        read = Mock(return_value=json.dumps(dict(results=[None, other, self.row, self.row])).encode())
        p, d = f.timeline("demo", read)
        self.assertEqual(len(p), 1)
        self.assertEqual(p[0]["user_id"], "10")
        self.assertEqual(p[0]["url"], "https://x.com/demo/status/1888888888888888888")
        self.assertEqual(read.call_count, 1)
        self.assertNotIn("Cookie", read.call_args.args[1])

    def test_respaldo(self):
        tweet = dict(id_str="123", user=dict(screen_name="demo"))
        data = dict(props=dict(pageProps=dict(timeline=dict(entries=[dict(content=dict(tweet=tweet))]))))
        html = ('<script id="__NEXT_DATA__">' + json.dumps(data) + '</script>').encode()
        for bad in (b"", b"{}", b'{"results":[]}', b'{"results":[42]}', TimeoutError(),
                    HTTPError("", 404, "", {}, None), HTTPError("", 429, "", {}, None)):
            with self.subTest(bad=bad):
                p, d = f.timeline("demo", Mock(side_effect=[bad, html]))
                self.assertEqual(p[0]["status_id"], "123")
                self.assertEqual(len(d), 2)

    def test_sin_lectura(self):
        posts, d = f.timeline("demo", Mock(return_value=b"no disponible"))
        self.assertFalse(posts)
        self.assertEqual(len(d), 2)

    def test_validacion(self):
        with self.assertRaises(ValueError):
            f.timeline("../otro")

    def test_cambio_autor(self):
        posts = [f.normalize(self.row, "demo", "FxEmbed")]
        with patch.object(f, "timeline", return_value=(posts, [])):
            self.assertEqual(v.fetch_account_posts("demo", {"user_ids": {"9":"demo"}}), [])

    def test_sin_descarga_externa(self):
        with patch.object(v.requests, "get") as get, patch.object(v.subprocess, "run") as run:
            v.download_video_and_hash(dict(status_id="123", media_mp4="https://otro.test/video.mp4",
                                           urls=["https://otro.test"], has_video=False), ".")
            get.assert_not_called()
            run.assert_not_called()


class Ciclo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"VIGILANTE_STATE_KEY":v.Fernet.generate_key().decode()}))
        self.enterContext(patch.object(v, "STATE_FILE", Path(tmp.name)/"estado.json"))
        self.enterContext(patch.object(v, "CUENTAS", ["demo", "otra"]))
        self.alert = self.enterContext(patch.object(v, "avisar"))
        self.cert = self.enterContext(patch.object(v, "send_egarante_email", return_value="simulado"))
        self.enterContext(patch.object(v, "download_video_and_hash", return_value=(None, None)))
        self.now = datetime.now(timezone.utc)
        self.posts = [dict(status_id="1", handle="demo", dt_utc=self.now-timedelta(days=8)),
                      dict(status_id="2", handle="demo", dt_utc=self.now-timedelta(minutes=2), fuente="FxEmbed")]
        self.enterContext(patch.object(v, "fetch_account_posts", side_effect=lambda h, **kw: self.posts if h=="demo" else []))

    def test_cifrado_reinicio_y_duplicados(self):
        state = {"inicializado":True, "ultimo_ciclo":(self.now-timedelta(hours=6)).isoformat()}
        v.run_cycle(state)
        self.assertNotIn("demo", v.STATE_FILE.read_text())
        self.assertEqual(set(json.loads(v.STATE_FILE.read_text())), {"version","cifrado"})
        v.run_cycle(v.load_state())
        self.assertEqual(self.cert.call_count, 1)
        self.assertEqual(self.alert.call_count, 1)
        self.assertEqual(v.load_state()["cobertura"]["otra"]["fallos"], 2)
        self.assertEqual(set(v.load_state()["referencias"]), {"2"})

    def test_caida_parcial(self):
        state = {}
        for _ in range(4):
            v.run_cycle(state)
        self.assertEqual(self.alert.call_count, 2)
        self.assertIn("@otra", self.alert.call_args.args[0])

    def test_fallo_telegram_no_duplica_correo(self):
        self.alert.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            v.run_cycle({})
        self.alert.side_effect = None
        v.run_cycle(v.load_state())
        self.cert.assert_called_once()
        self.assertTrue(v.load_state()["referencias"]["2"]["avisada"])

    def test_recupera_tras_intervalo(self):
        state = {"inicializado":True,"ultimo_ciclo":(self.now-timedelta(hours=7)).isoformat()}
        self.posts[1]["dt_utc"] = self.now-timedelta(hours=5)
        v.run_cycle(state)
        self.cert.assert_called_once()
