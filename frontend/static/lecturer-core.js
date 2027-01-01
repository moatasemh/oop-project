'use strict';
// תשתית משותפת לכל קובצי המרצה: בקשות מזוהות, הודעות וטפסים. נטען לפניהם.

// sessionStorage ולא localStorage: הטוקן נמחק כשהלשונית נסגרת, ולא נשאר במחשב הכיתה.
const TOKEN_KEY = 'classpulse:token';
const getToken = () => sessionStorage.getItem(TOKEN_KEY);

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
