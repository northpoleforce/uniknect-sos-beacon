# 云端部署

> **部署边界：**云脚本要求每次显式选择附加 Broker：指定 `host:port` 或用 `none` 关闭；省略会在远程操作前失败。本机 Broker 仍为 `127.0.0.1:1883`（SOS 可通过环境变量修改）。升级前请核对现有服务和设备使用的 Broker，选择 `none` 可能导致仍依赖原附加 Broker 的设备断联；使用公共 Broker 时只能传输无敏感信息的模拟数据。设备固件可能仍有公共 Broker 默认值，需单独检查并修改。HTTP API 没有内建身份认证，HTTPS 和环回后端并不提供访问控制；仅在可信网络或 VPN 中使用，公开访问前须另行配置并验证认证、授权和 MQTT 安全通道。共存代理片段拒绝 Nginx 接收到的明文 HTTP；若 TLS 在上游终止，需自行设计并验证安全的代理配置。部署脚本会修改远端配置、重启服务并重载 Nginx，请先检查现有站点及备份。


> **安全风险：**本项目是孤岗求助原型，不能替代现场监护和应急制度。HTTP API 没有内建身份认证，能访问的人可查看和处理告警或下发配置。默认公共 MQTT 使用明文连接，消息可能被读取或伪造。不要在公共 Broker 传输人员身份、位置或联系人信息；部署前须限制访问并配置受保护的消息通道。

调度台使用 Python 标准库和 SQLite。部署脚本通过 SSH 将服务放到服务器，创建 systemd 服务，并生成 Nginx 配置。运行前请先阅读脚本，确认目录、端口、服务名和现有站点配置。

## 部署前检查

- 服务没有内置登录、权限控制或 CSRF 防护；能访问接口的人可以查看告警、确认或结案并下发配置。不要将它直接暴露给公网，应先通过 VPN、身份认证代理或其他受控入口限制访问。
- 默认公共 MQTT Broker 的主题可能被其他人订阅或发布，且本项目的 MQTT 客户端使用普通 TCP。不要在公共 Broker 上传输工号、位置或联系人信息。私有 Broker 也需要限制网络访问，并由受保护的通道承担传输安全。
- Nginx HTTPS 证书和 DNS 需要预先配置。脚本本身不申请证书。根路径模式要求 `/etc/letsencrypt/live/<域名>/` 中已有证书，否则同步前中止；生成 80 跳转及 443 TLS 站点。子路径模式生成片段，需手动加入受保护的已有 HTTPS `server` 块。`SCHEME` 仅支持 `https`。
- 服务器需要 Python 3、systemd、Nginx、curl 和 rsync。执行用户需要写入 `/opt`、systemd 和 Nginx 配置的权限。默认端口 8091，数据保存在 `/opt/quectel-sos-beacon/data/`；确认端口、路径、服务名和路由没有与现有项目冲突。
- 脚本默认启用演示数据，必须显式选择额外 Broker；如不需要演示数据，检查并调整脚本中的 `--seed-demo`。脚本会重启指定服务并重载 Nginx。

## 部署到已有 HTTPS 站点的子路径

将域名和 SSH 目标替换成自己的值，确保本地主机能免交互连接服务器：

```bash
./scripts/deploy_sos_beacon_cloud.sh my-vps example.com /sos none
```

脚本写入 `/etc/nginx/snippets/quectel-sos-beacon.conf`，不会自动将该片段加入现有站点。检查片段后，在目标 HTTPS `server` 块中加入：

```nginx
include /etc/nginx/snippets/quectel-sos-beacon.conf;
```

确认访问控制已生效，再执行 `nginx -t` 和 `systemctl reload nginx`。访问 `https://example.com/sos/`；`/sos/api/health` 可检查 HTTP 服务状态。健康接口返回成功并不代表设备已在线或消息链路正常。

## 运维

```bash
systemctl status quectel-sos-beacon
journalctl -u quectel-sos-beacon -n 100 --no-pager
curl -fsS http://127.0.0.1:8091/api/health
```

SQLite 数据应定期备份，备份需要包含一致性处理，例如停服务后复制数据库。升级前保存配置和数据，记录当前代码版本；回滚时恢复对应文件并重启服务。涉及真实人员数据时，还要按使用场景确定保存期限和访问范围。
