/* FoxCar 遥控页面：docs/protocol.md v1 的网页客户端。
 * 纯静态、无构建、无外部依赖；经典脚本（不是 ES module），板端用什么 MIME 都能加载。
 * 约定：steer、throttle ∈ [-1, 1]，正值分别是左转和前进。 */
(() => {
  'use strict';

  // ------------------------------------------------------------ 常量
  const PROTO = 1;
  const DRIVE_HZ = 20;
  const PING_MS = 1000;
  const LINK_DEAD_MS = 3000;   // 这么久收不到任何消息（遥测 10Hz）就判定连接已死并重连
  const TELEM_STALE_MS = 1000;
  const STICK_DZ = 0.04;       // 屏幕摇杆死区
  const PAD_DZ = 0.08;         // 浏览器手柄摇杆死区（只作用于 steer/throttle，raw 保持原样）
  const MODES = ['manual', 'auto', 'auto_steer', 'agent'];
  const MODE_LABEL = { manual: '手动', auto: '自动', auto_steer: '自动转向', agent: '智能体' };
  const SRC_LABEL = { gamepad: '车载手柄', web: '网页', nn: '模型', agent: '智能体', none: '无' };
  const INPUT_LABEL = { touch: '触屏', gamepad: '手柄', keys: '键盘', none: '无输入' };
  const ZERO_RAW = { lx: 0, ly: 0, rx: 0, ry: 0, lt: 0, rt: 0 };
  const BLANK = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
  // 可在线修改的参数说明，键名与 onboard/src/common/config.cpp 一致：[名称, 单位]
  const CFG_META = {
    v_max: ['油门满量程速度', 'm/s'], w_max: ['转向满量程角速度', 'rad/s'], accel_max: ['线加速度上限', 'm/s²'],
    alpha_max: ['角加速度上限', 'rad/s²'], pwm_max: ['最大占空比', '0–1'], pwm_deadband: ['起转最小占空比', '0–1'],
    watchdog_ms: ['指令超时停车', 'ms'], deadzone: ['人工接管阈值', '轴绝对值'], takeover_release_s: ['松手后交还', 's'],
    speed_kp: ['轮速闭环 Kp', ''], speed_ki: ['轮速闭环 Ki', ''], closed_loop: ['轮速闭环', ''],
    stall_pwm: ['堵转判定占空比', '0–1'], stall_speed: ['堵转判定速度', 'm/s'], stall_time_s: ['堵转判定时长', 's'],
    battery_low_v: ['低电压限速', 'V'], battery_cutoff_v: ['截止电压停车', 'V'],
    supervisor_timeout_s: ['遥控全断开后退出自动', 's，0 不检查'],
    nn_throttle_deadband: ['模型油门死区', '0–0.5'], auto_blocked_stop: ['受阻禁止前进阈值', '0–1，0 关闭'],
    auto_blocked_release: ['受阻解除阈值', '0–1'], auto_blocked_timeout_s: ['受阻多久退出自动', 's，0 不退出'],
  };
  const SKILL_DEFAULTS = {
    drive_for: { distance_m: 0.5, speed: 0.3 }, turn: { angle_deg: 90 },
    arc: { distance_m: 1.0, angle_deg: 90, speed: 0.3 }, head_to: { bearing_deg: 30, distance_m: 0.5, speed: 0.3 },
    follow_model: { seconds: 5, max_speed: 0.3 }, stop: {},
  };

  // ------------------------------------------------------------ 工具
  const $ = (id) => document.getElementById(id);
  const now = () => performance.now();
  const clamp = (x, lo, hi) => Math.min(hi, Math.max(lo, x));
  const isNum = (x) => typeof x === 'number' && isFinite(x);
  const r3 = (x) => (isNum(x) ? Math.round(clamp(x, -1, 1) * 1000) / 1000 : 0); // 永远不会发出 NaN
  const dz = (v, d) => (Math.abs(v) <= d ? 0 : Math.sign(v) * (Math.abs(v) - d) / (1 - d));
  const approach = (v, target, step) => (v < target ? Math.min(target, v + step) : Math.max(target, v - step));
  const fmt = (x, d, unit) => (isNum(x) ? x.toFixed(d) + (unit || '') : '—');
  const sgn = (x, d) => (isNum(x) ? (x > 0 ? '+' : x < 0 ? '−' : ' ') + Math.abs(x).toFixed(d) : '—');
  const obj = (x) => (x && typeof x === 'object' ? x : {});

  function h(tag, props, ...kids) {
    const e = document.createElement(tag);
    for (const k in props || {}) {
      const v = props[k];
      if (v == null || v === false) continue;
      if (k === 'class') e.className = v;
      else if (k === 'text') e.textContent = v;
      else if (k.slice(0, 2) === 'on') e.addEventListener(k.slice(2), v);
      else if (k in e) e[k] = v;
      else e.setAttribute(k, v === true ? '' : v);
    }
    for (const c of kids.flat()) if (c != null && c !== false) e.append(c.nodeType ? c : String(c));
    return e;
  }
  function setText(el, s) { if (el && el.textContent !== s) el.textContent = s; }
  function kv(dl, rows) { dl.textContent = ''; for (const [k, v] of rows) dl.append(h('dt', { text: k }), h('dd', { text: v })); }
  function fmtBytes(n) { return n >= 1 << 30 ? (n / (1 << 30)).toFixed(2) + ' GB' : n >= 1 << 20 ? (n / (1 << 20)).toFixed(1) + ' MB' : Math.ceil(n / 1024) + ' KB'; }
  function fmtDur(s) { s = Math.round(s); return s >= 60 ? Math.floor(s / 60) + ' 分 ' + (s % 60) + ' 秒' : s + ' 秒'; }
  function fmtDate(s) { const d = new Date(s); return isNaN(d) ? String(s) : d.toLocaleString('zh-CN', { hour12: false }); }

  const Prefs = {
    d: { cover: false, hud: false, vibrate: true },
    load() { try { Object.assign(this.d, JSON.parse(localStorage.getItem('foxcar.prefs') || '{}')); } catch (e) { /* 隐私模式 */ } },
    save() { try { localStorage.setItem('foxcar.prefs', JSON.stringify(this.d)); } catch (e) { /* 忽略 */ } },
  };

  const S = { telem: null, telemAt: 0, hello: null, view: '', events: [], loaded: false };

  function toast(msg, level, ms) {
    const box = $('toasts');
    const el = h('div', { class: 'toast ' + (level || 'info'), text: msg });
    box.append(el);
    while (box.children.length > 3) box.firstChild.remove();
    setTimeout(() => el.remove(), ms || (level === 'error' ? 6000 : level === 'warn' ? 4000 : 2200));
  }
  function buzz(p) {
    // 用户还没点过页面时浏览器会拒绝振动并在控制台报错，先判断
    const ua = navigator.userActivation;
    if (!Prefs.d.vibrate || !navigator.vibrate || (ua && !ua.hasBeenActive)) return;
    try { navigator.vibrate(p); } catch (e) { /* 忽略 */ }
  }
  function logEvent(level, msg) {
    S.events.unshift({ t: new Date(), level, msg });
    if (S.events.length > 80) S.events.length = 80;
    if (S.view === 'settings') renderEvents();
  }

  // ------------------------------------------------------------ WebSocket 连接：退避重连 + 心跳
  const Link = {
    ws: null, state: 'down', attempt: 0, timer: 0, retryAt: 0, lastRx: 0, rtt: null, ups: 0, downSince: now(),

    connect() {
      clearTimeout(this.timer);
      this.drop();
      let ws;
      try {
        ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
      } catch (e) { this.retry(); return; }
      this.ws = ws;
      this.state = 'connecting';
      const openTimer = setTimeout(() => { if (this.ws === ws && ws.readyState !== 1) { this.drop(); this.retry(); } }, 4000);
      ws.onopen = () => {
        clearTimeout(openTimer);
        this.attempt = 0;
        this.lastRx = now();
        this.state = 'up';
        this.ups++;
        // 板子掉电后时钟回到 2021 年、时区是 UTC：用手机的时间和时区校准（会话名里有日期），见 protocol.md
        this.send({ type: 'hello', client: 'web', proto: PROTO, time_ms: Date.now(), tz_offset_min: -new Date().getTimezoneOffset() });
        this.ping();
        if (this.ups > 1) { Video.restart(); toast('已重新连接到车'); }
        renderLink();
      };
      ws.onmessage = (ev) => {
        this.lastRx = now();
        let m;
        try { m = JSON.parse(ev.data); } catch (e) { return; }
        if (m && typeof m === 'object') onMessage(m);
      };
      ws.onclose = () => {
        clearTimeout(openTimer);
        if (this.ws !== ws) return;
        this.ws = null;
        this.markDown();
        this.retry();
      };
      ws.onerror = () => { /* 随后会触发 close */ };
      renderLink();
    },
    drop() {
      const ws = this.ws;
      this.ws = null;
      if (ws) {
        ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
        try { ws.close(); } catch (e) { /* 忽略 */ }
      }
      this.markDown();
    },
    markDown() {
      if (this.state === 'up') { this.downSince = now(); this.rtt = null; }
      this.state = 'down';
    },
    retry() {
      clearTimeout(this.timer);
      const base = Math.min(5000, 300 * Math.pow(2, this.attempt));
      this.attempt = Math.min(this.attempt + 1, 12);
      const delay = Math.round(base * (0.8 + Math.random() * 0.4));
      this.retryAt = now() + delay;
      this.timer = setTimeout(() => this.connect(), delay);
      renderLink();
    },
    reconnectNow() { this.attempt = 0; this.connect(); },
    up() { return this.state === 'up' && !!this.ws && this.ws.readyState === 1; },
    send(m) {
      const ws = this.ws;
      if (!ws || ws.readyState !== 1) return false;
      try { ws.send(JSON.stringify(m)); return true; } catch (e) { return false; }
    },
    ping() { this.send({ type: 'ping', t: Math.round(now()) }); },
    check() {
      // 手机切后台、换网络时 TCP 可能半开，不会触发 close：靠接收超时发现
      if (this.state === 'up' && now() - this.lastRx > LINK_DEAD_MS) this.reconnectNow();
    },
  };

  function onMessage(m) {
    switch (m.type) {
      case 'telemetry': onTelemetry(m); break;
      case 'hello':
        S.hello = m;
        if (m.proto !== PROTO) toast(`协议版本不一致：车 ${m.proto}，网页 ${PROTO}`, 'error', 8000);
        renderInfo();
        break;
      case 'event': {
        const level = ['info', 'warn', 'error'].includes(m.level) ? m.level : 'info';
        const msg = m.msg || m.code || '事件';
        logEvent(level, msg + (m.code ? `（${m.code}）` : ''));
        if (m.code !== 'record_split') toast(msg, level);   // U 盘上每 90 秒分一段，只记日志不弹提示
        if (level !== 'info') buzz(40);
        break;
      }
      case 'skill_result': {
        const st = { succeeded: '成功', failed: '失败', aborted: '中止' }[m.state] || m.state;
        const detail = m.detail && Object.keys(m.detail).length ? ' ' + JSON.stringify(m.detail) : '';
        const msg = `技能 ${m.id}：${st}${detail}`;
        logEvent(m.state === 'succeeded' ? 'info' : 'warn', msg);
        toast(msg, m.state === 'succeeded' ? 'info' : 'warn');
        setText($('skill-state'), msg);
        break;
      }
      case 'pong':
        if (isNum(m.t)) { const rtt = now() - m.t; if (rtt >= 0 && rtt < 60000) Link.rtt = rtt; }
        break;
      case 'error':   // onboard 对无法处理的消息的回复（不在 protocol.md 里）
        logEvent('error', '车拒绝了消息：' + (m.error || ''));
        toast('车拒绝了消息：' + (m.error || ''), 'error');
        break;
      default: break;   // 例如 onboard 的 ack：失败时车还会另发 event，这里不重复提示
    }
  }

  function onTelemetry(t) {
    const prev = S.telem;
    S.telem = t;
    S.telemAt = now();
    // 模式变化不在这里弹提示：车会发 event（code=mode），避免重复
    if (prev && !prev.estop && t.estop) buzz([90, 60, 90]);
    if (prev && prev.recording !== t.recording && S.view === 'settings') setTimeout(() => Sess.load(), 300);
    renderHud();
  }

  // ------------------------------------------------------------ 指令
  function estop(btn) {
    const ok = Link.send({ type: 'estop' });
    buzz(150);
    if (btn) { btn.classList.add('hit'); setTimeout(() => btn.classList.remove('hit'), 200); }
    if (!ok) toast('没有连接到车，急停没有发出！', 'error');
  }
  function estopClear() { if (!Link.send({ type: 'estop_clear' })) toast('没有连接到车', 'warn'); }
  function sendMode(mode) { if (!Link.send({ type: 'mode', mode })) toast('没有连接到车，无法切换模式', 'warn'); }
  function toggleMode(mode) { const t = S.telem; sendMode(t && t.mode === mode ? 'manual' : mode); }
  function toggleRecord() {
    if (!S.telem || !Link.up()) { toast('还没有收到车的状态', 'warn'); return; }
    Link.send({ type: 'record', on: !S.telem.recording });
  }

  // ------------------------------------------------------------ 屏幕摇杆：浮动中心，Pointer Events 多点触控
  class Stick {
    constructor(zone, axis) {
      this.zone = zone;
      this.axis = axis;
      this.base = zone.querySelector('.stick');
      this.knob = zone.querySelector('.knob');
      this.pid = null;
      this.raw = 0;     // 屏幕方向：x 向右为正，y 向下为正；发送前 y 会翻转成向上为正
      this.R = 90;
      this.ox = 0;
      this.oy = 0;
      zone.addEventListener('pointerdown', (e) => this.down(e));
      zone.addEventListener('pointermove', (e) => this.move(e));
      for (const t of ['pointerup', 'pointercancel', 'lostpointercapture']) zone.addEventListener(t, (e) => this.up(e));
    }
    layout() {
      const r = this.zone.getBoundingClientRect();
      if (!r.width) return;
      const len = this.axis === 'x' ? r.width : r.height;
      this.R = Math.round(clamp(Math.min((len - 70) / 2, Math.min(innerWidth, innerHeight) * 0.26), 36, 120));
      this.base.style.setProperty('--R', this.R + 'px');
    }
    down(e) {
      if (this.pid !== null || (e.pointerType === 'mouse' && e.button !== 0)) return;
      e.preventDefault();
      this.pid = e.pointerId;
      try { this.zone.setPointerCapture(e.pointerId); } catch (err) { /* 合成事件没有真实指针 */ }
      this.layout();
      const r = this.zone.getBoundingClientRect();
      const hx = this.axis === 'x' ? this.R + 30 : 30;
      const hy = this.axis === 'y' ? this.R + 30 : 30;
      const fit = (v, lo, hi, half) => (hi - lo > 2 * half ? clamp(v, lo + half, hi - half) : (lo + hi) / 2);
      this.ox = fit(e.clientX, r.left, r.right, hx);
      this.oy = fit(e.clientY, r.top, r.bottom, hy);
      this.base.style.left = this.ox - r.left + 'px';
      this.base.style.top = this.oy - r.top + 'px';
      this.zone.classList.add('active');
      this.update(e);
      Wake.acquire();
    }
    move(e) { if (e.pointerId === this.pid) { e.preventDefault(); this.update(e); } }
    up(e) { if (e.pointerId === this.pid) this.release(); }
    release() {
      const pid = this.pid;
      this.pid = null;
      this.raw = 0;
      if (pid !== null) {
        try { if (this.zone.hasPointerCapture(pid)) this.zone.releasePointerCapture(pid); } catch (e) { /* 忽略 */ }
      }
      this.zone.classList.remove('active');
      this.base.style.left = this.base.style.top = '';
      this.render();
    }
    update(e) {
      const d = this.axis === 'x' ? e.clientX - this.ox : e.clientY - this.oy;
      this.raw = clamp(d / this.R, -1, 1);
      this.render();
    }
    render() {
      const p = (this.raw * this.R).toFixed(1);
      this.knob.style.transform = this.axis === 'x' ? `translate3d(${p}px,0,0)` : `translate3d(0,${p}px,0)`;
    }
    active() { return this.pid !== null; }
  }
  const Sticks = { steer: null, thr: null };
  function releaseAll() {
    if (Sticks.steer) { Sticks.steer.release(); Sticks.thr.release(); }
    Keys.clear();
  }

  // ------------------------------------------------------------ 浏览器手柄（Gamepad API，standard 映射）
  const Pad = {
    supported: typeof navigator.getGamepads === 'function',
    info: null,          // {key, id, standard, trig}
    analog: {},          // 每个手柄：扳机是否出现过模拟量
    prev: [],
    state: null,         // 最近一次读数 {steer, throttle, raw, active}
    raf: 0,
    pick() {
      let pads;
      try { pads = navigator.getGamepads() || []; } catch (e) { this.supported = false; return null; }
      let best = null;
      for (const gp of pads) {
        if (gp && gp.connected !== false && (!best || (gp.mapping === 'standard' && best.mapping !== 'standard'))) best = gp;
      }
      return best;
    },
    poll() {
      if (!this.supported) return;
      const gp = this.pick();
      if (!gp) {
        if (this.info) { this.info = null; this.state = null; this.prev = []; }
        return;
      }
      const key = gp.index + '|' + gp.id;
      const pressed = Array.from(gp.buttons, (b) => (typeof b === 'object' ? !!b.pressed : b === 1));
      if (!this.info || this.info.key !== key) {
        this.info = { key, id: gp.id, standard: gp.mapping === 'standard', trig: !!this.analog[key] };
        this.prev = pressed;   // 刚连上时已经按着的键不算
        this.startLoop();
      }
      const ax = (i) => (isNum(gp.axes[i]) ? gp.axes[i] : 0);
      const bv = (i) => {
        const b = gp.buttons[i];
        if (b == null) return 0;
        if (typeof b === 'object') return isNum(b.value) ? b.value : b.pressed ? 1 : 0;
        return b ? 1 : 0;
      };
      // raw 与 onboard/src/input/gamepad.cpp 一致：X 向右为正，Y 翻转成向上为正，扳机 0..1
      const lx = ax(0), ly = -ax(1), rx = ax(2), ry = -ax(3), lt = bv(6), rt = bv(7);
      // 扳机出现过 0.1–0.9 之间的值就认定是模拟扳机（与板端相同）
      if ((lt > 0.1 && lt < 0.9) || (rt > 0.1 && rt < 0.9)) this.analog[key] = true;
      const analog = !!this.analog[key];
      this.info.trig = analog;
      const steer = -dz(lx, PAD_DZ);   // 摇杆向左 = 左转 = 正
      const trigT = clamp(rt - lt, -1, 1);
      const stickT = dz(ry, PAD_DZ);
      // 与板端相同：模拟扳机优先，扳机松开时用右摇杆；没见过模拟扳机时右摇杆优先
      const throttle = analog ? (Math.abs(trigT) > 0.02 ? trigT : stickT) : (Math.abs(stickT) > 0.02 ? stickT : trigT);
      const edge = (i) => pressed[i] && !this.prev[i];
      if (edge(1)) estop($('btn-estop'));     // B
      if (edge(9)) estopClear();              // Start / 菜单键
      if (edge(0)) toggleRecord();            // A
      if (edge(2)) toggleMode('auto');        // X
      if (edge(3)) toggleMode('auto_steer');  // Y
      this.prev = pressed;
      this.state = {
        steer, throttle, active: Math.abs(steer) > 0 || Math.abs(throttle) > 0,
        raw: { lx: r3(lx), ly: r3(ly), rx: r3(rx), ry: r3(ry), lt: r3(lt), rt: r3(rt) },
      };
    },
    startLoop() {
      // 按键边沿用 rAF（约 60Hz）检测，避免 20Hz 漏掉很短的按压；没有手柄时不跑
      if (this.raf) return;
      const loop = () => {
        this.poll();
        this.raf = this.info && document.visibilityState === 'visible' ? requestAnimationFrame(loop) : 0;
      };
      this.raf = requestAnimationFrame(loop);
    },
    label() {
      if (!this.supported) return window.isSecureContext ? '浏览器不支持' : '不可用（非 HTTPS）';
      if (!this.info) return '未连接（按任意键唤醒）';
      return (this.info.standard ? '' : '⚠非标准映射 ') + this.info.id.replace(/\s*\(.*$/, '').slice(0, 24)
        + (this.info.trig ? ' · 扳机' : ' · 右摇杆');
    },
  };

  // ------------------------------------------------------------ 键盘（桌面测试用）
  const DRIVE_KEYS = new Set(['KeyW', 'KeyA', 'KeyS', 'KeyD', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight']);
  const Keys = {
    held: new Set(), steer: 0, throttle: 0,
    typing(t) { return !!t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)); },
    down(e) {
      if (this.typing(e.target) || e.ctrlKey || e.metaKey || e.altKey) return;
      const c = e.code;
      if (c === 'Space') { e.preventDefault(); if (!e.repeat) estop($('btn-estop')); return; }
      if (DRIVE_KEYS.has(c)) { e.preventDefault(); this.held.add(c); return; }
      if (e.repeat) return;
      if (c === 'KeyC') estopClear();
      else if (c === 'KeyR') toggleRecord();
      else if (/^Digit[1-4]$/.test(c)) sendMode(MODES[+c.slice(5) - 1]);
      else if (c === 'Escape' && S.view === 'settings') go('drive');
    },
    up(e) {
      if (e.code === 'Space' && !this.typing(e.target)) e.preventDefault(); // 防止空格松开时“点击”到获得焦点的按钮
      this.held.delete(e.code);
    },
    clear() { this.held.clear(); this.steer = this.throttle = 0; },
    active() { return this.held.size > 0 || this.steer !== 0 || this.throttle !== 0; },
    step(dt) {
      const k = (a, b) => (this.held.has(a) || this.held.has(b) ? 1 : 0);
      const ts = k('KeyA', 'ArrowLeft') - k('KeyD', 'ArrowRight');
      const tt = k('KeyW', 'ArrowUp') - k('KeyS', 'ArrowDown');
      this.steer = approach(this.steer, ts, (ts ? 5 : 8) * dt);
      this.throttle = approach(this.throttle, tt, (tt ? 2.5 : 6) * dt);
    },
  };

  // ------------------------------------------------------------ 20Hz 驾驶循环
  const Drive = {
    timer: 0, last: { steer: 0, throttle: 0 }, source: 'none', n: 0, t0: now(), hz: 0, dropped: 0,
    start() { if (!this.timer) { this.t0 = now(); this.n = 0; this.timer = setInterval(() => this.tick(), 1000 / DRIVE_HZ); } },
    stop() { if (this.timer) { clearInterval(this.timer); this.timer = 0; } this.hz = 0; },
    compute() {
      Keys.step(1 / DRIVE_HZ);
      Pad.poll();
      const p = Pad.state;
      // 本机多个输入同时存在时：手柄 > 触屏 > 键盘
      if (p && p.active) return ['gamepad', p.steer, p.throttle, p.raw];
      // 屏幕摇杆和键盘按手柄的 raw 约定填写：lx 向右为正，ry 向上为正
      if (Sticks.steer.active() || Sticks.thr.active()) {
        const lx = Sticks.steer.raw, ry = -Sticks.thr.raw;   // 屏幕 y 向下为正，翻转成向上为正
        return ['touch', -dz(lx, STICK_DZ), dz(ry, STICK_DZ), { lx: r3(lx), ly: 0, rx: 0, ry: r3(ry), lt: 0, rt: 0 }];
      }
      if (Keys.active()) {
        return ['keys', Keys.steer, Keys.throttle, { lx: r3(-Keys.steer), ly: 0, rx: 0, ry: r3(Keys.throttle), lt: 0, rt: 0 }];
      }
      if (p) return ['gamepad', p.steer, p.throttle, p.raw];
      return ['none', 0, 0, ZERO_RAW];
    },
    tick() {
      const [source, steer, throttle, raw] = this.compute();
      this.source = source;
      this.last = { steer: r3(steer), throttle: r3(throttle) };
      setText($('steer-val'), sgn(this.last.steer, 2));
      setText($('thr-val'), sgn(this.last.throttle, 2));
      if (!Link.up()) return;
      // 链路拥塞时丢掉这一帧而不是排队：过时的驾驶指令比没有指令更危险，车端看门狗会兜底
      if (Link.ws.bufferedAmount > 2048) { this.dropped++; return; }
      if (Link.send({ type: 'drive', steer: this.last.steer, throttle: this.last.throttle, raw })) this.n++;
      const t = now();
      if (t - this.t0 >= 1000) { this.hz = this.n * 1000 / (t - this.t0); this.n = 0; this.t0 = t; }
    },
    sendZero() { Link.send({ type: 'drive', steer: 0, throttle: 0, raw: ZERO_RAW }); },
  };

  // ------------------------------------------------------------ MJPEG 视频
  const Video = {
    img: null, want: false, got: false, attempt: 0, timer: 0,
    cv: null, ctx: null, sig: '', same: 0, freezeOff: false,
    init() {
      this.img = $('video');
      this.img.addEventListener('load', () => {
        if (this.want && this.img.src.indexOf('/stream.mjpg') >= 0) this.ok();
      });
      this.img.addEventListener('error', () => this.fail());
    },
    start() { if (!this.want) { this.want = true; this.attempt = 0; this.load(); } },
    stop() {
      this.want = false;
      clearTimeout(this.timer);
      this.got = false;
      this.img.src = BLANK;   // 换成空图才会真正断开 MJPEG 连接
      this.msg('');
    },
    restart() { if (this.want) { this.attempt = 0; this.load(); } },
    load() {
      clearTimeout(this.timer);
      if (!S.loaded) return;   // 等页面 load 之后再连视频，避免 iOS 一直显示“加载中”
      this.got = false;
      this.same = 0;
      this.msg('视频连接中…');
      this.img.src = '/stream.mjpg?t=' + Date.now();
    },
    ok() { if (!this.got) { this.got = true; this.attempt = 0; this.msg(''); } },
    fail() {
      if (!this.want || this.img.src.indexOf('/stream.mjpg') < 0) return;
      this.got = false;
      clearTimeout(this.timer);
      const delay = Math.min(5000, 500 * Math.pow(2, this.attempt++));
      this.msg(`视频中断，${(delay / 1000).toFixed(1)} 秒后重试…`);
      this.timer = setTimeout(() => this.load(), delay);
    },
    msg(s) { const el = $('video-msg'); setText(el, s); el.hidden = !s; },
    check() {
      // 有些浏览器对 MJPEG 不触发 load：看到图像尺寸就算收到了第一帧
      if (this.want && !this.got && this.img.naturalWidth > 1 && this.img.src.indexOf('/stream.mjpg') >= 0) this.ok();
    },
    checkFrozen() {
      // 连接还在但画面不动（例如 WiFi 抖动后 MJPEG 连接半开）：缩成小图比较，车在动而画面连续 3 秒不变就重连视频。
      // 只在车有速度指令或实测速度时计数：停着的车拍静止场景，画面可能真的一模一样
      const t = S.telem;
      if (this.freezeOff || !this.want || !this.got || !Link.up() || !t || !(t.cam_fps > 1)) { this.same = 0; return; }
      const mag = (x) => (isNum(x) ? Math.abs(x) : 0);
      const moving = mag(t.cmd_v) > 0.02 || mag(t.cmd_w) > 0.05 || mag(t.v) > 0.02 || mag(t.w) > 0.05;
      try {
        if (!this.ctx) {
          this.cv = document.createElement('canvas');
          this.cv.width = 24;
          this.cv.height = 16;
          this.ctx = this.cv.getContext('2d', { willReadFrequently: true });
        }
        this.ctx.drawImage(this.img, 0, 0, 24, 16);
        const d = this.ctx.getImageData(0, 0, 24, 16).data;
        let hsh = 0;
        for (let i = 0; i < d.length; i += 4) hsh = (Math.imul(hsh, 31) + d[i] * 3 + d[i + 1] * 7 + d[i + 2]) | 0;
        const sig = String(hsh);
        this.same = sig === this.sig && moving ? this.same + 1 : 0;
        this.sig = sig;
        if (this.same >= 3) { this.same = 0; logEvent('warn', '视频画面卡住，已重连视频'); this.restart(); }
      } catch (e) { this.freezeOff = true; }
    },
  };

  // ------------------------------------------------------------ 屏幕常亮、全屏
  const Wake = {
    supported: 'wakeLock' in navigator, lock: null, state: '', busy: false,
    async acquire() {
      if (!this.supported || this.lock || this.busy || document.visibilityState !== 'visible') return;
      this.busy = true;
      try {
        this.lock = await navigator.wakeLock.request('screen');
        this.state = '已开启';
        this.lock.addEventListener('release', () => { this.lock = null; this.state = '已释放'; });
      } catch (e) { this.state = '失败：' + (e.name || e); }
      this.busy = false;
    },
    label() { return this.supported ? this.state || '待开启' : window.isSecureContext ? '浏览器不支持' : '不可用（非 HTTPS）'; },
  };
  const FS = {
    el: document.documentElement,
    supported() {
      return !!((this.el.requestFullscreen || this.el.webkitRequestFullscreen) && (document.fullscreenEnabled || document.webkitFullscreenEnabled));
    },
    active() { return !!(document.fullscreenElement || document.webkitFullscreenElement); },
    toggle() {
      if (this.active()) { (document.exitFullscreen || document.webkitExitFullscreen).call(document); return; }
      const lock = () => { try { screen.orientation.lock('landscape').catch(() => {}); } catch (e) { /* iOS 等不支持 */ } };
      try {
        const p = (this.el.requestFullscreen || this.el.webkitRequestFullscreen).call(this.el, { navigationUI: 'hide' });
        if (p && p.then) p.then(lock, () => toast('浏览器拒绝了全屏', 'warn')); else lock();
      } catch (e) { toast('无法全屏', 'warn'); }
    },
  };

  // ------------------------------------------------------------ 状态显示
  function battClass(t) {
    const v = t.battery_v;
    if (!isNum(v)) return '';
    const low = Cfg.values && isNum(+Cfg.values.battery_low_v) ? +Cfg.values.battery_low_v : 10.2;
    return t.battery_low === true || v < low ? 'batt-bad' : v < low + 0.6 ? 'batt-warn' : '';
  }

  function renderHud() {
    const t = S.telem || {};
    for (const b of document.querySelectorAll('.mode-btn')) b.classList.toggle('on', b.dataset.mode === t.mode);
    setText($('mode-pill'), MODE_LABEL[t.mode] || t.mode || '—');
    setText($('src-pill'), t.watchdog === true && !t.estop ? '看门狗停车' : '来源 ' + (SRC_LABEL[t.src] || t.src || '—'));
    $('takeover-pill').hidden = !t.takeover;
    document.body.classList.toggle('estopped', !!t.estop);
    $('estop-banner').hidden = !t.estop;
    const rec = !!t.recording;
    $('rec-pill').hidden = !rec;
    if (rec) {
      setText($('rec-text'), `REC ${t.rec_session || ''} · ${isNum(t.rec_frames) ? t.rec_frames : 0} 帧`
        + (t.rec_dropped > 0 ? ` · 丢 ${t.rec_dropped}` : '') + (t.rec_storage === 'usb' ? ' · U 盘' : ''));
    }
    $('btn-rec').classList.toggle('on', rec);
    setText($('btn-rec'), rec ? '■ 停止录制' : '● 录制');
    const bp = $('batt-pill');
    setText(bp, isNum(t.battery_v) ? `电池 ${t.battery_v.toFixed(1)} V` : '电池 —');
    bp.className = 'pill ' + battClass(t);

    setText($('h-vw'), `${fmt(t.v, 2)} m/s · ${fmt(t.w, 2)} rad/s`);
    setText($('h-fps'), `相机 ${fmt(t.cam_fps, 1)} · 模型 ${fmt(t.nn_fps, 1)}${isNum(t.nn_ms) ? ` (${t.nn_ms.toFixed(1)}ms)` : ''}`);
    const nn = t.nn;
    setText($('h-nn'), nn ? `转 ${sgn(nn.steer, 2)} 油 ${sgn(nn.throttle, 2)} 阻 ${isNum(nn.blocked) ? Math.round(nn.blocked * 100) + '%' : '—'}` : '—');
    const g = obj(t.gamepad);
    setText($('h-pad'), `车 ${g.connected ? (g.name || '已连接') : '无'} · 本机 ${Pad.label()}`);
    setText($('h-out'), `转 ${sgn(t.steer, 2)} 油 ${sgn(t.throttle, 2)}`);
    setText($('h-cmd'), `${fmt(t.cmd_v, 2)} m/s · ${fmt(t.cmd_w, 2)} rad/s`);
    setText($('h-wheels'), `${fmt(t.v_l, 2)} / ${fmt(t.v_r, 2)} m/s`);
    setText($('h-tof'), (isNum(t.tof_mm) ? t.tof_mm + ' mm' : '—') + (t.stall ? ' · 堵转!' : ''));
    setText($('h-sys'), `${isNum(t.cpu) ? Math.round(t.cpu * 100) + '%' : '—'} · ${isNum(t.mem_free_mb) ? t.mem_free_mb + ' MB 空闲' : '—'}`
      + (isNum(t.temp_c) ? ` · ${t.temp_c.toFixed(0)}°C` : ''));
    const sk = t.skill;
    setText($('h-skill'), sk ? `${sk.name || ''} ${sk.state || ''} ${isNum(sk.progress) ? Math.round(sk.progress * 100) + '%' : ''}` : '—');
    setText($('h-rec'), !rec && t.rec_session ? `${t.rec_session} · ${t.rec_frames} 帧` : '—');
  }

  function renderLink() {
    const t = now();
    const up = Link.up();
    const stale = up && (!S.telemAt || t - S.telemAt > TELEM_STALE_MS || (Link.rtt != null && Link.rtt > 300));
    let text;
    if (up) text = Link.rtt != null ? Math.round(Link.rtt) + ' ms' : '已连接';
    else if (Link.state === 'connecting') text = '连接中';
    else text = '断开 ' + Math.max(0, Math.ceil((Link.retryAt - t) / 1000)) + 's';
    for (const pill of [$('link-pill'), $('set-link')]) {
      pill.className = 'pill link ' + (up ? (stale ? 'stale' : 'up') : 'down');
      setText(pill.querySelector('b'), text);
    }
    // 连接断开超过 1 秒才显示横幅，避免重连瞬间闪一下
    const lb = $('link-banner');
    lb.hidden = up || t - Link.downSince < 1000;
    if (!lb.hidden) setText(lb, `未连接到车，正在重连…（第 ${Link.attempt} 次）`);
    setText($('h-input'), `${INPUT_LABEL[Drive.source] || Drive.source} · 发送 ${Drive.hz.toFixed(0)} Hz`);
    setText($('h-age'), S.telemAt ? ((t - S.telemAt) / 1000).toFixed(1) + ' 秒前' : '—');
  }

  function renderInfo() {
    if (S.view !== 'settings') return;
    const hl = obj(S.hello);
    const caps = hl.caps && typeof hl.caps === 'object'
      ? Object.keys(hl.caps).filter((k) => typeof hl.caps[k] === 'boolean').map((k) => k + (hl.caps[k] ? ' ✓' : ' ✗')).join('  ')
      : '';
    kv($('info-kv'), [
      ['车', S.hello ? `${hl.car_id || hl.car || '?'} ${hl.version || ''}${hl.sim ? '（仿真）' : ''}` : '—'],
      ...(caps ? [['车的能力', caps]] : []),
      ['协议', S.hello ? `车 v${hl.proto} · 网页 v${PROTO}` : `网页 v${PROTO}`],
      ['连接', Link.up() ? `已连接，往返 ${Link.rtt != null ? Math.round(Link.rtt) + ' ms' : '—'}` : '未连接'],
      ['驾驶指令', `${Drive.hz.toFixed(1)} Hz · ${INPUT_LABEL[Drive.source] || Drive.source}${Drive.dropped ? ` · 拥塞丢弃 ${Drive.dropped}` : ''}`],
      ['浏览器手柄', Pad.label()],
      ['屏幕常亮', Wake.label()],
      ['全屏', FS.supported() ? '支持（驾驶页右上角 ⛶）' : '不支持（iPhone 可“添加到主屏幕”）'],
      ['安全上下文', window.isSecureContext ? '是' : '否（HTTP 访问时部分功能不可用）'],
      ['地址', location.host],
    ]);
  }

  function renderEvents() {
    const ul = $('event-list');
    ul.textContent = '';
    if (!S.events.length) { ul.append(h('li', { class: 'muted', text: '暂无事件' })); return; }
    for (const ev of S.events.slice(0, 40)) {
      ul.append(h('li', null, h('span', { class: 'lv ' + ev.level }),
        h('span', { class: 'muted', text: ev.t.toLocaleTimeString('zh-CN', { hour12: false }) }), h('span', { text: ev.msg })));
    }
  }

  function applyPrefs() {
    document.body.classList.toggle('cover', !!Prefs.d.cover);
    document.body.classList.toggle('hud-full', !!Prefs.d.hud);
    $('opt-cover').checked = !!Prefs.d.cover;
    $('opt-hud').checked = !!Prefs.d.hud;
    $('opt-vibrate').checked = !!Prefs.d.vibrate;
  }

  // ------------------------------------------------------------ HTTP API
  async function api(method, path, body, timeoutMs) {
    const ctl = typeof AbortController === 'function' ? new AbortController() : null;
    const timer = ctl ? setTimeout(() => ctl.abort(), timeoutMs || 10000) : 0;
    try {
      let res;
      try {
        res = await fetch(path, {
          method, cache: 'no-store', signal: ctl ? ctl.signal : undefined,
          headers: body !== undefined && body !== null ? { 'Content-Type': 'application/json' } : undefined,
          body: body !== undefined && body !== null ? JSON.stringify(body) : undefined,
        });
      } catch (e) {
        throw new Error(e && e.name === 'AbortError' ? '请求超时' : '网络错误，连不上车');
      }
      let data = null;
      try { data = await res.json(); } catch (e) { /* 不是 JSON */ }
      if (!res.ok || !data || data.ok === false) throw new Error((data && data.error) || `HTTP ${res.status}`);
      return data;
    } finally { clearTimeout(timer); }
  }
  function showErr(id, msg) { const el = $(id); el.textContent = msg; el.hidden = false; }
  function clearErr(id) { $(id).hidden = true; }
  async function busy(btn, label, fn) {
    const old = btn.textContent;
    btn.disabled = true;
    if (label) btn.textContent = label;
    try { return await fn(); } finally { btn.disabled = false; btn.textContent = old; }
  }

  const Wifi = {
    async refresh() {
      clearErr('wifi-err');
      try {
        const d = await api('GET', '/api/wifi/status');
        kv($('wifi-status'), [
          ['模式', d.mode === 'ap' ? '热点（AP）' : d.mode === 'sta' ? '连接路由器（STA）' : d.mode || '—'],
          ['网络', d.ssid || '—'], ['IP', d.ip || '—'], ['信号', isNum(d.rssi) ? d.rssi + ' dBm' : '—'],
        ]);
        $('wifi-ap').checked = d.mode === 'ap';
      } catch (e) { showErr('wifi-err', '读取 WiFi 状态失败：' + e.message); }
    },
    async scan(btn) {
      clearErr('wifi-err');
      await busy(btn, '扫描中…', async () => {
        try {
          const d = await api('GET', '/api/wifi/scan', null, 30000);
          const ul = $('wifi-list');
          ul.textContent = '';
          const nets = d.networks || [];
          if (!nets.length) ul.append(h('li', { class: 'muted', text: '没有发现网络' }));
          for (const n of nets) {
            ul.append(h('li', null,
              h('div', { class: 'grow' }, h('div', { class: 't', text: n.ssid || '（隐藏网络）' }),
                h('div', { class: 's', text: `${isNum(n.rssi) ? n.rssi + ' dBm · ' : ''}${n.secure ? '加密' : '开放'}` })),
              h('button', {
                class: 'btn small', type: 'button', text: '选择',
                onclick: () => { $('wifi-ssid').value = n.ssid || ''; $('wifi-psk').value = ''; (n.secure ? $('wifi-psk') : $('wifi-ssid')).focus(); },
              })));
          }
        } catch (e) { showErr('wifi-err', '扫描失败：' + e.message); }
      });
    },
    async connect(e) {
      e.preventDefault();
      const ssid = $('wifi-ssid').value.trim();
      const psk = $('wifi-psk').value;
      if (!ssid) { showErr('wifi-err', '请填写网络名称'); return; }
      if (!confirm(`让车连接「${ssid}」？\n车会离开当前网络，这个页面会断开。之后让手机也连到「${ssid}」，再用车的新 IP 打开页面。`)) return;
      clearErr('wifi-err');
      await busy($('wifi-form').querySelector('button'), '连接中…', async () => {
        try {
          await api('POST', '/api/wifi/connect', { ssid, psk }, 60000);
          $('wifi-psk').value = '';
          toast('车已连接到 ' + ssid);
          this.refresh();
        } catch (err) { showErr('wifi-err', '连接失败：' + err.message); }
      });
    },
    async setAp(input) {
      const on = input.checked;
      const msg = on
        ? '开启热点？车会断开当前 WiFi，自己开一个热点。手机连上这个热点后，再打开车的热点地址（例如 http://192.168.4.1:8080/）。'
        : '关闭热点？车会回到之前保存的 WiFi 网络，这个页面会断开。';
      if (!confirm(msg)) { input.checked = !on; return; }
      clearErr('wifi-err');
      input.disabled = true;
      try {
        const d = await api('POST', '/api/wifi/ap', { on }, 45000);
        toast(on ? `热点已开启：${d.ssid || ''} ${d.ip || ''}` : '热点已关闭');
        this.refresh();
      } catch (e) {
        input.checked = !on;
        showErr('wifi-err', (on ? '开启' : '关闭') + '热点失败：' + e.message);
      } finally { input.disabled = false; }
    },
  };

  const Bt = {
    devRow(d, button) {
      const st = d.connected ? '已连接' : d.paired ? '已配对' : '未配对';
      return h('li', null, h('div', { class: 'grow' }, h('div', { class: 't', text: d.name || '（未知设备）' }),
        h('div', { class: 's', text: `${d.mac || ''} · ${st}` })), button);
    },
    async refresh() {
      clearErr('bt-err');
      try {
        const d = await api('GET', '/api/bt/devices');
        const ul = $('bt-known');
        ul.textContent = '';
        const list = d.devices || [];
        if (!list.length) ul.append(h('li', { class: 'muted', text: '没有已配对的设备' }));
        for (const dev of list) {
          ul.append(this.devRow(dev, h('button', {
            class: 'btn small ghost-bad', type: 'button', text: '删除', onclick: (e) => this.remove(dev.mac, e.currentTarget),
          })));
        }
      } catch (e) { showErr('bt-err', '读取蓝牙设备失败：' + e.message); }
    },
    async scan(btn) {
      clearErr('bt-err');
      const secs = 8;
      let left = secs;
      await busy(btn, `扫描中… ${left}s`, async () => {
        const tick = setInterval(() => { left = Math.max(0, left - 1); btn.textContent = `扫描中… ${left}s`; }, 1000);
        try {
          const d = await api('POST', '/api/bt/scan', { seconds: secs }, (secs + 20) * 1000);
          const ul = $('bt-found');
          ul.textContent = '';
          const list = d.devices || [];
          if (!list.length) ul.append(h('li', { class: 'muted', text: '没有发现设备' }));
          for (const dev of list) {
            ul.append(this.devRow(dev, dev.paired ? null : h('button', {
              class: 'btn small primary', type: 'button', text: '配对', onclick: (e) => this.pair(dev.mac, e.currentTarget),
            })));
          }
        } catch (e) { showErr('bt-err', '扫描失败：' + e.message); } finally { clearInterval(tick); }
      });
    },
    async pair(mac, btn) {
      clearErr('bt-err');
      await busy(btn, '配对中…', async () => {
        try {
          await api('POST', '/api/bt/pair', { mac }, 60000);
          toast('已配对 ' + mac);
          btn.remove();
          this.refresh();
        } catch (e) { showErr('bt-err', `配对 ${mac} 失败：${e.message}`); }
      });
    },
    async remove(mac, btn) {
      if (!confirm(`删除蓝牙设备 ${mac} 的配对？`)) return;
      clearErr('bt-err');
      await busy(btn, '删除中…', async () => {
        try { await api('POST', '/api/bt/remove', { mac }); toast('已删除 ' + mac); this.refresh(); } catch (e) { showErr('bt-err', '删除失败：' + e.message); }
      });
    },
  };

  const Cfg = {
    values: null,
    pick(d) {
      // 兼容两种返回：{"ok":true,"v_max":0.5,...} 或 {"ok":true,"config":{...}}
      const o = Object.assign({}, d && d.config && typeof d.config === 'object' ? d.config : d);
      delete o.ok;
      return o;
    },
    kind(v) {
      if (typeof v === 'boolean' || v === 'true' || v === 'false') return 'bool';
      if (isNum(v) || (typeof v === 'string' && v.trim() !== '' && isFinite(+v))) return 'num';
      return typeof v === 'string' ? 'text' : 'json';
    },
    async load() {
      clearErr('cfg-err');
      try { this.values = this.pick(await api('GET', '/api/config')); this.render(); } catch (e) { showErr('cfg-err', '读取参数失败：' + e.message); }
    },
    render() {
      const form = $('cfg-form');
      form.textContent = '';
      const order = Object.keys(CFG_META);
      const rank = (k) => (order.indexOf(k) < 0 ? 999 : order.indexOf(k));
      const keys = Object.keys(this.values).sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
      for (const k of keys) {
        const v = this.values[k];
        const kind = this.kind(v);
        const meta = CFG_META[k];
        const id = 'cfg-' + k;
        let input;
        if (kind === 'bool') input = h('input', { type: 'checkbox', class: 'switch', id, checked: v === true || v === 'true' });
        else if (kind === 'num') input = h('input', { type: 'number', id, value: String(v), step: 'any', inputMode: 'decimal' });
        else input = h('input', { type: 'text', id, value: kind === 'json' ? JSON.stringify(v) : v, disabled: kind === 'json' });
        input.dataset.key = k;
        input.dataset.kind = kind;
        const mark = () => input.classList.toggle('changed', this.changed(input));
        input.addEventListener('input', mark);
        input.addEventListener('change', mark);
        form.append(h('label', { htmlFor: id }, meta ? meta[0] : k, h('small', { text: k + (meta && meta[1] ? ' · ' + meta[1] : '') })), input);
      }
      if (!keys.length) form.append(h('p', { class: 'muted', text: '车没有返回可调参数' }));
    },
    read(input) {
      const kind = input.dataset.kind;
      if (kind === 'bool') return input.checked;
      if (kind === 'num') return input.value.trim() === '' ? NaN : +input.value;
      return input.value;
    },
    changed(input) {
      const orig = this.values[input.dataset.key];
      const v = this.read(input);
      const kind = input.dataset.kind;
      if (kind === 'bool') return v !== (orig === true || orig === 'true');
      if (kind === 'num') return !(isNum(v) && v === +orig);
      if (kind === 'json') return false;
      return v !== orig;
    },
    async save(btn) {
      const patch = {};
      for (const input of $('cfg-form').querySelectorAll('input')) {
        if (!this.changed(input)) continue;
        const v = this.read(input);
        if (input.dataset.kind === 'num' && !isNum(v)) { showErr('cfg-err', `${input.dataset.key} 不是有效数字`); return; }
        patch[input.dataset.key] = v;
      }
      const keys = Object.keys(patch);
      if (!keys.length) { setText($('cfg-state'), '没有修改'); return; }
      clearErr('cfg-err');
      await busy(btn, '保存中…', async () => {
        try {
          const vals = this.pick(await api('POST', '/api/config', patch));
          this.values = Object.keys(vals).length ? vals : Object.assign({}, this.values, patch);
          this.render();
          setText($('cfg-state'), '已保存 ' + keys.join(', '));
          toast('参数已保存');
        } catch (e) { showErr('cfg-err', '保存失败：' + e.message); }
      });
    },
  };

  const Sess = {
    async load() {
      clearErr('sess-err');
      try {
        const d = await api('GET', '/api/sessions');
        const ul = $('sess-list');
        ul.textContent = '';
        const list = d.sessions || [];
        const size = (mb) => mb >= 1024 ? (mb / 1024).toFixed(1) + ' GB' : mb + ' MB';
        const usb = obj(d.usb);
        const toUsb = d.record_to === 'usb';
        if (usb.mounted) {
          ul.append(h('li', { class: 'muted', text: `U 盘：${usb.writable === false ? '只读' : '可写'}${isNum(usb.free_mb) ? '，剩余 ' + size(usb.free_mb) : ''}`
            + (toUsb ? '，录制存这里' : d.record_note ? `，${d.record_note}，录制存车上` : '') }));
        } else if (usb.dir) {
          ul.append(h('li', { class: 'muted', text: '没有插 U 盘，录制存车上' }));
        }
        if (isNum(d.free_mb)) ul.append(h('li', { class: 'muted', text: `车上剩余空间 ${size(d.free_mb)}` }));
        if (!list.length) ul.append(h('li', { class: 'muted', text: '还没有录制会话' }));
        for (const s of list) {
          const id = s.id || s.session || s.name;
          if (!id) continue;
          const bits = [];
          if (isNum(s.frames)) bits.push(s.frames + ' 帧');
          if (isNum(s.duration_s)) bits.push(fmtDur(s.duration_s));
          if (isNum(s.bytes)) bits.push(fmtBytes(s.bytes));
          if (s.created) bits.push(fmtDate(s.created));
          const rec = s.recording === true || s.active === true;   // onboard 用 active
          const st = s.storage === 'usb' || s.storage === 'internal' ? s.storage : '';
          const q = st ? '?storage=' + st : '';
          const url = '/api/sessions/' + encodeURIComponent(id) + '.tar' + q;
          ul.append(h('li', null,
            h('div', { class: 'grow' }, h('div', { class: 't', text: id }),
              h('div', { class: 's', text: (rec ? '录制中 · ' : '') + (st === 'usb' ? 'U 盘 · ' : '') + bits.join(' · ') })),
            rec ? null : h('a', { class: 'btn small', href: url, download: id + '.tar', text: '下载' }),
            h('button', { class: 'btn small ghost-bad', type: 'button', text: '删除', disabled: rec, onclick: (e) => this.del(id, st, e.currentTarget) })));
        }
      } catch (e) { showErr('sess-err', '读取会话失败：' + e.message); }
    },
    async del(id, st, btn) {
      if (!confirm(`删除会话 ${id}？${st === 'usb' ? 'U 盘上' : '车上'}的数据会被删除，无法恢复。`)) return;
      clearErr('sess-err');
      await busy(btn, '删除中…', async () => {
        try { await api('DELETE', '/api/sessions/' + encodeURIComponent(id) + (st ? '?storage=' + st : '')); toast('已删除 ' + id); this.load(); } catch (e) { showErr('sess-err', `删除 ${id} 失败：${e.message}`); }
      });
    },
  };

  const Model = {
    render(d) {
      const info = Object.assign({}, d);
      delete info.ok;
      // 模型说明文件可能在 info（onboard）或 meta 里，也可能直接摊在顶层
      const nested = [info.info, info.meta].find((x) => x && typeof x === 'object');
      const m = obj(nested || info);
      const inp = obj(m.input), tr = obj(m.train), q = obj(m.quantization);
      const rows = [];
      const why = info.error || info.reason;
      if ('loaded' in info) rows.push(['状态', info.loaded ? '已加载' : '未加载' + (why ? '：' + why : '')]);
      else if (why) rows.push(['状态', String(why)]);
      if (m.name) rows.push(['名称', String(m.name)]);
      if (info.path || info.file) rows.push(['文件', String(info.path || info.file)]);
      if (inp.width) rows.push(['输入', `${inp.width}×${inp.height} ${inp.format || ''}`]);
      if ('aux_enabled' in m) rows.push(['速度输入', m.aux_enabled ? '启用' : '关闭']);
      if (isNum(m.v_max)) rows.push(['训练时 v_max / w_max', `${m.v_max} / ${m.w_max}`]);
      if (tr.frames) rows.push(['训练数据', `${tr.frames} 帧，val_loss ${tr.val_loss != null ? tr.val_loss : '—'}`]);
      if (q.dtype) rows.push(['量化', String(q.dtype)]);
      if (m.created) rows.push(['创建', fmtDate(m.created)]);
      if (info.loaded_at) rows.push(['加载于', fmtDate(info.loaded_at)]);
      kv($('model-kv'), rows.length ? rows : [['信息', '—']]);
      setText($('model-json'), JSON.stringify(info, null, 2));
    },
    async load() {
      clearErr('model-err');
      try { this.render(await api('GET', '/api/model')); } catch (e) { showErr('model-err', '读取模型信息失败：' + e.message); }
    },
    async reload(btn) {
      clearErr('model-err');
      await busy(btn, '加载中…', async () => {
        try { this.render(await api('POST', '/api/model/reload', null, 60000)); toast('模型已重新加载'); } catch (e) { showErr('model-err', '重新加载失败：' + e.message); }
      });
    },
  };

  const Skill = {
    n: 0, lastId: null,
    init() {
      const sel = $('skill-name');
      for (const k in SKILL_DEFAULTS) sel.append(h('option', { value: k, text: k }));
      sel.addEventListener('change', () => { $('skill-args').value = JSON.stringify(SKILL_DEFAULTS[sel.value]); });
      sel.value = 'drive_for';
      $('skill-args').value = JSON.stringify(SKILL_DEFAULTS.drive_for);
    },
    send() {
      let args;
      try { args = JSON.parse($('skill-args').value.trim() || '{}'); } catch (e) { toast('参数不是合法 JSON', 'error'); return; }
      if (!args || typeof args !== 'object' || Array.isArray(args)) { toast('参数必须是 JSON 对象', 'error'); return; }
      const id = 'web-' + (++this.n) + '-' + Date.now().toString(36).slice(-4);
      if (!Link.send({ type: 'skill', id, name: $('skill-name').value, args })) { toast('没有连接到车', 'warn'); return; }
      this.lastId = id;
      setText($('skill-state'), `已发送 ${id}`);
    },
    cancel() { if (this.lastId) Link.send({ type: 'skill_cancel', id: this.lastId }); },
  };

  // ------------------------------------------------------------ 视图切换（#drive / #settings）
  function go(view) { location.hash = view === 'settings' ? '#settings' : '#drive'; }
  function applyRoute() {
    const view = location.hash === '#settings' ? 'settings' : 'drive';
    if (view === S.view) return;
    S.view = view;
    $('view-drive').hidden = view !== 'drive';
    $('view-settings').hidden = view !== 'settings';
    if (view === 'drive') {
      if (document.visibilityState === 'visible') Video.start();
      requestAnimationFrame(() => { Sticks.steer.layout(); Sticks.thr.layout(); });
    } else {
      releaseAll();
      Video.stop();   // 设置页不看视频，省车上的 CPU 和带宽
      renderInfo();
      renderEvents();
      Wifi.refresh(); Bt.refresh(); Cfg.load(); Sess.load(); Model.load();
    }
  }

  function onVisibility() {
    if (document.visibilityState === 'visible') {
      Drive.start();
      if (S.view === 'drive') Video.start();
      if (Pad.info) Pad.startLoop();
      Wake.acquire();
      // 从后台回来时连接多半已经失效：不等退避，立即重连
      if (Link.state !== 'up' || now() - Link.lastRx > 1500) Link.reconnectNow();
    } else {
      releaseAll();
      Drive.stop();
      Drive.sendZero();   // 页面隐藏：发一次零值然后停止发送，车端看门狗接手
      Video.stop();
    }
  }

  // ------------------------------------------------------------ 初始化
  function bind(id, ev, fn) { $(id).addEventListener(ev, fn); }
  function init() {
    Prefs.load();
    applyPrefs();
    Video.init();
    Sticks.steer = new Stick($('zone-steer'), 'x');
    Sticks.thr = new Stick($('zone-throttle'), 'y');
    Skill.init();

    // 急停在 pointerdown 就触发，不等松手；click 兜底键盘回车等
    let lastDown = 0;
    for (const id of ['btn-estop', 'set-estop']) {
      bind(id, 'pointerdown', (e) => { e.preventDefault(); lastDown = now(); estop(e.currentTarget); });
      bind(id, 'click', (e) => { if (now() - lastDown > 600) estop(e.currentTarget); });
    }
    bind('btn-clear', 'click', estopClear);
    bind('btn-rec', 'click', toggleRecord);
    for (const b of document.querySelectorAll('.mode-btn')) b.addEventListener('click', () => sendMode(b.dataset.mode));
    bind('btn-settings', 'click', () => go('settings'));
    bind('btn-back', 'click', () => go('drive'));
    bind('btn-fs', 'click', () => FS.toggle());
    bind('btn-hud', 'click', () => { Prefs.d.hud = !Prefs.d.hud; Prefs.save(); applyPrefs(); });
    // 驾驶页按钮点完就失焦，免得空格/回车再次“点击”它（例如误触发解除急停）
    $('view-drive').addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) b.blur(); });
    $('btn-fs').hidden = !FS.supported();

    for (const b of document.querySelectorAll('[data-refresh]')) {
      const mod = { wifi: Wifi, bt: Bt, config: Cfg, sessions: Sess, model: Model }[b.dataset.refresh];
      b.addEventListener('click', () => (mod.refresh || mod.load).call(mod));
    }
    bind('wifi-scan', 'click', (e) => Wifi.scan(e.currentTarget));
    bind('wifi-form', 'submit', (e) => Wifi.connect(e));
    bind('wifi-ap', 'change', (e) => Wifi.setAp(e.currentTarget));
    bind('bt-scan', 'click', (e) => Bt.scan(e.currentTarget));
    bind('cfg-save', 'click', (e) => Cfg.save(e.currentTarget));
    bind('cfg-form', 'submit', (e) => { e.preventDefault(); Cfg.save($('cfg-save')); });
    bind('model-reload', 'click', (e) => Model.reload(e.currentTarget));
    bind('skill-send', 'click', () => Skill.send());
    bind('skill-cancel', 'click', () => Skill.cancel());
    bind('opt-cover', 'change', (e) => { Prefs.d.cover = e.currentTarget.checked; Prefs.save(); applyPrefs(); });
    bind('opt-hud', 'change', (e) => { Prefs.d.hud = e.currentTarget.checked; Prefs.save(); applyPrefs(); });
    bind('opt-vibrate', 'change', (e) => { Prefs.d.vibrate = e.currentTarget.checked; Prefs.save(); });

    window.addEventListener('keydown', (e) => Keys.down(e));
    window.addEventListener('keyup', (e) => Keys.up(e));
    window.addEventListener('blur', () => Keys.clear());
    window.addEventListener('resize', () => { Sticks.steer.layout(); Sticks.thr.layout(); });
    window.addEventListener('hashchange', applyRoute);
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pagehide', () => { releaseAll(); Drive.sendZero(); });
    window.addEventListener('online', () => { if (!Link.up()) Link.reconnectNow(); });
    window.addEventListener('gamepadconnected', (e) => { toast('手柄已连接：' + e.gamepad.id.slice(0, 40)); Pad.poll(); });
    window.addEventListener('gamepaddisconnected', () => { toast('手柄已断开', 'warn'); Pad.poll(); });
    // 禁止双指缩放、长按菜单（iOS Safari 不认 user-scalable=no）
    document.addEventListener('gesturestart', (e) => e.preventDefault());
    document.addEventListener('touchmove', (e) => { if (e.touches && e.touches.length > 1) e.preventDefault(); }, { passive: false });
    document.addEventListener('contextmenu', (e) => { if (S.view === 'drive') e.preventDefault(); });
    document.addEventListener('pointerdown', () => Wake.acquire(), { passive: true });

    // 先把设置页排一次版（隐藏状态），首次打开设置时不会因为排版和字体回退卡住 20Hz 驾驶循环
    const sv = $('view-settings');
    if (sv.hidden) { sv.style.visibility = 'hidden'; sv.hidden = false; void sv.offsetHeight; sv.hidden = true; sv.style.visibility = ''; }

    applyRoute();
    Link.connect();
    setInterval(() => { Link.check(); Video.check(); renderLink(); }, 250);
    setInterval(() => {
      if (Link.up() && document.visibilityState === 'visible') Link.ping();
      Video.checkFrozen();
      renderInfo();
      if (S.view === 'drive') renderHud();   // 遥测停了也要刷新“几秒前”等状态
    }, PING_MS);
    if (document.visibilityState === 'visible') Drive.start();
    Wake.acquire();
    const loaded = () => { S.loaded = true; if (Video.want) Video.load(); };
    if (document.readyState === 'complete') loaded(); else window.addEventListener('load', loaded);

    // 调试与自动化测试入口
    window.foxcar = { Link, Drive, Pad, Keys, Sticks, Video, Wake, S };
  }

  init();
})();
