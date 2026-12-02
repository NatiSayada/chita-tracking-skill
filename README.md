# chita-tracking

An agent skill + CLI for tracking **Chitadelivery** (`chitadelivery-cx.com`) parcel
deliveries: list the packages on an account, show a parcel's full status timeline,
and diff what changed since the last check.

Built by reading the Courier's own web app traffic — it uses the same JSON endpoints
the site does, so there is no scraping and no browser needed.

```
$ python3 scripts/chita.py packages
104697494    open      באספקה                   02/12/2026 07:49:39 vendor Order#157120
             pickup: סופר לב (בן יהודה 14, באר שבע)
```

## Install

As an agent skill, drop the folder where your agent looks for skills, e.g.:

```bash
git clone https://github.com/NatiSayada/chita-tracking-skill ~/dev/chita-tracking-skill
ln -s ~/dev/chita-tracking-skill ~/.claude/skills/chita-tracking
```

Requirements: Python 3.10+ (stdlib only, no dependencies).

## Usage

| Command | What it does |
|---|---|
| `login <phone>` | Sends an SMS code, remembers the `pinId` |
| `verify <code>` | Finishes the login and stores the session |
| `status` | Login state + access-token expiry |
| `logout` | Deletes local tokens |
| `packages [--all] [--json]` | Open parcels (or all of them) with the latest status |
| `watch <random_id\|tracking link>` | Track a parcel from now on, no login needed |
| `unwatch <ship_no\|random_id>` | Stop tracking a watched parcel |
| `show <ship_no\|random_id> [--json]` | Full status timeline for one parcel |
| `track <random_id> [--json]` | Public lookup, no login required |
| `changes [--json]` | Only what moved since the previous check |

SMS-free, for a parcel whose tracking id/link you already have:

```bash
python3 scripts/chita.py watch 'https://chitadelivery-cx.com/tracking-information?random_id=112233445566778'
python3 scripts/chita.py changes
```

Full account mode (finds new orders on its own):

```bash
python3 scripts/chita.py login 050-000-0000
python3 scripts/chita.py verify 123456
python3 scripts/chita.py packages
python3 scripts/chita.py show 104697494
python3 scripts/chita.py changes --json
```

## How it works

| Endpoint | Auth |
|---|---|
| `POST /usersapi/Authentication/SendOtpPinCode` | none (sends SMS) |
| `POST /usersapi/Authentication/VerifyOtpPinCode` | none (returns JWT + refresh token) |
| `POST /usersapi/Authentication/RefreshToken` | stored token + refresh token |
| `GET /usersapi/Packages/GetPackages` | `Bearer <account JWT>` |
| `GET /usersapi/Packages/GetPackageByRandom` | `Bearer <self-signed JWT>` |

The account JWT lasts ~24 hours. The service's `RefreshToken` endpoint rejects every
refresh token, including a freshly issued one, so a login is effectively daily —
but it is not required to keep tracking: the web app signs its own short-lived
`{random, iat, exp}` JWT with a key that ships in its frontend bundle, and the CLI
does the same. Once a parcel's `random_id` is known (from `packages` or the app's
tracking link), `track` needs no account at all, and `packages`/`changes` fall back
to it when the session is gone. Only parcels created after the last login stay
invisible until the next one, unless you `watch` them.

`watch` keeps a list of ids in the state file and feeds them through public
tracking forever, so a monitor can run with no credentials at all — only the
parcel's `random_id` (from the app's package card or the shop's tracking link) is
needed.

`changes` stores a snapshot in `~/.chita/state.json` (mode `600`) and reports only
new statuses, newly seen parcels and delivered/canceled transitions. Override the
location with `CHITA_STATE_DIR`.

## Tests

```bash
python3 -m venv .venv && .venv/bin/python -m unittest discover -s tests -v
```

## Notes

- Unofficial. The API is undocumented and may change without notice; the tool
  reports what the service says instead of guessing.
- `~/.chita/state.json` holds a live session — treat it like a password.
- `random_id` is a bearer key: anyone holding it can see the recipient's name,
  phone and address.
- Status text comes back in Hebrew; dates are `dd/mm/yyyy`.
