'use strict';
// דף הבית: מדדים חיים, סטוריבורד/סרטון והעתקת פקודות. משתמש ב-el ו-$ מ-common.js.

const VIDEO_PATH = '/demo/walkthrough.mp4';
const STORY_STEP_MS = 3500;

// ---------- מדדים ----------
const STAT_FIELDS = {
  'stat-lecturers': 'active_lecturers',
  'stat-courses': 'total_courses',
  'stat-sessions': 'total_sessions',
  'stat-checkins': 'verified_checkins',
  'stat-speed': 'avg_checkin_seconds',
};

function countUp(node, target) {
  const format = value => (Number.isInteger(target) ? Math.round(value) : value.toFixed(1)).toLocaleString('he-IL');
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) { node.textContent = format(target); return; }
  const started = performance.now();
  const frame = now => {
    const progress = Math.min(1, (now - started) / 900);
    node.textContent = format(target * (1 - (1 - progress) ** 3));
    if (progress < 1) requestAnimationFrame(frame);
  };
  requestAnimationFrame(frame);
}

async function loadStats() {
  try {
    const stats = await (await request('/api/stats/public')).json();
    for (const [id, field] of Object.entries(STAT_FIELDS)) {
      if (typeof stats[field] === 'number') countUp($(id), stats[field]);
    }
  } catch {
    $('stats-note').textContent = 'הנתונים החיים אינם זמינים כרגע.';
  }
}

// ---------- סטוריבורד ----------
const frames = [...document.querySelectorAll('.frame')];
let current = 0;
let player = null;

function showFrame(index) {
  current = (index + frames.length) % frames.length;
  frames.forEach((frame, i) => frame.classList.toggle('active', i === current));
}

function setPlaying(playing) {
  clearInterval(player);
  player = playing ? setInterval(() => showFrame(current + 1), STORY_STEP_MS) : null;
  $('story-play').textContent = playing ? 'עצור' : 'נגן';
  $('story-play').setAttribute('aria-pressed', String(playing));
}

$('story-play').addEventListener('click', () => setPlaying(!player));
$('story-prev').addEventListener('click', () => { setPlaying(false); showFrame(current - 1); });
$('story-next').addEventListener('click', () => { setPlaying(false); showFrame(current + 1); });

// ---------- סרטון ----------
// קובץ מקומי (demo_assets/demo_walkthrough.mp4) גובר על הסטוריבורד. קישור חיצוני נקבע ב-data-video-url
async function loadVideo() {
  const link = $('demo-video').dataset.videoUrl;
  if (link.startsWith('https://')) {
    $('video-link').href = link;
    show('video-link');
  }
  const found = await fetch(VIDEO_PATH, { method: 'HEAD' }).then(res => res.ok, () => false);
  if (!found) return;
  $('video-slot').replaceChildren(el('video', { src: VIDEO_PATH, controls: true, preload: 'metadata', playsinline: true }));
  show('video-slot');
  setPlaying(false);
  show('storyboard', false);
}

// ---------- העתקת פקודות ----------
document.querySelectorAll('.copy').forEach(button => button.addEventListener('click', async () => {
  const code = button.parentElement.querySelector('code');
  try {
    await navigator.clipboard.writeText(code.textContent);
    button.textContent = 'הועתק ✓';
  } catch {  // אין גישה ללוח (למשל ב-http ברשת מקומית): מסמנים את הטקסט להעתקה ידנית
    getSelection().selectAllChildren(code);
    button.textContent = 'סומן, לחצו Ctrl+C';
  }
  setTimeout(() => { button.textContent = 'העתק'; }, 2500);
}));

loadStats();
loadVideo();
