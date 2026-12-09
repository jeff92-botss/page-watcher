import http.client
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from watcher import watch as w

PAGES_YAML = """pages:
  - {name: rel, url: https://api.github.com/x/releases/latest, owner: ops, kind: release, fields: [tag_name, name]}
  - {name: md, url: https://e.test/p.md, owner: social, kind: markdown}
  - {name: page, url: https://e.test/page, owner: product, kind: html, selector: article}
  - {name: gone, url: https://e.test/off, owner: docs, kind: html, disabled: "login wall"}
"""


def rel(tag, name="n"):
    return json.dumps({"tag_name": tag, "name": name, "body": "noise " + tag})


def html(body, extra=""):
    return f"<html><head><script>var t={extra!r}</script></head><body><nav>menu {extra}</nav><article><h2>{body}</h2><p>posted 3 hours ago</p></article><footer>{extra}</footer></body></html>"


class Harness:
    def __init__(self, test):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        (self.root / "pages.yaml").write_text(PAGES_YAML)
        self.bodies = {}
        self.posts = []
        self.post_status = 200

    def fetch(self, url):
        b = self.bodies.get(url)
        if isinstance(b, Exception):
            raise b
        if b is None:
            raise urllib.error.URLError("no fixture")
        return b

    def post(self, url, secret, body):
        self.posts.append((url, secret, json.loads(body)))
        return self.post_status

    def set(self, rel_tag="v1", md="# Prices\n$0.015\n", page="Entry A", extra="x"):
        self.bodies = {
            "https://api.github.com/x/releases/latest": rel(rel_tag),
            "https://e.test/p.md": md,
            "https://e.test/page": html(page, extra),
        }

    def run(self, env=None, dry=False):
        env = {"PAGE_WATCH_WEBHOOK_URL": "https://hook.test/w", "PAGE_WATCH_WEBHOOK_SECRET": "s3cret", "GITHUB_RUN_ID": "7", "GITHUB_REPOSITORY": "o/r"} if env is None else env
        argv = ["--pages", str(self.root / "pages.yaml"), "--state", str(self.root / "state"), "--now", "T"]
        if dry:
            argv.append("--dry-run")
        return w.run(argv, fetch=self.fetch, post=self.post, env=env)

    def state(self, pid):
        return json.loads((self.root / "state" / f"{pid}.json").read_text())


class NormalizeTests(unittest.TestCase):
    def test_strips_relative_dates_whitespace_and_cache_busters(self):
        a = w.normalize("Hello   world\r\n\n  posted 3 hours ago \n<img src='a.png?v=123'>")
        b = w.normalize("Hello world\nposted 5 days ago\n<img src='a.png?v=999'>\n\n")
        self.assertEqual(a, b)

    def test_real_text_change_still_differs(self):
        self.assertNotEqual(w.normalize("Post create $0.015"), w.normalize("Post create $0.020"))

    def test_html_region_drops_script_nav_footer(self):
        t1 = w.normalize(w.extract_html_region(html("Entry A", "one"), "article"))
        t2 = w.normalize(w.extract_html_region(html("Entry A", "two"), "article"))
        self.assertEqual(t1, t2)
        self.assertIn("Entry A", t1)
        self.assertNotIn("menu", t1)

    def test_selector_with_no_match_is_an_error(self):
        with self.assertRaises(w.ExtractError):
            w.extract_html_region("<html><body><p>x</p></body></html>", "article")

    def test_markdown_kind_rejects_html(self):
        with self.assertRaises(w.ExtractError):
            w.extract({"kind": "markdown"}, "<!DOCTYPE html><html></html>")

    def test_release_uses_only_listed_fields(self):
        a = w.extract({"kind": "release", "fields": ["tag_name"]}, rel("v1", "a"))
        b = w.extract({"kind": "release", "fields": ["tag_name"]}, rel("v1", "b"))
        self.assertEqual(a, b)


class FireRuleTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.h.set()
        self.h.run()  # seed

    def test_seed_does_not_fire(self):
        self.assertEqual(self.h.posts, [])
        self.assertIsNotNone(self.h.state("md")["hash"])
        self.assertFalse((self.h.root / "state" / "gone.json").exists())

    def test_no_change_no_post(self):
        self.h.set(extra="different noise")
        self.h.run()
        self.assertEqual(self.h.posts, [])

    def test_release_tag_fires_immediately(self):
        self.h.set(rel_tag="v2")
        self.h.run()
        self.assertEqual(len(self.h.posts), 1)
        self.assertEqual([p["name"] for p in self.h.posts[0][2]["pages"]], ["rel"])

    def test_release_name_change_fires_with_same_tag(self):
        self.h.bodies["https://api.github.com/x/releases/latest"] = rel("v1", "renamed")
        self.h.run()
        self.assertEqual(len(self.h.posts), 1)
        self.assertIn("+name: renamed", self.h.posts[0][2]["pages"][0]["diff"])

    def test_fetch_error_details_are_not_logged_or_saved(self):
        marker = "private diagnostic"
        self.h.bodies["https://e.test/page"] = http.client.IncompleteRead(marker.encode())
        with patch.object(w, "log") as log:
            self.h.run()
        self.assertNotIn(marker, str(log.call_args_list))
        self.assertEqual(self.h.state("page")["last_error"], "T IncompleteRead")
        self.assertEqual(self.h.posts, [])

    def test_page_needs_two_consecutive_runs(self):
        self.h.set(md="# Prices\n$0.020\n")
        self.h.run()
        self.assertEqual(self.h.posts, [])
        self.assertIsNotNone(self.h.state("md")["pending_hash"])
        self.h.run()
        self.assertEqual(len(self.h.posts), 1)
        item = self.h.posts[0][2]["pages"][0]
        self.assertEqual(item["name"], "md")
        self.assertIn("+$0.020", item["diff"])
        self.assertIn("-$0.015", item["diff"])
        self.h.run()  # third identical run: already fired, nothing new
        self.assertEqual(len(self.h.posts), 1)

    def test_flapping_change_never_fires(self):
        self.h.set(md="# Prices\n$0.020\n"); self.h.run()
        self.h.set(md="# Prices\n$0.030\n"); self.h.run()
        self.h.set(); self.h.run()
        self.assertEqual(self.h.posts, [])
        self.assertIsNone(self.h.state("md")["pending_hash"])

    def test_fetch_error_is_not_a_change(self):
        before = self.h.state("page")["hash"]
        self.h.bodies["https://e.test/page"] = urllib.error.URLError("boom")
        self.h.bodies["https://api.github.com/x/releases/latest"] = "<html>rate limited</html>"
        self.h.run()
        self.assertEqual(self.h.posts, [])
        self.assertEqual(self.h.state("page")["hash"], before)
        self.assertIn("URLError", self.h.state("page")["last_error"])
        self.h.set(); self.h.run()  # recovers with the same content: still no change
        self.assertEqual(self.h.posts, [])
        self.assertIsNone(self.h.state("page")["last_error"])

    def test_error_between_two_sightings_does_not_reset_pending(self):
        self.h.set(md="# Prices\n$0.020\n"); self.h.run()
        self.h.bodies["https://e.test/p.md"] = urllib.error.URLError("down"); self.h.run()
        self.h.set(md="# Prices\n$0.020\n"); self.h.run()
        self.assertEqual(len(self.h.posts), 1)


class PayloadTests(unittest.TestCase):
    def test_payload_shape_and_auth_header_inputs(self):
        h = Harness(self); h.set(); h.run()
        h.set(rel_tag="v2", page="Entry B"); h.run(); h.run()
        self.assertEqual(len(h.posts), 2)
        url, secret, body = h.posts[0]
        self.assertEqual((url, secret), ("https://hook.test/w", "s3cret"))
        self.assertEqual(set(body), {"pages", "run_url"})
        self.assertEqual(body["run_url"], "https://github.com/o/r/actions/runs/7")
        for p in body["pages"] + h.posts[1][2]["pages"]:
            self.assertEqual(set(p), {"name", "url", "owner", "old_hash", "new_hash", "diff"})
            self.assertEqual(len(p["new_hash"]), 64)
            self.assertLessEqual(len(p["diff"].splitlines()), 40)

    def test_one_post_per_run_with_all_changes(self):
        h = Harness(self); h.set(); h.run()
        h.set(md="new\n"); h.run()
        h.set(rel_tag="v2", md="new\n"); h.run()
        h.run()
        self.assertEqual([[p["name"] for p in b["pages"]] for _, _, b in h.posts], [["rel", "md"]])

    def test_diff_capped_at_40_lines(self):
        d = w.diff_lines("\n".join(map(str, range(200))), "\n".join(f"x{i}" for i in range(200)), "p")
        self.assertEqual(len(d.splitlines()), 40)
        self.assertIn("more diff lines", d.splitlines()[-1])

    def test_http_post_sets_bearer_and_json(self):
        captured = {}

        class Resp:
            status = 204
            def __enter__(self): return self
            def __exit__(self, *a): return False

        opener = Mock()
        def open_request(req, timeout):
            captured.update(h=dict(req.header_items()), m=req.get_method())
            return Resp()

        opener.open.side_effect = open_request
        with patch.object(w.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(w.http_post("https://hook.test", "abc", b"{}"), 204)
        self.assertEqual(captured["m"], "POST")
        self.assertEqual(captured["h"]["Authorization"], "Bearer abc")
        self.assertEqual(captured["h"]["Content-type"], "application/json")


class SecretAndOutboxTests(unittest.TestCase):
    def test_missing_secret_skips_post_keeps_state_and_outbox(self):
        h = Harness(self); h.set(); h.run(env={})
        h.set(rel_tag="v2"); rc = h.run(env={})
        self.assertEqual(rc, 0)
        self.assertEqual(h.posts, [])
        self.assertEqual(json.loads((h.root / "state" / "outbox.json").read_text())[0]["name"], "rel")
        self.assertEqual(h.state("rel")["hash"], w.sha(w.extract({"kind": "release", "fields": ["tag_name", "name"]}, rel("v2"))))
        h.run()  # secrets present now: outbox goes out, then clears
        self.assertEqual(len(h.posts), 1)
        self.assertFalse((h.root / "state" / "outbox.json").exists())

    def test_post_failure_keeps_outbox(self):
        h = Harness(self); h.set(); h.run()
        h.post_status = 500
        h.set(rel_tag="v2"); h.run()
        self.assertTrue((h.root / "state" / "outbox.json").exists())

    def test_warning_never_contains_secret_values(self):
        ok, msg = w.deliver([{"name": "a"}], "", {"PAGE_WATCH_WEBHOOK_URL": "https://hook.test/zzz"}, lambda *a: 200)
        self.assertFalse(ok)
        self.assertIn("PAGE_WATCH_WEBHOOK_SECRET", msg)
        self.assertNotIn("hook.test", msg)

    def test_dry_run_writes_and_sends_nothing(self):
        h = Harness(self); h.set(); h.run(dry=True)
        self.assertFalse((h.root / "state").exists())
        self.assertEqual(h.posts, [])

    def test_dry_run_with_queue_preserves_files(self):
        h = Harness(self); h.set(); h.run(env={})
        h.set(rel_tag="v2"); h.run(env={})
        state = h.root / "state"
        before = {p.name: p.read_bytes() for p in state.iterdir()}
        with patch("builtins.print"):
            h.run(dry=True)
        self.assertEqual({p.name: p.read_bytes() for p in state.iterdir()}, before)
        self.assertEqual(h.posts, [])

    def test_invalid_webhook_url_queues_changes(self):
        h = Harness(self); h.set(); h.run()
        h.set(rel_tag="v2")
        with patch.object(h, "post", side_effect=ValueError("invalid endpoint")):
            self.assertEqual(h.run(), 0)
        self.assertTrue((h.root / "state" / "outbox.json").exists())


class TransportTests(unittest.TestCase):
    def test_fetch_auth_is_scoped_to_initial_github_request(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": "fixture"}, clear=True):
            for host in ("api.github.com", "elsewhere.test"):
                opener = MagicMock()
                response = opener.open.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = b"text"
                response.headers.get_content_charset.return_value = None
                with patch.object(w.urllib.request, "build_opener", return_value=opener) as build:
                    self.assertEqual(w.http_fetch(f"https://{host}/page"), "text")
                request = opener.open.call_args.args[0]
                self.assertEqual(request.has_header("Authorization"), host == "api.github.com")
                handler = build.call_args.args[0]
                redirected = handler.redirect_request(request, None, 302, "", {}, "https://other.test/")
                self.assertFalse(redirected.has_header("Authorization"))
                with self.assertRaises(ValueError):
                    handler.redirect_request(request, None, 302, "", {}, "http://other.test/")

    def test_non_https_urls_are_rejected_before_opening(self):
        with patch.object(w.urllib.request, "build_opener") as build:
            with self.assertRaises(ValueError):
                w.http_fetch("file:///unused")
            with self.assertRaises(ValueError):
                w.http_post("http://hook.test/", "fixture", b"{}")
        build.assert_not_called()

    def test_webhook_redirect_is_rejected(self):
        with patch.object(w.urllib.request, "build_opener") as build:
            w.http_post("https://hook.test/", "fixture", b"{}")
        handler = build.call_args.args[0]
        request = build.return_value.open.call_args.args[0]
        self.assertIsNone(handler.redirect_request(request, None, 302, "", {}, "https://other.test/"))

    def test_response_size_is_bounded(self):
        with patch.object(w, "MAX_RESPONSE_BYTES", 3), patch.object(w.urllib.request, "build_opener") as build:
            response = build.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b"four"
            with self.assertRaises(w.ExtractError):
                w.http_fetch("https://page.test/")
            response.read.assert_called_once_with(4)


class StateFileTests(unittest.TestCase):
    def test_state_files_are_private_and_replaced(self):
        h = Harness(self); h.set(); h.run()
        path = h.root / "state" / "rel.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        previous = path.open("rb")
        with previous:
            h.set(rel_tag="v2"); h.run(env={})
            self.assertNotEqual(previous.read(), path.read_bytes())
        self.assertEqual((path.parent / "outbox.json").stat().st_mode & 0o777, 0o600)

    def test_symbolic_link_snapshot_is_rejected(self):
        h = Harness(self); h.set(); h.run()
        target = h.root / "outside.txt"
        target.write_text("untouched")
        link = h.root / "state" / "md.pending.txt"
        link.symlink_to(target)
        h.set(md="changed")
        with self.assertRaisesRegex(SystemExit, "symbolic links"):
            h.run()
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), "untouched")


class PagesFileTests(unittest.TestCase):
    def test_repo_pages_yaml_is_valid(self):
        pages = w.load_pages(Path(__file__).resolve().parent.parent / "pages.yaml")
        self.assertEqual(len(pages), 6)
        for p in pages:
            self.assertIn(p["kind"], {"release", "markdown", "json", "html"})

    def test_invalid_or_ambiguous_names_are_rejected(self):
        h = Harness(self)
        path = h.root / "pages.yaml"
        for name in ("../outside", "/outside", "md.pending", "outbox", "MD"):
            with self.subTest(name=name):
                path.write_text(PAGES_YAML + f"  - {{name: {name}, url: https://e.test/, owner: test, kind: html}}\n")
                with self.assertRaises(SystemExit):
                    w.load_pages(path)

    def test_invalid_config_gets_safe_diagnostic(self):
        h = Harness(self)
        path = h.root / "pages.yaml"
        for content in ("", "pages: [", "pages: [null]", PAGES_YAML.replace("fields: [tag_name, name]", "fields: 42")):
            with self.subTest(content=content):
                path.write_text(content)
                with self.assertRaisesRegex(SystemExit, "^pages.yaml:"):
                    w.load_pages(path)

    def test_release_requires_string_tag(self):
        with self.assertRaises(w.ExtractError):
            w.extract_release('{"tag_name": 42}', ["tag_name"])


if __name__ == "__main__":
    unittest.main()
