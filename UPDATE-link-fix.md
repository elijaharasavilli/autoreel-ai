# AutoReel update: public link fix, retry-failed, restart-channel (21 Dec 2026)

## What went wrong

On 20 Dec the cloud server could not post F-Rank Trash Part 30 and They Call Him Weak Part 27:
"The public link did not work in time (Name or service not known)".
The check asked for the new Cloudflare link too early, the server's DNS remembered
"no such name", and all 3 tries failed. Parts go out in order, so both series stopped there.

## What's fixed / new

- The tunnel now waits until Cloudflare says it is connected before anyone asks for the link.
- The link is checked through public DNS (1.1.1.1, then 8.8.8.8), the way Instagram finds it,
  so a stale "no such name" on the computer cannot block it any more.
- Link problems get 6 tries instead of 3 (laptop and cloud server).
- `retry-failed`: puts failed posts back in the queue, due now.
- `restart-channel <channel> --yes`: posts a whole channel again from Part 1
  (after you deleted its Reels on Instagram). Other channels keep their times.

- Fixed: an old "failed" result from the server no longer undoes `retry-failed`.
- `account-limits <channel> --per-story 1`: each story posts once a day on that channel.
- `daily-plan <channel> [--first-today 22:00]`: queues the channel's approved parts and
  re-plans its waiting parts with those limits; with --first-today each story's next part
  posts today (30 minutes apart) and the rest follow from tomorrow.

Built on top of AutoReel 1.0 (ec22d6a). 272 tests.

## Install (PowerShell)

```powershell
cd E:\Projects\autoreel-ai
Stop-ScheduledTask -TaskName "AutoReel Autopilot"
git fetch
git reset --hard origin/main          # drops the wrong local commit, takes GitHub's latest (.env and data\ are not touched)
git log -1 --oneline                  # must say ec22d6a
Expand-Archive "$HOME\Downloads\AutoReel-link-fix-v3.zip" -DestinationPath "$HOME\Desktop\ar-linkfix3" -Force
Copy-Item "$HOME\Desktop\ar-linkfix3\autoreel-ai\*" . -Recurse -Force
.venv\Scripts\python -m pytest 2>&1 | Select-Object -Last 1   # must say 272 passed
git add .
git status                            # no .env, nothing in data\
git commit -m "Public link check through public DNS, more tries for link errors, retry-failed, restart-channel"
git push
```

Update the cloud server: ssh in like last time, then `bash cloud_install.sh`.

Then:

```powershell
.venv\Scripts\python -m autoreel.cli retry-failed
.venv\Scripts\python -m autoreel.cli restart-channel hindi --yes
.venv\Scripts\python -m autoreel.cli relay-sync
Start-ScheduledTask -TaskName "AutoReel Autopilot"
```
