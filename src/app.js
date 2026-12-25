/* app.js —— 手机端接收电脑实时音频
 *
 * 延迟三段：采集缓冲(10ms，服务端) + 传输分片(10ms) + 抖动缓冲(本文件)。
 * 抖动缓冲不是常数：连续稳定就跑低，一旦断流立刻回退。
 */
const RATE = 48000;
const CH = 2;
const FRAME = 2 * CH;
const S16 = 3.0517578125e-5;    // 1/32768，s16 定点转浮点
const EMPTY = new Uint8Array(0);

// ?buf=60        指定自适应起点（30~200ms），之后仍会自动调整
// ?fixed=60      锁死 60ms，完全关闭自适应 —— 想要低延迟、能接受偶发断续时用
const _qs = new URLSearchParams(location.search);
const INIT_T = Math.min(0.2, Math.max(0.03, (parseFloat(_qs.get('buf')) || 60) / 1000));
const MIN_T = 0.03;
const MAX_T = 0.2;
const _fx = parseFloat(_qs.get('fixed'));
let FIXED_T = (_fx > 0) ? Math.min(0.2, Math.max(0.02, _fx / 1000)) : 0;

let target = FIXED_T || INIT_T;
let floorT = MIN_T;      // 安全下限：断流过说明这个水位撑不住，之后不再往下破
let quietTicks = 0;
let lastUnder = 0;
let lastAdjust = 0;

let ctx = null;
let gainNode = null;
let reader = null;
let running = false;
let playHead = 0;
let uiTimer = null;
let sleeping = false;
let wakeLock = null;
let driftTimer = null;
let clockTimer = null;

const stats = { bytes: 0, underruns: 0, resets: 0 };

const $ = (id) => document.getElementById(id);

// 面板每 250ms 刷新一次，这几个引用固定不变，查一次就够了
const elBuf = $('buf'), elTarget = $('target'), elOut = $('out');
const elKb = $('kb'), elDrops = $('drops');

// 积压上限：超过目标一定幅度就快进，避免越听越晚
const maxBuf = () => target + 0.1;

// 浏览器遇到网络错误给的是英文原文（Failed to fetch / NetworkError…），
// 直接摆出来用户既看不懂也不知道该做什么，这里换成能指导操作的说法。
function friendlyError(e) {
  if (e && e.name === 'TypeError') return '连不上电脑，检查手机和电脑是否还在同一个 WiFi';
  return (e && e.message) || '未知错误';
}

function fmtMs(v) {
  if (!isFinite(v)) return '—';
  return v >= 1000 ? (v / 1000).toFixed(2) + ' s' : Math.round(v) + ' ms';
}

// 环境不支持就别中断流程（Wake Lock、全屏、localStorage 都会时不时缺席）
const safe = (fn) => { try { fn(); } catch (e) {} };

const MODE_BTNS = document.querySelectorAll('.mode');
const highlightMode = (m) => MODE_BTNS.forEach(
  (b) => b.classList.toggle('on', b.getAttribute('data-mode') === m));

/* 档位：把三档预设做成按钮，切换立即生效并记住选择。
 * 低延迟 = 锁 40ms（口型对得上，代价是偶发断续）
 * 平衡   = 自适应（默认，稳定优先）
 * 稳定   = 锁 80ms（几乎不断，代价是多几十毫秒） */
function applyMode(m) {
  if (m === 'low')       { FIXED_T = 0.04; target = 0.04; }
  else if (m === 'high') { FIXED_T = 0.08; target = 0.08; }
  else { m = 'mid'; FIXED_T = 0; target = INIT_T; floorT = MIN_T; quietTicks = 0; }

  if (ctx && running) playHead = ctx.currentTime + target;   // 立即生效，不等自然消化
  try { localStorage.setItem('pa-mode', m); } catch (e) {}

  highlightMode(m);
}

function initModes() {
  for (let i = 0; i < MODE_BTNS.length; i++) {
    MODE_BTNS[i].onclick = function () { applyMode(this.getAttribute('data-mode')); };
  }

  // 网址里显式写了 ?fixed=N，就以它为准：只点亮对应按钮，绝不改写数值
  if (FIXED_T) {
    highlightMode(FIXED_T <= 0.05 ? 'low' : 'high');
    return;
  }

  let want = null;
  try { want = localStorage.getItem('pa-mode'); } catch (e) {}
  applyMode(want === 'low' || want === 'high' ? want : 'mid');
}

/* 自适应：稳就收、抖就退，1.5 秒评估一次。
 * 断流时的水位记成安全下限 floorT，之后不再往下破，
 * 避免在「触底→断流→回弹」里循环；连续稳定 30 秒才让下探 5ms，继续试探更低延迟。 */
function adapt() {
  if (FIXED_T) return;                 // 锁定模式：不调，缓冲就是 FIXED_T
  const now = performance.now();
  if (!lastAdjust) { lastAdjust = now; lastUnder = stats.underruns; return; }
  if (now - lastAdjust < 1500) return;

  if (stats.underruns > lastUnder) {
    target = Math.min(MAX_T, target + 0.04);
    floorT = Math.min(MAX_T, Math.max(floorT, target));
    quietTicks = 0;
  } else {
    quietTicks++;
    if (quietTicks >= 20) {                      // 约 30 秒
      floorT = Math.max(MIN_T, floorT - 0.005);
      quietTicks = 0;
    }
    target = Math.max(floorT, target - 0.012);
  }
  lastUnder = stats.underruns;
  lastAdjust = now;
}

// 4Hz 刷面板，多数数字几秒才变一次：值没变就不碰 DOM，省掉文本节点重建和样式失效检查
const uiCache = {};
function setText(el, key, v) {
  if (uiCache[key] !== v) { el.textContent = v; uiCache[key] = v; }
}

function updateUI() {
  if (!ctx || sleeping) return;
  const bufMs = (playHead - ctx.currentTime) * 1000;
  setText(elBuf, 'buf', fmtMs(bufMs));
  const cls = bufMs > maxBuf() * 1000 ? 'v bad' : bufMs < 20 ? 'v warn' : 'v good';
  if (uiCache.cls !== cls) { elBuf.className = cls; uiCache.cls = cls; }
  setText(elTarget, 'target', fmtMs(target * 1000) + (FIXED_T ? ' 固定' : ''));
  const outMs = ((ctx.outputLatency || ctx.baseLatency || 0)) * 1000;
  setText(elOut, 'out', outMs > 0 ? Math.round(outMs) + ' ms' : '—');
  const kb = stats.bytes / 1024;
  setText(elKb, 'kb', kb >= 1024 ? (kb / 1024).toFixed(1) + ' MB' : kb.toFixed(0) + ' KB');
  setText(elDrops, 'drops', String(stats.resets + stats.underruns));
  adapt();
}

/* 断流后自动重连几次：电脑端点「停止」再点「启动」通常只隔几秒，
   手机端在这段时间里自己接回去，用户不用管。次数用完才退回手动重试。 */
const MAX_RETRY = 8;
let retryLeft = 0;
let retryTimer = null;

/* 必须包一层：直接 onclick = start 会把 click 事件对象当成 autoRetry 传进去，
   手动点「开始播放」也被当成自动重连（显示「重连中…」、失败提示走错分支）。 */
function manualStart() { start(false); }

async function start(autoRetry) {
  if (running) return;
  const btn = $('startBtn');
  btn.disabled = true;
  btn.textContent = autoRetry ? '重连中…' : '连接中…';
  if (autoRetry) {
    $('status').textContent = '正在重连…';
    $('status').className = 'status warnst';
  }

  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    ctx = new AC({ sampleRate: RATE, latencyHint: 'interactive' });
    await ctx.resume();

    gainNode = ctx.createGain();
    gainNode.connect(ctx.destination);

    const res = await fetch('pcm', { cache: 'no-store' });
    if (!res.ok || !res.body) throw new Error('服务器没有返回音频流');
    reader = res.body.getReader();

    stats.bytes = 0; stats.underruns = 0; stats.resets = 0;
    target = FIXED_T || INIT_T; floorT = MIN_T; quietTicks = 0; lastAdjust = 0; lastUnder = 0;
    playHead = ctx.currentTime + target;
    running = true;

    $('sleepBtn').hidden = false;
    $('status').textContent = '正在播放';
    $('status').className = 'status live';
    btn.textContent = '停止';
    btn.disabled = false;
    btn.onclick = stop;

    // pump 里的异常（createBuffer 失败等）不能让 Promise 裸 reject，
    // 否则循环中断而界面还停在「正在播放」，和电脑端一样假死。
    pump().catch(function () {
      if (running) { stop(); retryLeft = MAX_RETRY; start(true); }
    });
    if (uiTimer) clearInterval(uiTimer);
    uiTimer = setInterval(updateUI, 250);
  } catch (e) {
    // 半路上失败必须把 ctx/reader 收干净：自动重连会循环建 AudioContext，
    // 浏览器同页上下文数量有上限（Chrome 约 6 个），泄漏到上限后
    // 就算电脑端恢复了，手机也永远「连接失败」。
    safe(function () { reader && reader.cancel(); }); reader = null;
    safe(function () { ctx && ctx.close(); }); ctx = null; gainNode = null;
    if (autoRetry && retryLeft > 0) {
      retryLeft--;
      $('status').textContent = '正在重连（还剩 ' + retryLeft + ' 次）…';
      $('status').className = 'status warnst';
      retryTimer = setTimeout(function () { start(true); }, 1200);
      return;
    }
    $('status').textContent = '连接失败：' + friendlyError(e);
    $('status').className = 'status error';
    btn.textContent = '重试';
    btn.disabled = false;
  }
}

function stop() {
  running = false;
  // 撤销还在排队的自动重连，否则停止 1.2 秒后它会把播放悄悄拉起来
  if (retryTimer) { clearTimeout(retryTimer); retryTimer = null; }
  exitSleep();
  // 定时器停掉：不停的话停止后仍有 4 次/秒的空转
  if (uiTimer) { clearInterval(uiTimer); uiTimer = null; }
  $('sleepBtn').hidden = true;
  safe(() => reader && reader.cancel());
  safe(() => ctx && ctx.close());
  ctx = null;
  gainNode = null;
  const btn = $('startBtn');
  btn.textContent = '开始播放';
  btn.onclick = manualStart;
  btn.disabled = false;
  $('status').textContent = '已停止 · 电脑端 6 秒后自动关闭';
  $('status').className = 'status';
}

async function pump() {
  let leftover = EMPTY;

  while (running) {
    let value, done;
    try {
      ({ value, done } = await reader.read());
    } catch (e) {
      done = true;
    }
    if (done) break;
    if (!value || value.length === 0) continue;

    let buf;
    if (leftover.length) {
      buf = new Uint8Array(leftover.length + value.length);
      buf.set(leftover, 0);
      buf.set(value, leftover.length);
    } else {
      buf = value;
    }

    const usable = buf.length - (buf.length % FRAME);
    leftover = usable < buf.length ? buf.slice(usable) : EMPTY;
    if (usable > 0) {
      enqueue(buf.subarray(0, usable));
      stats.bytes += usable;
    }
  }

  if (running) {
    // 服务端主动结束了流（电脑端点停止 / 重启）：先收干净，再自己接回去
    stop();
    retryLeft = MAX_RETRY;
    start(true);
  }
}

function enqueue(u8) {
  if (!ctx) return;
  // 先判积压再分配缓冲：要丢的这一片不必做 10ms 采样转换
  const now = ctx.currentTime;
  const ahead = playHead - now;
  if (ahead > maxBuf()) {
    playHead = now + target;     // 积压过多：跳到目标位置，宁可丢一点
    stats.resets++;
    return;
  }
  if (ahead < 0) {
    playHead = now + 0.03;       // 断流：从当前时刻接上
    stats.underruns++;
  }

  const frames = u8.length / FRAME;
  const ab = ctx.createBuffer(CH, frames, RATE);
  const L = ab.getChannelData(0);
  const R = ab.getChannelData(1);

  /* 每秒转换 96000 个采样点。Int16Array 视图比逐点 DataView.getInt16 快 2~3 倍；
     PCM 是小端，x86/ARM 也是小端，可以这样直接读。 */
  if (u8.byteOffset % 2 === 0) {
    const s = new Int16Array(u8.buffer, u8.byteOffset, frames * CH);
    for (let i = 0; i < frames; i++) {
      L[i] = s[i * CH] * S16;
      R[i] = s[i * CH + 1] * S16;
    }
  } else {
    const dv = new DataView(u8.buffer, u8.byteOffset, u8.byteLength);
    for (let i = 0; i < frames; i++) {
      L[i] = dv.getInt16(i * FRAME, true) * S16;
      R[i] = dv.getInt16(i * FRAME + 2, true) * S16;
    }
  }

  const src = ctx.createBufferSource();
  src.buffer = ab;
  src.connect(gainNode);
  src.start(playHead);
  playHead += frames / RATE;
}


/* ---------- 黑屏防烧屏 ----------
 * 网页没法真的"关屏"：页面一旦不可见，浏览器会挂起它，声音就断了。
 * 所以这里退一步——把整页压成纯黑（OLED 上黑像素不发光），
 * 再用 Wake Lock 阻止系统自动熄屏（熄屏同样会挂起页面）。
 * 剩下一个极暗的时钟，定时随机漂移，避免它自己在固定位置留下残影。
 */
const sleepEl = $('sleep');
const sleepInner = $('sleepInner');
const clockEl = $('clock');
const secEl = $('sec');

const p2 = (n) => String(n).padStart(2, '0');

function tickClock() {
  const d = new Date();
  clockEl.textContent = p2(d.getHours()) + ':' + p2(d.getMinutes());
  secEl.textContent = p2(d.getSeconds());
}

/* 防烧屏漂移：每 6 秒走一小步（横向 3~7px、纵向 4~11px），累计不出 ±15/±24 px，
 * 触边折返。单步位移小到不影响读时间。 */
let driftX = 0, driftY = 0;
const LIM_X = 15, LIM_Y = 24;

function walk(v, lim, lo, hi) {
  const step = (lo + Math.random() * (hi - lo)) * (Math.random() < 0.5 ? -1 : 1);
  let next = v + step;
  // 镜面反弹：越过边界就按边界对称折回，位移仍是一小步。
  // 直接取反（-next）会让元素从 +14 瞬移到 -15，横跨整个屏幕，很突兀。
  if (next > lim) next = 2 * lim - next;
  else if (next < -lim) next = -2 * lim - next;
  // 贴边折返有可能正好折回原处（位移≈0），那样这一拍就白走了 —— 改走反方向。
  if (Math.abs(next - v) < 2) {
    next = Math.max(-lim, Math.min(lim, v - step));
  }
  return next;
}

function drift() {
  driftX = walk(driftX, LIM_X, 3, 7);
  driftY = walk(driftY, LIM_Y, 4, 11);
  sleepInner.style.transform =
    'translate(' + driftX.toFixed(1) + 'px,' + driftY.toFixed(1) + 'px)';
}

async function acquireWakeLock() {
  if (!('wakeLock' in navigator)) return;
  try { wakeLock = await navigator.wakeLock.request('screen'); } catch (e) { /* 不支持就算了 */ }
}

function releaseWakeLock() {
  safe(() => wakeLock && wakeLock.release());
  wakeLock = null;
}

async function enterSleep() {
  if (sleeping) return;
  sleeping = true;

  sleepEl.hidden = false;
  driftX = 0; driftY = 0;
  tickClock();
  drift();

  // 顺手进全屏，把地址栏这种常亮的静态条也清掉
  try {
    if (document.documentElement.requestFullscreen) {
      await document.documentElement.requestFullscreen({ navigationUI: 'hide' });
    }
  } catch (e) { /* 部分浏览器不支持，忽略 */ }

  await acquireWakeLock();

  clockTimer = setInterval(tickClock, 1000);
  driftTimer = setInterval(drift, 6000);
}

function exitSleep() {
  if (!sleeping) return;
  sleeping = false;

  clearInterval(clockTimer);
  clearInterval(driftTimer);
  clockTimer = driftTimer = null;
  sleepEl.hidden = true;
  sleepInner.style.transform = '';
  driftX = 0; driftY = 0;

  releaseWakeLock();
  if (document.fullscreenElement && document.exitFullscreen) {
    try { document.exitFullscreen(); } catch (e) {}
  }
}

// 轻触任意处唤醒
sleepEl.onclick = exitSleep;

// 熄屏黑屏时切回前台，Wake Lock 会被系统释放，需要重新申请
document.addEventListener('visibilitychange', function () {
  if (sleeping && document.visibilityState === 'visible') acquireWakeLock();
});

initModes();
$('startBtn').onclick = manualStart;
$('sleepBtn').onclick = enterSleep;
