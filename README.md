# Kobo Morning Digest

Kobo Morning Digest is a Windows command-line tool that finds recent articles via Google News RSS and saves up to 6 per day to Instapaper. It covers world news, technology, science, and other topics (which are configurable), prefers selected publishers, and uses a local SQLite history to avoid sending the same URL twice. This is primarily meant to be a wrapper to help automatically load articles every morning to a Kobo E-reader.

## Run

Use Python 3.11 or later on Windows with internet access. Install `googlenewsdecoder` to resolve publisher links and `keyring` to store your Instapaper personal access token in Windows Credential Manager.

```powershell
python -m pip install keyring "googlenewsdecoder>=0.2.2"
python kobo_digest.py setup
python kobo_digest.py run
```

Use `python kobo_digest.py install` to register or update the `Kobo Morning Digest` task for your Windows account. Keep the script and Python installation at their current paths. While you're signed in, the task runs at midnight local time and checks for unfinished picks when Windows resumes from sleep. It also checks at sign-in.

Edit `TOPICS`, `PREFERRED`, and `LIMIT` near the top of `kobo_digest.py` to customize the digest. The history database and run log live in `%LOCALAPPDATA%\KoboMorningDigest`.

## Test

```powershell
python kobo_digest.py --help
python kobo_digest.py preview
```

The `preview` command queries live Google News and uses your local history, so it may print nothing if today's digest is full.

Run the offline topic rotation tests with `python -m unittest -v test_kobo_digest`. To print real picks for the sample dates and topics, enable the live test in PowerShell:

```powershell
$env:KOBO_LIVE_TESTS = '1'
python -m unittest -v test_kobo_digest
Remove-Item Env:KOBO_LIVE_TESTS
```

Edit `SCENARIOS` in `test_kobo_digest.py` to try other topics and dates. The date controls topic rotation. Live results come from the current Google News feeds. Each scenario uses temporary history and sends nothing to Instapaper.
