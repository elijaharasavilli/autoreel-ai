# AutoReel update: posts go out even when the Cloudflare link is slow (26 Dec 2026)

**What went wrong:** since about 15 December 2026 Cloudflare sometimes needs many minutes
to publish the name of a new free tunnel (cloudflared issue #1835). AutoReel gave up after
2.5 minutes, 6 times, and then the whole series stopped behind the failed part.

**What changed**

- AutoReel keeps the same link and waits up to 15 minutes.
- Both public DNS services are asked, not only the first one.
- If the link still does not work, the video file goes straight to Instagram without a link.
  Then the cover is a frame of the video, because Instagram takes a cover only by link.
  Telegram says so. This works with the Facebook (unified) login only.
- If that fails too, the post is tried again later, like before.

292 tests. The direct upload was tested with a stand-in, not with the real Instagram.
