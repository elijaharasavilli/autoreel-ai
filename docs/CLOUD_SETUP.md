# Cloud server: posting while the laptop sleeps

The laptop keeps doing the heavy work (transcribing, captions, rendering). A small
always-on server only **posts**. Every few minutes, while the laptop is on, Autopilot
copies the parts due in the next 3 days to the server, over SSH. The server posts each
one at its time (Reel, cover, Story, "Part N is out" comment), keeps parts in order,
sends the Telegram messages, and tells the laptop what it posted.

```
Laptop (when on)                         Cloud server (always on)
inbox -> transcribe -> plan -> captions
-> render -> ---- SSH copy (3 days ahead) ---->  posts at 23:20, 23:30 ...
<---- results.json (what was posted) ----        Telegram: "Posted: ..."
```

**What to know**

- The laptop must be **on at least once every 3 days** (to send the next parts).
  Change `AUTOREEL_RELAY_HANDOVER_HOURS` for a longer or shorter window.
- Telegram **commands** (/status, /postnow...) are answered by the laptop, so they work
  only while it is on. **Posting and "Posted" messages** come from the server, always.
- Changes you make on the laptop (new time, cancel, caption edit, /rearrange) reach the
  server at the next check (every 5 minutes while the laptop is on).
- If the server can't be reached, nothing is lost: parts not yet sent are posted by the
  laptop as before.

## 1. Create a free server (Oracle Cloud "Always Free")

1. Sign up at oracle.com/cloud/free. A card is needed for identity checks; Always Free
   resources are not charged.
2. Menu > Compute > Instances > **Create instance**.
   - **Image:** Canonical Ubuntu **24.04**.
   - **Shape:** Ampere (VM.Standard.A1.Flex) with 1 OCPU and 6 GB memory, or
     VM.Standard.E2.1.Micro. Both are "Always Free eligible".
     ("Out of host capacity" means none free right now: try another availability
     domain or later.)
   - **SSH keys:** "Generate a key pair for me" > **Save private key**. Keep this file
     safe, for example `C:\Users\Dell\.ssh\autoreel-cloud.key`.
3. Create. Copy the **Public IP address** from the instance page.

**Important: Oracle may stop Always Free servers it considers idle** (very low CPU,
network and memory for 7 days). This server is quiet most of the time, so this can
happen. The usual fix is to upgrade the account to **Pay As You Go** (Billing >
Upgrade): Always Free resources stay free, and you are only charged if you create paid
resources. Read Oracle's terms before you do this. If you'd rather not, any small Linux
server (a cheap VPS) works the same way.

## 2. Install AutoReel on the server

First push the latest code to GitHub (on the laptop: `git add .`, `git commit`, `git push`).

On the laptop, in PowerShell, log in to the server once (answer **yes** the first time):

```powershell
ssh -i C:\Users\Dell\.ssh\autoreel-cloud.key ubuntu@PUBLIC-IP
```

Windows may refuse a key file that other users can read. If it says "UNPROTECTED
PRIVATE KEY FILE", run this once and try again:

```powershell
icacls C:\Users\Dell\.ssh\autoreel-cloud.key /inheritance:r /grant:r "$($env:USERNAME):(R)"
```

Then, **on the server** (in that same window):

```bash
curl -fsSL https://raw.githubusercontent.com/elijaharasavilli/autoreel-ai/main/scripts/cloud_install.sh -o cloud_install.sh
bash cloud_install.sh https://github.com/elijaharasavilli/autoreel-ai.git
exit
```

It installs cloudflared, downloads AutoReel and starts it as a background service that
also starts after every reboot.

## 3. Connect the laptop

Add to `.env` (each on its own line):

```
AUTOREEL_RELAY_HOST=ubuntu@PUBLIC-IP
AUTOREEL_RELAY_SSH_KEY=C:/Users/Dell/.ssh/autoreel-cloud.key
```

Then:

```powershell
python -m autoreel.cli relay-setup
python -m autoreel.cli relay-sync
Stop-ScheduledTask -TaskName "AutoReel Autopilot"
Start-ScheduledTask -TaskName "AutoReel Autopilot"
```

`relay-setup` sends your accounts, tokens and Telegram settings to the server (only your
user can read them there). **Run it again whenever you add an account or change a token.**
`relay-sync` sends the parts due in the next 3 days right away (it renders any that are
not rendered yet, so the first time can take a while).

## Everyday commands

| Command | What it does |
|---|---|
| `python -m autoreel.cli relay-status` | How many posts the server has, and what it did |
| `python -m autoreel.cli relay-sync` | Send new parts now and read results |
| `python -m autoreel.cli relay-setup` | Re-send accounts and tokens |
| `/pause`, `/resume` (Telegram) | Also pause and resume the server |

On the server: `journalctl -u autoreel-relay -f` shows its log, and
`bash cloud_install.sh` again updates the code after you push changes to GitHub.
