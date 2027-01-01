'use strict';
// טלפון של סטודנט מדומה בתוך דף ההדגמה. אחרי הרישום הוא משתמש באותם נתיבים כמו טלפון אמיתי.
// כל הטלפון נבנה מאלמנטים שמוחזקים באובייקט, כי יש שניים כאלה באותו דף.

const PERSONA_STORIES = {
  dana: {
    story: 'יושבת בכיתה, וסורקת את הקוד ישר מהמקרן.',
    hint: 'את רואה את המקרן, ולכן אתגר הוא עניין של שנייה.',
  },
  yoav: {
    story: 'בבית, עם צילום מסך של הקוד שחבר שלח בוואטסאפ.',
    hint: 'במציאות יואב לא רואה את המקרן, ויכול רק לנחש: סיכוי של 1 ל-6.',
  },
};

const CHALLENGE_OUTCOMES = {
  passed: ['✓ אומת בהצלחה', 'good'],
  failed: ['הסמל שגוי. הציון ירד.', 'bad'],
  missed: ['הזמן נגמר. הציון ירד.', 'warn'],
};

class SandboxPhone {
  // demo: { sessionId, checkIn(persona) }
  constructor(student, demo) {
    this.student = student;
    this.demo = demo;
    this.token = '';
    this.socket = null;
    this.poll = null;
    this.pending = null;
    this.stopClocks = [];
    this.view = {};
    this.node = this.build();
  }

  build() {
    const { persona, name, title } = this.student;
    const story = PERSONA_STORIES[persona];
    const view = this.view;
    view.status = el('p', { className: 'notice', role: 'status', hidden: true });
    view.checkin = el('button', { type: 'button', onclick: () => this.checkIn() }, 'אשר נוכחות');
    view.entry = el('div', {}, el('p', {}, story.story), view.checkin);
    view.pollQuestion = el('strong');
    view.pollBody = el('div', { className: 'phone-poll-options' });
    view.poll = el('div', { className: 'phone-block', hidden: true }, view.pollQuestion, view.pollBody);
    view.pulse = el('button', { type: 'button', className: 'secondary', onclick: () => this.press() }, 'איבדתי אותך ✋');
    view.pulseNote = el('small', { className: 'muted' }, 'אנונימי: המרצה רואה רק כמה לחצו.');
    view.live = el('div', { className: 'phone-block' }, view.pulse, view.pulseNote);
    view.exit = this.buildExitTicket(persona);
    view.inside = el('div', { hidden: true }, el('span', { className: 'chip good' }, 'נוכחות אושרה'), view.poll, view.live, view.exit);

    view.challengeTitle = el('strong', {}, 'איזה סמל מופיע על המקרן?');
    view.challengeSeconds = el('p', { role: 'timer' });
    view.challengeOptions = el('div', { className: 'phone-symbols' });
    view.challengeHint = el('small', {}, story.hint);
    view.challenge = el('div', { className: 'phone-challenge', hidden: true },
      view.challengeTitle, view.challengeSeconds, view.challengeOptions, view.challengeHint);

    return el('article', { className: `phone phone-${persona}`, 'aria-label': `הטלפון של ${name}` },
      el('header', {}, el('strong', {}, name), el('small', {}, title)),
      el('div', { className: 'phone-screen' }, view.status, view.entry, view.inside),
      view.challenge,
    );
  }

  say(text, kind = '') {
    this.view.status.textContent = text;
    this.view.status.className = `notice ${kind}`;
    this.view.status.hidden = !text;
  }

  // ---------- רישום וחיבור ----------
  async checkIn() {
    if (this.token) return;
    this.view.checkin.disabled = true;
    try {
      const { student_token: token } = await this.demo.checkIn(this.student.persona);
      if (this.token) return;  // לחיצה נוספת שהסתיימה קודם
      this.token = token;
      this.view.entry.hidden = true;
      this.view.inside.hidden = false;
      this.say('');
      this.connect();
    } catch (err) {
      this.say(err.message, 'bad');
      this.view.checkin.disabled = false;
    }
  }

  connect() {
    this.socket = liveSocket(`/ws/student/${encodeURIComponent(this.demo.sessionId)}`, {
      hello: () => ({ type: 'hello', student_token: this.token, state: document.visibilityState }),
      onEvent: event => this.handle(event),
    });
  }

  reportVisibility() {
    this.socket?.send({ type: 'visibility', state: document.visibilityState });
  }

  destroy() {
    this.socket?.close();
    this.stopClocks.forEach(stop => stop());
    this.node.remove();
  }

  handle(event) {
    switch (event.type) {
      case 'poll': if (event.poll?.id !== this.poll?.id) this.showPoll(event.poll); break;
      case 'poll_opened': this.showPoll(event.poll); break;
      case 'poll_closed': if (event.poll_id === this.poll?.id) this.endPoll(); break;
      case 'challenge_prompt': this.showChallenge(event); break;
      case 'challenge_result': this.showResult(event.challenge_id, event.result); break;
      case 'session_closed': this.endSession(); break;
      case 'session_closed_feedback': this.endSession(); this.view.exit.hidden = this.sentFeedback === true; break;
    }
  }

  async send(url, fields) {
    return (await request(url, { method: 'POST', body: toForm({ student_token: this.token, ...fields }) })).json();
  }

  // ---------- סקר ----------
  showPoll(poll) {
    this.poll = poll;
    this.view.poll.hidden = !poll;
    if (!poll) return;
    this.view.pollQuestion.textContent = poll.question;
    const buttons = poll.options.map(option => el('button', {
      type: 'button', className: 'outline', onclick: () => this.vote(poll, option, buttons),
    }, option));
    this.view.pollBody.replaceChildren(...buttons);
  }

  async vote(poll, answer, buttons) {
    buttons.forEach(b => { b.disabled = true; });
    try {
      await this.send('/api/polls/vote', { session_id: this.demo.sessionId, poll_id: poll.id, answer });
      if (this.poll?.id === poll.id) this.view.pollBody.replaceChildren(el('p', { className: 'notice good' }, `נבחר: ${answer}`));
    } catch (err) {
      this.say(err.message, 'bad');
      buttons.forEach(b => { b.disabled = false; });
    }
  }

  endPoll() {
    this.poll = null;
    this.view.poll.hidden = true;
  }

  // ---------- איבדתי אותך ----------
  async press() {
    this.view.pulse.disabled = true;
    let wait = 0;
    try {
      ({ cooldown_seconds: wait } = await this.send(`/api/sessions/${encodeURIComponent(this.demo.sessionId)}/pulse`, {}));
    } catch (err) {
      wait = err.retryAfter;
      if (!wait) { this.say(err.message, 'bad'); this.view.pulse.disabled = false; return; }
    }
    this.stopClocks.push(runClock(wait * 1000, left => {
      if (this.closed) return;
      this.view.pulseNote.textContent = left ? `נשלח. אפשר ללחוץ שוב בעוד ${left} שניות` : 'אפשר ללחוץ שוב.';
      this.view.pulse.disabled = left > 0;
    }));
  }

  endSession() {
    this.closed = true;
    this.view.live.hidden = true;
    this.endPoll();
    this.say('השיעור הסתיים.');
  }

  // הדף נטען מחדש אחרי שהשיעור כבר נסגר
  lessonOver() {
    this.view.entry.hidden = true;
    this.say('השיעור הסתיים. לחצו "איפוס ההדגמה" כדי להתחיל שיעור חדש.');
  }

  // ---------- אתגר ----------
  showChallenge(prompt) {
    if (this.pending === prompt.challenge_id) return;
    this.pending = prompt.challenge_id;
    const view = this.view;
    const buttons = prompt.options.map(symbol => el('button', {
      type: 'button', className: 'symbol-button', 'aria-label': symbol.label_he,
      onclick: async () => {
        buttons.forEach(b => { b.disabled = true; });
        try {
          const url = `/api/sessions/${encodeURIComponent(this.demo.sessionId)}/challenge/${encodeURIComponent(prompt.challenge_id)}/respond`;
          this.showResult(prompt.challenge_id, (await this.send(url, { answer: symbol.id })).result);
        } catch (err) { this.closeChallenge(); this.say(err.message, 'bad'); }
      },
    }, symbolSvg(symbol)));
    view.challengeOptions.replaceChildren(...buttons);
    view.challenge.hidden = false;
    this.say('');
    this.stopClocks.push(runClock(prompt.expires_in_ms, seconds => { view.challengeSeconds.textContent = seconds; }));
  }

  closeChallenge() {
    this.pending = null;
    this.view.challenge.hidden = true;
  }

  showResult(challengeId, result) {
    if (challengeId !== this.pending || !CHALLENGE_OUTCOMES[result]) return;
    this.closeChallenge();
    this.say(...CHALLENGE_OUTCOMES[result]);
  }

  // ---------- משוב ----------
  buildExitTicket(persona) {
    const choice = (group, value, label) => el('label', {},
      el('input', { type: 'radio', name: `${group}-${persona}`, value, required: true }), label);
    const clarity = el('div', { className: 'pills' }, [1, 2, 3, 4, 5].map(n => choice('clarity', n, `${n}★`)));
    const pace = el('div', { className: 'pills' },
      choice('pace', 'too_slow', 'איטי'), choice('pace', 'just_right', 'בדיוק'), choice('pace', 'too_fast', 'מהיר'));
    const comment = el('input', { type: 'text', maxlength: 400, placeholder: 'הערה אנונימית (לא חובה)', 'aria-label': 'הערה אנונימית' });
    const form = el('form', { className: 'phone-block', hidden: true },
      el('strong', {}, 'איך היה השיעור?'), el('small', {}, 'בהירות'), clarity, el('small', {}, 'קצב'), pace, comment,
      el('button', { type: 'submit' }, 'שלח משוב אנונימי'));

    form.addEventListener('submit', async e => {
      e.preventDefault();
      const chosen = group => form.querySelector(`input[name=${group}-${persona}]:checked`).value;
      try {
        const res = await request(`/api/sessions/${encodeURIComponent(this.demo.sessionId)}/feedback`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            student_token: this.token, clarity_rating: Number(chosen('clarity')), pace_rating: chosen('pace'),
            comment: comment.value,
          }),
        });
        this.sentFeedback = true;
        form.hidden = true;
        this.say((await res.json()).message, 'good');
      } catch (err) { this.say(err.message, 'bad'); }
    });
    return form;
  }
}
