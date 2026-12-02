import base64
import hashlib
import hmac
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import chita  # noqa: E402


def b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def fake_token(exp_offset=30 * 86400):
    claims = {"userId": "1", "exp": int(chita.time.time()) + exp_offset}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"header.{body}.sig"


def package(ship_no="104697494", statuses=None, delivered="n", canceled="n", **extra):
    data = {
        "ship_no": ship_no,
        "random_id": extra.pop("random_id", "112233445566778"),
        "ref1": "Order#157120",
        "shm_makor": "vendor a",
        "ship_delivered_yn": delivered,
        "ship_canceled_yn": canceled,
        "estimated_delivery_date": "",
        "status": statuses if statuses is not None else [
            {"status_code": "3", "status_desc": "typed", "status_date": "15/10/2026",
             "status_time": "16:32:09"},
        ],
    }
    data.update(extra)
    return data


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = Path(self.tmp.name) / "state.json"
        for patch in (
            mock.patch.object(chita, "STATE_PATH", self.state_path),
            mock.patch.object(chita, "STATE_DIR", Path(self.tmp.name)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = chita.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class TrackingTokenTest(unittest.TestCase):
    def test_signature_verifies_and_payload_carries_random(self):
        token = chita.sign_tracking_token("887766554433221")
        header, claims, signature = token.split(".")
        expected = hmac.new(
            chita.TRACKING_SIGNING_KEY, f"{header}.{claims}".encode(), hashlib.sha256
        ).digest()
        self.assertEqual(b64url_decode(signature), expected)
        payload = json.loads(b64url_decode(claims))
        self.assertEqual(payload["random"], "887766554433221")
        self.assertEqual(payload["exp"] - payload["iat"], 3600)
        self.assertEqual(json.loads(b64url_decode(header))["alg"], "HS256")


class AuthTest(Base):
    def test_login_then_verify_stores_tokens(self):
        calls = []

        def fake_http(method, path, token=None, body=None, timeout=30):
            calls.append((method, path, body))
            if path.endswith("SendOtpPinCode"):
                return {"pinId": "p-1", "isUserExist": True}
            return {"authenticated": True, "token": fake_token(), "refreshToken": "r-1"}

        with mock.patch.object(chita, "_http", fake_http):
            code, out, _ = self.run_cli("login", "0500000000")
            self.assertEqual(code, 0)
            self.assertIn("p-1", out)
            self.assertEqual(chita.load_state()["pending"]["pinId"], "p-1")

            code, out, _ = self.run_cli("verify", "123456")
            self.assertEqual(code, 0)
            self.assertIn("Logged in as 0500000000", out)

        state = chita.load_state()
        self.assertEqual(state["refreshToken"], "r-1")
        self.assertNotIn("pending", state)
        self.assertEqual(calls[1][2]["pinId"], "p-1")
        self.assertEqual(calls[1][2]["tokenType"], 2)
        self.assertEqual(self.state_path.stat().st_mode & 0o777, 0o600)

    def test_verify_without_pending_login_errors(self):
        code, _, err = self.run_cli("verify", "123456")
        self.assertEqual(code, 2)
        self.assertIn("login", err)

    def test_expired_token_is_refreshed_once_and_rotated(self):
        chita.save_state({"phone": "0500000000", "token": "old", "refreshToken": "r-old"})
        new_token = fake_token()
        calls = []

        def fake_http(method, path, token=None, body=None, timeout=30):
            calls.append((path, token, body))
            if path.endswith("RefreshToken"):
                self.assertEqual(body, {"token": "old", "refreshToken": "r-old", "tokenType": 2})
                return {"token": new_token, "refreshToken": "r-new"}
            if token == "old":
                raise chita.ApiError(401, "unauthorized")
            return [package()]

        with mock.patch.object(chita, "_http", fake_http):
            code, out, _ = self.run_cli("packages")

        self.assertEqual(code, 0)
        self.assertIn("104697494", out)
        state = chita.load_state()
        self.assertEqual(state["token"], new_token)
        self.assertEqual(state["refreshToken"], "r-new")
        self.assertEqual([c[1] for c in calls], ["old", None, new_token])

    def test_failed_refresh_surfaces_login_hint(self):
        chita.save_state({"token": "old", "refreshToken": "r-old"})

        def fake_http(method, path, token=None, body=None, timeout=30):
            if path.endswith("RefreshToken"):
                raise chita.ApiError(400, "User Not Invalid")
            raise chita.ApiError(401, "unauthorized")

        with mock.patch.object(chita, "_http", fake_http):
            code, _, err = self.run_cli("packages")
        self.assertEqual(code, 1)
        self.assertIn("session expired (refresh rejected: User Not Invalid)", err)
        self.assertIn("login <phone>", err)

    def test_not_logged_in(self):
        code, _, err = self.run_cli("packages")
        self.assertEqual(code, 1)
        self.assertIn("login <phone>", err)
        self.assertIn("watch <random_id>", err)


class PackagesTest(Base):
    def test_open_packages_only_by_default(self):
        views = [
            chita.normalize(package("1", delivered="y", statuses=[
                {"status_code": "99", "status_desc": "closed", "status_date": "20/10/2026",
                 "status_time": "18:55:26"}])),
            chita.normalize(package("2", pudo_destination_desc="point", pudo_destination_address="st 1")),
        ]
        open_only = chita.render_packages(views)
        self.assertNotIn("delivered", open_only)
        self.assertTrue(any(line.startswith("2 ") for line in open_only.splitlines()))

        everything = chita.render_packages(views, show_all=True)
        self.assertTrue(any(line.startswith("1 ") for line in everything.splitlines()))
        self.assertIn("pickup: point (st 1)", everything)

    def test_json_output_is_the_shaped_view(self):
        with mock.patch.object(chita, "_http", lambda *a, **k: [package()]):
            chita.save_state({"token": fake_token(), "refreshToken": "r"})
            code, out, _ = self.run_cli("packages", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["ship_no"], "104697494")

    def test_json_follows_the_open_only_default(self):
        with mock.patch.object(chita, "_http", lambda *a, **k: [
            package("1", delivered="y"), package("2"),
        ]):
            chita.save_state({"token": fake_token(), "refreshToken": "r"})
            _, out, _ = self.run_cli("packages", "--json")
            self.assertEqual([p["ship_no"] for p in json.loads(out)], ["2"])
            _, out, _ = self.run_cli("packages", "--all", "--json")
            self.assertEqual([p["ship_no"] for p in json.loads(out)], ["1", "2"])

    def test_pickup_hours_and_return_date(self):
        view = chita.normalize(package(
            pudo_destination_desc="point",
            pudo_return_date="16/12/2026",
            openingHours=[
                {"day_name": "א", "from_hour_1": "08:00", "to_hour_1": "23:00",
                 "from_hour_2": "", "to_hour_2": ""},
                {"day_name": "ש", "from_hour_1": "", "to_hour_1": "",
                 "from_hour_2": "", "to_hour_2": ""},
            ],
        ))
        with mock.patch.object(chita, "_today_name", lambda: "א"):
            self.assertEqual(chita.todays_hours(view), "08:00-23:00")
        with mock.patch.object(chita, "_today_name", lambda: "ש"):
            self.assertEqual(chita.todays_hours(view), "closed")

        with mock.patch.object(chita, "_today_name", lambda: "א"):
            rendered = chita.render_detail(view)
        self.assertIn("returned to sender after: 16/12/2026", rendered)
        self.assertIn("hours today: 08:00-23:00", rendered)

    def test_show_matches_by_ship_no_and_falls_back_to_public(self):
        with mock.patch.object(chita, "_http", lambda *a, **k: [package()]):
            chita.save_state({"token": fake_token(), "refreshToken": "r"})
            code, out, _ = self.run_cli("show", "104697494")
        self.assertEqual(code, 0)
        self.assertIn("[ 3] typed", out)

        public_bodies = []

        def fake_http(method, path, token=None, body=None, timeout=30):
            public_bodies.append((path, token))
            if path.endswith("GetPackages"):
                return [package()]
            return package(ship_no="999", statuses=[
                {"status_code": "27", "status_desc": "in transit", "status_date": "19/10/2026",
                 "status_time": "08:16:50"}])

        with mock.patch.object(chita, "_http", fake_http):
            code, out, _ = self.run_cli("show", "111222333444555")
        self.assertEqual(code, 0)
        self.assertIn("in transit", out)
        self.assertIn("GetPackageByRandom", public_bodies[-1][0])


class OfflineFallbackTest(Base):
    """Without a live session the packages we already know keep being tracked."""

    def setUp(self):
        super().setUp()
        chita.save_state({
            "token": "stale", "refreshToken": "dead",
            "snapshot": {"104697494": chita.normalize(package())},
            "last_check": "2026-12-02 08:00",
        })

    def fake_http(self, method, path, token=None, body=None, timeout=30):
        if path.endswith("GetPackages") or path.endswith("RefreshToken"):
            raise chita.ApiError(400, "User Not Invalid")
        return package(statuses=[
            {"status_code": "27", "status_desc": "in transit", "status_date": "02/12/2026",
             "status_time": "07:49:39"},
        ])

    def test_packages_falls_back_and_warns_on_stderr(self):
        with mock.patch.object(chita, "_http", self.fake_http):
            code, out, err = self.run_cli("packages")
        self.assertEqual(code, 0)
        self.assertIn("104697494", out)
        self.assertIn("tracked locally", err)

    def test_changes_reports_movement_without_a_session(self):
        with mock.patch.object(chita, "_http", self.fake_http):
            code, out, err = self.run_cli("changes")
        self.assertEqual(code, 0)
        self.assertIn("in transit (02/12/2026 07:49:39)", out)
        self.assertIn("tracked locally", err)

    def test_nothing_known_and_no_session_is_a_real_error(self):
        chita.save_state({"token": "stale", "refreshToken": "dead"})
        with mock.patch.object(chita, "_http", self.fake_http):
            code, _, err = self.run_cli("packages")
        self.assertEqual(code, 1)
        self.assertIn("session expired", err)


class WatchTest(Base):
    """SMS-free mode: register a random_id once and never need a session."""

    def public_http(self, ship_no="700", statuses=None):
        def fake_http(method, path, token=None, body=None, timeout=30):
            if not path.endswith("GetPackageByRandom"):
                raise chita.ApiError(400, "User Not Invalid")
            return package(ship_no=ship_no, statuses=statuses)
        return fake_http

    def test_extract_random_id(self):
        self.assertEqual(
            chita.extract_random_id("https://chitadelivery-cx.com/tracking-information?random_id=112233445566778"),
            "112233445566778",
        )
        self.assertEqual(chita.extract_random_id("112233445566778"), "112233445566778")
        self.assertEqual(chita.extract_random_id("  112233445566778 "), "112233445566778")

    def test_watch_registers_parcel_without_login(self):
        with mock.patch.object(chita, "_http", self.public_http()):
            code, out, _ = self.run_cli("watch", "112233445566778")
        self.assertEqual(code, 0)
        self.assertIn("Watching 700", out)
        state = chita.load_state()
        self.assertEqual(state["watched"], ["112233445566778"])
        self.assertEqual(state["snapshot"]["700"]["ship_no"], "700")

    def test_watched_parcel_is_reported_without_any_session(self):
        with mock.patch.object(chita, "_http", self.public_http()):
            self.run_cli("watch", "112233445566778")
            code, out, err = self.run_cli("packages")
        self.assertEqual(code, 0)
        self.assertIn("700", out)
        self.assertIn("tracked locally", err)

        moved = self.public_http(statuses=[
            {"status_code": "27", "status_desc": "out for delivery",
             "status_date": "02/12/2026", "status_time": "07:49:39"},
        ])
        with mock.patch.object(chita, "_http", moved):
            code, out, _ = self.run_cli("changes")
        self.assertEqual(code, 0)
        self.assertIn("out for delivery (02/12/2026 07:49:39)", out)

    def test_watch_rejects_a_bad_id(self):
        def fake_http(method, path, token=None, body=None, timeout=30):
            raise chita.ApiError(400, "bad random")

        with mock.patch.object(chita, "_http", fake_http):
            code, _, err = self.run_cli("watch", "123")
        self.assertEqual(code, 1)
        self.assertIn("Nothing to track", err)
        self.assertNotIn("watched", chita.load_state())

    def test_unwatch_forgets_parcel(self):
        with mock.patch.object(chita, "_http", self.public_http()):
            self.run_cli("watch", "112233445566778")
        code, out, _ = self.run_cli("unwatch", "700")
        self.assertEqual(code, 0)
        self.assertIn("Stopped watching 700", out)
        state = chita.load_state()
        self.assertEqual(state["watched"], [])
        self.assertEqual(state["snapshot"], {})

    def test_unwatch_unknown_parcel_errors(self):
        code, _, err = self.run_cli("unwatch", "999")
        self.assertEqual(code, 1)
        self.assertIn("not watched", err)

    def test_account_list_wins_and_watched_extras_are_merged(self):
        chita.save_state({
            "token": fake_token(), "refreshToken": "r",
            "watched": ["999888777666555"],
            "snapshot": {},
        })
        account = [package("104697494")]

        def fake_http(method, path, token=None, body=None, timeout=30):
            if path.endswith("GetPackages"):
                return account
            return package(ship_no="777")

        with mock.patch.object(chita, "_http", fake_http):
            code, out, _ = self.run_cli("packages", "--all")
        self.assertEqual(code, 0)
        self.assertIn("104697494", out)
        self.assertIn("777", out)
        self.assertEqual(out.count("104697494"), 1)


class ChangesTest(Base):
    def test_first_run_records_baseline_without_noise(self):
        with mock.patch.object(chita, "_http", lambda *a, **k: [package()]):
            chita.save_state({"token": fake_token(), "refreshToken": "r"})
            code, out, _ = self.run_cli("changes")
        self.assertEqual(code, 0)
        self.assertIn("new package - typed (15/10/2026 16:32:09)", out)
        self.assertIn("last_check", chita.load_state())

        with mock.patch.object(chita, "_http", lambda *a, **k: [package()]):
            code, out, _ = self.run_cli("changes")
        self.assertIn("No changes since the previous check", out)

    def test_check_right_after_watching_says_baseline(self):
        chita.save_state({
            "token": fake_token(), "refreshToken": "r",
            "snapshot": {"104697494": chita.normalize(package())},
            "last_check": None,
        })
        with mock.patch.object(chita, "_http", lambda *a, **k: [package()]):
            code, out, _ = self.run_cli("changes")
        self.assertEqual(code, 0)
        self.assertIn("Baseline recorded - 1 parcel(s) tracked", out)

    def test_reports_new_status_delivery_and_new_package(self):
        chita.save_state({
            "token": fake_token(), "refreshToken": "r",
            "snapshot": {"104697494": chita.normalize(package())},
            "last_check": "2026-12-02 08:00",
        })
        moved = package(statuses=[
            {"status_code": "3", "status_desc": "typed", "status_date": "15/10/2026",
             "status_time": "16:32:09"},
            {"status_code": "27", "status_desc": "in transit", "status_date": "02/12/2026",
             "status_time": "07:49:39"},
        ], delivered="y")

        with mock.patch.object(chita, "_http", lambda *a, **k: [moved, package("555")]):
            code, out, _ = self.run_cli("changes")

        self.assertEqual(code, 0)
        self.assertIn("in transit (02/12/2026 07:49:39)", out)
        self.assertIn("delivered", out)
        self.assertIn("555", out)
        self.assertIn("previous check (2026-12-02 08:00)", out)
        self.assertEqual(set(chita.load_state()["snapshot"]), {"104697494", "555"})

    def test_duplicate_status_events_are_not_reported_twice(self):
        snapshot = chita.normalize(package(statuses=[
            {"status_code": "3", "status_desc": "typed", "status_date": "15/10/2026",
             "status_time": "16:32:09"},
            {"status_code": "3", "status_desc": "typed", "status_date": "15/10/2026",
             "status_time": "16:32:09"},
        ]))
        same = package(statuses=[
            {"status_code": "3", "status_desc": "typed", "status_date": "15/10/2026",
             "status_time": "16:32:09"},
        ])
        with mock.patch.object(chita, "_http", lambda *a, **k: [same]):
            chita.save_state({"token": fake_token(), "refreshToken": "r",
                              "snapshot": {"104697494": snapshot},
                              "last_check": "2026-12-02 08:00"})
            code, out, _ = self.run_cli("changes")
        self.assertIn("No changes", out)


if __name__ == "__main__":
    unittest.main()
