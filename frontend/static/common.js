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
  constructor(message, status) { super(message); this.status = status; }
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
  throw new ApiError(detail, res.status);
}

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// השהיה אקראית, כדי ש-60 טלפונים שאיבדו חיבור יחד לא יחזרו כולם באותו רגע
const backoffMs = attempt => Math.min(8000, 300 * 2 ** attempt) * (0.5 + Math.random() / 2);

// WebSocket שמתחבר מחדש לבד. מחזיר פונקציית סגירה.
function liveSocket(path, { hello, onEvent, onStatus = () => {} }) {
  let socket, attempt = 0, stopped = false;
  const connect = () => {
    socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${path}`);
    socket.onopen = () => { if (hello) socket.send(JSON.stringify(hello())); };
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
  return () => { stopped = true; socket.close(); };
}
