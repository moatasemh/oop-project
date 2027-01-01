'use strict';
// סקרים בלחיצה אחת. התוצאות מגיעות מוכנות ב-WebSocket, ולכן אין כאן שליפה חוזרת.

const MARKABLE_POLLS = ['board_abcd', 'custom'];
let poll = null;
let pollRows = new Map();  // אפשרות -> שורת תוצאה

function resetPoll() { setPoll(null); show('poll-form', false); }

function setPoll(next) {
  const isNew = next?.id !== poll?.id;
  poll = next;
  show('poll-results', Boolean(poll));
  if (!poll) { pollRows = new Map(); return; }
  if (isNew) buildPoll();
  renderPoll();
}

function buildPoll() {
  $('poll-heading').textContent = poll.question;
  $('poll-voters').open = false;
  $('poll-voters-list').replaceChildren();
  pollRows = new Map(poll.options.map(option => [option, barRow(option, MARKABLE_POLLS.includes(poll.kind)
    ? el('button', { type: 'button', className: 'small outline', onclick: () => closePoll(option) }, 'זו הנכונה')
    : '')]));
  $('poll-bars').replaceChildren(...[...pollRows.values()].map(row => row.node));
}

function renderPoll() {
  const open = poll.status === 'active';
  const accuracy = poll.accuracy_percent === null ? '' : ` · ${poll.accuracy_percent}% ענו "${poll.correct_answer}"`;
  $('poll-status').textContent = `${open ? 'פתוח' : 'נסגר'} · ענו ${poll.total} מתוך ${poll.present}${accuracy}`;
  poll.results.forEach(r => pollRows.get(r.option).update(r.count, r.percent, { correct: r.option === poll.correct_answer }));
  show('poll-close', open);
}

// מחזיר true אם האירוע טופל כאן
function handlePollEvent(event) {
  if (event.type === 'poll_opened') setPoll(event.poll);
  else if (event.type === 'poll_updated' || event.type === 'poll_closed') { if (event.poll.id === poll?.id) setPoll(event.poll); }
  else return false;
  return true;
}

async function closePoll(correctAnswer) {
  try {
    const closed = await apiJson(`/api/sessions/${session.id}/polls/${poll.id}/close`, {
      method: 'POST', form: { correct_answer: correctAnswer },
    });
    if (closed.id === poll?.id) setPoll(closed);
  } catch (err) { notify(err.message, 'bad'); }
}
$('poll-close').addEventListener('click', () => closePoll());

document.querySelectorAll('[data-template]').forEach(button => button.addEventListener('click', async () => {
  button.disabled = true;
  notify('');
  try {
    setPoll(await apiJson(`/api/sessions/${session.id}/polls/quick`, { method: 'POST', json: { template: button.dataset.template } }));
  } catch (err) { notify(err.message, 'bad'); }
  finally { button.disabled = false; }
}));

$('poll-custom').addEventListener('click', () => {
  show('poll-form', $('poll-form').hidden);
  if (!$('poll-form').hidden) $('poll-question').focus();
});

onSubmit('poll-form', async () => {
  setPoll(await apiJson(`/api/sessions/${session.id}/polls`, {
    method: 'POST', form: { question: $('poll-question').value, options: $('poll-options').value },
  }));
  $('poll-form').reset();
  show('poll-form', false);
});

// השמות נטענים רק כשהמרצה פותח אותם, כי המסך הזה בדרך כלל מוקרן לכיתה
$('poll-voters').addEventListener('toggle', async () => {
  if (!$('poll-voters').open || !poll) return;
  try {
    const { results } = await apiJson(`/api/polls/${poll.id}/results`);
    $('poll-voters-list').replaceChildren(...results.map(v => el('li', {}, `${v.student_name}: ${v.answer}`)));
  } catch (err) { notify(err.message, 'bad'); }
});
