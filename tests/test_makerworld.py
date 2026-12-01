import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPT = os.environ.get("BAMBU_SCRIPT") or str(HERE.parent / "bambu")
loader = importlib.machinery.SourceFileLoader("bambu_mw", SCRIPT)
spec = importlib.util.spec_from_loader("bambu_mw", loader)
bambu = importlib.util.module_from_spec(spec)
loader.exec_module(bambu)

FX = HERE / "fixtures"
DESIGN = json.loads((FX / "mw_design.json").read_text())
COMMENTS = json.loads((FX / "mw_comments.json").read_text())
RATINGS = json.loads((FX / "mw_ratings.json").read_text())
ROBOT = (FX / "mw_robot_418.json").read_bytes()


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def http_error(code, body=b"{}", headers=None):
    return urllib.error.HTTPError("https://example.invalid", code, "x", headers or {}, io.BytesIO(body))


def fake_open(routes):
    """routes: {url substring: bytes | Exception}. Unrouted URLs fail the test (no network)."""
    calls = []

    def opener(req, timeout=None):
        url = req.full_url
        calls.append((url, dict(req.header_items())))
        for key, val in routes.items():
            if key in url:
                if isinstance(val, Exception):
                    raise val
                return Resp(val if isinstance(val, bytes) else json.dumps(val).encode())
        raise AssertionError("unrouted request: " + url)
    opener.calls = calls
    return opener


def run(argv, routes, token="test-token"):
    opener = fake_open(routes)
    buf, err = io.StringIO(), io.StringIO()
    code = 0
    with mock.patch.object(bambu, "http_open", opener), mock.patch.object(bambu, "kc_get", lambda: token), \
            mock.patch.object(bambu.time, "sleep", lambda s: None), \
            mock.patch("sys.argv", ["bambu"] + argv), \
            contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        try:
            bambu.main()
        except SystemExit as e:
            code = e.code
    return code, buf.getvalue(), opener


class ParseRef(unittest.TestCase):
    def test_forms(self):
        p = bambu.parse_model_ref
        self.assertEqual(p("1000001"), (1000001, None))
        self.assertEqual(p("1000001-example-drone-case"), (1000001, None))
        self.assertEqual(p("https://makerworld.com/en/models/1000001"), (1000001, None))
        self.assertEqual(p("https://makerworld.com/en/models/1000001-example-drone-case#profileId-2000002"), (1000001, 2000002))
        self.assertEqual(p("https://makerworld.com/zh/models/1000001-x?from=search#profileId-2000002"), (1000001, 2000002))
        self.assertEqual(p("makerworld.com/en/models/1000001"), (1000001, None))

    def test_rejects_other_sites_and_junk(self):
        for bad in ("https://example.com/models/1000001", "https://makerworld.com.evil.test/en/models/1",
                    "https://makerworld.com/en/collections/5", "drone case", ""):
            with self.assertRaises(SystemExit, msg=bad):
                bambu.parse_model_ref(bad)


class Profiles(unittest.TestCase):
    def setUp(self):
        self.m = bambu.parse_design(DESIGN)

    def test_model_fields(self):
        m = self.m
        self.assertEqual((m["id"], m["designer"], m["license"], m["likes"], m["makes"], m["downloads"]),
                         (1000001, "ExampleMaker", "Standard Digital File License", 120, 340, 900))
        self.assertEqual(m["tags"], ["case", "drone"])
        self.assertEqual(m["description"], "A snug case for a small drone.\nNeeds 4 M3 screws & 2 magnets.")
        self.assertEqual(m["hardware"], [{"name": "M3x8 screw", "quantity": 4, "link": "https://example.com/m3"}])

    def test_profile_fields(self):
        p = self.m["profiles"][0]
        self.assertEqual((p["id"], p["printer"], p["plate_count"], p["time_s"], p["grams"]),
                         (2000001, "X1 Carbon", 2, 30000, 300))
        self.assertTrue(p["default"])
        self.assertIn("X2D", p["also_compatible"])
        self.assertEqual(p["rating"], 4.9)
        self.assertEqual(p["filaments"][0], {"type": "PLA", "color": "#161616", "grams": 290.0})
        self.assertEqual(p["plates"][1]["time_s"], 18000)
        q = self.m["profiles"][1]
        self.assertFalse(q["default"])
        self.assertIsNone(q["rating"])

    def test_json_command(self):
        code, text, _ = run(["mw", "profiles", "1000001", "--json"], {"/design/1000001": DESIGN})
        self.assertEqual(code, 0)
        data = json.loads(text)
        self.assertEqual([p["id"] for p in data["profiles"]], [2000001, 2000002])

    def test_text_marks_profile_from_link(self):
        code, text, _ = run(["mw", "info", "https://makerworld.com/en/models/1000001#profileId-2000002"],
                            {"/design/1000001": DESIGN})
        self.assertEqual(code, 0)
        self.assertIn("Example Drone Case  by ExampleMaker", text)
        self.assertIn("2000002 *", text)
        self.assertIn("8h 20m", text)

    def test_token_sent_only_to_api(self):
        _, _, op = run(["mw", "profiles", "1000001"], {"/design/1000001": DESIGN})
        self.assertEqual(op.calls[0][1].get("Authorization"), "Bearer test-token")


class Comments(unittest.TestCase):
    def test_comments_and_ratings(self):
        routes = {"/comment-service/comment?": COMMENTS, "/comment-service/rating?": RATINGS}
        code, text, op = run(["mw", "comments", "1000001", "--profile", "2000001", "--limit", "5", "--json"], routes)
        self.assertEqual(code, 0)
        data = json.loads(text)
        self.assertEqual(data["comments"][0]["text"], "Lid is a tight fit, sanded it.")
        self.assertTrue(data["comments"][0]["designer_reply"])
        self.assertEqual((data["ratings"][0]["stars"], data["ratings"][0]["printed"]), (2, True))
        self.assertIn("limit=5", op.calls[0][0])
        self.assertIn("instanceId=2000001", op.calls[1][0])


class Robot(unittest.TestCase):
    def test_418_stops_with_clear_message_and_no_retry(self):
        code, text, op = run(["mw", "info", "1000001"], {"/design/1000001": http_error(418, ROBOT)})
        self.assertIsInstance(code, str)
        self.assertIn("robot check", code)
        self.assertIn("open makerworld.com in your browser".lower(), code.lower())
        self.assertIn("bambu login", code)
        self.assertEqual(len(op.calls), 1)

    def test_418_on_download_link(self):
        routes = {"/design/1000001": DESIGN, "/f3mf": http_error(418, ROBOT)}
        with tempfile.TemporaryDirectory() as d:
            code, _, op = run(["mw", "download", "1000001", "--out", d], routes)
            self.assertIn("robot check", code)
            self.assertEqual(os.listdir(d), [])
        self.assertEqual(len(op.calls), 2)

    def test_418_on_cdn_fetch(self):
        routes = {"/design/1000001": DESIGN, "/f3mf": {"url": "https://cdn.example.com/x.3mf?sig=1"},
                  "cdn.example.com": http_error(418, ROBOT)}
        with tempfile.TemporaryDirectory() as d:
            code, _, _ = run(["mw", "download", "1000001", "--out", d], routes)
            self.assertIn("robot check", code)
            self.assertEqual(os.listdir(d), [])

    def test_429_backs_off_then_gives_up(self):
        sleeps = []
        opener = fake_open({"/design/1000001": http_error(429)})
        with mock.patch.object(bambu, "http_open", opener), mock.patch.object(bambu, "kc_get", lambda: "t"), \
                mock.patch.object(bambu.time, "sleep", sleeps.append):
            with self.assertRaises(SystemExit) as cm:
                bambu.mw_get("/v1/design-service/design/1000001")
        self.assertIn("rate limiting", cm.exception.code)
        self.assertEqual(len(opener.calls), 3)
        self.assertTrue(any(s >= 5 for s in sleeps))


class Hardening(unittest.TestCase):
    def test_control_chars_stripped_from_comment_text(self):
        evil = dict(COMMENTS)
        evil["comments"] = [{"id": 1, "content": "hi \x1b[31mRED\x1b]0;pwn\x07 \x9b2J bye\nline2", "createTime": "2026-02-01T09:00:00Z",
                             "user": {"name": "Eve\x1b[2J"}}]
        routes = {"/comment-service/comment?": evil, "/comment-service/rating?": {"hits": []}}
        code, text, _ = run(["mw", "comments", "1000001", "--profile", "2000001"], routes)
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x07", text)
        self.assertNotIn("\x9b", text)
        self.assertIn("RED", text)

    def test_control_chars_stripped_from_titles(self):
        d = json.loads(json.dumps(DESIGN))
        d["title"] = "Case\x1b[31m"
        d["designCreator"]["name"] = "Ma\x1bker"
        code, text, _ = run(["mw", "info", "1000001"], {"/design/1000001": d})
        self.assertNotIn("\x1b", text)
        self.assertIn("Case[31m  by Maker", text)

    def test_clean_html_edge_cases(self):
        self.assertEqual(bambu.clean_html(None), "")
        self.assertEqual(bambu.clean_html(5), "")
        self.assertEqual(bambu.clean_html("fits nozzle <0.4mm> and a<b"), "fits nozzle <0.4mm> and a<b")

    def test_missing_summary_does_not_crash(self):
        d = json.loads(json.dumps(DESIGN))
        d["summary"] = None
        code, _, _ = run(["mw", "info", "1000001", "--json"], {"/design/1000001": d})
        self.assertEqual(code, 0)

    def test_ids_must_be_integers(self):
        for bad in ("../x", "1?x=y", "1/../2", "x1"):
            with self.assertRaises(SystemExit, msg=bad):
                bambu.parse_model_ref(bad)
        for bad in ("1?x=y", "../x", 1.5, True, None):
            with self.assertRaises(SystemExit, msg=repr(bad)):
                bambu.int_id(bad)
        self.assertEqual(bambu.int_id("2000001"), 2000001)

    def test_redirects_stay_on_https_same_host(self):
        h = bambu._SameHostHttps()
        req = urllib.request.Request("https://cdn.example.com/a.3mf")
        for bad in ("http://cdn.example.com/b", "https://evil.example.net/b"):
            with self.assertRaises(urllib.error.HTTPError, msg=bad):
                h.redirect_request(req, io.BytesIO(), 302, "Found", {}, bad)
        ok = h.redirect_request(req, io.BytesIO(), 302, "Found", {}, "https://cdn.example.com/b")
        self.assertEqual(ok.full_url, "https://cdn.example.com/b")

    def test_null_json_is_treated_as_empty(self):
        routes = {"/comment-service/comment?": b"null", "/comment-service/rating?": b"null"}
        code, text, _ = run(["mw", "comments", "1000001", "--profile", "2000001", "--json"], routes)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(text)["comments"], [])

    def test_small_formatting_cases(self):
        self.assertEqual(bambu.short("\n\nhello  world", 50), "hello world")
        self.assertEqual(bambu.fmt_seconds(30), "<1m")
        self.assertIsNone(bambu.fmt_seconds(0))
        d = json.loads(json.dumps(DESIGN))
        d["designExtension"]["boms_v2"] = [{"name": "Spare", "quantity": 0}]
        self.assertEqual(bambu.parse_design(d)["hardware"][0]["quantity"], 0)
        d["defaultInstanceId"] = "2000002"
        self.assertTrue(bambu.parse_design(d)["profiles"][1]["default"])


class Download(unittest.TestCase):
    def test_names(self):
        self.assertEqual(bambu.download_name("example-drone-case", 2000002), "example-drone-case--2000002.3mf")
        self.assertEqual(bambu.download_name("../../etc", 5), "etc--5.3mf")
        self.assertEqual(bambu.download_name("a", None, "../Lid .stl"), "a--raw--Lid-.stl")
        self.assertEqual(bambu.download_name("", 5), "model--5.3mf")

    def test_profile_download_saves_named_file_without_token_to_cdn(self):
        routes = {"/design/1000001": DESIGN, "/instance/2000002/f3mf": {"name": "x", "url": "https://cdn.example.com/p.3mf?sig=1"},
                  "cdn.example.com": b"PK-fake-3mf"}
        with tempfile.TemporaryDirectory() as d:
            code, text, op = run(["mw", "download", "https://makerworld.com/en/models/1000001#profileId-2000002",
                                  "--out", d, "--json"], routes)
            self.assertEqual(code, 0)
            path = os.path.join(d, "example-drone-case--2000002.3mf")
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"PK-fake-3mf")
            self.assertEqual(json.loads(text)["files"][0]["bytes"], 11)
            self.assertEqual([f for f in os.listdir(d)], ["example-drone-case--2000002.3mf"])
        self.assertEqual(op.calls[1][1].get("Authorization"), "Bearer test-token")
        self.assertNotIn("Authorization", op.calls[2][1])

    def test_default_profile_and_unknown_profile(self):
        routes = {"/design/1000001": DESIGN, "/instance/2000001/f3mf": {"url": "https://cdn.example.com/p.3mf"},
                  "cdn.example.com": b"x"}
        with tempfile.TemporaryDirectory() as d:
            code, _, _ = run(["mw", "download", "1000001", "--out", d], routes)
            self.assertEqual(code, 0)
            self.assertTrue(os.path.exists(os.path.join(d, "example-drone-case--2000001.3mf")))
            code, _, _ = run(["mw", "download", "1000001", "--profile", "999", "--out", d], routes)
            self.assertIn("isn't on this model", code)

    def test_raw_downloads_only_files_with_links(self):
        routes = {"/design/1000001": DESIGN, "cdn.example.com": b"solid"}
        with tempfile.TemporaryDirectory() as d:
            code, _, _ = run(["mw", "download", "1000001", "--raw", "--out", d], routes)
            self.assertEqual(code, 0)
            self.assertEqual(os.listdir(d), ["example-drone-case--raw--Lid-.stl"])

    def test_refuses_non_https_link(self):
        routes = {"/design/1000001": DESIGN, "/f3mf": {"url": "http://cdn.example.com/p.3mf"}}
        with tempfile.TemporaryDirectory() as d:
            code, _, _ = run(["mw", "download", "1000001", "--out", d], routes)
            self.assertIn("isn't https", code)


if __name__ == "__main__":
    unittest.main()
