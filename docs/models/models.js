const tools = document.querySelector('.tools');
const model = document.querySelector('#model');
const year = document.querySelector('#year');
const version = document.querySelector('#version');
const evidence = document.querySelector('#evidence');
const table = document.querySelector('table');
const matches = document.querySelector('#matches');
const none = document.querySelector('#none');
const quickChips = document.querySelector('#quick-chips');
const chipButtons = Array.from(quickChips?.querySelectorAll('button[data-chip]') || []);
const bulletinNumber = /^[0-9]{7}(?:\/[1-9][0-9]*)?$/;
const mediaNumber = /^[A-Z0-9]{3}[0-9]{6}[A-Z]{1,2}$/i;
const trainEnd = /_([PKS][0-9]{4}(?:_[0-9])?)$/i;
const softwareNumber = /^(?:[0-9]{4}|[0-9]{2}\.[0-9]{2}\.[0-9]{2}(?:\/[A-Z])?)$/i;

function normalise(text) {
  return text.toLowerCase().replace(/[\s._-]+/g, '').replace(/^(\d\d)\*$/, '$1xx');
}

// Keep the train letter. A bare four-digit search can also mean an MU number.
function trainPairs({ train, mu }) {
  if (!train || !mu) return [];
  return [train, train.match(trainEnd)[1]].map(name => name.toUpperCase() + '/MU' + mu);
}

function trainGroups(train) {
  if (!train) return [];
  const prefix = train.replace(trainEnd, '').toUpperCase();
  // AU37x spans multiple markets. A bare AU would group unrelated trains.
  const code = prefix.match(/_(AU[A-Z0-9]+)$/)?.[1];
  return code ? [prefix, code] : [prefix];
}

const records = Array.from(table.tBodies[0].rows, row => ({
  row,
  models: row.dataset.models.split('|').filter(Boolean),
  years: row.dataset.years?.split(' ') || [],
  numbers: row.dataset.numbers.split(' '),
  train: row.dataset.train,
  build: row.dataset.build?.toUpperCase(),
  groups: trainGroups(row.dataset.train),
  codes: [row.dataset.train?.match(trainEnd)?.[1], ...(row.dataset.codes?.split(' ') ?? [])].filter(Boolean),
  mu: row.dataset.mu,
  cluster: row.dataset.j285,
  pairs: trainPairs(row.dataset),
  part: row.dataset.part,
  packageVersion: row.dataset.package,
  software: normalise(row.cells[1].textContent),
  bulletins: row.dataset.bulletin ? [row.dataset.bulletin, row.dataset.bulletin.split('/')[0]] : [],
}));

const models = new Set(records.flatMap(record => record.models));
const years = new Set(records.flatMap(record => record.years));
const groups = new Set(records.flatMap(record => record.groups));
const builds = new Set(records.map(record => record.build).filter(Boolean));
const shortCodes = new Set(records.flatMap(record => record.codes));
const identifiers = new Set(records.flatMap(record => [
  record.part, record.packageVersion, ...record.groups, record.train?.toUpperCase(), record.build,
  record.mu && 'MU' + record.mu, ...record.codes, ...record.pairs,
  record.cluster && 'J285', record.cluster && 'J285-' + record.cluster,
]).filter(Boolean));
const sources = new Set(Array.from(evidence.options, option => option.value));
const families = new Set(['MHI3', 'MPR3', 'MH2P', 'MHI2', 'MHI2Q', 'MHS2']);
for (const name of [...models].sort((a, b) => a.localeCompare(b, 'en', { numeric: true }))) {
  model.add(new Option(name, name));
}
for (const value of [...years].sort().reverse()) {
  year.add(new Option(value, value));
}

function shareable(value) {
  const upper = value.toUpperCase();
  return softwareNumber.test(value) || bulletinNumber.test(value) || identifiers.has(upper) || families.has(upper);
}

function comparisonNumber() {
  const raw = version.value.trim();
  const part = normalise(raw).toUpperCase();
  if (/^J285(?:SW)?[0-9]{4}$/.test(part)) return 'J285-' + part.slice(-4);
  if (part === 'J285') return part;
  if (mediaNumber.test(part)) return part;
  const pair = raw.replace(/\s*\((mu[^()]*)\)$/i, '/$1')
    .match(/^((?:[a-z0-9]+_)*[pks][0-9]{4}(?:_[0-9])?)(?:\s*[/,_]\s*|\s+)mu(?:\s+software)?\s*:?\s*([0-9]{4})$/i);
  if (pair) return pair[1].toUpperCase() + '/MU' + pair[2];
  return raw
    .replace(/^tsb\s*(?=[0-9]{7})/i, '')
    .replace(/^mu(?:\s+software)?\s*:?\s*([0-9]{4})$/i, 'MU$1')
    .replace(/\s*\/\s*/, '/');
}

function showRecords() {
  let total = 0;
  const number = comparisonNumber();
  const query = normalise(number);
  const isBulletin = bulletinNumber.test(number);
  const isMedia = mediaNumber.test(number);
  const exact = /^[0-9]{4}$/.test(number);
  const code = shortCodes.has(number.toUpperCase()) || /^[PKS][0-9]{4}(?:_[0-9])?$/i.test(number);
  const train = trainEnd.test(number);
  const group = groups.has(number.toUpperCase());
  const build = builds.has(number.toUpperCase());
  const mu = /^MU([0-9]{4})$/.exec(number);
  const cluster = /^J285(?:-([0-9]{4}))?$/.exec(number);
  const pair = number.includes('/MU');
  const dotted = /^[0-9]+\.[0-9]+\.[0-9]+$/.test(number);
  for (const record of records) {
    const { row } = record;
    let found;
    if (cluster) found = record.cluster && (!cluster[1] || record.cluster === cluster[1]);
    else if (exact) found = record.numbers.includes(query);
    else if (isMedia) found = record.part === number;
    else if (code) found = record.codes.includes(number.toUpperCase());
    else if (group) found = record.groups.includes(number.toUpperCase());
    else if (build) found = record.build === number.toUpperCase();
    else if (train) found = record.train?.toUpperCase() === number.toUpperCase();
    else if (mu) found = record.mu === mu[1];
    else if (pair) found = record.pairs.includes(number);
    else if (isBulletin) found = record.bulletins.includes(number);
    else if (dotted && record.packageVersion) found = record.packageVersion === number;
    else found = record.software.includes(query);
    row.hidden = (model.value && !record.models.includes(model.value)) ||
      (year.value && !record.years.includes(year.value)) ||
      (evidence.value && row.dataset.kind !== evidence.value) ||
      !found;
    if (!row.hidden) total++;
  }
  table.hidden = total === 0;
  none.hidden = total > 0;
  matches.textContent = total + ' of ' + records.length;
  const active = number.toUpperCase();
  for (const button of chipButtons) {
    button.setAttribute('aria-pressed', String(active === button.dataset.chip.toUpperCase()));
  }
}

function selectionHash() {
  const number = comparisonNumber();
  const target = '#compare-' + number.toUpperCase();
  // Keep free text out of shared addresses. Preserve existing comparison links.
  if (number && !shareable(number)) return '';
  if (!model.value && !year.value && !evidence.value) return number ? target : '';
  const params = new URLSearchParams();
  if (model.value) params.set('model', model.value);
  if (year.value) params.set('year', year.value);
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
  year.value = '';
  evidence.value = '';
  version.value = '';
}

function readSelection() {
  const match = /^#compare-(.+)$/i.exec(location.hash);
  if (match) {
    try {
      const value = decodeURIComponent(match[1]);
      if (shareable(value)) return ['', '', '', value];
    } catch {
      return;
    }
  }
  const params = new URLSearchParams(location.hash.slice(1));
  const car = params.get('model') || '';
  const modelYear = params.get('year') || '';
  const source = params.get('evidence') || '';
  const value = params.get('version') || '';
  if (!car && !modelYear && !source) return;
  if ((car && !models.has(car)) || (modelYear && !years.has(modelYear)) ||
      !sources.has(source) || (value && !shareable(value))) return;
  const selection = [car, modelYear, source, value];
  if (params.size !== selection.filter(Boolean).length) return;
  return selection;
}

function followLink() {
  const selection = readSelection();
  if (selection) {
    [model.value, year.value, evidence.value, version.value] = selection;
    showRecords();
    tools.scrollIntoView();
    const control = [version, model, year, evidence].find(field => field.value);
    control.focus({ preventScroll: true });
    return;
  }
  const target = records.find(record => '#' + record.row.id === location.hash);
  // An invalid comparison must not leave the previous car's results on screen.
  if (target?.row.hidden || !location.hash || location.hash.includes('=') || /^#compare-/i.test(location.hash)) {
    reset();
    showRecords();
    target?.row.scrollIntoView();
  }
}

function clearAll() {
  reset();
  change();
  model.focus();
}

tools.addEventListener('input', change);
document.querySelector('#clear').addEventListener('click', clearAll);
document.querySelector('#none-clear')?.addEventListener('click', clearAll);
for (const button of chipButtons) {
  button.addEventListener('click', () => {
    const value = button.dataset.chip;
    version.value = version.value.trim().toUpperCase() === value.toUpperCase() ? '' : value;
    change();
  });
}
window.addEventListener('hashchange', followLink);
for (const link of document.querySelectorAll('.tree a')) {
  const part = normalise(link.textContent).toUpperCase();
  if (mediaNumber.test(part) && identifiers.has(part)) link.href = '#compare-' + part;
}
tools.hidden = false;
if (quickChips) quickChips.hidden = false;
document.querySelector('#example').hidden = false;
showRecords();
followLink();
