---
name: chita-tracking
description: Track Chitadelivery (chitadelivery-cx.com) parcel deliveries — list the packages on the user's account, show a parcel's full status timeline, and diff what moved since the last check. Use this skill whenever the user asks about their Chitadelivery packages or a parcel from an Israeli shop, e.g. "where is my package", "did anything arrive", "is my delivery out for delivery", "which packages are still on the way", "track this shipment", or mentions chitadelivery / chita / שליח / חבילה / מעקב משלוח / לאסוף מהנקודה.
---

# Chitadelivery package tracking

Chitadelivery is an Israeli courier. Its web app talks to a plain JSON API at
`https://chitadelivery-cx.com`; `scripts/chita.py` uses the same endpoints from the
command line. Everything is stdlib Python 3 — there is nothing to install.

Run the script from this skill's directory:

```bash
python3 scripts/chita.py <command>
```

## Quick reference

| Task | Command |
|---|---|
| List packages still on the way | `packages` |
| List every package, including closed ones | `packages --all` |
| Full status timeline for one parcel | `show <ship_no or random_id>` |
| Look up a parcel without login | `track <random_id>` |
| Track a parcel from now on, no login | `watch <random_id or tracking link>` |
| Stop tracking a parcel | `unwatch <ship_no or random_id>` |
| What changed since the last check | `changes` |
| Login state and token expiry | `status` |
| First-time login | `login <phone>` then `verify <code>` |

Every command accepts `--json` where it makes sense (`packages`, `show`, `track`,
`changes`), so prefer `--json` when you need to reason over several parcels or
extract a field; use the text output when you are going to show the answer to the
user, since the formatting is already compact and aligned.

## Two ways to run

**Without a login (no SMS ever).** Ask the user for a package's tracking id or the
tracking link the shop sent them, then `watch <id>` it once. From then on `packages`
and `changes` read that parcel through public tracking and keep working forever —
the warning on stderr just says new orders will not appear on their own.

**With a login (only for discovering new orders).** One SMS code gives the full
account list, which is what "did I get anything new?" needs. Session details are
below; the two modes mix, and a login does not replace watched parcels.

## Logging in (only when needed)

`packages`, `show` and `changes` read the account when a session is available and
fall back to public tracking otherwise. `track` never needs a session.

Sessions last about a day and the service's refresh endpoint rejects every refresh
token (even one issued seconds earlier), so a login is a daily thing, not a
once-and-done. The user's phone gets an SMS, so the code has to come from them:

1. `python3 scripts/chita.py login <phone>` — sends the code and remembers the
   `pinId`. Do this when the user expects a *new* order (nothing known yet) or
   explicitly asks to refresh the full account list — not just because a session
   went stale.
2. Ask the user for the 6-digit code, then `python3 scripts/chita.py verify <code>`.

Never ask the user to paste a token, and never print the contents of
`~/.chita/state.json` — it holds their session and their package snapshot.

When the session is dead the commands still work: they print a `warning: no usable
account session; showing the N package(s) tracked locally` on stderr and answer from
the packages seen before, plus anything `watch`ed. Pass that limitation along
honestly — anything ordered *after* the last login (and never watched) is invisible
until a new login happens. If there is neither a session nor anything watched, the
command fails and offers both ways out: `login <phone>` or `watch <random_id>`.

## Reading the output

The API is Hebrew. Keep status text as the service sends it (it is what the user
sees in the app) and translate when you summarise. `status_desc` values you will
meet most:

| Code | Text | Meaning |
|---|---|---|
| 3 | הוקלד באתר | order typed in / created |
| 4, 5 | העמסה איסוף קבוע / מיועד להעמסה הבאה | queued for / loaded on the next pickup |
| 15 | משלוח נאסף | picked up from the sender |
| 21 | כניסה למחסן מיון | arrived at the sorting warehouse |
| 27 | באספקה | out for delivery |
| 29 | במרכז שירות | at a service centre |
| 99 | סגור | closed / collected |

Three flags decide what a parcel *is*, independent of the Hebrew text:
`ship_delivered_yn` (`delivered`), `ship_canceled_yn` (`canceled`), otherwise
`open`. So a parcel shows `delivered` in the state column while its last status
reads `סגור` — same thing, one is derived and one comes from the courier.

`packages` shows only open parcels by default, in text *and* with `--json`; add
`--all` for closed and delivered ones. That default is deliberate — the question
"where is my package" almost never means the parcel from last month.

`estimated_delivery_date` is usually empty, so don't promise the user a date that
is not in the output. When you need to answer "is it coming today?", go by code 27
(`באספקה`): that status means it left for delivery, and its timestamp is the
morning it happened.

A parcel headed for a pickup point (`pickup:` line, from `pudo_*`) carries the
point's `hours today` and `returned to sender after` — the date the parcel goes
back if nobody collects it. Text output shows them in `show`, and `--json` carries
them for `packages` too (`hours`, `pickup_until`). Mention both when the user is
the one who has to go pick it up.

## Where is it / is it coming today

Use `packages` for these — it shows the current state of everything open. The
question is about *now*, and `packages` answers it in one line per parcel, with the
latest status and its timestamp.

## Anything new since last time?

Use `changes`. It compares the account against the snapshot stored in
`~/.chita/state.json` and prints only what moved: newly seen parcels, new status
events, and delivered/canceled transitions. It rewrites the snapshot on every run,
so calling it twice with no activity between prints
`No changes since the previous check (...)` — which is *not* an answer to "where is
my package". If the user asks where something is or whether it arrives today, reach
for `packages` even if you just ran `changes`.

There is no scheduler in this skill: run `changes` when the user (or an automation
the user set up) asks, not in a loop.

## Gotchas

- `random_id` is a bearer tracking key — anyone holding it sees the recipient's
  name, phone and address. Don't paste it into public places.
- Responses contain the account holder's name, phone and address. Don't write them
  into shared docs, commits, or tickets.
- `track` works without login because the web app signs its own short-lived JWT
  with a key that ships in the frontend bundle. If the service rotates that key,
  everything offline starts failing while a live login still works, so say that the
  tool needs updating rather than reporting empty results.
- Dates arrive as `dd/mm/yyyy` (Israeli format), not `mm/dd/yyyy`.
- This is an undocumented private API. On a 404/500 or a shape change, say so
  plainly instead of guessing at the user's data.
