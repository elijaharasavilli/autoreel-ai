# Several Instagram accounts (English, Telugu, Hindi)

One AutoReel runs all your channels. Each account has its own language, posting times
and daily limit. Each video belongs to one account, and all its parts go there.

## 1. Add the accounts

Your existing account becomes **english** automatically. Add the others with their
Instagram account IDs (Meta Business settings > Accounts > Instagram accounts):

```powershell
python -m autoreel.cli account-add telugu --ig-id TELUGU-ID --language te --times 19:00,22:00
python -m autoreel.cli account-add hindi --ig-id HINDI-ID --language hi --times 19:30,22:30
python -m autoreel.cli accounts
```

- All accounts in the same Meta business portfolio can share your one token (the one
  in `.env`). If an account has its own token, add `--token ...`.
- Without `--times`, an account uses `AUTOREEL_PUBLISH_TIMES` from `.env`.
- `--max-per-day 4` and `--per-series 2` set its limits (default: the `.env` values).
- `--caption-language en` writes English captions for a Telugu or Hindi channel.
- Run the same command again to change an account. Restart Autopilot afterwards.

## 2. Drop each video into its account's folder

```
data\inbox\            -> english (the default account)
data\inbox\telugu\     -> telugu
data\inbox\hindi\      -> hindi
```

The folder decides the account and the spoken language (Whisper is told "Telugu", for
example). Name the file after the series in English letters (`Raju Katha.mp4`), so the
cover and hashtag read well.

Already added a video? Set its account in the dashboard (Videos & clips > Instagram
account) or with `python -m autoreel.cli video-account VIDEO-ID telugu`, then use
`rearrange` so its waiting parts get that account's times.

Or send the video to your Telegram bot: it asks the channel and the series name
(docs/TELEGRAM_UPLOAD.md).

## Best clips instead of a story

Put a video in the `best clips` folder inside a channel's folder:

```
data\inbox\hindi\best clips\
```

AutoReel then makes only its strongest moments (20 to 60 seconds, set in `.env`), best score
first, without Part numbers. You can also choose **Best clips** when you send a video on
Telegram, or make a whole channel post best clips: `/settings` > the channel > **Make best
clips**. The moments are picked mostly from speech, so talks, interviews and dialogue suit it.

## A long story in several videos

Give every video of one story the same series name on the same account
(`Love Ki Century.mp4`, then the next file also named `Love Ki Century`, or pick the
series on Telegram). The numbering goes on (Part 13 after Part 12), the later video's
parts are scheduled after the earlier ones, Part 13 waits until Part 12 is posted, and
the "Part 13 is out" comment goes on Part 12.

## Two accounts saved the wrong way round

If, say, your Hindi channel was saved as `telugu` and your Telugu channel as `hindi`:

```powershell
.venv\Scripts\python -m autoreel.cli account-swap telugu hindi
```

The folder names and languages stay; the Instagram accounts behind them trade places.
Every video already added keeps posting to the same real Instagram account, waiting
inbox files move to the matching folder, and the cloud server is told.

Videos that were heard in the wrong language (Whisper was told "Telugu" for a Hindi
video) can be made again, as long as none of their parts is on Instagram yet:

```powershell
.venv\Scripts\python -m autoreel.cli redo-video "love ki" --all
```

It cancels the waiting parts, listens again in the right language, plans the parts and
writes new captions (in review mode: approve them again in the dashboard).

## What changes per account

| | |
|---|---|
| Speech to text | in the account's language |
| Captions | written in that language (Telugu script / Devanagari), with "Follow for Part N" and "Part N is out" in that language, plus tags like #telugu |
| Subtitles and covers | a font with Telugu and Hindi letters (Windows' Nirmala UI) |
| Posting | its own times, daily limit and token; series of one account take turns |
| Learning | each account learns from its own Reels |
| Telegram | messages start with the account name, e.g. "[Telugu] Posted: ..." |

**Honest limits:** Whisper "small" and the small local caption model are weaker in
Telugu and Hindi than in English. Check the first captions before you switch to full
mode. A bigger Whisper model (`AUTOREEL_WHISPER_MODEL=medium`) is more accurate but
about 3 times slower.
