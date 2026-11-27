# Connect Instagram (one-time setup)

New Meta apps use **API setup with Unified login**: a business portfolio owns the app and your
Instagram account, and you get a **system-user access token** that does not expire.
Meta changes its dashboard often, so button names may differ slightly.

## 1. Professional account
Instagram app -> Settings -> **Account type and tools** -> **Switch to professional account** -> **Creator**.

## 2. Meta app and business portfolio
1. https://developers.facebook.com -> **My Apps** -> **Create app** -> use case
   **Manage messaging & content on Instagram**.
2. Create or select a **business portfolio** when asked (choose "Verify later": verification is
   only needed for App Review / other people's data).

## 3. Configuration and token
In the app: **Use cases -> Customize -> API setup with Unified login**:
1. **Create new configuration** and select your Instagram account as the asset.
2. Generate the **system-user access token** (it starts with `EAA`). Copy it.

Never paste the token in chat, screenshots, `.env.example` or GitHub.

## 4. Give the token to AutoReel
Add to `.env`:

```
AUTOREEL_INSTAGRAM_ACCESS_TOKEN=paste-here
AUTOREEL_INSTAGRAM_API_HOST=graph.facebook.com
# Only if ig-connect cannot find it automatically:
AUTOREEL_INSTAGRAM_ACCOUNT_ID=
```

The Instagram account ID is shown in Meta Business settings -> Accounts -> Instagram accounts.

```powershell
python -m autoreel.cli ig-connect
```

## 5. Public link for videos
Instagram downloads each Reel from a temporary Cloudflare link that AutoReel opens for one
file and closes afterwards:

```powershell
winget install --id Cloudflare.cloudflared
python -m autoreel.cli tunnel-test "data\outputs\<video_id>\<some clip>.mp4"
```
