'use strict';
// סקר חי, כפתור "איבדתי אותך" וכרטיס יציאה. נטען לפני student.js, ומשתמש ב-me, ב-session וב-store שלו רק מתוך פונקציות.

const VOTED_KEY = 'classpulse:voted_polls';
const pulseKey = () => `classpulse:pulse:${sessionId}`;
const feedbackKey = () => `classpulse:feedback:${sessionId}`;

// השרת מזהה כפילות, ולכן בטוח לשלוח שוב אחרי תקלת רשת
async function sendSafely(url, options, attempts = 4) {
  for (let attempt = 0; ; attempt++) {
    try { return await (await request(url, options)).json(); }
    catch (err) {
      if (!err.isTransient || err.status === 429 || attempt + 1 >= attempts) throw err;
      await sleep(backoffMs(attempt));
    }
  }
}

// ---------- סקר ----------
let shownPoll = null;
let pollHideTimer = null;

// מחזיר true אם האירוע טופל כאן. 'poll' הוא המצב המלא שמגיע בכל התחברות, גם אחרי ניתוק
function handleLiveEvent(event) {
  switch (event.type) {
    case 'poll': if (event.poll?.id !== shownPoll?.id) showPoll(event.poll); return true;
    case 'poll_opened': showPoll(event.poll); navigator.vibrate?.(200); return true;
    case 'poll_updated': if (event.poll_id === shownPoll?.id) $('poll-answered').textContent = `ענו עד כה: ${event.total}`; return true;
    case 'poll_closed': if (event.poll_id === shownPoll?.id) endPoll(); return true;
    case 'session_closed': endSession(); return true;
    case 'session_closed_feedback': endSession(); openExitTicket(); return true;
    default: return false;
  }
}

function showPoll(poll) {
  clearTimeout(pollHideTimer);
  shownPoll = poll;
  show('poll-card', false);  // הסרה והחזרה מפעילות מחדש את אנימציית הכניסה
  if (!poll) return;
  $('poll-question').textContent = poll.question;
  $('poll-answered').textContent = '';
  $('poll-note').textContent = '';
  if (store.read(VOTED_KEY, []).includes(poll.id)) renderVoted();
  else if (!me.student_token) {
    $('poll-options').replaceChildren(el('p', { className: 'notice warn' }, 'אפשר להצביע רק מהמכשיר שממנו נרשמת לנוכחות.'));
  } else {
    const buttons = poll.options.map(option => el('button', {
      type: 'button', className: 'outline', onclick: () => vote(poll, option, buttons),
    }, option));
    $('poll-options').replaceChildren(...buttons);
  }
  void $('poll-card').offsetWidth;
  show('poll-card');
}

function renderVoted(answer) {
  $('poll-options').replaceChildren(
    el('p', { className: 'notice good' }, answer ? `נבחר: ${answer}` : 'הצבעתך נקלטה.'),
    el('span', { className: 'chip good' }, '✓ השתתפותך נרשמה — אמינות מלאה'),
  );
}

async function vote(poll, answer, buttons) {
  buttons.forEach(b => { b.disabled = true; });
  $('poll-note').textContent = 'שולח...';
  try {
    const { status } = await sendSafely('/api/polls/vote', {
      method: 'POST',
      body: toForm({ session_id: sessionId, poll_id: poll.id, student_token: me.student_token, answer }),
    });
    store.write(VOTED_KEY, [...store.read(VOTED_KEY, []), poll.id].slice(-50));
    if (shownPoll?.id !== poll.id) return;  // המרצה כבר עבר לסקר הבא
    $('poll-note').textContent = '';
    renderVoted(status === 'success' ? answer : undefined);
  } catch (err) {
    if (shownPoll?.id !== poll.id) return;
    $('poll-note').textContent = err.message;
    buttons.forEach(b => { b.disabled = false; });
  }
}

function endPoll() {
  shownPoll = null;
  $('poll-options').querySelectorAll('button').forEach(b => { b.disabled = true; });
  $('poll-note').textContent = 'הסקר נסגר.';
  pollHideTimer = setTimeout(() => show('poll-card', false), 4000);
}

// ---------- איבדתי אותך ----------
let stopPulseClock = () => {};

function coolDown(seconds) {
  stopPulseClock();
  $('pulse-btn').disabled = true;
  stopPulseClock = runClock(seconds * 1000, left => {
    if (session.status !== 'open') return;
    $('pulse-note').textContent = left ? `נשלח. אפשר ללחוץ שוב בעוד ${left} שניות` : PULSE_HINT;
    if (!left) $('pulse-btn').disabled = false;
  });
}
const PULSE_HINT = 'אנונימי: המרצה רואה רק כמה לחצו, לא מי.';

function preparePulse() {
  $('pulse-note').textContent = me.student_token ? PULSE_HINT : 'זמין רק מהמכשיר שממנו נרשמת לנוכחות.';
  $('pulse-btn').disabled = !me.student_token;
  const left = Math.ceil((store.read(pulseKey(), 0) - Date.now()) / 1000);
  if (left > 0) coolDown(Math.min(left, 60));
}

$('pulse-btn').addEventListener('click', async () => {
  $('pulse-btn').disabled = true;
  let wait = 0;
  try {
    const result = await sendSafely(`/api/sessions/${encodeURIComponent(sessionId)}/pulse`, {
      method: 'POST', body: toForm({ student_token: me.student_token }),
    });
    wait = result.cooldown_seconds;
  } catch (err) {
    wait = err.retryAfter;  // הלחיצה הקודמת נקלטה, גם אם התשובה עליה אבדה
    if (!wait) { $('pulse-note').textContent = err.message; $('pulse-btn').disabled = false; return; }
  }
  store.write(pulseKey(), Date.now() + wait * 1000);
  coolDown(wait);
});

function endSession() {
  session.status = 'closed';
  stopPulseClock();
  $('pulse-btn').disabled = true;
  $('pulse-note').textContent = 'השיעור הסתיים.';
  if (shownPoll) endPoll();
}

// ---------- כרטיס יציאה ----------
function openExitTicket() {
  if (!me.student_token || store.read(feedbackKey())) return;
  show('exit-btn');
  show('exit-error', false);
  if (!$('exit-dialog').open) $('exit-dialog').showModal();
}
$('exit-btn').addEventListener('click', openExitTicket);
$('exit-later').addEventListener('click', () => $('exit-dialog').close());

const chosen = name => $('exit-form').querySelector(`input[name=${name}]:checked`)?.value;

$('exit-form').addEventListener('change', () => {
  const rating = Number(chosen('clarity') || 0);
  $('exit-form').querySelectorAll('input[name=clarity]').forEach(input => {
    input.parentElement.classList.toggle('on', Number(input.value) <= rating);
  });
  $('exit-submit').disabled = !(rating && chosen('pace'));
});

$('exit-form').addEventListener('submit', async e => {
  e.preventDefault();
  const button = $('exit-submit');
  button.disabled = true;
  show('exit-error', false);
  try {
    const { message } = await sendSafely(`/api/sessions/${encodeURIComponent(sessionId)}/feedback`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        student_token: me.student_token,
        clarity_rating: Number(chosen('clarity')),
        pace_rating: chosen('pace'),
        tags: [...$('exit-form').querySelectorAll('input[name=tags]:checked')].map(input => input.value),
        comment: $('exit-comment').value,
      }),
    });
    store.write(feedbackKey(), true);
    show('exit-btn', false);
    $('exit-thanks').textContent = message;
    show('exit-thanks');
    show('exit-form', false);
    setTimeout(() => $('exit-dialog').close(), 2500);
  } catch (err) {
    $('exit-error').textContent = err.message;
    show('exit-error');
    button.disabled = false;
  }
});
