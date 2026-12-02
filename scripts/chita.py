#!/usr/bin/env python3
"""Unofficial CLI for Chitadelivery (chitadelivery-cx.com) parcel tracking.

Reads the same endpoints the web app uses. Two ways to look at a package:

  * account mode  - log in once with an SMS code, then list every package tied
                    to the account (this is what `packages` / `changes` use).
  * public mode   - `track <random_id>` hits the tracking endpoint with a JWT
                    the web app signs client-side, so no login is required.

Stdlib only, no dependencies.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_URL = "https://chitadelivery-cx.com"

# Public signing key the web app ships in static/js/main.*.js for the
# unauthenticated tracking endpoint (/Packages/GetPackageByRandom). It signs a
# short-lived {random, iat, exp} token; it is not tied to any user account.
TRACKING_SIGNING_KEY = (
    b"Yh2k7QSu4l8CZg5p6X3Pna9L0Miy4D3Bvt0JVr87UcOj69Kqw5R2Nmf4FWs03Hdx"
)

TOKEN_TYPE = 2  # "web" token type the site sends with OTP verification
STATE_DIR = Path(os.environ.get("CHITA_STATE_DIR") or Path.home() / ".chita")
STATE_PATH = STATE_DIR / "state.json"


class ApiError(Exception):
    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# --------------------------------------------------------------------------- #
# transport
# --------------------------------------------------------------------------- #


def _http(method: str, path: str, *, token: str | None = None,
          body: object | None = None, timeout: int = 30) -> object:
    """Call the API and return the unwrapped `data` field."""
    headers = {"Accept": "application/json", "User-Agent": "chita-tracking-skill/1.0"}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(
        BASE_URL + path, data=payload, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw, status = response.read(), response.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read(), exc.code
        raise ApiError(status, _error_message(raw) or f"HTTP {status}") from None
    except urllib.error.URLError as exc:
        raise ApiError(None, f"network error: {exc.reason}") from None

    try:
        envelope = json.loads(raw.decode() or "{}")
    except json.JSONDecodeError:
        raise ApiError(status, f"unexpected response: {raw[:200]!r}") from None

    if not envelope.get("success"):
        raise ApiError(status, envelope.get("errorMessage") or "request failed")
    return envelope.get("data")


def _error_message(raw: bytes) -> str:
    try:
        envelope = json.loads(raw.decode() or "{}")
    except json.JSONDecodeError:
        return raw.decode(errors="replace").strip()[:200]
    if isinstance(envelope, dict):
        return envelope.get("errorMessage") or json.dumps(envelope)[:200]
    return json.dumps(envelope)[:200]


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    return json.loads(STATE_PATH.read_text() or "{}")


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    tmp.chmod(0o600)
    tmp.replace(STATE_PATH)


# --------------------------------------------------------------------------- #
# tokens
# --------------------------------------------------------------------------- #


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_tracking_token(random_id: str, lifetime: int = 3600) -> str:
    """Build the HS256 token the web app sends to GetPackageByRandom."""
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    now = int(time.time())
    claims = _b64url(
        json.dumps({"random": random_id, "iat": now, "exp": now + lifetime},
                   separators=(",", ":")).encode()
    )
    signature = hmac.new(
        TRACKING_SIGNING_KEY, f"{header}.{claims}".encode(), hashlib.sha256
    ).digest()
    return f"{header}.{claims}.{_b64url(signature)}"


def jwt_expiry(token: str) -> datetime | None:
    """Return the `exp` claim as an aware datetime, or None if unreadable."""
    try:
        claims = json.loads(_b64url_decode(token.split(".")[1]))
        return datetime.fromtimestamp(int(claims["exp"]), tz=timezone.utc)
    except Exception:
        return None


def _refresh_tokens(state: dict) -> str:
    """Exchange the stored refresh token for a fresh access token."""
    token, refresh = state.get("token"), state.get("refreshToken")
    if not token or not refresh:
        raise ApiError(401, "not logged in - run `login <phone>` to get an SMS code")
    try:
        data = _http(
            "POST",
            "/usersapi/Authentication/RefreshToken",
            body={"token": token, "refreshToken": refresh, "tokenType": TOKEN_TYPE},
        )
    except ApiError as exc:
        # The service refuses every refresh token we have thrown at it, even a
        # freshly issued one, so treat this as "the session is over".
        raise ApiError(exc.status, f"refresh rejected: {exc.message}") from None
    if isinstance(data, str):  # tolerate a bare token string
        data = {"token": data}
    if not data or not data.get("token"):
        raise ApiError(401, "refresh returned no token - log in again with `login <phone>`")
    state["token"] = data["token"]
    # The service rotates refresh tokens; keep the new one when it is handed out.
    state["refreshToken"] = data.get("refreshToken") or refresh
    save_state(state)
    return state["token"]


def _authed(method: str, path: str, state: dict, body: object | None = None) -> object:
    """Call an authenticated endpoint, refreshing once on 401."""
    token = state.get("token")
    if not token:
        raise ApiError(401, "not logged in - run `login <phone>` to get an SMS code")
    try:
        return _http(method, path, token=token, body=body)
    except ApiError as exc:
        if exc.status != 401:
            raise
    token = _refresh_tokens(state)
    return _http(method, path, token=token, body=body)


# --------------------------------------------------------------------------- #
# data shaping
# --------------------------------------------------------------------------- #


def normalize(package: dict) -> dict:
    """Collapse an API package into the fields worth showing."""
    statuses = [
        {
            "code": str(entry.get("status_code") or ""),
            "desc": entry.get("status_desc") or "",
            "date": entry.get("status_date") or "",
            "time": entry.get("status_time") or "",
        }
        for entry in package.get("status") or []
    ]
    pudo = package.get("pudo_destination_desc") or ""
    return {
        "ship_no": str(package.get("ship_no") or ""),
        "random_id": str(package.get("random_id") or ""),
        "order": package.get("ref1") or package.get("ref2") or "",
        "vendor": package.get("shm_makor") or "",
        "delivered": package.get("ship_delivered_yn") == "y",
        "canceled": package.get("ship_canceled_yn") == "y",
        "eta": package.get("estimated_delivery_date") or "",
        "pudo": pudo,
        "pudo_address": package.get("pudo_destination_address") or "",
        "pickup_until": package.get("pudo_return_date") or "",
        "hours": [
            {"day": entry.get("day_name") or "",
             "open": " ".join(part for part in (
                 _window(entry.get("from_hour_1"), entry.get("to_hour_1")),
                 _window(entry.get("from_hour_2"), entry.get("to_hour_2")),
             ) if part) or "closed"}
            for entry in package.get("openingHours") or []
        ],
        "recipient": package.get("shem_nimaan") or "",
        "statuses": statuses,
    }


def _window(start: str | None, end: str | None) -> str:
    return f"{start}-{end}" if start and end else ""


WEEKDAYS = ["א", "ב", "ג", "ד", "ה", "ו", "ש"]  # Sunday..Saturday, as the API names them


def _today_name() -> str:
    """Weekday letter for today, following the Israeli week (Sunday first)."""
    return WEEKDAYS[datetime.now().isoweekday() % 7]


def todays_hours(view: dict) -> str | None:
    """Pickup point hours for today."""
    day = _today_name()
    for entry in view["hours"]:
        if entry["day"] == day:
            return entry["open"]
    return None


def state_of(view: dict) -> str:
    if view["canceled"]:
        return "canceled"
    if view["delivered"]:
        return "delivered"
    return "open"


def last_status(view: dict) -> dict | None:
    return view["statuses"][-1] if view["statuses"] else None


def _stamp(status: dict) -> str:
    return f"{status['date']} {status['time']}".strip()


def status_key(status: dict) -> str:
    return f"{status['code']}|{status['date']}|{status['time']}|{status['desc']}"


def fetch_packages(state: dict) -> list[dict]:
    data = _authed("GET", "/usersapi/Packages/GetPackages", state) or []
    return [normalize(pkg) for pkg in data]


def fetch_public(random_id: str) -> dict:
    """No-login lookup of a single package by its `random_id`."""
    data = _http(
        "GET",
        "/usersapi/Packages/GetPackageByRandom",
        token=sign_tracking_token(random_id),
    )
    if isinstance(data, list):  # tolerate a list wrapper
        data = data[0] if data else {}
    return normalize(data or {})


def collect_views(state: dict) -> tuple[list[dict], str | None]:
    """Every package to show: the account's, plus locally watched ones.

    The account session dies after ~24h and the service's refresh endpoint rejects
    tokens even when they are fresh, so a login is really a daily thing. Packages
    remembered in the snapshot or registered with `watch` still have their
    `random_id`, which the public tracking endpoint accepts, so they keep being
    tracked without a session.
    Returns the views plus a warning to show the user (None when all was normal).
    """
    views: list[dict] = []
    warning = None
    try:
        views = fetch_packages(state)
    except ApiError as exc:
        if exc.status not in (400, 401):
            raise
        warning = exc

    # Merge parcels we already know about but the account did not return: ones the
    # user registered with `watch`, and ones seen during an earlier login.
    seen = {view["random_id"] for view in views}
    known = list(state.get("watched") or [])
    known += [view.get("random_id") for view in (state.get("snapshot") or {}).values()]
    for random_id in known:
        if not random_id or random_id in seen:
            continue
        seen.add(random_id)
        try:
            views.append(fetch_public(random_id))
        except ApiError:
            continue

    if warning is not None:
        hint = ("run `login <phone>` for an SMS code, or `watch <random_id>` to track "
                "a parcel without one")
        if not views:
            if "not logged in" in warning.message:
                raise ApiError(warning.status, hint) from None
            raise ApiError(warning.status, f"session expired ({warning.message}) - {hint}") from None
        return views, (
            f"no usable account session; showing the {len(views)} package(s) tracked "
            "locally. Run `login <phone>` to pick up newly created packages."
        )
    return views, None


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #


def render_packages(views: list[dict], show_all: bool = False) -> str:
    rows = views if show_all else [v for v in views if state_of(v) == "open"]
    if not rows:
        return "No packages found." if show_all else "No open packages."
    order = {"open": 0, "delivered": 1, "canceled": 2}
    rows = sorted(rows, key=lambda v: (order[state_of(v)], v["ship_no"]), reverse=False)

    lines = []
    for view in rows:
        last = last_status(view)
        when = _stamp(last) if last else "-"
        what = last["desc"] if last else "-"
        lines.append(
            f"{view['ship_no']:<12} {state_of(view):<9} {what:<24} {when:<19} "
            f"{view['vendor']} {view['order']}".rstrip()
        )
        if view["pudo"]:
            lines.append(f"{'':<12} pickup: {view['pudo']} ({view['pudo_address']})")
        if view["eta"]:
            lines.append(f"{'':<12} eta: {view['eta']}")
    return "\n".join(lines)


def render_detail(view: dict) -> str:
    lines = [
        f"{view['ship_no']}  {view['order']}  {view['vendor']}".strip(),
        f"state: {state_of(view)}"
        + (f" · eta: {view['eta']}" if view["eta"] else "")
        + (f" · recipient: {view['recipient']}" if view["recipient"] else ""),
    ]
    if view["pudo"]:
        address = f" ({view['pudo_address']})" if view["pudo_address"] else ""
        lines.append(f"pickup point: {view['pudo']}{address}")
        hours = todays_hours(view)
        if hours:
            lines.append(f"hours today: {hours}")
        if view["pickup_until"]:
            lines.append(f"returned to sender after: {view['pickup_until']}")
    if view["statuses"]:
        lines.append("")
        lines.append("timeline:")
        for status in view["statuses"]:
            lines.append(f"  {_stamp(status):<19} [{status['code']:>2}] {status['desc']}")
    else:
        lines.append("")
        lines.append("timeline: no status events yet")
    return "\n".join(lines)


def diff_snapshots(previous: dict, current: dict) -> dict:
    """Compare stored snapshot with a fresh one; report only what moved."""
    events = []
    for ship_no, view in current.items():
        before = previous.get(ship_no)
        if before is None:
            events.append({"ship_no": ship_no, "kind": "new",
                           "view": view, "status": last_status(view)})
            continue
        seen = {status_key(s) for s in before.get("statuses", [])}
        for status in view["statuses"]:
            if status_key(status) not in seen:
                events.append({"ship_no": ship_no, "kind": "status",
                               "view": view, "status": status})
        for flag in ("delivered", "canceled"):
            if view[flag] and not before.get(flag):
                events.append({"ship_no": ship_no, "kind": flag,
                               "view": view, "status": last_status(view)})
    return {"events": events, "gone": sorted(set(previous) - set(current))}


def render_changes(result: dict, checked_at: str, tracked: int = 0) -> str:
    events, gone = result["events"], result["gone"]
    if not events and not gone:
        if checked_at == "never":
            return f"Baseline recorded - {tracked} parcel(s) tracked, nothing to diff yet."
        return f"No changes since the previous check ({checked_at})."
    lines = [f"{len(events)} change(s) since the previous check ({checked_at}):"]
    for event in events:
        view, status = event["view"], event["status"]
        head = f"{view['ship_no']} {view['vendor']} {view['order']}".strip()
        if status is None:
            lines.append(f"[{head}] appeared with no status yet")
        elif event["kind"] == "new":
            lines.append(f"[{head}] new package - {status['desc']} ({_stamp(status)})")
        elif event["kind"] == "status":
            lines.append(f"[{head}] {status['desc']} ({_stamp(status)})")
        elif event["kind"] == "delivered":
            lines.append(f"[{head}] delivered")
        elif event["kind"] == "canceled":
            lines.append(f"[{head}] canceled")
    for ship_no in gone:
        lines.append(f"[{ship_no}] no longer listed")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #


def cmd_login(args: argparse.Namespace) -> int:
    state = load_state()
    data = _http("POST", "/usersapi/Authentication/SendOtpPinCode",
                 body={"phoneNumber": args.phone}) or {}
    state["pending"] = {"phone": args.phone, "pinId": data.get("pinId")}
    save_state(state)
    print(f"SMS code sent to {args.phone}.")
    print(f"pinId: {data.get('pinId')}  (saved; next: verify <code>)")
    if data.get("lastTimeSent"):
        print(f"previous code sent at: {data['lastTimeSent']}")
    if data.get("isUserExist") is False:
        print("warning: this phone is not registered on the account")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    state = load_state()
    pending = state.get("pending") or {}
    phone, pin_id = args.phone or pending.get("phone"), pending.get("pinId")
    if not phone or not pin_id:
        print("No pending login - run `login <phone>` first.", file=sys.stderr)
        return 2
    data = _http(
        "POST",
        "/usersapi/Authentication/VerifyOtpPinCode",
        body={"pinCode": args.code, "pinId": pin_id, "phoneNumber": phone,
              "tokenType": TOKEN_TYPE, "isMailingConfirmation": False},
    ) or {}
    if not data.get("authenticated") or not data.get("token"):
        print("Verification failed - request a new code with `login <phone>`.", file=sys.stderr)
        return 1
    state.pop("pending", None)
    state["phone"] = phone
    state["token"] = data["token"]
    state["refreshToken"] = data.get("refreshToken") or ""
    save_state(state)
    print("Logged in.")
    return _print_token_status(state)


def _print_token_status(state: dict) -> int:
    token = state.get("token")
    if not token:
        print("Not logged in. Run `login <phone>`.")
        return 0
    expiry = jwt_expiry(token)
    if expiry is None:
        print("Logged in (token expiry unknown).")
        return 0
    days = (expiry - datetime.now(timezone.utc)).total_seconds() / 86400
    state_text = "expired" if days <= 0 else f"valid for {days:.1f} more day(s)"
    print(f"Logged in as {state.get('phone', '?')} - access token {state_text} "
          f"(expires {expiry:%Y-%m-%d %H:%M} UTC).")
    if days <= 3:
        print("When this token expires, already-seen packages keep being tracked from "
              "~/.chita/state.json, but new orders need `login <phone>` again "
              "(the service's refresh endpoint rejects every refresh token).")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    return _print_token_status(load_state())


def cmd_logout(args: argparse.Namespace) -> int:
    state = load_state()
    for key in ("token", "refreshToken", "phone", "pending"):
        state.pop(key, None)
    save_state(state)
    print("Logged out (local tokens deleted).")
    return 0


def cmd_packages(args: argparse.Namespace) -> int:
    views, warning = collect_views(load_state())
    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    if args.json:
        if not args.all:
            views = [view for view in views if state_of(view) == "open"]
        print(json.dumps(views, indent=2, ensure_ascii=False))
    else:
        print(render_packages(views, show_all=args.all))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    ref = args.ref.strip()
    state = load_state()
    view = None
    if state.get("token"):
        for candidate in fetch_packages(state):
            if ref in (candidate["ship_no"], candidate["random_id"]):
                view = candidate
                break
    if view is None:  # fall back to the public tracking endpoint
        view = fetch_public(ref)
    if not view.get("ship_no") and not view.get("statuses"):
        print(f"No package found for {ref}.", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(view, indent=2, ensure_ascii=False))
    else:
        print(render_detail(view))
    return 0


def cmd_track(args: argparse.Namespace) -> int:
    view = fetch_public(args.random_id.strip())
    if args.json:
        print(json.dumps(view, indent=2, ensure_ascii=False))
    else:
        print(render_detail(view))
    return 0


def extract_random_id(ref: str) -> str:
    """Pull a random_id out of a tracking URL or a pasted value."""
    named = re.search(r"random[_a-zA-Z]*=(\d+)", ref)
    if named:
        return named.group(1)
    digits = re.search(r"\d{10,}", ref)
    return digits.group(0) if digits else ref.strip()


def cmd_watch(args: argparse.Namespace) -> int:
    random_id = extract_random_id(args.ref)
    try:
        view = fetch_public(random_id)
    except ApiError as exc:
        view = {}
        print(f"Tracking id rejected ({exc.message}).", file=sys.stderr)
    if not view.get("ship_no") and not view.get("statuses"):
        print(f"Nothing to track for {args.ref!r} - is that a tracking id?", file=sys.stderr)
        return 1

    state = load_state()
    watched = state.setdefault("watched", [])
    if random_id not in watched:
        watched.append(random_id)
    state.setdefault("snapshot", {})[view["ship_no"]] = view
    state.setdefault("last_check", None)
    save_state(state)
    print(f"Watching {view['ship_no']} ({view['order'] or 'no reference'}).")
    if last_status(view):
        print(f"  now: {last_status(view)['desc']} ({_stamp(last_status(view))})")
    return 0


def cmd_unwatch(args: argparse.Namespace) -> int:
    ref = args.ref.strip()
    state = load_state()
    watched = state.get("watched") or []
    match = next((rid for rid in watched if rid == ref), None)
    snapshot = state.get("snapshot") or {}
    ship_no = next(
        (no for no, view in snapshot.items()
         if ref in (no, view.get("random_id"))),
        None,
    )
    if match is None and ship_no is None:
        print(f"{ref} is not watched.", file=sys.stderr)
        return 1
    doomed = {match, ref, (snapshot.get(ship_no) or {}).get("random_id")}
    state["watched"] = [rid for rid in watched if rid not in doomed]
    if ship_no:
        state["snapshot"] = {no: view for no, view in snapshot.items() if no != ship_no}
    save_state(state)
    print(f"Stopped watching {ship_no or ref}.")
    return 0


def cmd_changes(args: argparse.Namespace) -> int:
    state = load_state()
    views, warning = collect_views(state)
    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    current = {view["ship_no"]: view for view in views}
    previous = state.get("snapshot") or {}
    checked_at = state.get("last_check") or "never"

    result = diff_snapshots(previous, current)
    state["snapshot"] = current
    state["last_check"] = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    save_state(state)

    if args.json:
        print(json.dumps({
            "previous_check": checked_at,
            "checked_at": state["last_check"],
            "changes": result["events"],
            "gone": result["gone"],
            "packages": current,
        }, indent=2, ensure_ascii=False))
    else:
        print(render_changes(result, checked_at, len(current)))
    return 0


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chita",
        description="Unofficial Chitadelivery package tracker.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("login", help="send an SMS login code to a phone number")
    p.add_argument("phone")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("verify", help="finish login with the SMS code")
    p.add_argument("code")
    p.add_argument("--phone", help="override the phone used in `login`")
    p.set_defaults(func=cmd_verify)

    sub.add_parser("status", help="show login state").set_defaults(func=cmd_status)
    sub.add_parser("logout", help="delete local tokens").set_defaults(func=cmd_logout)

    p = sub.add_parser("packages", help="list packages on the account")
    p.add_argument("--all", action="store_true", help="include closed and delivered")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_packages)

    p = sub.add_parser("show", help="full timeline for one package (ship_no or random_id)")
    p.add_argument("ref")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("track", help="public lookup by random_id, no login needed")
    p.add_argument("random_id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_track)

    p = sub.add_parser("watch", help="track a parcel by random_id or tracking link, no login")
    p.add_argument("ref")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("unwatch", help="stop tracking a watched parcel")
    p.add_argument("ref")
    p.set_defaults(func=cmd_unwatch)

    p = sub.add_parser("changes", help="what moved since the last check")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_changes)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ApiError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
