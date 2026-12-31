const filter = document.querySelector('#filter');
const input = filter.querySelector('input');
const table = document.querySelector('table');
const count = document.querySelector('#count');
const empty = document.querySelector('#empty');

function normalise(text) {
  return text.toLowerCase().replace(/[\s_-]+/g, '');
}

const reports = Array.from(table.tBodies[0].rows, row => ({
  row,
  badges: row.dataset.models.split('|').map(name => name.split(' ')[0].toLowerCase()),
  numbers: row.dataset.numbers.split(' '),
  model: normalise('Audi ' + row.cells[0].textContent),
  version: normalise(row.cells[1].textContent),
  setups: Array.from(row.querySelectorAll('.phone-setup'), line => normalise(line.textContent)),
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
    // Keep the app and phone system together when an owner compared two setups.
    row.hidden = !numbers.every(number => known.includes(number)) ||
      !codes.every(code => badges.includes(code)) ||
      (remaining.length > 0 && !setups.some(setup => remaining.every(term => setup.includes(term))));
    if (!row.hidden) matches++;
  }
  table.hidden = matches === 0;
  empty.hidden = matches > 0;
  count.textContent = matches === 1 ? '1 match' : `${matches} matches`;
}

filter.hidden = false;
input.addEventListener('input', search);
empty.querySelector('button').addEventListener('click', () => {
  input.value = '';
  search();
  input.focus();
});
search();
