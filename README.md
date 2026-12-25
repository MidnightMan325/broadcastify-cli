# bcstream: Broadcastify streamer for Linux

Streams an audio input (scanner, USB sound card, mic) or the **monitor** of an output to a
Broadcastify feed, in Broadcastify's recommended format: MP3, mono, 16 kbps, 22050 Hz.

Project page: <https://github.com/MidnightMan325/broadcastify-cli>

---

## Install on Raspberry Pi OS Lite

Pi OS Lite has no sound server, so this installs PipeWire along with bcstream.
Run everything as your **normal user** (for example over SSH), not as root.

**1. Install the packages**

```bash
sudo apt update
sudo apt install -y git python3 ffmpeg pulseaudio-utils pipewire pipewire-pulse wireplumber pipewire-alsa
```

**2. Let audio start at boot without anyone logging in**

```bash
sudo loginctl enable-linger $USER
sudo usermod -aG audio $USER
sudo reboot
```

**3. Check that the sound server is running**

After rebooting, log back in and run:

```bash
pactl info | grep "Server Name"      # should mention PipeWire
pactl list short sources             # should list your audio devices
```

**4. Download and run bcstream**

```bash
git clone https://github.com/MidnightMan325/broadcastify-cli.git ~/bcstream
cd ~/bcstream
chmod +x bcstream.py
./bcstream.py
```

---

## Install on other Linux systems (Ubuntu, Mint, Debian-based desktops)

Desktop systems already have a sound server, so you only need:

```bash
sudo apt install -y git python3 ffmpeg pulseaudio-utils
git clone https://github.com/MidnightMan325/broadcastify-cli.git ~/bcstream
cd ~/bcstream
chmod +x bcstream.py
./bcstream.py
```

> Never run bcstream with `sudo`. Audio belongs to your user, so the program can't reach it as root.

---

## Using bcstream

### First run

The setup wizard asks for your feed's **server URL, port, mount point and password**. They're on your feed's
*Technicals* page at broadcastify.com. It then asks:

- **Feed name**: optional, sent to the server.
- **Hi-Fi stream?**: see [Hi-Fi mode](#hi-fi-mode). The default is no.
- **Audio device**: pick a number from the list.
  - **Input devices**: microphones, line-in and USB sound cards.
  - **Output monitors**: whatever is playing on that output.

  You can then run a 5-second level test to check that sound is coming through.
- **Start at boot?**: runs the stream in the background whenever the computer starts.

### Menu

Running `./bcstream.py` after setup opens this menu:

| Option | What it does |
|---|---|
| **1) Start streaming** | Streams in this terminal, showing a beating heart, uptime, data sent and an audio level meter. Ctrl+C stops it. |
| **2) Choose audio device** | Lists inputs and monitors again so you can pick a different one, with an optional level test. |
| **3) Edit server settings / audio quality** | Change the server, port, mount point, password, feed name or Hi-Fi setting. Press Enter to keep a value. |
| **4) Autostart / background stream** | Turn start-at-boot on or off, start, stop or restart the background stream, watch its live heartbeat, or view its log. |
| **5) Show recent log** | Shows the last 40 lines of `bcstream.log`. |
| **0) Exit** | Closes the menu. A background stream keeps running. |

If the connection drops, bcstream reconnects on its own. Errors such as a wrong password, a mount point already
in use or an unplugged device are explained in plain words on screen and in `bcstream.log`.

### Hi-Fi mode

Hi-Fi raises the stream to **44100 Hz and 128 kbps** (still mono).

> **Warning:** Broadcastify technically doesn't support a Hi-Fi stream. Only use it if you have a
> high quality audio feed from the source.

### Multiple feeds

Settings, logs and the start-at-boot service belong to the folder the script is in.
To run several feeds, clone one folder per feed:

```bash
git clone https://github.com/MidnightMan325/broadcastify-cli.git ~/feed-fire
git clone https://github.com/MidnightMan325/broadcastify-cli.git ~/feed-police
```

### Updating

```bash
cd ~/bcstream
git pull
```

Your settings are kept. If the stream runs in the background, restart it afterwards with menu **4 → 2**.

### Files

| File | Purpose |
|---|---|
| `bcstream.conf` | Your settings, including the stream password. Only your user can read it, and git ignores it. |
| `bcstream.log` | The program's log |
