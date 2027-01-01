'use strict';

// sessionStorage ולא localStorage: הטוקן נמחק כשהלשונית נסגרת, ולא נשאר במחשב הכיתה.
const TOKEN_KEY = 'classpulse:token';
const getToken = () => sessionStorage.getItem(TOKEN_KEY);

let courses = [];
let course = null;
let session = null;
let closeSocket = null;
let poll = null;
let metrics = null;
const students = new Map();  // student_id -> שורת נוכחות
const votes = new Map();     // student_id -> הצבעה
let heldEvents = null;       // אירועים שהגיעו בזמן טעינת המצב המלא, ומופעלים אחריה

// ---------- תקשורת ----------
async function api(url, { method = 'GET', form, json } = {}) {
  const headers = { Authorization: `Bearer ${getToken()}` };
  if (json) headers['Content-Type'] = 'application/json';
  try {
    return await request(url, { method, headers, body: json ? JSON.stringify(json) : form && toForm(form) });
  } catch (err) {
    if (err.status === 401) logout();
    throw err;
  }
}
const apiJson = async (url, options) => (await api(url, options)).json();

function notify(text, kind = '') {
  $('alert').textContent = text;
  $('alert').className = `notice ${kind}`;
  show('alert', Boolean(text));
}

// מחבר טופס לפעולה: מונע שליחה כפולה, מציג המתנה, ומציג שגיאה במקום אחד.
function onSubmit(formId, action) {
  const form = $(formId);
  form.addEventListener('submit', async e => {
    e.preventDefault();
    const button = form.querySelector('button[type=submit]');
    if (button.disabled) return;
    const label = button.textContent;
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    notify('');
    try { await action(text => { button.textContent = text; }); }
    catch (err) { notify(err.message, 'bad'); }
    finally {
      button.disabled = false;
      button.removeAttribute('aria-busy');
      button.textContent = label;
    }
  });
}

async function runJob(job, onTick) {
  const started = Date.now();
  while (Date.now() - started < 300000) {
    const state = await apiJson(`/api/jobs/${job.job_id}`);
    if (state.status === 'done') return state.result;
    if (state.status === 'error') throw new Error(state.error || 'המשימה נכשלה.');
    onTick(`מעבד... ${Math.round((Date.now() - started) / 1000)} שניות`);
    await sleep(1000);
  }
  throw new Error('המשימה חרגה מזמן ההמתנה.');
}

function download(blob, filename) {
  const link = el('a', { href: URL.createObjectURL(blob), download: filename });
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
}

// ---------- התחברות ----------
let registering = false;

function renderAuthMode() {
  $('auth-title').textContent = registering ? 'הרשמת מרצה' : 'כניסת מרצה';
  $('auth-submit').textContent = registering ? 'צור חשבון' : 'התחבר';
  $('auth-toggle').textContent = registering ? 'יש לי חשבון, התחברות' : 'אין לי חשבון, הרשמה';
  $('auth-password').autocomplete = registering ? 'new-password' : 'current-password';
  $('auth-name').required = registering;
  show('name-field', registering);
  show('password-hint', registering);
  show('auth-error', false);
}

$('auth-toggle').addEventListener('click', () => { registering = !registering; renderAuthMode(); });

$('auth-form').addEventListener('submit', async e => {
  e.preventDefault();
  const button = $('auth-submit');
  button.disabled = true;
  show('auth-error', false);
  const body = { email: $('auth-email').value, password: $('auth-password').value };
  if (registering) body.name = $('auth-name').value;
  try {
    const res = await request(`/api/auth/${registering ? 'register' : 'login'}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const { token, lecturer } = await res.json();
    sessionStorage.setItem(TOKEN_KEY, token);
    $('auth-password').value = '';
    await openDashboard(lecturer);
  } catch (err) {
    $('auth-error').textContent = err.message;
    show('auth-error');
  } finally { button.disabled = false; }
});

function logout() {
  sessionStorage.removeItem(TOKEN_KEY);
  leaveSession();
  course = null;
  show('dashboard', false);
  show('auth-view');
}
$('logout-btn').addEventListener('click', logout);

async function openDashboard(lecturer) {
  $('lecturer-name').textContent = lecturer.name;
  show('auth-view', false);
  show('dashboard');
  await loadCourses();
}

// ---------- קורסים ----------
async function loadCourses(selectId) {
  ({ courses } = await apiJson('/api/courses'));
  const select = $('course-select');
  select.replaceChildren(...courses.map(c => el('option', { value: c.id }, c.code ? `${c.name} (${c.code})` : c.name)));
  if (!courses.length) select.append(el('option', { value: '' }, 'אין עדיין קורסים'));
  select.value = selectId || courses[0]?.id || '';
  await selectCourse(select.value);
}

async function selectCourse(courseId) {
  leaveSession();
  course = courses.find(c => c.id === courseId) || null;
  show('course-panel', Boolean(course));
  show('repos-panel', Boolean(course));
  show('compare-result', false);
  if (!course) return;
  const current = course.id;
  const [roster, { sessions }] = await Promise.all([
    apiJson(`/api/courses/${current}/roster`), apiJson(`/api/courses/${current}/sessions`), loadReposStatus(),
  ]);
  if (course?.id !== current) return;  // המרצה כבר עבר לקורס אחר
  $('roster-count').textContent = roster.students.length;
  renderSessions(sessions);
  const open = sessions.find(s => s.status === 'open');
  if (open) await enterSession(open.id);
}

$('course-select').addEventListener('change', e => selectCourse(e.target.value).catch(err => notify(err.message, 'bad')));
$('new-course-btn').addEventListener('click', () => { show('course-error', false); $('course-dialog').showModal(); });
$('course-cancel').addEventListener('click', () => $('course-dialog').close());

$('course-form').addEventListener('submit', async e => {
  e.preventDefault();
  const button = e.target.querySelector('button[type=submit]');
  button.disabled = true;
  try {
    const created = await apiJson('/api/courses', {
      method: 'POST',
      json: {
        name: $('course-name').value,
        code: $('course-code').value,
        anti_cheat_mode: $('course-mode').value,
        privacy_hash_devices: $('course-privacy').checked,
        open_enrollment: $('course-open').checked,
      },
    });
    const file = $('course-roster').files[0];
    $('course-dialog').close();
    e.target.reset();
    let warning = '';
    if (file) {
      try { await apiJson(`/api/courses/${created.id}/roster`, { method: 'POST', form: { file } }); }
      catch (err) { warning = `הקורס נוצר, אך הרשימה לא נטענה: ${err.message}`; }
    }
    await loadCourses(created.id);
    notify(warning || 'הקורס נוצר.', warning ? 'warn' : 'good');
  } catch (err) {
    $('course-error').textContent = err.message;
    show('course-error');
  } finally { button.disabled = false; }
});

onSubmit('roster-form', async () => {
  const result = await apiJson(`/api/courses/${course.id}/roster`, {
    method: 'POST', form: { file: $('roster-file').files[0] },
  });
  $('roster-form').reset();
  $('roster-count').textContent = result.total;
  if (session) await refreshAttendance();
  notify(`הרשימה נטענה: ${result.added} חדשים, ${result.updated} עודכנו, ${result.skipped} שורות דולגו.`, 'good');
});

// ---------- שיעורים ----------
const localTime = value => (value ? new Date(value.replace(' ', 'T')).toLocaleString('he-IL', { dateStyle: 'short', timeStyle: 'short' }) : '-');

function renderSessions(sessions) {
  $('session-title').value = `הרצאה ${sessions.length + 1}`;
  $('sessions-tbody').replaceChildren(...sessions.map(s => el('tr', {},
    el('td', {}, s.title),
    el('td', {}, localTime(s.opened_at)),
    el('td', {}, s.status === 'open' ? 'פתוח' : 'סגור'),
    el('td', {}, el('button', {
      type: 'button', className: 'small outline',
      onclick: () => enterSession(s.id).catch(err => notify(err.message, 'bad')),
    }, 'הצג')),
  )));
}

const reloadSessions = async () =>
  renderSessions((await apiJson(`/api/courses/${course.id}/sessions`)).sessions);

onSubmit('open-session-form', async () => {
  const opened = await apiJson(`/api/courses/${course.id}/sessions`, {
    method: 'POST', form: { title: $('session-title').value },
  });
  await enterSession(opened.id);
  await reloadSessions();
});

function leaveSession() {
  closeSocket?.();
  closeSocket = null;
  session = null;
  poll = null;
  metrics = null;
  students.clear();
  votes.clear();
  show('session-view', false);
}

async function enterSession(sessionId) {
  leaveSession();
  session = { id: sessionId };
  await refreshAttendance();
  show('session-view');
  show('audit-result', false);
  $('final-headcount').value = '';
  renderQr(sessionId);
  // האירוע הראשון מגיע אחרי שההרשמה לעדכונים פעילה, ואז נטען מצב מלא: כך שום רישום לא מתפספס
  closeSocket = liveSocket(`/ws/lecturer/${sessionId}`, {
    hello: () => ({ token: getToken() }),
    onEvent: handleEvent,
    onStatus: connected => { $('live-status').textContent = connected ? 'מחובר, מתעדכן בזמן אמת' : 'החיבור נותק, מתחבר מחדש...'; },
  });
}

function handleEvent(event) {
  if (heldEvents && event.type !== 'ready') heldEvents.push(event);
  else if (event.type === 'ready') refreshAttendance().catch(err => notify(err.message, 'bad'));
  else if (event.type === 'attendance') { students.set(event.student.student_id, event.student); metrics = event.metrics; renderStudent(event.student); renderMetrics(); }
  else if (event.type === 'message') addMessage(event.message);
  else if (event.type === 'vote' && event.poll_id === poll?.id) { votes.set(event.vote.student_id, event.vote); renderPoll(); }
  else if (event.type === 'session_closed') { session.status = 'closed'; renderSession(); }
}

async function refreshAttendance() {
  const mine = heldEvents = [];
  try { await loadAttendance(); }
  finally {
    if (heldEvents === mine) { heldEvents = null; if (session) mine.forEach(handleEvent); }
  }
}

async function loadAttendance() {
  const sessionId = session.id;
  const view = await apiJson(`/api/sessions/${sessionId}/attendance`);
  if (session?.id !== sessionId) return;
  session = view.session;
  metrics = view.metrics;
  students.clear();
  view.students.forEach(s => students.set(s.student_id, s));
  $('attendance-tbody').replaceChildren();
  view.students.forEach(renderStudent);
  $('messages').replaceChildren();
  view.messages.forEach(addMessage);
  if (!view.messages.length) $('messages').append(el('p', { className: 'empty' }, 'ממתין לשאלות סטודנטים...'));
  await setPoll(view.poll);
  renderSession();
  renderMetrics();
}

function renderSession() {
  const open = session.status === 'open';
  $('session-heading').textContent = `${session.title}${open ? '' : ' (סגור)'}`;
  $('class-code').textContent = session.class_code;
  show('projector', open);
  show('close-form', open);
}

function renderMetrics() {
  const n = metrics.checkin_count;
  $('speed').textContent = n
    ? `${n} סטודנטים נרשמו ב-${metrics.elapsed_seconds.toFixed(1)} שניות`
    : 'ממתין לרישום הראשון...';
  $('present-count').textContent = metrics.present_count;
  $('roster-size').textContent = metrics.roster_size;
}

const LEVEL_NAMES = { REGISTERED: 'נרשם', VERIFIED_ACTIVE: 'פעיל', MANUAL_OVERRIDE: 'סימון ידני' };

function renderStudent(student) {
  const present = student.status === 'PRESENT';
  const row = el('tr', { 'data-id': student.student_id },
    el('td', {}, student.student_name),
    el('td', {}, student.group || '-'),
    el('td', {}, el('strong', {}, present ? 'נוכח' : 'נעדר')),
    el('td', {}, LEVEL_NAMES[student.verification_level] || '-'),
    el('td', {}, present ? '' : el('button', {
      type: 'button', className: 'small outline', onclick: e => markPresent(e.target, student.student_id),
    }, 'סמן נוכח')),
  );
  const existing = [...$('attendance-tbody').children].find(r => r.dataset.id === student.student_id);
  if (existing) existing.replaceWith(row); else $('attendance-tbody').append(row);
}

async function markPresent(button, studentId) {
  button.disabled = true;
  try { await api(`/api/sessions/${session.id}/override/${studentId}`, { method: 'POST' }); }
  catch (err) { button.disabled = false; notify(err.message, 'bad'); }
}

async function renderQr(sessionId) {
  let base = location.origin;
  $('qrcode').replaceChildren();
  $('access-url').textContent = 'מכין קישור...';
  // המנהרה הציבורית עולה כמה שניות אחרי השרת. בלעדיה הקישור המקומי עובד רק ברשת הזו
  for (let attempt = 0; attempt < 8; attempt++) {
    const { url } = await apiJson('/api/public-url').catch(() => ({}));
    if (session?.id !== sessionId) return;
    if (url) { base = url; break; }
    if (location.hostname !== 'localhost' && location.hostname !== '127.0.0.1') break;
    if (attempt === 0) drawQr(base);
    await sleep(1500);
  }
  if (session?.id === sessionId) drawQr(base);
}

function drawQr(base) {
  const query = new URLSearchParams({ session: session.id, code: session.class_code });
  const url = `${base}/student?${query}`;
  $('access-url').textContent = url;
  $('qrcode').replaceChildren();
  if (window.QRCode) new QRCode($('qrcode'), { text: url, width: 220, height: 220 });
}

onSubmit('close-form', async () => {
  const closed = await apiJson(`/api/sessions/${session.id}/close`, {
    method: 'POST', form: { final_headcount: $('final-headcount').value || undefined },
  });
  session.status = 'closed';
  renderSession();
  await reloadSessions();
  if (closed.unsaved_records) {
    notify(`הרישום נסגר, אך ${closed.unsaved_records} רשומות לא נשמרו במסד הנתונים. יש לייצא את הדוח עכשיו.`, 'bad');
  } else {
    notify(`הרישום נסגר וכל הנתונים נשמרו. ${closed.metrics.checkin_count} סטודנטים נרשמו ב-${closed.metrics.elapsed_seconds.toFixed(1)} שניות.`, 'good');
  }
});

async function exportSession(format) {
  try {
    const res = await api(`/api/sessions/${session.id}/export?format=${format}`);
    const name = decodeURIComponent((res.headers.get('Content-Disposition') || '').split("UTF-8''")[1] || `attendance.${format}`);
    download(await res.blob(), name);
  } catch (err) { notify(err.message, 'bad'); }
}
$('export-xlsx').addEventListener('click', () => exportSession('xlsx'));
$('export-csv').addEventListener('click', () => exportSession('csv'));

// ---------- בקרה מתמונה ----------
const SUSPICION = { NONE: 'תקין', LOW: 'נמוך', MEDIUM: 'בינוני', HIGH: 'גבוה' };
const levelBadge = level => el('span', { className: `level level-${level in SUSPICION ? level : 'LOW'}` }, SUSPICION[level] || level);

onSubmit('audit-form', async onTick => {
  const sessionId = session.id;
  const job = await apiJson(`/api/sessions/${sessionId}/audit`, {
    method: 'POST', form: { photo: $('class-photo').files[0] },
  });
  const report = await runJob(job, onTick);
  if (session?.id !== sessionId) return;
  show('audit-result');
  $('final-headcount').value = report.ai_headcount;
  $('audit-summary').replaceChildren(levelBadge(report.level),
    ` נספרו ${report.ai_headcount} ראשים, נרשמו ${report.registered_count} (פער: ${report.delta})`);
  $('audit-explanation').textContent = report.explanation;
  $('audit-tbody').replaceChildren(...report.students.map(s => el('tr', {},
    el('td', {}, s.student_name),
    el('td', {}, `${s.polls_answered} סקרים, ${s.questions_sent} שאלות`),
    el('td', {}, levelBadge(s.level)),
    el('td', {}, s.explanation),
  )));
});

// ---------- שאלות וסקרים ----------
function addMessage(message) {
  const box = $('messages');
  if ([...box.children].some(p => p.dataset.id === message.id)) return;
  box.querySelector('.empty')?.remove();
  box.append(el('p', { 'data-id': message.id }, el('strong', {}, `${message.student_name}: `), message.text));
  box.scrollTop = box.scrollHeight;
}

async function setPoll(next) {
  poll = next;
  votes.clear();
  if (poll) {
    const { results } = await apiJson(`/api/polls/${poll.id}/results`);
    results.forEach(v => votes.set(v.student_id, v));
  }
  renderPoll();
}

function renderPoll() {
  show('poll-results', Boolean(poll));
  if (!poll) return;
  $('poll-heading').textContent = poll.question;
  $('poll-tally').textContent = poll.options
    .map(option => `${option}: ${[...votes.values()].filter(v => v.answer === option).length}`).join(' | ');
  $('poll-tbody').replaceChildren(...[...votes.values()].map(v => el('tr', {}, el('td', {}, v.student_name), el('td', {}, v.answer))));
}

onSubmit('poll-form', async () => {
  const created = await apiJson(`/api/sessions/${session.id}/polls`, {
    method: 'POST', form: { question: $('poll-question').value, options: $('poll-options').value },
  });
  $('poll-form').reset();
  await setPoll(created);
});

onSubmit('summary-form', async onTick => {
  const title = session.title;
  const job = await apiJson(`/api/sessions/${session.id}/summarize`, {
    method: 'POST', form: { file: $('summary-file').files[0] },
  });
  const { summary } = await runJob(job, onTick);
  download(new Blob([summary], { type: 'text/markdown' }), `סיכום_${title}.md`);
});

// ---------- השוואת מטלות ----------
async function loadReposStatus() {
  const { count } = await apiJson(`/api/courses/${course.id}/repos/status`);
  $('repos-status').textContent = count ? `מאגר פעיל: ${count} מטלות` : 'המאגר ריק. יש להעלות קובץ קישורים.';
}

onSubmit('repos-form', async () => {
  const result = await apiJson(`/api/courses/${course.id}/repos/import`, {
    method: 'POST', form: { file: $('repos-csv').files[0] },
  });
  $('repos-form').reset();
  await loadReposStatus();
  notify(`נטענו ${result.added} מטלות חדשות, ${result.updated} עודכנו, ${result.skipped} דולגו.`, 'good');
});

onSubmit('compare-form', async () => {
  const query = new URLSearchParams({ my_repo_url: $('my-repo-url').value.trim() });
  show('compare-result', false);
  const data = await apiJson(`/api/courses/${course.id}/repos/compare?${query}`);
  $('compare-result').className = `notice ${data.flagged ? 'bad' : 'good'}`;
  $('compare-result').textContent =
    `דמיון מרבי ${data.similarity}% מול ${data.compared_count} מטלות. ${data.flagged ? 'חשד לדמיון.' : 'תקין.'}`
    + (data.failed_count ? ` ${data.failed_count} מטלות לא נטענו.` : '');
  show('compare-result');
});

// ---------- כניסה ----------
(async () => {
  renderAuthMode();
  if (!getToken()) return show('auth-view');
  try { await openDashboard(await apiJson('/api/auth/me')); }
  catch (err) { if (getToken()) { show('dashboard'); notify(err.message, 'bad'); } }
})();
