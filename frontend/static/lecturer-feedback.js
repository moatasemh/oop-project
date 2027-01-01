'use strict';
// משוב ומגמות: כרטיסי היציאה של השיעור, תדריך לשיעור הבא, והשוואה בין שיעורי הקורס.

const PACE_LABELS = { too_slow: 'איטי מדי', just_right: 'בדיוק', too_fast: 'מהיר מדי' };
const BRIEF_SOURCES = { gemini: 'נוצר בעזרת AI', rules: 'נוצר לפי כללים קבועים, ללא AI' };
let feedbackTimer = null;

function resetFeedback() {
  clearTimeout(feedbackTimer);
  feedbackTimer = null;
  show('session-feedback', false);
}

// מחזיר true אם האירוע טופל כאן. בסוף שיעור מגיעים עשרות משובים יחד, ולכן נטען לכל היותר פעם בשנייה
function handleFeedbackEvent(event) {
  if (event.type !== 'feedback_updated') return false;
  feedbackTimer ??= setTimeout(() => {
    feedbackTimer = null;
    loadFeedback().catch(err => notify(err.message, 'bad'));
  }, 1000);
  return true;
}

const stars = rating => '★'.repeat(Math.round(rating)) + '☆'.repeat(5 - Math.round(rating));

async function loadFeedback() {
  const sessionId = session?.id;
  if (!sessionId) return;
  const [summary, { brief }] = await Promise.all([
    apiJson(`/api/sessions/${sessionId}/feedback/summary`), apiJson(`/api/sessions/${sessionId}/brief`),
  ]);
  if (session?.id !== sessionId) return;
  show('session-feedback');
  $('feedback-heading').textContent = `משוב על ${session.title}`;
  $('feedback-count').textContent = `${summary.ticket_count} משובים מתוך ${summary.present_count} נוכחים`;
  const has = summary.ticket_count > 0;
  show('feedback-empty', !has);
  show('feedback-cards', has);
  if (has) renderTickets(summary);
  renderPollSummary(summary);
  renderBrief(brief);
}

function renderTickets(summary) {
  $('clarity-stars').textContent = stars(summary.average_clarity);
  $('clarity-value').textContent = `${summary.average_clarity} מתוך 5`;
  $('pace-bars').replaceChildren(...staticBars(
    Object.entries(summary.pace_distribution).map(([pace, count]) => ({ label: PACE_LABELS[pace], count }))));
  $('tag-bars').replaceChildren(...staticBars(
    summary.tag_counts.filter(t => t.count).map(t => ({ label: t.tag, count: t.count, of: summary.ticket_count }))));
  show('comments-card', summary.comments.length > 0);
  $('comments-list').replaceChildren(...summary.comments.map(comment => el('li', {}, el('span', { dir: 'auto' }, comment))));
}

function renderPollSummary(summary) {
  const { polls, confusion_peaks: peaks } = summary;
  show('poll-summary', polls.length > 0 || peaks.length > 0);
  $('poll-summary-list').replaceChildren(
    ...peaks.map(p => el('li', {}, `שיא בלבול בדקה ${p.minute}: ${p.active_percent}% (${p.active_count} סטודנטים)`)),
    ...polls.map(p => {
      const leader = p.results.reduce((a, b) => (b.count > a.count ? b : a));
      const outcome = !p.total ? 'איש לא הצביע'
        : p.accuracy_percent !== null ? `${p.accuracy_percent}% ענו "${p.correct_answer}"`
          : `התשובה המובילה: ${leader.option} (${leader.percent}%)`;
      return el('li', {}, `${p.question} ${outcome}`);
    }),
  );
}

// ---------- תדריך ----------
function renderBrief(brief) {
  show('brief-result', Boolean(brief));
  $('brief-btn').textContent = brief ? 'עדכן את התדריך' : 'צור תדריך הכנה לשיעור הבא (AI)';
  if (!brief) return;
  $('brief-headline').textContent = brief.headline;
  $('brief-findings').replaceChildren(...brief.findings.map(item => el('li', {}, item)));
  $('brief-recommendations').replaceChildren(...brief.recommendations.map(item => el('li', {}, item)));
  $('brief-source').textContent = `${BRIEF_SOURCES[brief.source] || ''} · ${localTime(brief.generated_at)}`;
}

$('brief-btn').addEventListener('click', async e => {
  const sessionId = session.id;
  e.target.disabled = true;
  e.target.setAttribute('aria-busy', 'true');
  try {
    const { brief } = await apiJson(`/api/sessions/${sessionId}/brief`, { method: 'POST' });
    if (session?.id === sessionId) renderBrief(brief);
  } catch (err) { notify(err.message, 'bad'); }
  finally { e.target.disabled = false; e.target.removeAttribute('aria-busy'); }
});

// ---------- מגמות בקורס ----------
async function loadTrends() {
  const courseId = course?.id;
  if (!courseId) return;
  let trends;
  try { trends = await apiJson(`/api/courses/${courseId}/trends`); }
  catch (err) { notify(err.message, 'bad'); return; }
  if (course?.id !== courseId) return;
  const { sessions, top_tags: topTags } = trends;
  show('trends-empty', !sessions.length);
  show('trends', sessions.length > 0);
  if (!sessions.length) return;

  const series = (key, unit) => sessions.map(s => ({
    label: shortDate(s.opened_at), value: s[key],
    detail: `${s.title}: ${s[key]}${unit}`,
  }));
  const chart = (title, key, options) => el('figure', { className: 'trend' }, el('figcaption', {}, title),
    sessions.some(s => s[key] !== null)
      ? lineChart(series(key, options.unit || ''), { dots: true, name: title, width: 380, ...options })
      : el('p', { className: 'muted' }, 'אין עדיין נתונים'));
  $('trend-charts').replaceChildren(
    chart('נוכחות (% מהרשימה)', 'attendance_rate', { max: 100, unit: '%' }),
    chart('בהירות ממוצעת (1 עד 5)', 'average_clarity', { min: 1, max: 5 }),
    chart('שיא הבלבול (% מהכיתה)', 'confusion_peak_percent', { max: 100, unit: '%' }),
  );
  $('trend-tags').replaceChildren(...topTags.map(t => el('span', { className: 'chip' }, `${t.tag}: ${t.count}`)));
  $('trends-tbody').replaceChildren(...sessions.map(s => el('tr', {},
    el('td', {}, s.title),
    el('td', {}, shortDate(s.opened_at)),
    el('td', {}, `${s.attendance_count}${s.attendance_rate === null ? '' : ` (${s.attendance_rate}%)`}`),
    el('td', {}, `${s.checkin_seconds} שניות`),
    el('td', {}, s.average_clarity === null ? '-' : `${s.average_clarity} (${s.ticket_count})`),
    el('td', {}, s.confusion_peak_minute === null ? '-' : `${s.confusion_peak_percent}% בדקה ${s.confusion_peak_minute}`),
  )));
}

const shortDate = value => new Date(value.replace(' ', 'T')).toLocaleDateString('he-IL', { day: 'numeric', month: 'numeric' });
