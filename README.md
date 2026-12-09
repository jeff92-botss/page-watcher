# page-watcher

Daily check (08:10 Asia/Bangkok) of the pages in `pages.yaml`. It sends at most one webhook per run for new or queued changes.

- Kinds: `release` (GitHub release JSON fields), `markdown`, `json` (canonical), `html` (text inside a selector; script/style/nav/header/footer dropped).
- Noise filter: relative dates ("3 hours ago"), cache-buster query values and whitespace are normalized before hashing.
- Fire rule: `release` fires when the configured release fields change. Every other kind fires only when the same new hash shows up on two consecutive successful observations. Fetch and parse errors leave pending observations intact.
- A fetch or parse error is logged per page and is never a change.
- The first sighting seeds state and never fires. Disabled pages carry their reason in `pages.yaml`.
- State lives in `state/`: `<name>.json` (hash, pending_hash, last_ok, last_error), `<name>.txt` (normalized snapshot), `<name>.pending.txt`, and `outbox.json` (changes not yet delivered).

## Webhook

At most one POST per run, including any queued changes:

```
POST $PAGE_WATCH_WEBHOOK_URL
Authorization: Bearer $PAGE_WATCH_WEBHOOK_SECRET
Content-Type: application/json

{"pages":[{"name","url","owner","old_hash","new_hash","diff"}], "run_url": "..."}
```

`diff` is a unified diff of the normalized text, capped at 40 lines. If either secret is missing or the POST fails, the run logs a warning, still commits state, and keeps the items in `state/outbox.json` for the next run.

Use HTTPS for page and webhook URLs. Webhook redirects count as delivery failures.

Repo secrets (Settings > Secrets and variables > Actions): `PAGE_WATCH_WEBHOOK_URL`, `PAGE_WATCH_WEBHOOK_SECRET`.

## Local

```
pip install -r requirements.txt
python -m unittest discover -s tests -t .
python -m watcher.watch --dry-run --state .state  # fetch and report; writes nothing, sends nothing
```

Use `--state .state` for ignored local state. GitHub Actions persists the default `state/` directory in Git. Use public page content and URLs for this workflow because snapshots and queued diffs can contain source data, and dry runs can print queued payloads.

Runs on GitHub Actions only; no paid services or extra infrastructure.
