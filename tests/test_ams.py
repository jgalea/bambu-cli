import contextlib
import hashlib
import shutil
import ssl
import subprocess
import tempfile
import threading
import importlib.machinery
import importlib.util
import io
import json
import os
import socket
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
loader = importlib.machinery.SourceFileLoader("bambu_cli", str(HERE.parent / "bambu"))
spec = importlib.util.spec_from_loader("bambu_cli", loader)
bambu = importlib.util.module_from_spec(spec)
loader.exec_module(bambu)

FIXTURE = HERE / "fixtures" / "x2d_report.json"


REAL_CREATE_CONNECTION = socket.create_connection


def no_network(*args, **kwargs):
    raise AssertionError("tests must not touch the network")


def setUpModule():
    for patcher in (mock.patch("socket.create_connection", no_network), mock.patch.object(bambu, "call", no_network)):
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


def by_slot(result):
    return {s["slot"]: s for s in result["slots"]}


class ParseX2D(unittest.TestCase):
    def setUp(self):
        self.result = bambu.parse_ams(json.loads(FIXTURE.read_text()))
        self.slots = by_slot(self.result)

    def test_slots_and_materials(self):
        self.assertEqual(self.result["nozzles"], 2)
        self.assertEqual(list(self.slots), ["A1", "A2", "A3", "A4", "Ext-L", "Ext-R"])
        self.assertEqual([self.slots[k]["type"] for k in ("A1", "A2", "A3", "A4")], ["PETG", "PETG", "PLA", "PLA"])
        self.assertEqual(self.slots["A1"]["name"], "PETG Basic")
        self.assertEqual(self.slots["A3"]["color"], "#C12E1F")
        self.assertEqual(self.slots["A3"]["color_name"], "red")
        self.assertEqual(self.slots["A1"]["remain"], 100)

    def test_ams_feeds_the_left_nozzle_and_external_spools_their_side(self):
        for k in ("A1", "A2", "A3", "A4"):
            self.assertEqual((self.slots[k]["nozzle"], self.slots[k]["filament_map"]), ("left", 1))
        self.assertEqual((self.slots["Ext-R"]["nozzle"], self.slots["Ext-R"]["filament_map"]), ("right", 2))
        self.assertEqual((self.slots["Ext-L"]["nozzle"], self.slots["Ext-L"]["filament_map"]), ("left", 1))

    def test_external_spools(self):
        self.assertTrue(self.slots["Ext-L"]["empty"])
        self.assertIsNone(self.slots["Ext-L"]["color"])
        ext = self.slots["Ext-R"]
        self.assertEqual((ext["type"], ext["color"], ext["color_name"]), ("PLA", "#000000", "black"))
        self.assertIsNone(ext["remain"], "an external spool without a weight reports no remaining %")
        self.assertTrue(ext["loaded"])
        self.assertFalse(any(self.slots[k]["loaded"] for k in ("A1", "A2", "A3", "A4", "Ext-L")))


class ParseOtherPrinters(unittest.TestCase):
    def test_single_nozzle_with_vt_tray(self):
        report = {"print": {"ams": {"tray_now": "1", "ams": [{"id": "0", "tray": [
            {"id": "0", "tray_type": "PETG", "tray_color": "FF6A13FF", "remain": -1},
            {"id": "1", "tray_type": "PLA", "tray_color": "0A2989FF", "remain": 40},
            {"id": "2"}]}]},
            "vt_tray": {"id": "254", "tray_type": "TPU", "tray_color": "FFFFFFFF", "remain": 0, "tray_weight": "0"}}}
        slots = by_slot(bambu.parse_ams(report))
        self.assertEqual(list(slots), ["A1", "A2", "A3", "Ext"])
        self.assertEqual((slots["A1"]["color_name"], slots["A1"]["remain"]), ("orange", None))
        self.assertEqual((slots["A2"]["color_name"], slots["A2"]["remain"]), ("blue", 40))
        self.assertTrue(slots["A2"]["loaded"])
        self.assertTrue(slots["A3"]["empty"])
        self.assertEqual(slots["Ext"]["type"], "TPU")
        self.assertTrue(all(s["nozzle"] is None and s["filament_map"] == 1 for s in slots.values()))

    def test_unbound_ams_has_no_nozzle(self):
        report = {"print": {"device": {"extruder": {"state": 2, "info": []}},
                            "ams": {"ams": [{"id": "0", "info": "1E03", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "000000FF"}]}]}}}
        slot = bambu.parse_ams(report)["slots"][0]
        self.assertIsNone(slot["nozzle"])
        self.assertIsNone(slot["filament_map"])

    def test_malformed_reports_give_no_slots(self):
        for report in ({"print": None}, {"print": {"ams": {"ams": [None, {"id": "0", "tray": [None, "x"]}]}, "vir_slot": [None]}},
                       {"print": {"device": {"extruder": {"info": [{"snow": 256}]}}}}):
            self.assertEqual(bambu.parse_ams(report)["slots"], [], report)

    def test_plain_colour_names(self):
        for hexcode, name in [("#000000", "black"), ("#FFFFFF", "white"), ("#8E9089", "grey"), ("#C12E1F", "red"),
                              ("#00AE42", "green"), ("#0A2989", "blue"), ("#F4EE2A", "yellow")]:
            self.assertEqual(bambu.plain_color(hexcode), name, hexcode)
        self.assertIsNone(bambu.plain_color(None))


class FakeSock:
    def __init__(self, incoming):
        self.incoming = io.BytesIO(b"".join(incoming))
        self.sent = []

    def sendall(self, data):
        self.sent.append(bytes(data))

    def recv(self, n):
        return self.incoming.read(n)

    def settimeout(self, t):
        pass


def publish(obj, qos=0):
    topic = bambu._mqtt_str("device/SERIAL/report")
    pid = b"\x00\x07" if qos else b""
    return bambu._mqtt_packet(0x30 | (qos << 1), topic + pid + json.dumps(obj).encode())


CONNACK = bytes([0x20, 2, 0, 0])
SUBACK = bytes([0x90, 3, 0, 1, 0])


class Mqtt(unittest.TestCase):
    def test_reads_the_first_ams_report_and_never_publishes(self):
        sock = FakeSock([CONNACK, SUBACK, publish({"print": {"gcode_state": "IDLE"}}),
                         publish({"print": {"ams": {"ams": []}}}, qos=1)])
        msg = bambu.mqtt_report(sock, "SERIAL", "test-code", lambda m: "ams" in m.get("print", {}), deadline=float("inf"))
        self.assertEqual(msg, {"print": {"ams": {"ams": []}}})
        kinds = [p[0] >> 4 for p in sock.sent]
        self.assertEqual(kinds, [1, 8, 4, 14], "CONNECT, SUBSCRIBE, PUBACK, DISCONNECT only")
        self.assertNotIn(3, kinds)
        self.assertIn(b"device/SERIAL/report", sock.sent[1])

    def test_oversized_packet_is_refused(self):
        with self.assertRaises(bambu.MQTTError):
            bambu._read_packet(FakeSock([bytes([0x30, 0xFF, 0xFF, 0xFF, 0x7F])]))

    def test_refused_connection(self):
        sock = FakeSock([bytes([0x20, 2, 0, 5])])
        with self.assertRaises(bambu.MQTTError):
            bambu.mqtt_report(sock, "SERIAL", "test-code", lambda m: True, deadline=float("inf"))
        self.assertEqual([p[0] >> 4 for p in sock.sent], [1])

    def test_long_packets_round_trip(self):
        body = json.dumps({"print": {"ams": {"pad": "x" * 20000}}}).encode()
        first, data = bambu._read_packet(FakeSock([bambu._mqtt_packet(0x30, body)]))
        self.assertEqual((first, data), (0x30, body))


class Reconnect(unittest.TestCase):
    def test_unreachable_saved_address_is_reported_without_sending_anything(self):
        pins = {"SERIAL": {"host": "192.0.2.10", "cert_sha256": "0" * 64}}
        unreachable = OSError(65, "No route to host")
        with mock.patch("socket.create_connection", side_effect=unreachable), \
                mock.patch.object(bambu, "ssdp_find", return_value=None) as find, \
                mock.patch.object(bambu, "load_printers", return_value=pins), \
                mock.patch.object(bambu, "save_printers") as save:
            with self.assertRaisesRegex(bambu.MQTTError, "can't reach the printer \\(No route to host\\)"):
                bambu.live_report({"serial": "SERIAL", "code": "test-code"}, None, 5)
        find.assert_called_once()
        save.assert_not_called()


OPENSSL_CFG = """[req]
distinguished_name = dn
[dn]
[ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
[leaf]
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl CLI to make test certificates")
class PrinterTrust(unittest.TestCase):
    """Real TLS on loopback: the access code goes out only to a certificate Bambu's CA signed for this serial."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        d = cls.dir
        with open(os.path.join(d, "cfg"), "w") as f:
            f.write(OPENSSL_CFG)

        def run(*args):
            subprocess.run(["openssl", *args], cwd=d, check=True, capture_output=True)

        def key_req(name, cn):
            run("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key", "-out", f"{name}.csr",
                "-subj", f"/CN={cn}", "-config", "cfg")

        run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2",
            "-subj", "/CN=Test printer CA", "-config", "cfg", "-extensions", "ca")
        for name, cn in (("right", "SERIAL"), ("other", "OTHER-DEVICE")):
            key_req(name, cn)
            run("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
                "-out", f"{name}.pem", "-days", "2", "-extfile", "cfg", "-extensions", "leaf")
        run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "spoof.key", "-out", "spoof.pem", "-days", "2",
            "-subj", "/CN=SERIAL", "-config", "cfg", "-extensions", "leaf")
        cls.ca = os.path.join(d, "ca.pem")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def serve(self, name):
        """A TLS listener presenting certificate name. The thread records how the exchange ended."""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(os.path.join(self.dir, f"{name}.pem"), os.path.join(self.dir, f"{name}.key"))
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        outcome = {"received": None, "error": None}

        def accept():
            listener.settimeout(5)
            try:
                conn, _ = listener.accept()
                with ctx.wrap_socket(conn, server_side=True) as tls:
                    tls.settimeout(5)
                    outcome["received"] = tls.recv(4096)  # the CONNECT if one is sent, b"" if the client hangs up
            except (OSError, ssl.SSLError) as e:
                outcome["error"] = e
            finally:
                listener.close()

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        return listener.getsockname()[1], thread, outcome

    def connect(self, name, **kw):
        """Runs live_report against the fake printer and returns what the printer received, after its thread ends."""
        port, thread, outcome = self.serve(name)
        try:
            with mock.patch("socket.create_connection", REAL_CREATE_CONNECTION), \
                    mock.patch.object(bambu, "MQTT_PORT", port), \
                    mock.patch.object(bambu, "load_printers", return_value={}), \
                    mock.patch.object(bambu, "save_printers"):
                bambu.live_report({"serial": "SERIAL", "code": "test-code"}, "127.0.0.1", 2, **kw)
        except bambu.MQTTError as e:
            raised = e
        else:
            raised = None
        thread.join(10)
        self.assertFalse(thread.is_alive(), "the fake printer never finished")
        self.assertNotIsInstance(outcome["error"], socket.timeout, "the fake printer timed out waiting")
        if outcome["error"] is None:
            self.assertIsNotNone(outcome["received"], "the fake printer never read from the connection")
        return raised, outcome["received"] or b""

    def assertNothingSent(self, name, message, **kw):
        raised, received = self.connect(name, **kw)
        self.assertEqual(received, b"", "the fake printer received data")
        self.assertIsInstance(raised, bambu.TrustError)
        self.assertRegex(str(raised), message)

    def assertConnectSent(self, name, **kw):
        raised, received = self.connect(name, **kw)
        self.assertNotIsInstance(raised, bambu.TrustError)  # the fake printer hangs up after CONNECT
        self.assertTrue(received, "nothing reached the printer")
        self.assertEqual(received[0] >> 4, 1)
        self.assertIn(b"test-code", received)

    def fingerprint(self, name):
        with open(os.path.join(self.dir, f"{name}.pem")) as f:
            return hashlib.sha256(ssl.PEM_cert_to_DER_cert(f.read())).hexdigest()

    def test_spoofed_self_signed_printer_gets_no_credential(self):
        self.assertNothingSent("spoof", "isn't signed by Bambu's printer CA", ca_file=self.ca)

    def test_certificate_for_another_serial_is_refused(self):
        self.assertNothingSent("other", "different device", ca_file=self.ca)

    def test_genuine_printer_gets_the_connect(self):
        self.assertConnectSent("right", ca_file=self.ca)

    def test_missing_ca_refuses_instead_of_trusting_on_first_use(self):
        self.assertNothingSent("spoof", "--fingerprint", ca_file=os.path.join(self.dir, "missing.pem"))

    def test_explicit_fingerprint(self):
        self.assertNothingSent("spoof", "doesn't match --fingerprint", fingerprint=self.fingerprint("right"))
        self.assertConnectSent("spoof", fingerprint=self.fingerprint("spoof"))


class Command(unittest.TestCase):
    def test_report_file_json(self):
        args = mock.Mock(report=str(FIXTURE), json=True, printer=None, host=None, timeout=1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bambu.cmd_ams(args)
        text = buf.getvalue()
        result = json.loads(text)
        self.assertEqual(len(result["slots"]), 6)
        for key in ("tag_uid", "tray_uuid", "dev_access_code"):
            self.assertNotIn(key, text)

    def test_report_text(self):
        args = mock.Mock(report=str(FIXTURE), json=False, printer=None, host=None, timeout=1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bambu.cmd_ams(args)
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 6)
        self.assertTrue(lines[2].startswith("A3") and "red" in lines[2] and "left nozzle" in lines[2])
        self.assertIn("empty", lines[4])


if __name__ == "__main__":
    unittest.main()
