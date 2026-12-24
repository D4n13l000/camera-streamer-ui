#!/bin/bash
# camera-streamer-ui installer.  Run on the Pi:  sudo bash install.sh
# Remove everything again with:                  sudo bash install.sh --uninstall
set -euo pipefail
export PATH=$PATH:/usr/sbin:/sbin

SERVICE=camera-streamer-ui
CAMERA=camera-streamer-libcamera
UNIT=/etc/systemd/system/$SERVICE.service
RULE=/etc/sudoers.d/$SERVICE

ok()   { echo "  [ok] $1"; }
warn() { echo "  [!]  $1"; }
die()  { echo; echo "ERROR: $1" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Please run as root:  sudo bash install.sh"
SRC=$(cd "$(dirname "$0")" && pwd)
OWNER=${SUDO_USER:-pi}; [ "$OWNER" = root ] && OWNER=pi
HOME_DIR=$(getent passwd "$OWNER" | cut -d: -f6) || true
[ -n "$HOME_DIR" ] || die "User '$OWNER' does not exist. Run this with sudo from your normal user."
DIR=$HOME_DIR/camera-streamer-ui

if [ "${1:-}" = "--uninstall" ]; then
    systemctl disable --now $SERVICE 2>/dev/null || true
    rm -f "$UNIT" "$RULE"
    systemctl daemon-reload
    echo "Removed the service and its sudo rule. The camera itself and its settings are untouched."
    echo "Your profiles are still in $DIR/presets.json - delete that folder yourself if you want."
    exit 0
fi

echo "Checking this system"
systemctl cat $CAMERA >/dev/null 2>&1 || die "The service '$CAMERA' was not found.
This tool is an add-on for camera-streamer. The standard 'OctoPi (stable)' image does
not contain it; the edition called 'OctoPi (new experimental camera stack)' in
Raspberry Pi Imager does. Crowsnest is not supported."

CONF=$(systemctl show $CAMERA -p EnvironmentFiles --value | head -n1 | sed 's/ (ignore_errors=.*//')
[ -f "$CONF" ] || CONF=/etc/camera-streamer.conf.d/libcamera.conf
[ -f "$CONF" ] || die "Camera config not found: $CONF"
DEST=$(realpath "$CONF")
[[ $DEST =~ ^[A-Za-z0-9_./-]+$ ]] || die "Unexpected characters in the config path: $DEST"
ok "camera config: $DEST"

if grep -qs '^imx708' /sys/class/video4linux/v4l-subdev*/name; then
    ok "camera: $(grep -hs '^imx708' /sys/class/video4linux/v4l-subdev*/name | head -n1)"
else
    warn "No Camera Module 3 (IMX708) found. Zoom and focus ranges will be wrong for other cameras."
fi
command -v rpicam-still >/dev/null || warn "rpicam-still is missing: 4K photos will not work (sudo apt install rpicam-apps-lite)"
command -v v4l2-ctl     >/dev/null || warn "v4l2-ctl is missing: manual exposure cannot start from the current values (sudo apt install v4l-utils)"

# An earlier copy that was set up by hand under another name would fight over the port
OLD_PORT=
for f in $(grep -ls 'ExecStart=.*camera_ui\.py' /etc/systemd/system/*.service || true); do
    old=$(basename "$f" .service)
    [ "$old" = $SERVICE ] && continue
    old_dir=$(dirname "$(sed -n 's/^ExecStart=.* \(\/.*camera_ui\.py\).*/\1/p' "$f")")
    if [ -f "$old_dir/presets.json" ] && [ ! -f "$DIR/presets.json" ]; then
        install -d -o "$OWNER" -g "$(id -gn "$OWNER")" "$DIR"
        install -o "$OWNER" -g "$(id -gn "$OWNER")" -m 644 "$old_dir/presets.json" "$DIR/presets.json"
        ok "profiles copied from $old_dir"
    fi
    for s in $(grep -ls "restart $old" /etc/systemd/system/*.service || true); do
        systemctl disable --now "$(basename "$s" .service).timer" 2>/dev/null || true
    done
    systemctl disable --now "$old"
    ok "switched off the earlier copy '$old' (its files are kept)"
done

# Keep the port of an earlier installation, otherwise take the first free one
systemctl stop $SERVICE 2>/dev/null || true
PORT=$(sed -n 's/^Environment=CAMERA_UI_PORT=//p' "$UNIT" 2>/dev/null || true)
if [ -z "$PORT" ]; then
    for PORT in $(seq 5001 5010); do
        ss -Hltn "sport = :$PORT" | grep -q . || break
    done
fi
ok "web page on port $PORT"

echo "Installing to $DIR"
GROUP=$(id -gn "$OWNER")
install -d -o "$OWNER" -g "$GROUP" "$DIR"
[ "$SRC/camera_ui.py" -ef "$DIR/camera_ui.py" ] || install -o "$OWNER" -g "$GROUP" -m 644 "$SRC/camera_ui.py" "$DIR/camera_ui.py"
[ -f "$DIR/libcamera.conf.original" ] || install -o "$OWNER" -g "$GROUP" -m 644 "$DEST" "$DIR/libcamera.conf.original"
ok "backup of your camera config: $DIR/libcamera.conf.original"
[ -x "$DIR/venv/bin/python" ] || sudo -u "$OWNER" python3 -m venv "$DIR/venv" \
    || die "Could not create a Python environment. Try: sudo apt install python3-venv"
sudo -u "$OWNER" "$DIR/venv/bin/pip" install --quiet --disable-pip-version-check 'flask>=3,<4' 'requests>=2.31,<3'
ok "Python packages"

# The web page runs as a normal user. These exact commands are all it may do as root.
TMP=$(mktemp)
cat > "$TMP" <<RULES
$OWNER ALL=(root) NOPASSWD: /usr/bin/cp -P $HOME_DIR/.camera-ui.conf.new $DEST
$OWNER ALL=(root) NOPASSWD: /usr/bin/systemctl start $CAMERA, /usr/bin/systemctl stop $CAMERA
$OWNER ALL=(root) NOPASSWD: /usr/sbin/shutdown -r now
RULES
visudo -cqf "$TMP" || die "The generated sudo rule is not valid"
install -o root -g root -m 440 "$TMP" "$RULE"
rm -f "$TMP"
ok "sudo rule: $RULE"

cat > "$UNIT" <<SERVICE_FILE
[Unit]
Description=camera-streamer-ui, web control panel for the camera
After=network.target $CAMERA.service

[Service]
User=$OWNER
WorkingDirectory=$DIR
Environment=CAMERA_UI_CONFIG=$CONF
Environment=CAMERA_UI_PORT=$PORT
ExecStart=$DIR/venv/bin/python $DIR/camera_ui.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
SERVICE_FILE

# camera-streamer answers only the Pi itself unless told otherwise, and the page
# loads the live picture straight from it
if ! grep -q -- '--http-listen' "$DEST"; then
    (cd "$DIR" && CAMERA_UI_CONFIG=$CONF venv/bin/python -c 'import camera_ui; camera_ui.update_config(lambda c: None)')
    systemctl restart $CAMERA
    ok "live picture made available on your network (camera restarted)"
fi

systemctl daemon-reload
systemctl enable --quiet $SERVICE
systemctl restart $SERVICE
for i in $(seq 1 30); do
    if curl -fs -m 3 -o /dev/null "http://localhost:$PORT/api/status"; then
        echo; echo "Done. Open  http://$(hostname -I | awk '{print $1}'):$PORT"
        exit 0
    fi
    sleep 1
done
journalctl -u $SERVICE -n 20 --no-pager
die "The web page did not start; the log above says why."
