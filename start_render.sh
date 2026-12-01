#!/usr/bin/env bash
set -Eeuo pipefail

echo "[Tailscale] Starting Render network setup..."

: "${TS_AUTHKEY:?TS_AUTHKEY is missing in Render environment}"

TS_VERSION="1.104.7"
TS_DIR="/tmp/tailscale"
TS_SOCKET="/tmp/tailscaled.sock"
TS_STATE="/tmp/tailscaled.state"

mkdir -p "$TS_DIR"

echo "[Tailscale] Downloading Linux binaries..."

curl -fsSL "https://pkgs.tailscale.com/stable/tailscale_${TS_VERSION}_amd64.tgz" \
  -o /tmp/tailscale.tgz

tar -xzf /tmp/tailscale.tgz -C "$TS_DIR"

TS_BIN="$TS_DIR/tailscale_${TS_VERSION}_amd64"

chmod +x "$TS_BIN/tailscaled" "$TS_BIN/tailscale"

echo "[Tailscale] Starting userspace daemon..."

"$TS_BIN/tailscaled" \
  --state="$TS_STATE" \
  --socket="$TS_SOCKET" \
  --tun=userspace-networking \
  --socks5-server=127.0.0.1:1055 \
  > /tmp/tailscaled.log 2>&1 &

for i in $(seq 1 30); do
    if [ -S "$TS_SOCKET" ]; then
        break
    fi
    sleep 1
done

if [ ! -S "$TS_SOCKET" ]; then
    echo "[Tailscale] ERROR: daemon did not start"
    cat /tmp/tailscaled.log
    exit 1
fi

echo "[Tailscale] Connecting Render to tailnet..."

"$TS_BIN/tailscale" --socket="$TS_SOCKET" up \
  --auth-key="$TS_AUTHKEY" \
  --hostname=marketmindai-render \
  --accept-dns=false

"$TS_BIN/tailscale" --socket="$TS_SOCKET" status

echo "[PostgreSQL] Starting TCP-to-SOCKS bridge..."

cat > /tmp/pg_bridge.py <<'PY'
import socket
import threading
import select
import struct

LOCAL_HOST = "127.0.0.1"
LOCAL_PORT = 6543
SOCKS_HOST = "127.0.0.1"
SOCKS_PORT = 1055
DB_HOST = "100.111.88.8"
DB_PORT = 5432

def receive_exact(sock, length):
    data = b""
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise ConnectionError("Unexpected disconnect")
        data += chunk
    return data

def relay(client, remote):
    sockets = [client, remote]
    while True:
        readable, _, exceptional = select.select(sockets, [], sockets, 300)
        if exceptional or not readable:
            break
        for source in readable:
            target = remote if source is client else client
            data = source.recv(65536)
            if not data:
                return
            target.sendall(data)

def handle(client):
    remote = None
    try:
        remote = socket.create_connection((SOCKS_HOST, SOCKS_PORT), timeout=15)
        remote.sendall(b"\x05\x01\x00")
        if receive_exact(remote, 2) != b"\x05\x00":
            raise ConnectionError("SOCKS authentication failed")

        request = (
            b"\x05\x01\x00\x01"
            + socket.inet_aton(DB_HOST)
            + struct.pack("!H", DB_PORT)
        )
        remote.sendall(request)

        response = receive_exact(remote, 4)
        if response[1] != 0:
            raise ConnectionError(f"SOCKS connection failed: {response[1]}")

        address_type = response[3]
        if address_type == 1:
            receive_exact(remote, 6)
        elif address_type == 3:
            length = receive_exact(remote, 1)[0]
            receive_exact(remote, length + 2)
        elif address_type == 4:
            receive_exact(remote, 18)

        client.settimeout(None)
        remote.settimeout(None)
        relay(client, remote)

    except Exception as exc:
        print(f"[PG Bridge] Connection error: {exc}", flush=True)
    finally:
        client.close()
        if remote:
            remote.close()

server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind((LOCAL_HOST, LOCAL_PORT))
server.listen(50)

print(f"[PG Bridge] Listening on {LOCAL_HOST}:{LOCAL_PORT}", flush=True)

while True:
    client, address = server.accept()
    threading.Thread(target=handle, args=(client,), daemon=True).start()
PY

python -u /tmp/pg_bridge.py > /tmp/pg_bridge.log 2>&1 &

sleep 2

echo "[PostgreSQL] Configuring local bridge URL..."

if [ -z "${USER_DATABASE_URL:-}" ]; then
    echo "[PostgreSQL] ERROR: USER_DATABASE_URL is missing"
    exit 1
fi

export USER_DATABASE_URL="$(
python - <<'PY'
import os
from urllib.parse import urlsplit, urlunsplit

url = os.environ["USER_DATABASE_URL"]
parts = urlsplit(url)

userinfo = parts.netloc.rsplit("@", 1)[0] + "@" if "@" in parts.netloc else ""

print(urlunsplit((
    parts.scheme,
    userinfo + "127.0.0.1:6543",
    parts.path,
    parts.query,
    parts.fragment
)))
PY
)"

echo "[MarketMind] Starting FastAPI..."

exec uvicorn backend.main:app --host 0.0.0.0 --port "${PORT:-10000}"