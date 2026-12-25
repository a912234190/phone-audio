#!/usr/bin/env python3
"""server.py —— 把 PulseAudio 的实时 PCM 直接推给手机浏览器。

链路：虚拟输出(websink) → pacat 读 monitor(原始 s16le/48k/立体声)
      → HTTP chunked 持续下发 → 浏览器 Web Audio 直接排进音频队列。

不走 MP3/AAC 编码，也不用 <audio> 标签的大缓冲，端到端百毫秒级，手机零安装。
平时由 gui.py 直接 import 复用；带参数单独运行可当调试用的命令行服务。
"""
import argparse
import hmac
import os
import queue
import secrets
import select
import signal
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RATE, CHANNELS = 48000, 2
FRAME_BYTES = 2 * CHANNELS      # s16le 立体声 = 4 字节/帧
PACAT_LATENCY_MS = 10           # 采集粒度，必须 ≤ 分片时长，否则数据会成对到达
CHUNK_FRAMES = 480              # 每片 10ms
CHUNK_BYTES = CHUNK_FRAMES * FRAME_BYTES
CHUNK_HEAD = b"%x\r\n" % CHUNK_BYTES
QUEUE_DEPTH = 8                 # 每客户端最多积压 80ms；再多就是延迟，宁可丢
TARGET_BUFFER_MS = 80           # 响应头里的格式声明，供调试探测用
POLL_KEEPALIVE_S = 1            # 静音时的等待粒度；也是发现「对端已走」的最长延迟
VER = "2"                       # 接口版本，/ping 会带上，便于调试

# 每次启动生成一次，放进二维码网址的路径前缀：http://<ip>:<port>/<token>/
# 空 token 一律拒绝（fail-closed），避免任何路径绕过访问控制。
TOKEN = ""

BASE = os.path.dirname(os.path.abspath(__file__))
PIDFILE = ""

_static = {}                     # 文件名 → (mtime+size, 内容)
_static_lock = threading.Lock()


def read_static(name):
    """读静态文件，按 mtime 缓存。

    文件改过（比如手改 app.js）下次请求会自动重新读，行为与每次读盘完全一致，
    只是省掉了没必要的重复 open/read。
    """
    path = os.path.join(BASE, name)
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    with _static_lock:
        hit = _static.get(name)
        if hit and hit[0] == key:
            return hit[1]
    try:
        with open(path, "rb") as f:
            body = f.read()
    except OSError:
        return None
    with _static_lock:
        _static[name] = (key, body)
    return body


def peer_closed(sock):
    """对端是不是已经走了。没有数据可读时用，靠非阻塞 peek 判断，不会误读数据。

    没有这一步的话，手机点「停止播放」只是关掉连接，服务端要等下一次
    有音频写失败才会释放 —— 静音时可能等上好几秒，桌面端就一直以为
    还有手机在听，自动收尾也跟着推迟。
    """
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if not r:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


class Broadcaster:
    """单线程读 pacat，把同一份 PCM 分发给所有已连接的浏览器。"""

    def __init__(self, device):
        self.device = device
        self.clients = set()
        self._snapshot = ()     # clients 的只读快照，泵线程无锁读取
        self.lock = threading.Lock()
        self.proc = None
        self.running = True
        self.gen = 0        # 采集线程代号：只有「当前这一代」退出时才允许做收尾
        self.total_bytes = 0
        self.active = 0     # 当前连接数
        self.ever = False   # 是否连过（没连过就不自动停）
        self.idle = 0       # 连续空闲秒数

    def start(self):
        # stop() 把 running 置成 False 了，重启必须复位：
        # 否则新起的抓取线程一进 while 就退出，客户端连上了却一直收不到数据，
        # 表现就是「手机显示正在播放，但完全没有声音」。
        self.running = True
        self.gen += 1
        mygen = self.gen
        self.proc = subprocess.Popen(
            ["pacat", "--record",
             "--device=" + self.device,
             "--format=s16le",
             "--rate=%d" % RATE,
             "--channels=%d" % CHANNELS,
             "--latency-msec=%d" % PACAT_LATENCY_MS,
             "--raw"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        threading.Thread(target=self._pump, args=(mygen,), daemon=True).start()

    def _signal_end(self):
        """给所有还在等的流放一个 None 结束标记，_stream 收到就正常收尾。

        队列满了不能直接放弃：丢最旧的一片也要把标记塞进去。
        否则卡住的客户端永远收不到结束，页面停在「正在播放」，
        服务端这条流线程也一直挂着。
        """
        with self.lock:
            for q in self.clients:
                try:
                    q.put_nowait(None)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(None)
                    except (queue.Empty, queue.Full):
                        pass

    def _pump(self, mygen):
        read = self.proc.stdout.read
        try:
            while self.running:
                data = read(CHUNK_BYTES)
                if not data:
                    break
                self.total_bytes += len(data)
                # 快照在 attach/detach 时更新，这里直接读，省掉每片一次的加锁
                for q in self._snapshot:
                    try:
                        q.put_nowait(data)
                    except queue.Full:
                        # 客户端一时跟不上：丢最旧的一片，保住连接和新数据。
                        # 直接踢掉客户端会让它收不到数据却不报错，页面表现为莫名卡住。
                        try:
                            q.get_nowait()
                            q.put_nowait(data)
                        except (queue.Empty, queue.Full):
                            pass
        except (OSError, ValueError):
            pass       # 管道被关（进程被杀）：按退出处理
        # 只有「当前这一代」线程退出才收尾。上一轮的旧线程晚醒一步时，
        # 绝不能反过来停掉新一轮采集、或给新客户端发结束标记——
        # 那是「停止后立刻再启动就没声音」的竞态根源。
        with self.lock:
            if mygen != self.gen:
                return
            self.running = False
        # pacat 半路死了（设备被卸、崩溃）也必须收尾：不发结束标记的话，
        # 所有已连接的浏览器永远收不到数据也不报错，一直卡在「正在播放」，
        # 桌面端的空闲看门狗也因此等不到 active 归零。
        self._signal_end()

    def attach(self):
        q = queue.Queue(maxsize=QUEUE_DEPTH)
        with self.lock:
            if not self.running:
                # 采集已经停了：新连接直接拿到结束标记，别挂在那里干等，
                # 否则手机要一直等到 1 秒轮询才发现对端没数据。
                q.put_nowait(None)
            self.clients.add(q)
            self._snapshot = tuple(self.clients)
            self.active = len(self.clients)
            self.ever = True
            self.idle = 0
        return q

    def detach(self, q):
        with self.lock:
            self.clients.discard(q)
            self._snapshot = tuple(self.clients)
            self.active = len(self.clients)

    def reset(self):
        """同一进程里重新启动前清掉上一轮的连接与计数。"""
        with self.lock:
            stale = self._snapshot
            self.clients.clear()
            self._snapshot = ()
            self.active = 0
            self.total_bytes = 0
            self.ever = False
            self.idle = 0
        for q in stale:
            try:
                q.put_nowait(None)      # 上一轮还在线的流，让它们自己收尾
            except Exception:
                pass

    def stop(self):
        self.running = False
        # 递增代号：此刻还堵在 read() 里的旧抓取线程醒来后发现自己过期，
        # 直接返回，不会把新一轮的 running 打翻、也不会给新客户端发结束标记。
        self.gen += 1
        # 放走所有还在等的流，否则手机会一直停在「正在播放」
        self._signal_end()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


BC = Broadcaster("websink.monitor")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PhoneAudioWeb/1.0"
    # 空闲的 keep-alive 连接 30 秒自动断开。手机异常掉线（拔电、走出 WiFi）
    # 时不会发 FIN，不设超时的话这条处理线程会永远阻塞在 recv 上，
    # 反复断连几次就把服务线程耗光，新手机再也连不上。
    # /pcm 流线程每 10ms 就写一次，取的是队列不是 socket，不受影响。
    timeout = 30

    def log_message(self, *args):
        pass

    def _send(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, name, ctype):
        body = read_static(name)
        if body is None:
            return self.send_error(404)
        self._send(body, ctype)

    def do_GET(self):
        raw = self.path.split("?", 1)[0]
        # 访问控制：路径第一段必须等于本次启动的随机 token。
        # 定长比较避免按字符试探；TOKEN 为空时拒绝一切请求。
        parts = raw.lstrip("/").split("/", 1)
        if not TOKEN or not hmac.compare_digest(
                parts[0].encode("utf-8"), TOKEN.encode("utf-8")):
            return self.send_error(404)
        # 少了尾斜杠的 /<token> 要补一个重定向，否则手机端相对路径
        # app.js / pcm 会相对到根路径，把 token 丢掉。
        if len(parts) == 1 and not raw.endswith("/"):
            self.send_response(301)
            self.send_header("Location", "/" + TOKEN + "/")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        path = "/" + parts[1] if len(parts) > 1 else "/"
        if path in ("/", "/index.html"):
            return self._file("index.html", "text/html; charset=utf-8")
        if path == "/app.js":
            return self._file("app.js", "application/javascript; charset=utf-8")
        if path == "/ping":
            return self._send(b"ok %d v%s %d" % (BC.total_bytes, VER.encode(), BC.active), "text/plain")
        if path != "/pcm":
            return self.send_error(404)
        self._stream()

    def _stream(self):
        try:
            self.connection.setsockopt(6, 1, 1)   # IPPROTO_TCP, TCP_NODELAY
        except OSError:
            pass

        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store, no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        # 明确告诉浏览器这条连接用完就别留着。否则流结束后浏览器会把连接放回
        # keep-alive 池，手机端一重连就复用这条旧连接，绕过已经关闭的监听端口，
        # 于是明明电脑端停了，手机却又「连上」了 —— 页面变回正在播放却没声音。
        self.send_header("Connection", "close")
        self.send_header("X-Audio-Format", "s16le;rate=%d;channels=%d;buffer_ms=%d"
                         % (RATE, CHANNELS, TARGET_BUFFER_MS))
        self.end_headers()
        self.close_connection = True

        q = BC.attach()
        wf = self.wfile          # 每 10ms 走一次，别反复从 self 上取属性
        sock = self.connection
        heads = {CHUNK_BYTES: CHUNK_HEAD}   # 分片长度 → chunked 头，避免每片重复格式化
        try:
            while True:
                try:
                    data = q.get(timeout=POLL_KEEPALIVE_S)
                except queue.Empty:
                    # 没声音可发的时候顺手看一眼对端还在不在，别干等着写失败
                    if peer_closed(sock):
                        break
                    continue
                if data is None:
                    break           # 广播器停了：把这条流正常结束掉
                n = len(data)
                head = heads.get(n)
                if head is None:
                    head = heads[n] = b"%x\r\n" % n
                # 一次 write 发完整个分片：wbufsize=0，拆成多次会多出 2 倍 sendall
                # 系统调用；join 只分配一次，避免对每片 audio 做两次 bytes 拷贝。
                wf.write(b"".join((head, data, b"\r\n")))
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            BC.detach(q)
            # 补上 chunked 的终止块。少了它浏览器只能等 socket 断开才知道流完了，
            # 前端就一直挂着「正在播放」不回收。
            try:
                wf.write(b"0\r\n\r\n")
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", required=True, help="监听地址，0.0.0.0 表示全部网卡")
    ap.add_argument("--port", type=int, default=8900)
    ap.add_argument("--device", default="websink.monitor")
    ap.add_argument("--pidfile", default="", help="把自身 PID 写到该文件，供调用方回收")
    ap.add_argument("--idle-stop", type=int, default=6,
                    help="所有手机断开后静默多少秒自动收尾（0=不自动停）")
    ap.add_argument("--token", default="", help="访问令牌（留空则每次启动随机生成）")
    args = ap.parse_args()

    # 自成会话/进程组：调用方用 kill -TERM -<pid> 能连同 pacat 一起带走。
    # 必须在 fork 子进程之前调用，否则 pacat 不在这个组里。
    try:
        os.setsid()
    except OSError:
        pass

    # 兜底：调用方被 SIGKILL（收不到任何信号）时，父进程一消失就让本进程退出。
    try:
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, 15)   # PR_SET_PDEATHSIG, SIGTERM
    except Exception:
        pass

    global PIDFILE, TOKEN
    PIDFILE = args.pidfile or ""
    TOKEN = args.token or secrets.token_urlsafe(16)
    if PIDFILE:
        os.makedirs(os.path.dirname(PIDFILE), exist_ok=True)
        with open(PIDFILE, "w") as f:
            f.write(str(os.getpid()))

    BC.device = args.device
    BC.start()

    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    srv.daemon_threads = True

    def shutdown(reason=""):
        BC.stop()
        prev = os.environ.get("PHONE_PREV_SINK", "")
        if prev:
            try:
                subprocess.run(["pactl", "set-default-sink", prev], timeout=2, check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
        if PIDFILE:
            try:
                os.unlink(PIDFILE)
            except OSError:
                pass
        if reason:
            print(reason, flush=True)
        os._exit(0)

    def watchdog():
        """手机点「停止播放」后连接就断了，但电脑还停在虚拟输出上（静音、视频照跑）。
        最后一个连接消失若干秒后自动收尾，把声音还给电脑。"""
        limit = args.idle_stop
        if limit <= 0:
            return
        while True:
            time.sleep(1)
            if BC.ever and BC.active == 0:
                BC.idle += 1
                if BC.idle >= limit:
                    shutdown("（手机已断开，自动收尾）")
            else:
                BC.idle = 0

    def bye(*_):
        # 不能在信号处理器里调 srv.shutdown()：serve_forever() 跑在同一线程，
        # shutdown() 会等它退出，直接死锁。所以关掉 socket 后直接退出。
        try:
            srv.socket.close()
        except Exception:
            pass
        shutdown()

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)

    threading.Thread(target=watchdog, daemon=True).start()
    print("listening http://%s:%d/%s/" % (args.bind, args.port, TOKEN), flush=True)
    try:
        srv.serve_forever()
    finally:
        BC.stop()


if __name__ == "__main__":
    main()
