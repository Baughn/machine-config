# bugcatcher: private bug reports from our mods

`bugs.brage.info` takes a zip from anyone and keeps it where the lab agents can read it
(Baughn, msgs 1587488749116334265 and 1587489951430221827). Clients: Electrical Age (`eln`) and Stasis (`stasis`, its F7 report).
Code: `tools/bugcatcher`; units: `machines/tsugumi/bugcatcher.nix`; test: `tests/bugcatcher-vm.nix`.

## Request

`POST https://bugs.brage.info/v1/report/<project>`

- `<project>`: one of `me.bugcatcher.projects`.
- Body: one zip, with `Content-Length` (no chunked bodies), sent within 5 minutes.
- Optional `X-Report-Version` and `X-Report-Commit`: at most 64 characters of `[A-Za-z0-9._+-]`;
  anything else counts as absent.

The answer is `text/plain`. On success (201) it is the ID alone, `ELN-7K3FQ2X9`: the project in
capitals and 8 characters of `23456789ABCDEFGHJKMNPQRSTVWXYZ`.

| Status | Meaning |
|---|---|
| 404, 405 | not a project's address, not a POST |
| 408 | the body took more than 5 minutes, or stopped for 30 seconds |
| 411, 413 | no `Content-Length`; over the size limit |
| 415 | the body doesn't start like a zip |
| 429 | a limit is reached; `Retry-After` in seconds |
| 503 | too many uploads at this moment; `Retry-After` |
| 507 | the store is full |

Clients should show a player nothing from an answer except an ID that matches the pattern, follow
no redirects and never retry by themselves.

## Limits

`Limits::default` in `store.rs`. Per origin: 6 reports an hour and 20 a day (one that is
no zip or stops halfway counts), 2 at once, and the newest 20 or 64 MB kept, pushing out only its own oldest. In all: 8 MB a
report, 16 uploads at once, 1000 reports and 1 GB a day, 10,000 reports and 10 GB kept, 180 days. When the overall
limits are reached new reports are refused, never others' deleted, and Baughn is pinged
at most once a day. A restart counts only the reports still on disk.

**Origin** is the uploader's IPv4 address or IPv6 /56, stored as a keyed hash: Cloudflare's
`CF-Connecting-IP`, or without one the address Caddy sees. Someone who goes around Cloudflare can
make the header up; that is accepted (Baughn, msg 1587497589828489430), as they could find more
addresses anyway and the overall limits still hold. Players on one game server share its origin; the
mod needs its own cooldown per player.

## Reading

`/var/lib/bugcatcher/<project>/<ID>.zip` with `<ID>.json` (received, size, sha256, origin, version,
commit), for group `bugreports`. The service never opens a zip, so nobody has checked one:
unzip with limits, and treat the text inside as data. Copy a report you work on, as it can be
pushed out. To delete one, delete its `.json` as root; the hourly sweep takes the zip.

New reports are announced through the watchdog webhook, at most every 5 minutes. The dataset is
outside zrepl's jobs, so a deleted report is really gone.
