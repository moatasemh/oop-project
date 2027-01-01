'use strict';

// בונה אלמנט DOM. טקסט נכנס תמיד כ-textContent, ולכן קלט של סטודנט לעולם לא מפורש כ-HTML.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === 'onclick') node.addEventListener('click', value);
    else if (key === 'className') node.className = value;
    else if (typeof value === 'boolean') node.toggleAttribute(key, value);
    else node.setAttribute(key, value);
  }
  node.append(...children.flat().map(c => (c instanceof Node ? c : document.createTextNode(String(c ?? '')))));
  return node;
}

function svgEl(tag, attributes = {}, ...children) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

const $ = id => document.getElementById(id);

function show(id, visible = true) { $(id).hidden = !visible; }

function toForm(fields) {
  const form = new FormData();
  for (const [key, value] of Object.entries(fields)) {
    if (value !== undefined && value !== null) form.append(key, value);
  }
  return form;
}

class ApiError extends Error {
  constructor(message, status, retryAfter = 0) { super(message); this.status = status; this.retryAfter = retryAfter; }
  // תקלת רשת או עומס: יש טעם לנסות שוב. קוד שגוי למשל הוא סופי.
  get isTransient() { return this.status === 0 || this.status === 429 || this.status >= 500; }
}

async function request(url, options = {}) {
  let res;
  try { res = await fetch(url, options); }
  catch { throw new ApiError('אין חיבור לשרת.', 0); }
  if (res.ok) return res;
  const body = await res.json().catch(() => ({}));
  const detail = typeof body.detail === 'string' ? body.detail : `שגיאת שרת (${res.status})`;
  throw new ApiError(detail, res.status, Number(res.headers.get('Retry-After')) || 0);
}

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// השהיה אקראית, כדי ש-60 טלפונים שאיבדו חיבור יחד לא יחזרו כולם באותו רגע
const backoffMs = attempt => Math.min(8000, 300 * 2 ** attempt) * (0.5 + Math.random() / 2);

// WebSocket שמתחבר מחדש לבד. hello נשלח בכל התחברות, גם אחרי ניתוק.
function liveSocket(path, { hello, onEvent, onStatus = () => {} }) {
  let socket, attempt = 0, stopped = false;
  const connect = () => {
    socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${path}`);
    socket.onopen = () => { const greeting = hello?.(); if (greeting) socket.send(JSON.stringify(greeting)); };
    socket.onmessage = e => { attempt = 0; onStatus(true); onEvent(JSON.parse(e.data)); };
    socket.onclose = async e => {
      if (stopped) return;
      onStatus(false);
      if (e.code === 4401 || e.code === 4404) return;  // אין הרשאה או שאין שיעור כזה: ניסיון חוזר לא יעזור
      await sleep(backoffMs(attempt++));
      if (!stopped) connect();
    };
  };
  connect();
  return {
    close() { stopped = true; socket.close(); },
    send(message) { if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message)); },
  };
}

// ---------- ספירה לאחור ----------
// פס שמתרוקן. אם נותר רק חלק מהזמן, הוא מתחיל מהחלק היחסי
function runBar(bar, leftMs, totalMs) {
  const fill = bar.firstElementChild;
  fill.getAnimations().forEach(a => a.cancel());
  fill.animate(
    [{ transform: `scaleX(${Math.min(1, leftMs / totalMs)})` }, { transform: 'scaleX(0)' }],
    { duration: Math.max(1, leftMs), fill: 'forwards' },
  );
}

// קורא ל-onTick עם מספר השניות שנותרו. מחזיר פונקציית עצירה
function runClock(leftMs, onTick) {
  const end = performance.now() + leftMs;
  const tick = () => {
    const seconds = Math.max(0, Math.ceil((end - performance.now()) / 1000));
    onTick(seconds);
    if (seconds === 0) clearInterval(timer);
  };
  const timer = setInterval(tick, 200);
  tick();
  return () => clearInterval(timer);
}

// ---------- סמלי האתגר ----------
const SYMBOL_POINTS = {
  triangle: '50,6 96,92 4,92',
  square: '8,8 92,8 92,92 8,92',
  diamond: '50,2 94,50 50,98 6,50',
  hexagon: '26,8 74,8 98,50 74,92 26,92 2,50',
  star: '50,3 62,37 98,38 69,60 79,95 50,74 21,95 31,60 2,38 38,37',
};

function symbolSvg({ shape, color }) {
  const svg = svgEl('svg', { viewBox: '0 0 100 100', 'aria-hidden': 'true' });
  svg.append(shape === 'circle'
    ? svgEl('circle', { cx: 50, cy: 50, r: 46, fill: color })
    : svgEl('polygon', { points: SYMBOL_POINTS[shape], fill: color }));
  return svg;
}
