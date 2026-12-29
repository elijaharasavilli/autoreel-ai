# Send videos to AutoReel from your phone (Telegram)

Send a video to your AutoReel bot and it lands in the right inbox folder by itself.
The laptop must be on (Autopilot running), like for everything else.

## How it works

1. In Telegram, open your bot, tap 📎 → **File** and pick the video.
   (Sending it as a **File** keeps the full quality; as a normal video Telegram shrinks it.)
2. The bot asks **which channel** (buttons: English Stories, Hindi Stories, ...).
3. The bot asks **the series name**:
   - tap one of your recent series to add the **next part** of it (the numbering goes on:
     if the first video ended at Part 12, this one starts at Part 13), or
   - type a new name, for example `Love Ki Century`.
4. A card shows the channel, the series and the size. Tap **✅ Start**.
5. The bot downloads it (progress every 10%), saves it as
   `data\inbox\<channel>\<Series name>.mp4`, and Autopilot carries on as usual:
   "New video found…", "Done…", "Posted…".

- Several videos at once: the bot asks about them one after the other, and shows the open
  question again with each new video. `/waiting` lists them all and can remove old ones.
- If the same file is already in AutoReel (you also copied it to the laptop), the bot says so.
- On the last card you can choose **Story parts** or **Best clips** for this video.
- **✖ Cancel** at any step forgets that video. Commands like `/status` still work meanwhile.
- Only your own chat is listened to.

## Videos over 20 MB (one-time setup, about 5 minutes)

A normal bot can only download 20 MB (about a minute of phone video). For bigger videos
(up to 2 GB, Telegram's own limit) AutoReel uses Telegram's full connection, as your bot.
It needs two values from Telegram:

1. On the laptop, open **https://my.telegram.org**, log in with your phone number
   (Telegram sends you a code in the app).
2. Click **API development tools**. Fill in any app title (`AutoReel`) and short name
   (`autoreel`), platform **Desktop**, then **Create application**.
3. Copy **App api_id** (a number) and **App api_hash** (letters and numbers) into `.env`:

   ```
   AUTOREEL_TELEGRAM_API_ID=1234567
   AUTOREEL_TELEGRAM_API_HASH=0123456789abcdef0123456789abcdef
   ```

   They are secret like your tokens: only in `.env`, never on GitHub or in a photo.
4. Check it (it logs in once and remembers it in `data\secrets`):

   ```powershell
   .venv\Scripts\python -m autoreel.cli telegram-bigfiles
   ```

   It should say **[OK] Connected as @yourbot**.
5. Restart Autopilot. A big video you already sent is downloaded then by itself.

How fast a 2 GB video comes in depends on your internet (often 5 to 20 minutes on Wi-Fi).
