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
