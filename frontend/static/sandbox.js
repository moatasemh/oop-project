'use strict';
// מצב ההדגמה: מסך המרצה בצד ימין, ושני טלפונים (sandbox-phone.js) בצד שמאל.

// מפתח נפרד מזה של מרצה אמיתי, כדי שביקור בהדגמה לא ינתק מרצה מחובר באותה לשונית
const SANDBOX_KEY = 'classpulse:sandbox';
const TRUSTED = ['trusted', 'verified_live'];
const TRUST_LABELS = {
  trusted: ['אמין', 'good'],
  verified_live: ['אומת באתגר', 'good'],
  suspicious: ['חשוד', 'warn'],
  flagged: ['חשד גבוה', 'bad'],
  flagged_unverified: ['לא אומת', 'bad'],
};

let demo = null;        // תשובת ה-bootstrap
let socket = null;
let phones = [];
let truth = null;       // מי באמת רמאי, אחרי ההדמיה
let sessionUrl = '';
let studentBase = location.origin;
let rolling = null;
let qrMaker = null;
let poll = null;
let pollRows = new Map();
let challengeId = null;
let stopClock = () => {};
let refreshTimer = null;
let refreshRun = 0;

function notify(text, kind = '') {
  $('alert').textContent = text;
  $('alert').className = `notice ${kind}`;
  show('alert', Boolean(text));
}

// בקשה בשם מרצה ההדגמה
async function api(url, { method = 'GET', json, form } = {}) {
  const headers = { Authorization: `Bearer ${demo.token}` };
  if (json) headers['Content-Type'] = 'application/json';
  try {
    return await request(url, { method, headers, body: json ? JSON.stringify(json) : form && toForm(form) });
  } catch (err) {
    if (err.status === 401) notify('ההדגמה הסתיימה. לחצו "איפוס ההדגמה" כדי להתחיל חדשה.', 'warn');
    throw err;
  }
}
const apiJson = async (url, options) => (await api(url, options)).json();

// לחיצה אחת, פעולה אחת, ושגיאה במקום אחד
function action(button, run) {
  button.addEventListener('click', async () => {
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    notify('');
    try { await run(); }
    catch (err) { notify(err.message, 'bad'); }
    finally { button.disabled = false; button.removeAttribute('aria-busy'); }
  });
}

// ---------- הקמה ----------
async function start(reset = false) {
  const saved = sessionStorage.getItem(SANDBOX_KEY);
  const headers = { 'Content-Type': 'application/json' };
  if (saved) headers.Authorization = `Bearer ${saved}`;
  const res = await request('/api/sandbox/bootstrap', { method: 'POST', headers, body: JSON.stringify({ reset }) });
  const next = await res.json();

  teardown();
  demo = next;
  sessionStorage.setItem(SANDBOX_KEY, demo.token);
  sessionUrl = `/api/sessions/${encodeURIComponent(demo.session_id)}`;
  $('class-code').textContent = demo.class_code;
  const demoPhone = { sessionId: demo.session_id, checkIn: persona => apiJson(`${sandboxUrl()}/students/${persona}/checkin`, { method: 'POST' }) };
  phones = demo.students.map(student => new SandboxPhone(student, demoPhone));
  $('phones').replaceChildren(...phones.map(phone => phone.node));
  show('workspace');
  // טלפון שכבר נרשם לפני רענון הדף חוזר ישר לשיעור, ואחרי שהשיעור נסגר אי אפשר להירשם
  if (demo.status === 'open') demo.students.forEach((s, i) => { if (s.checked_in) phones[i].checkIn(); });
  else phones.forEach(phone => phone.lessonOver());

  studentBase = (await apiJson('/api/public-url').catch(() => ({}))).url || location.origin;
  socket = liveSocket(`/ws/lecturer/${demo.session_id}`, { hello: () => ({ token: demo.token }), onEvent: handleEvent });
}

const sandboxUrl = () => `/api/sandbox/${encodeURIComponent(demo.session_id)}`;

function teardown() {
  socket?.close();
  socket = null;
  clearTimeout(refreshTimer);
  refreshTimer = null;
  stopClock();
  phones.forEach(phone => phone.destroy());
  phones = [];
  truth = rolling = challengeId = null;
  setPoll(null);
  show('projector', false);
  show('scoreboard', false);
  show('feedback-card', false);
  show('brief-result', false);
}

// ---------- אירועים ומצב ----------
function handleEvent(event) {
  switch (event.type) {
    case 'ready': refresh(); break;
    case 'qr_token': rolling = event; drawQr(); break;
    case 'poll_opened':
    case 'poll_updated':
    case 'poll_closed': if (event.type === 'poll_opened' || event.poll.id === poll?.id) setPoll(event.poll); break;
    case 'confusion_pulse': renderConfusion(event); break;
    case 'challenge_started': openProjector(event); break;
    case 'challenge_progress': renderCounts(event.challenge_id, event.counts); break;
    case 'challenge_resolved': renderCounts(event.challenge_id, event.counts); finishProjector(event.challenge_id); scheduleRefresh(); break;
    default: scheduleRefresh();  // רישום, התראת פער, משוב או סגירה
  }
}

// אירועים מגיעים בצרורות (50 רישומים בבת אחת), ולכן המצב נטען לכל היותר פעם ב-300 אלפיות שנייה
function scheduleRefresh() {
  refreshTimer ??= setTimeout(() => { refreshTimer = null; refresh(); }, 300);
}

async function refresh() {
  const run = ++refreshRun;
  try {
    const [view, audit] = await Promise.all([apiJson(`${sessionUrl}/attendance`), apiJson(`${sessionUrl}/audit`)]);
    if (run !== refreshRun) return;  // כבר יצאה טעינה חדשה יותר
    renderSession(view);
    renderAudit(audit);
    renderScore(view.students);
    if (view.session.status === 'closed') await loadFeedback();
  } catch (err) { notify(err.message, 'bad'); }
}

function renderSession(view) {
  const open = view.session.status === 'open';
  $('present-count').textContent = view.metrics.present_count;
  $('roster-size').textContent = view.metrics.roster_size;
  show('qr-area', open);
  ['simulate-btn', 'challenge-btn', 'close-btn'].forEach(id => { $(id).hidden = !open; });
  $('polls-card').querySelectorAll('[data-template]').forEach(b => { b.disabled = !open; });
  show('feedback-card', !open);
  rolling = view.rolling_qr;
  drawQr();
  setPoll(view.poll);
  renderConfusion(view.confusion);
}

function drawQr() {
  if (!rolling || !window.QRCode) return;
  const query = new URLSearchParams({ session: demo.session_id, code: demo.class_code, qr: rolling.token });
  qrMaker ??= new QRCode($('qr-source'), { width: 200, height: 200, correctLevel: QRCode.CorrectLevel.M });
  qrMaker.makeCode(`${studentBase}/student?${query}`);
  $('qr-canvas').getContext('2d').drawImage($('qr-source').querySelector('canvas'), 0, 0);
  runBar($('qr-bar'), rolling.expires_in_ms, rolling.period_ms);
}

// ---------- אמינות ----------
const trustChip = status => {
  const [label, kind] = TRUST_LABELS[status] || ['-', ''];
  return el('span', { className: `chip ${kind}` }, label);
};

function renderAudit(audit) {
  show('gap-alert', audit.audit_mode);
  $('gap-alert').textContent = audit.audit_mode
    ? `זוהה פער של ${audit.delta} סטודנטים! נרשמו ${audit.checked_in}, ונספרו בכיתה ${audit.headcount}.` : '';
  $('trust-distribution').replaceChildren(...Object.entries(TRUST_LABELS)
    .filter(([status]) => audit.trust_distribution[status])
    .map(([status, [label, kind]]) => el('span', { className: `chip ${kind}` }, `${label}: ${audit.trust_distribution[status]}`)));
  $('suspects-tbody').replaceChildren(...audit.suspects.map(s => el('tr', {},
    el('td', {}, s.student_name),
    el('td', {}, String(s.trust_score), ' ', trustChip(s.trust_status)),
    el('td', {}, s.evidence.map(signal => el('span', { className: 'chip' }, signal.reason_he))),
  )));
  show('suspects-table', audit.suspects.length > 0);
  show('no-suspects', audit.suspects.length === 0);
}

// כמה מהרמאים המדומים מנוע האמון מסמן כרגע, וכמה אמיתיים נפגעו
function renderScore(rows) {
  show('scoreboard', Boolean(truth));
  if (!truth) return;
  const flagged = new Set(rows.filter(r => r.status === 'PRESENT' && !TRUSTED.includes(r.trust_status)).map(r => r.student_id));
  const caught = truth.cheater_ids.filter(id => flagged.has(id)).length;
  const alarms = truth.legit_ids.filter(id => flagged.has(id)).length;
  $('scoreboard').textContent =
    `מנוע האמון מסמן כרגע ${caught} מתוך ${truth.cheater_ids.length} הרמאים, ו-${alarms} אזעקות שווא מתוך ${truth.legit_ids.length} האמיתיים.`;
  $('scoreboard').className = `notice ${caught === truth.cheater_ids.length && !alarms ? 'good' : 'warn'}`;
}

// ---------- אתגר ----------
function openProjector(challenge) {
  if (challenge.challenge_id === challengeId) return;
  challengeId = challenge.challenge_id;
  show('projector');
  $('projector-symbol').replaceChildren(symbolSvg(challenge.target));
  $('projector-title').textContent = challenge.target.label_he;
  renderCounts(challengeId, challenge.counts);
  runBar($('projector-bar'), challenge.expires_in_ms, challenge.duration_ms);
  stopClock();
  stopClock = runClock(challenge.expires_in_ms, seconds => { $('projector-seconds').textContent = seconds; });
  $('projector').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function renderCounts(id, { verified, failed, missed, pending }) {
  if (id !== challengeId) return;
  $('projector-counts').textContent = `אומתו: ${verified} · טעו: ${failed} · לא ענו: ${missed} · ממתינים: ${pending}`;
}

function finishProjector(id) {
  if (id !== challengeId) return;
  stopClock();
  $('projector-seconds').textContent = 'האתגר הסתיים';
}

// ---------- סקרים ובלבול ----------
function setPoll(next) {
  const isNew = next?.id !== poll?.id;
  poll = next;
  show('poll-results', Boolean(poll));
  if (!poll) return;
  if (isNew) {
    $('poll-heading').textContent = poll.question;
    pollRows = new Map(poll.options.map(option => [option, barRow(option)]));
    $('poll-bars').replaceChildren(...[...pollRows.values()].map(row => row.node));
  }
  const open = poll.status === 'active';
  $('poll-status').textContent = `${open ? 'פתוח' : 'נסגר'} · ענו ${poll.total} מתוך ${poll.present}`;
  poll.results.forEach(r => pollRows.get(r.option).update(r.count, r.percent));
  show('poll-close', open);
}

function renderConfusion({ active_count: count, active_percent: percent, alert, timeline }) {
  $('confusion-meter').className = `meter ${alert ? 'bad' : percent >= 15 ? 'warn' : 'good'}`;
  $('confusion-percent').textContent = `${percent}%`;
  $('confusion-label').textContent = alert ? '✋ עצור — חלק מהכיתה אבדה' : 'הכיתה איתך';
  $('confusion-count').textContent = `לחצו "איבדתי אותך" ב-3 הדקות האחרונות: ${count}. התראה מ-25% מהנוכחים.`;
  $('confusion-chart').replaceChildren(lineChart(
    timeline.map(b => ({ label: `דקה ${b.minute}`, value: b.active_percent })),
    { max: Math.max(50, ...timeline.map(b => b.active_percent)), unit: '%', name: 'אחוז המבולבלים לפי דקה' },
  ));
}

// ---------- משוב ותדריך ----------
async function loadFeedback() {
  const summary = await apiJson(`${sessionUrl}/feedback/summary`);
  $('feedback-count').textContent = summary.ticket_count
    ? `${summary.ticket_count} משובים אנונימיים, בהירות ממוצעת ${summary.average_clarity} מתוך 5.`
    : 'שלחו משוב מאחד הטלפונים כדי לראות אותו כאן.';
  $('feedback-comments').replaceChildren(...summary.comments.map(comment => el('li', {}, comment)));
}

// ---------- כפתורים ----------
action($('reset-btn'), () => start(true));

action($('simulate-btn'), async () => {
  truth = await apiJson(`${sandboxUrl()}/simulate-cheaters`, { method: 'POST' });
  // דנה ויואב נרשמו בהדמיה, ולכן הטלפונים שלהם נכנסים לשיעור ויקבלו אתגר
  await Promise.all(phones.map(phone => phone.checkIn()));
  notify(`${truth.checked_in} נרשמו, אבל בכיתה נספרו רק ${truth.headcount} ראשים.`, 'warn');
  scheduleRefresh();
});

action($('challenge-btn'), async () => {
  openProjector(await apiJson(`${sandboxUrl()}/challenge`, { method: 'POST' }));
});

action($('close-btn'), async () => {
  await api(`${sessionUrl}/close`, { method: 'POST' });
  notify('השיעור נסגר. כרטיס המשוב נשלח לטלפונים.', 'good');
  scheduleRefresh();
});

document.querySelectorAll('[data-template]').forEach(button => action(button, async () => {
  setPoll(await apiJson(`${sandboxUrl()}/polls`, { method: 'POST', json: { template: button.dataset.template } }));
}));

action($('poll-close'), async () => {
  setPoll(await apiJson(`${sessionUrl}/polls/${poll.id}/close`, { method: 'POST' }));
});

action($('brief-btn'), async () => {
  const { brief } = await apiJson(`${sessionUrl}/brief`, { method: 'POST' });
  $('brief-headline').textContent = brief.headline;
  $('brief-findings').replaceChildren(...brief.findings.map(item => el('li', {}, item)));
  $('brief-recommendations').replaceChildren(...brief.recommendations.map(item => el('li', {}, item)));
  show('brief-result');
});

action($('export-btn'), async () => {
  const blob = await (await api(`${sessionUrl}/export?format=csv`)).blob();
  const link = el('a', { href: URL.createObjectURL(blob), download: 'sandbox-attendance.csv' });
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
});

document.addEventListener('visibilitychange', () => phones.forEach(phone => phone.reportVisibility()));

start().catch(err => notify(err.message, 'bad'));
