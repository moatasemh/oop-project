'use strict';
// פאנל האמינות של המרצה: קוד QR מתחלף, פערי נוכחות, חשודים ואתגר אימות.
// נטען לפני lecturer.js, ולכן משתמש במשתנים שלו (session, course, apiJson) רק מתוך פונקציות.

const QR_SIZE = 280;
let qr = { base: '', token: null };
let qrMaker = null;
let audit = null;
let auditTimer = null;
let overlayChallengeId = null;
let stopOverlayClock = () => {};

// ---------- קוד QR מתחלף ----------
function resetTrustPanel() {
  clearTimeout(auditTimer);
  auditTimer = null;
  audit = null;
  qr = { base: '', token: null };
  closeOverlay();
}

function setQrBase(base) { qr.base = base; drawQr(); }
function setQrToken(rolling) { qr.token = rolling; drawQr(); }

function studentUrl(withToken) {
  const query = new URLSearchParams({ session: session.id, code: session.class_code });
  if (withToken && qr.token) query.set('qr', qr.token.token);
  return `${qr.base}/student?${query}`;
}

function drawQr() {
  if (!qr.base || !session?.class_code) return;
  const mode = course.anti_cheat_mode;
  const rotating = mode !== 'fast' && Boolean(qr.token);
  // במצב מחמיר הקלדת הקישור לא תעבוד, ולכן אין טעם להציג אותו
  $('access-url').textContent = mode === 'strict' ? 'הרישום אפשרי רק בסריקה חיה של הקוד' : studentUrl(false);
  show('qr-bar', rotating);
  if (rotating) runBar($('qr-bar'), qr.token.expires_in_ms, qr.token.period_ms);
  if (!window.QRCode) return;
  // הספרייה מציירת על קנבס נסתר, והתוצאה מועתקת בבת אחת: כך הקוד המוקרן לא מהבהב בהחלפה
  qrMaker ??= new QRCode($('qr-source'), { width: QR_SIZE, height: QR_SIZE, correctLevel: QRCode.CorrectLevel.M });
  qrMaker.makeCode(studentUrl(rotating));
  $('qr-canvas').getContext('2d').drawImage($('qr-source').querySelector('canvas'), 0, 0);
}

$('session-mode').addEventListener('change', async e => {
  const select = e.target;
  select.disabled = true;
  try {
    replaceCourse(await apiJson(`/api/courses/${course.id}`, { method: 'PATCH', json: { anti_cheat_mode: select.value } }));
  } catch (err) { notify(err.message, 'bad'); }
  finally {
    select.disabled = false;
    select.value = course.anti_cheat_mode;
  }
});

// ---------- פאנל ----------
const TRUST_LABELS = {
  trusted: ['אמין', 'good'],
  verified_live: ['אומת באתגר', 'good'],
  suspicious: ['חשוד', 'warn'],
  flagged: ['חשד גבוה', 'bad'],
  flagged_unverified: ['לא אומת', 'bad'],
};
const CHIP_KINDS = { positive: 'good', info: '', low: 'warn', medium: 'warn', high: 'bad' };

function trustBadge(student) {
  const [label, kind] = TRUST_LABELS[student.trust_status] || ['-', ''];
  return el('span', { className: `chip ${kind}`, title: label }, `${student.trust_score} · ${label}`);
}

// אירועים מגיעים בצרורות בזמן רישום, ולכן הפאנל נטען מחדש לכל היותר פעם בשנייה
function scheduleAudit(delay = 1000) {
  if (auditTimer && delay) return;
  clearTimeout(auditTimer);
  auditTimer = setTimeout(() => { auditTimer = null; loadAudit().catch(err => notify(err.message, 'bad')); }, delay);
}

async function loadAudit() {
  const sessionId = session?.id;
  if (!sessionId) return;
  const view = await apiJson(`/api/sessions/${sessionId}/audit`);
  if (session?.id !== sessionId) return;
  audit = view;
  renderAudit();
  if (view.active_challenge && view.active_challenge.challenge_id !== overlayChallengeId) openOverlay(view.active_challenge);
}

function renderHeadcount({ headcount, checked_in: checkedIn, delta, audit_mode: auditMode }) {
  show('gap-alert', auditMode);
  $('gap-alert').textContent = auditMode ? `זוהה פער של ${delta} סטודנטים! נרשמו ${checkedIn}, ונספרו בכיתה ${headcount}.` : '';
  const most = Math.max(headcount ?? 0, checkedIn, 1);
  $('headcount-label').textContent = `ספירת ראשים (${headcount ?? 'טרם נספר'})`;
  $('checkedin-label').textContent = `נרשמו (${checkedIn})`;
  $('headcount-fill').style.width = `${((headcount ?? 0) / most) * 100}%`;
  $('checkedin-fill').style.width = `${(checkedIn / most) * 100}%`;
  $('checkedin-fill').classList.toggle('over', auditMode);
}

function renderAudit() {
  renderHeadcount(audit);
  $('trust-distribution').replaceChildren(...Object.entries(TRUST_LABELS)
    .filter(([status]) => audit.trust_distribution[status])
    .map(([status, [label, kind]]) => el('span', { className: `chip ${kind}` }, `${label}: ${audit.trust_distribution[status]}`)));

  $('suspects-tbody').replaceChildren(...audit.suspects.map((s, i) => el('tr', {},
    el('td', {}, String(i + 1)),
    el('td', {}, s.student_name),
    el('td', {}, trustBadge(s)),
    el('td', {}, ...s.evidence.map(signal => el('span', {
      className: `chip ${CHIP_KINDS[signal.severity] || ''}`,
      title: signal.delta ? `${signal.delta > 0 ? '+' : ''}${signal.delta}` : '',
    }, signal.reason_he))),
  )));
  show('suspects-table', audit.suspects.length > 0);
  show('no-suspects', audit.suspects.length === 0);

  show('collusion', audit.collusion_pairs.length > 0);
  $('collusion-list').replaceChildren(...collusionGroups(audit.collusion_pairs).map(names => el('li', {}, names.join(' ↔ '))));

  show('challenge-history', audit.challenge_history.length > 0);
  $('challenge-history-list').replaceChildren(...audit.challenge_history.map(c => {
    const results = Object.values(c.results);
    const count = result => results.filter(r => r === result).length;
    return el('li', {}, `${localTime(c.started_at)}: אומתו ${count('passed')}, טעו ${count('failed')}, לא ענו ${count('missed')}`);
  }));
  $('challenge-btn').disabled = audit.suspects.length === 0;
}

function collusionGroups(pairs) {
  const groups = new Map();
  for (const pair of pairs) {
    if (!groups.has(pair.collusion_group)) groups.set(pair.collusion_group, new Map());
    pair.students.forEach(s => groups.get(pair.collusion_group).set(s.student_id, s.student_name));
  }
  return [...groups.values()].map(members => [...members.values()]);
}

// ---------- אתגר: תצוגת מקרן ----------
$('challenge-btn').addEventListener('click', async e => {
  e.target.disabled = true;
  notify('');
  try { openOverlay(await apiJson(`/api/sessions/${session.id}/challenge`, { method: 'POST', json: {} })); }
  catch (err) { notify(err.message, 'bad'); }
  finally { e.target.disabled = false; }
});

function openOverlay(challenge) {
  if (challenge.challenge_id === overlayChallengeId) return;
  closeOverlay();
  overlayChallengeId = challenge.challenge_id;
  $('overlay-symbol').replaceChildren(symbolSvg(challenge.target));
  $('overlay-title').textContent = challenge.target.label_he;
  show('overlay-close', false);
  show('overlay-bar');
  renderOverlayCounts(challenge.counts);
  runBar($('overlay-bar'), challenge.expires_in_ms, challenge.duration_ms);
  stopOverlayClock = runClock(challenge.expires_in_ms, seconds => { $('overlay-seconds').textContent = seconds; });
  $('challenge-overlay').showModal();
}

function renderOverlayCounts({ verified, failed, missed, pending }) {
  $('overlay-counts').textContent = `אומתו: ${verified} | נכשלו/ממתינים: ${failed + missed + pending}`;
}

function finishOverlay() {
  stopOverlayClock();
  show('overlay-bar', false);
  $('overlay-seconds').textContent = 'האתגר הסתיים';
  show('overlay-close');
}

function closeOverlay() {
  stopOverlayClock();
  overlayChallengeId = null;
  if ($('challenge-overlay').open) $('challenge-overlay').close();
}
$('overlay-close').addEventListener('click', closeOverlay);

// מחזיר true אם האירוע טופל כאן
function handleTrustEvent(event) {
  switch (event.type) {
    case 'qr_token': setQrToken(event); return true;
    case 'trust_panel':  // סטודנט השתתף: הפאנל מגיע מוכן, ואין צורך לטעון אותו שוב
      if (!audit) return true;
      clearTimeout(auditTimer);
      auditTimer = null;
      audit = { ...audit, ...event };
      renderAudit();
      return true;
    case 'audit_alert': renderHeadcount(event); scheduleAudit(0); return true;
    case 'challenge_started': openOverlay(event); return true;
    case 'challenge_progress':
    case 'challenge_resolved':
      if (event.challenge_id === overlayChallengeId) {
        renderOverlayCounts(event.counts);
        if (event.type === 'challenge_resolved') finishOverlay();
      }
      scheduleAudit(event.type === 'challenge_resolved' ? 0 : 1000);
      return true;
    default: return false;
  }
}
