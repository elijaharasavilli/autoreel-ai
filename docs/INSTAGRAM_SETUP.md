# Connect Instagram (one-time setup)

AutoReel AI uses the official **Instagram API with Instagram Login**. No Facebook Page is needed.
Meta changes its dashboard from time to time, so button names may differ slightly.

## 1. Professional account
Instagram app → Settings → **Account type and tools** → **Switch to professional account** → **Creator**.

## 2. Meta app
1. Go to https://developers.facebook.com → **My Apps** → **Create app**.
2. Choose the use case for managing content on Instagram, app type **Business**.
3. In the app, open **Instagram → API setup with Instagram login**.
4. If asked, add your Instagram account under **App roles → Roles** as an Instagram tester and
   accept the invite in Instagram.
5. In **Generate access tokens**, click **Add account**, log in to Instagram, allow the permissions
   (`instagram_business_basic`, `instagram_business_content_publish`), and copy the token.

## 3. Give the token to AutoReel
Paste it into `.env` (never into `.env.example`, never on GitHub, never in screenshots):

```
AUTOREEL_INSTAGRAM_ACCESS_TOKEN=paste-here
```

Then run:

```powershell
python -m autoreel.cli ig-connect
```

The token is copied to `data\secrets\instagram.json` and refreshed automatically before it expires.

## 4. Public link for videos
Instagram downloads each Reel from a public link. AutoReel opens a temporary Cloudflare link for
one file only while Instagram downloads it, then closes it.

```powershell
winget install --id Cloudflare.cloudflared
python -m autoreel.cli tunnel-test "data\outputs\<video_id>\<some clip>.mp4"
```
