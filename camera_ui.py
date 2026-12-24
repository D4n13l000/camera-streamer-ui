#!/usr/bin/env python3
"""
camera-streamer-ui  v2.3
Phone-friendly control panel for the Raspberry Pi Camera Module 3 (IMX708) on OctoPi and other
systems that run camera-streamer as the systemd service "camera-streamer-libcamera".

Install with install.sh, then open http://<your-pi-ip>:5001

Changelog:
  v2.3  - Runs on other people's Pi too: paths, ports, lens range and calibration are detected
          Fix: saving keeps comments, unknown settings and extra flags of the config file
          Fix: start-up protection no longer relies on a slow restart
          Warns before a reboot when it cannot tell whether a print is running
  v2.2  - Focus on a point picked on the picture; 4K photo; 4K sensor mode is selectable again
  v2.1  - Fix: never contact camera-streamer while it starts. It crashes (SIGSEGV) on any
          HTTP request that arrives before its camera is open
  v2.0  - New interface: works on phones, Hungarian + English, drag to pan when zoomed
          Slider ranges limited to the useful part (measured on an IMX708)
          Fix: frame rate really applies (FrameDurationLimits used to override it)
          Auto/manual exposure and white balance no longer mix contradicting values
          Removed: HDR (darkens the picture on a Pi 3), AE/AWB lock (unsupported),
          separate stream quality (stream and snapshot share one JPEG encoder)
  v1.05 - Fix: saving works when the config lives on the FAT boot partition (narrow sudo rule)
          Fix: restart/reboot use the sudo rights that exist; flip uses --camera-vflip/hflip
          Fix: save errors are shown, parallel saves no longer overwrite each other,
          values are validated before they are written
  v1.04 - Feature: click-to-edit slider values, manual resolution/fps, named presets
  v1.03 - Fix: ColourGains excluded from config when AWB enabled
  v1.02 - Fix: AWB toggle (off→on) after restart to reliably activate the AWB pipeline
  v1.01 - Stable release with full libcamera controls, digital zoom, resizable camera panel

GitHub: https://github.com/D4n13l000/camera-streamer-ui
License: MIT
"""

import glob
import subprocess
import re
import json
import os
import datetime
import threading
import time
import requests
from flask import Flask, Response, jsonify, request

app = Flask(__name__)

# The installer sets these in the systemd unit when they differ from the defaults
CONFIG_PATH = os.environ.get("CAMERA_UI_CONFIG", "/etc/camera-streamer.conf.d/libcamera.conf")
UI_PORT     = int(os.environ.get("CAMERA_UI_PORT", "5001"))
MOONRAKER   = os.environ.get("CAMERA_UI_MOONRAKER", "http://localhost:7125")

# On OctoPi the config lives on the FAT boot partition. FAT has no per-file owner, so
# chown/chmod cannot make it writable: the file is staged here and copied with sudo.
# These two paths must match the sudoers rule exactly.
CONFIG_DEST  = os.path.realpath(CONFIG_PATH)
CONFIG_STAGE = os.path.expanduser("~/.camera-ui.conf.new")

# Held for every read-modify-write of the config (Flask serves requests in threads)
CONFIG_LOCK = threading.RLock()

# Held while the camera service is stopped or started, so two requests cannot interleave
SERVICE_LOCK = threading.Lock()

# IMX708 (Raspberry Pi Camera Module 3) native sensor resolution
# Used for ScalerCrop (digital zoom) coordinate calculation
SENSOR_W = 4608
SENSOR_H = 2592

def find_sensor():
    """(device, model) of the image sensor, e.g. ("/dev/v4l-subdev0", "imx708_wide")."""
    for path in sorted(glob.glob("/sys/class/video4linux/v4l-subdev*/name")):
        try:
            with open(path) as f:
                name = f.read().split()[0]
        except (OSError, IndexError):
            continue
        if name.startswith("imx708"):
            return "/dev/" + path.split("/")[-2], name
    return None, "imx708"

def lens_max():
    """Nearest useful lens position in dioptres: the wide version focuses closer."""
    return 20 if "wide" in find_sensor()[1] else 15

PRESETS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets.json")

def load_presets():
    try:
        with open(PRESETS_PATH) as f:
            return json.load(f)
    except Exception:
        return {}

def save_presets_file(presets):
    with open(PRESETS_PATH, "w") as f:
        json.dump(presets, f, indent=2)

# ── Config IO ─────────────────────────────────────────────────────────────────

def read_config():
    try:
        with open(CONFIG_PATH) as f:
            return f.read()
    except Exception:
        return ""

OPTIONS_LINE = re.compile(r"""^OPTIONS=(?:'([^'\n]*)'|"((?:[^"\\\n]|\\.)*)"|([^'"\s]*))[ \t]*$""", re.MULTILINE)

def split_options(text):
    """The start-up flags in the OPTIONS line, one per item and as written."""
    m = OPTIONS_LINE.search(text)
    if not m:
        if re.search(r"^OPTIONS=", text, re.MULTILINE):
            raise ValueError("The OPTIONS line of the camera config is in a form I cannot edit safely")
        return []
    value = m.group(1) or (m.group(2) or "").replace('\\"', '"') or m.group(3) or ""
    return re.findall(r'(?:[^\s"]|"[^"]*")+', value)

# Flags this program writes itself; every other flag in the file is left alone
MANAGED_FLAGS = re.compile(r'--camera-options=|--camera-[vh]flip=|'
                           r'--camera-(snapshot|stream)\.options="?(compression_)?quality=')

def parse_config(text):
    p = {
        "PORT": 8080, "WIDTH": 2304, "HEIGHT": 1296,
        "VIDEO_HEIGHT": 1080, "SNAPSHOT_HEIGHT": 2592,
        "FRAMERATE": 15, "CAMERA_OPTIONS": {},
        "SNAPSHOT_QUALITY": 96, "STREAM_QUALITY": 75, "FLIP": False,
    }
    for k in ["PORT", "WIDTH", "HEIGHT", "VIDEO_HEIGHT", "SNAPSHOT_HEIGHT", "FRAMERATE"]:
        m = re.search(rf"^{k}=(.+)$", text, re.MULTILINE)
        if m:
            try:    p[k] = int(m.group(1).strip())
            except: p[k] = m.group(1).strip()
    text = " ".join(split_options(text))      # from here on only the flags, not the comments
    for m in re.finditer(r'--camera-options="?([^="\s]+)=([^"\s]*)"?', text):
        p["CAMERA_OPTIONS"][m.group(1)] = m.group(2)
    p["FLIP"] = "--camera-vflip=1" in text and "--camera-hflip=1" in text
    # Support both old "quality" and correct "compression_quality" key
    for snap_key in ["compression_quality", "quality"]:
        m = re.search(rf'--camera-snapshot\.options="?{snap_key}=(\d+)"?', text)
        if m:
            p["SNAPSHOT_QUALITY"] = int(m.group(1))
            break
    for stream_key in ["compression_quality", "quality"]:
        m = re.search(rf'--camera-stream\.options="?{stream_key}=(\d+)"?', text)
        if m:
            p["STREAM_QUALITY"] = int(m.group(1))
            break
    return p

# Never written: unsupported by the camera, one-shot commands, or harmful (HdrMode)
DROPPED = {"AeLock", "AwbLock", "AfTrigger", "AfMetering", "Transform", "HdrMode"}

# Controls that conflict with AWB when AWB is enabled.
# If saved to config, libcamera loads them on startup and overrides AWB
# even when AwbEnable=1. They are only written to config when AWB is disabled.
AWB_CONFLICTING = {"ColourGains", "ColourTemperature"}

def validate_config(p):
    """The config is expanded by a shell in the systemd unit: allow only plain values."""
    for k in ["PORT","WIDTH","HEIGHT","VIDEO_HEIGHT","SNAPSHOT_HEIGHT","FRAMERATE",
              "SNAPSHOT_QUALITY","STREAM_QUALITY"]:
        try:
            p[k] = int(p[k])
        except (TypeError, ValueError):
            raise ValueError(f"Invalid value for {k}")
        if p[k] < 0 or (p[k] == 0 and not k.endswith("QUALITY")):
            raise ValueError(f"Invalid value for {k}")
    for k, v in p["CAMERA_OPTIONS"].items():
        if not re.fullmatch(r"[A-Za-z]+", str(k)) or not re.fullmatch(r"[A-Za-z0-9.,+-]+", str(v)):
            raise ValueError(f"Invalid camera option: {k}")

def build_config(p, original=""):
    """The new content of the config file. Comments and settings unknown to us stay."""
    validate_config(p)
    kept  = [f for f in split_options(original) if not MANAGED_FLAGS.match(f)]
    # The browser loads the live picture straight from camera-streamer
    opts  = kept if any(f.startswith("--http-listen") for f in kept) else ["--http-listen=0.0.0.0"] + kept
    cam   = p["CAMERA_OPTIONS"]
    awb_on = str(cam.get("AwbEnable", "1")) == "1"
    if p.get("FLIP"):
        opts += ["--camera-vflip=1", "--camera-hflip=1"]
    for k, v in cam.items():
        # Skip ColourGains/ColourTemperature when AWB is enabled —
        # they would override AWB on next startup
        if k in DROPPED or (awb_on and k in AWB_CONFLICTING):
            continue
        opts.append(f'--camera-options="{k}={v}"')
    # compression_quality is the correct parameter name per camera-streamer docs
    opts.append(f'--camera-snapshot.options="compression_quality={p["SNAPSHOT_QUALITY"]}"')
    opts.append(f'--camera-stream.options="compression_quality={p["STREAM_QUALITY"]}"')
    text = original
    for k, line in [(k, f"{k}={p[k]}") for k in ("PORT", "WIDTH", "HEIGHT", "VIDEO_HEIGHT", "SNAPSHOT_HEIGHT", "FRAMERATE")] \
                 + [("OPTIONS", f"OPTIONS='{' '.join(opts)}'")]:
        text, n = re.subn(rf"^{k}=.*$", lambda m: line, text, flags=re.MULTILINE)
        if not n:
            text = text + ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    return text

def write_config(p):
    with CONFIG_LOCK:
        original = read_config()
        if not original.strip():
            raise RuntimeError(f"Camera config not readable: {CONFIG_PATH}")
        content = build_config(p, original)
        if original == content:
            return
        try:
            # Works only where the config is on a normal filesystem and writable
            with open(CONFIG_PATH, "r+") as f:
                f.write(content)
                f.truncate()
        except PermissionError:
            with open(CONFIG_STAGE, "w") as f:
                f.write(content)
            r = subprocess.run(["sudo", "-n", "cp", "-P", CONFIG_STAGE, CONFIG_DEST],
                               capture_output=True, text=True)
            os.remove(CONFIG_STAGE)
            if r.returncode != 0:
                raise RuntimeError(f"Config not saved: {r.stderr.strip()}")
        os.sync()   # FAT has no journal — flush before a possible power cut
        if read_config() != content:
            raise RuntimeError("Config not saved: file content differs after writing")

def update_config(change):
    """Read, change and write the config as one step."""
    with CONFIG_LOCK:
        c = parse_config(read_config())
        change(c)
        write_config(c)

@app.errorhandler(Exception)
def json_error(e):
    # The page expects JSON; without this a failed save was an HTML 500 page
    code = getattr(e, "code", 500)
    if not isinstance(code, int):
        code = 500
    if code >= 500:
        app.logger.error("%s: %s", type(e).__name__, e)
    return jsonify({"ok": False, "error": str(e)}), code

# ── camera-streamer HTTP API ──────────────────────────────────────────────────

START_GRACE = 6.0        # seconds from "service active" until requests are safe
_ready_pid = None        # process that is known to have finished starting

def camera_api():
    return f"http://localhost:{parse_config(read_config())['PORT']}"

def camera_ready():
    """True once camera-streamer has surely finished starting. Asks systemd, not the camera."""
    global _ready_pid
    if _ready_pid and os.path.exists(f"/proc/{_ready_pid}"):
        return True      # still the same process, so it cannot be starting
    _ready_pid = None
    try:
        out = subprocess.run(
            ["systemctl", "show", "camera-streamer-libcamera",
             "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic", "-p", "MainPID"],
            capture_output=True, text=True, timeout=5).stdout
        p = dict(line.split("=", 1) for line in out.split())
        up = time.clock_gettime(time.CLOCK_MONOTONIC) - int(p["ActiveEnterTimestampMonotonic"]) / 1e6
        if p["ActiveState"] == "active" and up >= START_GRACE and int(p["MainPID"]) > 0:
            _ready_pid = int(p["MainPID"])
    except Exception:
        pass
    return _ready_pid is not None

def api_set(device, key, value):
    if not camera_ready():
        return False
    try:
        r = requests.post(
            f"{camera_api()}/option",
            params={"device": device, "key": key, "value": value},
            timeout=3,
        )
        return r.status_code == 200
    except Exception:
        return False

# ── Flask routes ──────────────────────────────────────────────────────────────

@app.route("/api/flip", methods=["POST"])
def set_flip():
    # Start-up flags of camera-streamer, so they take effect after a restart
    enabled = bool(request.json.get("enabled", False))
    update_config(lambda c: c.update(FLIP=enabled))
    return jsonify({"ok": True, "restart": True})

@app.route("/")
def index():
    return Response(HTML, mimetype="text/html", headers={"Cache-Control": "no-cache"})

def full_config():
    c = parse_config(read_config())
    c["SENSOR_W"] = SENSOR_W
    c["SENSOR_H"] = SENSOR_H
    c["LENS_MAX"] = lens_max()
    return c

@app.route("/api/config")
def get_config():
    return jsonify(full_config())

# Parameters that cannot be set via the live API — config only, require restart
CONFIG_ONLY_PARAMS = {"FrameDurationLimits"}

def set_option(c, key, val):
    cam = c["CAMERA_OPTIONS"]
    cam[key] = str(val)
    # Two ways to say the same thing: keep only the one set last
    if key in AWB_CONFLICTING:
        for other in AWB_CONFLICTING - {key}:
            cam.pop(other, None)

@app.route("/api/camera_option", methods=["POST"])
def set_camera_option():
    d   = request.json
    key = d["key"]
    val = d["value"]
    # ISP options must be sent to the ISP device, not CAMERA
    # Only call live API for parameters that support it
    live = key not in CONFIG_ONLY_PARAMS and api_set("CAMERA", key, val)
    if d.get("save", True) and key not in DROPPED:
        update_config(lambda c: set_option(c, key, val))
        return jsonify({"ok": True, "restart": not live})
    return jsonify({"ok": live})

@app.route("/api/snapshot_quality", methods=["POST"])
def set_snapshot_quality():
    v = int(request.json["value"])
    live = api_set("SNAPSHOT", "compression_quality", v)
    update_config(lambda c: c.update(SNAPSHOT_QUALITY=v, STREAM_QUALITY=v))   # one shared encoder
    return jsonify({"ok": True, "restart": not live})

@app.route("/api/stream_config", methods=["POST"])
def set_stream_config():
    d = request.json
    def change(c):
        c.update({k: int(d[k]) for k in ["WIDTH", "HEIGHT", "FRAMERATE"] if k in d})
        if not 1 <= c["FRAMERATE"] <= 120:
            raise ValueError("Invalid value for FRAMERATE")
        # --camera-fps alone is ignored by the sensor: the shortest frame time is what limits
        # the rate. The long upper limit still lets the camera slow down in the dark.
        c["CAMERA_OPTIONS"]["FrameDurationLimits"] = f"{round(1e6 / c['FRAMERATE'])},999999"
    update_config(change)
    return jsonify({"ok": True, "restart": True, "config": full_config()})

# ── Exposure and white balance: modes that need several options together ──────

def read_exposure():
    """Exposure time (µs) and gain the sensor uses right now, or None."""
    try:
        out = subprocess.run(
            ["v4l2-ctl", "-d", find_sensor()[0], "-C",
             "exposure,analogue_gain,horizontal_blanking,pixel_rate", "--get-subdev-fmt", "0"],
            capture_output=True, text=True, timeout=3).stdout
        v = {k: int(n) for k, n in re.findall(r"(\w+): (\d+)", out)}
        width = int(re.search(r"Width/Height\s*: (\d+)/", out).group(1))
        line_us = (width + v["horizontal_blanking"]) / v["pixel_rate"] * 1e6
        return round(v["exposure"] * line_us), round(1024 / (1024 - v["analogue_gain"]), 2)
    except Exception:
        return None

def push_ae(cam):
    if str(cam.get("AeEnable", "1")) == "1":
        # AE needs an explicit off → on to start reliably
        api_set("CAMERA", "AeEnable", 0)
        time.sleep(0.3)
        api_set("CAMERA", "AeEnable", 1)
    else:
        api_set("CAMERA", "AeEnable", 0)
        for k in ("ExposureTime", "AnalogueGain"):
            if k in cam:
                api_set("CAMERA", k, cam[k])

def push_awb(cam):
    if str(cam.get("AwbEnable", "1")) == "1":
        # Clear manual gains, then off → on: AwbEnable=1 alone does not start the AWB
        api_set("CAMERA", "ColourGains", "0,0")
        time.sleep(0.3)
        api_set("CAMERA", "AwbEnable", 0)
        time.sleep(0.5)
        api_set("CAMERA", "AwbEnable", 1)
        time.sleep(0.2)
        api_set("CAMERA", "AwbMode", cam.get("AwbMode", "0"))
    else:
        api_set("CAMERA", "AwbEnable", 0)
        for k in ("ColourTemperature", "ColourGains"):
            if k in cam:
                api_set("CAMERA", k, cam[k])

@app.route("/api/exposure", methods=["POST"])
def set_exposure_mode():
    auto = bool(request.json["auto"])
    # Manual starts from what auto was using, so the picture does not jump
    now = None if auto else (read_exposure() or (33333, 2.0))
    def change(c):
        c["CAMERA_OPTIONS"]["AeEnable"] = "1" if auto else "0"
        if now:
            c["CAMERA_OPTIONS"].update(ExposureTime=str(now[0]), AnalogueGain=str(max(1.2, now[1])))
    update_config(change)
    c = full_config()
    push_ae(c["CAMERA_OPTIONS"])
    return jsonify({"ok": True, "config": c})

@app.route("/api/white_balance", methods=["POST"])
def set_white_balance():
    d = request.json
    manual = d["mode"] == "manual"
    was_auto = str(parse_config(read_config())["CAMERA_OPTIONS"].get("AwbEnable", "1")) == "1"
    def change(c):
        cam = c["CAMERA_OPTIONS"]
        cam["AwbEnable"] = "0" if manual else "1"
        if manual:
            set_option(c, "ColourTemperature", int(d.get("temperature", 2800)))
        else:
            cam["AwbMode"] = str(int(d["mode"]))
    update_config(change)
    c = full_config()
    if was_auto and not manual:
        api_set("CAMERA", "AwbMode", c["CAMERA_OPTIONS"]["AwbMode"])
    else:
        push_awb(c["CAMERA_OPTIONS"])
    return jsonify({"ok": True, "config": c})

def push_all(cam):
    """Send every saved option to the running camera, the mode groups last and in order."""
    grouped = {"AeEnable", "ExposureTime", "AnalogueGain", "AwbEnable", "AwbMode"} | AWB_CONFLICTING
    for k, v in cam.items():
        if k not in grouped | CONFIG_ONLY_PARAMS | DROPPED:
            api_set("CAMERA", k, v)
    push_ae(cam)
    push_awb(cam)

PICTURE_DEFAULTS = {
    "AeEnable": "1", "ExposureValue": "0", "AeMeteringMode": "0", "AeConstraintMode": "0",
    "AeExposureMode": "0", "AwbEnable": "1", "AwbMode": "0", "Brightness": "0", "Contrast": "1",
    "Saturation": "1", "Sharpness": "1", "NoiseReductionMode": "1",
    "ScalerCrop": f"0,0,{SENSOR_W},{SENSOR_H}",
}

@app.route("/api/defaults", methods=["POST"])
def reset_picture():
    update_config(lambda c: c["CAMERA_OPTIONS"].update(PICTURE_DEFAULTS))
    c = full_config()
    push_all(c["CAMERA_OPTIONS"])
    return jsonify({"ok": True, "config": c})

# ── Status, snapshot ──────────────────────────────────────────────────────────

def printer_busy():
    """True or False from Moonraker (Klipper); None when there is no Moonraker to ask."""
    try:
        r = requests.get(f"{MOONRAKER}/printer/objects/query?print_stats=state", timeout=1.5).json()
        return r["result"]["status"]["print_stats"]["state"] in ("printing", "paused")
    except Exception:
        return None

@app.route("/api/status")
def status():
    r = subprocess.run(["systemctl", "is-active", "camera-streamer-libcamera"],
                       capture_output=True, text=True)
    try:
        stream = camera_ready() and requests.get(f"{camera_api()}/status", timeout=1.5).status_code == 200
    except Exception:
        stream = False
    return jsonify({"camera": r.stdout.strip(), "stream": stream, "printing": printer_busy()})

def grab():
    if not camera_ready():
        raise RuntimeError("The camera is starting")
    r = requests.get(f"{camera_api()}/snapshot?max_delay=0", timeout=8)
    r.raise_for_status()
    return r.content

@app.route("/api/frame_size")
def frame_size():
    return jsonify({"kb": round(len(grab()) / 1000)})

@app.route("/api/snapshot.jpg")
def snapshot():
    name = datetime.datetime.now().strftime("camera-%Y%m%d-%H%M%S.jpg")
    return Response(grab(), mimetype="image/jpeg",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})

def sync_to_api():
    """
    Re-apply AWB and AE state after restart.
    AWB requires an explicit toggle (off then on) to fully activate —
    simply sending AwbEnable=1 is not sufficient to trigger the AWB pipeline.
    """
    # Wait until camera-streamer is actually responding, up to 60 seconds.
    # Fixed sleep is unreliable on Pi 3B+ where boot can take longer.
    for _ in range(60):
        try:
            if camera_ready() and requests.get(f"{camera_api()}/status", timeout=2).status_code == 200:
                break
        except Exception:
            pass
        time.sleep(1)
    else:
        return  # camera-streamer never came up
    time.sleep(2)  # extra settle time after first response
    cfg = parse_config(read_config())
    cam = cfg.get("CAMERA_OPTIONS", {})

    push_awb(cam)
    push_ae(cam)

def service(action):
    subprocess.run(["sudo", "-n", "systemctl", action, "camera-streamer-libcamera"], check=True)

# ── 4K photo ──────────────────────────────────────────────────────────────────
# The hardware JPEG encoder stops at 1920 px, so a full-size picture needs rpicam-still,
# and that needs the camera to itself.

PHOTO_PATH = "/dev/shm/camera-ui-photo.jpg"
AWB_NAMES = ["auto", "incandescent", "tungsten", "fluorescent", "indoor", "daylight", "cloudy"]

def kelvin_gains(kelvin):
    """Red and blue gain for a colour temperature, from the camera's own calibration curve."""
    model = find_sensor()[1]
    # vc4: Pi 0-4, pisp: Pi 5. The noir and wide versions have their own file.
    files = glob.glob(f"/usr/share/libcamera/ipa/rpi/*/{model}.json")
    here = "pisp" if os.path.exists("/dev/pisp_be") or glob.glob("/sys/bus/platform/drivers/pispbe/*.pisp_be") else "vc4"
    with open(next((f for f in files if f"/{here}/" in f), files[0])) as f:
        algos = json.load(f)["algorithms"]
    curve = next(a["rpi.awb"]["ct_curve"] for a in algos if "rpi.awb" in a)
    pts = [curve[i:i + 3] for i in range(0, len(curve), 3)]
    k = min(max(kelvin, pts[0][0]), pts[-1][0])
    for (k0, r0, b0), (k1, r1, b1) in zip(pts, pts[1:]):
        if k <= k1:
            t = (k - k0) / (k1 - k0)
            return 1 / (r0 + t * (r1 - r0)), 1 / (b0 + t * (b1 - b0))

def photo_command(c):
    cam = c["CAMERA_OPTIONS"]
    cmd = ["rpicam-still", "--nopreview", "-t", "2000", "-q", "93", "-o", PHOTO_PATH,
           "--width", str(SENSOR_W), "--height", str(SENSOR_H)]
    for key, arg in (("Brightness", "--brightness"), ("Contrast", "--contrast"),
                     ("Saturation", "--saturation"), ("Sharpness", "--sharpness")):
        if key in cam:
            cmd += [arg, cam[key]]
    if str(cam.get("AeEnable", "1")) == "1":
        cmd += ["--ev", cam.get("ExposureValue", "0"),
                "--metering", {"1": "spot", "2": "average"}.get(cam.get("AeMeteringMode"), "centre"),
                "--exposure", "sport" if cam.get("AeExposureMode") == "1" else "normal"]
    else:
        cmd += ["--shutter", cam.get("ExposureTime", "33333"), "--gain", cam.get("AnalogueGain", "2")]
    if str(cam.get("AwbEnable", "1")) == "1":
        mode = int(cam.get("AwbMode", "0"))
        cmd += ["--awb", AWB_NAMES[mode] if mode < len(AWB_NAMES) else "auto"]
    elif "ColourGains" in cam:
        cmd += ["--awbgains", cam["ColourGains"]]
    else:
        cmd += ["--awbgains", "%.3f,%.3f" % kelvin_gains(int(cam.get("ColourTemperature", 2800)))]
    if cam.get("AfMode", "2") == "0":
        cmd += ["--autofocus-mode", "manual", "--lens-position", cam.get("LensPosition", "10")]
    else:
        cmd += ["--autofocus-mode", "auto"]
    if cam.get("ScalerCrop"):
        x, y, w, h = (int(v) for v in cam["ScalerCrop"].split(","))
        if w < SENSOR_W:
            cmd += ["--roi", f"{x/SENSOR_W:.4f},{y/SENSOR_H:.4f},{w/SENSOR_W:.4f},{h/SENSOR_H:.4f}"]
    if c.get("FLIP"):
        cmd += ["--rotation", "180"]
    return cmd

def resume_camera():
    try:
        service("start")
    finally:
        SERVICE_LOCK.release()
    sync_to_api()

@app.route("/api/photo", methods=["POST"])
def take_photo():
    cmd = photo_command(full_config())
    if not SERVICE_LOCK.acquire(timeout=1):
        return jsonify({"ok": False, "error": "The camera is busy"})
    try:
        service("stop")
        if os.path.exists(PHOTO_PATH):
            os.remove(PHOTO_PATH)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
        error = None if r.returncode == 0 and os.path.exists(PHOTO_PATH) else (r.stderr.strip().splitlines() or ["No photo"])[-1]
    except FileNotFoundError as e:
        error = f"{e.filename} is not installed" if e.filename == "rpicam-still" else str(e)
    except Exception as e:
        error = str(e)
    finally:
        # Starting takes 9 s: answer now, the live picture follows
        threading.Thread(target=resume_camera, daemon=True).start()
    if error:
        app.logger.error("photo: %s", error)
        return jsonify({"ok": False, "error": error})
    return jsonify({"ok": True})

@app.route("/api/photo.jpg")
def last_photo():
    with open(PHOTO_PATH, "rb") as f:
        data = f.read()
    name = datetime.datetime.fromtimestamp(os.path.getmtime(PHOTO_PATH)).strftime("camera-4k-%Y%m%d-%H%M%S.jpg")
    how = "attachment" if request.args.get("download") else "inline"
    return Response(data, mimetype="image/jpeg", headers={"Content-Disposition": f'{how}; filename="{name}"'})

@app.route("/api/restart", methods=["POST"])
def restart_camera():
    try:
        # stop + start: these are the two commands sudo allows without a password
        with SERVICE_LOCK:
            for action in ("stop", "start"):
                service(action)
        # Re-apply all saved settings after startup — fixes AWB and other
        # controls that need an explicit live API push to fully activate
        threading.Thread(target=sync_to_api, daemon=True).start()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/sync", methods=["POST"])
def manual_sync():
    """Manually re-push all saved settings to the live API."""
    threading.Thread(target=sync_to_api, daemon=True).start()
    return jsonify({"ok": True, "note": "Sync started, takes ~5 seconds"})

@app.route("/api/stop", methods=["POST"])
def stop_camera():
    try:
        with SERVICE_LOCK:
            service("stop")
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/start", methods=["POST"])
def start_camera():
    try:
        with SERVICE_LOCK:
            service("start")
        threading.Thread(target=sync_to_api, daemon=True).start()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/restart_pi", methods=["POST"])
def restart_pi():
    if printer_busy() and not request.json.get("force"):
        return jsonify({"ok": False, "error": "A print is running"})
    subprocess.run(["sudo", "-n", "shutdown", "-r", "now"], check=True)
    return jsonify({"ok": True})

@app.route("/api/service_status")
def service_status():
    r = subprocess.run(
        ["systemctl", "is-active", "camera-streamer-libcamera"],
        capture_output=True, text=True,
    )
    return jsonify({"status": r.stdout.strip()})

@app.route("/api/presets")
def get_presets():
    return jsonify(load_presets())

@app.route("/api/presets/save", methods=["POST"])
def save_preset():
    d    = request.json
    name = (d.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "Name required"})
    cfg     = parse_config(read_config())
    presets = load_presets()
    presets[name] = {
        "name":   name,
        "saved":  datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "config": cfg,
    }
    save_presets_file(presets)
    return jsonify({"ok": True})

@app.route("/api/presets/load", methods=["POST"])
def load_preset_route():
    name    = request.json.get("name")
    presets = load_presets()
    if name not in presets:
        return jsonify({"ok": False, "error": "Not found"})
    old = parse_config(read_config())
    cfg = {**parse_config(""), **presets[name]["config"]}
    write_config(cfg)
    new = parse_config(read_config())
    push_all(new["CAMERA_OPTIONS"])
    api_set("SNAPSHOT", "compression_quality", new["SNAPSHOT_QUALITY"])
    fdl = lambda c: c["CAMERA_OPTIONS"].get("FrameDurationLimits")
    restart = fdl(old) != fdl(new) or any(old[k] != new[k] for k in ("WIDTH", "HEIGHT", "FRAMERATE", "FLIP"))
    return jsonify({"ok": True, "restart": restart, "config": full_config()})

@app.route("/api/presets/delete", methods=["POST"])
def delete_preset():
    name    = request.json.get("name")
    presets = load_presets()
    if name in presets:
        del presets[name]
        save_presets_file(presets)
    return jsonify({"ok": True})

# ── HTML ──────────────────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#151515">
<title>Camera</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%23262626'/%3E%3Ccircle cx='16' cy='16' r='8' fill='none' stroke='%23a5e3a0' stroke-width='3'/%3E%3C/svg%3E">
<style>
/* Neutral greys on purpose: a tinted interface would bias how the picture's colours are judged */
:root{
  --bg:#151515; --surface:#1e1e1e; --control:#2c2c2c; --control-hi:#3a3a3a; --line:#2e2e2e;
  --text:#f0f0f0; --muted:#a8a8a8; --accent:#a5e3a0; --on-accent:#10240e; --danger:#ff9585; --warn:#f3c56b;
  --nav:60px; color-scheme:dark;
}
*{box-sizing:border-box;margin:0}
html,body{height:100%}
body{background:var(--bg);color:var(--text);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  -webkit-tap-highlight-color:transparent;overscroll-behavior:none}
button,input,select{font:inherit;color:inherit}
button{cursor:pointer;border:0;background:none}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
[hidden]{display:none!important}

/* Layout: phone first */
.app{height:100dvh;display:grid;grid-template-rows:auto minmax(0,1fr) auto}
.stage{position:relative;background:#000;overflow:hidden;display:flex;align-items:center;justify-content:center;
  aspect-ratio:16/9;max-height:44dvh;width:100%;touch-action:none;user-select:none;-webkit-user-select:none}
.stage img{max-width:100%;max-height:100%;width:100%;height:100%;object-fit:contain;display:block;-webkit-user-drag:none}
.stage.zoomed{cursor:grab}.stage.dragging{cursor:grabbing}
.panel{overflow-y:auto;overscroll-behavior:contain;padding:20px 16px 32px}
.tabs{display:grid;grid-template-columns:repeat(5,1fr);background:var(--surface);border-top:1px solid var(--line);
  padding-bottom:env(safe-area-inset-bottom)}
.tab{height:var(--nav);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;color:var(--muted);font-size:12px}
.tab svg{width:22px;height:22px}
.tab[aria-selected=true]{color:var(--accent)}

@media (min-width:900px),(orientation:landscape) and (max-height:520px){
  .app{grid-template-columns:minmax(0,1fr) clamp(320px,34vw,420px);grid-template-rows:auto minmax(0,1fr)}
  .stage{grid-row:1/3;height:100dvh;max-height:none;aspect-ratio:auto}
  .tabs{grid-row:1;border-top:0;border-bottom:1px solid var(--line);padding:0}
  .panel{padding:24px 24px 40px}
}
@media (orientation:landscape) and (max-height:520px){.tab{height:46px}.tab svg{display:none}.panel{padding:14px 16px 24px}}

/* On the picture */
.chip{position:absolute;display:flex;align-items:center;gap:7px;background:rgba(20,20,20,.78);border-radius:8px;padding:5px 10px;font-size:13px}
.chip.live{left:10px;top:10px;pointer-events:none}
.dot{width:8px;height:8px;border-radius:50%;background:var(--muted)}
.dot.on{background:var(--accent)}.dot.off{background:var(--danger)}
.chip.zoom{left:10px;bottom:10px;min-height:36px}
.tools{position:absolute;right:10px;bottom:10px;display:flex;gap:8px}
.tool{width:44px;height:44px;border-radius:10px;background:rgba(20,20,20,.78);display:grid;place-items:center;color:var(--text)}
.tool:hover{background:rgba(60,60,60,.9)}
.tool svg{width:21px;height:21px}
.cover{position:absolute;inset:0;background:rgba(0,0,0,.72);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;text-align:center;padding:20px}
.aim{position:absolute;border:2px solid #fff;border-radius:6px;box-shadow:0 0 0 1px rgba(0,0,0,.6),inset 0 0 0 1px rgba(0,0,0,.4);transform:translate(-50%,-50%);pointer-events:none}
.aim.done{border-color:var(--accent)}
.stage.armed{cursor:crosshair}
.chip.tip{left:50%;top:10px;transform:translateX(-50%);white-space:nowrap;pointer-events:none;background:#f0f0f0;color:#151515}
.spin{width:28px;height:28px;border:3px solid #555;border-top-color:var(--accent);border-radius:50%;animation:r 1s linear infinite}
@keyframes r{to{transform:rotate(1turn)}}
@media (prefers-reduced-motion:reduce){.spin{animation-duration:4s}}

/* Controls */
h2{font-size:17px;font-weight:650;margin-bottom:12px}
section+section{margin-top:28px;padding-top:24px;border-top:1px solid var(--line)}
.ctl{margin-top:20px}
.ctl:first-of-type{margin-top:0}
.row{display:flex;align-items:center;justify-content:space-between;gap:12px;min-height:32px}
.label{font-size:15px}
.val{font-variant-numeric:tabular-nums;font-size:15px;color:var(--text);white-space:nowrap}
.hint{font-size:13px;color:var(--muted);margin-top:4px;text-wrap:pretty}
.reset{font-size:13px;color:var(--accent);padding:6px 8px;margin:-6px 0;border-radius:6px}
.slide{display:grid;grid-template-columns:44px minmax(0,1fr) 44px;align-items:center;gap:6px;margin-top:4px}
.step{height:44px;border-radius:10px;background:var(--control);font-size:20px;line-height:1}
.step:hover{background:var(--control-hi)}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:44px;background:none;touch-action:pan-y;cursor:pointer;--p:50%;--a:50%;--b:50%}
input[type=range]::-webkit-slider-runnable-track{height:6px;border-radius:3px;background:var(--track,linear-gradient(90deg,var(--control-hi) var(--a),var(--accent) var(--a),var(--accent) var(--b),var(--control-hi) var(--b)))}
input[type=range]::-moz-range-track{height:6px;border-radius:3px;background:var(--track,linear-gradient(90deg,var(--control-hi) var(--a),var(--accent) var(--a),var(--accent) var(--b),var(--control-hi) var(--b)))}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:26px;height:26px;border-radius:50%;background:#fff;margin-top:-10px;border:0;box-shadow:0 1px 4px rgba(0,0,0,.6)}
input[type=range]::-moz-range-thumb{width:26px;height:26px;border-radius:50%;background:#fff;border:0;box-shadow:0 1px 4px rgba(0,0,0,.6)}
.seg{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
.seg button{flex:1 1 auto;min-height:44px;padding:8px 14px;border-radius:10px;background:var(--control);font-size:15px}
.seg button:hover{background:var(--control-hi)}
.seg button[aria-pressed=true]{background:var(--accent);color:var(--on-accent);font-weight:600}
.seg.wide button{flex:1 1 0;min-width:0}
.seg small{display:block;font-size:12px;font-weight:400;opacity:.8}
.btn{min-height:44px;padding:10px 16px;border-radius:10px;background:var(--control);font-size:15px}
.btn:hover{background:var(--control-hi)}
.btn.primary{background:var(--accent);color:var(--on-accent);font-weight:600}
.btn.primary:hover{background:#b9edb5}
.btn.danger{color:var(--danger)}
.btn:disabled{opacity:.5;cursor:default}
.btns{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.switch{position:relative;width:52px;height:32px;flex:none;appearance:none;-webkit-appearance:none;background:var(--control-hi);border-radius:16px;cursor:pointer;transition:background .15s}
.switch::after{content:"";position:absolute;left:4px;top:4px;width:24px;height:24px;border-radius:50%;background:#fff;transition:transform .15s}
.switch:checked{background:var(--accent)}.switch:checked::after{transform:translateX(20px)}
details{margin-top:24px}
summary{cursor:pointer;color:var(--muted);font-size:15px;min-height:44px;display:flex;align-items:center;gap:8px;list-style:none}
summary::-webkit-details-marker{display:none}
summary::before{content:"";width:7px;height:7px;border:solid currentColor;border-width:0 2px 2px 0;transform:rotate(-45deg);transition:transform .15s}
details[open] summary::before{transform:rotate(45deg)}
.field{flex:1;min-width:0;height:44px;border-radius:10px;border:1px solid #4a4a4a;background:var(--bg);padding:0 12px}
.item{display:flex;align-items:center;gap:8px;padding:10px 0;border-bottom:1px solid var(--line)}
.item div{flex:1;min-width:0;overflow-wrap:anywhere}
.bar{position:sticky;bottom:-32px;margin:24px -16px -32px;padding:14px 16px;background:#3a3120;display:flex;align-items:center;gap:12px;font-size:14px}
.bar span{flex:1}
@media (min-width:900px){.bar{margin:28px -24px -40px;bottom:-40px;padding:16px 24px}}
.toast{position:fixed;left:50%;top:14px;transform:translate(-50%,-90px);max-width:min(92vw,460px);background:#f0f0f0;color:#151515;border-radius:10px;padding:10px 16px;font-size:14px;transition:transform .2s;z-index:9;visibility:hidden}
.toast.show{transform:translate(-50%,0);visibility:visible}
.toast.err{background:var(--danger)}
dialog{margin:auto;border:0;border-radius:14px;background:var(--surface);color:var(--text);padding:22px;width:min(92vw,400px)}
dialog::backdrop{background:rgba(0,0,0,.65)}
dialog p{color:var(--muted);margin:8px 0 18px;font-size:15px}
dialog .btns{justify-content:flex-end}
.stage:fullscreen{max-height:none;height:100dvh;aspect-ratio:auto}
.stage.full{position:fixed;inset:0;z-index:5;height:100dvh;max-height:none;aspect-ratio:auto}
</style>
</head>
<body>
<div class="app">
  <div class="stage" id="stage">
    <img id="feed" alt="">
    <div class="chip live"><span class="dot" id="dot"></span><span id="state" role="status"></span></div>
    <button class="chip zoom" id="zoomchip" hidden></button>
    <div class="aim" id="aim" hidden></div>
    <div class="chip tip" id="tip" role="status" hidden></div>
    <div class="tools" id="tools"></div>
    <div class="cover" id="cover" hidden></div>
  </div>
  <main class="panel" id="panel"></main>
  <nav class="tabs" id="tabs" role="tablist"></nav>
</div>
<div class="toast" id="toast" role="alert"></div>
<dialog id="dlg"></dialog>

<script>
const $ = id => document.getElementById(id);
const store = {get:k=>{try{return localStorage.getItem(k)}catch(e){return null}}, set:(k,v)=>{try{localStorage.setItem(k,v)}catch(e){}}};
let lang = store.get('lang') || ((navigator.language||'').toLowerCase().startsWith('hu') ? 'hu' : 'en');
const L = (hu,en) => lang==='hu' ? hu : en;
const num = (v,d) => { const s=(+v).toFixed(d); return lang==='hu' ? s.replace('.',',') : s; };
const clamp = (v,a,b) => Math.min(b,Math.max(a,v));

function h(tag, props, ...kids){
  const e=document.createElement(tag);
  for(const [k,v] of Object.entries(props||{})){
    if(k.startsWith('on')) e.addEventListener(k.slice(2),v);
    else if(k in e && k!=='list') e[k]=v; else e.setAttribute(k,v);
  }
  e.append(...kids.flat().filter(x=>x!=null&&x!==false));
  return e;
}
const icon = d => { const s=document.createElementNS('http://www.w3.org/2000/svg','svg');
  s.setAttribute('viewBox','0 0 24 24');s.setAttribute('fill','none');s.setAttribute('stroke','currentColor');
  s.setAttribute('stroke-width','1.8');s.setAttribute('stroke-linecap','round');s.setAttribute('stroke-linejoin','round');s.setAttribute('aria-hidden','true');
  const p=document.createElementNS('http://www.w3.org/2000/svg','path');p.setAttribute('d',d);s.append(p);return s; };

/* ── State and server ─────────────────────────────────────────────────────── */
let cfg=null, tab=store.get('tab')||'light', needRestart=false, busy=false, printing=null, frameKB=0;
const cam = () => cfg.CAMERA_OPTIONS;
const opt = (k,d) => cam()[k] ?? d;

async function api(url, body){
  try{
    const r=await fetch(url, body===undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json();
    if(j.ok===false) toast(j.error||L('Nem sikerült','That did not work'),true);
    if(j.restart) setNeedRestart(true);
    return j;
  }catch(e){ toast(L('Nem érem el a Raspberry Pi-t','Cannot reach the Raspberry Pi'),true); return {ok:false}; }
}
let tt; function toast(m,err){ const t=$('toast');t.textContent=m;t.className='toast show'+(err?' err':'');clearTimeout(tt);tt=setTimeout(()=>t.className='toast'+(err?' err':''),err?6000:2200); }

// One request at a time per option: while dragging only the newest value is sent
const queue={};
function send(key,value,save){
  if(save) cam()[key]=String(value);
  const q=queue[key]||(queue[key]={});
  q.next={value,save:save||(q.next&&q.next.save)||false};
  if(!q.run) drain(key,q);
}
async function drain(key,q){
  q.run=true;
  while(q.next){ const {value,save}=q.next; q.next=null; await api('/api/camera_option',{key,value:String(value),save}); }
  q.run=false;
}
function setNeedRestart(v){ if(needRestart!==v){ needRestart=v; const b=$('bar'); if(b) b.hidden=!v; } }

/* ── Controls. Ranges are the useful part of what the camera accepts ──────── */
const pct = v => num(v*100,0)+'%', signed=(v,d)=>(v>0?'+':v<0?'−':'')+num(Math.abs(v),d);
const SHUTTER=[250,500,1000,2000,4000,5000,8000,10000,16667,20000,25000,30000,40000,50000,66667,100000];
const shutterText=v=>'1/'+Math.round(1e6/v)+' s';
const R = {
  ExposureValue:{min:-2,max:2,step:.1,def:0,fmt:v=>signed(v,1)+' EV'},
  ExposureTime:{list:SHUTTER,fmt:shutterText},
  AnalogueGain:{min:1.2,max:16,step:.1,def:null,scale:'log',fmt:v=>num(v,1)+'×'},
  Brightness:{min:-.3,max:.3,step:.01,def:0,fmt:v=>signed(v*100,0)},
  Contrast:{min:.5,max:2,step:.05,def:1,scale:'log',fmt:pct},
  Saturation:{min:0,max:2,step:.05,def:1,fmt:pct},
  Sharpness:{min:0,max:16,step:.1,def:1,scale:'sq',fmt:v=>num(v,1)},
  ColourTemperature:{min:2000,max:8000,step:100,def:null,fmt:v=>num(v,0)+' K',track:'linear-gradient(90deg,#7fb2ff,#eee,#ffb057)'},
  LensPosition:{min:0,get max(){ return cfg&&cfg.LENS_MAX||20; },step:.05,def:null,fmt:v=>v<.1?L('végtelen','infinity'):'≈ '+num(100/v,v>5?1:0)+' cm'},
  Zoom:{min:1,max:5,step:.1,def:1,scale:'log',fmt:v=>num(v,1)+'×'},
  Quality:{min:30,max:95,step:1,def:null,fmt:v=>num(v,0)},
  Gain:{min:.5,max:4,step:.05,def:null,fmt:v=>num(v,2)},
};
function toPos(r,v){
  if(r.list){ let b=0; r.list.forEach((x,i)=>{ if(Math.abs(Math.log(x/v))<Math.abs(Math.log(r.list[b]/v))) b=i; }); return b/(r.list.length-1); }
  v=clamp(v,r.min,r.max);
  if(r.scale==='log') return Math.log(v/r.min)/Math.log(r.max/r.min);
  if(r.scale==='sq') return Math.sqrt((v-r.min)/(r.max-r.min));
  return (v-r.min)/(r.max-r.min);
}
function fromPos(r,p){
  if(r.list) return r.list[Math.round(p*(r.list.length-1))];
  let v = r.scale==='log' ? r.min*Math.pow(r.max/r.min,p) : r.scale==='sq' ? r.min+(r.max-r.min)*p*p : r.min+(r.max-r.min)*p;
  return snap(r,v);
}
const snap=(r,v)=>+clamp(Math.round(v/r.step)*r.step,r.min,r.max).toFixed(3);
function nudge(r,v,dir){
  if(!r.list) return snap(r,v+dir*r.step);
  return r.list[clamp(Math.round(toPos(r,v)*(r.list.length-1))+dir,0,r.list.length-1)];
}
// change(value, done): done=false while dragging, true when released
function slider({r,label,hint,value,change}){
  let v=+value, sent=v;
  const out=h('output',{className:'val'});
  const rst=r.def!=null && h('button',{className:'reset',onclick:()=>commit(r.def)},L('Alaphelyzet','Reset'));
  const inp=h('input',{type:'range',min:0,max:1000,step:1,'aria-label':label,
    oninput:()=>{ v=fromPos(r,inp.value/1000); paint(true); change(v,false); },
    onchange:()=>commit(v),
    onkeydown:e=>{ const d={ArrowRight:1,ArrowUp:1,ArrowLeft:-1,ArrowDown:-1}[e.key]; if(d){ e.preventDefault(); commit(nudge(r,v,d)); } }});
  function paint(drag){
    out.textContent=r.fmt(v); inp.setAttribute('aria-valuetext',r.fmt(v));
    const p=toPos(r,v), d=r.def!=null?toPos(r,r.def):null;
    if(!drag) inp.value=Math.round(p*1000);
    // The thumb's centre travels 13px inside both ends
    const at=x=>`calc(13px + (100% - 26px) * ${x})`;
    inp.style.setProperty('--a',d===null?'0%':at(Math.min(p,d))); inp.style.setProperty('--b',at(Math.max(p,d||0)));
    if(rst) rst.style.visibility=Math.abs(v-r.def)<1e-6?'hidden':'visible';
  }
  function commit(x){ v=x; paint(); if(v!==sent){ sent=v; change(v,true); } }
  if(r.track) inp.style.setProperty('--track',r.track);
  paint();
  const el=h('div',{className:'ctl'},
    h('div',{className:'row'},h('span',{className:'label'},label),h('span',{},rst,out)),
    h('div',{className:'slide'},
      h('button',{className:'step','aria-label':label+' −',onclick:()=>commit(nudge(r,v,-1))},'−'),inp,
      h('button',{className:'step','aria-label':label+' +',onclick:()=>commit(nudge(r,v,1))},'+')),
    hint&&h('div',{className:'hint'},hint));
  el.show=x=>{ v=sent=x; paint(); };
  return el;
}
const optSlider=(key,label,hint)=>slider({r:R[key],label,hint,value:opt(key,R[key].def??0),change:(v,done)=>send(key,v,done)});
function choice({label,hint,value,items,pick}){
  const seg=h('div',{className:'seg'+(items.some(x=>x[2])?' wide':''),role:'group','aria-label':label||''});
  const draw=cur=>seg.replaceChildren(...items.map(([v,t,sub])=>h('button',{'aria-pressed':String(v)===String(cur),
    onclick:()=>{ if(String(v)===String(cur)) return; draw(v); pick(v); }},t,sub&&h('small',{},sub))));
  draw(value);
  return h('div',{className:'ctl'},label&&h('div',{className:'label'},label),seg,hint&&h('div',{className:'hint'},hint));
}
const optChoice=(key,def,label,items,hint)=>choice({label,hint,items,value:opt(key,def),pick:v=>send(key,v,true)});
const more=(...k)=>h('details',{},h('summary',{},L('További beállítások','More settings')),...k);

/* ── Panels ───────────────────────────────────────────────────────────────── */
const TABS={
  light:{t:()=>L('Fény','Light'),i:'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6 19 19M5 19l1.4-1.4M17.6 6.4 19 5',f:lightPanel},
  color:{t:()=>L('Szín','Colour'),i:'M12 3s6.5 6.6 6.5 11.2A6.6 6.6 0 0 1 12 21a6.6 6.6 0 0 1-6.5-6.8C5.5 9.600 12 3 12 3',f:colorPanel},
  focus:{t:()=>L('Fókusz','Focus'),i:'M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6',f:focusPanel},
  video:{t:()=>L('Videó','Video'),i:'M4 6h10a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1M15 11l6-3.500v9L15 13',f:videoPanel},
  more:{t:()=>L('Több','More'),i:'M4 7h10M18 7h2M4 17h2M10 17h10M16 5v4M8 15v4',f:morePanel},
};

function lightPanel(){
  const auto=String(opt('AeEnable','1'))==='1';
  return [h('section',{},
    h('h2',{},L('Expozíció','Exposure')),
    choice({value:auto?1:0,items:[[1,L('Automata','Auto')],[0,L('Kézi','Manual')]],
      hint:auto?L('A kamera magától igazodik a fényhez.','The camera adapts to the light.')
               :L('Fix érték: nem villog a kép, ha változik a fény. Timelapse-hez ajánlott.','Fixed values: no flicker when the light changes. Good for timelapses.'),
      pick:async v=>{ const r=await api('/api/exposure',{auto:v==1}); if(r.ok) cfg=r.config; render(); }}),
    auto ? optSlider('ExposureValue',L('Fényerő-korrekció','Exposure compensation'),L('Ha az egész kép túl sötét vagy túl világos, ezzel kezdd.','Start here if the whole picture is too dark or too bright.'))
         : [optSlider('ExposureTime',L('Záridő','Shutter'),L('Hosszabb idő: világosabb, de elmosódik a mozgó fej.','Longer: brighter, but the moving head blurs.')),
            optSlider('AnalogueGain',L('Érzékenység','Gain'),L('Nagyobb érték: világosabb, de zajosabb kép.','Higher: brighter, but noisier.'))],
    auto && more(
      optChoice('AeMeteringMode',0,L('Mit vegyen alapul?','What to measure'),[[0,L('Kép közepe','Centre')],[1,L('Egy pont','Spot')],[2,L('Teljes kép','Whole picture')]]),
      optChoice('AeConstraintMode',0,L('Védelem','Protect'),[[0,L('Nincs','None')],[1,L('Világos részek','Highlights')],[2,L('Sötét részek','Shadows')]]),
      optChoice('AeExposureMode',0,L('Mozgás','Motion'),[[0,L('Kiegyensúlyozott','Balanced')],[1,L('Éles mozgás','Sharp motion')],[2,L('Kevés zaj','Low noise')]])))];
}

function colorPanel(){
  const awb=String(opt('AwbEnable','1'))==='1', gains=String(opt('ColourGains','')).split(',').map(Number);
  const useGains=gains.length>1;
  const setGains=(i,v,done)=>{ gains[i]=v; if(done) delete cam().ColourTemperature; send('ColourGains',gains.join(','),done); };
  if(!useGains){ gains[0]=2; gains[1]=2; }
  return [h('section',{},
    h('h2',{},L('Fehéregyensúly','White balance')),
    choice({value:awb?opt('AwbMode','0'):'manual',items:[[0,L('Automata','Auto')],[4,L('Beltér','Indoor')],[2,L('Meleg fény','Warm light')],[1,L('Izzó','Incandescent')],[3,L('Fénycső','Fluorescent')],[5,L('Napfény','Daylight')],[6,L('Felhős','Cloudy')],['manual',L('Kézi','Manual')]],
      pick:async v=>{ const r=await api('/api/white_balance',{mode:v,temperature:+(store.get('kelvin')||2800)}); if(r.ok) cfg=r.config; render(); }}),
    !awb && [slider({r:R.ColourTemperature,label:L('Színhőmérséklet','Colour temperature'),value:opt('ColourTemperature',store.get('kelvin')||2800),
        hint:L('Balra hidegebb, jobbra melegebb a kép.','Left is cooler, right is warmer.'),
        change:(v,done)=>{ if(done){ delete cam().ColourGains; store.set('kelvin',v); } send('ColourTemperature',v,done); }}),
      more(h('div',{className:'hint'},L('Ezek felülírják a színhőmérsékletet.','These override the colour temperature.')),
        slider({r:R.Gain,label:L('Vörös','Red'),value:gains[0],change:(v,d)=>setGains(0,v,d)}),
        slider({r:R.Gain,label:L('Kék','Blue'),value:gains[1],change:(v,d)=>setGains(1,v,d)}))]),
   h('section',{},
    h('h2',{},L('Kép','Picture')),
    optSlider('Contrast',L('Kontraszt','Contrast')),
    optSlider('Saturation',L('Színek ereje','Saturation'),L('0% fekete-fehér.','0% is black and white.')),
    optSlider('Sharpness',L('Élesség','Sharpness')),
    more(optSlider('Brightness',L('Utólagos világosítás','Brightness lift'),L('Csak a kész képet világosítja. Előbb a Fény lapon állíts.','Only lifts the finished picture. Try the Light tab first.')),
      optChoice('NoiseReductionMode',1,L('Zajszűrés','Noise reduction'),[[0,L('Ki','Off')],[1,L('Gyors','Fast')],[2,L('Alapos','High quality')]])))];
}

function focusPanel(){
  const mode=String(opt('AfMode','2')), c=crop();
  return [h('section',{},
    h('h2',{},L('Fókuszpont','Focus point')),
    h('div',{className:'hint'},L('Jelöld ki a képen, mi legyen éles. Kb. 15 másodpercig keres, utána a fókusz ott marad.','Pick what should be sharp. It searches for about 15 seconds, then the focus stays there.')),
    choice({label:'',value:aimSize,items:[[.08,L('Kis terület','Small area')],[.15,L('Közepes','Medium')],[.3,L('Nagy','Large')]],pick:v=>{ aimSize=v; store.set('aim',v); }}),
    h('div',{className:'btns'},h('button',{className:'btn primary',id:'aimbtn',onclick:aimButton},aimLabel()))),
   h('section',{},
    h('h2',{},L('Fókusz','Focus')),
    choice({value:mode,items:[[0,L('Kézi','Manual')],[1,L('Egyszeri','Once')],[2,L('Folyamatos','Continuous')]],
      hint:{0:L('A fókusz nem mozdul el nyomtatás közben.','Focus stays put while printing.'),
            1:L('Gombnyomásra élesít, aztán úgy marad.','Focuses when you press the button, then holds.'),
            2:L('Folyamatosan élesít. A mozgó fejre elugorhat.','Keeps refocusing. May jump to the moving head.')}[mode],
      pick:v=>{ send('AfMode',v,true); render(); if(v==0) send('LensPosition',opt('LensPosition',10),true); }}),
    mode==='0' && optSlider('LensPosition',L('Élesség távolsága','Focus distance'),L('Balra távolabb, jobbra közelebb. A +/− gombbal finomíthatsz.','Left is farther, right is closer. Use +/− to fine-tune.')),
    mode==='1' && h('div',{className:'btns'},h('button',{className:'btn primary',onclick:()=>send('AfTrigger',0,false)},L('Élesítés most','Focus now'))),
    mode!=='0' && more(
      optChoice('AfRange',0,L('Keresési távolság','Search range'),[[0,L('Normál','Normal')],[1,L('Közeli','Close')],[2,L('Teljes','Full')]]),
      optChoice('AfSpeed',0,L('Sebesség','Speed'),[[0,L('Normál','Normal')],[1,L('Gyors','Fast')]]))),
   h('section',{},
    zoomCtl=slider({r:R.Zoom,label:L('Nagyítás','Zoom'),value:c.z,change:(v,done)=>setCrop({...crop(),z:v},done)}),
    h('div',{className:'hint'},L('Nagyítva a képet húzva mozoghatsz. Telefonon két ujjal is nagyíthatsz.','When zoomed, drag the picture to move. On a phone, pinch to zoom.')))];
}

function videoPanel(){
  const res=cfg.WIDTH>2304?2160:cfg.WIDTH>1280?1080:720, max={720:30,1080:20,2160:7}[res], fps=Math.min(cfg.FRAMERATE,max);
  const stream=async o=>{ const r=await api('/api/stream_config',o); if(r.ok) cfg=r.config; render(); };
  const net=h('div',{className:'hint'});
  const showNet=()=>net.textContent=frameKB?L(`Nézőnként kb. ${num(frameKB*fps*8/1000,0)} Mbit/s hálózati forgalom.`,`About ${num(frameKB*fps*8/1000,0)} Mbit/s of network traffic per viewer.`):'';
  const measure=async()=>{ const r=await fetch('/api/frame_size').then(x=>x.json()).catch(()=>({})); if(r.kb){ frameKB=r.kb; showNet(); } };
  showNet(); setTimeout(measure,300);
  return [h('section',{},
    h('h2',{},L('Videó','Video')),
    choice({label:L('Felbontás','Resolution'),value:res,items:[[720,'720p',L('simább, max. 30 kép/mp','smoother, up to 30 fps')],[1080,'1080p',L('részletesebb, max. 20 kép/mp','more detail, up to 20 fps')],[2160,L('4K szenzor','4K sensor'),L('tisztább, max. 7 kép/mp','cleaner, up to 7 fps')]],
      hint:L('Az élő kép 4K szenzorral is 1080p-ben érkezik, ennyit tud a Pi tömörítője. Valódi 4K képhez készíts fotót.','The live picture is 1080p even with the 4K sensor mode: that is the limit of the Pi\'s encoder. For real 4K take a photo.'),
      pick:v=>{ if(res!==2160) store.set('fps',cfg.FRAMERATE); const f=res===2160?+(store.get('fps')||20):cfg.FRAMERATE;
        stream({720:{WIDTH:1280,HEIGHT:720,FRAMERATE:Math.min(f,30)},1080:{WIDTH:1920,HEIGHT:1080,FRAMERATE:Math.min(f,20)},2160:{WIDTH:4608,HEIGHT:2592,FRAMERATE:Math.min(f,7)}}[v]); }}),
    choice({label:L('Képkocka másodpercenként','Frames per second'),value:fps,items:(res===2160?[3,5,7]:[5,10,15,20,30]).filter(x=>x<=max).map(x=>[x,String(x)]),
      hint:L('Sötétben ennél kevesebb is lehet.','May be lower in the dark.'),pick:v=>stream({FRAMERATE:v})}),
    slider({r:R.Quality,label:L('Képminőség','Picture quality'),value:cfg.SNAPSHOT_QUALITY,
      change:(v,done)=>{ if(done){ cfg.SNAPSHOT_QUALITY=v; api('/api/snapshot_quality',{value:v}).then(()=>setTimeout(measure,600)); } }}),
    net),
   h('section',{},
    h('h2',{},L('4K fotó','4K photo')),
    h('div',{className:'hint'},L('4608 × 2592 képpontos kép a mostani beállításokkal. Az élő kép közben kb. 20 másodpercre megszakad.','A 4608 × 2592 picture with the current settings. The live picture pauses for about 20 seconds.')),
    h('div',{className:'btns'},h('button',{className:'btn primary',onclick:photo},L('Fotó készítése','Take photo')),
      lastPhoto&&h('a',{className:'btn',href:lastPhoto,target:'_blank',style:'text-decoration:none;color:inherit'},L('Utolsó fotó megnyitása','Open last photo')))),
   h('section',{},
    h('label',{className:'row'},h('span',{},h('span',{className:'label'},L('Kép elforgatása 180°-kal','Rotate picture 180°')),h('div',{className:'hint'},L('Ha a kamera fejjel lefelé van felszerelve.','If the camera is mounted upside down.'))),
      h('input',{type:'checkbox',className:'switch',checked:cfg.FLIP,onchange:async e=>{ const v=e.target.checked, r=await api('/api/flip',{enabled:v}); if(r.ok) cfg.FLIP=v; else e.target.checked=!v; }})))];
}

function morePanel(){
  const list=h('div',{}), name=h('input',{className:'field',maxLength:40,placeholder:L('Pl. Nappal, Este, Timelapse','E.g. Day, Evening, Timelapse'),'aria-label':L('Profil neve','Profile name'),onkeydown:e=>{ if(e.key==='Enter') save(); }});
  const save=async()=>{ const n=name.value.trim(); if(!n){ name.focus(); return; }
    const r=await api('/api/presets/save',{name:n}); if(r.ok){ name.value=''; toast(L('Profil elmentve','Profile saved')); fill(); } };
  const load=async n=>{ const r=await api('/api/presets/load',{name:n}); if(r.ok){ cfg=r.config; toast(L('Profil betöltve','Profile loaded')); render(); } };
  async function fill(){
    const p=await api('/api/presets'), names=Object.keys(p).filter(k=>p[k]&&p[k].config);
    list.replaceChildren(...(names.length?names.map(n=>h('div',{className:'item'},
      h('div',{},n,h('div',{className:'hint'},p[n].saved||'')),
      h('button',{className:'btn',onclick:()=>load(n)},L('Betöltés','Load')),
      h('button',{className:'btn danger','aria-label':L('Törlés: ','Delete: ')+n,onclick:async()=>{ if(await ask(L('Törlöd ezt a profilt?','Delete this profile?'),n,L('Törlés','Delete'))){ await api('/api/presets/delete',{name:n}); fill(); } }},L('Törlés','Delete'))))
      :[h('div',{className:'hint'},L('Még nincs mentett profil. Mentsd el a mostani beállításokat, hogy bármikor visszatérhess hozzájuk.','No saved profiles yet. Save the current settings so you can always come back to them.'))]));
  }
  fill();
  return [h('section',{},
    h('h2',{},L('Profilok','Profiles')),
    h('div',{className:'row',style:'margin-bottom:12px'},name,h('button',{className:'btn primary',onclick:save},L('Mentés','Save'))),
    list,
    h('div',{className:'btns'},h('button',{className:'btn',onclick:async()=>{
      if(!await ask(L('Visszaállítod a kép alapértékeit?','Reset the picture settings?'),L('A fény, a szín és a nagyítás visszaáll. A fókusz, a videó és a profilok maradnak.','Light, colour and zoom are reset. Focus, video and profiles stay.'),L('Visszaállítás','Reset'))) return;
      const r=await api('/api/defaults',{}); if(r.ok){ cfg=r.config; toast(L('Alapértékek visszaállítva','Defaults restored')); render(); } }},L('Kép alapértékei','Reset picture')))),
   h('section',{},
    h('h2',{},L('Kamera','Camera')),
    h('div',{className:'btns'},
      h('button',{className:'btn',onclick:restart},L('Újraindítás','Restart')),
      h('button',{className:'btn',onclick:stop},L('Leállítás','Stop')),
      h('button',{className:'btn',onclick:start},L('Indítás','Start')))),
   h('section',{},
    h('h2',{},'Raspberry Pi'),
    h('div',{className:'btns'},h('button',{className:'btn danger',onclick:reboot},L('Pi újraindítása','Reboot the Pi')))),
   h('section',{},choice({label:L('Nyelv','Language'),value:lang,items:[['hu','Magyar'],['en','English']],pick:v=>{ lang=v; store.set('lang',v); chrome(); render(); }}))];
}

function render(){
  if(!cfg) return;
  zoomCtl=null;
  const p=$('panel'), open=[...p.querySelectorAll('details')].map(d=>d.open), same=p.dataset.tab===tab, y=same?p.scrollTop:0;
  p.replaceChildren(...TABS[tab].f().flat(3).filter(Boolean),
    h('div',{className:'bar',id:'bar',hidden:!needRestart},h('span',{},L('Elmentve. A változáshoz újra kell indítani a kamerát.','Saved. Restart the camera to apply it.')),h('button',{className:'btn primary',onclick:restart},L('Újraindítás','Restart'))));
  if(same) [...p.querySelectorAll('details')].forEach((d,i)=>d.open=!!open[i]);
  p.dataset.tab=tab; p.scrollTop=y;
  zoomChip();
}
function chrome(){
  document.documentElement.lang=lang; document.title=L('Kamera','Camera');
  $('feed').alt=L('Élő kamerakép','Live camera picture');
  $('tabs').replaceChildren(...Object.entries(TABS).map(([k,t])=>h('button',{className:'tab',role:'tab','aria-selected':k===tab,onclick:()=>{ if(armed){ armed=false; $('aim').hidden=true; aimState(''); } tab=k; store.set('tab',k); chrome(); render(); }},icon(t.i),t.t())));
  $('tools').replaceChildren(
    h('button',{className:'tool','aria-label':L('Kép letöltése','Download picture'),title:L('Kép letöltése','Download picture'),onclick:()=>{ h('a',{href:'/api/snapshot.jpg',download:''}).click(); }},icon('M12 4v11M7 11l5 5 5-5M5 20h14')),
    h('button',{className:'tool','aria-label':L('Teljes képernyő','Full screen'),title:L('Teljes képernyő','Full screen'),onclick:full},icon('M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5')));
}
function ask(title,text,yes){
  return new Promise(res=>{ const d=$('dlg'); let ok=false;
    d.replaceChildren(h('h2',{},title),h('p',{},text),h('div',{className:'btns'},h('button',{className:'btn',onclick:()=>d.close()},L('Mégse','Cancel')),h('button',{className:'btn danger',onclick:()=>{ ok=true; d.close(); }},yes)));
    d.onclose=()=>res(ok); d.showModal(); });
}

/* ── Focus on a chosen point ──────────────────────────────────────────────────
   The camera's own autofocus misses badly on small areas (measured: 5 of 12), so the lens is
   swept in manual mode and the sharpness of the chosen area is compared in the browser. */
let aimSize=+(store.get('aim')||.15), armed=false, focusing=false, aimTimer;
const wait=ms=>new Promise(r=>setTimeout(r,ms));
const aimLabel=()=>focusing||armed?L('Mégse','Cancel'):L('Pont kijelölése a képen','Pick a point on the picture');
function aimState(tip){ const b=$('aimbtn'); if(b) b.textContent=aimLabel(); $('stage').classList.toggle('armed',armed); $('tip').hidden=!tip; $('tip').textContent=tip||''; }
async function aimButton(){
  if(focusing){ focusing=false; return; }
  if(!armed&&(!live||busy)) return toast(L('Ehhez élő kép kell.','This needs the live picture.'),true);
  if(!armed&&printing&&!await ask(L('Nyomtatás közben élesítesz?','Focus while printing?'),L('A kép kb. 15 másodpercig életlen lesz, ez a timelapse-ben is látszhat.','The picture will be blurry for about 15 seconds, also in a timelapse.'),L('Folytatás','Continue'))) return;
  armed=!armed; clearTimeout(aimTimer); $('aim').hidden=true; aimState(armed?L('Koppints arra, ami legyen éles','Tap what should be sharp'):'');
}
function shown(){ // the picture's rectangle inside the stage
  const f=$('feed'), r=f.getBoundingClientRect(), s=$('stage').getBoundingClientRect(), a=(f.naturalWidth/f.naturalHeight)||16/9, w=Math.min(r.width,r.height*a);
  return {x:r.x-s.x+(r.width-w)/2,y:r.y-s.y+(r.height-w/a)/2,w,h:w/a,sx:s.x,sy:s.y};
}
function drawAim(fx,fy,done){ const p=shown(), a=$('aim'); a.hidden=false; a.className='aim'+(done?' done':''); a.style.left=p.x+fx*p.w+'px'; a.style.top=p.y+fy*p.h+'px'; a.style.width=aimSize*p.w+'px'; a.style.height=aimSize*p.w*.75+'px'; }
function fraction(e){ const p=shown(), m=aimSize/2, n=aimSize*.75/2*p.w/p.h, x=(e.clientX-p.sx-p.x)/p.w, y=(e.clientY-p.sy-p.y)/p.h; return x<0||y<0||x>1||y>1?null:[clamp(x,m,1-m),clamp(y,n,1-n)]; }
async function sharpness(fx,fy,size){
  const r=await fetch('/api/snapshot.jpg',{cache:'no-store'}); if(!r.ok) throw Error('snapshot');
  const b=await createImageBitmap(await r.blob()), sw=size*b.width, sh=sw*.75, w=Math.max(24,Math.round(sw/2)), k=Math.round(w*.75);
  const luma=(sx,sy,sw,sh,w,k)=>{ const c=document.createElement('canvas'); c.width=w; c.height=k;
    const g=c.getContext('2d',{willReadFrequently:true}); g.drawImage(b,sx,sy,sw,sh,0,0,w,k);
    const d=g.getImageData(0,0,w,k).data; return Float32Array.from({length:w*k},(_,i)=>d[i*4]*.3+d[i*4+1]*.59+d[i*4+2]*.11); };
  const y=luma(fx*b.width-sw/2,fy*b.height-sh/2,sw,sh,w,k), all=luma(0,0,b.width,b.height,96,54); b.close();
  let e=0; for(let j=1;j<k-1;j++) for(let i=1;i<w-1;i++){ const o=j*w+i, dx=y[o+1]-y[o-1], dy=y[o+w]-y[o-w]; e+=dx*dx+dy*dy; }
  // Relative to the whole picture: the area's own brightness changes with focus and misleads in the dark
  return e/((w-2)*(k-2))/Math.pow(all.reduce((a,v)=>a+v,0)/all.length+4,2)*1e4;
}
async function focusAt(fx,fy){
  const size=aimSize, before=+opt('LensPosition',10), mode=String(opt('AfMode','2')), pts=[];
  let at=before; const lens=async v=>{ const r=await api('/api/camera_option',{key:'LensPosition',value:String(v),save:false}); if(!r.ok) throw Error('lens');
    await wait(Math.max(600,7000/cfg.FRAMERATE)+Math.max(0,Math.abs(v-at)-1.5)*40); at=v; };   // too short a wait measures the previous position
  const step=(R.LensPosition.max-.5)/13, coarse=Array.from({length:14},(_,i)=>+(i*step).toFixed(2)); let n=0;
  armed=false; focusing=true; drawAim(fx,fy); aimState(L('Élesítés…','Focusing…'));
  const probe=async v=>{ if(!focusing) return; await lens(v); pts.push([v,await sharpness(fx,fy,size)]); if(focusing) aimState(L('Élesítés… ','Focusing… ')+Math.round(++n/14*100)+'%'); };
  const top=()=>pts.reduce((a,b)=>b[1]>a[1]?b:a);
  let good=null;
  try{
    if(mode!=='0'){ const r=await api('/api/camera_option',{key:'AfMode',value:'0',save:false}); if(!r.ok) throw Error('mode'); }
    await lens(0);
    for(const v of coarse) await probe(v);
    const near=top()===pts[13];   // still getting sharper at the end of the lens travel: too close, or no real detail
    if(focusing){ const t=top(), low=Math.min(...pts.map(p=>p[1]));
      if(near||t[1]<50||t[1]/low<1.4) toast(L('Ide nem tudok élesíteni: nincs elég részlet, vagy túl közel van. Válassz egy pontot, ahol látható él vagy minta van.','Cannot focus here: not enough detail, or too close. Pick a point with a visible edge or pattern.'),true); else {
        // The true peak lies between the measured steps: fit a parabola through the best three
        const i=pts.indexOf(t), a=pts[i-1], b=pts[i+1], bend=a&&b?2*t[1]-a[1]-b[1]:0;
        good=+(t[0]+(bend>0?step/2*(b[1]-a[1])/bend:0)).toFixed(2);
      } }
  }catch(e){ toast(L('Az élesítés megszakadt.','Focusing was interrupted.'),true); }
  const cancelled=!focusing; focusing=false;
  if(good!=null){ await api('/api/camera_option',{key:'LensPosition',value:String(good),save:true}); await api('/api/camera_option',{key:'AfMode',value:'0',save:true}); cam().LensPosition=String(good); cam().AfMode='0'; toast(L('Éles: ','In focus: ')+R.LensPosition.fmt(good)); }
  else { await api('/api/camera_option',{key:'LensPosition',value:String(before),save:false}); if(mode!=='0') await api('/api/camera_option',{key:'AfMode',value:mode,save:false}); }
  if(good!=null) drawAim(fx,fy,true); aimState(''); clearTimeout(aimTimer); aimTimer=setTimeout(()=>{ if(!armed&&!focusing) $('aim').hidden=true; },good!=null?4000:0);
  if(tab==='focus') render();
}

/* ── Zoom and pan on the picture ──────────────────────────────────────────── */
let zoomCtl=null;
function crop(){
  const p=String(opt('ScalerCrop','')).split(',').map(Number), W=cfg.SENSOR_W, H=cfg.SENSOR_H;
  return p.length===4&&p[2]>0 ? {z:clamp(W/p[2],1,5),x:p[0]+p[2]/2,y:p[1]+p[3]/2} : {z:1,x:W/2,y:H/2};
}
function setCrop(c,done){
  const W=cfg.SENSOR_W,H=cfg.SENSOR_H, z=clamp(c.z,1,5), w=2*Math.round(W/z/2), k=2*Math.round(H/z/2);
  const x=2*Math.round(clamp(c.x-w/2,0,W-w)/2), y=2*Math.round(clamp(c.y-k/2,0,H-k)/2), s=[x,y,w,k].join(',');
  cam().ScalerCrop=s; send('ScalerCrop',s,done); zoomChip();
}
function zoomChip(){
  const z=crop().z, on=z>1.04, b=$('zoomchip');
  b.hidden=!on; $('stage').classList.toggle('zoomed',on);
  b.textContent=num(z,1)+'×  ✕'; b.setAttribute('aria-label',L('Nagyítás kikapcsolása','Turn zoom off'));
}
$('stage').addEventListener('click',e=>{ if(!armed||e.target.closest('button,.cover')) return; const p=fraction(e); if(p) focusAt(...p); });
$('stage').addEventListener('pointermove',e=>{ if(armed&&e.pointerType==='mouse'){ const p=fraction(e); if(p) drawAim(...p); } });
$('zoomchip').onclick=()=>{ if(focusing) return; setCrop({z:1,x:cfg.SENSOR_W/2,y:cfg.SENSOR_H/2},true); if(zoomCtl) zoomCtl.show(1); };
(function(){
  const s=$('stage'), pts=new Map(); let base=null, moved=false;
  const begin=()=>{ const a=[...pts.values()]; base={c:crop(),x:a.reduce((t,p)=>t+p.x,0)/a.length,y:a.reduce((t,p)=>t+p.y,0)/a.length,d:a.length>1?Math.hypot(a[0].x-a[1].x,a[0].y-a[1].y):0}; };
  s.addEventListener('pointerdown',e=>{ if(!cfg||busy||armed||focusing||e.target.closest('button,.cover')) return; pts.set(e.pointerId,{x:e.clientX,y:e.clientY}); s.setPointerCapture(e.pointerId); moved=moved&&pts.size>1; begin(); s.classList.add('dragging'); });
  s.addEventListener('pointermove',e=>{ if(!pts.has(e.pointerId)) return; pts.set(e.pointerId,{x:e.clientX,y:e.clientY});
    const a=[...pts.values()], mx=a.reduce((t,p)=>t+p.x,0)/a.length, my=a.reduce((t,p)=>t+p.y,0)/a.length;
    const z=a.length>1&&base.d ? clamp(base.c.z*Math.hypot(a[0].x-a[1].x,a[0].y-a[1].y)/base.d,1,5) : base.c.z;
    if(z<=1.001&&base.c.z<=1.04) return;
    if(Math.hypot(mx-base.x,my-base.y)<4&&z===base.c.z) return;
    const f=$('feed'), shown=Math.min(f.clientWidth,f.clientHeight*16/9), k=cfg.SENSOR_W/z/shown; moved=true;
    setCrop({z,x:base.c.x-(mx-base.x)*k,y:base.c.y-(my-base.y)*k},false); if(zoomCtl) zoomCtl.show(+z.toFixed(1)); });
  const end=e=>{ if(!pts.delete(e.pointerId)) return; if(pts.size) return begin(); s.classList.remove('dragging'); if(moved){ moved=false; setCrop(crop(),true); } };
  s.addEventListener('pointerup',end); s.addEventListener('pointercancel',end);
  let wt; s.addEventListener('wheel',e=>{ if(!cfg||busy||armed||focusing) return; e.preventDefault(); const c=crop(), z=clamp(c.z*Math.exp(-e.deltaY*.0012),1,5); setCrop({...c,z},false); if(zoomCtl) zoomCtl.show(+z.toFixed(1)); clearTimeout(wt); wt=setTimeout(()=>setCrop(crop(),true),500); },{passive:false});
})();
function full(){
  const s=$('stage');
  if(document.fullscreenElement) return document.exitFullscreen();
  if(s.requestFullscreen) s.requestFullscreen().catch(()=>s.classList.toggle('full')); else s.classList.toggle('full');   // iPhone has no element fullscreen
}
document.addEventListener('keydown',e=>{ if(e.key==='Escape') $('stage').classList.remove('full'); });

/* ── Stream and service ───────────────────────────────────────────────────── */
let live=null;
const feedUrl=()=>`http://${location.hostname}:${cfg?cfg.PORT:8080}/stream?t=${Date.now()}`;
function play(){ $('feed').src=feedUrl(); }
// Always ask the server first: opening the stream while the camera starts would crash it
function retry(){ if(!busy){ live=null; status(); } }
$('feed').onload=()=>{ $('feed').style.visibility='visible'; if(live) cover(null); };
$('feed').onerror=()=>{ $('feed').style.visibility='hidden'; if(!live||busy) return;
  cover(L('A kép nem töltődik be.','The picture does not load.'),h('button',{className:'btn primary',onclick:retry},L('Újra','Try again')));
  setTimeout(()=>{ if(live) retry(); },5000); };
function cover(text,action){ const c=$('cover'); c.hidden=!text; if(text) c.replaceChildren(action||h('div',{className:'spin'}),h('div',{},text)); }
async function status(){
  if(document.hidden||busy) return;
  let s; try{ s=await (await fetch('/api/status')).json(); }catch(e){ s={}; }
  if(busy) return;
  printing=s.printing;
  const on=!!s.stream;
  $('dot').className='dot '+(on?'on':'off');
  $('state').textContent=on?L('Élő','Live'):s.camera==='inactive'?L('Leállítva','Stopped'):s.camera?L('Nincs kép','No picture'):L('Nincs kapcsolat','No connection');
  if(on!==live){ live=on; if(on){ cover(null); play(); } else { $('feed').removeAttribute('src');
    s.camera==='inactive' ? cover(L('A kamera le van állítva.','The camera is stopped.'),h('button',{className:'btn primary',onclick:start},L('Kamera indítása','Start camera')))
                          : cover(s.camera?L('Várakozás a kameraképre…','Waiting for the camera…'):L('Várakozás a Raspberry Pi-re…','Waiting for the Raspberry Pi…')); } }
}
async function service(url,text,done){
  if(busy||focusing) return false;
  busy=true; $('feed').removeAttribute('src'); cover(text); $('dot').className='dot'; $('state').textContent=L('Folyamatban','Working');
  const r=await api(url,{}); if(r.ok&&done) done();
  for(let i=0;r.ok&&url!=='/api/stop'&&i<35;i++){ const s=await fetch('/api/status').then(x=>x.json()).catch(()=>({})); if(s.stream) break; await new Promise(z=>setTimeout(z,1000)); }
  busy=false; live=null; await status(); return r.ok;
}
let lastPhoto='';
async function photo(){
  if(busy||focusing) return;
  if(printing&&!await ask(L('Nyomtatás közben fotózol?','Take a photo while printing?'),L('Az élő kép és a timelapse kb. 20 másodpercre megszakad. A nyomtatást nem érinti.','The live picture and any timelapse pause for about 20 seconds. The print itself is not affected.'),L('Folytatás','Continue'))) return;
  const ok=await service('/api/photo',L('4K fotó készül…','Taking a 4K photo…'),()=>{ lastPhoto='/api/photo.jpg?t='+Date.now(); h('a',{href:lastPhoto+'&download=1',download:''}).click(); cover(L('Kész a fotó. Az élő kép visszatér…','Photo saved. The live picture is coming back…')); });
  if(ok&&tab==='video') render();
}
async function restart(){ if(await service('/api/restart',L('A kamera újraindul. Kb. 20 másodperc.','Restarting the camera. About 20 seconds.'))) setNeedRestart(false); }
async function start(){ if(await service('/api/start',L('A kamera indul…','Starting the camera…'))) setNeedRestart(false); }
const stop=()=>service('/api/stop',L('Leállítás…','Stopping…'));
async function reboot(){
  const warn=printing?L('NYOMTATÁS FOLYIK. Az újraindítás megszakítja, és a tárgy elveszik.','A PRINT IS RUNNING. Rebooting will abort it and ruin the part.')
                     :(printing===false?'':L('Nem tudom megállapítani, hogy folyik-e nyomtatás. Előbb nézd meg: az újraindítás megszakítaná. ','I cannot tell whether a print is running. Check first: a reboot would abort it. '))+L('A kamera és a nyomtató kb. egy percig nem lesz elérhető.','The camera and the printer will be unreachable for about a minute.');
  if(!await ask(L('Újraindítod a Raspberry Pi-t?','Reboot the Raspberry Pi?'),warn,printing?L('Nyomtatás megszakítása','Abort the print'):L('Újraindítás','Reboot'))) return;
  const r=await api('/api/restart_pi',{force:printing}); if(r.ok) toast(L('A Pi újraindul…','The Pi is rebooting…'));
}
// A hidden page must not keep pulling tens of Mbit/s
document.addEventListener('visibilitychange',()=>{ if(document.hidden) $('feed').removeAttribute('src'); else { live=null; status(); } });

(async function(){
  chrome(); if(!TABS[tab]) tab='light';
  const c=await api('/api/config'); if(!c.CAMERA_OPTIONS){ cover(L('Nem sikerült betölteni a beállításokat.','Could not load the settings.'),h('button',{className:'btn primary',onclick:()=>location.reload()},L('Újra','Try again'))); return; }
  cfg=c; chrome(); render(); status(); setInterval(status,5000);
})();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    print(f"camera-streamer-ui v2.3 on port {UI_PORT}")
    # AWB and AE need a nudge after a boot, even when nobody opens the page
    threading.Thread(target=sync_to_api, daemon=True).start()
    app.run(host="0.0.0.0", port=UI_PORT, debug=False)
