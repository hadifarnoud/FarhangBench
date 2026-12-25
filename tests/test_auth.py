import base64
import io
import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from farhang import accounts
from farhang.accounts import AccountError, Accounts
from farhang.auth import hash_password, user_line, verify_password
from farhang.data import ROOT, load_items
from farhang.review import ReviewStore, make_handler


def setUpModule():
    """Real hashes at 1 iteration instead of 600,000: these tests are about accounts, not about slowness."""
    for patch in (mock.patch.object(hash_password, "__defaults__", (None, 1)),
                  mock.patch.object(accounts, "_DUMMY_HASH", hash_password("dummy", iterations=1))):
        patch.start()
        unittest.addModuleCleanup(patch.stop)


def basic(name, password):
    return "Basic " + base64.b64encode(f"{name}:{password}".encode()).decode()


class PasswordTest(unittest.TestCase):
    def test_hash_and_verify(self):
        encoded = hash_password("correct horse", iterations=1000)
        self.assertTrue(verify_password("correct horse", encoded))
        self.assertFalse(verify_password("wrong horse", encoded))
        self.assertFalse(verify_password("x", "garbage"))

    def test_users_file_reloads(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "users"
            path.write_text("# reviewers\n" + user_line("Maryam", "pass-maryam-1") + "\n", encoding="utf-8")
            people = Accounts(None, path)

            def check(authorization):
                return (people.authenticate(authorization) or {}).get("name")
            self.assertEqual(check(basic("Maryam", "pass-maryam-1")), "maryam")
            self.assertEqual(check(basic("maryam", "pass-maryam-1")), "maryam")  # cached path
            self.assertIsNone(check(basic("maryam", "nope")))
            self.assertIsNone(check(basic("ali", "pass-maryam-1")))
            self.assertIsNone(check("Bearer x"))
            path.write_text(user_line("Ali", "pass-ali-123") + "\n", encoding="utf-8")
            import os
            os.utime(path, ns=(1, 1))  # force a different mtime on fast filesystems
            self.assertIsNone(check(basic("maryam", "pass-maryam-1")))  # removed accounts stop working
            self.assertEqual(check(basic("ali", "pass-ali-123")), "ali")


class SignedInServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(ROOT / "data" / "seed", self.tmp / "data" / "seed")
        (self.tmp / "users").write_text(user_line("maryam", "pass-maryam-1") + "\n", encoding="utf-8")
        self.store = ReviewStore(self.tmp / "data", self.tmp / "validation")
        self.accounts = Accounts(self.tmp / "state" / "accounts.json", self.tmp / "users")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, self.accounts))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.host = f"127.0.0.1:{self.server.server_address[1]}"
        self.item = next(i for i in load_items(ROOT / "data" / "seed") if i["format"] == "mcq")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp)

    def call(self, path, body=None, auth=None, origin=None):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = auth
        if origin:
            headers["Origin"] = origin
        req = urllib.request.Request(f"http://{self.host}{path}", data=json.dumps(body).encode() if body else None,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def test_login_required_except_health(self):
        self.assertEqual(self.call("/healthz")[0], 200)
        code, body, headers = self.call("/")  # the page itself is public; it shows the sign-in form
        self.assertEqual(code, 200)
        self.assertIn(b"FarhangBench review", body)
        self.assertIsNone(headers["WWW-Authenticate"])  # never: the header triggers the browser's Basic-auth popup
        code, body, headers = self.call("/api/items?reviewer=maryam")
        self.assertEqual((code, json.loads(body)["error"]), (401, "sign in required"))
        self.assertIsNone(headers["WWW-Authenticate"])
        self.assertEqual(self.call("/api/items?reviewer=maryam", auth=basic("maryam", "bad"))[0], 401)
        self.assertEqual(self.call("/api/blind", {"reviewer": "x", "item_id": self.item["id"], "answer": 0})[0], 401)

    def test_signed_in_name_is_the_reviewer(self):
        auth = basic("maryam", "pass-maryam-1")
        me = json.loads(self.call("/api/whoami", auth=auth)[1])
        self.assertEqual((me["reviewer"], me["role"], me["must_change"]), ("maryam", "admin", False))
        # The body claims to be someone else; the review is filed under the signed-in account.
        version = json.loads(self.call(f"/api/items/{self.item['id']}", auth=auth)[1])["version"]
        code, _, _ = self.call("/api/blind", {"reviewer": "ali", "item_id": self.item["id"], "answer": None,
                                              "version": version}, auth=auth,
                               origin=f"https://{self.host}")  # behind a TLS ingress the origin is https
        self.assertEqual(code, 200)
        self.assertEqual([p.name for p in (self.tmp / "validation").iterdir()], ["maryam.jsonl"])
        self.assertEqual(self.call("/api/blind", {"item_id": self.item["id"]}, auth=auth, origin="https://evil.example")[0], 403)
        code, data, headers = self.call("/api/export", auth=auth)
        self.assertEqual((code, headers["Content-Type"]), (200, "application/zip"))
        self.assertEqual(zipfile.ZipFile(io.BytesIO(data)).namelist(), ["validation/maryam.jsonl"])


    def test_admin_manages_reviewers(self):
        admin = basic("maryam", "pass-maryam-1")
        code, body, _ = self.call("/api/users", {"action": "add", "name": "Ali Rezaei", "role": "reviewer"}, auth=admin)
        new = json.loads(body)
        self.assertEqual((code, new["name"]), (200, "ali-rezaei"))
        ali = basic("ali-rezaei", new["password"])
        # A new account must pick its own password before doing anything else.
        me = json.loads(self.call("/api/whoami", auth=ali)[1])
        self.assertEqual((me["role"], me["must_change"], me["can_change_password"]), ("reviewer", True, True))
        self.assertEqual(self.call("/api/items", auth=ali)[0], 403)
        self.assertEqual(self.call("/api/password", {"new_password": "short"}, auth=ali)[0], 400)
        self.assertEqual(self.call("/api/password", {"new_password": "ali-own-password"}, auth=ali)[0], 200)
        self.assertEqual(self.call("/api/items", auth=ali)[0], 401)  # the temporary password stops working
        ali = basic("ali-rezaei", "ali-own-password")
        self.assertEqual(self.call("/api/items", auth=ali)[0], 200)
        # Reviewers can't manage people; admins can reset, promote and remove.
        self.assertEqual(self.call("/api/users", auth=ali)[0], 403)
        self.assertEqual(self.call("/api/users", {"action": "add", "name": "x"}, auth=ali)[0], 403)
        names = {u["name"]: u for u in json.loads(self.call("/api/users", auth=admin)[1])}
        self.assertEqual((names["maryam"]["managed"], names["ali-rezaei"]["role"]), (False, "reviewer"))
        temp = json.loads(self.call("/api/users", {"action": "reset", "name": "ali-rezaei"}, auth=admin)[1])["password"]
        self.assertEqual(self.call("/api/items", auth=ali)[0], 401)
        self.assertTrue(json.loads(self.call("/api/whoami", auth=basic("ali-rezaei", temp))[1])["must_change"])
        self.assertEqual(self.call("/api/users", {"action": "role", "name": "ali-rezaei", "role": "admin"}, auth=admin)[0], 200)
        self.assertEqual(self.call("/api/users", {"action": "remove", "name": "maryam"}, auth=admin)[0], 400)  # Secret account
        self.assertEqual(self.call("/api/users", {"action": "add", "name": "ali rezaei"}, auth=admin)[0], 400)  # taken
        self.assertEqual(self.call("/api/users", {"action": "remove", "name": "ali-rezaei"}, auth=admin)[0], 200)
        gone = json.loads(self.call("/api/whoami", auth=basic("ali-rezaei", temp))[1])  # whoami itself is public
        self.assertFalse(gone["signed_in"])
        self.assertEqual(self.call("/api/items", auth=basic("ali-rezaei", temp))[0], 401)
        self.assertEqual(self.call("/api/password", {"new_password": "whatever-123"}, auth=admin)[0], 400)

    def test_json_required(self):
        req = urllib.request.Request(f"http://{self.host}/api/blind", data=b"item_id=x",
                                     headers={"Authorization": basic("maryam", "pass-maryam-1"),
                                              "Content-Type": "application/x-www-form-urlencoded"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 415)


class StartupTest(unittest.TestCase):
    def test_needs_an_admin(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(AccountError):
                Accounts(Path(d) / "accounts.json").check_startup()
            with self.assertRaises(AccountError):
                Accounts(None, Path(d) / "missing").check_startup()
            (Path(d) / "users").write_text(user_line("hadi", "pass-hadi-123") + "\n", encoding="utf-8")
            Accounts(Path(d) / "accounts.json", Path(d) / "users").check_startup()


if __name__ == "__main__":
    unittest.main()
