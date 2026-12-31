const filters = document.querySelector('#filters');
const input = filters.querySelector('input');
const hud = document.querySelector('#hud');
const table = document.querySelector('table');
const count = document.querySelector('#count');
const empty = document.querySelector('#empty');
const hudHint = empty.querySelector('span');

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
    // The app, version and HUD observation must come from the same setup.
    const needsSetup = remaining.length > 0 || hud.value !== '';
    const matching = needsSetup ? setups.filter(setup =>
      (!hud.value || setup.hud === hud.value) && remaining.every(term => setup.text.includes(term))) : setups;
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
  hudHint.hidden = !hud.value;
  empty.hidden = matches > 0;
  count.textContent = matches === 1 ? '1 match' : `${matches} matches`;
}

filters.hidden = false;
input.addEventListener('input', search);
hud.addEventListener('change', search);
empty.querySelector('button').addEventListener('click', () => {
  input.value = '';
  hud.value = '';
  search();
  input.focus();
});
search();
