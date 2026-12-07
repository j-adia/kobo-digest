# Kobo Morning Digest

Kobo Morning Digest is a Windows command-line tool that finds recent articles via Google News RSS and saves up to three per day to Instapaper. It balances world, technology, and science coverage, prefers selected publishers, and uses a local SQLite history to avoid sending the same URL twice.

## Run

Use Python 3.10 or later on Windows with internet access. To save articles, install `keyring` and enter your Instapaper personal access token when prompted. The tool stores it in Windows Credential Manager.

```powershell
python -m pip install keyring
python kobo_digest.py setup
python kobo_digest.py run
```

To run automatically, use `python kobo_digest.py install` to register the `Kobo Morning Digest` task for your Windows account. Keep the script and Python installation at their current paths. The task checks at sign-in and every five minutes while you're signed in. A new digest day starts at 5:15 a.m. local time.

Edit `TOPICS`, `PREFERRED`, `MORNING`, and `LIMIT` near the top of `kobo_digest.py` to customize the digest. The history database and run log live in `%LOCALAPPDATA%\KoboMorningDigest`.

## Test

```powershell
python kobo_digest.py --help
python kobo_digest.py preview
```

There is no automated test suite. Use `preview` as a smoke test. It queries live Google News feeds and prints the articles it would save without sending anything to Instapaper. It needs internet access but works without a token or `keyring`. Preview uses your local history, so it can print nothing if the current digest is already full.
