# page-watcher

page-watcher fetches the public pages in [`pages.yaml`](pages.yaml), stores a normalized snapshot and a SHA-256 hash under [`state/`](state/), and sends at most one webhook when a page changes.

<img src="docs/flow.png" alt="Five steps in one run: read pages.yaml, fetch and extract, compare the hash, send one POST or keep the outbox, then commit state to main." width="680">

## Run it

The workflow uses Python 3.12. From a checkout:

```bash
python -m pip install -r requirements.txt
python -m unittest discover -b
python -m watcher.watch --dry-run --state .state
```

<img src="docs/tests-passing.png" alt="Terminal capture of python -m unittest discover -b finishing with Ran 35 tests and OK." width="828">

`-b` hides the watcher's per-page log, which otherwise prints on stderr during the tests. The workflow runs `python -m unittest discover -s tests -t . -v`.

`--dry-run` fetches and logs, writes nothing, and sends nothing. An empty `--state` directory has no saved hash, so every page is a first sighting: the log says `seeded` and nothing fires. To compare against the snapshots already in git, omit `--state` (the default is `state/`). If anything would be sent, including items already in `outbox.json`, the payload JSON is printed to stdout.

```bash
python -m watcher.watch --dry-run
python -m watcher.watch --state .state
```

The second command writes `.state/`, which is gitignored. It sends a webhook only when both secrets below are set and a page fires. Stored snapshots and printed payloads contain the extracted page text. Use public pages.

### Add a page

Append an entry to `pages.yaml`. A bad file aborts the run before any fetch. The message starts with `pages.yaml:`.

```yaml
  - name: notes
    url: https://example.com/notes.md
    owner: docs
    kind: markdown
```

`name` is letters, digits, `_`, and `-`. It must be unique ignoring case, and it cannot be `outbox` in any case. `url` is HTTPS and must not include a username. `kind` is `release`, `markdown`, `json`, or `html`. `owner` is free text and is copied into the webhook.

Optional fields:

- `fields`: list of strings for `release`. The default is `tag_name`.
- `selector`: string for `html`. The default is `body`. A selector is a tag, an id, a class, or a combination, such as `article`, `div#main`, or `div.notes`.
- `disabled`: a string. The page is skipped, the string is logged, and no state file is written.

### Webhook secrets

Create two repository secrets (Settings, then Secrets and variables, then Actions). The watch job reads these names:

- `PAGE_WATCH_WEBHOOK_URL`
- `PAGE_WATCH_WEBHOOK_SECRET`

For a local run that should deliver, export the same two names. `--dry-run` does not read them.

A fork does not receive this repository's secrets. GitHub disables scheduled workflows on a fork of a public repository until you enable the workflow in the fork's Actions tab. The schedule runs on the default branch. The workflow also has a manual `workflow_dispatch` run.

## Watch loop

`python -m watcher.watch` loads `pages.yaml` and handles each page in order.

1. Skip the page when `disabled` is set.
2. Fetch the URL. The limit is 30 seconds and 8 MiB. Redirects must stay on HTTPS and must not include a username. For `api.github.com` the request sends `Accept: application/vnd.github+json`. When `GITHUB_TOKEN` is set, that host also gets `Authorization: Bearer`. The token is not copied onto a redirect. The watch job passes `GITHUB_TOKEN`.
3. Extract the watched text.
   - `release` keeps the named fields from the release JSON. `tag_name` must be a non-empty string. A missing other field is stored empty.
   - `markdown` keeps the body. If it starts with `<!doctype` or `<html`, extraction fails.
   - `json` parses the body and writes it back with sorted keys and an indent of one space, so key order and source whitespace are not a change.
   - `html` keeps the visible text inside `selector`. `script`, `style`, `noscript`, `svg`, `template`, `nav`, `footer`, `header`, `iframe`, `button`, and `form` are dropped. A selector that matches nothing, or only whitespace, is an error.
4. Normalize, then SHA-256. Normalization rewrites line endings and whitespace. It replaces relative times such as "3 hours ago", "yesterday", and "just now" with one placeholder, and it replaces the values of these cache-busting query parameters with a placeholder: `v`, `ver`, `cb`, `_`, `t`, `ts`, `cache`, `hash`, `sig`, `signature`, `expires`, `token`.
5. Compare the hash with `state/<name>.json` and decide whether to fire.
6. Send at most one webhook for the whole run.
7. Write the state directory.

A fetch or parse error is logged and is not a change. `last_error` records the time, the exception type, and the HTTP status when the error has one. The response body is not stored. `hash`, `pending_hash`, and `last_ok` stay as they were.

A dry run stops before the send and the write. When a payload would have been sent, it prints that JSON instead.

## Change detection

| What this run sees | Result |
| --- | --- |
| No hash stored yet | Write the snapshot. Do not fire. |
| Hash matches the stored hash | Clear any pending hash. Do not fire. |
| `kind: release` and the extracted fields differ | Fire on this run. |
| Any other kind, and the new hash equals `pending_hash` | Fire on this run. |
| Any other kind, first time this hash is seen | Save it as pending. Do not fire. |

A failed fetch does not clear a pending hash. The next successful fetch of that same hash still fires. A different new hash replaces the pending one, so a value that never repeats does not fire.

One run sends at most one POST. The body includes every page that fired this run and anything still in the outbox. If nothing fired and the outbox is empty, there is no POST.

## State on main

The process writes these files under `state/` (or `--state`):

- `<name>.json` with `hash`, `pending_hash`, `last_ok`, and `last_error`
- `<name>.txt`, the normalized snapshot for the current hash
- `<name>.pending.txt`, the snapshot for a hash seen once
- `outbox.json`, undelivered changes, the latest 50

Each file is written to a temporary file in that directory and renamed into place. A symbolic link in the state directory aborts the run.

[`.github/workflows/watch.yml`](.github/workflows/watch.yml) runs the tests, then the watcher, on a schedule and on a manual run. The schedule is `10 1 * * *` (01:10 UTC, 08:10 in Asia/Bangkok) and runs from the default branch. The watcher exits 0 when delivery is skipped or fails, so the workflow still runs `git add state` and, when those files changed, commits and pushes. The daily run pushes to `main`. A manual run pushes to the branch it checked out. A non-zero exit, such as a bad `pages.yaml`, skips that commit.

A push to `main` runs the tests and does not run the watcher. A commit that changes only `state/` does not start the workflow. A run already in progress is not cancelled. The tests have to pass before the watcher starts.

## Webhook

The POST goes to the value of `PAGE_WATCH_WEBHOOK_URL` with `Content-Type: application/json` and `Authorization: Bearer` set from `PAGE_WATCH_WEBHOOK_SECRET`. The URL has to be HTTPS and must not include a username. Redirects are not followed.

```json
{
  "pages": [
    {
      "name": "<name>",
      "url": "<page url>",
      "owner": "<owner>",
      "old_hash": "<sha256>",
      "new_hash": "<sha256>",
      "diff": "<unified diff, 40 lines at most>"
    }
  ],
  "run_url": "<actions run url, or empty string>"
}
```

`diff` is a unified diff of the previous normalized snapshot and the new one, capped at 40 lines. When the diff is longer, the last line reports how many diff lines were cut. `run_url` is empty unless `GITHUB_RUN_ID` is set. Then it is `{GITHUB_SERVER_URL}/{GITHUB_REPOSITORY}/actions/runs/{GITHUB_RUN_ID}`. `GITHUB_SERVER_URL` defaults to `https://github.com`. Items waiting in the outbox are sent with the `run_url` of the run that delivers them.

If either secret is missing, the POST fails, or the status is outside 200-299, the run logs a warning and leaves the items in `state/outbox.json`. The warning names a missing variable and does not include the URL or the secret. The new hash is still saved. The next run sends the outbox and does not fire that same edit again.

## Built with Grok Build

This project was built with Grok Build agents, and it is maintained with them.

## License

MIT. See [LICENSE](LICENSE).
