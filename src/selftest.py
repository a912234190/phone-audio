#!/usr/bin/env python3
"""手机出声 · 自检脚本

不需要手机、不需要音频设备，随时可以跑：

    cd /data/手机出声/src && /usr/bin/python3 selftest.py

覆盖：地址挑选、默认输出回退、免密端口校验、端口占用、随机 token 访问控制、
      HTTP 路由与流、采集启停竞态、收尾归属、页面完整性、参数校验、桌面图标自愈。
带图形环境的会额外跑一次窗口启动与关窗。
"""
import ast
import http.client
import io
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:" \
                     + os.environ.get("PATH", "")

import gui  # noqa: E402
import server as srv  # noqa: E402

PASS, FAIL = [], []
TOKEN = "selftest-token"
TPATH = "/" + TOKEN


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ok   " if ok else "  FAIL ") + name + (("  ← " + str(detail)) if detail and not ok else ""))


def section(title):
    print("\n[" + title + "]")


# ---------------------------------------------------------------- 1. 地址挑选
def test_lan_ip():
    section("地址挑选")

    real_run = gui.run
    addr_out = """\
1: lo    inet 127.0.0.1/8 scope host lo
4: eth0    inet 192.168.1.3/22 brd 192.168.3.255 scope global dynamic eth0
5: docker0    inet 128.128.0.1/16 brd 128.128.255.255 scope global docker0
6: tun0    inet 172.16.255.122 peer 172.16.255.121/23 scope global tun0
"""
    route_out = "1.1.1.1 via 192.168.1.1 dev eth0 src 192.168.1.3 uid 0\n"

    def fake_run(cmd, timeout=15):
        if "addr" in cmd:
            out = addr_out
        elif "route" in cmd:
            out = route_out
        else:
            out = ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    gui.run = fake_run
    try:
        ip = gui.pick_lan_ip()
        check("docker0 的 128.128.0.1 不会被当成局域网地址", ip != "128.128.0.1", ip)
        check("tun0 的 172.16.255.122 不会被选中", ip != "172.16.255.122", ip)
        check("挑中的是真实网卡地址", ip == "192.168.1.3", ip)

        # 默认路由的源地址落在虚拟网卡上（VPN 全流量），仍要退回真实网卡
        route_out = "1.1.1.1 via 172.16.255.121 dev tun0 src 172.16.255.122 uid 0\n"
        check("VPN 抢占默认路由时仍选真实网卡", gui.pick_lan_ip() == "192.168.1.3")

        # 只有虚拟网卡 → 宁可返回空，也不要给个连不上的地址
        addr_out = "5: docker0    inet 128.128.0.1/16 scope global docker0\n"
        check("只有虚拟网卡时返回空而不是乱给地址", gui.pick_lan_ip() == "")
    finally:
        gui.run = real_run

    section("地址合法性判断")
    for ip, want in [("127.0.0.1", False), ("169.254.1.1", False), ("224.0.0.1", False),
                     ("0.0.0.0", False), ("192.168.1.3", True), ("10.0.0.5", True),
                     ("::1", False), ("abc", False), ("", False)]:
        check("_usable_ip(%r) == %s" % (ip, want), gui._usable_ip(ip) is want, gui._usable_ip(ip))


# ---------------------------------------------------------------- 2. 默认输出
def test_default_sink():
    section("默认输出回退")
    cases = [
        ("websink", ["websink", "alsa_output.a"], "alsa_output.a"),
        ("websink.monitor", ["websink", "alsa_output.a"], "alsa_output.a"),
        ("alsa_output.gone", ["websink", "alsa_output.a"], "alsa_output.a"),
        ("alsa_output.a", ["websink", "alsa_output.a"], "alsa_output.a"),
        ("", ["websink"], ""),
        ("bluez_headset", ["websink", "alsa_output.a", "bluez_headset"], "bluez_headset"),
    ]
    old_named, old_names = gui._named_default, gui.sink_names
    try:
        for named, sinks, want in cases:
            gui._named_default = lambda n=named: n
            gui.sink_names = lambda s=sinks: s
            got = gui.current_default_sink()
            check("默认输出 %-18s → %s" % (named or "(空)", want), got == want, got)
    finally:
        gui._named_default, gui.sink_names = old_named, old_names


# ---------------------------------------------------------------- 3. 免密
def test_nopass():
    section("免密判定")
    real_info, real_access, real_sudo = gui.helper_port, os.access, gui.sudo
    try:
        gui.os.access = lambda p, m: True
        gui.sudo = lambda cmd, pw=None: (1, "iptables: Bad rule (does a matching rule exist in that chain?).")
        gui.helper_port = lambda: "8900"
        check("规则不在时仍算免密可用（关机丢的只是规则）", gui.nopass_ok(8900) is True)
        check("规则不在时不算已放行", gui.nopass_state(8900)[0] is False)
        check("换端口也不必重装", gui.nopass_ok(8901) is True)

        gui.sudo = lambda cmd, pw=None: (0, "")
        check("规则在时算已放行", gui.nopass_state(8900)[0] is True)

        gui.sudo = lambda cmd, pw=None: (1, "sudo: a password is required")
        check("sudo 拦下助手时判为免密不可用", gui.nopass_ok(8900) is False)

        gui.helper_port = lambda: ""
        check("助手读不到端口时判为不可用", gui.nopass_ok(8900) is False)

        gui.helper_port = lambda: "8900"
        gui.os.access = lambda p, m: False
        check("助手没有执行权限时判为不可用", gui.nopass_ok(8900) is False)
    finally:
        gui.helper_port, gui.os.access, gui.sudo = real_info, real_access, real_sudo

    section("放行失败时用密码兜底")
    real_install = gui.install_nopass
    try:
        gui.os.access = lambda p, m: True
        gui.helper_port = lambda: "8900"
        gui.sudo = lambda cmd, pw=None: (1, "iptables: Bad rule (does a matching rule exist in that chain?).")
        gui.install_nopass = lambda pw, port: True
        ok, err, np_ = gui.grant_port(8900, "pw")
        check("免密放行失败但有密码时会重装并成功", ok is True and np_ is True)

        gui.install_nopass = lambda pw, port: False
        gui.sudo = lambda cmd, pw=None: (0, "") if "iptables" in cmd else (1, "iptables: Bad rule")
        ok, err, np_ = gui.grant_port(8900, "pw")
        check("重装也失败时还能用密码直接插规则", ok is True and np_ is False)

        gui.sudo = lambda cmd, pw=None: (1, "iptables: Bad rule")
        ok, err, np_ = gui.grant_port(8900, None)
        check("没有密码时如实报告放行失败", ok is False and np_ is True)
    finally:
        gui.install_nopass, gui.os.access = real_install, real_access
        gui.helper_port, gui.sudo = real_info, real_sudo


# ---------------------------------------------------------------- 4. 端口
def test_port():
    section("端口占用探测")
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        check("被占用时 port_free 返回 False", gui.port_free(port) is False)
    finally:
        s.close()
    time.sleep(0.2)
    check("释放后 port_free 返回 True", gui.port_free(port) is True)


# ---------------------------------------------------------------- 5. HTTP
def start_server():
    srv.BASE = HERE
    srv.TOKEN = TOKEN
    srv.BC.active = 0
    srv.BC.total_bytes = 0
    httpd = srv.ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    httpd.daemon_threads = True
    import threading
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]


def raw_get(port, path, timeout=4):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    conn.request("GET", path)
    r = conn.getresponse()
    return conn, r


def drop(conn, resp):
    """彻底断开一条连接。

    只调 conn.close() 不够：响应对象还持有底层 socket 的 file 对象，
    引用没放掉，FIN 就发不出去，服务端会一直以为客户端还在线。
    """
    for obj in (resp, conn):
        try:
            if obj is not None:
                obj.close()
        except Exception:
            pass


def test_http(port):
    section("HTTP 路由")

    conn, r = raw_get(port, TPATH + "/")
    body = r.read().decode("utf-8", "replace")
    conn.close()
    check("扫码打开的首页返回 200", r.status == 200, r.status)
    check("首页是 UTF-8 HTML", "text/html" in (r.getheader("Content-Type") or ""))
    check("页面标题是「手机出声」", "<title>手机出声</title>" in body)

    need = ["startBtn", "sleepBtn", "status", "buf", "target", "kb",
            "drops", "out", "sleep", "sleepInner", "clock", "sec"]
    missing = [i for i in need if ('id="%s"' % i) not in body]
    check("页面元素齐全（app.js 依赖的 id）", not missing, missing)
    # 「音频块」是给调试看的，用户看不懂；面板标签要用能读懂的说法
    check("面板标签面向普通用户",
          "目标缓冲" in body and "卡顿次数" in body and "音频块" not in body)
    check("说明里交代了三档的取舍", "更跟手" in body and "最不容易断" in body)
    check("页面用相对路径引用 app.js（保住 token 前缀）", 'src="app.js"' in body)
    check("页面内嵌品牌图标", "data:image/png;base64," in body)
    m_icon = re.search(r'data:image/png;base64,([A-Za-z0-9+/=]+)', body)
    check("内嵌图标数据完整", bool(m_icon) and len(m_icon.group(1)) > 1000,
          len(m_icon.group(1)) if m_icon else 0)

    conn, r = raw_get(port, TPATH + "/app.js")
    js = r.read().decode("utf-8", "replace")
    conn.close()
    check("app.js 返回 200", r.status == 200, r.status)
    check("app.js 是 javascript", "javascript" in (r.getheader("Content-Type") or ""))
    check("app.js 有内容", len(js) > 5000, len(js))

    conn, r = raw_get(port, TPATH + "/ping")
    ping = r.read().decode()
    conn.close()
    m = re.match(r"^ok (\d+) v(\S+) (\d+)$", ping)
    check("/ping 格式为 ok <bytes> v<ver> <active>", bool(m), ping)
    check("/ping 报告的连接数是 0", bool(m) and m.group(3) == "0", ping)

    conn, r = raw_get(port, TPATH + "/nope")
    r.read()
    conn.close()
    check("未知路径返回 404", r.status == 404, r.status)

    section("路径穿越")
    for bad in ("/../gui.py", "/..%2fgui.py", "/web/../../gui.py", "/%2e%2e/gui.py"):
        conn, r = raw_get(port, TPATH + bad)
        r.read()
        conn.close()
        check("拒绝 %s" % bad, r.status == 404, r.status)


def test_access(port):
    section("随机 token 访问控制")
    for path in ("/", "/index.html", "/app.js", "/ping", "/pcm",
                 "/wrong-token/", "/" + TOKEN + "../gui.py"):
        conn, r = raw_get(port, path)
        r.read()
        conn.close()
        check("无 token / 错 token 拒绝 %s" % path, r.status == 404, r.status)

    conn, r = raw_get(port, "/" + TOKEN)
    r.read()
    conn.close()
    check("/<token> 少尾斜杠时重定向", r.status == 301 and
          (r.getheader("Location") or "") == TPATH + "/",
          (r.status, r.getheader("Location")))

    conn, r = raw_get(port, TPATH + "/")
    r.read()
    conn.close()
    check("正确 token 打开首页", r.status == 200, r.status)

    # 重启换 token：旧链接应当立刻失效
    old = srv.TOKEN
    try:
        srv.TOKEN = "another-token"
        conn, r = raw_get(port, TPATH + "/")
        r.read()
        conn.close()
        check("换 token 后旧链接失效", r.status == 404, r.status)
        conn, r = raw_get(port, "/another-token/")
        r.read()
        conn.close()
        check("换 token 后新链接可用", r.status == 200, r.status)
    finally:
        srv.TOKEN = old


def test_new_token():
    section("一次性 token 生成")
    a, b = gui.new_token(), gui.new_token()
    check("每次生成都不同", a != b)
    check("固定 8 位 token（方便手输）", len(a) == 8, len(a))
    check("只含大写字母和数字（手输不切大小写）",
          all(c in gui.TOKEN_ALPHABET for c in a), a)
    check("避开 0/O/1/I/L 易混字符", not any(c in "0O1IL" for c in a), a)


def test_stream(port):
    section("音频流接口")
    conn, r = raw_get(port, TPATH + "/pcm")
    check("/pcm 返回 200", r.status == 200, r.status)
    check("/pcm 用 chunked 传输", (r.getheader("Transfer-Encoding") or "") == "chunked")
    fmt = r.getheader("X-Audio-Format") or ""
    check("/pcm 声明了音频格式", "s16le" in fmt and "48000" in fmt, fmt)
    drop(conn, r)
    time.sleep(1.6)          # 服务端最长 1 秒发现对端已走
    check("断开后连接数归零", srv.BC.active == 0, srv.BC.active)

    # 两个客户端同时连：服务端要能同时持有
    c1, r1 = raw_get(port, TPATH + "/pcm")
    c2, r2 = raw_get(port, TPATH + "/pcm")
    time.sleep(0.3)
    check("两个客户端可同时连接", srv.BC.active == 2, srv.BC.active)
    drop(c1, r1)
    drop(c2, r2)
    time.sleep(1.6)
    check("都断开后连接数回到 0", srv.BC.active == 0, srv.BC.active)


# ---------------------------------------------------------------- 5.5 启停循环
def test_restart_pump():
    section("采集启停循环")

    class FakePopen:
        """假 pacat：一启动就有一批固定数据可读。"""

        def __init__(self, *a, **k):
            self.stdout = io.BytesIO(b"\x11" * 4096)

        def poll(self):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    real = srv.subprocess.Popen
    srv.subprocess.Popen = FakePopen
    try:
        b = srv.Broadcaster("fake.monitor")
        b.start()
        time.sleep(0.2)
        first = b.total_bytes

        b.stop()
        stopped = b.running

        b.total_bytes = 0
        b.start()
        time.sleep(0.2)
        second = b.total_bytes
        b.stop()
    finally:
        srv.subprocess.Popen = real

    check("首次启动能收到音频", first > 0, first)
    check("停止后 running 归为 False", stopped is False)
    # 这条是回归重点：stop() 把 running 置 False，start() 没复位的话
    # 新起的抓取线程会立刻退出，于是「手机显示在播，但一点声音都没有」
    check("停止后立刻重启，仍能收到音频", second > 0, second)


# ---------------------------------------------------------------- 5.6 停流
def test_stream_stop():
    section("停止时流要主动结束")

    class EndlessPacat:
        """模拟一直在出数据的采集进程。"""

        class _Out:
            def read(self, n):
                time.sleep(0.01)
                return b"\x00" * n

        def __init__(self, *a, **k):
            self.stdout = EndlessPacat._Out()

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    real = srv.subprocess.Popen
    srv.subprocess.Popen = EndlessPacat
    httpd = None
    try:
        srv.BC.device = "fake.monitor"
        srv.BC.start()
        time.sleep(0.3)

        httpd = srv.ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
        httpd.daemon_threads = True
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        conn.request("GET", TPATH + "/pcm")
        r = conn.getresponse()
        got = len(r.read(4096))
        check("停流前能收到音频", got > 0, got)
        # 声明了 close，浏览器才不会把连接放回池子里复用 —— 一旦复用，
        # 手机端重连会绕过已关闭的端口，页面假装「正在播放」但没有声音
        check("音频流声明不复用连接",
              (r.getheader("Connection") or "").lower() == "close",
              r.getheader("Connection"))

        t0 = time.time()
        srv.BC.stop()
        r.read()                 # 流应当到这里就结束
        dt = time.time() - t0
        conn.close()

        # 不断开的话，手机那边会一直停在「正在播放」且没声音
        check("停止后客户端立刻收到流结束", dt < 3.0, "耗时 %.2fs" % dt)
        check("停止后在线连接数归零", srv.BC.active == 0, srv.BC.active)
    finally:
        srv.subprocess.Popen = real
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()


# ---------------------------------------------------------------- 5.7 采集进程半路死亡
def test_pump_death():
    section("采集进程退出要释放所有流")

    class EofPacat:
        """模拟 pacat 半路退出：吐一点数据就 EOF。"""

        class _Out:
            def __init__(self):
                self.n = 0

            def read(self, n):
                self.n += 1
                if self.n <= 2:
                    return b"\x00" * n
                return b""

        def __init__(self, *a, **k):
            self.stdout = EofPacat._Out()

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    real = srv.subprocess.Popen
    srv.subprocess.Popen = EofPacat
    try:
        b = srv.Broadcaster("fake.monitor")
        b.start()
        q = b.attach()
        deadline = time.time() + 2.0
        last = "TIMEOUT"
        while time.time() < deadline:
            try:
                item = q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                last = None
                break
        check("采集进程死亡后，客户端收到结束标记而不是干等", last is None, last)
        check("采集进程死亡后 running 归位", b.running is False)
        # 死亡后再接的新客户端也应立刻拿到结束标记，而不是挂到超时
        q2 = b.attach()
        try:
            check("停止后再连接立刻拿到结束标记", q2.get(timeout=0.2) is None)
        except queue.Empty:
            check("停止后再连接立刻拿到结束标记", False, "等了 0.2s 没有数据")
    finally:
        srv.subprocess.Popen = real


# ---------------------------------------------------------------- 5.8 队列满时的停止标记
def test_stop_full_queue():
    section("队列塞满也要送达停止标记")

    b = srv.Broadcaster("fake.monitor")
    q = b.attach()
    while True:
        try:
            q.put_nowait(b"x" * 100)
        except queue.Full:
            break
    b.stop()
    last = "EMPTY"
    while True:
        try:
            item = q.get_nowait()
        except queue.Empty:
            break
        last = item
    # 队列满时也必须把结束标记塞进去，否则客户端永远停在「正在播放」
    check("满队列客户端收到停止标记", last is None, repr(last))


# ---------------------------------------------------------------- 5.9 旧线程晚醒竞态
def test_stale_pump_generation():
    section("上一代采集线程晚醒不得干扰新一轮")

    class Proc1:
        """第一轮：read 长时间阻塞后 EOF（线程晚醒）。"""

        class _Out:
            def read(self, n):
                time.sleep(0.4)
                return b""

        def __init__(self, *a, **k):
            self.stdout = Proc1._Out()

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    class Proc2:
        """第二轮：持续出数据。"""

        class _Out:
            def read(self, n):
                time.sleep(0.01)
                return b"\x00" * n

        def __init__(self, *a, **k):
            self.stdout = Proc2._Out()

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    seq = [Proc1(), Proc2()]
    real = srv.subprocess.Popen
    srv.subprocess.Popen = lambda *a, **k: seq.pop(0)
    try:
        b = srv.Broadcaster("fake.monitor")
        b.start()                 # 一代线程卡在 read
        b.stop()                  # 复位 + 换代
        b.start()                 # 二轮开始供数
        q = b.attach()
        time.sleep(0.9)           # 一代线程此刻晚醒
        running_ok = b.running
        item = None
        try:
            item = q.get(timeout=0.2)
        except queue.Empty:
            pass
        b.stop()
        check("晚醒的旧线程没有停掉新一轮采集", running_ok is True)
        # 旧线程若无代际校验，会在这里塞进 None，把新客户端打成「连上就没声」
        check("新一轮客户端正常收到音频数据", item is not None, repr(item))
    finally:
        srv.subprocess.Popen = real


# ---------------------------------------------------------------- 5.10 红线静态检查
def test_guardrails():
    section("防回归红线检查")
    src = open(os.path.join(HERE, "gui.py"), encoding="utf-8").read()
    check("gui.py 不使用 createfilehandler", "createfilehandler" not in src)
    check("gui.py 不使用 signal.set_wakeup_fd", "set_wakeup_fd" not in src)
    check("gui.py 使用纯 after 心跳保证信号可达", "def _beat" in src)
    js = open(os.path.join(HERE, "app.js"), encoding="utf-8").read()
    check("按钮不再把 click 事件当成 autoRetry", "onclick = manualStart" in js)
    check("stop() 会撤销排队中的自动重连", "clearTimeout(retryTimer)" in js)


# ---------------------------------------------------------------- 5.11 单实例
def test_single_instance():
    section("单实例锁")
    path = os.path.join(tempfile.mkdtemp(), "lock")
    fd = gui.acquire_instance_lock(path)
    check("第一个实例能拿到锁", isinstance(fd, int), fd)
    check("第二个实例被拦住", gui.acquire_instance_lock(path) is False)
    if isinstance(fd, int):
        os.close(fd)
        gui._LOCK_FD = None
    fd2 = gui.acquire_instance_lock(path)
    check("锁释放后可以再次启动", isinstance(fd2, int), fd2)
    if isinstance(fd2, int):
        os.close(fd2)
        gui._LOCK_FD = None


# ---------------------------------------------------------------- 5.12 虚拟输出参数
def test_load_sink_args():
    section("虚拟输出采样率")
    calls = []

    class R:
        returncode = 0
        stderr = ""

    real = gui.pactl
    gui.pactl = lambda *a: (calls.append(a) or R())
    try:
        gui.load_sink()
    finally:
        gui.pactl = real
    args = calls[0] if calls else ()
    check("load-module 指定 48kHz", "rate=48000" in args, args)
    check("load-module 指定双声道 s16le",
          "channels=2" in args and "format=s16le" in args, args)


# ---------------------------------------------------------------- 5.13 收尾归属
def test_teardown_scope():
    section("收尾只清本进程的虚拟输出")
    names = ("pactl", "unload_sink", "sink_names", "sink_inputs", "current_default_sink")
    real = {n: getattr(gui, n) for n in names}
    calls = []

    class Dummy:
        pass

    gui.pactl = lambda *a: (calls.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    gui.unload_sink = lambda: calls.append(("unload_sink",))
    gui.sink_names = lambda: ["alsa_output.a"]
    gui.sink_inputs = lambda: ["42"]
    gui.current_default_sink = lambda sinks=None: "alsa_output.a"
    try:
        d = Dummy()
        d.keepalive = None
        d.zero = None
        d.audio_owned = False
        d.prev_sink = "alsa_output.a"
        gui.App._teardown_audio(d)
        check("没加载过 sink 时不碰音频", not calls, calls)

        d.audio_owned = True
        calls.clear()
        gui.App._teardown_audio(d)
        keys = [c[0] for c in calls]
        check("加载过才卸载并还原",
              "unload_sink" in keys and ("set-default-sink", "alsa_output.a") in calls, calls)
        check("播放流被搬回真实声卡",
              ("move-sink-input", "42", "alsa_output.a") in calls, calls)

        # 会话中拔掉耳机：prev_sink 失效，必须回退到当前真实声卡
        d2 = Dummy()
        d2.keepalive = None
        d2.zero = None
        d2.audio_owned = True
        d2.prev_sink = "bluez_gone"
        calls.clear()
        gui.App._teardown_audio(d2)
        check("prev_sink 失效时回退当前默认输出",
              ("set-default-sink", "alsa_output.a") in calls, calls)
    finally:
        for n, f in real.items():
            setattr(gui, n, f)


# ---------------------------------------------------------------- 5.14 清除免密
def test_drop_nopass():
    section("清除免密时删规则")
    real = {n: getattr(gui, n) for n in ("sudo",)}
    calls = []
    state = {"present": True, "unknown": False}

    def fake_sudo(args, password=None, timeout=40):
        calls.append(list(args))
        if args[0] == gui.HELPER:
            if "deny" in args:
                state["present"] = False
            return 0, ""
        if args[:2] == ["iptables", "-C"]:
            if state["unknown"]:
                return 1, "sudo: 需要密码"
            if state["present"]:
                return 0, ""
            return 1, "iptables: Bad rule (does a matching rule exist in that chain?)"
        if args[:2] == ["iptables", "-D"]:
            if state["unknown"]:
                return 1, "sudo: 需要密码"
            if state["present"]:
                state["present"] = False
                return 0, ""
            return 1, "iptables: Bad rule (does a matching rule exist in that chain?)"
        return 0, ""

    try:
        gui.sudo = fake_sudo

        # 助手认得端口参数，交给它删
        state.update(present=True, unknown=False)
        calls.clear()
        ok = gui._drop_nopass("pw", 8935)
        check("用 helper deny 删端口规则",
              any(a[0] == gui.HELPER and "deny" in a for a in calls), calls)
        check("helper 删掉后不重复直接删",
              not any(a[:2] == ["iptables", "-D"] for a in calls), calls)
        check("helper 删掉后返回成功", ok is True)

        # 助手返回 0 但规则还在：必须补一次直接删
        def lying_sudo(args, password=None, timeout=40):
            calls.append(list(args))
            if args[0] == gui.HELPER:
                return 0, ""
            if args[:2] == ["iptables", "-C"]:
                return (0, "") if state["present"] else (1, "iptables: Bad rule")
            if args[:2] == ["iptables", "-D"]:
                state["present"] = False
                return 0, ""
            return 0, ""
        gui.sudo = lying_sudo
        state.update(present=True, unknown=False)
        calls.clear()
        check("助手谎报成功时补删并最终成功", gui._drop_nopass("pw", 8935) is True)
        check("补删确实又走了一次 iptables -D",
              sum(1 for a in calls if a[:2] == ["iptables", "-D"]) == 1, calls)

        # 规则状态查不了（sudo 拒绝）不能算清除成功
        gui.sudo = fake_sudo
        state.update(present=True, unknown=True)
        check("查不了规则时不谎报成功", gui._drop_nopass("pw", 8935) is False)
    finally:
        for n, f in real.items():
            setattr(gui, n, f)


# ---------------------------------------------------------------- 5.15 残留恢复
def test_stale_recovery():
    section("启动清理上次残留")
    names = ("pactl", "port_free", "sink_names", "kill_stale_audio",
             "unload_sink", "sink_inputs", "current_default_sink")
    real = {n: getattr(gui, n) for n in names}
    calls = []
    probed = []
    gui.port_free = lambda p: (probed.append(p) or True)
    gui.sink_names = lambda: ["websink"]
    gui.kill_stale_audio = lambda: calls.append("kill")
    gui.unload_sink = lambda: calls.append("unload")
    gui.sink_inputs = lambda: []
    gui.current_default_sink = lambda sinks=None: "alsa_output.a"
    gui.pactl = lambda *a: (calls.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    try:
        check("有残留时执行清理", gui.recover_stale_audio(8935) is True)
        check("按调用方给的端口做占用判断", probed == [8935], probed)
        check("先杀孤儿进程再卸载",
              calls[:2] == ["kill", "unload"], calls)
        check("默认输出还给真实声卡",
              ("set-default-sink", "alsa_output.a") in calls, calls)

        calls.clear()
        gui.port_free = lambda p: False
        check("端口已被占用时不碰残留", gui.recover_stale_audio() is False and not calls, calls)

        gui.port_free = lambda p: True
        gui.sink_names = lambda: ["alsa_output.a"]
        check("没有残留时什么都不做", gui.recover_stale_audio() is False and not calls, calls)
    finally:
        for n, f in real.items():
            setattr(gui, n, f)


# ---------------------------------------------------------------- 5.16 前端语法
def test_js_syntax():
    section("前端语法")
    node = shutil.which("node")
    if not node:
        print("  --   没有 node，跳过 app.js 语法检查")
        return
    p = subprocess.run([node, "--check", os.path.join(HERE, "app.js")],
                       capture_output=True, text=True, timeout=20)
    check("app.js 通过 node --check", p.returncode == 0,
          (p.stderr or p.stdout)[-300:])


# ---------------------------------------------------------------- 6. 参数
def test_args():
    section("启动参数校验")
    cases = [
        (["--port", "0"], 0, True),
        (["--port", "65536"], 0, True),
        (["--port", "-1"], 0, True),
        (["--port", "abc"], 0, True),
        (["--port"], 0, True),
        ([], 8900, False),
        (["--port", "1"], 1, False),
        (["--port", "65535"], 65535, False),
        (["--port", "8901"], 8901, False),
    ]
    for argv, want_port, want_err in cases:
        port, skip, err = gui.parse_args(argv)
        ok = port == want_port and bool(err) is want_err
        check("%-22s → 端口=%s 报错=%s" % (" ".join(argv) or "(无参数)", port, bool(err)), ok)
    check("--no-port-allow 被识别", gui.parse_args(["--no-port-allow"])[1] is True)


def test_theme():
    section("两端视觉一致")
    html = open(os.path.join(HERE, "index.html"), encoding="utf-8").read()
    css = set(c.lower() for c in re.findall(r"#[0-9a-fA-F]{6}", html))
    desk = set(c.lower() for c in (gui.BG, gui.PANEL, gui.BORDER, gui.FG, gui.MUTED,
                                   gui.DIM, gui.ACCENT, gui.ACCENT_D, gui.GOOD,
                                   gui.WARN, gui.BAD))
    missing = sorted(desk - css)
    check("桌面端 11 个色值全部出现在移动端 CSS 里", not missing, missing)

    # 黑屏那层故意用更暗的灰（OLED 上才够黑），属于合理例外
    extra = sorted(css - desk - {"#000000", "#2e2e2e", "#282828", "#1a1a1a"})
    check("移动端没有引入色板之外的杂色", not extra, extra)

    check("移动端字体与桌面端同源（Noto Sans CJK SC）", "Noto Sans CJK SC" in html)
    check("窗口图标与页面图标同一份数据",
          "data:image/png;base64," in html and len(gui.PNG_B64) > 1000)


# ---------------------------------------------------------------- 6.5 桌面图标
def test_shortcut():
    section("桌面图标自愈")
    d = tempfile.mkdtemp()
    p = gui.ensure_desktop_shortcut(d)
    ok = bool(p) and os.path.exists(p)
    check("桌面没有图标时会创建", ok, p)
    if not ok:
        return

    body = open(p, encoding="utf-8").read()
    check("文件里 Exec/Icon/Path 齐全",
          all(k in body for k in ("Exec=", "Icon=", "Path=")))
    check("写出来的文件可执行", os.access(p, os.X_OK))
    check("重复调用不会重复创建", gui.ensure_desktop_shortcut(d) == "")

    os.chmod(p, 0o644)
    gui.ensure_desktop_shortcut(d)
    check("执行位被弄丢能补回", os.access(p, os.X_OK))

    # 程序被搬走（Exec 指向的文件不存在）→ 应该重写
    with open(p, "w", encoding="utf-8") as f:
        f.write(body.replace("Exec=", "Exec=/nowhere/gone\n#"))
    check("目标程序不见了会重写", gui.ensure_desktop_shortcut(d) != "")

    check("图标写在用户目录，不落在程序文件夹",
          gui.icon_file().startswith(os.path.expanduser("~")))
    check("程序文件夹里没有运行时产物",
          not os.path.exists(os.path.join(os.path.dirname(HERE), "icon.png")))


# ---------------------------------------------------------------- 7. 窗口
def test_window():
    section("窗口启动与关窗")
    # 默认不跑：这个环境里 DISPLAY 常常指向真实桌面，一跑就在用户眼前弹窗
    if os.environ.get("PA_TEST_GUI") != "1":
        print("  --   未设置 PA_TEST_GUI=1，跳过")
        return
    disp = os.environ.get("DISPLAY", "")
    if not disp or disp in (":0", ":0.0"):
        print("  --   DISPLAY 指向真实桌面（%s），跳过" % (disp or "空"))
        return
    code = r'''
import sys
sys.path.insert(0, %r)
import tkinter as tk
import gui


class FakeMB:
    """替掉真弹窗，否则测试会卡在人点不了的地方。"""

    def __init__(self):
        self.calls = 0
        self.answer = False

    def askyesno(self, *a, **k):
        self.calls += 1
        return self.answer


mb = FakeMB()
gui.messagebox = mb
B = gui.srvmod.BC

root = tk.Tk()
app = gui.App(root, 8931, True, autostart=False)
root.update()
info = {
    "icon": hasattr(root, "_icon_img") and root._icon_img.width() == 128,
    "w": root.winfo_width(), "h": root.winfo_height(),
    "url": app.lbl_url.cget("text"),
    "state": app.lbl_state.cget("text"),
    "qr_text": len(app.qr.find_all()),
}
app._started("http://192.168.1.3:8931/")
root.update()
info["qr_items"] = len(app.qr.find_all())
info["url_after"] = app.lbl_url.cget("text")
info["btn_after"] = app.btn_main.cget("text")

# 一台手机连上，顺手让统计刷新一次
q = B.attach()
app._tick(app.gen)
root.update()
info["stat_live"] = app.lbl_stat.cget("text")

# 连接中点关闭 → 选「取消」
mb.calls = 0
mb.answer = False
app.on_close()
info["cancel"] = [mb.calls, app.dead, B.active]
info["after_cancel"] = app.lbl_state.cget("text")

# 连接中点关闭 → 选「确认」
mb.calls = 0
mb.answer = True
app.on_close()
info["confirm"] = [mb.calls, app.dead]
B.detach(q)

# 没有设备连接时关闭：不该弹
root2 = tk.Tk()
app2 = gui.App(root2, 8932, True, autostart=False)
app2._started("http://127.0.0.1:8932/")
root2.update()
mb.calls = 0
mb.answer = True
app2.on_close()
info["nolnk"] = [mb.calls, app2.dead]
print("RESULT", info)
''' % HERE
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    out = p.stdout + p.stderr
    m = re.search(r"RESULT (\{.*\})", out)
    if not m:
        check("窗口能创建", False, out[-300:])
        return
    info = ast.literal_eval(m.group(1))
    check("窗口能创建并有尺寸", info["w"] > 300 and info["h"] > 300, info)
    check("窗口设置了 128px 图标", info["icon"] is True, info)
    check("初始网址是占位符", info["url"] == "—", info["url"])
    check("初始状态是已停止", info["state"] == "已停止", info["state"])
    check("初始二维码区有占位", info["qr_text"] >= 1, info["qr_text"])
    check("注入地址后显示正确", info["url_after"].startswith("http://"), info["url_after"])
    check("二维码已绘制", info["qr_items"] > 20, info["qr_items"])
    check("主按钮切换为「停止」", info["btn_after"] == "停止", info["btn_after"])
    check("连接后统计正常显示", "台手机在听" in info["stat_live"], info["stat_live"])

    section("连接中关闭需确认")
    check("连接中点关闭会弹确认", info["cancel"][0] == 1, info["cancel"])
    check("选「取消」窗口不关、连接保持",
          info["cancel"][1] is False and info["cancel"][2] == 1, info["cancel"])
    check("取消后仍停在运行中", info["after_cancel"] == "运行中", info["after_cancel"])
    check("选「确认」才真正关闭", info["confirm"] == [1, True], info["confirm"])
    check("没有连接时关闭不弹窗", info["nolnk"] == [0, True], info["nolnk"])


# ---------------------------------------------------------------- main
def main():
    print("手机出声 · 自检")
    test_lan_ip()
    test_default_sink()
    test_nopass()
    test_port()

    httpd, port = start_server()
    try:
        test_http(port)
        test_access(port)
        test_stream(port)
    finally:
        httpd.shutdown()
        httpd.server_close()

    test_args()
    test_new_token()
    test_single_instance()
    test_load_sink_args()
    test_teardown_scope()
    test_drop_nopass()
    test_stale_recovery()
    test_js_syntax()
    test_theme()
    test_shortcut()
    test_restart_pump()
    test_stream_stop()
    test_pump_death()
    test_stop_full_queue()
    test_stale_pump_generation()
    test_guardrails()
    test_window()

    print("\n" + "=" * 46)
    print("通过 %d 项，失败 %d 项" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  ✗ " + f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
