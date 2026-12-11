# 云端部署

调度台使用 Python 标准库和 SQLite。部署脚本通过 SSH 将服务放到服务器，创建 systemd 服务，并生成 Nginx 配置。运行前请先阅读脚本，确认目录、端口、服务名和现有站点配置。

## 部署前检查

- 服务没有内置登录、权限控制或 CSRF 防护；能访问接口的人可以查看告警、确认或结案并下发配置。不要将它直接暴露给公网，应先通过 VPN、身份认证代理或其他受控入口限制访问。
- 默认公共 MQTT Broker 的主题可能被其他人订阅或发布，且本项目的 MQTT 客户端使用普通 TCP。不要在公共 Broker 上传输工号、位置或联系人信息。私有 Broker 也需要限制网络访问，并由受保护的通道承担传输安全。
- Nginx HTTPS 证书和 DNS 需要预先配置。脚本本身不申请证书。根路径模式只生成监听 80 的配置；子路径模式生成片段，需手动加入已有 HTTPS `server` 块。
- 服务器需要 Python 3、systemd、Nginx、curl 和 rsync。执行用户需要写入 `/opt`、systemd 和 Nginx 配置的权限。默认端口 8091，数据保存在 `/opt/quectel-sos-beacon/data/`；确认端口、路径、服务名和路由没有与现有项目冲突。
- 脚本默认启用演示数据和额外公共 Broker，运行示例时用 `none` 禁用额外 Broker；如不需要演示数据，检查并调整脚本中的 `--seed-demo`。脚本会重启指定服务并重载 Nginx。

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
