const tools = document.querySelector('.tools');
const model = document.querySelector('#model');
const version = document.querySelector('#version');
const evidence = document.querySelector('#evidence');
const table = document.querySelector('table');
const matches = document.querySelector('#matches');
const none = document.querySelector('#none');

function normalise(text) {
  return text.toLowerCase().replace(/[\s._-]+/g, '').replace(/^(\d\d)\*$/, '$1xx');
}

const records = Array.from(table.tBodies[0].rows, row => ({
  row,
  models: row.dataset.models.split('|').filter(Boolean),
  numbers: row.dataset.numbers.split(' '),
  software: normalise(row.cells[1].textContent),
}));

const models = new Set(records.flatMap(record => record.models));
for (const name of [...models].sort((a, b) => a.localeCompare(b, 'en', { numeric: true }))) {
  model.add(new Option(name, name));
}

function showRecords() {
  let total = 0;
  const query = normalise(version.value);
  const exact = /^[0-9]{4}$/.test(version.value.trim());
  for (const record of records) {
    const { row } = record;
    row.hidden = (model.value && !record.models.includes(model.value)) ||
      (evidence.value && row.dataset.kind !== evidence.value) ||
      !(exact ? record.numbers : record.software).includes(query);
    if (!row.hidden) total++;
  }
  table.hidden = total === 0;
  none.hidden = total > 0;
  matches.textContent = total + ' of ' + records.length;
}

function change() {
  const number = version.value.trim();
  const hash = !model.value && !evidence.value && /^[0-9]{4}$/.test(number) ? '#compare-' + number : '';
  if (location.hash !== hash) history.replaceState(null, '', location.href.split('#')[0] + hash);
  showRecords();
}

function reset() {
  model.value = '';
  evidence.value = '';
  version.value = '';
}

function followLink() {
  const comparison = /^#compare-([0-9]{4})$/.exec(location.hash);
  if (comparison) {
    reset();
    version.value = comparison[1];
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
