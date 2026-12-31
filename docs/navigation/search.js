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
  model: normalise('Audi ' + row.cells[0].textContent),
  version: normalise(row.cells[1].textContent),
  setups: Array.from(row.querySelectorAll('.phone-setup'), line => normalise(line.textContent)),
}));

function search() {
  const terms = input.value.trim().split(/\s+/).map(normalise);
  let matches = 0;
  for (const { row, model, version, setups } of reports) {
    const remaining = terms.filter(term => !model.includes(term) && !version.includes(term));
    // Keep the app and phone system together when an owner compared two setups.
    row.hidden = remaining.length > 0 && !setups.some(setup => remaining.every(term => setup.includes(term)));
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
