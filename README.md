# TT Music

A small, self-hosted web player for the music posted in a public Telegram channels.
Configure one or more channels to get a searchable library and a ZIP for each channel.

- **Backend:** FastAPI + [Telethon](https://docs.telethon.dev). It reads the configured channels, caches the audio on disk, and streams it with seeking support.
- **Frontend:** plain HTML, CSS and JavaScript (no build step), with five themes: Terminal (default), Spotify-inspired, Cyberpunk, Study, and Arcade.
- **Light:** one Python process, no database. A JSON index plus the cached files in `./data`.

## Features

- Streams audio from one or more configured Telegram channels with cover art when available
- Uses artwork embedded in the audio when it is at least as large as the Telegram thumbnail
- Next track is preloaded, so songs change without a wait
- Search, sort, favorites (saved in the browser), shuffle, repeat, keyboard shortcuts, lock-screen controls
- Open the full-screen player from the dock or the current track
- Use the **Lyrics / Focus** dropdown in the full-screen player to turn on either option or both. Focus shows the cover and any enabled lyrics; tap to reveal playback and sharing controls for five seconds. Choose a lyrics transition in Settings or double-click synced lyrics to read the full text.
- Track menu for Play next, Download, and sharing a direct link or QR code
- Playback settings for a sleep timer and a 0–15 second crossfade
- Download individual tracks from the library or channel ZIPs from Settings
- Responsive: phones, tablets, laptops and big screens, portrait and landscape
- Listening profile with session history, top tracks and daily playback time
- Visitor limit (default 20 distinct visitors per hour)
- Branding, default theme and footer links are configured in `.env`

## Quick start (Docker)

You need a Telegram account (it reads the channel through the normal user API) and Docker.

1. **Get API credentials:** at https://my.telegram.org open "API development tools" and create an app. Copy `api_id` and `api_hash`.
2. **Create a session string** (once, on any machine with Python 3):
   ```bash
   python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
   pip install telethon
   python login.py
   ```
   Enter your API ID, API hash, phone number and login code. It prints `TG_SESSION=...`.
3. **Configure:**
   ```bash
   cp .env.example .env
   ```
   Fill in `API_ID`, `API_HASH`, `TG_SESSION` (paste only the long value after the `=`), and `CHANNELS` (or `CHANNEL` for one channel).
4. **Run:**
   ```bash
   docker compose up -d --build
   ```
   The app listens on `127.0.0.1:8000`. Put a reverse proxy in front of it for HTTPS (below).

The first sync takes a few seconds. With `PREFETCH=1` the server then downloads every track in the background.

> The session string is a login to your Telegram account. Keep it secret, never commit `.env`, and consider using a separate Telegram account that has joined the channel.

## Run locally without Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt python-dotenv
DATA_DIR=./data PREFETCH=0 uvicorn app:app --reload --env-file .env
```
Open http://127.0.0.1:8000. `PREFETCH=0` downloads a track only when it is first played, which is nicer while testing.
Do not run the local server and the Docker container at the same time on the same `./data` folder.

## Configuration

All settings are environment variables (in `.env`).

| Variable | Default | What it does |
|---|---|---|
| `API_ID`, `API_HASH` | required | Telegram API credentials |
| `TG_SESSION` | required | Telethon session string from `login.py` |
| `CHANNELS` | falls back to `CHANNEL` | Comma-separated public Telegram channel usernames, e.g. `tirok_words,second_channel` |
| `CHANNEL` | `tirok_words` | Single-channel fallback and the owner of the previous release’s cached index and audio |
| `SITE_NAME` | `TT Music` | Site name in the page title and navigation |
| `DEFAULT_THEME` | `terminal` | `terminal`, `spotify`, `cyberpunk`, `study`, `arcade`, `minecraft`, `omarchy`, `windows11`, or `vicecity`. Visitors can switch, and their choice is remembered |
| `FOOTER_TEXT` | empty | Text shown in the footer |
| `FOOTER_LINKS` | empty | Footer links as `Label\|URL`, comma separated. Only `http(s)` links are accepted |
| `MAX_USERS_PER_HOUR` | `20` | Distinct visitors (by IP) allowed within a rolling hour |
| `SYNC_SECONDS` | `900` | How often the channels are re-scanned |
| `PREFETCH` | `1` | `1` downloads all tracks in the background, `0` only when played |
| `DATA_DIR` | `/data` | Where the index and cached audio live |
| `SITE_ADDRESS` | `music.tirok.ir` | Domain for the optional Caddy service |

Example footer:

```
FOOTER_TEXT=built by TIROK
FOOTER_LINKS=GitHub|https://github.com/TIROK547,Portfolio|https://portfolio.tirok.ir
```

Which posts show up: audio files in the channel (what Telegram calls "music"). Voice notes and plain documents are not included.

## HTTPS

### Option A: self-signed wildcard certificate (works for `*.tirok.ir`)

```bash
./scripts/make-cert.sh tirok.ir          # creates certs/fullchain.pem and certs/privkey.pem
docker compose --profile https up -d --build
```

This starts Caddy on ports 80 and 443 in front of the app, using your certificate for `SITE_ADDRESS`.
The certificate covers `*.tirok.ir` and `tirok.ir` and is valid for 825 days.

A self-signed certificate is encrypted but **not trusted by browsers**, so visitors see a warning unless:

- the domain is behind Cloudflare with SSL mode **Full** (not "Full (strict)"), where Cloudflare shows a trusted certificate to visitors and accepts yours from the server, or
- you import `fullchain.pem` into the trust store of each device that should open the site without a warning.

For a trusted certificate with no warnings, use Let's Encrypt (Option B).

### Option B: you already run a reverse proxy

Keep the app on `127.0.0.1:8000` and proxy to it. With Caddy on the host:

```
music.tirok.ir {
    reverse_proxy 127.0.0.1:8000
}
```
Caddy then gets a free, trusted Let's Encrypt certificate automatically (DNS must point at the server and ports 80 and 443 must be open). With a self-signed certificate on the host, add `tls /path/fullchain.pem /path/privkey.pem` inside the site block.

The visitor limit reads the real client IP from `X-Forwarded-For`, which Caddy sets. If you use another proxy, make sure it sets that header, and keep port 8000 bound to `127.0.0.1` so nobody can reach the app directly and fake it.

## Settings and listening history

Open **Settings** to choose your channels, request a channel by emailing
`dev@tirok.ir`, or switch between Terminal, Spotify, Cyberpunk, Study and Arcade.
The `T` shortcut also cycles through the themes. Terminal uses warm amber
controls and pixel art for missing cover images. Spotify uses a cover gallery
and floating player.
Cyberpunk uses a synth display and angled tabs. Study has a paper-like layout
with serif headings. Arcade uses an amber cabinet, a marquee, and a pixel equalizer.

Open the track’s menu to play it next, download it, or share its link and QR
code. Selecting another track to play next replaces the current selection.

Under **Playback** in Settings, start or cancel a sleep timer and set the
automatic crossfade length. Crossfade starts at Off and is unavailable on iOS.
A shared track is playable even if its channel is outside the recipient's
library selection, as long as that channel is still configured on the server.

**Profile** shows playback time, your most-listened tracks and listening sessions.
A session starts in a new tab or page visit. Reloading the tab keeps its current
session. Settings and listening history are saved in that browser.

## Visitor limit

At most `MAX_USERS_PER_HOUR` distinct IPs can use the site within a rolling hour. A visitor keeps their slot while they are active. Anyone new beyond the limit gets a 503 page with a retry time. Notes:

- The list lives in memory, so it resets when the app restarts.
- It counts IPs, so people behind one network (a family, an office) count as one visitor.
- Background refreshes from an idle open tab do not keep a slot alive.
- Run a single worker (the default) so the count stays accurate.
- `/api/download-all` allows at most 2 zips at once and answers 429 beyond that.

## API

Pass `?channel=<username>` to target a configured channel. The track list includes
all configured channels if the parameter is omitted. Stream, cover, download
and ZIP routes default to the first channel.

| Endpoint | Description |
|---|---|
| `GET /` | The player page |
| `GET /api/tracks` | Track list with channel usernames (JSON) |
| `GET /api/lyrics/{id}?channel=<username>` | Find lyrics for a track in LRCLIB (JSON) |
| `GET /api/stream/{id}` | Audio stream, supports range requests |
| `GET /api/download/{id}` | Download one track |
| `GET /api/share-qr/{id}?channel=<username>` | PNG QR code for the public track link |
| `GET /api/cover/{id}` | Cover thumbnail, when the post has one |
| `GET /api/download-all` | ZIP of every track in the channel |

## Keyboard shortcuts

`Space` play/pause, `N`/`P` next/previous, `Left`/`Right` seek 10s, `Up`/`Down` volume, `M` mute, `S` shuffle, `R` repeat, `F` favorite, `V` visualizer, `T` theme, `/` search, `?` help.

## Project layout

```
app.py              FastAPI app, Telegram sync, cache, zip, visitor limit
login.py            one-time helper that prints TG_SESSION
templates/index.html  page template (site name and config are injected by the server)
static/style.css    all themes and responsive rules
static/app.js       player, visualizers, themes
scripts/make-cert.sh  self-signed wildcard certificate
Caddyfile           optional HTTPS front door (docker compose --profile https)
Dockerfile, docker-compose.yml, requirements.txt, .env.example
data/               runtime cache (git-ignored)
certs/              TLS files (git-ignored)
```

## Troubleshooting

- **`ValueError: Not a valid string`:** `TG_SESSION` is wrong. Run `python login.py` and paste only the long value, on one line, without quotes or the `TG_SESSION=` prefix.
- **`PermissionError` inside `data/`:** the folder was created by Docker as root. Run `sudo chown -R $USER data` (or delete `data/`) before running locally.
- **Empty track list:** check the server log for `sync error:`. The channel must be public, the account must be able to read it, and the posts must be audio files.
- **Telegram can't connect:** Telegram is blocked in some countries. Run `login.py` and the server somewhere that can reach it, or through a proxy.
- **503 "hourly listener limit":** raise `MAX_USERS_PER_HOUR`, or wait for the retry time shown.
- **No visualizer movement on iPhone/iPad:** expected. The animation there is simulated because reading real audio can stop playback when the screen locks.

## Notes

Only share music you have the right to share. This project streams whatever the channel contains and does not check licenses.
