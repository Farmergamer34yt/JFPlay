# JFPlay

A self-hosted, low-latency **PlayStation 5 & PlayStation 4 Remote Play** web client built with **FastAPI**, **WebRTC (`aiortc`)**, and **`pyremoteplay`**. Stream video and audio directly to any modern browser with full gamepad, keyboard, and mouse support—no official Sony desktop client required.

---

## Features

* **Low-Latency WebRTC Streaming:** Real-time 90 kHz video clocking with a configurable drop-oldest frame buffer (1–4 frames) and resampled 48 kHz stereo Opus audio.
* **Built-In PSN OAuth & Persistent Pairing:** Sign in once through Sony's OAuth redirect flow, save your profile to persistent storage, and pair consoles using only the 8-digit Remote Play PIN.
* **Dynamic Stream Profiles & Presets:** Switch on the fly between *Competitive (720p@60)*, *Balanced (1080p@60)*, *High Quality*, and *Bandwidth Saver (540p@30)*—or fine-tune resolution, FPS, bitrate quality, HDR, and buffer sizes.
* **Gamepad, Keyboard & Mouse Controls:**
  * Native browser Gamepad API support with configurable stick deadzones and dual-rumble vibration feedback.
  * Fully rebindable Keyboard & Mouse controls (saved in `localStorage`) with **Mouse Aim (Pointer Lock)** to drive the Right Stick.
  * Switchable input modes: *Auto (Gamepad + KB/M)*, *Keyboard + Mouse Only*, or *Gamepad Only*.
* **Live Telemetry & Diagnostics:** Built-in HUD showing WebRTC connection state, FPS, RTT, stick coordinates, and rumble status—plus a synthetic **WebRTC Test Pattern** target for testing latency without a console.
* **Modern PS5 Compatibility:** Includes runtime shims for modern PS5 Takion protocol handshakes (`client_version=12`), PyAV `Flags.low_delay`, and `pyee` event emitters.

---

## Quick Start (Docker / ZimaOS)

Run the container with host networking so UDP discovery (DDP) and WebRTC ICE candidates work cleanly on your LAN:

```bash
docker run -d \
  --name jfplay \
  --restart unless-stopped \
  --network host \
  -e PORT=8443 \
  -e DATA_DIR=/data \
  -e HOME=/data \
  -e DEFAULT_FPS=60 \
  -e DEFAULT_RESOLUTION=1080p \
  -e PS5_CLIENT_VERSION=12 \
  -e TZ=America/Denver \
  -v /DATA/AppData/jfplay/data:/data \
  ghcr.io/farmergamer34yt/jfplay:latest
```

> **Important:** Keep `-e HOME=/data` and the `/data` volume mount so your PSN OAuth profile and console pairing keys persist across container updates.

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PORT` | `8443` | Web server port. |
| `DATA_DIR` | `/data` | Directory for `consoles.json` and persistent app data. |
| `HOME` | `/data` | Ensures `pyremoteplay` stores `.pyremoteplay/profiles.json` on the mounted volume. |
| `DEFAULT_FPS` | `60` | Default stream frame rate (`30` or `60`). |
| `DEFAULT_RESOLUTION` | `1080p` | Default stream resolution (`360p`, `540p`, `720p`, `1080p`). |
| `PS5_CLIENT_VERSION` | `12` | Takion protocol version sent during the PS5 handshake. Bump if a future firmware update requires it. |
| `TZ` | `UTC` | Container timezone. |

---

## Setup & Pairing

1. **Open JFPlay** in your browser at `http://<server-ip>:8443` (or `https://` if behind a reverse proxy—HTTPS is recommended for Pointer Lock and Gamepad APIs).
2. **Sign in to PSN:**
   * Click **Sign In** in the sidebar and open Sony's official login page in a new tab.
   * Complete the login until you reach the blank `redirect` page.
   * Copy the **entire URL** from the address bar, paste it into JFPlay, and click **Save PSN Account**.
3. **Add Your Console:**
   * Click **+ Console**, enter a name and your PlayStation's LAN IP address, and save.
4. **Pair with 8-Digit PIN:**
   * On your PlayStation, go to **Settings → System → Remote Play → Link Device** to display an 8-digit PIN.
   * Click **Pair** on your console card in JFPlay, enter the PIN, and submit.
5. **Connect & Play:**
   * Click **Connect** to start streaming. Use **Wake** to wake a console from Rest Mode.

---

## Default Keyboard & Mouse Controls

All bindings can be customized in **⚙ Settings → Controls & Keybinds** and are saved automatically in your browser:

| PlayStation Input | Default Binding |
| :--- | :--- |
| Left Stick | `W` `A` `S` `D` |
| Right Stick | `I` `J` `K` `L` or **Mouse Aim (Pointer Lock)** |
| Cross (✕) / Circle (○) | `Space` / `C` |
| Square (□) / Triangle (△) | `R` / `F` |
| L1 / R1 | `Q` / `E` |
| L2 / R2 | `Right Click` / `Left Click` |
| L3 / R3 | `Left Shift` / `V` |
| D-Pad | `Arrow Keys` |
| Options / Create / Touchpad / PS | `Enter` / `Tab` / `M` / `Home` |

*Click **Mouse Aim** in the toolbar (then click the video) to lock your cursor to the Right Stick. Press `Esc` to unlock.*

---

## Troubleshooting

* **Asked to re-pair after disconnecting:** Verify `-e HOME=/data` is set in your `docker run` command and check that `/data/.pyremoteplay/profiles.json` exists. Always use the **Disconnect** button so the server cleanly closes the Remote Play session on the PS5.
* **No audio on connect:** Modern browsers block unmuted autoplay until you interact with the page—click the video canvas once or adjust the volume slider.
* **`Version not accepted` in container logs:** Sony occasionally increments the PS5 Remote Play protocol version in firmware updates. Recreate the container with `-e PS5_CLIENT_VERSION=13` (or the latest version) without needing to rebuild the image.
