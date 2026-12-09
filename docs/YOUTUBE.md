# YouTube channels

AutoReel can post to YouTube channels as well as Instagram. Each YouTube channel is an
account with its own inbox folder, language, posting times and daily limit, just like the
Instagram accounts.

**How YouTube parts differ from Reels**

| | Instagram Reels | YouTube |
|---|---|---|
| Part length | 2:30 to 3:00 | 18 to 22 minutes (aims for 20) |
| Shape | Vertical 1080 × 1920 | Same shape as your video (no crop); very large videos are scaled down to 1920 on the long side |
| Cut points | Cliffhangers | Cliffhangers (same planner, longer parts) |
| Extras | Cover, Story, "Part N is out" comment | Thumbnail, tags, "Previous part" link in the description |
| Inbox folder | `data/inbox/<account>` | `data/inbox/<channel>`, e.g. `data/inbox/yt-telugu` |

Videos for YouTube go in the channel's **own folder**. A video dropped there becomes
YouTube parts only; Instagram folders keep making Reels.

## 1. Google Cloud: one-time setup (about 15 minutes)

1. Open **console.cloud.google.com** and create a project, for example `AutoReel`.
2. **APIs & Services → Library**: search **YouTube Data API v3** and click **Enable**.
3. **Google Auth Platform → Branding** (older screens: *OAuth consent screen*): fill in
   the app name (`AutoReel`) and your email. Choose **External** for the audience.
4. **Audience**: click **Publish app** so the status says **In production**.
   - Important: while an app is in *Testing*, Google's sign-in stops working after
     **7 days** and AutoReel would need to be connected again every week.
   - Published but not verified is fine for your own channels. During sign-in, Google
     shows "Google hasn't verified this app": click **Advanced → Go to AutoReel**.
5. **Clients → Create client** → Application type **Desktop app** → name `AutoReel` →
   **Create**. Copy the **Client ID** and **Client secret**.
6. Add them to `.env`, each on its own line:

   ```
   AUTOREEL_YOUTUBE_CLIENT_ID=paste-the-client-id
   AUTOREEL_YOUTUBE_CLIENT_SECRET=paste-the-client-secret
   ```

The client secret is private, like your Instagram token: only in `.env`, never on
GitHub or in a photo.

## 2. Verify each channel by phone (free, 2 minutes)

Open **youtube.com/verify** while signed in to the channel. Without it, YouTube refuses
videos **longer than 15 minutes** and custom thumbnails.

## 3. Connect the channels

One command per channel. A browser window opens: pick the channel's Google account (or
the channel, if you have several under one Google account) and press **Allow**.

```powershell
python -m autoreel.cli youtube-connect yt-english --language en --label "English YouTube"
python -m autoreel.cli youtube-connect yt-telugu --language te --label "Telugu YouTube"
python -m autoreel.cli youtube-connect yt-hindi --language hi --label "Hindi YouTube"
```

Optional settings for each channel (add them to the same command, or run it again later):

| Option | Meaning | Default |
|---|---|---|
| `--times 18:30,21:00` | Posting times (this computer's clock) | `18:30` |
| `--max-per-day 2` | Most uploads a day for this channel | `1` |
| `--per-series 1` | Most parts of one series a day | `1` |
| `--min-minutes 18 --preferred-minutes 20 --max-minutes 22` | Part length | 18 / 20 / 22 |
| `--privacy unlisted` | private, unlisted or public | `private` |

Check them with:

```powershell
python -m autoreel.cli accounts
```

Then restart Autopilot, and if you use the cloud server, send it the new channels:

```powershell
python -m autoreel.cli relay-setup
Stop-ScheduledTask -TaskName "AutoReel Autopilot"
Start-ScheduledTask -TaskName "AutoReel Autopilot"
```

## 4. Public videos: Google's audit

YouTube makes every video uploaded through a new, unaudited app **private**. Until the
audit is approved:

- AutoReel uploads each part as **private** (the default) and Telegram tells you
  "uploaded as private".
- Make a part public in **YouTube Studio → Content → Visibility → Public**.

To post publicly by itself, ask Google for an audit with the **YouTube API Services Audit
and Quota Extension Form** (free; it asks what the app does and how it uses the API).
After approval, set this in `.env` and restart Autopilot:

```
AUTOREEL_YOUTUBE_PRIVACY=public
```

## Limits to know

- **Daily quota**: YouTube allows a limited number of API uploads per day per Google
  Cloud project (100 by default). AutoReel's one to a few uploads a day per channel are
  far below it. If the limit is reached, the upload is tried again later.
- **Upload time**: a 20-minute part can be several hundred MB. From the laptop that can
  take a while on slow internet; the cloud server uploads much faster.
- **Thumbnails** need a phone-verified channel (step 2). Without it the video is still
  posted, just with YouTube's own thumbnail.
- **"Sign-in expired"** in Telegram means the app was left in *Testing* or you removed
  its access: publish the app (step 1.4) and run `youtube-connect` again for that channel.
