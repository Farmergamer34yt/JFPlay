<img src="static/icon.png" width="96" alt="">

# JFPlay

Play your PS5 or PS4 from any modern browser, with a controller, keyboard and mouse, or touch.

![JFPlay settings](docs/settings.png)

- **Direct video.** The console's own video and sound go straight to your browser. Nothing is re-encoded on the way.
- **Fast input.** Buttons are sent the moment they change.
- **Touch controls** for phones and tablets.
- **Rebindable keyboard and mouse**, with mouse aim and controller rumble.
- **Live stats** and a delay test that needs no console.

## Install on ZimaOS or CasaOS

```bash
curl -fsSL https://raw.githubusercontent.com/Farmergamer34yt/JFPlay/main/zimaos-install.sh | sudo bash
```

Then open `https://SERVER_IP:8443`. Your browser warns about the certificate the first time, because the app makes its own. Controllers and mouse aim need the `https` address.

Run it again to update. Your PSN sign-in and paired consoles are kept.

<details>
<summary>Install from the dashboard instead</summary>

Choose **+ > Install a customized app > Import**, paste [docker-compose.yml](docker-compose.yml) and install.
</details>

## Set up a console

1. **Sign in.** Choose **Sign In**, open Sony's page and sign in until you reach a blank page. Copy its whole address, paste it into JFPlay and save.
2. **Add the console.** Choose **+ Console** and enter its name and IP address.
3. **Pair it.** On the console, open **Settings > System > Remote Play > Link Device**. Choose **Pair** in JFPlay and enter the 8-digit PIN.
4. **Play.** Choose **Connect**. A console in rest mode wakes up first.

## Get the least delay

- Connect the console and the server by cable. This matters more than any setting.
- Use the **Lowest delay** preset and leave **Smoothing** off.
- Use Chrome or Edge, and a wired controller if you can.
- Away from home, use a VPN that connects directly, such as Tailscale or WireGuard.
- Open **Stats** while playing. A high network round trip is a connection problem. A high browser buffer usually means Wi-Fi interference.

## Default keys

| PlayStation | Keyboard and mouse |
| --- | --- |
| Left stick | `W` `A` `S` `D` |
| Right stick | `I` `J` `K` `L`, or mouse aim |
| Cross, Circle | `Space`, `C` |
| Square, Triangle | `R`, `F` |
| L1, R1 | `Q`, `E` |
| L2, R2 | Right click, left click |
| L3, R3 | `Left Shift`, `V` |
| D-pad | Arrow keys |
| Options, Create, Touchpad, PS | `Enter`, `Tab`, `M`, `Home` |

Change them under **Settings > Controls & Keybinds**.

## Settings

| Variable | Default | What it does |
| --- | --- | --- |
| `PORT` | `8443` | Web page port |
| `PS5_CLIENT_VERSION` | `12` | Remote Play version sent to the console |
| `HOME`, `DATA_DIR` | `/data` | Where sign-ins and consoles are saved. Leave both as they are |

## If something goes wrong

- **Black picture:** JFPlay switches to Compatibility mode by itself after 8 seconds. You can also choose it under **Settings > Stream > Video path**.
- **No sound:** click the video once. Browsers block sound until you do.
- **`Version not accepted` in the log:** Sony changed the protocol. Try `PS5_CLIENT_VERSION=13`.
- **Asked to pair again:** check that `HOME` is `/data`.

There is no password, so keep JFPlay on your home network or a VPN.
