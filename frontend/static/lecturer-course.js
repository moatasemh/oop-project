'use strict';
// הגדרות הקורס: עריכה ומחיקה.

// הקורס המעודכן מחליף את הישן בכל המקומות שמציגים אותו
function replaceCourse(updated) {
  courses = courses.map(c => (c.id === updated.id ? updated : c));
  if (course?.id !== updated.id) return;
  course = updated;
  $('course-select').selectedOptions[0].textContent = courseLabel(updated);
  if (session) { $('session-mode').value = course.anti_cheat_mode; drawQr(); }
}

$('settings-btn').addEventListener('click', () => {
  $('settings-name').value = course.name;
  $('settings-code').value = course.code;
  $('settings-mode').value = course.anti_cheat_mode;
  $('settings-privacy').checked = course.privacy_hash_devices;
  $('settings-open').checked = course.open_enrollment;
  show('settings-error', false);
  show('delete-confirm', false);
  $('settings-dialog').showModal();
});
$('settings-cancel').addEventListener('click', () => $('settings-dialog').close());

async function settingsAction(button, action) {
  button.disabled = true;
  show('settings-error', false);
  try { await action(); $('settings-dialog').close(); }
  catch (err) { $('settings-error').textContent = err.message; show('settings-error'); }
  finally { button.disabled = false; }
}

$('settings-form').addEventListener('submit', e => {
  e.preventDefault();
  settingsAction(e.submitter, async () => {
    replaceCourse(await apiJson(`/api/courses/${course.id}`, {
      method: 'PATCH',
      json: {
        name: $('settings-name').value,
        code: $('settings-code').value,
        anti_cheat_mode: $('settings-mode').value,
        privacy_hash_devices: $('settings-privacy').checked,
        open_enrollment: $('settings-open').checked,
      },
    }));
    notify('הגדרות הקורס נשמרו.', 'good');
  });
});

// המחיקה סופית, ולכן דורשת לחיצה שנייה על כפתור אחר
$('delete-btn').addEventListener('click', () => {
  $('delete-text').textContent = `"${course.name}" יימחק לצמיתות, יחד עם רשימת הסטודנטים, כל השיעורים, הנוכחות, הסקרים והמשובים. אי אפשר לשחזר.`;
  show('delete-confirm');
});
$('delete-final').addEventListener('click', e => settingsAction(e.target, async () => {
  const { id, name } = course;
  await api(`/api/courses/${id}`, { method: 'DELETE' });
  await loadCourses();
  notify(`הקורס "${name}" נמחק.`, 'good');
}));
