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

## Tests

`python -m unittest discover -s tests` (needs ffmpeg; no token).
