"""Find a daily mix of news articles and save them to Instapaper on Windows."""

import argparse
import getpass
import json
import logging
import os
import sqlite3
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

# Reading preferences. MORNING uses the computer's local time.
TOPICS = ["World", "Technology", "Science"]
PREFERRED = ["reuters.com", "theverge.com", "scientificamerican.com", "zeteo.com", "wsj.com", "substack.com/@dwarkesh"]
MORNING = time(5, 15)
LIMIT = 3

MAX_ARTICLE_AGE = timedelta(days=3)

DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "KoboMorningDigest"
TASK = "Kobo Morning Digest"
VAULT_SERVICE = "KoboMorningDigest"
VAULT_ACCOUNT = "Instapaper"


@dataclass(frozen=True)
class Article:
    topic: str
    source: str
    search_rank: int
    age: timedelta
    url: str
    title: str


def publisher_url(link: str) -> tuple[str, str]:
    """Return a search link without its fragment and a hostname without a leading www.

    Unwrap google.com links that carry a target in the url parameter.
    Raise ValueError if the resulting link fails the URL checks.
    """
    parts = urlsplit(link.strip())
    if parts.hostname in {"google.com", "www.google.com"}:
        # get the url parameter from query string, or empty string if missing
        target = parse_qs(parts.query).get("url", [""])[0]
        parts = urlsplit(target)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
        raise ValueError("Missing or invalid publisher URL")
    return parts._replace(fragment="").geturl(), parts.hostname.removeprefix("www.")


def parse_item(item: ET.Element, topic: str, site: str, rank: int, now: datetime) -> Article | None:
    """Turn one RSS item into an Article for the digest.

    Return None if the item cannot be parsed, falls outside the allowed
    publication window, or does not match the requested publisher.
    """
    try:
        published = parsedate_to_datetime(item.findtext("pubDate", ""))
        age = now - published
        url, host = publisher_url(item.findtext("link", ""))
        if host == "news.google.com":
            # Google News RSS gives the publisher's homepage separately from the article link.
            publisher = item.find("source")
            if publisher is not None and publisher.get("url"):
                _, host = publisher_url(publisher.get("url", ""))
    except (TypeError, ValueError, OverflowError):
        return None

    source = next((domain for domain in PREFERRED
                   if host == domain or host.endswith("." + domain)), host)
    if not timedelta() <= age <= MAX_ARTICLE_AGE or (site and source != site):
        return None
    return Article(topic, source, rank, age, url, item.findtext("title") or url)


def fetch(job: tuple[str, str]) -> list[Article]:
    """Search Google News RSS for one topic and an optional publisher.

    Return eligible articles in feed order, or an empty list if the feed
    fails to load or contains no eligible items.
    """
    topic, site = job
    search = f"{topic} site:{site}" if site else topic
    query = urlencode({"q": search, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    try:
        with urlopen("https://news.google.com/rss/search?" + query, timeout=12) as response:
            channel = ET.parse(response).find("channel")
        if channel is None:
            raise ValueError("Expected an RSS channel")
    except (OSError, HTTPException, ET.ParseError, ValueError) as exc:
        logging.warning("Search for %s (%s) failed: %s", topic, site or "all publishers", exc)
        return []

    now = datetime.now(timezone.utc)
    articles = []
    for rank, item in enumerate(channel.findall("item")):
        article = parse_item(item, topic, site, rank, now)
        if article is not None:
            articles.append(article)
    return articles


def discover_articles(topics: list[str]) -> list[Article]:
    """Run broad and preferred-publisher searches for each topic in parallel.

    Return the combined list of articles, or raise RuntimeError if it is empty.
    """
    searches = [(topic, site) for topic in topics for site in ["", *PREFERRED]]
    with ThreadPoolExecutor(max_workers=6) as pool:
        articles = [article for batch in pool.map(fetch, searches) for article in batch]
    if not articles:
        raise RuntimeError("No fresh search results. The scheduler will try again.")
    return articles


def vault():
    """Return the Windows Credential Manager backend used to store and read the token."""
    # Preview also works on machines without Windows Credential Manager.
    from keyring.backends.Windows import WinVaultKeyring

    return WinVaultKeyring()


def save(url: str, token: str) -> None:
    """Send one article URL to Instapaper as a bookmark.

    Return None on success and let request or response errors propagate.
    """
    request = Request(
        "https://www.instapaper.com/api/2/bookmarks",
        data=json.dumps({"url": url}).encode(),
        headers={"Content-Type": "application/json"},
    )
    request.add_unredirected_header("Authorization", "Bearer " + token)
    with urlopen(request, timeout=25) as response:
        if response.status not in (200, 201):
            raise RuntimeError(f"Unexpected Instapaper response {response.status}")
        json.load(response)


def digest_day(now: datetime) -> date:
    """Return the date of the most recent local digest cutoff.

    Before MORNING, use yesterday's date so overnight runs count toward
    the previous digest.
    """
    return now.date() if now.time() >= MORNING else now.date() - timedelta(days=1)


def todays_picks(db: sqlite3.Connection, day: date) -> list[tuple[str, str]]:
    """Return the (topic, source) pairs recorded for the requested digest date."""
    return db.execute(
        "SELECT topic, source FROM sent WHERE day = ?", (day.isoformat(),)
    ).fetchall()


def choose_article(eligible: list[Article], picks: list[tuple[str, str]],
                   topics: list[str], day: date) -> Article:
    """Return the next article to add from the eligible results.

    Favor topics with fewer picks so far, rotate topic order by date,
    and use publisher preference, source variety, feed rank, and age as tie-breakers.
    """
    topic_counts = Counter(topic for topic, _ in picks)
    source_counts = Counter(source for _, source in picks)
    first = day.toordinal() % len(topics)
    rotation = {topic: rank for rank, topic in enumerate(topics[first:] + topics[:first])}

    def priority(article: Article) -> tuple:
        """Return the sort key for this candidate, with lower values preferred."""
        return (
            topic_counts[article.topic],
            rotation[article.topic],
            article.source not in PREFERRED,
            source_counts[article.source],
            article.search_rank,
            article.age,
        )

    return min(eligible, key=priority)


def unsent_articles(db: sqlite3.Connection, articles: list[Article]) -> list[Article]:
    """Return candidates whose URLs are absent from the delivery history."""
    # Use the primary-key index so lookup cost depends on the batch, not the entire history.
    def already_sent(url: str) -> bool:
        """Return whether this exact URL is recorded in the database."""
        row = db.execute("SELECT 1 FROM sent WHERE url = ?", (url,)).fetchone()
        return row is not None

    return [article for article in articles if not already_sent(article.url)]


def fill_digest(db: sqlite3.Connection, day: date, topics: list[str],
                articles: list[Article], token: str | None) -> None:
    """Fill the remaining digest slots and log each pick, returning None.

    With a token, save each pick to Instapaper and commit its history row.
    In preview mode, log the simulated picks and roll back their history rows.
    """
    preview = token is None
    if preview:
        db.execute("BEGIN")
    try:
        for _ in range(LIMIT):
            if not preview:
                # Serialize selection and delivery so overlapping tasks cannot claim the same slot.
                db.execute("BEGIN IMMEDIATE")
            picks = todays_picks(db, day)
            if len(picks) >= LIMIT:
                break
            eligible = unsent_articles(db, articles)
            if not eligible:
                break
            article = choose_article(eligible, picks, topics, day)
            if token is not None:
                save(article.url, token)
            db.execute(
                "INSERT INTO sent (url, day, topic, source) VALUES (?, ?, ?, ?)",
                (article.url, day.isoformat(), article.topic, article.source),
            )
            if not preview:
                db.commit()
            logging.info("%s | %s | %s | %s", article.topic, article.source, article.title, article.url)
    finally:
        db.rollback()


def digest(preview: bool = False, now: datetime | None = None) -> None:
    """Run a preview or delivery for the current digest date, returning None.

    Open local history and skip the search if the digest is already full.
    Otherwise discover articles and fill the open slots.
    """
    topics = list(dict.fromkeys(topic.strip() for topic in TOPICS if topic.strip()))
    if not topics or not 1 <= LIMIT <= 10:
        raise ValueError("Choose at least one topic and a limit from 1 to 10.")
    day = digest_day(now or datetime.now())
    DATA.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DATA / "history.sqlite", isolation_level=None, timeout=2)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS sent (url TEXT PRIMARY KEY, day TEXT, topic TEXT, source TEXT)")
        if len(todays_picks(db, day)) >= LIMIT:
            return
        articles = discover_articles(topics)
        token = None
        if not preview:
            token = vault().get_password(VAULT_SERVICE, VAULT_ACCOUNT)
            if not token:
                raise ValueError("Run setup to store your Instapaper token.")
        fill_digest(db, day, topics, articles, token)


def install() -> None:
    """Register or update the current user's Windows task for running the digest.

    The task runs at logon and repeats every five minutes. Return None
    after registration succeeds.
    """
    # Use environment variables so paths containing spaces or quotes are data.
    env = dict(os.environ, DIGEST_SCRIPT=str(Path(__file__).resolve()),
               DIGEST_PYTHON=str(Path(sys.executable).with_name("pythonw.exe")), DIGEST_TASK=TASK)
    script = """
$ErrorActionPreference = 'Stop'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $env:DIGEST_PYTHON -Argument ('"' + $env:DIGEST_SCRIPT + '" run')
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$login = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $env:DIGEST_TASK -Action $action -Trigger $repeat,$login -Principal $principal -Settings $settings -Force | Out-Null
"""
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                   check=True, env=env)


def configure_logging(command: str) -> None:
    """Set up console logging when available and a rotating log file for run.

    Configure logging in place and return None.
    """
    handlers = [logging.StreamHandler()] if sys.stderr else []
    if command == "run":
        DATA.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(
            DATA / "digest.log", maxBytes=200_000, backupCount=2, encoding="utf-8"
        ))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=handlers)


def main() -> int:
    """Dispatch the command-line command and return its exit code.

    Return 0 on success or 1 if the command fails and the error is logged.
    The argument parser handles invalid command-line arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["preview", "setup", "install", "run"])
    command = parser.parse_args().command
    try:
        configure_logging(command)
        if command == "setup":
            token = getpass.getpass("Instapaper personal access token: ").strip()
            if not token:
                raise ValueError("An access token is required.")
            vault().set_password(VAULT_SERVICE, VAULT_ACCOUNT, token)
            print("Token stored in Windows Credential Manager.")
        elif command == "install":
            install()
            print("Scheduled for this Windows user.")
        else:
            digest(preview=command == "preview")
    except Exception:
        logging.exception("Digest command failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
