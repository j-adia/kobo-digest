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
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

# Reading preferences.
TOPICS = [
    "technology", 
    "anthropic",
    "geopolitics", 
    "artificial intelligence",
    "music",
    "politics",
    "cybersecurity",
    "ai safety",
    "robotics",
    "software engineering",
    "military technology"
]
PREFERRED = ["www.reuters.com", "www.scientificamerican.com", "zeteo.com", "news.ycombinator.com", "www.wsj.com", "www.dwarkesh.com/s/blog"]
# Max number of articles to pull
LIMIT = 15

MAX_ARTICLE_AGE = timedelta(days=3)

# App data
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
    """Return a search link without its fragment and its hostname.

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
    return parts._replace(fragment="").geturl(), parts.hostname


def parse_item(item: ET.Element, topic: str, rank: int, now: datetime) -> Article | None:
    """Turn one RSS item into an Article for the digest.

    Return None if the item cannot be parsed, falls outside the allowed
    publication window.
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
    if not timedelta() <= age <= MAX_ARTICLE_AGE:
        return None
    return Article(topic, source, rank, age, url, item.findtext("title") or url)


def fetch(topic: str) -> list[Article]:
    """Search Google News RSS for one topic across all publishers.

    Return eligible articles in feed order, or an empty list if the feed
    fails to load or contains no eligible items.
    """
    query = urlencode({"q": topic, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    try:
        with urlopen("https://news.google.com/rss/search?" + query, timeout=12) as response:
            channel = ET.parse(response).find("channel")
        if channel is None:
            raise ValueError("Expected an RSS channel")
    except (OSError, HTTPException, ET.ParseError, ValueError) as exc:
        logging.warning("Search for %s failed: %s", topic, exc)
        return []

    now = datetime.now(timezone.utc)
    articles = []
    for rank, item in enumerate(channel.findall("item")):
        article = parse_item(item, topic, rank, now)
        if article is not None:
            articles.append(article)
    return articles


def discover_articles(topics: list[str]) -> list[Article]:
    """Run one broad search per topic in parallel.

    Return the combined list of articles, or raise RuntimeError if it is empty.
    """
    articles = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for search_results in pool.map(fetch, topics):
            articles.extend(search_results)
    if not articles:
        raise RuntimeError("No fresh search results. The scheduler will try again.")
    return articles


def resolve_article_url(url: str) -> str:
    """Resolve a Google News RSS link to the original publisher URL."""
    if urlsplit(url).hostname != "news.google.com":
        return url

    try:
        from googlenewsdecoder import gnewsdecoder
    except ImportError as exc:
        raise RuntimeError('Install the Google News decoder with python -m pip install "googlenewsdecoder>=0.2.2"') from exc

    result = gnewsdecoder(url, timeout=10.0)
    if not result["success"]:
        raise ValueError(result["message"])
    resolved, host = publisher_url(result["decoded_url"])
    if host == "news.google.com":
        raise ValueError("Google News did not return a publisher URL")
    return resolved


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


def todays_picks(db: sqlite3.Connection, day: date) -> list[tuple[str, str]]:
    """Return up to LIMIT (topic, source) pairs for the requested digest date."""
    return db.execute(
        "SELECT topic, source FROM sent WHERE day = ? LIMIT ?", (day.isoformat(), LIMIT)
    ).fetchall()


def choose_article(eligible: list[Article], picks: list[tuple[str, str]],
                   topics: list[str], day: date) -> Article:
    """Return the next article to add from the eligible results.

    Favor topics with fewer picks so far, rotate topic order by date,
    and rank each topic's results with a one-position boost for preferred publishers.
    """
    topic_counts = Counter(topic for topic, _ in picks)
    source_counts = Counter(source for _, source in picks)
    first = day.toordinal() % len(topics)
    rotation = {topic: rank for rank, topic in enumerate(topics[first:] + topics[:first])}

    def priority(article: Article) -> tuple:
        """Return the sort key for this candidate, with lower values preferred."""
        preferred = article.source in PREFERRED
        return (
            topic_counts[article.topic],
            rotation[article.topic],
            article.search_rank - int(preferred),
            not preferred,
            source_counts[article.source],
            article.age,
        )

    return min(eligible, key=priority)


def unsent_articles(db: sqlite3.Connection, articles: list[Article]) -> list[Article]:
    """Return candidates whose URLs are absent from the article history."""
    """Used to track article history and avoid duplicate URLS"""
    # Use the primary-key index so lookup cost depends on the batch, not the entire history.
    def already_sent(url: str) -> bool:
        """Return whether this exact URL is recorded in the database."""
        row = db.execute("SELECT 1 FROM sent WHERE url = ?", (url,)).fetchone()
        return row is not None

    return [article for article in articles if not already_sent(article.url)]


def fill_digest(db: sqlite3.Connection, day: date, topics: list[str],
                articles: list[Article], token: str | None) -> None:
    """Add articles up to LIMIT and log each pick, returning None.

    With a token, save each pick to Instapaper and add a row to the history log of the database.
    In preview mode, log the simulated picks and roll back their history rows.
    """
    preview = token is None
    remaining = articles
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
            eligible = unsent_articles(db, remaining)
            while eligible:
                candidate = choose_article(eligible, picks, topics, day)
                eligible = [article for article in eligible if article.url != candidate.url]
                try:
                    article = replace(candidate, url=resolve_article_url(candidate.url))
                except ValueError as exc:
                    logging.warning("Could not resolve %s: %s", candidate.title, exc)
                    continue
                if unsent_articles(db, [article]):
                    break
            else:
                logging.info("No unsent articles with publisher URLs found for %s.", day)
                break
            remaining = eligible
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
    day = (now or datetime.now()).date()
    DATA.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DATA / "history.sqlite", isolation_level=None, timeout=2)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS sent (url TEXT PRIMARY KEY, day TEXT, topic TEXT, source TEXT)")
        if len(todays_picks(db, day)) >= LIMIT:
            logging.info("Digest for %s is already full (daily limit: %d).", day, LIMIT)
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

    The task runs at midnight, on wake, and at logon. Return None
    after registration succeeds.
    """
    # Use environment variables so paths containing spaces or quotes are data.
    env = dict(os.environ, DIGEST_SCRIPT=str(Path(__file__).resolve()),
               DIGEST_PYTHON=str(Path(sys.executable).with_name("pythonw.exe")), DIGEST_TASK=TASK)
    script = """
$ErrorActionPreference = 'Stop'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $env:DIGEST_PYTHON -Argument ('"' + $env:DIGEST_SCRIPT + '" run')
$midnight = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date
$login = New-ScheduledTaskTrigger -AtLogOn -User $user
# Windows logs this event when the computer resumes from sleep.
$eventClass = Get-CimClass -Namespace Root/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskEventTrigger
$wake = New-CimInstance -CimClass $eventClass -ClientOnly -Property @{
    Enabled = $true
    Subscription = @'
<QueryList>
  <Query Id="0" Path="System">
    <Select Path="System">*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]</Select>
  </Query>
</QueryList>
'@
}
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $env:DIGEST_TASK -Action $action -Trigger $midnight,$wake,$login -Principal $principal -Settings $settings -Force | Out-Null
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
