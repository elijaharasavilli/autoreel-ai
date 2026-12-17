# AutoReel AI 1.0: final polish (17 Dec 2026)

No new features. This update makes the project look and behave finished.

## What changed

- **README rewritten:** a line for the video at the top, results, how the 8 steps work, tech stack,
  a 5 step quick start, what I learned, commands and project structure.
- **MIT LICENSE**, and **GitHub Actions CI**: every push runs ruff and the tests on Python 3.11,
  3.12 and 3.13, with a badge in the README.
- **No double posts, even with two programs running.** Before, if Autopilot and the dashboard's
  worker ran at the same time, the second one could take a late post that the first one was still
  uploading, put it back in the queue and post it again. Now every post remembers which program
  is posting it. Only a post whose program was closed (or is stuck for 3 hours) goes back.
- **The dashboard hides "Start worker" while Autopilot runs** (Autopilot already posts).
- **Autopilot's inbox never stops for good.** One problem (full disk, locked file) used to end the
  inbox thread until the next restart, so new videos waited silently. Now it says what went wrong
  and tries again a minute later. The same for a Telegram hiccup.
- **`.env.example` lists every setting** with a short explanation (18 were missing), and a test
  keeps it that way. No secrets in it.
- **No personal details in the public repo:** the tests use demo channel names, and the guides
  use `$HOME` instead of a personal folder.
- Version 1.0.0. 259 tests pass on Python 3.11, 3.12 and 3.13, ruff is clean.

The cloud server doesn't need an update this time (nothing in `relay/` changed).

## Install (PowerShell, about 5 minutes)

```powershell
cd E:\Projects\autoreel-ai
git pull
git log -1 --oneline                                  # should say 088bf46 (if not, stop and send a photo)
git status                                            # no changed .py files
Stop-ScheduledTask -TaskName "AutoReel Autopilot"
Expand-Archive "$HOME\Downloads\AutoReel-v1.0.zip" -DestinationPath "$HOME\Desktop\ar-final" -Force
Copy-Item "$HOME\Desktop\ar-final\autoreel-ai\*" . -Recurse -Force
git rm -q UPDATE-telegram-drop.md
.venv\Scripts\python -m pytest -q 2>&1 | Select-Object -Last 1   # must say 259 passed
Start-ScheduledTask -TaskName "AutoReel Autopilot"
```

Then save it to GitHub:

```powershell
git add .
git status                                            # no .env, nothing in data\
git commit -m "AutoReel 1.0: README, MIT license, CI, no double posts with two workers, full .env.example"
git push
```

Then open the repo on GitHub → **Actions**: the CI run should turn green in about 5 minutes,
and the badge at the top of the README shows "passing".

## Adding the video to the README (after the push)

1. On GitHub, open `README.md` → the pencil (Edit).
2. Delete the line `VIDEO_GOES_HERE`, and drag the MP4 into that spot (up to 100 MB).
   GitHub uploads it and puts a link there; on its own line it shows as a player.
3. **Commit changes.** Then on the laptop: `git pull`.
