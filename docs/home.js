const model = document.querySelector('#model');
const year = document.querySelector('#year');
const link = document.querySelector('#open');
const coverage = document.querySelector('#coverage');

function updateLink() {
  const params = new URLSearchParams();
  if (model.value) params.set('model', model.value);
  if (year.value) params.set('year', year.value);
  link.hash = params.toString() || 'lookup';
  const count = Number(year.selectedOptions[0].dataset.total);
  const undated = Number(model.selectedOptions[0].dataset.undated);
  let message = count + (count === 1 ? ' record' : ' records');
  if (year.value) message += ' for ' + year.value;
  else if (year.disabled) message += '. Model year unknown.';
  else if (undated) message += ' (' + undated + ' without a model year)';
  if (coverage.textContent !== message) coverage.textContent = message;
}

function updateYears() {
  const selected = model.selectedOptions[0];
  const years = JSON.parse(selected.dataset.years);
  const previous = year.value;
  year.replaceChildren(new Option('All years', ''));
  year.options[0].dataset.total = selected.dataset.total;
  for (const value of Object.keys(years).sort().reverse()) {
    const option = new Option(value, value);
    option.dataset.total = years[value];
    year.add(option);
  }
  year.disabled = year.options.length === 1;
  if (year.disabled) year.options[0].text = 'Unknown';
  if (years[previous]) year.value = previous;
  updateLink();
}

model.addEventListener('change', updateYears);
year.addEventListener('change', updateLink);
// Browsers can restore both selections after the initial script has run.
window.addEventListener('pageshow', updateYears);
updateYears();
for (const label of document.querySelectorAll('.lookup label')) label.hidden = false;
for (const example of document.querySelectorAll('a[data-query]')) {
  example.hash = new URLSearchParams({ q: example.dataset.query }).toString();
}
