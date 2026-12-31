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
const sources = new Set(Array.from(evidence.options, option => option.value));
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

function selectionHash() {
  const number = version.value.trim().replace(/^tsb\s*(?=[0-9]{7})/i, '').replace(/\s*\/\s*/, '/');
  const target = '#compare-' + number.toUpperCase();
  // Keep free text out of shared addresses. Preserve existing comparison links.
  if (number && !comparison.test(target)) return '';
  if (!model.value && !evidence.value) return number ? target : '';
  const params = new URLSearchParams();
  if (model.value) params.set('model', model.value);
  if (evidence.value) params.set('evidence', evidence.value);
  if (number) params.set('version', number.toUpperCase());
  return '#' + params.toString();
}

function change() {
  const hash = selectionHash();
  if (location.hash !== hash) history.replaceState(null, '', location.href.split('#')[0] + hash);
  showRecords();
}

function reset() {
  model.value = '';
  evidence.value = '';
  version.value = '';
}

function readSelection() {
  const match = comparison.exec(location.hash);
  if (match) return ['', '', match[1]];
  const params = new URLSearchParams(location.hash.slice(1));
  const car = params.get('model') || '';
  const source = params.get('evidence') || '';
  const value = params.get('version') || '';
  if (!car && !source) return;
  if ((car && !models.has(car)) || !sources.has(source) || (value && !comparison.test('#compare-' + value))) return;
  if (params.size !== [car, source, value].filter(Boolean).length) return;
  return [car, source, value];
}

function followLink() {
  const selection = readSelection();
  if (selection) {
    [model.value, evidence.value, version.value] = selection;
    showRecords();
    tools.scrollIntoView();
    const control = version.value ? version : model.value ? model : evidence;
    control.focus({ preventScroll: true });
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
