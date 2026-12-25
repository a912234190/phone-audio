#!/usr/bin/env python3
"""手机出声 · 图形界面版

双击就是一个窗口，不出现终端；二维码画在窗口里，手机扫码进网页。
链路：虚拟输出(websink) → pacat 读 monitor → HTTP 推流 → 浏览器 Web Audio。
"""
import base64
import fcntl
import glob
import ipaddress
import os
import pwd
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading

import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, simpledialog

import qrcode

import server as srvmod          # 复用服务端：BC、Handler 与 HTTP 服务类
from icon_data import PNG_B64    # 窗口图标，base64 内嵌，免去打包后的路径问题

# 程序没有需要中文输入的地方，却会被桌面输入法拖住：fcitx 的 XIM 服务一旦
# 卡死，Tk() 会永远等在连接上，连窗口都出不来。干脆不接 XIM。
os.environ["XMODIFIERS"] = "@im=none"

PORT = 8900
SINK = "websink"
IDLE_STOP = 6                    # 手机全部断开后多久自动收尾（秒）
TICK_MS = 500                    # 界面轮询间隔；取 500 才能让倒计时每秒准点跳一格
HELPER = "/usr/local/sbin/phone-audio-port"
SUDOERS = "/etc/sudoers.d/phone-audio-port"

_SINK_MODULE_RE = re.compile(r"sink_name=%s(?:\s|$)" % re.escape(SINK))

BG = "#0d0f13"
PANEL = "#15181e"
BORDER = "#252a34"
FG = "#e6e8ec"
MUTED = "#99a1ad"
DIM = "#6f7784"
ACCENT = "#1d9e75"
ACCENT_D = "#178a66"
GOOD = "#5dcaa5"
WARN = "#ef9f27"
BAD = "#f09595"


# ---------------------------------------------------------------- 基础工具

def web_root():
    """打包后网页在 _MEIPASS/web，源码运行时就在本文件旁边。"""
    if getattr(sys, "frozen", False):
        return os.path.join(getattr(sys, "_MEIPASS", "."), "web")
    return os.path.dirname(os.path.abspath(__file__))


def run(cmd, timeout=15):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:                       # 命令不存在、超时……
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


_LOCK_FD = None


def instance_lock_path():
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return os.path.join(base, "手机出声-%d.lock" % os.getuid())


def acquire_instance_lock(path=None):
    """同一时间只允许一个窗口，避免第二个实例拆掉正在用的虚拟输出。

    返回 fd 表示拿到锁；返回 False 表示已有实例；返回 None 表示锁文件建不了，
    此时不拦启动（宁可少一层保护，也不能因为目录权限问题打不开程序）。
    flock 随进程退出自动释放，被强杀也不会留下“锁死”状态。
    """
    global _LOCK_FD
    path = path or instance_lock_path()
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode() + b"\n")
    except OSError:
        pass
    _LOCK_FD = fd
    return fd


def sudo(args, password=None, timeout=40):
    """password 为 None 时走 sudo -n（不弹任何提示）。"""
    cmd = (["sudo", "-S", "-p", ""] if password is not None else ["sudo", "-n"]) + args
    try:
        p = subprocess.run(cmd, input=(password + "\n") if password is not None else None,
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stderr or "").strip()
    except Exception as e:
        return 1, str(e)


def pactl(*args):
    return run(["pactl"] + list(args))


def _pactl_column(args, idx):
    """跑一条 `pactl list short`，取每行的第 idx 列。"""
    out = []
    for line in (pactl(*args).stdout or "").splitlines():
        f = line.split()
        if len(f) > idx:
            out.append(f[idx])
    return out


def sink_inputs():
    """当前所有播放流的编号。切走/还原时要把它们一起搬，否则那部分声音会断。"""
    return _pactl_column(("list", "short", "sink-inputs"), 0)


def reset_bc():
    """BC 是模块级单例，同一个进程里重启前要清掉上一轮的状态。"""
    srvmod.BC.reset()


def ensure_pulse_env():
    """从桌面图标启动时可能没有 XDG_RUNTIME_DIR，pactl 会连不上服务。
    逐个试 /run/user/*/pulse/native，连上就用它。"""
    if pactl("info").returncode == 0:
        return True
    for sock in glob.glob("/run/user/*/pulse/native") + ["/run/pulse/native"]:
        if not os.path.exists(sock):
            continue
        os.environ["PULSE_SERVER"] = "unix:" + sock
        if pactl("info").returncode == 0:
            os.environ.setdefault("XDG_RUNTIME_DIR", sock.rsplit("/pulse/", 1)[0])
            return True
    os.environ.pop("PULSE_SERVER", None)
    return False


def _named_default():
    p = pactl("info")
    for line in (p.stdout or "").splitlines():
        k, _, v = line.replace("：", ":").partition(":")
        if k.strip() in ("Default Sink", "默认输出", "默认音源", "默认音频入口"):
            s = v.strip()
            if s:
                return s
    return ""


def sink_names():
    return _pactl_column(("list", "short", "sinks"), 1)


def current_default_sink(sinks=None):
    """当前默认输出，取不到或不合法时回退到第一个真实声卡。

    上次异常退出时默认输出可能还停在 websink 上。若把它原样存成“还原目标”，
    收尾时 set-default-sink websink 会失败（设备已卸载），声音就再也回不来了——
    这台机器只能靠重启 PulseAudio 恢复。所以这里必须校验它确实存在于设备列表。
    """
    sinks = sink_names() if sinks is None else sinks
    named = _named_default()
    if named and named in sinks and named != SINK and "monitor" not in named:
        return named
    for s in sinks:
        if s.startswith(("alsa_", "bluez_")) and s != SINK:
            return s
    for s in sinks:
        if s != SINK and "monitor" not in s:
            return s
    return ""


def sink_exists():
    return SINK in sink_names()


def load_sink():
    """建虚拟输出时固定 48k。

    null-sink 默认是 44.1k，不指定的话系统声音先降到 44.1k、
    pacat 再升回 48k，等于白做两次重采样。
    """
    return pactl("load-module", "module-null-sink", "sink_name=" + SINK,
                 "rate=48000", "channels=2", "format=s16le",
                 "sink_properties=device.description=WebAudio")


def unload_sink():
    """同名虚拟输出可能被多次加载，逐个卸干净。

    只认 `module-null-sink` 且参数里确实写着 `sink_name=websink` 的模块，
    避免把 sink_name=websink2 之类的无关模块一起卸掉。
    """
    p = pactl("list", "short", "modules")
    for line in (p.stdout or "").splitlines():
        f = line.split(None, 2)
        if len(f) >= 2 and f[1] == "module-null-sink":
            if _SINK_MODULE_RE.search(f[2] if len(f) > 2 else ""):
                pactl("unload-module", f[0])


def kill_stale_audio():
    """上次被强杀（SIGKILL）时 pacat 可能还挂着，读/写一个已不存在的虚拟输出。"""
    for pat in ("pacat --record --device=" + SINK,
                "pacat --playback --device=" + SINK):
        run(["pkill", "-f", pat])


def recover_stale_audio(port=PORT):
    """上次被强杀会留下 websink 和孤儿 pacat，电脑因此一直静音。

    启动时先把它们清掉、把默认输出还给声卡，用户不必再手动开关一次。
    必须在拿到单实例锁之后调用；另外端口上已经有人监听时也不动，
    那可能是别的程序或异常残留，别动它的音频设备。
    """
    if not port_free(port):
        return False
    names = sink_names()
    if SINK not in names:
        return False
    kill_stale_audio()
    prev = current_default_sink(names)
    unload_sink()
    if prev:
        pactl("set-default-sink", prev)
        for idx in sink_inputs():
            pactl("move-sink-input", idx, prev)
    return True


TOKEN_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # 去掉 0/O/1/I/L，手输不混淆


def new_token():
    """每次启动生成 8 位一次性访问凭据，放进二维码网址的路径里。

    只用大写字母和数字：无法扫码时照着窗口手输也不用切大小写，
    40 bit 随机量对局域网足够；关窗或重启后旧链接立刻失效。
    """
    return "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(8))


def apply_window_icon(root):
    """给窗口装图标。不给的话标题栏/任务栏是一块空白（或 Tk 的默认羽毛）。

    图标以 base64 内嵌在 icon_data.py 里：onefile 打包后解压目录名每次随机，
    读外部文件要处理 _MEIPASS 路径和找不到的情况，内嵌就没有这类失败点。
    """
    try:
        img = tk.PhotoImage(data=PNG_B64)
        root.iconphoto(True, img)
    except Exception:
        return
    root._icon_img = img        # 必须留引用，否则 PhotoImage 被回收，图标变空白


DESKTOP_SRC = """[Desktop Entry]
Type=Application
Version=1.0
Name=手机出声
Name[zh_CN]=手机出声
GenericName=电脑声音送到手机
Comment=双击打开窗口，手机扫码即可听到电脑的声音
Exec=%(exec)s
Path=%(dir)s
Terminal=false
Icon=%(icon)s
Categories=AudioVideo;
StartupNotify=true
"""


def program_paths():
    """返回 (可执行命令, 工作目录)。打包后就是 exe 自己，源码时是 python + gui.py。"""
    if getattr(sys, "frozen", False):
        exe = os.path.abspath(sys.executable)
        return exe, os.path.dirname(exe)
    me = os.path.abspath(__file__)
    return "%s %s" % (sys.executable, me), os.path.dirname(me)


def desktop_dir():
    """当前用户的桌面目录；找不到返回空串。"""
    p = run(["xdg-user-dir", "DESKTOP"])
    d = (p.stdout or "").strip()
    # 没配 XDG 时 xdg-user-dir 会把 HOME 原样吐回来，那不算桌面
    if d and os.path.isdir(d) and os.path.abspath(d) != os.path.expanduser("~"):
        return d
    for cand in (os.path.expanduser("~/桌面"), os.path.expanduser("~/Desktop")):
        if os.path.isdir(cand):
            return cand
    return ""


def icon_file():
    """桌面图标的落地位置：用户图标目录，**不占程序文件夹**。

    三个理由：程序目录可能只读（/opt、/usr 底下）；这个文件夹要整个发给别人，
    不该夹带运行时产物；用户也不希望看到多余文件。
    放这里之后 .desktop 用绝对路径引用，连图标主题缓存都不用管。
    """
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "icons", "手机出声.png")


def ensure_icon(icon=None):
    """把图标写到 icon_file()，已经有了就不动。返回路径，失败返回空串。"""
    icon = icon or icon_file()
    if os.path.exists(icon):
        return icon
    try:
        parent = os.path.dirname(icon)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(icon, "wb") as f:
            f.write(base64.b64decode(PNG_B64))
    except OSError:
        return ""
    return icon


def ensure_desktop_shortcut(desk=None):
    """桌面上没有启动图标就补一个；已经能用就绝不乱动。

    为什么需要：程序可能是从终端、从 U 盘目录里第一次跑起来的，用户手里
    没有图标；也可能整个文件夹被搬了位置，旧图标指向的文件已经不在了。
    这两种情况都在这里补上，其余情况（图标好好的、或者用户自己改过）
    一律不碰 —— 覆盖别人的手工配置比缺图标更让人恼火。

    返回新建/修复的文件路径，什么都没做则返回空串。
    """
    desk = desk if desk is not None else desktop_dir()
    if not desk:
        return ""
    target = os.path.join(desk, "手机出声.desktop")
    cmd, workdir = program_paths()
    icon = ensure_icon()

    if os.path.exists(target):
        try:
            with open(target, encoding="utf-8") as f:
                body = f.read()
        except OSError:
            body = ""
        keep = False
        hit = re.search(r"^Exec=(.+)$", body, re.M)
        if hit:
            ex = hit.group(1).strip()
            first = ex.split()[0] if ex.split() else ""
            if ex == cmd:
                keep = True                 # 就是我
            elif first != cmd.split()[0] and os.path.exists(first):
                keep = True                 # 用户配的另一个程序，不动
        if keep:
            # 图标还指着老位置、而那个文件已经没了 → 顺手挪到新位置
            micon = re.search(r"^Icon=(.+)$", body, re.M)
            if micon and icon and not os.path.exists(micon.group(1).strip()):
                try:
                    with open(target, "w", encoding="utf-8") as f:
                        f.write(re.sub(r"^Icon=.*$", "Icon=" + icon, body,
                                       count=1, flags=re.M))
                    return target
                except OSError:
                    pass
            # 文件在两台机器之间复制会丢执行位
            if not os.access(target, os.X_OK):
                try:
                    os.chmod(target, 0o755)
                except OSError:
                    pass
            return ""

    try:
        with open(target, "w", encoding="utf-8") as f:
            f.write(DESKTOP_SRC % {"exec": cmd, "dir": workdir, "icon": icon})
        os.chmod(target, 0o755)
    except OSError:
        return ""

    # 标记为可信，省得桌面弹「不受信任的启动器」；不支持就算了，不影响双击
    run(["gio", "set", target, "metadata::trusted", "true"])
    return target


def port_free(port):
    """真正试绑一次。比解析 ss 输出可靠，和后面 ThreadingHTTPServer 的语义一致。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


# 手机连不到的网卡：docker/容器网桥的地址和局域网长得一样，tun/wg 是 VPN 内网，
# 画成二维码手机也打不开，一律排除。
_VIRTUAL_IF = re.compile(
    r"^(docker|br-|veth|virbr|vmnet|vboxnet|podman|cni|flannel|lxc|"
    r"tun|tap|wg|zt|tailscale|utun|ppp|ip6tnl|sit|gre|ipip)")


def _usable_ip(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if a.version != 4:
        return False
    return not (a.is_loopback or a.is_link_local or a.is_multicast
                or a.is_unspecified or a.is_reserved)


def pick_lan_ip():
    """挑一个手机真能连上的地址；挑不到就返回空串。

    优先级：默认路由的源地址 > 私有网段 > 其他可用地址。虚拟网卡一律不参与。
    只返回一个——界面上就只画一个二维码，多画只会让人扫到错的那个。
    """
    cands = []
    p = run(["ip", "-4", "-o", "addr", "show", "scope", "global"])
    for line in (p.stdout or "").splitlines():
        f = line.split()
        if len(f) < 4 or f[2] != "inet":
            continue
        ifname = f[1].split("@")[0]
        ip = f[3].split("/")[0]
        if _VIRTUAL_IF.match(ifname) or not _usable_ip(ip):
            continue
        cands.append(ip)
    if not cands:
        return ""

    src = ""
    f = (run(["ip", "-4", "route", "get", "1.1.1.1"]).stdout or "").split()
    if "src" in f:
        i = f.index("src")
        if i + 1 < len(f):
            src = f[i + 1]
    if src in cands:
        return src
    for ip in cands:
        if ipaddress.ip_address(ip).is_private:
            return ip
    return cands[0]


# ---------------------------------------------------------------- 端口放行

HELPER_SRC = """#!/bin/bash
# 由「手机出声」装上，只负责开关本机的一个 TCP 端口。
# 用法: $0 allow|deny|check [port]
set -uo pipefail
export PATH="/usr/sbin:/sbin:/usr/bin:/bin"
PORT=%(port)d
PORT="${2:-$PORT}"
case "${1:-}" in
  allow)
    iptables -C INPUT -p tcp --dport "$PORT" -j ACCEPT 2>/dev/null && exit 0
    exec iptables -I INPUT 1 -p tcp --dport "$PORT" -j ACCEPT ;;
  deny)
    iptables -C INPUT -p tcp --dport "$PORT" -j ACCEPT 2>/dev/null || exit 0
    exec iptables -D INPUT -p tcp --dport "$PORT" -j ACCEPT ;;
  check)
    exec iptables -C INPUT -p tcp --dport "$PORT" -j ACCEPT ;;
  *)
    printf '用法: %%s allow|deny|check\\n' "$0" >&2; exit 2 ;;
esac
"""


_SUDO_REFUSED = ("password is required", "a terminal is required",
                 "no tty present", "not allowed")


def sudo_refused(err):
    """sudo 是把命令拦在门外，还是命令自己跑失败了。

    两者必须分开：前者说明免密没生效，后者说明免密生效了、只是规则不在。
    混为一谈，就会把「关机后规则没了」误判成「免密丢了」，每次都白问一遍密码。
    """
    e = (err or "").lower()
    return any(s in e for s in _SUDO_REFUSED)


def helper_port():
    """读助手里写死的默认端口；助手不在或读不到时返回空串。"""
    try:
        with open(HELPER) as f:
            for line in f:
                if line.startswith("PORT="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def nopass_state(port):
    """一次探测同时回答两件事：(端口已放行, 免密可用)。

    「免密可用」看 sudo 肯不肯把命令交给助手——文件在、规则没加载时 sudo
    会先拒绝，光看文件就会谎报「已设置」。
    「已放行」再看 iptables 里有没有那条规则：规则只活在内存里，关机就没了，
    而免密本身没丢，这两件事不能混为一谈。
    """
    if not helper_port() or not os.access(HELPER, os.X_OK):
        return False, False
    rc, err = sudo([HELPER, "check", str(port)])
    if sudo_refused(err):
        return False, False
    return rc == 0, True


def nopass_ok(port):
    """免密对当前端口是否可用。界面标签、要不要重装都看它。"""
    return nopass_state(port)[1]


def grant_port(port, password):
    """放行端口。返回 (是否成功, 错误信息, 免密是否可用)。

    顺序：已放行 → 免密放行 → 用密码装免密并直接插规则。
    免密这条路走不通时不能直接判失败：用户既然给了密码，就拿密码把规则补上，
    否则界面只能干巴巴地说「可能密码不对」，问题在原地打转。
    """
    allowed, np = nopass_state(port)
    if allowed:
        return True, "", np
    if np:
        rc, err = sudo([HELPER, "allow", str(port)])
        if rc == 0:
            return True, "", True
        if password is None:
            return False, err, True
    elif password is None:
        return False, "没有可用的免密规则", False

    # 重装一次免密顺手把规则补上；装不上就直接用密码插规则
    if install_nopass(password, port):
        return True, "", True
    rc, err = sudo(["iptables", "-I", "INPUT", "1", "-p", "tcp",
                    "--dport", str(port), "-j", "ACCEPT"], password)
    return rc == 0, err, False


def _login_user():
    """sudoers 里要写真实用户名。图形启动器偶尔不给 USER，退回 uid 反查。"""
    user = (os.environ.get("SUDO_USER") or os.environ.get("USER")
            or os.environ.get("LOGNAME"))
    if user:
        return user
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return ""


def _port_rule_state(port, password):
    """目标端口有没有放行规则：True=有，False=没有，None=查不了。

    sudo 自身失败（密码不对、配置损坏）会在 stderr 留下 "sudo:" 前缀，
    不能当成「规则不存在」，否则清除失败也会报成功。
    """
    rc, err = sudo(["iptables", "-C", "INPUT", "-p", "tcp",
                    "--dport", str(port), "-j", "ACCEPT"], password)
    if (err or "").strip().lower().startswith("sudo"):
        return None
    return rc == 0


def _drop_nopass(password, port=None):
    """撤掉端口放行，再把两处文件一起删掉，别留半套配置。

    助手的 deny 即使返回 0 也不能全信：删完必须复查规则真的没了，
    查不了（sudo 拒绝）也不算成功，免得界面谎报「已清除」。
    """
    rule_gone = True
    if port:
        sudo([HELPER, "deny", str(port)], password)
        state = _port_rule_state(port, password)
        if state is not False:
            # 助手说删了但规则还在（或查不了）：用 root 直接补删一次
            sudo(["iptables", "-D", "INPUT", "-p", "tcp",
                  "--dport", str(port), "-j", "ACCEPT"], password)
            state = _port_rule_state(port, password)
        rule_gone = state is False
    sudo(["rm", "-f", SUDOERS, HELPER], password)
    return rule_gone


def install_nopass(password, port):
    """把「只开关本端口」的小助手装成 root 所有，并登记一条 NOPASSWD。

    装完必须实测一次 sudo -n 能不能用：sudoers 语法对不代表被加载，
    /etc/sudoers 里的 includedir 被注释掉时，文件写得再标准也不生效。
    任何一步失败都把两处文件一起删掉——留下助手会让界面显示「免密已设置」，
    而实际每次启动照样要密码，比干脆没装更难查。
    """
    tmp = os.path.join(os.path.expanduser("~"), ".pa-helper.tmp")
    try:
        with open(tmp, "w") as f:
            f.write(HELPER_SRC % {"port": port})
        os.chmod(tmp, 0o755)
        rc, _ = sudo(["install", "-m", "755", "-o", "root", "-g", "root", tmp, HELPER], password)
        if rc != 0:
            return False

        user = _login_user()
        if not user:
            _drop_nopass(password, port)
            return False
        with open(tmp, "w") as f:
            f.write("%s ALL=(root) NOPASSWD: %s\n" % (user, HELPER))
        rc, _ = sudo(["install", "-m", "440", "-o", "root", "-g", "root", tmp, SUDOERS], password)
        if rc != 0:
            _drop_nopass(password, port)
            return False

        # sudoers 写错会让 sudo 全面失效，必须验语法
        rc, _ = sudo(["visudo", "-cf", SUDOERS], password)
        if rc != 0:
            _drop_nopass(password, port)
            return False

        rc, _ = sudo([HELPER, "allow", str(port)])   # 用 -n 实测免密真的生效
        if rc != 0:
            _drop_nopass(password, port)
            return False
        return True
    except Exception:
        # 装到一半抛异常也要把两处文件收干净，别留半套配置
        try:
            _drop_nopass(password, port)
        except Exception:
            pass
        return False
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# ---------------------------------------------------------------- 窗口

class App:
    def __init__(self, root, port, skip_port, autostart=True):
        self.root = root
        self.port = port
        self.skip_port = skip_port
        self.state = "idle"          # idle / starting / running / stopping
        self.httpd = None
        self.keepalive = None
        self.zero = None             # 喂给 pacat 的 /dev/zero 句柄，收尾时要关
        self.prev_sink = ""
        self.audio_owned = False     # 本进程是否真的加载过虚拟输出；收尾只清自己的
        self.url = ""
        self.idle_ticks = 0
        self.count_secs = -1         # 倒计时上次显示到第几秒，避免每拍重绘
        self.stat_text = ""          # 右上角统计上次的文字，内容没变就不重绘
        self.ever_connected = False
        self.has_nopass = nopass_ok(port)   # 实测：文件在但规则没加载时不算可用
        self.dead = False            # 窗口已销毁，别再碰 Tk
        self.abort = False           # 启动过程中被要求中止
        self.serving = False         # serve_forever 是否真的跑起来过
        self.gen = 0                 # 轮询代号，防止旧的那条 _tick 链继续跑

        self._build()
        self._refresh_nopass_label()
        if autostart:
            # 双击图标就是“我要用”，不必再点一次启动
            self.root.after(250, self.start_async)
        self._beat()

    def _beat(self):
        """200ms 心跳，只为让解释器定期回到 Python 代码里。

        signal.signal 注册的处理器（_emergency）要等解释器执行字节码才有机会跑；
        窗口闲置时 mainloop 长时间阻塞在 Tcl 的 C 调用里，kill 这个进程走的是
        默认动作——「把声音还给电脑」的收尾会被整个跳过。纯 after 链不涉及
        文件描述符和事件循环内部机制，X 断开时它只会安静地停下，不会空转。
        """
        if self.dead:
            return
        try:
            self.root.after(200, self._beat)
        except tk.TclError:
            self.dead = True

    def _post(self, fn, *args):
        """把回调安全地送回主线程。窗口已关就静默丢弃。"""
        if self.dead:
            return
        try:
            self.root.after(0, fn, *args)
        except tk.TclError:
            self.dead = True

    # ---------- 界面 ----------

    def _build(self):
        r = self.root
        r.title("手机出声")
        r.configure(bg=BG)
        r.resizable(False, False)
        r.protocol("WM_DELETE_WINDOW", self.on_close)
        apply_window_icon(r)

        fam = self._pick_font(["Noto Sans CJK SC", "Source Han Sans SC",
                               "WenQuanYi Micro Hei", "WenQuanYi Zen Hei",
                               "DejaVu Sans"])
        mono = self._pick_font(["Noto Sans Mono CJK SC", "DejaVu Sans Mono",
                                "Liberation Mono", "monospace"])
        self.f13 = (fam, 11)
        self.f13b = (fam, 11, "bold")
        self.f12 = (fam, 10)
        self.f11 = (fam, 9)
        self.mono = (mono, 10)

        pad = tk.Frame(r, bg=BG, padx=18, pady=16)
        pad.pack(fill="both", expand=True)

        # 状态行
        row = tk.Frame(pad, bg=BG)
        row.pack(fill="x", pady=(0, 14))
        self.dot = tk.Canvas(row, width=8, height=8, bg=BG, highlightthickness=0)
        self.dot.pack(side="left", pady=(2, 0))
        self.dot_id = self.dot.create_oval(0, 0, 8, 8, fill=DIM, outline="")
        self.lbl_state = tk.Label(row, text="已停止", bg=BG, fg=FG, font=self.f13b)
        self.lbl_state.pack(side="left", padx=(8, 0))
        self.lbl_stat = tk.Label(row, text="", bg=BG, fg=MUTED, font=self.f12)
        self.lbl_stat.pack(side="right")

        # 网址条：复制按钮先占位，保证它永远完整可见；网址占剩下的宽度
        card = tk.Frame(pad, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="x", pady=(0, 14))
        self.btn_copy = tk.Button(card, text="复制", command=self.copy_url, font=self.f11,
                                  bg=PANEL, fg=MUTED, activebackground=BORDER,
                                  activeforeground=FG, relief="flat", bd=0,
                                  padx=10, pady=4, cursor="hand2", state="disabled")
        self.btn_copy.pack(side="right", padx=6)
        self.lbl_url = tk.Label(card, text="—", bg=PANEL, fg=ACCENT, font=self.mono,
                                anchor="w", padx=10, pady=9)
        self.lbl_url.pack(side="left", fill="x", expand=True)

        # 二维码 + 提示
        mid = tk.Frame(pad, bg=BG)
        mid.pack(fill="x", pady=(0, 16))
        self.qr = tk.Canvas(mid, width=128, height=128, bg=PANEL,
                            highlightbackground=BORDER, highlightthickness=1)
        self.qr.pack(side="left")
        tip = tk.Frame(mid, bg=BG)
        tip.pack(side="left", padx=(14, 0), fill="both", expand=True)
        self.lbl_tip1 = tk.Label(tip, text="手机连同一个 WiFi", bg=BG, fg=FG,
                                 font=self.f12, anchor="w")
        self.lbl_tip1.pack(fill="x", pady=(26, 4))
        self.lbl_tip2 = tk.Label(tip, text="扫码，或把网址手输进去", bg=BG, fg=MUTED,
                                 font=self.f12, anchor="w")
        self.lbl_tip2.pack(fill="x", pady=2)
        self.lbl_tip3 = tk.Label(tip, text="再点手机上的「开始播放」", bg=BG, fg=MUTED,
                                 font=self.f12, anchor="w")
        self.lbl_tip3.pack(fill="x", pady=2)

        # 主按钮
        self.btn_main = tk.Button(pad, text="启动", command=self.on_main, font=self.f13b,
                                  bg=ACCENT, fg="#ffffff", activebackground=ACCENT_D,
                                  activeforeground="#ffffff", relief="flat", bd=0,
                                  pady=11, cursor="hand2")
        self.btn_main.pack(fill="x", pady=(0, 14))

        # 底栏
        tk.Frame(pad, bg=BORDER, height=1).pack(fill="x", pady=(0, 10))
        foot = tk.Frame(pad, bg=BG)
        foot.pack(fill="x")
        self.lbl_msg = tk.Label(foot, text="关掉这个窗口，声音就回到电脑", bg=BG, fg=DIM,
                                font=self.f11, anchor="w")
        self.lbl_msg.pack(side="left")
        # 免密状态本身就是入口：已设置就能清掉，没设置就能装上
        self.lbl_nopass = tk.Label(foot, text="", bg=BG, fg=MUTED, font=self.f11,
                                   cursor="hand2")
        self.lbl_nopass.pack(side="right")
        self.lbl_nopass.bind("<Button-1>", lambda e: self.on_nopass_click())
        self.lbl_nopass.bind("<Enter>", lambda e: self.lbl_nopass.configure(fg=FG))
        self.lbl_nopass.bind("<Leave>", lambda e: self.lbl_nopass.configure(fg=MUTED))

        self.root.update_idletasks()
        self.root.geometry("392x%d" % (self.root.winfo_reqheight() + 4))
        self._qr_placeholder()

    @staticmethod
    def _pick_font(candidates):
        """挑一个「Tk 认识、且能显示中文」的字体。

        各发行版装的中文字体名字差别很大，硬编码一份列表经常落空，
        所以先问 fontconfig 这台机器上谁负责中文，再确认 Tk 也看得到它。
        """
        have = set(tkfont.families())
        for query in ("sans-serif:lang=zh-cn", "sans-serif"):
            out = run(["fc-match", "-f", "%{family}", query], timeout=3).stdout
            for name in (out or "").split(","):
                name = name.strip()
                if name and name in have:
                    return name
        for name in candidates:
            if name in have:
                return name
        return tkfont.nametofont("TkDefaultFont").cget("family")

    # ---------- 小工具 ----------

    def say(self, text, color=DIM):
        self.lbl_msg.configure(text=text, fg=color)

    def _stat(self, text, color):
        """右上角统计。文字没变就不重绘——每秒查两次，MB 数五六秒才跳一格。"""
        if text != self.stat_text:
            self.stat_text = text
            self.lbl_stat.configure(text=text, fg=color)

    def _refresh_nopass_label(self):
        self.lbl_nopass.configure(
            text="免密已设置 · 清除" if self.has_nopass else "免密未设置 · 启用",
            fg=MUTED)

    def _set_state(self, state, text, color):
        self.state = state
        self.lbl_state.configure(text=text)
        self.dot.itemconfigure(self.dot_id, fill=color)

    def copy_url(self):
        if not self.url:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.url)
        self.btn_copy.configure(text="已复制")
        self.root.after(1200, self._reset_copy)

    def _reset_copy(self):
        try:
            self.btn_copy.configure(text="复制")
        except tk.TclError:
            pass          # 窗口已经关了，无所谓

    # ---------- 主流程 ----------

    def on_main(self):
        if self.state in ("starting", "stopping"):
            return
        if self.state == "running":
            self.stop_async()
        else:
            self.start_async()

    def start_async(self):
        for exe in ("pactl", "pacat"):
            if shutil.which(exe) is None:
                messagebox.showerror("无法启动", "缺少 %s，请先安装 pulseaudio-utils。" % exe)
                return

        # 先占端口再碰音频：绑不上就立刻停手，避免卸掉另一个窗口正在用的虚拟输出。
        if not port_free(self.port):
            messagebox.showerror(
                "端口被占用",
                "TCP %d 已经有人在用了。\n\n"
                "如果那是另一个「手机出声」窗口，直接用那个就行；\n"
                "如果是别的程序，换个端口启动：手机出声 --port 8901" % self.port)
            return

        password = None
        port_ok = self.skip_port or self._grant_silently()
        if not port_ok:
            password = simpledialog.askstring(
                "需要放行端口",
                "电脑的防火墙拦着外部连入，需要放行 TCP %d。\n请输入登录密码（只用于这一次放行）：" % self.port,
                show="*", parent=self.root)
            if password is None:
                self.say("已取消启动", MUTED)
                return

        self.abort = False
        self._set_state("starting", "启动中…", WARN)
        self.btn_main.configure(state="disabled", text="启动中…")
        self.say("正在准备虚拟输出…", MUTED)
        threading.Thread(target=self._do_start, args=(password, port_ok), daemon=True).start()

    def _grant_silently(self):
        """免密能放行就直接放行，不问密码。

        放行规则只活在内存里，关机或防火墙 reload 后必丢；必须 allow 而不只是 check，
        否则每次开机都会被当成「免密丢了」白问一遍密码。
        """
        allowed, np = nopass_state(self.port)
        if allowed:
            return True
        if not np:
            return False
        rc, err = sudo([HELPER, "allow", str(self.port)])
        if rc != 0 or sudo_refused(err):
            return False
        if not self.has_nopass:
            self.has_nopass = True
            self._refresh_nopass_label()
        return True

    def _aborted(self):
        return self.dead or self.abort

    def _discard_httpd(self):
        # 服务一关就吊销 token，旧链接当场失效
        srvmod.TOKEN = ""
        h, self.httpd = self.httpd, None
        if h is not None:
            try:
                h.server_close()
            except Exception:
                pass

    def _cleanup(self, stop_bc=False):
        """收尾三步：停采集（可选）→ 还原声音 → 关 HTTP。每一步都能重复调用。"""
        if stop_bc:
            srvmod.BC.stop()
        self._teardown_audio()
        self._discard_httpd()

    def _do_start(self, password, port_ok=False):
        try:
            # 每次启动换新 token：旧二维码/旧链接立即失效，不用再输密码。
            srvmod.TOKEN = new_token()

            # 1) 放行端口：要走 sudo，慢，而且没有任何音频副作用，放最前面。
            #    免密已经放行过就不再探测一遍，省掉两次 sudo。
            if not port_ok:
                ok, err, np = grant_port(self.port, password)
                if not ok:
                    self._post(self._fail, "放行端口失败：" + (err or "可能密码不对"))
                    return
                if np != self.has_nopass:
                    self.has_nopass = np
                    self._post(self._refresh_nopass_label)
                if self._aborted():
                    return

            # 2) 绑端口。绑不上就退出，此时还没碰过任何音频设置
            try:
                self.httpd = srvmod.ThreadingHTTPServer(("0.0.0.0", self.port), srvmod.Handler)
            except OSError as e:
                self._discard_httpd()
                self._post(self._fail, "端口 %d 起不来：%s" % (self.port, e))
                return
            self.httpd.daemon_threads = True

            if self._aborted():
                self._discard_httpd()
                return

            # 3) 建干净的虚拟输出（上次被强杀可能留下 pacat 和半个 sink）
            self.prev_sink = current_default_sink()
            kill_stale_audio()
            unload_sink()
            r = load_sink()
            if r.returncode == 0:
                self.audio_owned = True
            if r.returncode != 0 or not sink_exists():
                self._post(self._fail, "创建虚拟输出失败：" + (r.stderr or "").strip())
                return
            if self._aborted():
                self._cleanup()
                return
            pactl("set-default-sink", SINK)

            # 4) 虚拟输出空闲会被挂起，采样率随之塌陷 → 喂一路静音保持 RUNNING
            try:
                self.zero = open("/dev/zero", "rb")
                self.keepalive = subprocess.Popen(
                    ["pacat", "--playback", "--device=" + SINK, "--format=s16le",
                     "--rate=48000", "--channels=2", "--latency-msec=50"],
                    stdin=self.zero, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                self.keepalive = None

            # 5) 切换前就在播的声音也要搬过来，否则那部分永远不过去
            for idx in sink_inputs():
                pactl("move-sink-input", idx, SINK)

            if self._aborted():
                self._cleanup()
                return

            # 6) 采集 + HTTP 服务
            srvmod.BASE = web_root()
            srvmod.BC.device = SINK + ".monitor"
            reset_bc()
            srvmod.BC.start()
            if self._aborted():
                self._cleanup(stop_bc=True)
                return
            self.serving = True
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

            ip = pick_lan_ip()
            self._post(self._started, ("http://%s:%d/%s/" % (ip, self.port, srvmod.TOKEN))
                       if ip else "")
        except Exception as e:
            self._post(self._fail, "启动失败：" + str(e))

    def _started(self, url):
        self.url = url
        self.ever_connected = False
        self.idle_ticks = 0
        self.gen += 1                    # 让残留的旧轮询链自己失效
        self._set_state("running", "运行中", GOOD)
        self.lbl_url.configure(text=url or "没有找到局域网地址")
        self.btn_copy.configure(state="normal" if url else "disabled")
        self.btn_main.configure(state="normal", text="停止", bg="#242a35", fg="#ffffff",
                                activebackground="#2e3542", activeforeground="#ffffff")
        if url:
            self._draw_qr(url)
            self.say("电脑上播什么，手机就出什么", DIM)
        else:
            self.say("没找到局域网地址，请检查网络连接", BAD)
        self.root.after(TICK_MS, self._tick, self.gen)

    def _fail(self, msg):
        # 启动失败也可能发生在 BC.start 之后（比如 pick_lan_ip 抛错）：
        # 必须连采集一起停掉，否则 pacat 挂在虚拟输出上没人收尸。stop() 可重复调用。
        self._cleanup(stop_bc=True)
        self._reset_ui()
        self.say(msg.split("\n")[0], BAD)
        messagebox.showerror("启动失败", msg)

    def stop_async(self):
        if self.state == "stopping":
            return
        self._set_state("stopping", "停止中…", WARN)
        self.btn_main.configure(state="disabled", text="停止中…")
        threading.Thread(target=self._do_stop, daemon=True).start()

    def _do_stop(self):
        try:
            h, self.httpd = self.httpd, None
            if h is not None:
                try:
                    # 只有 serve_forever 真跑起来过才能 shutdown()，
                    # 否则它会一直等一个永远不会结束的循环。
                    if self.serving:
                        h.shutdown()
                    h.server_close()
                except Exception:
                    pass
                self.serving = False
            try:
                srvmod.BC.stop()
                # 等采集进程真的退出，否则下次启动时它可能还占着虚拟输出的 monitor
                proc = getattr(srvmod.BC, "proc", None)
                if proc is not None:
                    try:
                        proc.wait(timeout=1)
                    except Exception:
                        proc.kill()
                        try:
                            proc.wait(timeout=1)   # kill 后也等它退出，别让旧进程占住 monitor
                        except Exception:
                            pass
            except Exception:
                pass
            self._teardown_audio()
        finally:
            self._post(self._stopped)

    def _teardown_audio(self):
        """把声音还给电脑。所有收尾路径最终都走这里，必须可重复调用。

        只处理本进程加载过的虚拟输出：否则第二个实例启动失败时，
        会把正在用它的那个窗口的 sink 一起卸掉，第一个窗口就“运行中但没声”。
        """
        if self.keepalive is not None:
            try:
                self.keepalive.terminate()
                self.keepalive.wait(timeout=1)
            except Exception:
                try:
                    self.keepalive.kill()
                except Exception:
                    pass
            self.keepalive = None
        if self.zero is not None:
            try:
                self.zero.close()
            except Exception:
                pass
            self.zero = None
        if not self.audio_owned:
            return
        self.audio_owned = False
        unload_sink()
        # 会话中拔掉耳机/蓝牙后 prev_sink 可能已经不存在
        # 直接 set-default 会失败，电脑就留在静音虚拟输出上。
        names = sink_names()
        prev = self.prev_sink if self.prev_sink in names else ""
        if not prev:
            prev = current_default_sink(names)
        if not prev:
            return
        pactl("set-default-sink", prev)
        # 播放流还绑在被卸掉的虚拟输出上，逐个搬回去——否则视频照跑但没声
        for idx in sink_inputs():
            pactl("move-sink-input", idx, prev)

    def _reset_ui(self):
        """把界面清回「未启动」的样子，_fail 和 _stopped 共用。"""
        self.url = ""
        self._set_state("idle", "已停止", DIM)
        self.lbl_url.configure(text="—")
        self.stat_text = ""
        self.lbl_stat.configure(text="", fg=MUTED)
        self.btn_copy.configure(state="disabled")
        self.btn_main.configure(state="normal", text="启动", bg=ACCENT, fg="#ffffff",
                                activebackground=ACCENT_D)
        self._qr_placeholder()

    def _stopped(self):
        self._reset_ui()
        self.say("关掉这个窗口，声音就回到电脑", DIM)

    # ---------- 轮询 ----------

    def _tick(self, gen):
        # gen 对不上说明这是上一轮遗留的定时器，直接退出，不要叠加第二条链
        if self.dead or gen != self.gen or self.state != "running":
            return
        try:
            active = srvmod.BC.active
            total = srvmod.BC.total_bytes
        except Exception:
            active, total = 0, 0

        if active > 0:
            self._stat("%d 台手机在听 · 已发送 %d MB" % (active, total // 1048576), MUTED)
            if self.idle_ticks:
                # 倒计时中被手机连回来了：撤销倒计时，回到正常运行
                self.idle_ticks = 0
                self.count_secs = -1
                self._set_state("running", "运行中", GOOD)
                self.say("电脑上播什么，手机就出什么", DIM)
            self.ever_connected = True
        elif self.ever_connected:
            self.idle_ticks += 1
            left_ms = IDLE_STOP * 1000 - self.idle_ticks * TICK_MS
            if left_ms <= 0:
                # 到点直接关窗退出，声音还给电脑；不停在「已停止」等用户来关
                self.say("手机已断开，正在退出…", WARN)
                self.on_close()
                return
            secs = max(1, (left_ms + 999) // 1000)
            if secs != self.count_secs:
                self.count_secs = secs
                self._set_state("running", "手机已断开", WARN)
                # 秒数用警示色，和左边的黄点呼应，别混在灰色统计里
                self._stat("%d 秒后自动退出" % secs, WARN)
                # 底栏那句要和右下角的免密标签共处一行，长了会把它挤没
                self.say("连回来就继续播放", WARN)
        else:
            self._stat("等待手机连接", MUTED)
            self.idle_ticks = 0
        self.root.after(TICK_MS, self._tick, gen)

    # ---------- 其他动作 ----------

    def _qr_clear(self):
        self.qr.delete("all")
        self.qr.configure(bg=PANEL, highlightbackground=BORDER)

    def _qr_placeholder(self):
        # 空着会像个坏掉的图，给个占位说明这里将来是二维码
        self._qr_clear()
        self.qr.create_text(64, 64, text="待启动", fill=DIM, font=self.f12)

    def _draw_qr(self, url):
        self._qr_clear()
        try:
            qr = qrcode.QRCode(border=1, box_size=1,
                               error_correction=qrcode.constants.ERROR_CORRECT_M)
            qr.add_data(url)
            qr.make(fit=True)
            matrix = qr.get_matrix()
        except Exception:
            return
        n = len(matrix)
        size = 126
        cell = size / float(n)
        self.qr.create_rectangle(0, 0, size, size, fill="#ffffff", outline="")
        # 同一行连续的深色格合并成一个矩形：二维码里这种连续段很多，
        # 合并后画布项数少三成左右，Tk 重绘更快。
        for y, row in enumerate(matrix):
            x = 0
            while x < n:
                if not row[x]:
                    x += 1
                    continue
                x0 = x
                while x < n and row[x]:
                    x += 1
                self.qr.create_rectangle(x0 * cell, y * cell,
                                         x * cell, (y + 1) * cell,
                                         fill="#0d0f13", outline="")

    def on_nopass_click(self):
        if self.has_nopass:
            self.on_clear_nopass()
        else:
            self.on_set_nopass()

    def on_set_nopass(self):
        if nopass_ok(self.port):
            self.has_nopass = True
            self._refresh_nopass_label()
            return
        pw = simpledialog.askstring("启用免密",
                                    "装好之后，启动就不用再输密码了。\n"
                                    "请输入一次登录密码（只用于写这两处配置）：",
                                    show="*", parent=self.root)
        if pw is None:
            return
        self.lbl_nopass.unbind("<Button-1>")
        self.lbl_nopass.configure(text="设置中…", fg=WARN)
        threading.Thread(target=self._do_set_nopass, args=(pw,), daemon=True).start()

    def _do_set_nopass(self, pw):
        ok = install_nopass(pw, self.port)
        self._post(self._set_nopass_done, ok)

    def _set_nopass_done(self, ok):
        self.has_nopass = nopass_ok(self.port)
        self.lbl_nopass.bind("<Button-1>", lambda e: self.on_nopass_click())
        self._refresh_nopass_label()
        if ok and self.has_nopass:
            self.say("免密已启用，下次不再问密码", MUTED)
        elif self.has_nopass:
            self.say("免密写进去了，但 sudo 没放行它", BAD)
        else:
            self.say("免密没装上，可能密码不对", BAD)

    def on_clear_nopass(self):
        if not os.path.exists(HELPER) and not os.path.exists(SUDOERS):
            messagebox.showinfo("无需清理", "系统里没有免密配置。", parent=self.root)
            return
        extra = ""
        if self.state == "running" and srvmod.BC.active > 0:
            extra = "\n\n注意：手机正在播放，关闭端口放行会让它立刻断开。"
        if not messagebox.askyesno("清空免密配置",
                                   "将删除系统里的免密规则，并关闭 TCP %d 的放行：\n  %s\n  %s\n\n"
                                   "删掉后，每次启动都要输一次密码。继续？%s"
                                   % (self.port, SUDOERS, HELPER, extra),
                                   parent=self.root):
            return
        pw = simpledialog.askstring("需要密码", "请输入登录密码：", show="*", parent=self.root)
        if pw is None:
            return
        rule_gone = _drop_nopass(pw, self.port)
        self.has_nopass = nopass_ok(self.port)
        self._refresh_nopass_label()
        if os.path.exists(HELPER) or os.path.exists(SUDOERS):
            self.say("没删掉，可能需要管理员权限", BAD)
        elif not rule_gone:
            self.say("免密文件已删，但 TCP %d 的放行规则没删掉" % self.port, BAD)
        else:
            self.say("免密配置已清除", MUTED)

    def on_close(self):
        # 有手机正听着的时候先确认一下：这时候关窗口等于当场把声音掐了，
        # 手滑点错代价不小。没有设备连接就照常关，不打扰。
        if self.state == "running" and srvmod.BC.active > 0:
            n = srvmod.BC.active
            if not messagebox.askyesno(
                    "手机正在播放",
                    "有 %d 台手机正在播放这台电脑的声音。\n\n"
                    "关闭后声音会立刻回到电脑，手机端也会断开。\n"
                    "确定要关闭吗？" % n,
                    parent=self.root):
                return          # 取消：什么都不碰，连接照旧
        self.abort = True        # 启动线程看到它就不必再往下走
        self.dead = True         # 之后任何回调都不许碰 Tk
        # 先销毁窗口再收尾：收尾要停 HTTP、等 pacat 退出（最多 1 秒），
        # 放在前面的话窗口会僵在那儿，用户以为程序卡死了。
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        if self.state == "running":
            self._do_stop()
        else:
            # 启动进行到一半被关窗：BC 可能已经起来了（on_close 设 abort 时
            # _do_start 恰好越过最后一个检查点），必须一并停掉，否则 pacat
            # 会一直挂在虚拟输出上。BC.stop() 不发任何 Tk 调用，安全。
            self._cleanup(stop_bc=True)


APP = None


def _emergency(*_):
    """被 SIGTERM/SIGINT/SIGHUP 打断时（比如注销、被 kill），先还原声音再退出。
    不走 Tk，避免在信号处理器里操作界面。"""
    try:
        if APP is not None:
            APP._teardown_audio()
        srvmod.BC.stop()
    except Exception:
        pass
    os._exit(0)


def parse_args(argv):
    """返回 (端口, 是否跳过放行, 错误信息)。

    单独抽出来是为了能干净地测：参数错误只在 stderr 说明、直接退出，
    绝不弹窗 —— 弹窗在没有交互的场合（脚本、远程、无人值守）会卡死，
    而且真弹出去了用户也不知道那是什么。
    """
    port = PORT
    if "--port" in argv:
        i = argv.index("--port")
        try:
            port = int(argv[i + 1])
        except (IndexError, ValueError):
            return 0, False, "--port 后面要跟一个 1~65535 的数字"
        if not 1 <= port <= 65535:
            return 0, False, "--port 需要 1~65535 之间的数字，收到 %s" % port
    return port, "--no-port-allow" in argv, ""


def notify_already_running():
    """第二个实例：给个会自动消失的提示；没有图形环境就写 stderr。"""
    text = "手机出声已经在运行。\n请使用已打开的窗口。"
    try:
        root = tk.Tk()
    except tk.TclError:
        sys.stderr.write(text.replace("\n", " ") + "\n")
        return
    root.withdraw()
    try:
        win = tk.Toplevel(root)
        win.title("手机出声")
        win.configure(bg=BG)
        win.resizable(False, False)
        win.attributes("-topmost", True)
        fam = App._pick_font(["Noto Sans CJK SC", "Source Han Sans SC",
                              "WenQuanYi Micro Hei", "DejaVu Sans"])
        tk.Label(win, text=text, bg=BG, fg=FG, font=(fam, 11),
                 padx=26, pady=20, justify="left").pack()
        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        x = (win.winfo_screenwidth() - w) // 2
        y = (win.winfo_screenheight() - h) // 3
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        apply_window_icon(root)
        root.after(4500, root.destroy)
        root.mainloop()
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass


def arm_parent_death_signal():
    """onefile 由启动器（父进程）拉起真正的应用子进程。

    启动器被 SIGKILL 时内核不会替它转发信号，子进程会变成孤儿继续占着
    端口和虚拟输出。这里让内核在父进程消失时补一个 SIGTERM，走正常收尾。
    """
    if not getattr(sys, "frozen", False):
        return
    try:
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)   # PR_SET_PDEATHSIG
    except Exception:
        pass


def main():
    global APP
    port, skip_port, err = parse_args(sys.argv[1:])
    if err:
        sys.stderr.write(err + "\n")
        return 2
    args = sys.argv[1:]

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, _emergency)
        except (ValueError, OSError):
            pass
    arm_parent_death_signal()

    lock = acquire_instance_lock()
    if lock is False:
        notify_already_running()
        return 0

    # 图形启动器给的 PATH 通常不含 sbin，ip/iptables 都在那儿
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:" \
                         + os.environ.get("PATH", "")
    ensure_pulse_env()

    # 上次被强杀留下的 websink 和孤儿 pacat：先把声音还给电脑
    try:
        if recover_stale_audio(port):
            sys.stderr.write("已清理上次残留的虚拟输出\n")
            sys.stderr.flush()
    except Exception:
        pass

    # 桌面上没有图标就补一个：首次从别处启动、或整个文件夹搬过位置时用得着
    made = ensure_desktop_shortcut()
    if made:
        sys.stderr.write("已创建桌面图标：%s\n" % made)
        sys.stderr.flush()

    root = tk.Tk()
    try:
        APP = App(root, port, skip_port, autostart=("--no-autostart" not in args))
        root.mainloop()
    finally:
        # 主循环异常退出（X 断开、Tk 出错）也要还原声音，
        # 不能把电脑留在静音虚拟输出上。正常关闭时这些清理已是空操作。
        try:
            if APP is not None:
                APP.dead = True
                APP._cleanup(stop_bc=True)
        except Exception:
            pass
        try:
            root.destroy()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
