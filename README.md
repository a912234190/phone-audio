# 手机出声

把 Linux 电脑的系统声音实时传到手机上播放，让手机变成无线音箱。手机端只需浏览器、零安装，局域网内百毫秒级延迟。

> Stream your Linux desktop audio to your phone's browser over LAN — no app, low latency, QR to connect.

## 特点

- **手机零安装**：扫二维码打开网页，点「开始播放」即可；支持 iPhone / Android 及任意现代浏览器。
- **低延迟裸 PCM**：PulseAudio 虚拟输出 → 采集 48 kHz / 16-bit 立体声 → HTTP chunked 推流 → Web Audio 排程，不做 MP3/AAC 编码，端到端百毫秒级。
- **一次性随机口令**：每次启动生成 8 位随机 token 写进二维码网址，无密码输入；关窗或重启即作废，避免同网段陌生人蹭听。
- **自适应抖动缓冲**：网络稳时自动降低缓冲追低延迟，一旦断流立刻回退；另有低延迟 / 平衡 / 稳定三档手动切换。
- **黑屏防烧屏**：OLED 上纯黑显示 + Wake Lock 防熄屏 + 时钟随机漂移，可揣兜里当音箱用。
- **单文件分发**：PyInstaller 打包自带 Python 运行环境，同架构机器双击即用，无需安装依赖。
- **安全收尾**：关闭窗口或手机停止后自动把默认输出与在播音频流还给电脑，不留后台服务。

## 快速开始

1. 双击可执行文件（或 `python3 src/gui.py`），窗口打开后自动开始工作。
2. 手机连同一 WiFi，扫窗口里的二维码；无法扫码时手动输入窗口显示的网址（含 8 位 token）。
3. 手机页面点「开始播放」，电脑上正常播视频即可。
4. 关闭窗口即停止，声音回到电脑。

首次运行若系统防火墙拦外部连入，会弹窗请求一次登录密码放行 TCP 8900，之后免密。详细使用与排障见 [首次运行.txt](首次运行.txt)。

## 工作原理

```
PulseAudio 虚拟输出 (websink)
        │  pacat 读 monitor，s16le / 48 kHz / 立体声，10 ms 分片
        ▼
Python HTTP 服务（仅监听局域网，路径带随机 token）
        │  HTTP chunked 持续下发
        ▼
手机浏览器 Web Audio（自适应抖动缓冲 + 精确排程）
```

## 从源码运行 / 打包

依赖：`Python 3.8+`、`pulseaudio-utils`（`pacat` / `pactl`）、`python3-tk`、`qrcode`、`Pillow`；打包另需 `pyinstaller`。

```bash
cd src
python3 selftest.py          # 无需手机和声卡的自检
python3 gui.py               # 源码直接运行

# 打包成单文件（aarch64 / x86_64 各按本机架构）
# 排除无关的测试/打包工具链模块，否则 PyInstaller 会多塞进约 1.9MB 无用依赖
# 注意：urllib 是运行必需，不要排除
EXCLUDES="pkg_resources setuptools pip wheel packaging distutils cffi pycparser ply \
  pdb bdb pydoc rlcompleter readline tty termios multiprocessing concurrent \
  webbrowser uuid json xml xmlrpc ftplib netrc getpass cgi cmd code codeop \
  plistlib dataclasses site sitecustomize sysconfig inspect ast dis opcode platform"
ARGS=""
for m in $EXCLUDES; do ARGS="$ARGS --exclude-module=$m"; done
python3 -m PyInstaller --noconfirm --onefile --noconsole --name "手机出声" \
  $ARGS --add-data "index.html:web" --add-data "app.js:web" gui.py
```

## 目录

| 文件 | 作用 |
|---|---|
| `src/gui.py` | 桌面窗口、虚拟输出管理、二维码、端口放行与收尾 |
| `src/server.py` | PCM 采集与 HTTP chunked 广播、token 校验 |
| `src/index.html` / `src/app.js` | 手机端页面与 Web Audio 播放器 |
| `src/icon_data.py` | 内嵌窗口图标 |
| `src/selftest.py` | 无硬件自检（134 项） |

## 许可

MIT
