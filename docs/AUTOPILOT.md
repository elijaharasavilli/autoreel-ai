# Autopilot: AutoReel runs by itself

## What it does
- Posts scheduled Reels on time, collects Instagram numbers every few hours.
- Processes every video you drop into `data\inbox` (transcribe -> plan -> captions,
  and in **full** mode also approve -> render -> schedule).
- Sends a weekly report (default: Sunday 20:00) and answers Telegram commands.

The laptop must be **on and plugged in**. The lid can be closed; the install script sets
Windows to keep running with the lid closed while plugged in.

## 1. Telegram bot (control from your phone, anywhere)
1. In Telegram, open **@BotFather**, send `/newbot`, choose a name and a username ending in `bot`.
2. BotFather gives you a **token**. It is secret, like your Instagram token. Add to `.env`:
   `AUTOREEL_TELEGRAM_BOT_TOKEN=paste-here`
3. Open your new bot in Telegram and send `/start`.
4. Run: `python -m autoreel.cli telegram-setup` -> you get a "connected" message on your phone.

Send `/menu` for buttons:

- **Approvals**: watch a quick preview of each part, then approve or reject. Approved parts get
  free times by themselves.
- **Channels and times**, for each channel: videos a day (1 to 4), videos a day from one story,
  posting times, story parts or best clips, approval by you or by itself, pause.
- **Waiting**: videos you sent that still need an answer. Remove old ones here.
- **Queue**, **Failed** (try again), **Stats**, **Pause all**.

A changed limit counts at once. Parts already in the queue keep their times until you tap
**New times for waiting**.

Commands: `/menu`, `/approvals`, `/settings`, `/waiting`, `/status`, `/queue`, `/stats`,
`/report`, `/pause`, `/resume`, `/help`. The bot only answers your own chat.

**At most 4 a day.** No channel posts more than `AUTOREEL_PUBLISH_HARD_MAX_PER_DAY` (4) Reels a
day, also not with late parts or "post now". What does not fit moves to the next days.

Send a video to the bot (as a File) to add it: it asks the channel and the series name
(docs/TELEGRAM_UPLOAD.md). The bot also tells you when a part is 30+ minutes late, and why
(for example "Waiting for Part 24 to be posted first").

## 2. Start automatically with Windows
From the project folder (with nothing else of AutoReel running):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
```

If it says "Access is denied", open PowerShell as Administrator and run it again.
To undo: `powershell -ExecutionPolicy Bypass -File scripts\uninstall_autostart.ps1`

## Series
Name the video file after the story, e.g. `Sand Falling.mp4`, and drop it in `data\inbox`.
Every part becomes "Sand Falling • Part N" (cover, video, caption) with `#SandFalling`.
Two series take turns: 10:00 A, 13:00 B, 18:00 A, 21:00 B. Parts always go out in order,
Part N-1 gets a comment "Part N is out now!", parts are rendered 48 h before posting and
their files are deleted 3 days after posting (the full video is kept).

## 3. Choose how automatic it is (`.env`)
- `AUTOREEL_PUBLISH_ALSO_STORY=true` - also post every Reel as a Story (set `false` to stop).
- `AUTOREEL_AUTOPILOT_MODE=review` - waits for you to approve clips (safer, default).
- `AUTOREEL_AUTOPILOT_MODE=full` - approves the best clips (score >= `AUTOPILOT_MIN_SCORE`,
  no warning flags, max `AUTOPILOT_MAX_CLIPS_PER_VIDEO`), renders and schedules them.

After changing `.env`, restart: Task Scheduler -> AutoReel Autopilot -> End, then Run
(or simply restart the laptop).

Logs: `data\logs\autoreel.log`. Weekly reports: `data\reports`.
