# tg-task-runner

Small Telegram task runner built with Telethon, run on a schedule by GitHub Actions.

All private values live in **GitHub Secrets**. Nothing private is stored in this repo.

## Secrets (Settings > Secrets and variables > Actions)

| Name | Value |
|---|---|
| API_ID | from my.telegram.org |
| API_HASH | from my.telegram.org |
| SESSION_STRING | generated with gen_session.py (use a NEW one for this repo) |
| TARGET_BOT | bot username, without @ |
| DEBUG | 1 while testing, then 0 |

## Run

Actions tab > Task runner > Run workflow. After that it runs automatically every ~30 min with a random delay.

Errors and unknown button layouts are sent to your Telegram Saved Messages.
