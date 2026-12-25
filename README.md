# camera-streamer-ui

**Tap-to-focus camera control for OctoPi and the Raspberry Pi Camera Module 3, from your phone.**

Tap the print bed in the live picture and the camera focuses there and stays there. Exposure, white balance, zoom, frame rate, 4K photos and saved profiles are on the same page, and your settings survive a reboot.

It is an add-on for `camera-streamer`, the camera service in the **"new camera stack" edition of OctoPi**. The standard ("stable") OctoPi image does not contain it: see [Requirements](#requirements). The stream and snapshot addresses do not change, so whatever shows your camera today keeps using them.

![The focus, video and light pages on a phone](docs/screenshot.jpg)

## Why this exists

Using a Camera Module 3 with OctoPi has two hurdles:

1. **Getting a picture at all.** The standard OctoPi images, 32-bit and 64-bit alike, use mjpg-streamer, which does not support this camera. Only the "new camera stack" edition does, and it is [built from the 32-bit image only](https://github.com/OctoPrint/OctoPi-UpToDate/blob/camera-streamer/.github/workflows/custopize.yml). On 64-bit OctoPi you have to add camera-streamer yourself.
2. **Adjusting it.** Once there is a picture, focus, exposure and colour are set by editing a text file over SSH and restarting the camera. camera-streamer's own control page changes them live, but forgets them at the next restart.

This project solves the second one. For the first, see [Requirements](#requirements).

## Install

On the Pi, over SSH:

```bash
git clone https://github.com/D4n13l000/camera-streamer-ui.git
cd camera-streamer-ui
sudo bash install.sh
```

Then open the address it prints, normally `http://<your-pi-ip>:5001`.

To update, run `git pull` and `sudo bash install.sh` in that folder again. Profiles are kept. Coming from version 1, run `git checkout .` first, because its installer edited the program file.

To remove it: `sudo bash install.sh --uninstall`. Your camera settings stay as they are.

## What you can do

- **Focus on a point.** Pick a spot on the picture. The lens is swept through its range, the sharpness of that spot is measured, and the best position is locked and saved. It takes about 15 seconds.
- **Set the light and colour.** Automatic or manual exposure and white balance, with slider ranges limited to the part that is useful.
- **Zoom and pan** by pinching and dragging the live picture.
- **Take a 4608 × 2592 photo** with your current settings. The live picture pauses for about 20 seconds.
- **Save profiles**, for example for daylight, evening and timelapse.
- **Flip the picture**, change resolution and frame rate, restart the camera.
- English and Hungarian, chosen from your browser's language.

With Klipper and Moonraker it also warns you before doing something that would disturb a running print.

## Do you need this?

Maybe not. These exist too, and one of them may suit you better:

| | Good for | What it does not do |
|---|---|---|
| **camera-streamer's own page**, `http://<your-pi-ip>:8080/control` | Trying out any setting. It comes with camera-streamer. | Changes are lost when the camera restarts. Sliders cover the full technical range. |
| **[raspi-cam-srv](https://github.com/signag/raspi-cam-srv)** | A complete camera application: recording, two cameras at once, GPIO devices, focus areas | Runs the camera itself, in place of camera-streamer |
| **[RaspiCam](https://github.com/Lillifee/raspiCam)** | Photos, videos and timelapses from a phone | Runs the camera itself, in place of camera-streamer |
| **[Camera Settings plugin](https://plugins.octoprint.org/plugins/camerasettings/)** for OctoPrint | Cameras controlled through `v4l2-ctl`, such as USB webcams | Does not go through libcamera, which the Camera Module 3 uses |
| **Editing `libcamera.conf`** | A setup you never touch again | No preview while you adjust |

This project is for one case: you already use camera-streamer on OctoPi, want to keep it, and want to adjust a Camera Module 3 from a phone in a way that lasts.

## Requirements

- Raspberry Pi **Camera Module 3** (IMX708), standard or wide
- OctoPi with the **new camera stack**, that is, a service called `camera-streamer-libcamera`

| OctoPi edition | Camera software | Works with this project |
|---|---|---|
| OctoPi (stable), 32-bit, in Raspberry Pi Imager | mjpg-streamer, which [does not support the Camera Module 3](https://octoprint.org/blog/2025/05/06/octopi-release-1-1-0/) | No |
| OctoPi (new experimental camera stack), 32-bit, in Raspberry Pi Imager | camera-streamer | **Yes** |
| OctoPi 64-bit, [separate download](https://github.com/guysoft/OctoPi/releases) | mjpg-streamer | Not until you add camera-streamer |

To see which one you have, run this on the Pi. If it prints a service, you are ready:

```bash
systemctl cat camera-streamer-libcamera
```

If it finds nothing, the simplest way is to write the new camera stack edition to a card. To keep a 64-bit or stable system, you can add the stack by hand: OctoPrint's package server, [apt.octoprint.org](https://apt.octoprint.org), has `camera-streamer-raspi` and `camera-streamer-stack-raspi` for both 32 and 64 bit. We have not tried that route.

What we know about different setups:

| Setup | Status |
|---|---|
| Pi 3B+, OctoPi 1.1.0 new camera stack edition, **32-bit** (Bookworm), camera-streamer 0.3.0, Camera Module 3 Wide, running Klipper, Moonraker and Mainsail | Tested |
| 64-bit OctoPi with camera-streamer added | Should work, not tested |
| OctoPrint as the printer software | Should work. It cannot tell whether OctoPrint is printing, so it warns before every reboot instead. |
| Pi 4, standard (not wide) Camera Module 3 | Not tested |
| Pi 5 | Not supported. camera-streamer needs a hardware video encoder, and the Pi 5 has none ([camera-streamer issue](https://github.com/ayufan/camera-streamer/issues/149), [OctoPi issue](https://github.com/OctoPrint/OctoPi-UpToDate/issues/20)) |
| Other cameras | Not supported: zoom and focus ranges are specific to the IMX708 |
| MainsailOS or FluiddPI with Crowsnest | Not supported |

If you try one of the untested ones, please [open an issue](https://github.com/D4n13l000/camera-streamer-ui/issues) and say how it went. Success reports help as much as bug reports.

## Security

**The page has no password.** Anyone on your network can open it, see the camera, change its settings and reboot the Pi. Do not forward its port to the internet; use a VPN instead.

The page runs as your normal user. The installer lets it run exactly these commands as root, and nothing else: copy the camera config into place, start and stop the camera service, and reboot. You can read them in `/etc/sudoers.d/camera-streamer-ui`.

If your camera answers only the Pi itself, the installer opens it to your network (`--http-listen=0.0.0.0`), because the page loads the live picture straight from it. The original config is kept as `~/camera-streamer-ui/libcamera.conf.original`.

## Things we measured along the way

Useful even if you never install this. All on the tested setup above.

- **The camera's own focus areas are unreliable up close.** With `AfWindows` set to each of 12 areas in turn, it missed clearly on 5 of them. That is why this page does its own search.
- **`FRAMERATE` may do nothing.** With `FrameDurationLimits=0,999999` in the options, 10, 20 and 30 fps all gave about 21. Setting the lower limit to 1,000,000 ÷ fps works.
- **"4K" live video is still 1080p.** The Pi's JPEG encoder stops at 1920 pixels. The 4K sensor mode gives slightly less noise at 7 fps, and no more detail that we could see.
- **A request during start-up crashes camera-streamer 0.3.0.** Of 98 starts in the log, the 30 that crashed had all received an HTTP request before the camera was open; of the 65 starts without one, none crashed. systemd restarts it by itself. This page waits until it is safe.
- **`chmod` on the camera config does not work.** In this OctoPi edition the file is on the boot partition, which has no file permissions. This is why version 1 could not save.

## Troubleshooting

**The page opens, but there is no picture.** Open `http://<your-pi-ip>:8080/stream`. If that is empty too, look at the camera service: `sudo systemctl status camera-streamer-libcamera`.

**The focus search says there is not enough detail.** Pick a spot with a visible edge or texture. Things nearer than about 5 cm (wide) or 10 cm (standard) cannot be in focus.

**The picture comes in slowly.** At 1080p and 20 fps the stream needs about 50 Mbit/s for each viewer. Try 10 fps or 720p on the Video page.

**Anything else:** `sudo journalctl -u camera-streamer-ui -n 50` shows what the page itself reports. Please include it in an issue.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

MIT licence, see [LICENSE](LICENSE).

---

*Made by a human with a blurry camera and an [AI](https://claude.com/claude-code) with a lot of patience.*
