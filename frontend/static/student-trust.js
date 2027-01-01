'use strict';
// טביעת מכשיר ואתגר האימות בטלפון הסטודנט. נטען לפני student.js.

// ---------- טביעת מכשיר ----------
function canvasPrint() {
  const draw = () => {
    const canvas = el('canvas', { width: 220, height: 40 });
    const ctx = canvas.getContext('2d');
    ctx.font = '16px Arial';
    ctx.fillStyle = '#f60';
    ctx.fillRect(100, 2, 60, 20);
    ctx.fillStyle = '#069';
    ctx.fillText('שיעור חכם ☂ 7Q', 4, 24);
    return canvas.toDataURL();
  };
  try {
    const first = draw();
    return first === draw() ? first : '';  // דפדפן שמוסיף רעש אקראי: ערך לא יציב מזיק יותר משהוא עוזר
  } catch { return ''; }
}

// cyrb53. גיבוב קצר שעובד גם ב-http מקומי, שבו crypto.subtle חסום. הגיבוב המאובטח נעשה בשרת
function shortHash(text) {
  let a = 0xdeadbeef, b = 0x41c6ce57;
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    a = Math.imul(a ^ code, 2654435761);
    b = Math.imul(b ^ code, 1597334677);
  }
  a = Math.imul(a ^ (a >>> 16), 2246822507) ^ Math.imul(b ^ (b >>> 13), 3266489909);
  b = Math.imul(b ^ (b >>> 16), 2246822507) ^ Math.imul(a ^ (a >>> 13), 3266489909);
  return (4294967296 * (2097151 & b) + (a >>> 0)).toString(16).padStart(14, '0');
}

// רק תכונות שזהות גם בגלישה פרטית. המסך ממוין, כדי שסיבוב הטלפון לא ישנה את התוצאה
const deviceFingerprint = (() => {
  let value = '';
  return () => (value ||= shortHash([
    navigator.userAgent, navigator.platform, navigator.hardwareConcurrency, navigator.maxTouchPoints,
    Math.max(screen.width, screen.height), Math.min(screen.width, screen.height), screen.colorDepth,
    Intl.DateTimeFormat().resolvedOptions().timeZone, canvasPrint(),
  ].join('|')));
})();

// ---------- אתגר אימות ----------
let shownChallengeId = null;
let stopChallengeClock = () => {};

const CHALLENGE_MESSAGES = {
  passed: ['✓ אומתת בהצלחה!', 'good'],
  failed: ['הסמל שנבחר אינו הסמל שעל המקרן. אפשר לפנות למרצה.', 'bad'],
  missed: ['הזמן נגמר. אם הנך בכיתה, יש לפנות למרצה.', 'warn'],
};

function showChallenge(prompt, sendAnswer) {
  if (prompt.challenge_id === shownChallengeId) return;
  shownChallengeId = prompt.challenge_id;
  show('challenge-question');
  show('challenge-result', false);
  show('challenge-close', false);
  const buttons = prompt.options.map(symbol => el('button', {
    type: 'button', className: 'symbol-button', 'aria-label': symbol.label_he,
    onclick: async () => {
      buttons.forEach(b => { b.disabled = true; });
      try { showChallengeResult(prompt.challenge_id, await sendAnswer(prompt.challenge_id, symbol.id)); }
      catch (err) {
        if (err.isTransient) buttons.forEach(b => { b.disabled = false; });  // הרשת נפלה: אפשר לנסות שוב
        else showChallengeNotice(err.message, 'bad');
      }
    },
  }, symbolSvg(symbol), el('span', {}, symbol.label_he)));
  $('challenge-options').replaceChildren(...buttons);
  runBar($('challenge-bar'), prompt.expires_in_ms, prompt.duration_ms);
  stopChallengeClock();
  stopChallengeClock = runClock(prompt.expires_in_ms, seconds => {
    $('challenge-seconds').textContent = seconds;
    if (seconds === 0) buttons.forEach(b => { b.disabled = true; });  // התוצאה עצמה מגיעה מהשרת
  });
  if (!$('challenge-dialog').open) $('challenge-dialog').showModal();
  navigator.vibrate?.(300);
}

function showChallengeResult(challengeId, result) {
  if (challengeId !== shownChallengeId || !CHALLENGE_MESSAGES[result]) return;
  showChallengeNotice(...CHALLENGE_MESSAGES[result]);
}

function showChallengeNotice(text, kind) {
  stopChallengeClock();
  show('challenge-question', false);
  $('challenge-result').textContent = text;
  $('challenge-result').className = `notice big ${kind}`;
  show('challenge-result');
  show('challenge-close');
}

$('challenge-close').addEventListener('click', () => $('challenge-dialog').close());
// כפתור "חזרה" בטלפון לא יסגור בטעות אתגר פעיל
$('challenge-dialog').addEventListener('cancel', e => { if (!$('challenge-question').hidden) e.preventDefault(); });
