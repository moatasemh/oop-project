'use strict';

const params = new URLSearchParams(location.search);
const sessionId = params.get('session') || '';
let classCode = (params.get('code') || '').toUpperCase();
const rollingToken = params.get('qr') || '';
let session = null;
let me = null;  // { student_id, student_name, student_token }
let socket = null;

// ---------- אחסון מקומי ----------
const store = {
  read(key, fallback = null) {
    try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
  },
  write(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* גלישה פרטית: ממשיכים בלי לזכור */ }
  },
  remove(key) { try { localStorage.removeItem(key); } catch { /* כנ"ל */ } },
};
const identityKey = () => `classpulse:identity:${session.course_id}`;
const presenceKey = () => `classpulse:present:${session.id}`;
const ticketKey = () => `classpulse:scan:${sessionId}`;
const PENDING_KEY = 'classpulse:pending_messages';
const VOTED_KEY = 'classpulse:voted_polls';

function deviceId() {
  let id = store.read('classpulse:device');
  if (!id) {
    id = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
    store.write('classpulse:device', id);
  }
  return id;
}

// ---------- רישום ----------
const CHECKIN_ATTEMPTS = 6;

// הקוד שנסרק תקף שניות בודדות, ולכן הוא מוחלף מיד בכרטיס סריקה שתקף בזמן בחירת השם.
// הכרטיס נשמר, כדי שרענון של הדף לא ייחשב כסריקה ישנה.
async function exchangeScan() {
  if (!rollingToken || !classCode) return;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const res = await request(`/api/sessions/${encodeURIComponent(sessionId)}/scan`, {
        method: 'POST',
        body: toForm({ class_code: classCode, rolling_token: rollingToken, device_fingerprint: deviceFingerprint() }),
      });
      const { scan_ticket: ticket } = await res.json();
      if (ticket) store.write(ticketKey(), ticket);
      return;
    } catch (err) {
      if (!err.isTransient) return;
      await sleep(backoffMs(attempt));
    }
  }
}
const scanned = exchangeScan();

function feedback(text, kind = '') {
  const box = $('feedback');
  box.hidden = !text;
  box.textContent = text;
  box.className = `notice ${kind}`;
}

// ניסיון חוזר שקט. השרת מזהה רישום כפול, ולכן בטוח לשלוח שוב גם אם התשובה הקודמת אבדה.
async function sendCheckIn(fields) {
  await scanned;
  for (let attempt = 0; ; attempt++) {
    try {
      const res = await request('/api/attendance/checkin', {
        method: 'POST',
        body: toForm({
          session_id: sessionId, class_code: classCode, device_id: deviceId(),
          device_fingerprint: deviceFingerprint(), rolling_token: rollingToken,
          scan_ticket: store.read(ticketKey(), ''), ...fields,
        }),
      });
      return await res.json();
    } catch (err) {
      if (!err.isTransient || attempt + 1 >= CHECKIN_ATTEMPTS) throw err;
      await sleep(backoffMs(attempt));
    }
  }
}

async function checkIn(button, fields) {
  button.setAttribute('aria-busy', 'true');
  button.disabled = true;
  feedback('');
  try {
    const { record, student_token: token } = await sendCheckIn(fields);
    const identity = { student_id: record.student_id, student_name: record.student_name };
    store.write(identityKey(), identity);
    me = { ...identity, student_token: token };
    store.write(presenceKey(), me);
    enterClass();
  } catch (err) {
    feedback(err.message, 'bad');
    if (err.status === 404) { store.remove(identityKey()); showManualForm(); }
    if (err.status === 401) { classCode = ''; showManualForm(); }
  } finally {
    button.removeAttribute('aria-busy');
    button.disabled = false;
  }
}

async function loadNames() {
  try {
    const res = await request(`/api/sessions/${encodeURIComponent(sessionId)}/names?code=${encodeURIComponent(classCode)}`);
    const { names } = await res.json();
    $('students-list').replaceChildren(...names.map(name => el('option', { value: name })));
  } catch (err) {
    if (err.status === 401) feedback(err.message, 'bad');  // בלי הרשימה עדיין אפשר להקליד שם
  }
}

function showManualForm() {
  show('quick-checkin', false);
  show('checkin-form');
  $('class_code').value = classCode;
  if (classCode) { loadNames(); $('student_name').focus(); } else { $('class_code').focus(); }
}

function showQuickCheckIn(identity) {
  show('quick-checkin');
  $('quick-btn').textContent = `אני ${identity.student_name}, אשר נוכחות`;
  $('quick-btn').onclick = () => checkIn($('quick-btn'), identity);
}

$('not-me-btn').addEventListener('click', () => { store.remove(identityKey()); showManualForm(); });

$('class_code').addEventListener('input', e => {
  classCode = e.target.value.trim().toUpperCase();
  feedback('');
  if (classCode.length === 6) loadNames();
});

$('checkin-form').addEventListener('submit', e => {
  e.preventDefault();
  classCode = $('class_code').value.trim().toUpperCase();
  checkIn(e.submitter || e.target.querySelector('button'), { student_name: $('student_name').value });
});

// ---------- שאלות ----------
function queueMessage(text) {
  const pending = store.read(PENDING_KEY, []);
  pending.push({ session_id: sessionId, student_id: me.student_id, text });
  store.write(PENDING_KEY, pending);
}

let syncing = false;
async function syncPendingMessages() {
  if (syncing || !navigator.onLine) return;
  syncing = true;
  try {
    for (let pending = store.read(PENDING_KEY, []); pending.length; pending = store.read(PENDING_KEY, [])) {
      try { await request('/api/messages', { method: 'POST', body: toForm(pending[0]) }); }
      catch (err) { if (err.isTransient) return; }  // שאלה שהשרת דחה סופית לא תחסום את הבאות
      store.write(PENDING_KEY, store.read(PENDING_KEY, []).slice(1));
    }
  } finally { syncing = false; }
}

$('question-form').addEventListener('submit', async e => {
  e.preventDefault();
  const box = $('question-text');
  const text = box.value.trim();
  if (!text) return;
  const status = $('question-status');
  try {
    await request('/api/messages', {
      method: 'POST', body: toForm({ session_id: sessionId, student_id: me.student_id, text }),
    });
    status.textContent = 'השאלה נשלחה למרצה.';
  } catch (err) {
    if (!err.isTransient) { status.textContent = err.message; return; }
    queueMessage(text);
    status.textContent = 'אין חיבור כרגע. השאלה נשמרה ותישלח כשהחיבור יחזור.';
  }
  box.value = '';
});

function updateOfflineBanner() { show('offline-banner', !navigator.onLine); }
window.addEventListener('online', () => { updateOfflineBanner(); syncPendingMessages(); });
window.addEventListener('offline', updateOfflineBanner);
setInterval(syncPendingMessages, 10000);

// ---------- סקרים ----------
function renderPoll(poll) {
  const box = $('active-poll');
  if (!poll) return box.replaceChildren(el('p', { className: 'muted' }, 'אין סקרים פעילים כרגע.'));
  if (store.read(VOTED_KEY, []).includes(poll.id)) {
    return box.replaceChildren(el('p', { className: 'notice good' }, 'הצבעתך נקלטה.'));
  }
  const status = el('small', { role: 'status' });
  const buttons = poll.options.map(option =>
    el('button', { type: 'button', className: 'outline', onclick: () => vote(poll, option, buttons, status) }, option));
  box.replaceChildren(el('h6', {}, poll.question), ...buttons, status);
}

async function vote(poll, answer, buttons, status) {
  buttons.forEach(b => { b.disabled = true; });
  try {
    await request('/api/polls/vote', {
      method: 'POST',
      body: toForm({ session_id: sessionId, poll_id: poll.id, student_id: me.student_id, answer }),
    });
    store.write(VOTED_KEY, [...store.read(VOTED_KEY, []), poll.id].slice(-50));
    renderPoll(poll);
  } catch (err) {
    status.textContent = err.message;
    buttons.forEach(b => { b.disabled = false; });
  }
}

// ---------- השוואת מטלה ----------
$('compare-form').addEventListener('submit', async e => {
  e.preventDefault();
  const button = e.submitter || e.target.querySelector('button');
  const box = $('compare-result');
  button.setAttribute('aria-busy', 'true');
  try {
    const query = new URLSearchParams({
      session_id: sessionId, student_id: me.student_id, my_repo_url: $('my-repo-url').value.trim(),
    });
    const data = await (await request(`/api/student/repos/compare?${query}`)).json();
    box.className = `notice ${data.flagged ? 'bad' : 'good'}`;
    box.textContent = `דמיון מרבי: ${data.similarity}% (סף: ${data.threshold}%). `
      + (data.flagged ? 'נמצא דמיון גבוה מהסף.' : 'לא נמצא דמיון חריג.');
  } catch (err) {
    box.className = 'notice bad';
    box.textContent = err.message;
  } finally {
    box.hidden = false;
    button.removeAttribute('aria-busy');
  }
});

// ---------- כניסה ----------
function enterClass() {
  show('attendance-section', false);
  show('interaction-section');
  $('student-greeting').textContent = `שלום, ${me.student_name}`;
  renderPoll(null);
  syncPendingMessages();
  show('identity-warning', !me.student_token);
  socket = liveSocket(`/ws/student/${encodeURIComponent(sessionId)}`, {
    hello: () => me.student_token && { type: 'hello', student_token: me.student_token, state: document.visibilityState },
    onEvent: event => {
      if (event.type === 'poll') renderPoll(event.poll);
      else if (event.type === 'challenge_prompt') showChallenge(event, answerChallenge);
      else if (event.type === 'challenge_result') showChallengeResult(event.challenge_id, event.result);
    },
  });
}

document.addEventListener('visibilitychange', () => {
  if (me?.student_token) socket?.send({ type: 'visibility', state: document.visibilityState });
});

async function answerChallenge(challengeId, answer) {
  const url = `/api/sessions/${encodeURIComponent(sessionId)}/challenge/${encodeURIComponent(challengeId)}/respond`;
  const res = await request(url, { method: 'POST', body: toForm({ student_token: me.student_token, answer }) });
  return (await res.json()).result;
}

async function init() {
  updateOfflineBanner();
  const banner = $('session-banner');
  if (!sessionId) { banner.textContent = 'כדי להירשם, יש לסרוק את קוד ה-QR שעל המקרן.'; return; }

  for (let attempt = 0; !session; attempt++) {
    try {
      const res = await request(`/api/sessions/active?session_id=${encodeURIComponent(sessionId)}`);
      ({ session } = await res.json());
    } catch (err) {
      if (!err.isTransient) { banner.textContent = 'השיעור לא נמצא. יש לסרוק שוב את קוד ה-QR.'; return; }
      banner.textContent = 'מתחבר לשרת...';
      await sleep(backoffMs(attempt));
    }
  }

  banner.textContent = `${session.course_name}: ${session.title}`;
  me = store.read(presenceKey());
  if (me) return enterClass();
  if (session.status !== 'open') { banner.textContent += '. רישום הנוכחות סגור.'; return; }

  const identity = store.read(identityKey());
  if (identity && classCode) showQuickCheckIn(identity); else showManualForm();
}

init();
