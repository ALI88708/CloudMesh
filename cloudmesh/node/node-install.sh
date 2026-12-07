#!/bin/sh
# CloudMesh Node installer — Linux, FreeBSD, OpenBSD and NetBSD.
# POSIX sh on purpose: the BSD family ships no /bin/bash, so the shebang and
# every construct below must work on a stock base system.
echo "============================================"
echo "   CloudMesh Node Installer"
echo "============================================"
echo ""

INSTALL_DIR="$HOME/.cloudmesh-node"
NODE_SCRIPT="cloudmesh_node.py"
OS_TYPE="$(uname -s)"
SOURCE_DIR=""
while [ $# -gt 0 ]; do
    case "$1" in
        --source-dir)
            SOURCE_DIR="$2"
            shift 2
            ;;
        --source-dir=*)
            SOURCE_DIR="${1#--source-dir=}"
            shift
            ;;
        *)
            shift
            ;;
    esac
done

# ============================================
# 0. Privilege helper: root, else sudo, else doas
# ============================================
if [ "$(id -u)" -eq 0 ]; then
    PRIV=""
elif command -v sudo >/dev/null 2>&1; then
    PRIV="sudo"
elif command -v doas >/dev/null 2>&1; then
    PRIV="doas"
else
    PRIV=""
    echo "[WARN] Neither sudo nor doas found; system steps need root."
fi

# ============================================
# 1. Detect and install Python
# ============================================
echo "[1/5] Checking Python..."

install_python() {
    echo "[INFO] Python3 not found. Installing..."

    case "$OS_TYPE" in
        FreeBSD)
            $PRIV pkg install -y python3
            ;;
        OpenBSD)
            $PRIV pkg_add python%3 || $PRIV pkg_add python3
            ;;
        NetBSD)
            $PRIV pkg_add python3
            ;;
        *)
            if command -v apt >/dev/null 2>&1; then
                $PRIV apt update -qq
                $PRIV apt install -y -qq python3 python3-pip python3-venv
            elif command -v yum >/dev/null 2>&1; then
                $PRIV yum install -y python3 python3-pip
            elif command -v dnf >/dev/null 2>&1; then
                $PRIV dnf install -y python3 python3-pip
            elif command -v pacman >/dev/null 2>&1; then
                $PRIV pacman -Sy --noconfirm python python-pip
            elif command -v zypper >/dev/null 2>&1; then
                $PRIV zypper install -y python3 python3-pip
            elif command -v apk >/dev/null 2>&1; then
                $PRIV apk add --no-cache python3 py3-pip
            else
                echo "[ERROR] Cannot detect package manager."
                echo "[INFO] Please install Python3 manually:"
                echo "  Ubuntu/Debian:  sudo apt install python3 python3-pip"
                echo "  CentOS/RHEL:    sudo yum install python3 python3-pip"
                echo "  Arch:           sudo pacman -S python python-pip"
                echo "  Alpine:         sudo apk add python3 py3-pip"
                echo "  FreeBSD:        sudo pkg install python3"
                echo "  OpenBSD:        doas pkg_add python%3"
                echo "  NetBSD:         sudo pkg_add python3"
                exit 1
            fi
            ;;
    esac
}

if command -v python3 >/dev/null 2>&1; then
    PY_VERSION=$(python3 --version 2>&1 | awk '{print $2}')
    echo "[OK] Python3 found: $PY_VERSION"
else
    install_python
    if ! command -v python3 >/dev/null 2>&1; then
        echo "[ERROR] Python installation failed."
        exit 1
    fi
    PY_VERSION=$(python3 --version 2>&1 | awk '{print $2}')
    echo "[OK] Python3 installed: $PY_VERSION"
fi

# rc.d, cron and unit environments do not carry the interactive PATH -- FreeBSD
# keeps python3 in /usr/local/bin, which rc.d leaves out -- so the scripts below
# bake in the interpreter instead of resolving python3 at run time.
PYTHON_BIN="$(command -v python3)"

# ============================================
# 2. Install psutil (system package first, pip after)
# ============================================
echo "[2/5] Installing dependencies..."

PY_FLAVOUR="$(python3 -c 'import sys; print("%d%d" % sys.version_info[:2])' 2>/dev/null)"

case "$OS_TYPE" in
    FreeBSD)
        if [ -n "$PY_FLAVOUR" ]; then
            $PRIV pkg install -y "py$PY_FLAVOUR-psutil" >/dev/null 2>&1 || true
        fi
        ;;
    NetBSD)
        if [ -n "$PY_FLAVOUR" ]; then
            $PRIV pkg_add "py$PY_FLAVOUR-psutil" >/dev/null 2>&1 || true
        fi
        ;;
    OpenBSD)
        # OpenBSD names the port py3-psutil regardless of the Python minor,
        # so try the versioned name first and the flavour name second.
        if [ -n "$PY_FLAVOUR" ]; then
            $PRIV pkg_add "py$PY_FLAVOUR-psutil" >/dev/null 2>&1 || \
                $PRIV pkg_add py3-psutil >/dev/null 2>&1 || true
        fi
        ;;
esac

python3 -c "import psutil" 2>/dev/null || python3 -m pip install --user psutil 2>/dev/null || true

python3 -c "import psutil" 2>/dev/null
if [ $? -ne 0 ]; then
    echo "[INFO] Trying with elevated privileges..."
    $PRIV python3 -m pip install psutil 2>/dev/null || true
fi

python3 -c "import psutil" 2>/dev/null
if [ $? -eq 0 ]; then
    echo "[OK] psutil installed"
else
    echo "[WARN] psutil not available, will use fallback metrics"
fi

# ============================================
# 3. Create install directory
# ============================================
echo "[3/5] Creating installation directory..."
mkdir -p "$INSTALL_DIR"
mkdir -p "$INSTALL_DIR/logs"
mkdir -p "$INSTALL_DIR/data"

# ============================================
# 4. Install CloudMesh Node (COMPLETE)
# ============================================
echo "[4/5] Installing CloudMesh Node..."

# Copy standalone node agent (with GPU + async jobs)
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
STAGE_DIR="${SOURCE_DIR:-$SCRIPT_DIR}"
NODE_SOURCE="$STAGE_DIR/cloudmesh_node.py"
if [ ! -f "$NODE_SOURCE" ]; then
    echo "[ERROR] cloudmesh_node.py not found at $NODE_SOURCE"
    exit 1
fi
cp "$NODE_SOURCE" "$INSTALL_DIR/$NODE_SCRIPT"
chmod +x "$INSTALL_DIR/$NODE_SCRIPT"

# The agent imports cloudmesh_relay only when relay mode is configured. Copy it
# when it travels beside the agent; a direct-only install still works without it.
RELAY_SOURCE="$STAGE_DIR/cloudmesh_relay.py"
if [ -f "$RELAY_SOURCE" ]; then
    cp "$RELAY_SOURCE" "$INSTALL_DIR/cloudmesh_relay.py"
    chmod 644 "$INSTALL_DIR/cloudmesh_relay.py"
    # The relay asks _version.py for the release it reports over the admin API.
    # Without it the relay still starts, but falls back to a literal that has to
    # be bumped by hand, so ship it beside the module it belongs to.
    VERSION_SOURCE="$STAGE_DIR/_version.py"
    if [ -f "$VERSION_SOURCE" ]; then
        cp "$VERSION_SOURCE" "$INSTALL_DIR/_version.py"
        chmod 644 "$INSTALL_DIR/_version.py"
    fi
fi

# ============================================
# 5. Create helper scripts
# ============================================
echo "[5/5] Creating scripts..."

cat > "$INSTALL_DIR/start.sh" << EOF
#!/bin/sh
cd "\$(dirname "\$0")"
if [ -f .node_relay.json ] && [ ! -f cloudmesh_relay.py ]; then
    echo "relay module not installed; direct mode only" >&2
fi
$PYTHON_BIN cloudmesh_node.py start "\$@"
EOF
chmod +x "$INSTALL_DIR/start.sh"

cat > "$INSTALL_DIR/stop.sh" << EOF
#!/bin/sh
cd "\$(dirname "\$0")"
$PYTHON_BIN cloudmesh_node.py stop
EOF
chmod +x "$INSTALL_DIR/stop.sh"

cat > "$INSTALL_DIR/status.sh" << EOF
#!/bin/sh
cd "\$(dirname "\$0")"
$PYTHON_BIN cloudmesh_node.py status
EOF
chmod +x "$INSTALL_DIR/status.sh"

# rc.d runs a unit's command in the foreground and the agent never daemonizes.
# daemon(8) provides the fork; this wrapper then sends the agent's stdio to a
# file so it cannot hold the session that started it.
cat > "$INSTALL_DIR/daemon.sh" << EOF
#!/bin/sh
exec "$INSTALL_DIR/start.sh" </dev/null >>"$INSTALL_DIR/cloudmesh_node.out" 2>&1
EOF
chmod +x "$INSTALL_DIR/daemon.sh"

cat > "$INSTALL_DIR/restart.sh" << 'EOF'
#!/bin/sh
cd "$(dirname "$0")"
./stop.sh
sleep 1
./start.sh
EOF
chmod +x "$INSTALL_DIR/restart.sh"

# Create the boot unit for this platform.
# `cloudmesh_node.py start` serves in the foreground, so every unit below either
# lets daemon(8) fork (FreeBSD) or backgrounds the start script itself.
if [ "$OS_TYPE" = "FreeBSD" ]; then
    $PRIV tee /usr/local/etc/rc.d/cloudmesh_node > /dev/null << SERVICEEOF
#!/bin/sh
# PROVIDE: cloudmesh_node
# REQUIRE: NETWORKING
# KEYWORD: shutdown

. /etc/rc.subr

name="cloudmesh_node"
rcvar="cloudmesh_node_enable"
# The agent writes this pidfile itself. Passing daemon -p would write the child
# PID first, so the agent would read its own PID back and exit "Already running".
pidfile="$INSTALL_DIR/cloudmesh_node.pid"
# rc.subr compares procname with argv[0] of the pid in the pidfile, so it must
# name the interpreter the agent runs as, not the daemon(8) launcher -- otherwise
# status reports "not running" while the agent serves.
procname="$(command -v python3)"
command="/usr/sbin/daemon"
# daemon(8) forks and returns, and the wrapper sends the agent's stdio to a
# file. -f hung on 15.1-RELEASE, so the redirection lives in the wrapper.
command_args="$INSTALL_DIR/daemon.sh"

load_rc_config \$name
: \${cloudmesh_node_enable:="NO"}
run_rc_command "\$1"
SERVICEEOF
    $PRIV chmod 755 /usr/local/etc/rc.d/cloudmesh_node
    echo "[OK] rc.d unit created"
elif [ "$OS_TYPE" = "OpenBSD" ]; then
    $PRIV tee /etc/rc.d/cloudmesh_node > /dev/null << SERVICEEOF
#!/bin/sh
daemon="$INSTALL_DIR/start.sh"
daemon_user="$(id -un)"

. /etc/rc.d/rc.subr

rc_start() {
    $INSTALL_DIR/start.sh </dev/null >/dev/null 2>&1 &
}

rc_stop() {
    $INSTALL_DIR/stop.sh >/dev/null 2>&1
}

rc_check() {
    $INSTALL_DIR/status.sh >/dev/null 2>&1
}

rc_cmd "\$1"
SERVICEEOF
    $PRIV chmod 755 /etc/rc.d/cloudmesh_node
    echo "[OK] rc.d unit created"
elif [ "$OS_TYPE" = "NetBSD" ]; then
    $PRIV tee /etc/rc.d/cloudmesh_node > /dev/null << SERVICEEOF
#!/bin/sh
name="cloudmesh_node"
rcvar=\$name
command="$INSTALL_DIR/start.sh"
required_files="$INSTALL_DIR/$NODE_SCRIPT"
start_cmd="$INSTALL_DIR/start.sh </dev/null >/dev/null 2>&1 &"
stop_cmd="$INSTALL_DIR/stop.sh >/dev/null 2>&1"
status_cmd="$INSTALL_DIR/status.sh"
pidfile="$INSTALL_DIR/cloudmesh_node.pid"

. /etc/rc.subr

load_rc_config \$name
run_rc_command "\$1"
SERVICEEOF
    $PRIV chmod 755 /etc/rc.d/cloudmesh_node
    echo "[OK] rc.d unit created"
elif command -v systemctl >/dev/null 2>&1; then
    $PRIV tee /etc/systemd/system/cloudmesh-node.service > /dev/null << SERVICEEOF
[Unit]
Description=CloudMesh Node
After=network.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$INSTALL_DIR
ExecStart=$(command -v python3) $INSTALL_DIR/$NODE_SCRIPT start
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
SERVICEEOF
    $PRIV systemctl daemon-reload
    echo "[OK] Systemd service created"
fi

# ============================================
# Done! Print info
# ============================================
AUTH_KEY=$(cat "$INSTALL_DIR/.node_key" 2>/dev/null || echo "N/A")
if [ "$OS_TYPE" = "Linux" ]; then
    IP_ADDRESS=$(hostname -I 2>/dev/null | awk '{print $1}')
else
    IP_ADDRESS=$(ifconfig -a 2>/dev/null | awk '/inet /{print $2; exit}')
fi
[ -n "$IP_ADDRESS" ] || IP_ADDRESS="YOUR_IP"

echo ""
echo "============================================"
echo "   CloudMesh Node Installed!"
echo "============================================"
echo ""
echo "  [OK] Python:   $(python3 --version 2>&1)"
echo "  [OK] System:   $OS_TYPE"
echo "  [OK] Location: $INSTALL_DIR"
echo "  [OK] Auth Key: $AUTH_KEY"
echo ""
echo "  === Commands ==="
echo "  Start:    $INSTALL_DIR/start.sh"
echo "  Stop:     $INSTALL_DIR/stop.sh"
echo "  Status:   $INSTALL_DIR/status.sh"
echo "  Restart:  $INSTALL_DIR/restart.sh"
echo ""
echo "  === Auto-start on boot ==="
case "$OS_TYPE" in
    FreeBSD)
        echo "  $PRIV sysrc cloudmesh_node_enable=YES"
        echo "  $PRIV service cloudmesh_node start"
        ;;
    OpenBSD)
        echo "  doas rcctl enable cloudmesh_node"
        echo "  doas rcctl start cloudmesh_node"
        ;;
    NetBSD)
        echo "  $PRIV sh -c 'echo cloudmesh_node=YES >> /etc/rc.conf'"
        echo "  $PRIV /etc/rc.d/cloudmesh_node start"
        ;;
    *)
        echo "  $PRIV systemctl enable cloudmesh-node"
        echo "  $PRIV systemctl start cloudmesh-node"
        ;;
esac
echo ""
echo "  === Add from Controller (your laptop) ==="
echo "  cloudmesh node add -n $(hostname) -H $IP_ADDRESS -p 9999 -k $AUTH_KEY"
echo ""
echo "  === Test connection ==="
echo "  cloudmesh node test -n $(hostname)"
echo ""
