import os
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import kobo_digest


SCENARIOS = (
    ("2026-12-02", ["World", "Technology", "Science"], ["Science", "World", "Technology"]),
    ("2026-12-03", ["Indie Music", "AI", "Geopolitics"], ["Indie Music", "AI", "Geopolitics"]),
    ("2026-12-04", ["Indie Music", "AI", "Geopolitics"], ["AI", "Geopolitics", "Indie Music"]),
)


class DigestTest(unittest.TestCase):
    def test_daily_limit_above_ten(self):
        now = datetime(2027, 1, 2)
        topic = "Science"
        articles = [
            kobo_digest.Article(topic, "example.com", i, timedelta(hours=1),
                                f"https://example.com/{i}", "Story")
            for i in range(16)
        ]
        with (
            TemporaryDirectory() as directory,
            patch.object(kobo_digest, "DATA", Path(directory)),
            patch.object(kobo_digest, "TOPICS", [topic]),
            patch.object(kobo_digest, "LIMIT", 15),
            patch.object(kobo_digest, "discover_articles", return_value=articles) as discover,
            patch.object(kobo_digest, "vault") as vault,
            patch.object(kobo_digest, "save") as save,
        ):
            vault.return_value.get_password.return_value = "test-token"
            kobo_digest.digest(now=now)
            self.assertEqual(save.call_count, 15)
            kobo_digest.digest(now=now)
            self.assertEqual(save.call_count, 15)
            discover.assert_called_once_with([topic])

    def preview(self, day, topics):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            with (
                patch.object(kobo_digest, "DATA", data),
                patch.object(kobo_digest, "TOPICS", topics),
                patch.object(kobo_digest, "LIMIT", len(topics)),
                patch.object(kobo_digest, "save") as save,
                self.assertLogs(level="INFO") as logs,
            ):
                kobo_digest.digest(preview=True, now=datetime.fromisoformat(day))

            save.assert_not_called()
            with closing(sqlite3.connect(data / "history.sqlite")) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sent").fetchone(), (0,))

        return [record.args for record in logs.records if record.msg == "%s | %s | %s | %s"]

    def test_topic_rotation(self):
        for day, topics, expected in SCENARIOS:
            with self.subTest(day=day, topics=topics):
                articles = [
                    kobo_digest.Article(topic, "example.com", 0, timedelta(hours=1),
                                        f"https://example.com/{index}", f"Sample {topic} story")
                    for index, topic in enumerate(topics)
                ]
                with patch.object(kobo_digest, "discover_articles", return_value=articles):
                    picks = self.preview(day, topics)
                self.assertEqual([topic for topic, _, _, _ in picks], expected)

    def test_digest_rejects_empty_topics(self):
        with (
            TemporaryDirectory() as directory,
            patch.object(kobo_digest, "DATA", Path(directory)),
            patch.object(kobo_digest, "TOPICS", []),
            patch.object(kobo_digest, "LIMIT", 1),
            patch.object(kobo_digest, "discover_articles") as discover,
            patch.object(kobo_digest, "save") as save,
        ):
            with self.assertRaisesRegex(ValueError, "Choose at least one topic"):
                kobo_digest.digest(preview=True)
            discover.assert_not_called()
            save.assert_not_called()

    def test_delivery_saves_publisher_url(self):
        topic = "Science"
        links = [f"https://news.google.com/rss/articles/{i}" for i in range(3)]
        articles = [
            kobo_digest.Article(topic, "example.com", rank, timedelta(hours=1), link, "Story")
            for rank, link in enumerate(links)
        ]
        decoder = Mock(side_effect=[
            {"success": False, "message": "Unresolvable link"},
            {"success": True, "decoded_url": "https://example.com/already-sent"},
            {"success": True, "decoded_url": "https://example.com/new-story#section"},
        ])
        with (
            closing(sqlite3.connect(":memory:", isolation_level=None)) as db,
            patch.dict(sys.modules, {"googlenewsdecoder": SimpleNamespace(gnewsdecoder=decoder)}),
            patch.object(kobo_digest, "LIMIT", 1),
            patch.object(kobo_digest, "save") as save,
            self.assertLogs(level="INFO"),
        ):
            db.execute("CREATE TABLE sent (url TEXT PRIMARY KEY, day TEXT, topic TEXT, source TEXT)")
            db.execute("INSERT INTO sent VALUES (?, ?, ?, ?)",
                       ("https://example.com/already-sent", "2026-12-01", topic, "example.com"))
            day = datetime(2026, 12, 2).date()
            kobo_digest.fill_digest(db, day, [topic], articles, "test-token")
            save.assert_called_once_with("https://example.com/new-story", "test-token")
            self.assertEqual(
                db.execute("SELECT url FROM sent WHERE day = ?", (day.isoformat(),)).fetchall(),
                [("https://example.com/new-story",)],
            )

    @unittest.skipUnless(os.environ.get("KOBO_LIVE_TESTS") == "1", "requires live Google News")
    def test_live_previews(self):
        for day, topics, _ in SCENARIOS:
            with self.subTest(day=day, topics=topics):
                picks = self.preview(day, topics)
                self.assertGreater(len(picks), 0)
                self.assertLessEqual(len(picks), len(topics))
                print(f"\n{day} | {', '.join(topics)}", flush=True)
                for topic, source, title, url in picks:
                    self.assertIn(topic, topics)
                    self.assertNotEqual(urlsplit(url).hostname, "news.google.com")
                    print(f"  {topic} | {source} | {title}\n    {url}", flush=True)
