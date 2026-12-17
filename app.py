#!/usr/bin/env python3
"""
scnet-pan —— 超算互联网 500G 只读网盘
把 scnet.cn E-File OpenAPI 的 list / download 包装成网页网盘：
浏览目录、在线预览、下载、文件夹打包、签名直链(支持 aria2 多线程)。

零依赖：只用 Python 标准库。
"""
import os
import sys
import json
import time
import hmac
import hashlib
import mimetypes
import threading
import posixpath
import re
import socket
import subprocess
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from email.utils import formatdate

CONF_PATH = os.environ.get("SCNET_PAN_CONF", "/root/scnet-pan/config.json")
CHUNK = 256 * 1024
# memstack-download-io-tuning
DOWNLOAD_CHUNK = 1024 * 1024
DOWNLOAD_SNDBUF = 4 * 1024 * 1024
UA = "Mozilla/5.0 (compatible; scnet-pan/1.0)"

with open(CONF_PATH, "r", encoding="utf-8") as f:
    CONF = json.load(f)

BASE = CONF.get("base", "https://www.scnet.cn").rstrip("/")
USERNAME = CONF.get("user", "")
PASSWORD = CONF.get("password", "")
ORG_ID = CONF.get("org_id", "")
ROOT = CONF.get("root", "")          # 空 = 用平台返回的家目录
LOCAL_ROOT = (CONF.get("local_root") or "").rstrip("/")   # 非空 = 直接读本地挂载目录，不走 OpenAPI
ACCESS_CODE = CONF.get("access_code", "")
SECRET = (CONF.get("secret") or ACCESS_CODE or "scnet-pan").encode()

# SSHFS 挂载管理。默认只允许维护 mount_root 下面的一级/多级挂载点。
MOUNT_ROOT = os.path.realpath(CONF.get("mount_root") or "/mnt/scnet")
AUTO_MOUNT = bool(CONF.get("auto_mount", True))
SSH_HOST = str(CONF.get("ssh_host", "")).strip()
SSH_PORT = int(CONF.get("ssh_port") or 65032)
SSH_USER = str(CONF.get("ssh_user", "")).strip()
SSH_KEY = str(CONF.get("ssh_key", "")).strip()
MOUNT_DEFS = CONF.get("mounts") or []
MOUNT_LOCK = threading.RLock()


# ---------------- 日志 ----------------
def log(msg):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# ---------------- scnet 客户端 ----------------
class ScNet:
    """负责 token 获取 / 自动刷新 / 发请求"""

    def __init__(self):
        self.token = None
        self.region = None
        self.lock = threading.Lock()
        self.last_login = 0

    def login(self):
        """POST /ac/openapi/v2/tokens，header 带 user/password/orgid"""
        req = urllib.request.Request(
            BASE + "/ac/openapi/v2/tokens",
            data=b"{}",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "user": USERNAME,
                "password": PASSWORD,
                "orgid": ORG_ID,
            },
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
        if str(body.get("code")) != "0":
            raise RuntimeError(f"登录失败: {body.get('msg')} (code={body.get('code')})")
        regions = body.get("data") or []
        if not regions:
            raise RuntimeError("登录成功但没有返回任何区域 token")
        # 优先平台区域（clusterId=0 / clusterName=ac / 名字里带 ac）
        pick = None
        for it in regions:
            name = str(it.get("clusterName", "")).lower()
            cid = str(it.get("clusterId", ""))
            if cid == "0" or name == "ac":
                pick = it
                break
        pick = pick or regions[0]
        self.token = pick.get("token")
        self.region = f"{pick.get('clusterName')}/{pick.get('clusterId')}"
        self.last_login = time.time()
        log(f"登录成功，区域 {self.region}，共 {len(regions)} 个区域")
        return regions

    def ensure(self):
        with self.lock:
            if not self.token:
                self.login()
            return self.token

    def call(self, path, params=None, headers=None, stream=False):
        """调 efile 接口；token 过期(10008)自动重登一次"""
        for attempt in range(2):
            tok = self.ensure()
            url = BASE + "/efile/openapi/v2/" + path.lstrip("/")
            if params:
                url += "?" + urllib.parse.urlencode(params)
            hh = {"token": tok, "Content-Type": "application/json", "User-Agent": UA}
            if headers:
                hh.update(headers)
            req = urllib.request.Request(url, headers=hh, method="GET")
            resp = urllib.request.urlopen(req, timeout=60)
            if stream:
                return resp, url
            raw = resp.read()
            resp.close()
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                return raw, url
            if str(body.get("code")) == "10008":       # token 过期
                log("token 过期，重新登录")
                with self.lock:
                    self.token = None
                continue
            return body, url
        raise RuntimeError("token 刷新后仍然失败")


SC = ScNet()

HOME = ROOT            # 家目录：先看配置，否则第一次 list 时从平台返回里学出来


def save_and_reload(user, pwd, orgid, root):
    """网页填入的凭据：写盘 + 立即重登，返回 (ok, msg, extra)"""
    global CONF, USERNAME, PASSWORD, ORG_ID, ROOT, HOME

    pwd = pwd.strip() or PASSWORD          # 密码留空 = 保持不变
    if not user.strip() or not pwd:
        return False, "账号或密码为空", {}
    USERNAME, PASSWORD, ORG_ID, ROOT = user.strip(), pwd, orgid.strip(), root.strip()
    CONF.update({"user": USERNAME, "password": PASSWORD, "org_id": ORG_ID, "root": ROOT})
    tmp = CONF_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(CONF, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONF_PATH)

    with SC.lock:
        SC.token = None
        SC.region = None
    HOME = ROOT

    try:
        regions = SC.login()
    except Exception as e:
        return False, str(e), {}

    home, cnt = "", 0
    try:
        body, _ = SC.call("file/list", {"limit": 1, "start": 0})
        d = body.get("data") or {}
        home = d.get("path") or ""
        cnt = d.get("total", 0) or len(d.get("content") or d.get("list") or [])
        if home:
            HOME = home
    except Exception as e:
        log(f"取家目录失败：{e}")

    names = [f"{r.get('clusterName')}/{r.get('clusterId')}" for r in regions]
    return True, "登录成功", {"region": SC.region, "home": home, "regions": names}


# ---------------- SSHFS 挂载管理 ----------------
def _write_config():
    tmp = CONF_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(CONF, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONF_PATH)


def detect_sshfs_mounts():
    """从 /proc/mounts 发现当前位于 MOUNT_ROOT 下的 SSHFS 挂载。"""
    found = []
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                source, target, fstype = parts[0], parts[1], parts[2]
                if fstype != "fuse.sshfs" or not target.startswith(MOUNT_ROOT + "/"):
                    continue
                remote = source
                if ":" in source:
                    _, remote_path = source.rsplit(":", 1)
                    remote = remote_path
                found.append({
                    "name": os.path.basename(target.rstrip("/")) or target,
                    "remote": remote,
                    "target": target,
                })
    except OSError:
        pass
    return found


if not MOUNT_DEFS:
    MOUNT_DEFS = detect_sshfs_mounts()


def valid_mount_name(name):
    return bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(name or "")))


def safe_mount_target(target):
    """挂载点只允许在 MOUNT_ROOT 内，且不能直接操作 MOUNT_ROOT。"""
    if not target:
        return None
    target = os.path.realpath(os.path.abspath(str(target)))
    if target == MOUNT_ROOT or not target.startswith(MOUNT_ROOT + "/"):
        return None
    return target


def normalize_mount(item):
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    remote = str(item.get("remote") or "").strip()
    target = safe_mount_target(item.get("target") or "")
    if not valid_mount_name(name) or not remote or not target:
        return None
    return {"name": name, "remote": remote, "target": target}


def mount_defs():
    result = []
    for item in MOUNT_DEFS:
        n = normalize_mount(item)
        if n:
            result.append(n)
    return result


def _mount_source_map():
    result = {}
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                p = line.split()
                if len(p) >= 3:
                    result[os.path.normpath(p[1])] = {"source": p[0], "fstype": p[2]}
    except OSError:
        pass
    return result


def mount_statuses():
    sources = _mount_source_map()
    items = []
    for m in mount_defs():
        target = m["target"]
        info = sources.get(os.path.normpath(target), {})
        mounted = os.path.ismount(target) or info.get("fstype", "").startswith("fuse.")
        items.append({
            **m,
            "mounted": bool(mounted),
            "source": info.get("source", ""),
            "fstype": info.get("fstype", ""),
        })
    return items


def mount_public_config():
    return {
        "host": SSH_HOST,
        "port": SSH_PORT,
        "user": SSH_USER,
        "key": SSH_KEY,
        "key_exists": bool(SSH_KEY and os.path.exists(SSH_KEY)),
        "auto_mount": AUTO_MOUNT,
        "mount_root": MOUNT_ROOT,
        "local_root": LOCAL_ROOT,
    }


def mount_state():
    return {"config": mount_public_config(), "mounts": mount_statuses()}


def _run_mount_cmd(cmd, timeout=90):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        text = ((p.stdout or "") + (p.stderr or "")).strip()
        return p.returncode, text[-1200:]
    except subprocess.TimeoutExpired:
        return 124, "命令超时（90 秒），请检查超算网络、SSH 端口或密钥"
    except FileNotFoundError as e:
        return 127, f"缺少系统命令：{e.filename}"
    except Exception as e:
        return 1, str(e)


def mount_one(m):
    target = m["target"]
    if os.path.ismount(target):
        return {"name": m["name"], "ok": True, "mounted": True, "msg": "已经挂载"}

    missing = []
    if not SSH_HOST:
        missing.append("SSH 主机")
    if not SSH_USER:
        missing.append("SSH 用户")
    if not m.get("remote"):
        missing.append("远端目录")
    if SSH_KEY and not os.path.exists(SSH_KEY):
        missing.append("SSH 密钥文件")
    if missing:
        return {"name": m["name"], "ok": False, "msg": "缺少配置：" + "、".join(missing)}

    try:
        os.makedirs(target, exist_ok=True)
    except OSError as e:
        return {"name": m["name"], "ok": False, "msg": f"创建挂载点失败：{e}"}

    cmd = [
        "sshfs",
        f"{SSH_USER}@{SSH_HOST}:{m['remote']}",
        target,
        "-p", str(SSH_PORT),
        "-o", f"IdentityFile={SSH_KEY}",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "reconnect",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "ConnectTimeout=15",
        "-o", "uid=0,gid=0",
    ]
    code, out = _run_mount_cmd(cmd)
    if code != 0:
        return {"name": m["name"], "ok": False, "msg": out or f"sshfs 退出码 {code}"}

    for _ in range(20):
        if os.path.ismount(target):
            return {"name": m["name"], "ok": True, "mounted": True, "msg": "挂载成功"}
        time.sleep(0.5)
    return {"name": m["name"], "ok": False, "msg": out or "挂载命令已结束，但挂载点未生效"}


def unmount_one(m):
    target = m["target"]
    if not os.path.ismount(target):
        return {"name": m["name"], "ok": True, "mounted": False, "msg": "未挂载"}

    code, out = _run_mount_cmd(["fusermount3", "-u", "-z", target], timeout=30)
    if os.path.ismount(target):
        code2, out2 = _run_mount_cmd(["umount", "-l", target], timeout=30)
        if os.path.ismount(target):
            return {"name": m["name"], "ok": False, "msg": (out or out2 or "卸载失败")}
    return {"name": m["name"], "ok": True, "mounted": False, "msg": "已卸载"}


def run_mount_action(action, name=None):
    with MOUNT_LOCK:
        defs = mount_defs()
        if name:
            if not valid_mount_name(name):
                return {"ok": False, "msg": "挂载名称非法"}
            selected = [m for m in defs if m["name"] == name]
            if not selected:
                return {"ok": False, "msg": "挂载项不存在"}
        else:
            selected = defs

        if not selected:
            return {"ok": False, "msg": "没有可操作的挂载项"}

        if action == "connect":
            results = [mount_one(m) for m in selected]
        elif action == "disconnect":
            results = [unmount_one(m) for m in selected]
        else:
            return {"ok": False, "msg": "未知操作"}

        ok = all(r.get("ok") for r in results)
        return {"ok": ok, "results": results, "mounts": mount_statuses()}


def save_mount_config(body):
    global SSH_HOST, SSH_PORT, SSH_USER, SSH_KEY, AUTO_MOUNT, MOUNT_DEFS, MOUNT_ROOT

    host = str(body.get("host", SSH_HOST)).strip()
    user = str(body.get("user", SSH_USER)).strip()
    key = str(body.get("key", SSH_KEY)).strip()
    if host and not re.fullmatch(r"[A-Za-z0-9_.-]{1,253}", host):
        return {"ok": False, "msg": "SSH 主机格式不正确"}
    if user and not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", user):
        return {"ok": False, "msg": "SSH 用户名格式不正确"}
    if key and not key.startswith("/"):
        return {"ok": False, "msg": "密钥路径必须是绝对路径"}

    try:
        port = int(body.get("port", SSH_PORT))
        if not 1 <= port <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        return {"ok": False, "msg": "端口必须是 1-65535 的数字"}

    SSH_HOST, SSH_PORT, SSH_USER, SSH_KEY = host, port, user, key
    if "auto_mount" in body:
        AUTO_MOUNT = bool(body.get("auto_mount"))

    if isinstance(body.get("mounts"), list):
        normalized = []
        for item in body["mounts"]:
            n = normalize_mount(item)
            if not n:
                return {"ok": False, "msg": "挂载目录配置非法，目标必须位于 " + MOUNT_ROOT}
            normalized.append(n)
        MOUNT_DEFS = normalized

    CONF.update({
        "ssh_host": SSH_HOST,
        "ssh_port": SSH_PORT,
        "ssh_user": SSH_USER,
        "ssh_key": SSH_KEY,
        "auto_mount": AUTO_MOUNT,
        "mount_root": MOUNT_ROOT,
        "mounts": MOUNT_DEFS,
    })
    try:
        _write_config()
    except OSError as e:
        return {"ok": False, "msg": f"写入配置失败：{e}"}
    return {"ok": True, "msg": "挂载配置已保存", **mount_state()}


def auto_mount_worker():
    time.sleep(3)
    if not (AUTO_MOUNT and LOCAL_ROOT):
        return
    try:
        with MOUNT_LOCK:
            for m in mount_defs():
                if not os.path.ismount(m["target"]):
                    r = mount_one(m)
                    log(f"自动挂载 {m['name']}: {'成功' if r.get('ok') else r.get('msg')}")
    except Exception as e:
        log(f"自动挂载异常：{e}")


def abs_path(p):
    """规范化路径；本地模式下强制约束在 LOCAL_ROOT 内，防目录穿越"""
    base = LOCAL_ROOT or HOME or ""
    if not p:
        return base
    if not p.startswith("/"):
        p = posixpath.join(base, p) if base else "/" + p
    p = posixpath.normpath(p)
    if LOCAL_ROOT:
        if p != LOCAL_ROOT and not p.startswith(LOCAL_ROOT + "/"):
            return LOCAL_ROOT
    return p

def human_mtime(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except Exception:
        return ""


def human(n):
    try:
        n = float(n)
    except Exception:
        return "-"
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024


def sign(path, ttl=86400):
    exp = int(time.time()) + ttl
    m = hmac.new(SECRET, f"{path}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return exp, m


def verify(path, exp, sig):
    try:
        if int(exp) < int(time.time()):
            return False
    except Exception:
        return False
    want = hmac.new(SECRET, f"{path}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(want, sig or "")


# ---------------- HTTP 处理 ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = "scnet-pan"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log(f"{self.address_string()} {fmt % args}")

    # ---- 认证 ----
    def authed(self):
        # 口令 token（给脚本/程序用）：?token= 或 X-Token 头
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            tk = (q.get("token") or [""])[0] or self.headers.get("X-Token", "")
        except Exception:
            tk = ""
        if tk and ACCESS_CODE and hmac.compare_digest(str(tk), str(ACCESS_CODE)):
            return True
        ck = self.headers.get("Cookie", "")
        for part in ck.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == "scnet_pan":
                    want = hmac.new(SECRET, b"session", hashlib.sha256).hexdigest()[:24]
                    return hmac.compare_digest(v, want)
        return False

    def need_auth(self):
        self.send_response(302)
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---- 路由 ----
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        p = u.path

        if p == "/healthz":
            return self.j({"ok": True, "mode": "local" if LOCAL_ROOT else "api",
                           "root": LOCAL_ROOT or HOME, "token": bool(SC.token),
                           "mounted": bool(LOCAL_ROOT and os.path.isdir(LOCAL_ROOT))})

        # 签名直链不需要 cookie（给 aria2 / IDM / 外部分享）
        if p == "/s":
            path = q.get("path", [""])[0]
            exp = q.get("exp", ["0"])[0]
            sig = q.get("sig", [""])[0]
            if not verify(path, exp, sig):
                return self.text("链接无效或已过期", 403)
            return self.proxy_download(path, inline=False)

        if p == "/login":
            k = q.get("k", [""])[0]
            if k and ACCESS_CODE and hmac.compare_digest(k, ACCESS_CODE):
                # 带口令的直达链接：?k=口令&to=/setup
                to = q.get("to", ["/"])[0]
                if not to.startswith("/") or to.startswith("//"):
                    to = "/"
                want = hmac.new(SECRET, b"session", hashlib.sha256).hexdigest()[:24]
                self.send_response(302)
                self.send_header("Set-Cookie",
                                 f"scnet_pan={want}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax")
                self.send_header("Location", to)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self.login_page()
        if not self.authed():
            return self.need_auth()

        if p == "/":
            return self.page()
        if p == "/setup":
            return self.setup_page()
        if p == "/api/ls":
            return self.api_ls(q.get("path", [""])[0])
        if p == "/dl":
            return self.proxy_download(q.get("path", [""])[0], inline=False)
        if p == "/raw":
            return self.proxy_download(q.get("path", [""])[0], inline=True)
        if p == "/api/link":
            path = abs_path(q.get("path", [""])[0])
            exp, sig = sign(path, 86400)
            link = f"/s?path={urllib.parse.quote(path)}&exp={exp}&sig={sig}"
            return self.j({"link": link, "abs": self.base_url() + link})
        if p == "/api/mounts":
            return self.j({"ok": True, **mount_state()})
        return self.text("404", 404)

    # ---- 写操作 ----
    def _wpath(self, p):
        """写操作路径校验：必须落在 LOCAL_ROOT 内，且不能是根本身"""
        if not LOCAL_ROOT:
            return None
        t = abs_path(p)
        if not t or t.rstrip("/") == LOCAL_ROOT:
            return None
        if not t.startswith(LOCAL_ROOT + "/"):
            return None
        return t

    def api_upload(self, u):
        import shutil
        q = urllib.parse.parse_qs(u.query)
        d = q.get("path", [""])[0]
        name = os.path.basename(q.get("name", [""])[0].replace("\\", "/"))
        if not name or name in (".", ".."):
            return self.j({"ok": False, "msg": "文件名非法"}, 400)
        target = self._wpath(posixpath.join(abs_path(d), name))
        if not target:
            return self.j({"ok": False, "msg": "目标路径不可写"}, 403)

        size = int(self.headers.get("Content-Length") or 0)
        written = 0
        try:
            with open(target, "wb") as f:
                while True:
                    chunk = self.rfile.read(min(CHUNK, size - written) if size else CHUNK)
                    if not chunk:
                        break
                    f.write(chunk)
                    written += len(chunk)
                    if size and written >= size:
                        break
        except OSError as e:
            log(f"上传失败 {target}: {e}")
            return self.j({"ok": False, "msg": f"写入失败: {e}"}, 500)
        log(f"上传完成 {name} {human(written)}")
        return self.j({"ok": True, "path": target, "size": written})

    def api_mkdir(self, body):
        name = str(body.get("name", "")).strip()
        if not name or name in (".", "..") or "/" in name:
            return self.j({"ok": False, "msg": "名称非法"}, 400)
        target = self._wpath(posixpath.join(abs_path(str(body.get("path", "") or "")), name))
        if not target:
            return self.j({"ok": False, "msg": "路径不可写"}, 403)
        try:
            os.makedirs(target, exist_ok=False)
        except FileExistsError:
            return self.j({"ok": False, "msg": "同名文件夹已存在"})
        except OSError as e:
            return self.j({"ok": False, "msg": f"创建失败: {e}"}, 500)
        return self.j({"ok": True, "path": target})

    def api_rm(self, body):
        import shutil
        target = self._wpath(str(body.get("path", "") or ""))
        if not target:
            return self.j({"ok": False, "msg": "路径不可删"}, 403)
        try:
            if os.path.isdir(target):
                shutil.rmtree(target)
            else:
                os.unlink(target)
        except OSError as e:
            return self.j({"ok": False, "msg": f"删除失败: {e}"}, 500)
        log(f"已删除 {target}")
        return self.j({"ok": True})

    def api_rename(self, body):
        old = self._wpath(str(body.get("path", "") or ""))
        name = str(body.get("name", "")).strip()
        if not name or name in (".", "..") or "/" in name:
            return self.j({"ok": False, "msg": "名称非法"}, 400)
        if not old:
            return self.j({"ok": False, "msg": "路径不可写"}, 403)
        new = self._wpath(posixpath.join(posixpath.dirname(old), name))
        if not new:
            return self.j({"ok": False, "msg": "目标路径不可写"}, 403)
        if os.path.exists(new):
            return self.j({"ok": False, "msg": "同名文件已存在"})
        try:
            os.rename(old, new)
        except OSError as e:
            return self.j({"ok": False, "msg": f"重命名失败: {e}"}, 500)
        return self.j({"ok": True, "path": new})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)

        if u.path == "/api/upload":
            if not self.authed():
                return self.j({"ok": False, "msg": "未登录"}, 403)
            return self.api_upload(u)

        if u.path in ("/api/mkdir", "/api/rm", "/api/rename"):
            if not self.authed():
                return self.j({"ok": False, "msg": "未登录"}, 403)
            n = int(self.headers.get("Content-Length", "0") or 0)
            try:
                body = json.loads(self.rfile.read(min(n, 65536)).decode("utf-8", "replace") or "{}")
            except Exception:
                return self.j({"ok": False, "msg": "参数格式错误"}, 400)
            if u.path == "/api/mkdir":
                return self.api_mkdir(body)
            if u.path == "/api/rm":
                return self.api_rm(body)
            return self.api_rename(body)

        if u.path in ("/api/mounts/action", "/api/mounts/config"):
            if not self.authed():
                return self.j({"ok": False, "msg": "未登录"}, 403)
            n = int(self.headers.get("Content-Length", "0") or 0)
            try:
                body = json.loads(self.rfile.read(min(n, 65536)).decode("utf-8", "replace") or "{}")
            except Exception:
                return self.j({"ok": False, "msg": "JSON 格式错误"}, 400)
            if u.path == "/api/mounts/config":
                return self.j(save_mount_config(body))
            action = str(body.get("action", ""))
            name = body.get("name")
            return self.j(run_mount_action(action, str(name) if name else None))

        if u.path == "/setup":
            if not self.authed():
                return self.j({"ok": False, "msg": "未登录"}, 403)
            n = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(min(n, 65536)).decode("utf-8", "replace")
            ctype = self.headers.get("Content-Type", "")
            if "json" in ctype:
                try:
                    f = json.loads(raw)
                except Exception:
                    return self.j({"ok": False, "msg": "JSON 格式错误"}, 400)
            else:
                f = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
            if not str(f.get("user", "")).strip() and LOCAL_ROOT:
                log("本地挂载模式：未填写 OpenAPI 账号，跳过在线登录验证")
                return self.j({
                    "ok": True,
                    "skipped": True,
                    "msg": "当前使用本地挂载模式，无需 OpenAPI 账号",
                })
            ok, msg, extra = save_and_reload(
                str(f.get("user", "")), str(f.get("password", "")),
                str(f.get("org_id", "")), str(f.get("root", "")),
            )
            log(f"网页更新凭据：{'成功' if ok else '失败'} {msg}")
            return self.j({"ok": ok, "msg": msg, **extra})
        if u.path != "/login":
            return self.text("404", 404)
        n = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(n).decode("utf-8", "replace")
        code = urllib.parse.parse_qs(body).get("code", [""])[0]
        if ACCESS_CODE and hmac.compare_digest(code, ACCESS_CODE):
            want = hmac.new(SECRET, b"session", hashlib.sha256).hexdigest()[:24]
            self.send_response(302)
            self.send_header("Set-Cookie", f"scnet_pan={want}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax")
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(302)
            self.send_header("Location", "/login?e=1")
            self.send_header("Content-Length", "0")
            self.end_headers()

    # ---- 工具 ----
    def base_url(self):
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host", "")
        proto = self.headers.get("X-Forwarded-Proto", "http")
        return f"{proto}://{host}"

    def j(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def text(self, s, status=200):
        data = s.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ---- 目录列表 ----
    def api_ls(self, path):
        global HOME
        try:
            target = abs_path(path)

            if LOCAL_ROOT:                      # 本地挂载模式
                if not os.path.isdir(target):
                    return self.j({"error": "目录不存在", "path": target}, 404)
                items = []
                with os.scandir(target) as it:
                    for e in it:
                        try:
                            st = e.stat(follow_symlinks=False)
                            d = e.is_dir(follow_symlinks=False)
                        except OSError:
                            continue
                        items.append({
                            "name": e.name,
                            "path": posixpath.join(target, e.name),
                            "dir": d,
                            "size": 0 if d else st.st_size,
                            "size_h": "-" if d else human(st.st_size),
                            "mtime": human_mtime(st.st_mtime),
                            "perm": "",
                        })
                items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
                parent = None if target.rstrip("/") == LOCAL_ROOT else posixpath.dirname(target)
                return self.j({"path": target, "parent": parent, "items": items,
                               "total": len(items), "home": LOCAL_ROOT})

            params = {"limit": 1000, "start": 0, "order": "asc", "orderBy": "name"}
            if target:                       # 空则不传 path，让平台返回家目录
                params["path"] = target
            body, _ = SC.call("file/list", params)
            if not isinstance(body, dict):
                return self.j({"error": "接口返回异常", "raw": str(body)[:300]})
            if str(body.get("code")) != "0":
                return self.j({"error": body.get("msg"), "code": body.get("code")})
            d = body.get("data") or {}
            # 第一次调用时学出家目录
            if not HOME and d.get("path"):
                HOME = d["path"]
                log(f"识别到家目录 {HOME}")
            items = []
            for it in (d.get("fileList") or []):
                items.append({
                    "name": it.get("name"),
                    "path": it.get("path"),
                    "dir": bool(it.get("isDirectory")),
                    "size": it.get("size") or 0,
                    "size_h": "-" if it.get("isDirectory") else human(it.get("size")),
                    "mtime": it.get("lastModifiedTime") or "",
                    "perm": it.get("permission") or "",
                })
            items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
            target = d.get("path") or target
            if not target or (HOME and target.rstrip("/") == HOME.rstrip("/")):
                parent = None
            else:
                parent = posixpath.dirname(target.rstrip("/")) or None
            return self.j({
                "path": target,
                "parent": parent,
                "items": items,
                "total": d.get("total") or len(items),
                "home": HOME,
            })
        except Exception as e:
            log(f"ls 失败 {path}: {e}")
            return self.j({"error": str(e)}, 500)

    # ---- 下载代理（透传 Range，流式转发）----
    def _tune_download_socket(self):
        # 大文件长连接：减少系统调用，并允许内核缓冲更多在途数据。
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, DOWNLOAD_SNDBUF)
        except OSError:
            pass

    def proxy_download(self, path, inline=False):
        if not path:
            return self.text("缺少 path", 400)
        target = abs_path(path)
        if LOCAL_ROOT:
            return self.local_send(target, inline)
        rng = self.headers.get("Range")
        extra = {}
        if rng:
            extra["Range"] = rng
        try:
            resp, url = SC.call("file/download", {"path": target},
                                headers=extra or None, stream=True)
        except Exception as e:
            log(f"下载失败 {target}: {e}")
            return self.text(f"下载失败: {e}", 502)

        status = resp.getcode()
        name = posixpath.basename(target.rstrip("/")) or "download"
        ctype = resp.headers.get("Content-Type")
        if not ctype or ctype == "application/octet-stream":
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            if target.rstrip("/").endswith("/") or ctype == "application/octet-stream":
                pass
        # 目录下载 API 返回 zip 流
        if "zip" in (resp.headers.get("Content-Type") or "") or \
           (not mimetypes.guess_type(name)[0] and status == 200):
            if name and "." not in name:
                name += ".zip"
                ctype = "application/zip"

        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for h in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
            v = resp.headers.get(h)
            if v:
                self.send_header(h, v)
        if not resp.headers.get("Accept-Ranges"):
            self.send_header("Accept-Ranges", "bytes")
        q = urllib.parse.quote(name)
        disp = "inline" if inline else "attachment"
        self.send_header("Content-Disposition",
                         f"{disp}; filename=\"{name}\"; filename*=UTF-8''{q}")
        # memstack-edge-cache: authorized download URLs are cacheable by EdgeOne.
        _cache_ext = os.path.splitext(name)[1].lower()
        _cache_smax = 604800 if _cache_ext in {
            ".iso", ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz",
            ".mp4", ".mkv", ".bin"
        } else 3600
        self.send_header(
            "Cache-Control",
            f"public, max-age=3600, s-maxage={_cache_smax}"
        )
        self.send_header("Vary", "Accept-Encoding")
        self.end_headers()
        self._tune_download_socket()

        try:
            while True:
                chunk = resp.read(DOWNLOAD_CHUNK)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            log(f"客户端中断 {name}")
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ---- 本地文件发送（挂载模式）----
    def local_send(self, target, inline=False):
        import zipfile, tempfile
        if not os.path.exists(target):
            return self.text("文件不存在", 404)

        if os.path.isdir(target):
            name = os.path.basename(target.rstrip("/")) or "home"
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip", dir="/tmp")
            tmp.close()
            try:
                base = os.path.dirname(target.rstrip("/"))
                with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED,
                                     allowZip64=True, compresslevel=1) as z:
                    for root, dirs, files in os.walk(target):
                        for fn in files:
                            fp = os.path.join(root, fn)
                            try:
                                if os.path.islink(fp):
                                    continue
                                z.write(fp, os.path.relpath(fp, base))
                            except OSError:
                                continue
                data = tmp.name
                self._stream_file(data, name + ".zip", "application/zip", inline=False)
            finally:
                try:
                    os.unlink(tmp.name)
                except OSError:
                    pass
            return

        name = os.path.basename(target)
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        self._stream_file(target, name, ctype, inline)

    def _stream_file(self, fpath, name, ctype, inline):
        # memstack-etag-validation
        st = os.stat(fpath)
        size = st.st_size
        etag = f'"{st.st_size:x}-{int(st.st_mtime):x}"'
        _cache_ext = os.path.splitext(name)[1].lower()
        _cache_smax = 604800 if _cache_ext in {
            ".iso", ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz",
            ".mp4", ".mkv", ".bin"
        } else 3600
        cache_control = f"public, max-age=3600, s-maxage={_cache_smax}"
        _inm = self.headers.get("If-None-Match", "")
        if _inm and any(x.strip() == etag for x in _inm.split(",")):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", formatdate(st.st_mtime, usegmt=True))
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            return
        rng = self.headers.get("Range")
        start, end, status = 0, max(0, size - 1), 200
        if rng and rng.startswith("bytes="):
            part = rng[6:].split(",")[0].strip()
            a, _, b = part.partition("-")
            try:
                if a == "":
                    start = max(0, size - int(b)); end = size - 1
                else:
                    start = int(a)
                    end = int(b) if b.strip() else size - 1
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206
            except ValueError:
                start, end, status = 0, max(0, size - 1), 200

        length = (end - start + 1) if size else 0
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        q = urllib.parse.quote(name)
        disp = "inline" if inline else "attachment"
        self.send_header("Content-Disposition",
                         f"{disp}; filename=\"{name}\"; filename*=UTF-8''{q}")
        self.send_header("Last-Modified", formatdate(st.st_mtime, usegmt=True))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Vary", "Accept-Encoding")
        self.end_headers()
        self._tune_download_socket()
        try:
            with open(fpath, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(DOWNLOAD_CHUNK, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            log(f"客户端中断 {name}")

    # ---- 页面 ----
    def login_page(self):
        e = "口令错误" if "e=1" in self.path else ""
        html = LOGIN_HTML.replace("{{ERR}}", e)
        data = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def setup_page(self):
        from html import escape
        mount_json = json.dumps(mount_state(), ensure_ascii=False).replace("<", "\\u003c")
        api_open = "" if LOCAL_ROOT else "open"
        html = SETUP_HTML \
            .replace("{{USER}}", escape(USERNAME or "")) \
            .replace("{{ORG}}", escape(ORG_ID or "")) \
            .replace("{{ROOT}}", escape(ROOT or "")) \
            .replace("{{API_OPEN}}", api_open) \
            .replace("{{MOUNT_JSON}}", mount_json) \
            .replace("{{STATE}}", escape("已登录 · " + SC.region if SC.token else ("本地挂载模式" if LOCAL_ROOT else "未登录")))
        data = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def page(self):
        data = INDEX_HTML.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


SETUP_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>网盘设置 · 超算互联网</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
:root{
  --bg:#f4f6fb;--panel:#fff;--panel-2:#f8fafc;--line:#e5e9f2;--txt:#172033;
  --dim:#73809a;--acc:#3569e8;--acc-soft:#eaf0ff;--ok:#168a52;--ok-bg:#e9f8f0;
  --bad:#d84646;--bad-bg:#fff0f0;--warn:#9a6700;--warn-bg:#fff7df;--shadow:0 14px 40px rgba(31,45,80,.10)
}
@media (prefers-color-scheme:dark){
  :root{--bg:#0d1119;--panel:#151b27;--panel-2:#101620;--line:#263044;--txt:#e9eefb;
  --dim:#93a0b8;--acc:#6b93ff;--acc-soft:#1b2945;--ok:#55d69a;--ok-bg:#10281e;
  --bad:#ff8585;--bad-bg:#2d1719;--warn:#e6c36a;--warn-bg:#2b2412;--shadow:0 18px 44px rgba(0,0,0,.35)}
}
body{margin:0;background:radial-gradient(1200px 500px at 50% -180px,var(--acc-soft),transparent 70%),var(--bg);color:var(--txt);
font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",system-ui,sans-serif}
.wrap{width:min(94vw,780px);margin:0 auto;padding:max(22px,env(safe-area-inset-top)) 0 42px}
.top{display:flex;align-items:center;gap:13px;margin-bottom:16px}
.back{width:38px;height:38px;border-radius:12px;border:1px solid var(--line);background:var(--panel);
color:var(--txt);display:grid;place-items:center;text-decoration:none;font-size:20px;flex:0 0 auto}
.top h1{font-size:20px;line-height:1.2;margin:0;font-weight:750;letter-spacing:-.02em}
.top p{margin:3px 0 0;color:var(--dim);font-size:12.5px}
.badge{margin-left:auto;border:1px solid var(--line);background:var(--panel);color:var(--dim);
border-radius:999px;padding:6px 11px;font-size:12px;white-space:nowrap}
.badge.local{color:var(--ok);background:var(--ok-bg);border-color:transparent}
.card{background:var(--panel);border:1px solid var(--line);border-radius:20px;padding:18px;
box-shadow:var(--shadow);margin:14px 0}
.card summary{cursor:pointer;font-weight:700;font-size:15px;list-style:none;display:flex;align-items:center;gap:9px}
.card summary::-webkit-details-marker{display:none}
.card summary::after{content:"›";margin-left:auto;color:var(--dim);font-size:22px;transition:transform .2s}
details[open].card summary::after{transform:rotate(90deg)}
.card h2{font-size:15px;margin:0 0 5px;font-weight:750}
.desc{color:var(--dim);font-size:12.5px;margin:0 0 15px}
.mount-list{display:grid;gap:9px;margin:14px 0}
.mount{display:flex;align-items:center;gap:12px;padding:13px;border:1px solid var(--line);
background:var(--panel-2);border-radius:15px}
.dot{width:10px;height:10px;border-radius:50%;background:#aab4c7;flex:0 0 auto;box-shadow:0 0 0 4px color-mix(in srgb,currentColor 12%,transparent)}
.mount.on .dot{background:var(--ok);color:var(--ok)}
.mount.off .dot{background:#aab4c7;color:#aab4c7}
.mount .meta{min-width:0;flex:1}
.mount .name{font-weight:700;font-size:13.5px;display:flex;gap:8px;align-items:center}
.mount .path{color:var(--dim);font-size:11.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.mini{border:1px solid var(--line);background:var(--panel);color:var(--txt);border-radius:10px;
padding:8px 11px;font-size:12.5px;cursor:pointer;min-height:34px}
.mini.primary{color:#fff;background:var(--acc);border-color:var(--acc)}
.mini:disabled,button:disabled{opacity:.55;cursor:wait}
.actions{display:flex;gap:9px;flex-wrap:wrap;margin-top:12px}
.actions button{flex:1 1 140px;min-height:42px;border-radius:13px;font-weight:700;font-size:13.5px;cursor:pointer;border:1px solid var(--line)}
.primary{background:var(--acc);border-color:var(--acc);color:#fff}
.ghost{background:var(--panel-2);color:var(--txt)}
.msg{margin-top:12px;border-radius:13px;padding:0 12px;font-size:12.5px;color:var(--dim);
background:var(--panel-2);max-height:0;overflow:hidden;opacity:0;transition:.2s}
.msg.show{padding:10px 12px;max-height:240px;opacity:1}
.msg.ok{background:var(--ok-bg);color:var(--ok)}
.msg.bad{background:var(--bad-bg);color:var(--bad)}
.msg.info{background:var(--acc-soft);color:var(--acc)}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:16px}
.field{display:flex;flex-direction:column;gap:6px;min-width:0}
.field.full{grid-column:1/-1}
.field label,.flabel{font-size:12px;color:var(--dim);font-weight:650}
input{width:100%;padding:11px 12px;border-radius:12px;border:1px solid var(--line);background:var(--panel-2);
color:var(--txt);font-size:14px;outline:none;min-height:42px}
input:focus{border-color:var(--acc);box-shadow:0 0 0 3px color-mix(in srgb,var(--acc) 16%,transparent)}
.check{grid-column:1/-1;display:flex;gap:9px;align-items:center;color:var(--dim);font-size:13px;cursor:pointer}
.check input{width:18px;height:18px;min-height:0;accent-color:var(--acc)}
.save{grid-column:1/-1;min-height:44px;border:0;border-radius:13px;background:var(--acc);color:#fff;font-weight:750;cursor:pointer}
.api-body{margin-top:16px}
.api-body .field{margin-bottom:12px}
.api-body button{width:100%;min-height:44px;border:0;border-radius:13px;background:var(--acc);color:#fff;font-weight:750;cursor:pointer}
.back-link{display:inline-flex;margin-top:4px;color:var(--dim);text-decoration:none;font-size:13px;font-weight:650}
.back-link:hover{color:var(--acc)}
.hint{font-size:11.5px;color:var(--dim);margin-top:8px;line-height:1.55}
@media(max-width:560px){.wrap{width:min(100vw - 24px,780px);padding-top:16px}.card{padding:15px;border-radius:17px}.grid{grid-template-columns:1fr}.top h1{font-size:18px}.badge{display:none}}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <a class="back" href="/" aria-label="返回文件列表">‹</a>
    <div>
      <h1>网盘设置</h1>
      <p>超算互联网文件与 SSHFS 挂载</p>
    </div>
    <span id="modeBadge" class="badge">{{STATE}}</span>
  </header>

  <section class="card">
    <h2>本地挂载</h2>
    <p class="desc">挂载成功后，文件列表直接读取超算目录；下载支持 Range、断点续传和多线程。</p>
    <div id="mountList" class="mount-list"></div>
    <div class="actions">
      <button id="mountAll" class="primary">一键挂载</button>
      <button id="unmountAll" class="ghost">全部卸载</button>
      <button id="refreshMount" class="ghost">刷新状态</button>
    </div>
    <div id="mountMsg" class="msg"></div>

    <details class="card" style="box-shadow:none;margin:14px 0 0;background:var(--panel-2)">
      <summary>SSH 与自动挂载配置</summary>
      <div class="grid">
        <div class="field"><label for="host">SSH 主机</label><input id="host" autocomplete="off" spellcheck="false"></div>
        <div class="field"><label for="port">端口</label><input id="port" inputmode="numeric" autocomplete="off"></div>
        <div class="field"><label for="user">用户名</label><input id="user" autocomplete="off" spellcheck="false"></div>
        <div class="field"><label for="key">密钥路径</label><input id="key" autocomplete="off" spellcheck="false"></div>
        <label class="check"><input id="autoMount" type="checkbox"> 网盘服务启动时自动尝试挂载</label>
        <button id="saveMount" class="save">保存挂载配置</button>
      </div>
      <p class="hint">仅支持服务器上的 SSH 私钥路径，不会在页面显示私钥内容。默认挂载点限制在 <b id="mountRoot"></b> 内。</p>
    </details>
  </section>

  <details class="card" {{API_OPEN}}>
    <summary>OpenAPI 账号（在线接口模式，可选）</summary>
    <div class="api-body">
      <p class="desc" style="margin-top:12px">如果没有使用 SSHFS 本地挂载，可填写超算互联网 OpenAPI 账号。当前本地挂载模式可折叠本区域。</p>
      <form id="apiForm">
        <div class="field"><label>账号（手机号 / 用户名）</label><input name="user" value="{{USER}}" autocomplete="username"></div>
        <div class="field"><label>密码</label><input name="password" type="password" placeholder="留空表示不修改" autocomplete="current-password"></div>
        <div class="field"><label>orgId（选填）</label><input name="org_id" value="{{ORG}}" placeholder="个人账号通常留空"></div>
        <div class="field"><label>根目录（选填）</label><input name="root" value="{{ROOT}}" placeholder="留空自动识别家目录"></div>
        <button id="apiBtn" type="submit">保存并验证</button>
        <div id="apiMsg" class="msg show" style="margin-top:12px">{{STATE}}</div>
      </form>
    </div>
  </details>

  <a class="back-link" href="/">← 返回网盘文件列表</a>
</div>

<script id="boot" type="application/json">{{MOUNT_JSON}}</script>
<script>
(function(){
  const $=s=>document.querySelector(s);
  const boot=JSON.parse($('#boot').textContent);
  let state=boot, busy=false;

  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
  function setMsg(el,type,text){el.className='msg show '+type;el.textContent=text;}
  function clearMsg(el){el.className='msg';el.textContent='';}
  function aggregate(d,okText){
    if(d.results&&d.results.length){
      return d.results.map(r=>(r.ok?'✓ ':'✗ ')+r.name+'：'+(r.msg||'')).join('\n');
    }
    return d.msg||okText;
  }
  function render(){
    const c=state.config||{}, ms=state.mounts||[];
    $('#host').value=c.host||''; $('#port').value=c.port||''; $('#user').value=c.user||''; $('#key').value=c.key||'';
    $('#autoMount').checked=!!c.auto_mount; $('#mountRoot').textContent=c.mount_root||'';
    const badge=$('#modeBadge');
    badge.textContent=c.local_root?'本地挂载模式':'OpenAPI 模式';
    badge.className='badge'+(c.local_root?' local':'');
    $('#mountList').innerHTML=ms.length?ms.map(m=>`
      <div class="mount ${m.mounted?'on':'off'}">
        <span class="dot"></span>
        <div class="meta">
          <div class="name">${esc(m.name)} <span style="font-weight:500;color:var(--dim)">${m.mounted?'已挂载':'未挂载'}</span></div>
          <div class="path" title="${esc(m.remote)} → ${esc(m.target)}">${esc(m.remote)} → ${esc(m.target)}</div>
        </div>
        ${m.mounted
          ? `<button class="mini" data-disconnect="${esc(m.name)}">卸载</button>`
          : `<button class="mini primary" data-connect="${esc(m.name)}">挂载</button>`}
      </div>`).join('')
      : '<div class="desc" style="margin:0">尚未配置挂载目录。</div>';
  }
  async function post(url,body){
    const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    return await r.json();
  }
  function setBusy(v){
    busy=v;
    ['#mountAll','#unmountAll','#refreshMount','#saveMount'].forEach(id=>$(id).disabled=v);
    document.querySelectorAll('[data-connect],[data-disconnect]').forEach(b=>b.disabled=v);
  }
  async function refresh(){
    try{
      const r=await fetch('/api/mounts'); const d=await r.json();
      if(d.ok){state=d;render();}
    }catch(e){setMsg($('#mountMsg'),'bad','刷新失败：'+e.message);}
  }
  async function action(act,name){
    if(busy)return; setBusy(true);
    setMsg($('#mountMsg'),'info',act==='connect'?'正在连接超算目录，首次挂载可能需要数十秒…':'正在安全卸载…');
    try{
      const d=await post('/api/mounts/action',{action:act,name:name||null});
      if(d.mounts){state.mounts=d.mounts; render();}
      if(d.ok){setMsg($('#mountMsg'),'ok',aggregate(d,'操作完成'));}
      else{setMsg($('#mountMsg'),'bad',aggregate(d,'操作失败'));}
    }catch(e){setMsg($('#mountMsg'),'bad','请求失败：'+e.message);}
    finally{setBusy(false);}
  }
  $('#mountAll').onclick=()=>action('connect');
  $('#unmountAll').onclick=()=>{if(confirm('确认卸载全部超算目录？未完成的下载会中断。'))action('disconnect');};
  $('#refreshMount').onclick=refresh;
  $('#mountList').addEventListener('click',e=>{
    const c=e.target.closest('[data-connect]'), u=e.target.closest('[data-disconnect]');
    if(c)action('connect',c.dataset.connect);
    if(u){if(confirm('确认卸载「'+u.dataset.disconnect+'」？'))action('disconnect',u.dataset.disconnect);}
  });
  $('#saveMount').onclick=async()=>{
    if(busy)return;setBusy(true);setMsg($('#mountMsg'),'info','正在保存…');
    try{
      const d=await post('/api/mounts/config',{
        host:$('#host').value.trim(),port:Number($('#port').value),user:$('#user').value.trim(),
        key:$('#key').value.trim(),auto_mount:$('#autoMount').checked
      });
      if(d.ok){state=d;render();setMsg($('#mountMsg'),'ok',d.msg||'已保存');}
      else setMsg($('#mountMsg'),'bad',d.msg||'保存失败');
    }catch(e){setMsg($('#mountMsg'),'bad','请求失败：'+e.message);}
    finally{setBusy(false);}
  };

  const f=$('#apiForm'),btn=$('#apiBtn'),apiMsg=$('#apiMsg');
  f.onsubmit=async e=>{
    e.preventDefault();btn.disabled=true;btn.textContent='正在验证…';
    setMsg(apiMsg,'info','正在向超算互联网验证凭据');
    try{
      const d=await post('/setup',Object.fromEntries(new FormData(f)));
      if(d.ok){
        setMsg(apiMsg,'ok',d.skipped?(d.msg||'当前为本地挂载模式'):('登录成功：'+(d.region||'')+' '+(d.home||'')));
        btn.textContent='已保存 ✓';setTimeout(()=>location.href='/',1000);
      }else{
        setMsg(apiMsg,'bad','✗ '+(d.msg||'登录失败'));btn.disabled=false;btn.textContent='保存并验证';
      }
    }catch(err){
      setMsg(apiMsg,'bad','✗ 请求失败：'+err.message);btn.disabled=false;btn.textContent='保存并验证';
    }
  };
  render();
})();
</script>
</body>
</html>"""


LOGIN_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>登录 · 超算网盘</title>
<style>
*{box-sizing:border-box}
:root{--txt:#172033;--dim:#73809a;--line:#e4e9f4;--acc:#3569e8;--bad:#d84646}
@media(prefers-color-scheme:dark){:root{--txt:#e9eefb;--dim:#93a0b8;--line:#283247;--acc:#6b93ff;--bad:#ff8585}}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:22px;
font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",system-ui,sans-serif;
color:var(--txt);background:
 radial-gradient(700px 360px at 50% -120px,rgba(53,105,232,.18),transparent 70%),
 linear-gradient(180deg,#f7f9ff,#eef2f9)}
@media(prefers-color-scheme:dark){body{background:radial-gradient(700px 360px at 50% -120px,rgba(107,147,255,.18),transparent 70%),#0d1119}}
.card{width:min(92vw,360px);background:color-mix(in srgb,var(--panel,#fff) 96%,transparent);
border:1px solid var(--line);border-radius:24px;padding:30px 26px 24px;
box-shadow:0 22px 60px rgba(31,45,80,.14)}
@media(prefers-color-scheme:dark){.card{--panel:#151b27;box-shadow:0 22px 60px rgba(0,0,0,.4)}}
.logo{width:54px;height:54px;border-radius:18px;display:grid;place-items:center;margin:0 auto 14px;
background:linear-gradient(145deg,var(--acc),#7aa2ff);box-shadow:0 12px 26px rgba(53,105,232,.32)}
.logo svg{width:29px;height:29px;stroke:#fff;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
h1{text-align:center;font-size:21px;letter-spacing:-.02em;margin:0;font-weight:800}
.sub{text-align:center;color:var(--dim);font-size:12.5px;margin:5px 0 24px}
label{display:block;font-size:12.5px;color:var(--dim);font-weight:650;margin-bottom:7px}
input{width:100%;min-height:46px;padding:12px 14px;border-radius:14px;border:1px solid var(--line);
background:rgba(127,140,170,.08);color:var(--txt);font-size:15px;outline:none}
input:focus{border-color:var(--acc);box-shadow:0 0 0 4px rgba(53,105,232,.14)}
button{width:100%;min-height:47px;margin-top:16px;border:0;border-radius:14px;background:var(--acc);
color:#fff;font-size:15px;font-weight:750;cursor:pointer;box-shadow:0 12px 24px rgba(53,105,232,.25)}
button:active{transform:translateY(1px)}
.err{color:var(--bad);font-size:12.5px;min-height:18px;margin-top:11px;text-align:center}
.foot{text-align:center;color:var(--dim);font-size:11.5px;margin-top:18px}
</style>
</head>
<body>
<form class="card" method="post" action="/login">
  <div class="logo" aria-hidden="true">
    <svg viewBox="0 0 24 24"><path d="M7 18h10a4 4 0 0 0 .6-7.96A5.5 5.5 0 0 0 7.1 8.8 4.5 4.5 0 0 0 7 18Z"/><path d="M12 12v5m0 0-2-2m2 2 2-2"/></svg>
  </div>
  <h1>超算网盘</h1>
  <p class="sub">ScNet Drive · 安全访问你的文件</p>
  <label for="code">访问口令</label>
  <input id="code" name="code" type="password" placeholder="请输入访问口令" autocomplete="current-password" autofocus required>
  <button type="submit">进入网盘</button>
  <div class="err">{{ERR}}</div>
  <div class="foot">授权访问 · 下载支持多线程与断点续传</div>
</form>
</body>
</html>"""


INDEX_HTML = """<!doctype html><html lang=zh><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>scnet-pan</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
:root{--bg:#0f1115;--panel:#161922;--line:#232838;--txt:#e8eaf0;--dim:#8b93a7;--acc:#3c6df0;--warn:#e6c36a;--warn-bg:#2b2412}
@media (prefers-color-scheme:light){:root{--bg:#f5f6f8;--panel:#fff;--line:#e4e7ee;--txt:#1a1d24;--dim:#71798b;--acc:#3c6df0;--warn:#8a5a00;--warn-bg:#fff5d8}}
body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif}
header{position:sticky;top:0;z-index:9;background:var(--panel);border-bottom:1px solid var(--line);
padding:max(10px,env(safe-area-inset-top)) 14px 10px;display:flex;gap:10px;align-items:center}
#back{width:34px;height:34px;flex:0 0 34px;border-radius:9px;border:1px solid var(--line);
background:transparent;color:var(--txt);font-size:17px;cursor:pointer}
#back:disabled{opacity:.3}
#path{flex:1;font-size:12.5px;color:var(--dim);word-break:break-all;line-height:1.4}
#path b{color:var(--txt);font-weight:600;font-size:13.5px;display:block;margin-bottom:1px}
#crumb{color:var(--dim);font-size:11.5px}
#cfg{width:34px;height:34px;flex:0 0 34px;border-radius:9px;border:1px solid var(--line);
color:var(--dim);display:grid;place-items:center;font-size:16px;text-decoration:none}
#cfg:hover{color:var(--txt);border-color:var(--acc)}
#add{width:34px;height:34px;flex:0 0 34px;border-radius:9px;border:1px solid var(--line);
background:transparent;color:var(--acc);font-size:20px;line-height:1;cursor:pointer}
#add:hover{background:#3c6df018;border-color:var(--acc)}
#sheet{position:fixed;inset:0;background:#0009;display:none;align-items:flex-end;z-index:50}
#sheet.on{display:flex}
#sheet .card{width:100%;background:var(--panel);border-radius:16px 16px 0 0;
padding:8px 0 max(10px,env(safe-area-inset-bottom));animation:up .18s ease}
@keyframes up{from{transform:translateY(30px);opacity:.6}}
#sheet .hd{padding:12px 18px 6px;font-size:12px;color:var(--dim);word-break:break-all}
#sheet .it{width:100%;padding:15px 18px;background:none;border:0;border-top:1px solid var(--line);
color:var(--txt);font-size:15px;text-align:left;cursor:pointer}
#sheet .it:active{background:var(--line)}
#sheet .it.bad{color:#ff7b7b}
#sheet .it.cn{color:var(--dim);text-align:center}
#prog{position:fixed;left:0;right:0;top:0;z-index:60;height:3px;background:#0000;display:none}
#prog.on{display:block}
#prog i{display:block;height:3px;width:0;background:var(--acc);transition:width .2s}
main{padding:0 0 40px}
.row{display:flex;align-items:center;gap:12px;padding:12px 14px;border-bottom:1px solid var(--line);
cursor:pointer;transition:background .12s}
.row:hover,.row:active{background:var(--panel)}
.ico{width:34px;height:34px;flex:0 0 34px;border-radius:9px;display:grid;place-items:center;
font-size:16px;background:var(--panel);border:1px solid var(--line)}
.row.fd .ico{background:#3c6df01a;border-color:#3c6df033}
.meta{flex:1;min-width:0}
.nm{font-size:14px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sub{font-size:11.5px;color:var(--dim);margin-top:2px;display:flex;gap:8px;flex-wrap:wrap}
.act{display:flex;gap:6px;flex:0 0 auto}
.act a,.act button{width:34px;height:34px;border-radius:9px;border:1px solid var(--line);
background:transparent;color:var(--dim);display:grid;place-items:center;font-size:15px;
text-decoration:none;cursor:pointer;transition:.12s}
.act a:hover,.act button:hover{color:var(--txt);border-color:var(--acc);background:#3c6df015}
#tip{position:fixed;left:50%;bottom:30px;transform:translate(-50%,20px);opacity:0;
background:#1c2231;color:#e8eaf0;padding:10px 18px;border-radius:10px;font-size:13px;
box-shadow:0 6px 24px rgba(0,0,0,.45);transition:.25s;pointer-events:none;z-index:99;border:1px solid #2b3040}
#tip.on{opacity:1;transform:translate(-50%,0)}
.sk{padding:56px 20px;text-align:center;color:var(--dim)}
.sk i{display:block;font-size:34px;margin-bottom:12px;opacity:.5;font-style:normal}
.empty{padding:50px 20px;text-align:center;color:var(--dim)}
.empty a,.warnbar a{color:var(--acc);font-weight:700;text-decoration:none}
.warnbar{display:none;margin:10px 14px 0;padding:11px 13px;border-radius:13px;background:var(--warn-bg);
color:var(--warn);font-size:12.5px;line-height:1.5;align-items:center;gap:10px}
.warnbar.on{display:flex}
.warnbar span{flex:1}
.warnbar a{white-space:nowrap}
</style>
<header>
  <button id=back disabled>‹</button>
  <div id=path><b>加载中…</b><span id=crumb></span></div>
  <button id=add title="新建 / 上传">＋</button>
  <a id=cfg href=/setup title="设置">⚙</a>
</header>
<div id=mountWarn class=warnbar><span id=mountWarnText></span><a href=/setup>挂载设置</a></div>
<main id=list><div class=sk><i>◌</i>正在读取目录…</div></main>
<div id=tip></div>
<div id=prog><i></i></div>
<div id=sheet><div class=card><div class=hd id=sheetTitle></div><div id=sheetBody></div></div></div>
<script>
const API={ls:'/api/ls',link:'/api/link'};
const $=s=>document.querySelector(s);
let cur='', hist=[], parent=null;

function tip(t){const e=$('#tip');e.textContent=t;e.classList.add('on');
clearTimeout(tip._t);tip._t=setTimeout(()=>e.classList.remove('on'),1800);}

function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}

function ico(n,d){
 if(d) return '📁';
 const e=n.split('.').pop().toLowerCase();
 if(['png','jpg','jpeg','gif','webp','bmp','svg','ico'].includes(e))return '🖼';
 if(['mp4','mkv','mov','avi','webm'].includes(e))return '🎬';
 if(['mp3','wav','flac','m4a','ogg'].includes(e))return '🎵';
 if(['zip','tar','gz','xz','7z','rar','tgz'].includes(e))return '🗜';
 if(['py','js','ts','go','rs','c','h','cpp','java','sh','json','yaml','yml','toml','md','txt','log','csv'].includes(e))return '📄';
 if(['pdf'].includes(e))return '📕';
 return '📃';
}

async function ls(path,rec){
 try{
  const r=await fetch(API.ls+'?path='+encodeURIComponent(path||''));
  const j=await r.json();
  if(j.error){ $('#list').innerHTML='<div class=empty>读取失败：'+esc(j.error)+'<div style="margin-top:14px"><a href="/setup">打开挂载设置</a></div></div>'; return; }
  if(!rec){ if(cur) hist.push(cur); }
  cur=j.path; parent=j.parent;
  $('#back').disabled=!parent;
  const nm=cur.split('/').filter(Boolean).pop()||'根目录';
  $('#path').innerHTML='<b>'+esc(nm)+'</b><span id=crumb>'+esc(cur)+'</span>';
  const arr=j.items||[];
  if(!arr.length){$('#list').innerHTML='<div class=empty>这个目录是空的</div>';return;}
  $('#list').innerHTML=arr.map(it=>{
    const safe=esc(it.path);
    const main=it.dir
      ? `<button title="打包下载" data-zip="${safe}">🗜</button>`
      : `<a href="/raw?path=${encodeURIComponent(it.path)}" title="预览" target=_blank>👁</a>
         <a href="/dl?path=${encodeURIComponent(it.path)}" title="下载">⬇</a>`;
    return `<div class="row ${it.dir?'fd':''}" data-path="${safe}" data-dir="${it.dir?1:0}" data-name="${esc(it.name)}">
      <div class=ico>${ico(it.name,it.dir)}</div>
      <div class=meta>
        <div class=nm>${esc(it.name)}</div>
        <div class=sub><span>${it.size_h}</span><span>${esc(it.mtime)}</span></div>
      </div>
      <div class=act>${main}<button title="更多" data-more="${safe}">⋯</button></div>
    </div>`;
  }).join('');
 }catch(e){ $('#list').innerHTML='<div class=empty>请求出错：'+esc(e.message)+'<div style="margin-top:14px"><a href="/setup">打开挂载设置</a></div></div>'; }
}

// ---- 底部操作面板 ----
const sheetEl=$('#sheet'), sheetTitle=$('#sheetTitle'), sheetBody=$('#sheetBody');
function closeSheet(){ sheetEl.classList.remove('on'); sheetBody.innerHTML=''; }
sheetEl.onclick=e=>{ if(e.target===sheetEl||e.target.classList.contains('cn')) closeSheet(); };
function showSheet(title, items){
  sheetTitle.textContent=title||'';
  sheetBody.innerHTML='';
  items.forEach(it=>{
    const b=document.createElement('button');
    b.className='it'+(it.bad?' bad':'');
    b.textContent=it.label;
    b.onclick=async()=>{ closeSheet(); try{ await it.fn(); }catch(x){ alert(String(x)); } };
    sheetBody.appendChild(b);
  });
  const c=document.createElement('button');
  c.className='it cn'; c.textContent='取消'; c.onclick=closeSheet;
  sheetBody.appendChild(c);
  sheetEl.classList.add('on');
}

async function post(url, body){
  const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)});
  return await r.json();
}

function pickFiles(){
  const inp=document.createElement('input');
  inp.type='file'; inp.multiple=true;
  inp.onchange=async()=>{ if(inp.files&&inp.files.length){ await uploadFiles([...inp.files]); } };
  inp.click();
}

async function uploadFiles(files){
  const bar=$('#prog'), fill=bar.querySelector('i');
  bar.classList.add('on'); fill.style.width='0%';
  let done=0;
  for(const f of files){
    try{
      await new Promise((res,rej)=>{
        const xhr=new XMLHttpRequest();
        xhr.open('POST','/api/upload?path='+encodeURIComponent(cur)+'&name='+encodeURIComponent(f.name));
        xhr.upload.onprogress=ev=>{
          if(ev.lengthComputable){
            const pct=(done + (ev.total?ev.loaded/ev.total:0))/files.length*100;
            fill.style.width=pct.toFixed(1)+'%';
            $('#crumb').textContent='上传中 '+done+'/'+files.length+' · '+f.name+' '+pct.toFixed(0)+'%';
          }
        };
        xhr.onload=()=>{
          if(xhr.status!==200) return rej(new Error('HTTP '+xhr.status));
          try{ const j=JSON.parse(xhr.responseText); j.ok?res():rej(new Error(j.msg||'失败')); }
          catch(_){ rej(new Error('返回异常')); }
        };
        xhr.onerror=()=>rej(new Error('网络中断'));
        xhr.send(f);
      });
      done++;
    }catch(err){
      bar.classList.remove('on');
      alert('上传「'+f.name+'」失败：'+err.message);
      ls(cur,true);
      return;
    }
  }
  fill.style.width='100%';
  setTimeout(()=>{ bar.classList.remove('on'); fill.style.width='0%'; },700);
  tip('已上传 '+files.length+' 个文件');
  ls(cur,true);
}

async function doMkdir(){
  const n=prompt('新建文件夹名称');
  if(!n) return;
  const j=await post('/api/mkdir',{path:cur,name:n});
  j.ok?tip('已创建 '+n):alert(j.msg||'创建失败');
  if(j.ok) ls(cur,true);
}

async function doRename(path,name){
  const n=prompt('重命名为', name);
  if(!n||n===name) return;
  const j=await post('/api/rename',{path:path,name:n});
  j.ok?tip('已重命名'):alert(j.msg||'重命名失败');
  if(j.ok) ls(cur,true);
}

async function doDelete(path,name){
  if(!confirm('确认删除「'+name+'」？此操作不可恢复')) return;
  const j=await post('/api/rm',{path:path});
  j.ok?tip('已删除'):alert(j.msg||'删除失败');
  if(j.ok) ls(cur,true);
}

async function doLink(path){
  try{
    const r=await fetch(API.link+'?path='+encodeURIComponent(path));
    const j=await r.json();
    await navigator.clipboard.writeText(j.abs);
    tip('直链已复制，可用 aria2/IDM 多线程下载');
  }catch(x){ tip('复制失败'); }
}

document.addEventListener('click',async e=>{
  const zip=e.target.closest('[data-zip]');
  const more=e.target.closest('[data-more]');
  if(zip){ e.stopPropagation(); location.href='/dl?path='+encodeURIComponent(zip.dataset.zip); return; }
  if(more){
    e.stopPropagation();
    const row=more.closest('.row');
    const p=row.dataset.path, n=row.dataset.name, isDir=row.dataset.dir==='1';
    const items=[];
    if(!isDir) items.push({label:'复制直链', fn:()=>doLink(p)});
    items.push({label:'重命名', fn:()=>doRename(p,n)});
    items.push({label:'删除', bad:true, fn:()=>doDelete(p,n)});
    showSheet(n, items);
    return;
  }
  if(e.target.closest('a')) return;
  const row=e.target.closest('.row');
  if(row){
    const p=row.dataset.path;
    if(row.dataset.dir==='1') ls(p);
    else location.href='/dl?path='+encodeURIComponent(p);
  }
});

$('#add').onclick=()=>{
  showSheet('当前位置：'+cur, [
    {label:'上传文件', fn:async()=>pickFiles()},
    {label:'新建文件夹', fn:async()=>doMkdir()},
  ]);
};

$('#back').onclick=()=>{ const p=parent; if(p) ls(p,false); };

async function checkMounts(){
 try{
  const r=await fetch('/api/mounts');
  if(!r.ok) return;
  const d=await r.json();
  const ms=d.mounts||[];
  if(!ms.length) return;
  const off=ms.filter(m=>!m.mounted).length;
  if(off){
   $('#mountWarnText').textContent=off+' 个超算目录未挂载，文件列表可能为空。';
   $('#mountWarn').classList.add('on');
  }
 }catch(_){}
}

checkMounts();
ls('');
</script></html>"""


if __name__ == "__main__":
    if "--mount-all" in sys.argv:
        results = run_mount_action("connect")
        for r in results.get("results", []):
            print(f"{r['name']}: {'OK' if r.get('ok') else 'FAIL'} {r.get('msg', '')}")
        sys.exit(0 if results.get("ok") else 1)

    port = int(CONF.get("port", 8081))
    if LOCAL_ROOT:
        if not os.path.isdir(LOCAL_ROOT):
            try:
                os.makedirs(LOCAL_ROOT, exist_ok=True)
            except OSError:
                pass
            log(f"警告：本地根目录 {LOCAL_ROOT} 不存在（挂载可能已断开）")
        else:
            log(f"本地挂载模式，根目录 {LOCAL_ROOT}")
        threading.Thread(target=auto_mount_worker, daemon=True).start()
    elif not USERNAME or not PASSWORD:
        log("警告：config.json 还没填 user / password，接口会失败")
    else:
        try:
            SC.login()
        except Exception as e:
            log(f"启动时登录失败：{e}")
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    log(f"scnet-pan 监听 127.0.0.1:{port}")
    srv.serve_forever()
