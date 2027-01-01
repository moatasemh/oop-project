'use strict';
// מד הבלבול החי. מגיעים אליו רק מספרים, ולעולם לא מי לחץ.

const AMBER_FROM = 15;
const CONFUSION_LEVELS = {
  good: ['✓', 'הכיתה איתך'],
  warn: ['!', 'חלק מהכיתה מתקשה'],
  bad: ['✋', 'עצור — חלק מהכיתה אבדה'],
  closed: ['', 'השיעור הסתיים'],
};

function resetConfusion() { $('confusion-chart').replaceChildren(); }

function renderConfusion({ active_count: count, active_percent: percent, alert, timeline }) {
  const level = session.status === 'closed' ? 'closed' : alert ? 'bad' : percent >= AMBER_FROM ? 'warn' : 'good';
  const [icon, label] = CONFUSION_LEVELS[level];
  $('confusion-meter').className = `meter ${level}`;
  $('confusion-percent').textContent = `${percent}%`;
  const text = `${icon} ${label}`.trim();
  // קורא מסך מקריא רק כשהמצב משתנה, ולא בכל עדכון של המספר
  if ($('confusion-label').textContent !== text) $('confusion-label').textContent = text;
  $('confusion-count').textContent = count === 1 ? 'סטודנט אחד לחץ "איבדתי אותך" ב-3 הדקות האחרונות'
    : `${count} סטודנטים לחצו "איבדתי אותך" ב-3 הדקות האחרונות`;
  // ההתראה מופיעה גם בסרגל הצמוד, כי המד עצמו עלול להיות מחוץ למסך
  show('live-alert', level === 'bad');
  $('live-alert').textContent = `✋ ${percent}% איבדו אותך`;
  const peak = Math.max(0, ...timeline.map(b => b.active_percent));
  $('confusion-chart').replaceChildren(lineChart(
    timeline.map(b => ({
      label: `דקה ${b.minute}`, value: b.active_percent,
      detail: `דקה ${b.minute}: ${b.active_percent}% (${b.active_count} סטודנטים)`,
    })),
    { max: peak > 50 ? 100 : 50, unit: '%', name: 'אחוז המבולבלים לפי דקה', threshold: { value: 25, label: 'סף התראה 25%' } },
  ));
}
