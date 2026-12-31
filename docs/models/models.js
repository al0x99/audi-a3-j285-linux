const tools = document.querySelector('.tools');
const model = document.querySelector('#model');
const version = document.querySelector('#version');
const evidence = document.querySelector('#evidence');
const table = document.querySelector('table');
const matches = document.querySelector('#matches');
const none = document.querySelector('#none');
const comparison = /^#compare-([0-9]{4}|[0-9]{7}(?:\/[1-9][0-9]*)?|[0-9]{2}\.[0-9]{2}\.[0-9]{2}(?:\/[A-Z])?)$/i;

function normalise(text) {
  return text.toLowerCase().replace(/[\s._-]+/g, '').replace(/^(\d\d)\*$/, '$1xx');
}

const records = Array.from(table.tBodies[0].rows, row => ({
  row,
  models: row.dataset.models.split('|').filter(Boolean),
  numbers: row.dataset.numbers.split(' '),
  software: normalise(row.cells[1].textContent),
  bulletins: row.dataset.bulletin ? [row.dataset.bulletin, row.dataset.bulletin.split('/')[0]] : [],
}));

const models = new Set(records.flatMap(record => record.models));
for (const name of [...models].sort((a, b) => a.localeCompare(b, 'en', { numeric: true }))) {
  model.add(new Option(name, name));
}

function showRecords() {
  let total = 0;
  const query = normalise(version.value);
  const bulletin = query.replace(/^tsb/, '');
  const exact = /^[0-9]{4}$/.test(version.value.trim());
  for (const record of records) {
    const { row } = record;
    const found = exact ? record.numbers.includes(query) :
      record.software.includes(query) || record.bulletins.includes(bulletin);
    row.hidden = (model.value && !record.models.includes(model.value)) ||
      (evidence.value && row.dataset.kind !== evidence.value) ||
      !found;
    if (!row.hidden) total++;
  }
  table.hidden = total === 0;
  none.hidden = total > 0;
  matches.textContent = total + ' of ' + records.length;
}

function change() {
  const number = version.value.trim().replace(/^tsb\s*(?=[0-9]{7})/i, '').replace(/\s*\/\s*/, '/');
  const target = '#compare-' + number.toUpperCase();
  const hash = !model.value && !evidence.value && comparison.test(target) ? target : '';
  if (location.hash !== hash) history.replaceState(null, '', location.href.split('#')[0] + hash);
  showRecords();
}

function reset() {
  model.value = '';
  evidence.value = '';
  version.value = '';
}

function followLink() {
  const match = comparison.exec(location.hash);
  if (match) {
    reset();
    version.value = match[1];
    showRecords();
    tools.scrollIntoView();
    version.focus({ preventScroll: true });
    return;
  }
  const target = records.find(record => '#' + record.row.id === location.hash);
  if (target?.row.hidden || !location.hash) {
    reset();
    showRecords();
    target?.row.scrollIntoView();
  }
}

tools.addEventListener('input', change);
document.querySelector('#clear').addEventListener('click', () => {
  reset();
  change();
  model.focus();
});
window.addEventListener('hashchange', followLink);
tools.hidden = false;
document.querySelector('#example').hidden = false;
showRecords();
followLink();
