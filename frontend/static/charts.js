'use strict';
// גרפים ב-SVG בלי ספרייה חיצונית. כל גרף מציג סדרה אחת, והכותרת שמעליו אומרת מהי.

const CHART = { width: 600, height: 150, left: 40, right: 16, top: 14, bottom: 24 };

// points: [{ label, value, detail }]. value=null הוא חור בקו, לא אפס.
// threshold: { value, label } קו ייחוס. dots: נקודה לכל ערך, לסדרות קצרות
// width: קרוב לרוחב התצוגה בפועל, כי הטקסט מוקטן ומוגדל יחד עם הגרף
function lineChart(points, { min = 0, max, unit = '', threshold, dots = false, name, width = CHART.width }) {
  const { height, left, right, top, bottom } = CHART;
  const x = i => left + (points.length > 1 ? i / (points.length - 1) : 0.5) * (width - left - right);
  const y = value => top + (1 - (value - min) / (max - min)) * (height - top - bottom);
  const svg = svgEl('svg', { viewBox: `0 0 ${width} ${height}`, class: 'chart', role: 'img', 'aria-label': describe(points, name, unit) });

  for (const tick of [min, (min + max) / 2, max]) {
    svg.append(
      svgEl('line', { class: 'grid', x1: left, x2: width - right, y1: y(tick), y2: y(tick) }),
      svgEl('text', { class: 'tick', x: left - 6, y: y(tick) + 4, 'text-anchor': 'end' }, `${tick}${unit}`),
    );
  }
  const shown = [...new Set([0, Math.floor((points.length - 1) / 2), points.length - 1])].filter(i => i >= 0);
  shown.forEach((i, n) => svg.append(svgEl('text', {
    class: 'tick', x: x(i), y: height - 6,
    'text-anchor': shown.length === 1 ? 'middle' : ['start', 'middle', 'end'][shown.length === 2 && n ? 2 : n],
  }, points[i].label)));
  if (threshold) {
    svg.append(
      svgEl('line', { class: 'threshold', x1: left, x2: width - right, y1: y(threshold.value), y2: y(threshold.value) }),
      svgEl('text', { class: 'tick', x: left + 4, y: y(threshold.value) - 4 }, threshold.label),
    );
  }

  for (const run of runs(points)) {
    const line = run.map(i => `${x(i)},${y(points[i].value)}`).join(' L');
    svg.append(svgEl('path', { class: 'area', d: `M${x(run[0])},${y(min)} L${line} L${x(run.at(-1))},${y(min)} Z` }));
    svg.append(svgEl('path', { class: 'line', d: `M${line}` }));
  }
  const known = points.map((p, i) => i).filter(i => points[i].value !== null);
  for (const i of dots ? known : known.slice(-1)) svg.append(svgEl('circle', { class: 'dot', cx: x(i), cy: y(points[i].value), r: 4.5 }));
  return el('div', { className: 'chart-box' }, svg, ...hover(svg, points, known, x, y, unit, width));
}

// רצפים של ערכים ידועים, כדי לא לחבר בקו שני שיעורים שביניהם אין נתונים
function runs(points) {
  const found = [];
  points.forEach((point, i) => {
    if (point.value === null) return;
    if (i && points[i - 1].value !== null) found.at(-1).push(i); else found.push([i]);
  });
  return found;
}

function describe(points, name, unit) {
  const known = points.filter(p => p.value !== null);
  if (!known.length) return `${name}: אין נתונים`;
  const peak = known.reduce((a, b) => (b.value > a.value ? b : a));
  return `${name}: הערך האחרון ${known.at(-1).value}${unit}, והגבוה ביותר ${peak.value}${unit} (${peak.label})`;
}

// קו אנכי והסבר לנקודה הקרובה לסמן, בכל מקום בגרף ולא רק מעל הקו עצמו
function hover(svg, points, known, x, y, unit, width) {
  const cross = svgEl('line', { class: 'cross', y1: CHART.top, y2: CHART.height - CHART.bottom, visibility: 'hidden' });
  const tip = el('div', { className: 'chart-tip', hidden: true });
  svg.append(cross);
  svg.addEventListener('pointermove', e => {
    if (!known.length) return;
    const box = svg.getBoundingClientRect();
    const at = ((e.clientX - box.left) / box.width) * width;
    const i = known.reduce((a, b) => (Math.abs(x(b) - at) < Math.abs(x(a) - at) ? b : a));
    cross.setAttribute('x1', x(i));
    cross.setAttribute('x2', x(i));
    cross.setAttribute('visibility', 'visible');
    tip.textContent = points[i].detail || `${points[i].label}: ${points[i].value}${unit}`;
    tip.hidden = false;
    const half = tip.offsetWidth / 2;
    tip.style.left = `${Math.min(box.width - half, Math.max(half, (x(i) / width) * box.width))}px`;
    tip.style.top = `${(y(points[i].value) / CHART.height) * box.height}px`;
  });
  svg.addEventListener('pointerleave', () => { cross.setAttribute('visibility', 'hidden'); tip.hidden = true; });
  return [tip];
}

// ---------- פסים אופקיים ----------
// מחזיר { node, update }. העדכון משנה את אותו אלמנט, ולכן הפס זז באנימציה ולא קופץ
function barRow(label, ...extra) {
  const name = el('span', { className: 'bar-label' }, label);
  const fill = el('div');
  const value = el('span', { className: 'bar-value' });
  return {
    node: el('div', { className: 'bar-row' }, name, el('div', { className: 'track' }, fill), value, ...extra),
    update(count, percent, { correct = false } = {}) {
      fill.style.width = `${percent}%`;
      fill.className = correct ? 'correct' : '';
      name.textContent = correct ? `✓ ${label}` : label;
      value.textContent = `${count} (${percent}%)`;
    },
  };
}

function staticBars(rows) {
  const total = rows.reduce((sum, r) => sum + r.count, 0);
  return rows.map(({ label, count, of = total }) => {
    const row = barRow(label);
    row.update(count, of ? Math.round((100 * count) / of) : 0);
    return row.node;
  });
}
