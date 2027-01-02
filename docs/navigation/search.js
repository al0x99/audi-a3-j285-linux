const filters = document.querySelector('#filters');
const input = filters.querySelector('input');
const displays = Array.from(filters.querySelectorAll('select'));
const table = document.querySelector('table');
const count = document.querySelector('#count');
const empty = document.querySelector('#empty');
const displayHint = empty.querySelector('span');
const mapHint = document.querySelector('#map-hint');
const reading = document.querySelector('#reading');
const readingLink = reading?.querySelector('a');
const readings = new Map(Object.entries(JSON.parse(document.querySelector('#readings')?.textContent || '{}')));
const clearToolbar = document.querySelector('#clear-filters');
const quickChips = document.querySelector('#quick-chips');
const chipButtons = Array.from(quickChips?.querySelectorAll('button') || []);
const mapSelect = document.querySelector('#map');

function softwareReading(query) {
  const words = query.trim().toUpperCase().replace(/\s+/g, ' ')
    .replace(/\bMU(?: SOFTWARE)?[ :]+(?=\d{4}$)/, 'MU').split(' ');
  const version = words.pop();
  const models = readings.get(version);
  if (!models) return;
  const prefix = words.join(' ').replace(/^AUDI /, '');
  const model = models.find(name => name.toUpperCase() === prefix);
  if (!prefix || model) return { model, version };
}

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
  })),
}));

const notes = Array.from(document.querySelectorAll('[data-reports]'), note => ({
  note,
  rows: note.dataset.reports.split(' ').map(id => document.getElementById(id)),
}));

function matchesDisplay(line, select) {
  if (select.id === 'map' && select.value === 'no-phone') {
    return ['audi', 'none', 'no-phone'].includes(line.dataset.map);
  }
  if (select.id === 'hud' && select.value === 'symbol') return line.hasAttribute('data-hud-symbol');
  return line.dataset[select.id] === select.value;
}

function search() {
  const tokens = input.value.trim().split(/\s+/).map(normalise);
  const numbers = tokens.filter(term => /^[0-9]{4}$/.test(term));
  const terms = tokens.filter(term => !numbers.includes(term));
  // Match model codes separately so S5 cannot match RS5 or a phone app.
  const codes = terms.filter(term => /^(?:a|q|s|sq|rs|rsq)\d{1,2}$/.test(term));
  const selected = displays.filter(select => select.value);
  let matches = 0;
  for (const { row, badges, numbers: known, model, version, setups } of reports) {
    const remaining = terms.filter(term => !model.includes(term) && !version.includes(term));
    // The map, turns and HUD must refer to the same app and version.
    const needsSetup = remaining.length > 0 || selected.length > 0;
    const matching = needsSetup ? setups.filter(setup =>
      selected.every(select => matchesDisplay(setup.line, select)) &&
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
  displayHint.hidden = selected.length === 0;
  mapHint.hidden = !selected.some(select => select.id === 'map' && select.value === 'no-phone');
  empty.hidden = matches > 0;
  const result = matches ? null : softwareReading(input.value);
  if (reading) reading.hidden = !result;
  if (result && readingLink) {
    const { model, version } = result;
    const params = new URLSearchParams();
    if (model) params.set('model', model);
    params.set('evidence', 'version');
    params.set('version', version);
    readingLink.href = '../models/#' + params;
    readingLink.textContent = 'View software records for ' + (model ? model + ' ' : '') + version;
  }
  count.textContent = matches === 1 ? '1 match' : `${matches} matches`;
  if (clearToolbar) clearToolbar.hidden = !(input.value.trim() || selected.length > 0);
  const currentQuery = input.value.trim().replace(/\s+/g, ' ').toLowerCase();
  for (const button of chipButtons) {
    const pressed = button.dataset.map
      ? mapSelect?.value === button.dataset.map
      : currentQuery === (button.dataset.q || '').toLowerCase();
    button.setAttribute('aria-pressed', String(pressed));
  }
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
  return query.length <= input.maxLength && (Boolean(softwareReading(query)) ||
    query.split(' ').every(term => term && publicTerms.has(term.toLowerCase())));
}

function change() {
  search();
  const q = input.value.trim().replace(/\s+/g, ' ');
  const params = new URLSearchParams();
  if (!q || shareable(q)) {
    if (q) params.set('q', q);
    for (const select of displays) {
      if (select.value) params.set(select.id, select.value);
    }
  }
  const hash = params.size ? '#' + params.toString() : '#reports';
  if (location.hash !== hash) history.replaceState(null, '', hash);
}

function reset() {
  input.value = '';
  for (const select of displays) select.value = '';
}

function followLink() {
  reset();
  const params = new URLSearchParams(location.hash.slice(1));
  const q = params.get('q') || '';
  const values = displays.map(select => params.get(select.id) || '');
  const valid = params.size && params.size === [q, ...values].filter(Boolean).length &&
    (!q || shareable(q)) && displays.every((select, i) =>
      Array.from(select.options).some(option => option.value === values[i]));
  if (valid) {
    input.value = q;
    displays.forEach((select, i) => { select.value = values[i]; });
  }
  search();
  if (valid) document.querySelector('#reports').scrollIntoView();
}

function clearAll() {
  reset();
  change();
  input.focus();
}

filters.hidden = false;
if (quickChips) quickChips.hidden = false;
input.addEventListener('input', change);
for (const select of displays) select.addEventListener('change', change);
empty.querySelector('button').addEventListener('click', clearAll);
clearToolbar?.addEventListener('click', clearAll);
for (const button of chipButtons) {
  button.addEventListener('click', () => {
    if (button.dataset.map && mapSelect) {
      mapSelect.value = mapSelect.value === button.dataset.map ? '' : button.dataset.map;
    } else if (button.dataset.q) {
      input.value = input.value.trim().replace(/\s+/g, ' ').toLowerCase() === button.dataset.q.toLowerCase() ? '' : button.dataset.q;
    }
    change();
  });
}
window.addEventListener('hashchange', followLink);
followLink();
