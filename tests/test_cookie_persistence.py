import base64
import json
import tempfile
import time
import unittest
from pathlib import Path

from core.http_client import HttpClient


class CookiePersistenceTest(unittest.TestCase):
    def test_saved_session_is_loaded_by_a_new_client_after_restart(self):
        payload = base64.b64encode(
            json.dumps({"exp": int(time.time()) + 3600}).encode("utf-8")
        ).decode("ascii").rstrip("=")
        cookies = {"orm-jwt": f"header.{payload}.signature", "session": "local-test"}

        with tempfile.TemporaryDirectory() as temp_dir:
            cookie_file = Path(temp_dir) / "cookies.json"
            cookie_file.write_text(json.dumps(cookies), encoding="utf-8")

            first_client = HttpClient(cookie_file)
            restarted_client = HttpClient(cookie_file)

        self.assertEqual(first_client.get_jwt_status()["valid"], True)
        self.assertEqual(restarted_client.get_jwt_status()["valid"], True)


if __name__ == "__main__":
    unittest.main()
