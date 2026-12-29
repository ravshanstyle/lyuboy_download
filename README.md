# lyuboy_download
you can download any video from any platform


## Features

- Preview with thumbnail, title, platform and duration
- Video quality and audio format choices
- "My downloads" history, queue position and cancel

Set `BOT_TOKEN` as an environment variable. Attach a Railway volume to keep history and playlists across deploys.

## Inline mode

Type `@Lyuboy_yuklabot <video link>` in any chat. A saved video appears at once.
A new one is downloaded, uploaded to a private storage channel and shared by its
Telegram `file_id`. If that takes more than about 8 seconds, type the link again
shortly, or tap the button above the results to get it in the bot's chat.

### Setup

1. In @BotFather send `/setinline`, choose @Lyuboy_yuklabot and enter a
   placeholder such as `Paste a video link`.
2. In Telegram create a new **channel**, set it to **Private**.
3. Add @Lyuboy_yuklabot as an administrator with **Post messages** enabled.
4. Get the channel ID: post a message there, open the channel in
   web.telegram.org and copy the number after `#` (it starts with `-100`).
5. In Railway, open the service's Variables tab, add `INLINE_STORAGE_CHANNEL_ID`.
6. Attach a Railway volume to the service (mount path `/data`), so the video
   cache, history and playlists survive deploys.
7. Deploy. The log should say `Inline mode storage channel is ready`.

### Variables

| Name | Required | Default |
|---|---|---|
| `BOT_TOKEN` | yes | |
| `INLINE_STORAGE_CHANNEL_ID` | for inline downloads | |
| `MAX_DURATION_SECONDS` | no | 3600 |
| `DOWNLOAD_TIMEOUT_SECONDS` | no | 600 |
| `INSTAGRAM_COOKIES` | no | |

### Instagram login

Instagram hides many videos from visitors who are not logged in. To allow them,
log in to a **spare** account in your browser, export its cookies for
instagram.com in Netscape `cookies.txt` format, and paste the whole text into
the `INSTAGRAM_COOKIES` variable in Railway. These cookies give access to that
account: never commit them or share them. Export again when they expire.

No `DATABASE_URL`: everything is in SQLite on the volume.

### Limits

- Videos up to 50 MB and 1 hour; live streams are refused (private chat too).
- 20 new downloads per user per 10 minutes; saved videos do not count.
- Saved videos are forgotten after 30 days without use (at most 5000).
- Run one replica: SQLite and the duplicate-download lock are local.

## YouTube

YouTube often answers servers with "Sign in to confirm you're not a bot". The bot
has two tools against it, both used for YouTube links only:

- a **PO Token provider** (`bgutil-ytdlp-pot-provider`), built into the image;
- optional **login cookies** of a dedicated account.

Neither is guaranteed to work. If YouTube blocks the server's IP address,
cookies do not lift the block.

| Variable | Default | Meaning |
| --- | --- | --- |
| `YOUTUBE_COOKIES_B64` | | cookies.txt, base64 encoded |
| `YOUTUBE_COOKIES_FILE` | | path to a cookies.txt on a volume, used when the above is empty |
| `YOUTUBE_AUTH_ENABLED` | true | `false` ignores the cookies |
| `YOUTUBE_POT_ENABLED` | true | `false` turns the token provider off |
| `YOUTUBE_POT_SERVER_HOME` | /opt/bgutil/server | where the provider is installed |
| `YOUTUBE_PLAYER_CLIENTS` | default,mweb | yt-dlp player clients, used with the provider |
| `YOUTUBE_MAX_CONCURRENT` | 2 | YouTube requests at once |
| `YOUTUBE_BLOCK_COOLDOWN_SECONDS` | 900 | pause after YouTube blocks the server |

### Exporting the dedicated account's cookies

Use a Google account made only for the bot, never a personal one. Google may
restrict or ban it. The bot never needs its password or codes.

1. Open a private (incognito) window and sign in to YouTube with that account.
2. In the same tab, open `https://www.youtube.com/robots.txt`. Keep it the only
   private tab.
3. With a cookie export extension
   ([see yt-dlp's list](https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp)),
   export the `youtube.com` cookies in Netscape format as `cookies.txt`.
4. Close the private window and do not open that session again, or YouTube
   replaces the cookies and the exported ones stop working.
5. Encode the file:
   - Linux: `base64 -w0 cookies.txt`
   - macOS: `base64 -i cookies.txt`
   - Windows PowerShell: `[Convert]::ToBase64String([IO.File]::ReadAllBytes("cookies.txt"))`
6. In Railway, open the service's **Variables**, add `YOUTUBE_COOKIES_B64` with
   that text, seal it, and deploy. Delete `cookies.txt` from your computer.

Never paste cookies into a chat or commit them: they give access to the account.
The bot keeps them in memory, writes no copy to disk and removes them from its
logs. Cookies YouTube refreshes are kept until the next restart only.

### PO Token provider

Nothing to set up and no second service: the `Dockerfile` installs the provider
and yt-dlp runs it with Deno when a token is needed. Its version there
(`BGUTIL_VERSION`) must match the one in `requirements.txt`.

### Reading the logs

- At start: `YouTube login: on` or `off (reason)`, and
  `YouTube PO Token provider: ready`, `off` or `unavailable`.
- `[pot:...] Generating a ... PO Token`: the provider was used.
- `YouTube failed: reason=... login=... provider=...`, where the reason is
  `blocked`, `login-required`, `forbidden`, `network`, `javascript-runtime` or
  `other`. Only `forbidden` and `network` are retried (3 attempts).
- `rejected the cookies`: export them again.

### Turning it off

Set `YOUTUBE_AUTH_ENABLED=false` and `YOUTUBE_POT_ENABLED=false`. To remove the
change completely, revert its pull request or roll back to the previous
deployment in Railway.

## Tests

`python -m unittest discover -s tests` (needs ffmpeg; no token).
