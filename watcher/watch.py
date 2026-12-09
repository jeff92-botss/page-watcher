"""page-watcher: fetch watched pages, detect real changes, POST one webhook.

Rules
- A fetch or parse error is logged and never treated as a change.
- First sighting of a page seeds state and never fires.
- kind=release fires as soon as the extracted release fields change.
- Every other kind fires only when the same new hash is seen on 2 runs in a row.
- At most ONE POST per run. No change means no POST.
- Missing webhook secrets: skip the POST, log a warning, keep the items in
  state/outbox.json so they go out on the next run that has secrets.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import http.client
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable

USER_AGENT = "page-watcher/1.0 (+https://github.com/jeff92-botss/page-watcher)"
MAX_DIFF_LINES = 40
OUTBOX_MAX = 50
TIMEOUT = 30
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- normalize

_REL_DATE = re.compile(
    r"\b(?:about\s+|over\s+|almost\s+)?(?:\d+|an?|one)\s+"
    r"(?:second|minute|hour|day|week|month|year)s?\s+ago\b",
    re.I,
)
_JUST_NOW = re.compile(r"\b(?:just now|yesterday|today)\b", re.I)
_CACHE_BUST = re.compile(r"([?&](?:v|ver|cb|_|t|ts|cache|hash|sig|signature|expires|token)=)[^&\s\"')]+", re.I)


def normalize(text: str) -> str:
    """Strip noise that changes without the page really changing."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = _REL_DATE.sub("<reldate>", text)
    text = _JUST_NOW.sub("<reldate>", text)
    text = _CACHE_BUST.sub(r"\1<x>", text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    out: list[str] = []
    for ln in lines:
        if not ln:
            continue
        out.append(ln)
    return "\n".join(out) + ("\n" if out else "")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- extractors

class ExtractError(Exception):
    pass


_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "nav", "footer", "header", "iframe", "button", "form"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_BLOCK = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "ul", "ol", "table", "pre", "blockquote", "dt", "dd", "br"}


class _RegionText(HTMLParser):
    """Collect visible text inside elements matching a simple selector.

    selector: "tag", "tag#id", "tag.classpart" or "#id" / ".classpart".
    Nested matches are only counted once.
    """

    def __init__(self, selector: str):
        super().__init__(convert_charrefs=True)
        m = re.fullmatch(r"([a-z0-9]*)(?:#([\w:-]+))?(?:\.([\w:\-\[\]]+))?", selector.strip(), re.I)
        if not m or not any(m.groups()):
            raise ExtractError(f"bad selector {selector!r}")
        tag, self.id, self.cls = m.groups()
        self.tag = (tag or "").lower()
        self.stack: list[tuple[str, bool, bool]] = []  # (tag, is_match, is_skip)
        self.depth_in = 0
        self.depth_skip = 0
        self.parts: list[str] = []
        self.matches = 0

    def _is_match(self, tag: str, attrs: dict) -> bool:
        if self.tag and tag != self.tag:
            return False
        if self.id and attrs.get("id") != self.id:
            return False
        if self.cls and self.cls not in (attrs.get("class") or "").split():
            return False
        return True

    def handle_starttag(self, tag, attrs):
        if tag in _VOID:
            if tag == "br" and self.depth_in and not self.depth_skip:
                self.parts.append("\n")
            return
        a = {k: (v or "") for k, v in attrs}
        is_match = self._is_match(tag, a)
        is_skip = tag in _SKIP_TAGS
        if is_match and not self.depth_in:
            self.matches += 1
        self.stack.append((tag, is_match, is_skip))
        if is_match:
            self.depth_in += 1
        if is_skip:
            self.depth_skip += 1
        if tag in _BLOCK and self.depth_in and not self.depth_skip:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        # pop to the matching tag (tolerates sloppy HTML)
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for t, is_match, is_skip in self.stack[i:]:
                    if is_match:
                        self.depth_in -= 1
                    if is_skip:
                        self.depth_skip -= 1
                del self.stack[i:]
                break
        if tag in _BLOCK and self.depth_in and not self.depth_skip:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.depth_in and not self.depth_skip:
            self.parts.append(data)


def extract_html_region(body: str, selector: str) -> str:
    p = _RegionText(selector)
    p.feed(body)
    p.close()
    if not p.matches:
        raise ExtractError(f"selector {selector!r} matched nothing")
    text = "".join(p.parts)
    if not text.strip():
        raise ExtractError(f"selector {selector!r} matched only empty text")
    return text


def extract_release(body: str, fields: list[str]) -> str:
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        raise ExtractError(f"release JSON did not parse: {e}") from None
    if not isinstance(data, dict) or not isinstance(data.get("tag_name"), str) or not data["tag_name"].strip():
        raise ExtractError("release JSON has no tag_name")
    return "".join(f"{f}: {data.get(f, '')}\n" for f in fields)


def extract_json(body: str) -> str:
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        raise ExtractError(f"JSON did not parse: {e}") from None
    return json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def extract(page: dict, body: str) -> str:
    kind = page["kind"]
    if kind == "release":
        text = extract_release(body, page.get("fields") or ["tag_name"])
    elif kind == "markdown":
        if body.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
            raise ExtractError("expected markdown, got HTML")
        text = body
    elif kind == "json":
        text = extract_json(body)
    elif kind == "html":
        text = extract_html_region(body, page.get("selector") or "body")
    else:
        raise ExtractError(f"unknown kind {kind!r}")
    norm = normalize(text)
    if not norm.strip():
        raise ExtractError("extracted text is empty")
    return norm


# ---------------------------------------------------------------- fetch

Fetcher = Callable[[str], str]


def _https_host(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise ValueError("expected an HTTPS URL without user information")
    return parsed.hostname


class _HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _https_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_fetch(url: str) -> str:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    host = _https_host(url)
    if host == "api.github.com":
        headers["Accept"] = "application/vnd.github+json"
    req = urllib.request.Request(url, headers=headers)
    token = os.environ.get("GITHUB_TOKEN")
    if host == "api.github.com" and token:
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(_HTTPSRedirect())
    with opener.open(req, timeout=TIMEOUT) as r:
        if r.status != 200:
            raise ExtractError(f"HTTP {r.status}")
        body = r.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ExtractError("response too large")
        return body.decode(r.headers.get_content_charset() or "utf-8", "replace")


# ---------------------------------------------------------------- state

@dataclass
class PageState:
    hash: str | None = None
    pending_hash: str | None = None
    last_ok: str | None = None
    last_error: str | None = None

    @classmethod
    def load(cls, d: dict) -> "PageState":
        return cls(**{k: d.get(k) for k in ("hash", "pending_hash", "last_ok", "last_error")})


class Store:
    def __init__(self, root: Path):
        self.root = root

    def _p(self, name: str) -> Path:
        path = self.root / name
        if path.is_symlink():
            raise SystemExit("state: symbolic links are unsupported")
        return path

    def state(self, pid: str) -> PageState:
        p = self._p(f"{pid}.json")
        return PageState.load(json.loads(p.read_text())) if p.exists() else PageState()

    def snapshot(self, pid: str, pending: bool = False) -> str:
        p = self._p(f"{pid}{'.pending' if pending else ''}.txt")
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def outbox(self) -> list[dict]:
        p = self._p("outbox.json")
        return json.loads(p.read_text()) if p.exists() else []


@dataclass
class Plan:
    """Everything one run decided; written to disk only when not a dry run."""
    writes: dict[str, str] = field(default_factory=dict)  # filename -> content
    deletes: set[str] = field(default_factory=set)
    fired: list[dict] = field(default_factory=list)
    log: list[str] = field(default_factory=list)


def diff_lines(old: str, new: str, name: str) -> str:
    d = list(difflib.unified_diff(old.splitlines(), new.splitlines(), f"{name} (old)", f"{name} (new)", n=1, lineterm=""))
    if len(d) > MAX_DIFF_LINES:
        extra = len(d) - (MAX_DIFF_LINES - 1)
        d = d[: MAX_DIFF_LINES - 1] + [f"... ({extra} more diff lines)"]
    return "\n".join(d)


def evaluate(pages: list[dict], store: Store, fetch: Fetcher, now: str) -> Plan:
    plan = Plan()
    for page in pages:
        pid = page["name"]
        if page.get("disabled"):
            plan.log.append(f"[{pid}] disabled: {page['disabled']}")
            continue
        st = store.state(pid)
        try:
            new_text = extract(page, fetch(page["url"]))
            new_hash = sha(new_text)
        except (OSError, ExtractError, ValueError, LookupError, RecursionError, http.client.HTTPException) as e:
            # team rule 10: a failed lookup is not evidence. Leave hash/pending alone.
            detail = f" HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else ""
            st.last_error = f"{now} {type(e).__name__}{detail}"
            plan.writes[f"{pid}.json"] = _dump(st)
            plan.log.append(f"[{pid}] WARN fetch/extract error, not a change: {st.last_error}")
            continue
        st.last_ok, st.last_error = now, None

        if st.hash is None:
            st.hash, st.pending_hash = new_hash, None
            plan.writes[f"{pid}.txt"] = new_text
            plan.deletes.add(f"{pid}.pending.txt")
            plan.log.append(f"[{pid}] seeded {new_hash[:8]}")
        elif new_hash == st.hash:
            if st.pending_hash:
                plan.log.append(f"[{pid}] back to known {new_hash[:8]}, pending {st.pending_hash[:8]} dropped")
            st.pending_hash = None
            plan.deletes.add(f"{pid}.pending.txt")
            plan.log.append(f"[{pid}] unchanged {new_hash[:8]}")
        elif page["kind"] == "release" or st.pending_hash == new_hash:
            old_text = store.snapshot(pid)
            plan.fired.append({
                "name": pid,
                "url": page["url"],
                "owner": page["owner"],
                "old_hash": st.hash,
                "new_hash": new_hash,
                "diff": diff_lines(old_text, new_text, pid),
            })
            plan.log.append(f"[{pid}] CHANGED {st.hash[:8]} -> {new_hash[:8]} (fires)")
            st.hash, st.pending_hash = new_hash, None
            plan.writes[f"{pid}.txt"] = new_text
            plan.deletes.add(f"{pid}.pending.txt")
        else:
            st.pending_hash = new_hash
            plan.writes[f"{pid}.pending.txt"] = new_text
            plan.log.append(f"[{pid}] new hash {new_hash[:8]} seen once; fires if seen again next run")
        plan.writes[f"{pid}.json"] = _dump(st)
    return plan


def _dump(st: PageState) -> str:
    return json.dumps(st.__dict__, indent=1, sort_keys=True) + "\n"


# ---------------------------------------------------------------- webhook

def build_payload(items: list[dict], run_url: str) -> dict:
    keys = ("name", "url", "owner", "old_hash", "new_hash", "diff")
    return {"pages": [{k: it[k] for k in keys} for it in items], "run_url": run_url}


Poster = Callable[[str, str, bytes], int]


def http_post(url: str, secret: str, body: bytes) -> int:
    _https_host(url)
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {secret}",
        "User-Agent": USER_AGENT,
    })
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=TIMEOUT) as r:
        return r.status


def deliver(items: list[dict], run_url: str, env: dict, post: Poster) -> tuple[bool, str]:
    """Return (sent, message). Never includes the URL or secret in the message."""
    if not items:
        return True, "no changes, no POST"
    url, secret = env.get("PAGE_WATCH_WEBHOOK_URL", ""), env.get("PAGE_WATCH_WEBHOOK_SECRET", "")
    if not url or not secret:
        missing = [n for n, v in (("PAGE_WATCH_WEBHOOK_URL", url), ("PAGE_WATCH_WEBHOOK_SECRET", secret)) if not v]
        return False, f"WARN {len(items)} change(s) not sent: missing secret(s) {', '.join(missing)}; kept in outbox"
    body = json.dumps(build_payload(items, run_url), ensure_ascii=False).encode("utf-8")
    try:
        status = post(url, secret, body)
    except (OSError, ValueError, http.client.HTTPException) as e:
        code = e.code if isinstance(e, urllib.error.HTTPError) else None
        return False, f"WARN webhook POST failed ({type(e).__name__}{' ' + str(code) if code else ''}); kept in outbox"
    if 200 <= status < 300:
        return True, f"webhook POST ok ({status}), {len(items)} page(s)"
    return False, f"WARN webhook POST returned {status}; kept in outbox"


# ---------------------------------------------------------------- main

def load_pages(path: Path) -> list[dict]:
    import yaml  # PyYAML, pinned in requirements.txt

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        raise SystemExit("pages.yaml: could not read valid YAML") from None
    if not isinstance(data, dict) or not isinstance(data.get("pages"), list):
        raise SystemExit("pages.yaml: expected a pages list")
    pages = data["pages"]
    names = set()
    for index, p in enumerate(pages, 1):
        prefix = f"pages.yaml: page {index}"
        if not isinstance(p, dict):
            raise SystemExit(f"{prefix} must be a mapping")
        for k in ("name", "url", "owner", "kind"):
            if not isinstance(p.get(k), str) or not p[k]:
                raise SystemExit(f"{prefix} requires a nonempty {k}")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", p["name"]) or p["name"].lower() == "outbox":
            raise SystemExit(f"{prefix} has an invalid or reserved name")
        if p["name"].lower() in names:
            raise SystemExit(f"{prefix} has a duplicate name")
        try:
            _https_host(p["url"])
        except ValueError:
            raise SystemExit(f"{prefix} requires an HTTPS URL without user information") from None
        if p["kind"] not in {"release", "markdown", "json", "html"}:
            raise SystemExit(f"{prefix} has an unsupported kind")
        fields = p.get("fields")
        if fields is not None and (not isinstance(fields, list) or not all(isinstance(f, str) for f in fields)):
            raise SystemExit(f"{prefix} requires a list of strings for fields")
        for k in ("selector", "disabled"):
            if p.get(k) is not None and not isinstance(p[k], str):
                raise SystemExit(f"{prefix} requires a string for {k}")
        names.add(p["name"].lower())
    return pages


def _write_state(path: Path, content: str) -> None:
    temporary = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    staged = Path(temporary.name)
    try:
        with temporary:
            temporary.write(content)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def apply(plan: Plan, store: Store, outbox: list[dict]) -> None:
    store.root.mkdir(parents=True, exist_ok=True)
    for name, content in plan.writes.items():
        _write_state(store._p(name), content)
    for name in plan.deletes - set(plan.writes):
        store._p(name).unlink(missing_ok=True)
    ob = store._p("outbox.json")
    if outbox:
        _write_state(ob, json.dumps(outbox[-OUTBOX_MAX:], indent=1, ensure_ascii=False) + "\n")
    else:
        ob.unlink(missing_ok=True)


def run(argv: list[str] | None = None, fetch: Fetcher = http_fetch, post: Poster = http_post, env: dict | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pages", default="pages.yaml")
    ap.add_argument("--state", default="state")
    ap.add_argument("--dry-run", action="store_true", help="fetch and report; write no state, send nothing")
    ap.add_argument("--now", default=None)
    a = ap.parse_args(argv)
    env = dict(os.environ) if env is None else env
    from datetime import datetime, timezone

    now = a.now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    store = Store(Path(a.state))
    pages = load_pages(Path(a.pages))
    plan = evaluate(pages, store, fetch, now)
    for line in plan.log:
        log(line)

    queued = store.outbox() + plan.fired
    run_url = ""
    if env.get("GITHUB_RUN_ID"):
        run_url = f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{env.get('GITHUB_REPOSITORY', '')}/actions/runs/{env['GITHUB_RUN_ID']}"

    if a.dry_run:
        log(f"DRY RUN: {len(plan.fired)} change(s) would fire, {len(queued) - len(plan.fired)} already in outbox; nothing written or sent")
        if queued:
            print(json.dumps(build_payload(queued, run_url or "dry-run"), indent=1, ensure_ascii=False))
        return 0

    sent, msg = deliver(queued, run_url, env, post)
    log(msg)
    apply(plan, store, [] if sent else queued)
    return 0


if __name__ == "__main__":
    sys.exit(run())
