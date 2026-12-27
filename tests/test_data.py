"""Тесты чистых функций GPTdesk (без GTK и без сети)."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gptdesk_data as data


class TestLimit(unittest.TestCase):
    def test_expired(self):
        now = 1000.0
        self.assertTrue(data.Limit(0, now - 1).expired(now))
        self.assertFalse(data.Limit(50, now + 100).expired(now))
        self.assertFalse(data.Limit(50, None).expired(now))

    def test_text(self):
        now = time.time()
        text, when = data.Limit(50, now + 3600).text(now)
        self.assertIn("1 ч", text)
        self.assertNotIn("Срок прошёл", text)

    def test_num(self):
        self.assertEqual(data.num(5), 5)
        self.assertIsNone(data.num(-1))
        self.assertIsNone(data.num("5"))
        self.assertIsNone(data.num(None))


class TestSnapshots(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old = os.environ.get("GPTDESK_STATE")
        os.environ["GPTDESK_STATE"] = str(self.root / "state.json")

    def tearDown(self):
        if self.old is None:
            os.environ.pop("GPTDESK_STATE", None)
        else:
            os.environ["GPTDESK_STATE"] = self.old
        self.tmp.cleanup()

    def write(self, name, obj):
        (self.root / name).write_text(json.dumps(obj), encoding="utf8")

    def test_rows_and_bans(self):
        now = time.time()
        self.write("limits.json", {
            "captured_at": now,
            "rows": [
                {"email": "ok@example.com", "banned": False, "five_h_left": 40,
                 "week_left": 90, "observed_at": now,
                 "five_h_reset_at": now + 100, "week_reset_at": now + 5000},
                {"email": "ban@example.com", "banned": True},
                {"email": "bad"},
            ],
        })
        rows = data.snapshots(self.root)
        self.assertEqual(list(rows), ["ok@example.com"])
        self.assertEqual(rows["ok@example.com"].limits[0].left, 40)

    def test_empty_file(self):
        self.assertEqual(data.snapshots(self.root), {})

    def test_list_keys_active_first(self):
        now = time.time()
        rows = {
            "a@example.com": data.Account("a@example.com", now,
                                          (data.Limit(10, now + 10), data.Limit(50, now + 100))),
            "b@example.com": data.Account("b@example.com", now,
                                          (data.Limit(80, now + 10), data.Limit(50, now + 100))),
        }
        self.assertEqual(data.list_keys(rows, "a@example.com", "", 0, now)[0], "a@example.com")
        ordered = data.list_keys(rows, None, "", 1, now)
        self.assertEqual(ordered[0], "b@example.com")  # больше остаток — выше


if __name__ == "__main__":
    unittest.main()
