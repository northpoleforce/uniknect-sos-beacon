#!/usr/bin/env bash
# 通用 Linux VPS 一键部署脚本（将孤岗工人 SOS / 跌倒信标调度台部署至自有服务器）
# 用法：
#   ./scripts/deploy_sos_beacon_cloud.sh <ssh-host> <public-domain> [subpath] <extra-broker>
# 示例：
#   ./scripts/deploy_sos_beacon_cloud.sh root@your-vps.example.com sos.example.com / none
#   ./scripts/deploy_sos_beacon_cloud.sh my-vps sos.example.com /sos none
set -euo pipefail

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ] || [ "$#" -lt 2 ]; then
  cat <<'USAGE'
用法:
  ./scripts/deploy_sos_beacon_cloud.sh <ssh-host> <public-domain> [subpath] <extra-broker>

参数说明:
  ssh-host       SSH 目标主机（例如 root@203.0.113.10 或 ~/.ssh/config 中的别名）
  public-domain  对外提供服务的域名（例如 sos.example.com）
  subpath        挂载路径，默认 "/"；挂在已有站点子路径时传 "/sos"
  extra-broker   额外订阅的 MQTT Broker（必须指定；传 "none" 禁用）

环境变量（可选）:
  REMOTE_DIR     远端安装目录，默认 /opt/quectel-sos-beacon
  SERVICE_NAME   systemd 服务名，默认 quectel-sos-beacon
  BIND_PORT      后端监听本机端口，默认 8091
  PRIMARY_BROKER 主 MQTT Broker，默认 127.0.0.1
  PRIMARY_PORT   主 MQTT 端口，默认 1883
  SCHEME         对外协议，仅支持 https
USAGE
  exit 1
fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE_HOST="$1"
PUBLIC_DOMAIN="$2"
RAW_SUBPATH="${3:-/}"
EXTRA_BROKER="${4:-}"

REMOTE_DIR="${REMOTE_DIR:-/opt/quectel-sos-beacon}"
SERVICE_NAME="${SERVICE_NAME:-quectel-sos-beacon}"
BIND_HOST="127.0.0.1"
BIND_PORT="${BIND_PORT:-8091}"
PRIMARY_BROKER="${PRIMARY_BROKER:-127.0.0.1}"
PRIMARY_PORT="${PRIMARY_PORT:-1883}"
SCHEME="${SCHEME:-https}"
if [ "$SCHEME" != "https" ]; then
  echo "[ERROR] 云部署只支持 HTTPS；请在隔离环境自行配置本地测试" >&2
  exit 1
fi

# 规范化挂载路径：根路径为 "/"，子路径为 "/sos/"（不带尾斜杠形式为 "/sos"）
SUBPATH_TRIM="$(echo "$RAW_SUBPATH" | sed 's#^/*##; s#/*$##')"
if [ -z "$SUBPATH_TRIM" ]; then
  URL_PATH="/"
  SUBPATH_CLEAN=""
else
  URL_PATH="/${SUBPATH_TRIM}/"
  SUBPATH_CLEAN="/${SUBPATH_TRIM}"
fi
PUBLIC_URL="${SCHEME}://${PUBLIC_DOMAIN}${URL_PATH}"

echo "=== 部署孤岗工人 SOS / 跌倒信标调度台 -> ${REMOTE_HOST} (${PUBLIC_URL}) ==="

# 每次部署都要求明确选择，避免既有设备因默认值变化而断联。
if [[ "$EXTRA_BROKER" != "none" && ! "$EXTRA_BROKER" =~ ^[a-zA-Z0-9._-]+:[0-9]+$ ]]; then
  echo "[ERROR] 必须显式指定 extra-broker 为 host:port 或 none；先核对既有设备的 Broker" >&2
  exit 1
fi

# 1. 部署前本地静态语法校验
python3 -m py_compile \
  "$ROOT_DIR/micropython/sos_beacon/sos_config.py" \
  "$ROOT_DIR/micropython/sos_beacon/sos_clock.py" \
  "$ROOT_DIR/micropython/sos_beacon/sos_geo.py" \
  "$ROOT_DIR/micropython/sos_beacon/sos_fall.py" \
  "$ROOT_DIR/server/mqtt_lite.py" \
  "$ROOT_DIR/server/sos_beacon_engine.py" \
  "$ROOT_DIR/server/sos_beacon_server.py"

if command -v node >/dev/null 2>&1; then
  python3 - "$ROOT_DIR/web/sos_beacon.html" <<'PYEOF'
import re, subprocess, sys
html = open(sys.argv[1], encoding="utf-8").read()
scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.S | re.I)
js = "\n".join(s for s in scripts if s.strip())
p = subprocess.run(["node", "--check"], input=js, text=True, capture_output=True)
if p.returncode != 0:
    sys.stderr.write(p.stderr)
    sys.exit(p.returncode)
PYEOF
  echo "[OK] 本地 Python 与前端 JS 静态语法校验通过"
fi

CTRL_SOCK="/tmp/ssh-sos-beacon-deploy-$$.sock"
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=25 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 -o ControlMaster=auto -o ControlPath=${CTRL_SOCK} -o ControlPersist=60"
cleanup_ssh() {
  ssh -o ControlPath="${CTRL_SOCK}" -O exit "$REMOTE_HOST" >/dev/null 2>&1 || true
  rm -f "$CTRL_SOCK"
}
trap cleanup_ssh EXIT

# 根路径站点需要现成证书，避免同步或重启后才发现缺失。
ssh $SSH_OPTS "$REMOTE_HOST" bash -s -- "$PUBLIC_DOMAIN" "$SUBPATH_CLEAN" <<'PREFLIGHT_EOF'
set -euo pipefail
if [ -z "$2" ]; then
  cert="/etc/letsencrypt/live/$1"
  if [ ! -f "$cert/fullchain.pem" ] || [ ! -f "$cert/privkey.pem" ]; then
    echo "[ERROR] 根路径站点缺少 HTTPS 证书，部署已中止: $cert" >&2; exit 1
  fi
fi
PREFLIGHT_EOF

for attempt in 1 2 3; do
  if ssh $SSH_OPTS "$REMOTE_HOST" "mkdir -p ${REMOTE_DIR}/data ${REMOTE_DIR}/server ${REMOTE_DIR}/web ${REMOTE_DIR}/micropython/sos_beacon"; then
    break
  fi
  if [ "$attempt" -eq 3 ]; then
    echo "[ERROR] SSH 连接 ${REMOTE_HOST} 连续 3 次失败" >&2
    exit 1
  fi
  echo "[WARN] 第 ${attempt} 次 SSH 握手超时，2 秒后重试..." >&2
  sleep 2
done

# 2. 同步服务端、前端与设备端共享核心模块
rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/server/sos_beacon_server.py" \
  "$ROOT_DIR/server/sos_beacon_engine.py" \
  "$ROOT_DIR/server/mqtt_lite.py" \
  "${REMOTE_HOST}:${REMOTE_DIR}/server/"

rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/web/sos_beacon.html" \
  "${REMOTE_HOST}:${REMOTE_DIR}/web/"

rsync -az -e "ssh $SSH_OPTS" \
  "$ROOT_DIR/micropython/sos_beacon/sos_config.py" \
  "$ROOT_DIR/micropython/sos_beacon/sos_clock.py" \
  "$ROOT_DIR/micropython/sos_beacon/sos_geo.py" \
  "$ROOT_DIR/micropython/sos_beacon/sos_fall.py" \
  "${REMOTE_HOST}:${REMOTE_DIR}/micropython/sos_beacon/"

# 3. 远端配置 systemd 服务与 Nginx 反向代理（校验失败自动回滚）
ssh $SSH_OPTS "$REMOTE_HOST" bash -s -- \
  "$REMOTE_DIR" "$SERVICE_NAME" "$BIND_HOST" "$BIND_PORT" \
  "$PRIMARY_BROKER" "$PRIMARY_PORT" "$PUBLIC_DOMAIN" "$PUBLIC_URL" \
  "$SUBPATH_CLEAN" "$EXTRA_BROKER" "$SCHEME" <<'REMOTE_EOF'
set -euo pipefail
REMOTE_DIR="$1"
SERVICE_NAME="$2"
BIND_HOST="$3"
BIND_PORT="$4"
PRIMARY_BROKER="$5"
PRIMARY_PORT="$6"
PUBLIC_DOMAIN="$7"
PUBLIC_URL="$8"
SUBPATH_CLEAN="$9"
EXTRA_BROKER="${10}"
SCHEME="${11}"

if ss -tulpn | grep -q ":${BIND_PORT} " && ! systemctl is-active --quiet "${SERVICE_NAME}.service"; then
  echo "[ERROR] 端口 ${BIND_PORT} 已被其他进程占用，中止部署以防冲突" >&2
  ss -tulpn | grep ":${BIND_PORT} " >&2
  exit 1
fi

EXTRA_ARGS=""
if [ -n "$EXTRA_BROKER" ] && [ "$EXTRA_BROKER" != "none" ]; then
  EXTRA_ARGS="--extra-broker ${EXTRA_BROKER}"
fi


# 若远端安装了 Nginx，按根路径或子路径生成对应配置并校验重载
if command -v nginx >/dev/null 2>&1; then
# 在校验通过前保存每个受影响的配置和链接，失败时恢复原样。
NGINX_BACKUP_DIR="$(mktemp -d)"
NGINX_PATHS=()
backup_nginx_path() {
  local path="$1" index="${#NGINX_PATHS[@]}"
  if [ -d "$path" ] && [ ! -L "$path" ]; then
    echo "[ERROR] Nginx 配置路径是目录: $path" >&2; exit 1
  fi
  NGINX_PATHS+=("$path")
  if [ -e "$path" ] || [ -L "$path" ]; then cp -a -- "$path" "$NGINX_BACKUP_DIR/$index"; fi
}
rollback_nginx() {
  local status=$? index path
  trap - EXIT
  for index in "${!NGINX_PATHS[@]}"; do
    path="${NGINX_PATHS[$index]}"
    rm -f -- "$path"
    if [ -e "$NGINX_BACKUP_DIR/$index" ] || [ -L "$NGINX_BACKUP_DIR/$index" ]; then
      cp -a -- "$NGINX_BACKUP_DIR/$index" "$path"
    fi
  done
  rm -rf -- "$NGINX_BACKUP_DIR"
  exit "$status"
}
trap rollback_nginx EXIT
  if [ -z "$SUBPATH_CLEAN" ]; then
    CONF_FILE="/etc/nginx/sites-available/${SERVICE_NAME}.conf"
    LINK_FILE="/etc/nginx/sites-enabled/${SERVICE_NAME}.conf"
    backup_nginx_path "$CONF_FILE"
    backup_nginx_path "$LINK_FILE"
    CERT_DIR="/etc/letsencrypt/live/${PUBLIC_DOMAIN}"
    if [ ! -f "${CERT_DIR}/fullchain.pem" ] || [ ! -f "${CERT_DIR}/privkey.pem" ]; then
      echo "[ERROR] HTTPS 证书缺失，中止部署: ${CERT_DIR}" >&2; exit 1
    fi
    cat >"$CONF_FILE" <<EOF
server {
    listen 80;
    server_name ${PUBLIC_DOMAIN};
    return 301 https://\$host\$request_uri;
}
server {
    listen 443 ssl;
    server_name ${PUBLIC_DOMAIN};
    ssl_certificate ${CERT_DIR}/fullchain.pem;
    ssl_certificate_key ${CERT_DIR}/privkey.pem;

    location / {
        proxy_pass http://${BIND_HOST}:${BIND_PORT}/;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 60s;
    }
}
EOF
    ln -sf "$CONF_FILE" "$LINK_FILE"
  else
    mkdir -p /etc/nginx/snippets
    CONF_FILE="/etc/nginx/snippets/${SERVICE_NAME}.conf"
    backup_nginx_path "$CONF_FILE"
    cat >"$CONF_FILE" <<EOF
# 在已有 HTTPS server {} 块中 include 此文件即可挂载子路径 ${SUBPATH_CLEAN}/
location = ${SUBPATH_CLEAN} {
    return 301 ${SCHEME}://\$host${SUBPATH_CLEAN}/;
}

location ^~ ${SUBPATH_CLEAN}/ {
    if (\$scheme != https) { return 403; }
    proxy_pass http://${BIND_HOST}:${BIND_PORT}/;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_read_timeout 60s;
}
EOF
  fi

  nginx -t
trap - EXIT
rm -rf -- "$NGINX_BACKUP_DIR"
fi

cat >/etc/systemd/system/${SERVICE_NAME}.service <<EOF
[Unit]
Description=UniKnect Lone Worker SOS & Fall Detection Beacon Dispatch Server
After=network-online.target mosquitto.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${REMOTE_DIR}/server
ExecStart=/usr/bin/python3 -u ${REMOTE_DIR}/server/sos_beacon_server.py --host ${BIND_HOST} --port ${BIND_PORT} --broker ${PRIMARY_BROKER} --mqtt-port ${PRIMARY_PORT} ${EXTRA_ARGS} --db ${REMOTE_DIR}/data/sos_beacon.db --public-url ${PUBLIC_URL} --seed-demo
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service" >/dev/null 2>&1 || true
systemctl restart "${SERVICE_NAME}.service"
sleep 2
systemctl is-active --quiet "${SERVICE_NAME}.service"
echo "[OK] 远端 systemd 服务 ${SERVICE_NAME} 已运行于 ${BIND_HOST}:${BIND_PORT}"

if command -v nginx >/dev/null 2>&1; then
  systemctl reload nginx
  echo "[OK] Nginx 反向代理配置已校验并重载 (${CONF_FILE})"
fi

curl -fsS "http://${BIND_HOST}:${BIND_PORT}/api/health"
echo ""
REMOTE_EOF

echo "=== 公网端到端探活 ==="
CURL_OPTS=(-4 --connect-timeout 12 --max-time 25 --retry 3 --retry-delay 2 --retry-all-errors)
if curl "${CURL_OPTS[@]}" -fsS "${PUBLIC_URL}api/health"; then
  echo ""
  echo "=== 部署与公网验活完成: ${PUBLIC_URL} ==="
else
  echo "[WARN] 远端本机 127.0.0.1:${BIND_PORT} 已健康运行，但公网 ${PUBLIC_URL}api/health 暂未连通。请检查域名解析、HTTPS 证书或 Nginx server 块中的 include 配置。"
fi
