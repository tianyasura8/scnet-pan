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

## 登录与初始化教程

本项目涉及两套不同的凭据，配置时不要混用：

1. **网盘访问口令**：对应 `access_code`，用于登录网盘网页和调用网盘 API。
2. **超算互联网凭据**：
   - SSHFS 挂载模式使用 SSH 私钥；
   - OpenAPI 模式使用超算账号、密码、组织 ID 和根目录。

### 1. 设置网盘访问口令

首次部署时，先复制配置文件并生成随机签名密钥：

```bash
cd /opt/scnet-pan
cp config.example.json config.json
python3 - <<'PY'
import json, secrets
p = "config.json"
with open(p, encoding="utf-8") as f:
    cfg = json.load(f)
cfg["access_code"] = secrets.token_urlsafe(12)
cfg["secret"] = secrets.token_urlsafe(48)
with open(p, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
print("已生成访问口令和签名密钥，请安全保存 config.json")
PY
chmod 600 config.json
systemctl restart scnet-pan
```

然后浏览器打开：

```text
https://你的域名/login
```

在登录框输入 `config.json` 中的 `access_code`。登录成功后会写入有效期 30 天的 HttpOnly Cookie。

如果忘记访问口令，只能在服务器上修改 `config.json` 的 `access_code` 后重启服务；项目没有独立的用户数据库或找回密码页面。

### 2. 配置 SSHFS 挂载（推荐）

如果网盘运行在可以访问超算 SSH 网关的 Linux 服务器上，建议使用 SSHFS 模式。

#### 2.1 安装依赖

```bash
sudo apt update
sudo apt install -y sshfs fuse3
```

#### 2.2 生成 SSH 密钥

```bash
sudo mkdir -p /root/.ssh
sudo ssh-keygen -t ed25519 -f /root/.ssh/scnet_key -C "scnet-pan" -N ""
sudo chmod 600 /root/.ssh/scnet_key
```

#### 2.3 上传公钥

如果超算账号允许使用密码进行首次 SSH 登录，可以执行：

```bash
ssh-copy-id -p 65032 \
  -i /root/.ssh/scnet_key.pub \
  你的超算用户名@zzeshell.scnet.cn
```

如果平台要求在网页控制台管理 SSH 公钥，则打开 `/root/.ssh/scnet_key.pub`，把整行公钥粘贴到超算平台的 SSH 密钥管理页面。

#### 2.4 验证免密登录

```bash
ssh -i /root/.ssh/scnet_key -p 65032 \
  你的超算用户名@zzeshell.scnet.cn
```

能直接进入远程 Shell 即表示密钥配置成功。进入后可用 `pwd`、`ls` 确认个人目录、共享目录和工作目录的真实路径；不同集群或账号的路径可能与示例不同。

#### 2.5 在网页中挂载

使用访问口令登录网盘后，进入“挂载设置”页面：

1. 填写 SSH 主机、端口、用户名和私钥路径；
2. 按需开启“服务启动时自动挂载”；
3. 点击“保存配置”；
4. 点击“一键挂载”，或针对单个目录点击“挂载”。

也可以在服务器命令行执行：

```bash
python3 /opt/scnet-pan/app.py --mount-all
```

挂载成功后返回文件主页即可浏览、上传和下载文件。若主页提示目录未挂载，可点击提示条中的“打开挂载设置”。

### 3. 配置 OpenAPI 模式（可选）

如果不使用 SSHFS，将 `local_root` 留空，并在“挂载设置”下方展开 OpenAPI 账号区域，填写：

- 超算用户名；
- 密码；
- 组织 ID（`org_id`）；
- 文件根目录（`root`）。

这些信息也可以直接写入 `config.json`：

```json
{
  "user": "你的超算用户名",
  "password": "你的超算密码",
  "org_id": "你的组织 ID",
  "root": "你的 E-File 根目录"
}
```

组织 ID、接口地址和根目录以超算互联网 OpenAPI 控制台或平台提供的接入文档为准。

在 SSHFS 本地挂载模式下，OpenAPI 表单可以留空；保存挂载配置时不会强制验证超算 OpenAPI 账号。

### 4. 登录后常用操作

- **浏览文件**：在主页进入目录，点击面包屑返回上级。
- **上传文件**：在当前目录选择文件上传；大文件建议保持页面打开直到上传完成。
- **下载文件**：直接点击下载，或复制签名链接交给 aria2、IDM 等多线程下载器。
- **管理挂载**：进入设置页查看状态、单独挂载/卸载或一键重挂。
- **脚本调用**：可使用 `?token=访问口令` 调用下载和挂载接口，但不要把带 token 的链接公开分享。

### 5. 登录或挂载失败排查

- 网页提示未登录：确认输入的是 `access_code`，而不是超算密码；检查浏览器 Cookie 和反向代理域名。
- 修改配置不生效：执行 `systemctl restart scnet-pan`，并检查 `config.json` 是否为服务实际加载的路径。
- SSH 挂载失败：手动执行 SSH 免密登录命令，检查端口、用户名、私钥权限、远程目录路径和 `sshfs` 是否安装。
- 查看服务日志：

```bash
journalctl -u scnet-pan -n 200 --no-pager
```

## 配置说明

配置文件默认路径为 `/root/scnet-pan/config.json`，也可以通过环境变量指定：

```bash
SCNET_PAN_CONF=/path/to/config.json python3 app.py
```

示例：

```json
{
  "base": "https://www.scnet.cn",
  "user": "",
  "password": "",
  "org_id": "",
  "root": "",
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
| `access_code` | 网盘网页登录访问口令，也可通过 `?token=` 供脚本调用。 |
| `secret` | 登录 Cookie 和签名链接使用的密钥，建议使用随机长字符串。 |
| `user` / `password` | OpenAPI 模式使用的超算账号和密码；SSHFS 模式可留空。 |
| `org_id` / `root` | OpenAPI 模式的组织 ID 和 E-File 根目录；以平台接入信息为准。 |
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
