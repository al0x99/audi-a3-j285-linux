const filters = document.querySelector('#filters');
const input = filters.querySelector('input');
const cluster = document.querySelector('#cluster');
const hud = document.querySelector('#hud');
const table = document.querySelector('table');
const count = document.querySelector('#count');
const empty = document.querySelector('#empty');
const displayHint = empty.querySelector('span');

function normalise(text) {
  return text.toLowerCase().replace(/[\s_-]+/g, '');
}

const reports = Array.from(table.tBodies[0].rows, row => ({
  row,
  badges: row.dataset.models.split('|').map(name => name.split(' ')[0].toLowerCase()),
  numbers: row.dataset.numbers.split(' '),
  model: normalise('Audi ' + row.cells[0].textContent),
  version: normalise(row.cells[1].textContent),
  setups: Array.from(row.querySelectorAll('.phone-setup'), line => ({
    line,
    text: normalise(line.textContent),
    cluster: line.dataset.cluster,
    hud: line.dataset.hud,
  })),
}));

const notes = Array.from(document.querySelectorAll('[data-reports]'), note => ({
  note,
  rows: note.dataset.reports.split(' ').map(id => document.getElementById(id)),
}));

function search() {
  const tokens = input.value.trim().split(/\s+/).map(normalise);
  const numbers = tokens.filter(term => /^[0-9]{4}$/.test(term));
  const terms = tokens.filter(term => !numbers.includes(term));
  // Match model codes separately so S5 cannot match RS5 or a phone app.
  const codes = terms.filter(term => /^(?:a|q|s|sq|rs|rsq)\d{1,2}$/.test(term));
  let matches = 0;
  for (const { row, badges, numbers: known, model, version, setups } of reports) {
    const remaining = terms.filter(term => !model.includes(term) && !version.includes(term));
    // Both displays must refer to the same app and version.
    const needsSetup = remaining.length > 0 || cluster.value !== '' || hud.value !== '';
    const matching = needsSetup ? setups.filter(setup =>
      (!cluster.value || setup.cluster === cluster.value) &&
      (!hud.value || setup.hud === hud.value) &&
      remaining.every(term => setup.text.includes(term))) : setups;
    row.hidden = !numbers.every(number => known.includes(number)) ||
      !codes.every(code => badges.includes(code)) ||
      (needsSetup && matching.length === 0);
    if (row.hidden) continue;
    matches++;
    if (setups.length > 1) {
      for (const setup of setups) {
        setup.line.classList.toggle('match', matching.length < setups.length && matching.includes(setup));
      }
    }
  }
  for (const { note, rows } of notes) {
    note.hidden = !rows.some(row => !row.hidden);
  }
  table.hidden = matches === 0;
  displayHint.hidden = !cluster.value && !hud.value;
  empty.hidden = matches > 0;
  count.textContent = matches === 1 ? '1 match' : `${matches} matches`;
}

// Share only published model codes, versions and phone terms. Leave free text local.
const publicTerms = new Set(reports.flatMap(({ numbers }) => numbers));
for (const node of table.querySelectorAll('tbody th, tbody td:nth-child(2), .phone-setup')) {
  const label = Array.from(node.childNodes, part => part.textContent).join(' ');
  for (const word of label.toLowerCase().split(/[\s·,]+/)) {
    publicTerms.add(word);
    // Let a driver share the short app version, e.g. 26.02 from 26.02.16.851972749.
    const short = /^\d+\.\d+(?=\.)/.exec(word);
    if (short) publicTerms.add(short[0]);
  }
}

function shareable(query) {
  return query.length <= input.maxLength && query.split(' ').every(term => term && publicTerms.has(term.toLowerCase()));
}

function change() {
  search();
  const q = input.value.trim().replace(/\s+/g, ' ');
  const params = new URLSearchParams();
  if (!q || shareable(q)) {
    if (q) params.set('q', q);
    if (cluster.value) params.set('cluster', cluster.value);
    if (hud.value) params.set('hud', hud.value);
  }
  const hash = params.size ? '#' + params.toString() : '#reports';
  if (location.hash !== hash) history.replaceState(null, '', hash);
}

function reset() {
  input.value = '';
  cluster.value = '';
  hud.value = '';
}

function followLink() {
  reset();
  const params = new URLSearchParams(location.hash.slice(1));
  const q = params.get('q') || '';
  const instrument = params.get('cluster') || '';
  const headUp = params.get('hud') || '';
  const valid = params.size && params.size === [q, instrument, headUp].filter(Boolean).length &&
    (!q || shareable(q)) && Array.from(cluster.options).some(option => option.value === instrument) &&
    Array.from(hud.options).some(option => option.value === headUp);
  if (valid) {
    input.value = q;
    cluster.value = instrument;
    hud.value = headUp;
  }
  search();
  if (valid) document.querySelector('#reports').scrollIntoView();
}

filters.hidden = false;
input.addEventListener('input', change);
cluster.addEventListener('change', change);
hud.addEventListener('change', change);
empty.querySelector('button').addEventListener('click', () => {
  reset();
  change();
  input.focus();
});
window.addEventListener('hashchange', followLink);
followLink();
