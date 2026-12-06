# Hotspot Movie Server

Turn your laptop into a movie server. Anyone connected to your laptop's
**Mobile Hotspot** (or the same WiFi) can browse and watch every movie in a
folder from their phone, tablet or smart TV — using **VLC**, a browser, or any
DLNA app.

- **One double-click** on Windows: turns on the hotspot, opens the firewall, starts the server
- **Shows up in VLC → Local Network** by itself (DLNA / UPnP) — no typing, no password
- **Seeking works** (HTTP range requests), 4K files are fine
- **Adapts while it streams** — chunk size follows the phone's speed, the disk reads ahead while WiFi sends, dropped connections are silent (no tracebacks)
- **Smart hotspot band (Windows)** — 5 GHz when the phone is close (fast), 2.4 GHz when it is far (long range), switched automatically
- **Subfolders** become folders in VLC; `movie.srt` next to `movie.mkv` is offered as subtitles
- **No install** beyond Python 3 — single file, standard library only
- Works on **Windows, macOS and Linux**

## Quick start (Windows)

1. Install [Python 3](https://www.python.org/downloads/) (tick *"Add python.exe to PATH"*), or run `winget install Python.Python.3.12`.
2. Copy `movie_server.py` and `Start Movie Server.bat` into your movies folder.
3. Double-click **`Start Movie Server.bat`**.
   - It turns on Mobile Hotspot and prints the WiFi name and password.
   - The first time, click **Yes** on the admin prompt (adds two firewall rules).

Prefer to keep the tool somewhere else? Drag your movie folder onto the `.bat`,
or set `MOVIE_FOLDER` at the top of the `.bat` file.

## Watching on a phone / tablet / TV

Connect the device to the laptop's hotspot, then pick one:

| Way | How |
|-----|-----|
| **VLC Local Network** (easiest) | VLC → *Browse* / *Local Network* → **Movies on &lt;laptop&gt;** → tap a movie |
| **VLC playlist** | VLC → *Open Network Stream* → `http://192.168.137.1:8000/playlist.m3u` |
| **Browser** | Open `http://192.168.137.1:8000` → tap *VLC (Android)*, *VLC (iPhone)* or *Play in browser* |
| **Smart TV / Kodi / other DLNA apps** | Look for **Movies on &lt;laptop&gt;** in the TV's media / sources menu |

`192.168.137.1` is the usual Windows hotspot address; the server window prints
the real address.

> **VLC asks for an SMB login?** That is Windows file sharing, not this server.
> Cancel it and pick the entry named **Movies on &lt;laptop&gt;** instead.

Tip: many MKV/HEVC movies won't play inside a phone browser — use VLC.

## macOS / Linux

```sh
chmod +x start.sh
./start.sh /path/to/movies
# or
python3 movie_server.py /path/to/movies
```

Turn on your system's hotspot (or just use the same WiFi), then open the
printed address on your devices. You may need to allow TCP port 8000 and
UDP port 1900 in your firewall.

## Smart hotspot band (Windows)

5 GHz is faster but does not reach far; 2.4 GHz is slower but goes through
walls. With `--band auto` (the default on Windows) the server checks every
phone on the hotspot every few seconds with a short ping burst and picks the
band for you:

| Situation | What happens |
|-----------|--------------|
| On 5 GHz and a phone keeps losing packets (≥ 15 %) or the round trip floor is ≥ 40 ms for 30 s | Switches to **2.4 GHz** right away (playback is already stuttering) |
| On 2.4 GHz, every phone strong (≤ 5 % loss, ≤ 6 ms) for 2 min **and nothing is playing** | Tries **5 GHz** |
| A phone doesn't come back, or is weak, on 5 GHz | Back to 2.4 GHz; waits 10 min, then 20, 40 … up to 2 h before trying 5 GHz again |

Changing band restarts the hotspot, so phones drop for about 5–15 seconds and
reconnect by themselves. That is why moving *up* to 5 GHz only happens while
nothing is playing. Live numbers: `http://192.168.137.1:8000/status`.

If the hotspot will not start on 5 GHz, the server goes back to 2.4 GHz by
itself (about 15 s) and stops trying 5 GHz until it is restarted. This happens
with Intel WiFi cards (AX200/AX201/AX210…) when the laptop's WiFi is not
connected to any network, for example when the internet comes over Ethernet
or USB: Intel only starts a 5 GHz signal after it has seen a nearby 5 GHz
network that tells it the country. Windows still lists 5 GHz as supported.
Connect the laptop's WiFi to a 5 GHz network to make 5 GHz hotspot work.

Use `--band 2.4` or `--band 5` to pin a band, or `--band off` to leave the
hotspot settings alone. Needs Windows 11 and a WiFi adapter that supports
5 GHz hotspot (the status page lists the supported bands).

## Options

```
python movie_server.py [FOLDER] [--port 8000] [--name "Movies"] [--no-dlna]
                       [--band auto|2.4|5|off]
```

| Option | Meaning |
|--------|---------|
| `FOLDER` | Folder with your movies (default: the folder the script is in) |
| `--port`, `-p` | HTTP port (default `8000`) |
| `--name`, `-n` | Name shown in VLC Local Network / TVs |
| `--no-dlna` | Turn off DLNA discovery (web page and playlist still work) |
| `--band` | Hotspot WiFi band: `auto` (default on Windows), `2.4`, `5`, or `off` |

Supported video types: `mkv mp4 avi mov m4v webm wmv flv ts m2ts mpg mpeg 3gp`.
New movies added to the folder appear right away — no restart needed.
Files and folders whose names start with `.` are hidden.

## Troubleshooting

- **Hotspot doesn't turn on by itself** — Windows usually needs an internet
  connection to start it from a script. Turn it on in *Settings → Network &
  internet → Mobile hotspot*, then run the `.bat` again.
- **Phone can't open the page** — make sure the server window is still open,
  the phone is on the hotspot, and you clicked *Yes* on the firewall prompt.
- **Not in VLC Local Network** — wait ~30 seconds and refresh, or use the
  playlist link. Some networks block discovery; the link always works.
- **Buffering on 4K** — every viewer needs ~20–40 Mbps. Keep phones close so
  `--band auto` can move to 5 GHz, or pin it with `--band 5`. Check
  `/status` for each phone's link quality and speed.
- **Phone keeps dropping every few minutes** — the band is flipping. Pin it
  with `--band 2.4` (or set `BAND=2.4` in the `.bat`) and open an issue with
  the `/status` output.

## Security note

Anyone on the same network can watch the movies in the chosen folder (that's
the point). Only video and subtitle files are served, nothing outside the
folder. Don't run it on public WiFi you don't trust.

## License

[MIT](LICENSE)
