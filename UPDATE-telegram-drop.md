# AutoReel update: send videos from Telegram + fixes (15 Dec 2026)

## What's new

- **Send a video to your bot** (📎 → File): it asks the channel and the series name with buttons,
  shows a card, and downloads it into that channel's inbox. Up to 2 GB per video
  (over 20 MB needs a 5-minute setup: docs/TELEGRAM_UPLOAD.md).
- **A story in several videos:** the same series name on the same channel goes on numbering
  (Part 13 after Part 12), waits for the earlier part, and comments "Part 13 is out" on Part 12.
- **`account-swap`:** fixes two channels saved the wrong way round. Every video keeps posting to
  the same real Instagram account.
- **`redo-video`:** makes a video's parts again (for a video heard in the wrong language).
- **Late alert:** Telegram tells you when a part is 30+ minutes late, and why.
- **Channel name** on every post in the dashboard's Publish page (and in /queue).
- **Instagram "could not process the video"** (like error 2207077): AutoReel makes the video again
  and tries once more after 15 minutes, instead of failing at once.
- **Clean-up message** now names the series and how much space was freed (it already deleted
  clips 3 days after posting, and the full video 3 days after its last part).

## Install (PowerShell, about 10 minutes)

Always use AutoReel's own Python: `.venv\Scripts\python` (plain `python` is 3.14 without
AutoReel's libraries).

```powershell
cd E:\Projects\autoreel-ai
git log -1 --oneline                                  # should say 2e032cc (if not, stop and send me a photo)
git status                                            # no changed .py files
Stop-ScheduledTask -TaskName "AutoReel Autopilot"
Expand-Archive "$HOME\Downloads\AutoReel-telegram-update.zip" -DestinationPath "$HOME\Desktop\ar-update" -Force
Copy-Item "$HOME\Desktop\ar-update\autoreel-ai\*" . -Recurse -Force
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m pytest 2>&1 | Select-Object -Last 1   # must say 251 passed
```

Then fix the two channels and redo the Hindi movie (both parts were heard as Telugu):

```powershell
.venv\Scripts\python -m autoreel.cli account-swap telugu hindi
.venv\Scripts\python -m autoreel.cli accounts
.venv\Scripts\python -m autoreel.cli redo-video "love ki" --all
Start-ScheduledTask -TaskName "AutoReel Autopilot"
```

- `accounts` must show: **hindi → @intervalbang.reels, Hindi** and **telugu → @plottwist.theater, Telugu**.
- `redo-video` takes a while (it listens to both videos again). Afterwards approve the parts in the
  dashboard as usual. The second video now goes on after the first one's last part.

Save to GitHub (and update the cloud server):

```powershell
git add .
git status                                            # no .env, nothing in data\
git commit -m "Telegram video drop, series in several videos, account-swap, redo-video, late alerts"
git push
```

On the cloud server (ssh, like before): `bash cloud_install.sh` updates its code.

## Videos over 20 MB from Telegram

Follow docs/TELEGRAM_UPLOAD.md (my.telegram.org → API ID and hash into `.env`), then:

```powershell
.venv\Scripts\python -m autoreel.cli telegram-bigfiles      # must say [OK] Connected as @yourbot
Stop-ScheduledTask -TaskName "AutoReel Autopilot"
Start-ScheduledTask -TaskName "AutoReel Autopilot"
```
