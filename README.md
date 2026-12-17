# scnet-pan

一个面向超算互联网 E-File / SSHFS 目录的轻量自建网盘。使用 Python 标准库实现，支持网页文件管理、SSHFS 挂载管理、Range 断点下载、签名直链、多线程下载缓存和 systemd 部署。

> 非官方项目，与超算互联网官方无关。请仅用于你本人有权访问的数据，并妥善保护访问口令、Cookie、签名链接和 SSH 私钥。

## 功能特性

- **零 Python 第三方依赖**：仅使用标准库，部署简单。
- **SSHFS 本地挂载模式**：直接读取已挂载的超算目录。
- **网页挂载管理**：
  - 查看挂载状态；
  - 单个挂载 / 卸载；
  - 一键挂载、全部卸载；
  - 配置 SSH 主机、端口、用户和私钥路径；
  - 服务启动时自动挂载。
- **文件管理**：
  - 目录浏览；
  - 文件上传、新建文件夹、重命名、删除；
  - 在线预览和下载。
- **下载优化**：
  - 支持 `Range` / `206 Partial Content`；
  - 支持 aria2、IDM 等多线程下载工具；
  - 支持 `ETag`、`Last-Modified` 和 `304` 校验；
  - 大文件可配置较长的 CDN 共享缓存时间。
- **访问控制**：
  - 访问口令登录；
  - 登录 Cookie；
  - 带过期时间的签名下载直链；
  - 挂载接口路径限制，避免操作任意系统目录。
- **OpenAPI 模式可选**：不使用 SSHFS 时，也可通过超算 OpenAPI 浏览和下载文件。

## 运行环境

- Linux 服务器；
- Python 3.10 或更高版本；
- 使用挂载功能时需要安装：
  - `sshfs`
  - `fusermount3` 或 `fusermount`

Ubuntu / Debian 可执行：

```bash
sudo apt update
sudo apt install -y sshfs fuse3
```

## 快速开始

```bash
git clone https://github.com/tianyasura8/scnet-pan.git
cd scnet-pan
cp config.example.json config.json
chmod 600 config.json
python3 app.py
```

默认监听 `127.0.0.1:8081`，浏览器打开：

```text
http://127.0.0.1:8081/login
```

生产环境建议放在 Nginx、Caddy、Cloudflare Tunnel 或其他反向代理之后，并启用 HTTPS。

## 配置说明

配置文件默认路径为 `/root/scnet-pan/config.json`，也可以通过环境变量指定：

```bash
SCNET_PAN_CONF=/path/to/config.json python3 app.py
```

示例：

```json
{
  "base": "https://www.scnet.cn",
  "access_code": "改成强访问口令",
  "secret": "改成随机长字符串",
  "port": 8081,
  "local_root": "/mnt/scnet",
  "mount_root": "/mnt/scnet",
  "auto_mount": true,
  "ssh_host": "zzeshell.scnet.cn",
  "ssh_port": 65032,
  "ssh_user": "YOUR_SCNET_USER",
  "ssh_key": "/root/.ssh/scnet_key",
  "mounts": [
    {
      "name": "home",
      "remote": "/public/home/YOUR_SCNET_USER",
      "target": "/mnt/scnet/home"
    },
    {
      "name": "share",
      "remote": "/public/share/YOUR_SCNET_USER",
      "target": "/mnt/scnet/share"
    }
  ]
}
```

| 配置项 | 说明 |
| --- | --- |
| `access_code` | 网页登录访问口令，也可通过 `?token=` 供脚本调用。 |
| `secret` | 登录 Cookie 和签名链接使用的密钥，建议使用随机长字符串。 |
| `local_root` | 本地挂载模式的文件根目录；留空则尝试 OpenAPI 模式。 |
| `mount_root` | 允许网页管理的挂载点根目录，默认 `/mnt/scnet`。 |
| `auto_mount` | 服务启动后是否自动尝试挂载配置中的目录。 |
| `ssh_host` / `ssh_port` / `ssh_user` | SSHFS 连接信息。 |
| `ssh_key` | SSH 私钥在服务器上的绝对路径，不会在网页中显示私钥内容。 |
| `mounts` | 挂载项列表，每项包含 `name`、`remote`、`target`。 |

> `config.json` 包含访问口令、密钥或账号信息，不应提交到 Git。`.gitignore` 已默认忽略该文件。

## 挂载管理

### 网页操作

登录后进入“设置”页面，可以查看挂载状态并执行挂载、卸载、保存 SSH 配置等操作。

文件主页在检测到目录未挂载时，会显示前往挂载设置的提示。

### 命令行挂载全部目录

```bash
python3 app.py --mount-all
```

## HTTP 接口

挂载相关接口需要登录 Cookie，或在 URL 中携带有效的 `token`。

### 查询挂载状态

```http
GET /api/mounts
```

### 挂载或卸载

挂载全部：

```json
POST /api/mounts/action
Content-Type: application/json

{"action": "connect"}
```

挂载指定目录：

```json
{"action": "connect", "name": "home"}
```

卸载指定目录：

```json
{"action": "disconnect", "name": "share"}
```

### 保存挂载配置

```http
POST /api/mounts/config
```

```json
{
  "host": "zzeshell.scnet.cn",
  "port": 65032,
  "user": "YOUR_SCNET_USER",
  "key": "/root/.ssh/scnet_key",
  "auto_mount": true
}
```

为降低误操作风险，挂载目标必须位于 `mount_root` 下，且挂载名称只允许字母、数字、`_`、`-` 和 `.`。

## 下载与直链

普通下载：

```text
/dl?token=访问口令&path=/mnt/scnet/home/example.iso
```

在线预览：

```text
/raw?token=访问口令&path=/mnt/scnet/home/example.pdf
```

生成限时签名直链：

```http
GET /api/link?path=/mnt/scnet/home/example.iso
```

签名链接路径为 `/s?path=...&exp=...&sig=...`，适合交给 aria2、IDM、ADM 等下载器。

aria2 示例：

```bash
aria2c -x16 -s16 -k1M -o example.iso "下载链接"
```

## systemd 部署

示例单元位于 `deploy/scnet-pan.service`：

```ini
[Unit]
Description=scnet-pan web drive
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/scnet-pan/app.py
Environment=SCNET_PAN_CONF=/opt/scnet-pan/config.json
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

安装：

```bash
sudo mkdir -p /opt/scnet-pan
sudo cp app.py config.json /opt/scnet-pan/
sudo cp deploy/scnet-pan.service /etc/systemd/system/scnet-pan.service
sudo systemctl daemon-reload
sudo systemctl enable --now scnet-pan
sudo systemctl status scnet-pan
```

如果之前使用独立的 `scnet-mount-*.service`，可以暂时保留。内置自动挂载与已有挂载服务会幂等共存；确认重启后内置挂载稳定，再清理旧服务依赖。

## OpenAPI 模式

不使用 SSHFS 时，将 `local_root` 留空，并在设置页填写超算互联网账号信息。

在本地挂载模式下，OpenAPI 账号为可选项；账号表单留空不会阻止挂载配置保存。

## 安全建议

- 使用强 `access_code` 和随机 `secret`。
- 始终通过 HTTPS 暴露服务。
- 不要把带 token 或签名参数的完整下载链接公开分享。
- SSH 私钥权限建议设置为 `600`。
- 定期检查服务器日志和 `config.json` 权限。
- 大文件首次回源速度受服务器上行带宽、SSHFS 读取速度和超算网络影响；CDN 只能改善缓存命中后的重复下载。

## 免责声明

本项目是个人自建工具，不代表超算互联网官方。使用者应确保数据访问和部署方式符合所在平台的服务条款及当地法律法规。
