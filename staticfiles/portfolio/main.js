document.addEventListener('error', (event) => {
  const image = event.target;
  if (!(image instanceof HTMLImageElement) || !image.dataset.fallbackUrl || image.dataset.fallbackApplied) {
    return;
  }

  image.dataset.fallbackApplied = 'true';
  image.src = image.dataset.fallbackUrl;
}, true);

function addPasswordVisibilityToggles() {
  document.querySelectorAll('input[type="password"]').forEach((input) => {
    if (input.dataset.visibilityToggleInitialized) {
      return;
    }

    input.dataset.visibilityToggleInitialized = 'true';
    const wrapper = document.createElement('div');
    wrapper.className = 'password-input-wrapper';
    input.parentNode.insertBefore(wrapper, input);
    wrapper.append(input);

    const toggle = document.createElement('button');
    toggle.className = 'password-visibility-toggle';
    toggle.type = 'button';
    toggle.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12Z"></path><circle cx="12" cy="12" r="3"></circle><path class="password-visibility-slash" d="m4 4 16 16"></path></svg>';
    toggle.setAttribute('aria-label', 'Show password');
    toggle.setAttribute('aria-pressed', 'false');
    toggle.addEventListener('click', () => {
      const showPassword = input.type === 'password';
      input.type = showPassword ? 'text' : 'password';
      toggle.classList.toggle('password-visible', showPassword);
      toggle.setAttribute('aria-label', `${showPassword ? 'Hide' : 'Show'} password`);
      toggle.setAttribute('aria-pressed', String(showPassword));
    });
    wrapper.append(toggle);
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', addPasswordVisibilityToggles);
} else {
  addPasswordVisibilityToggles();
}

async function loadConversationPreview(details) {
  const content = details.querySelector('[data-comments-content]');
  if (!content || details.dataset.loaded || details.dataset.loading) {
    return;
  }

  details.dataset.loading = 'true';
  content.textContent = 'Loading the latest replies…';
  try {
    const response = await fetch(details.dataset.commentsUrl, {
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'XMLHttpRequest' },
    });
    if (!response.ok) {
      throw new Error(`Conversation preview request failed (${response.status}).`);
    }

    content.innerHTML = await response.text();
    details.dataset.loaded = 'true';
  } catch (error) {
    console.error('Unable to load the conversation preview.', error);
    const message = document.createElement('p');
    message.className = 'comments-empty';
    message.textContent = 'Could not load replies. Please try again.';
    const retry = document.createElement('button');
    retry.className = 'conversation-retry';
    retry.type = 'button';
    retry.dataset.retryConversation = '';
    retry.textContent = 'Retry';
    content.replaceChildren(message, retry);
  } finally {
    delete details.dataset.loading;
  }
}

document.addEventListener('toggle', (event) => {
  const details = event.target;
  if (details instanceof HTMLDetailsElement && details.matches('.post-conversation') && details.open) {
    loadConversationPreview(details);
  }
}, true);

document.addEventListener('click', (event) => {
  if (!(event.target instanceof Element)) {
    return;
  }
  const retry = event.target.closest('[data-retry-conversation]');
  if (retry) {
    const details = retry.closest('.post-conversation');
    if (details) {
      loadConversationPreview(details);
    }
  }
});

function initializeScenarioExplorer() {
  const dataElement = document.getElementById('scenario-grid-data');
  const select = document.getElementById('scenario-select');
  const output = document.getElementById('scenario-output');
  if (!dataElement || !select || !output) {
    return;
  }

  let scenarios;
  let defaultAssumptions = [];
  try {
    scenarios = JSON.parse(dataElement.textContent);
    const assumptionsElement = document.getElementById('analysis-assumptions-data');
    defaultAssumptions = assumptionsElement ? JSON.parse(assumptionsElement.textContent) : [];
  } catch (error) {
    console.error('Unable to read the pre-computed scenario data.', error);
    output.textContent = 'Scenario data could not be loaded.';
    return;
  }

  const entries = scenarios && typeof scenarios === 'object' && !Array.isArray(scenarios)
    ? Object.entries(scenarios)
    : [];
  if (!entries.length) {
    output.textContent = 'No pre-computed scenarios are available.';
    return;
  }

  entries.forEach(([key, scenario]) => {
    const option = document.createElement('option');
    option.value = key;
    option.textContent = scenario && typeof scenario.label === 'string' ? scenario.label : key;
    select.append(option);
  });

  function renderScenario() {
    const scenario = scenarios[select.value];
    output.replaceChildren();
    const title = document.createElement('h3');
    title.textContent = scenario && typeof scenario.label === 'string' ? scenario.label : select.value;
    output.append(title);

    const metrics = scenario && scenario.metrics && typeof scenario.metrics === 'object'
      ? scenario.metrics
      : {};
    const metricList = document.createElement('dl');
    metricList.className = 'scenario-metrics';
    Object.entries(metrics).forEach(([name, value]) => {
      const term = document.createElement('dt');
      term.textContent = name.replace(/[_-]+/g, ' ');
      const description = document.createElement('dd');
      description.textContent = value !== null && typeof value === 'object'
        ? JSON.stringify(value)
        : String(value);
      metricList.append(term, description);
    });
    if (metricList.children.length) {
      output.append(metricList);
    }

    const assumptions = scenario && Array.isArray(scenario.assumptions)
      ? scenario.assumptions
      : defaultAssumptions;
    if (assumptions.length) {
      const heading = document.createElement('h4');
      heading.textContent = 'Scenario assumptions';
      const list = document.createElement('ul');
      assumptions.forEach((assumption) => {
        const item = document.createElement('li');
        item.textContent = typeof assumption === 'string' ? assumption : JSON.stringify(assumption);
        list.append(item);
      });
      output.append(heading, list);
    }
    if (!metricList.children.length && !assumptions.length) {
      const message = document.createElement('p');
      message.textContent = 'No metrics or assumptions are stored for this scenario.';
      output.append(message);
    }
  }

  select.addEventListener('change', renderScenario);
  renderScenario();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initializeScenarioExplorer);
} else {
  initializeScenarioExplorer();
}

document.addEventListener('submit', async (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || !form.matches('[data-model-test-form]')) {
    return;
  }

  event.preventDefault();
  const resultElement = form.parentElement.querySelector('[data-model-result]');
  const submitButton = form.querySelector('button[type="submit"]');
  if (!resultElement || !submitButton) {
    return;
  }

  const inputs = {};
  Array.from(form.elements).forEach((input) => {
    if (!input.name || input.name === 'csrfmiddlewaretoken') {
      return;
    }
    inputs[input.name] = input.type === 'number' ? Number(input.value) : input.value;
  });
  const csrfToken = form.elements.namedItem('csrfmiddlewaretoken').value;
  submitButton.disabled = true;
  resultElement.textContent = 'Scoring…';

  try {
    const response = await fetch(form.action, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
        'X-CSRFToken': csrfToken,
      },
      body: JSON.stringify(inputs),
    });
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(payload.error || 'The model could not score these inputs.');
    }

    const results = document.createElement('dl');
    results.className = 'scenario-metrics';
    const addResult = (name, value) => {
      const term = document.createElement('dt');
      term.textContent = name.replace(/[_-]+/g, ' ');
      const description = document.createElement('dd');
      description.textContent = value !== null && typeof value === 'object'
        ? JSON.stringify(value)
        : String(value);
      results.append(term, description);
    };
    addResult(payload.output_label || 'Prediction', payload.prediction);
    ['interval', 'risk_metrics', 'probabilities', 'classes'].forEach((name) => {
      if (Object.prototype.hasOwnProperty.call(payload, name)) {
        addResult(name, payload[name]);
      }
    });

    const disclosure = document.createElement('div');
    if (payload.demo_mode && payload.note) {
      const demoNote = document.createElement('p');
      demoNote.textContent = payload.note;
      disclosure.append(demoNote);
    }
    if (payload.disclaimer && typeof payload.disclaimer === 'object') {
      Object.entries(payload.disclaimer).forEach(([name, value]) => {
        if (!value) {
          return;
        }
        const note = document.createElement('p');
        note.textContent = `${name.replace(/[_-]+/g, ' ')}: ${value}`;
        disclosure.append(note);
      });
    }
    resultElement.replaceChildren(results, disclosure);
  } catch (error) {
    resultElement.textContent = error instanceof Error
      ? error.message
      : 'The model could not score these inputs.';
  } finally {
    submitButton.disabled = false;
  }
});

function initializePipelineCharts() {
  const dataElement = document.getElementById('pipeline-chart-data');
  if (!dataElement) {
    return;
  }

  let charts;
  try {
    charts = JSON.parse(dataElement.textContent);
  } catch (error) {
    console.error('Unable to read pipeline chart data.', error);
    return;
  }
  if (!Array.isArray(charts)) {
    return;
  }

  const renderers = document.querySelectorAll('[data-chart-index]');
  renderers.forEach((container) => {
    const chart = charts[Number(container.dataset.chartIndex)];
    if (!chart || !Array.isArray(chart.labels) || !Array.isArray(chart.values)) {
      return;
    }

    const values = chart.values.map((value) => Number(value));
    if (!values.length || values.some((value) => !Number.isFinite(value))) {
      return;
    }
    const width = 720;
    const height = 300;
    const left = 210;
    const right = 32;
    const top = 18;
    const rowHeight = Math.min(34, (height - top - 48) / values.length);
    const chartWidth = width - left - right;
    const maximum = Math.max(...values, 0);
    const scale = maximum > 0 ? chartWidth / maximum : 0;
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', chart.title || 'Pipeline chart');
    svg.classList.add('pipeline-chart-svg');

    values.slice(0, 12).forEach((value, index) => {
      const y = top + index * rowHeight;
      const label = document.createElementNS('http://www.w3.org/2000/svg', 'text');
      label.setAttribute('x', String(left - 10));
      label.setAttribute('y', String(y + rowHeight * 0.68));
      label.setAttribute('text-anchor', 'end');
      label.classList.add('pipeline-chart-label');
      const sourceLabel = String(chart.labels[index] || '');
      label.textContent = sourceLabel.length > 30
        ? `${sourceLabel.slice(0, 27)}…`
        : sourceLabel;

      const bar = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
      bar.setAttribute('x', String(left));
      bar.setAttribute('y', String(y + rowHeight * 0.16));
      bar.setAttribute('width', String(Math.max(0, value * scale)));
      bar.setAttribute('height', String(Math.max(8, rowHeight * 0.62)));
      bar.setAttribute('rx', '5');
      bar.classList.add('pipeline-chart-bar');

      const valueLabel = document.createElementNS('http://www.w3.org/2000/svg', 'text');
      valueLabel.setAttribute('x', String(Math.min(left + value * scale + 8, width - right)));
      valueLabel.setAttribute('y', String(y + rowHeight * 0.68));
      valueLabel.classList.add('pipeline-chart-value');
      valueLabel.textContent = `${Number(value.toPrecision(4))}${chart.unit === '% missing' ? '%' : ''}`;
      svg.append(label, bar, valueLabel);
    });
    container.replaceChildren(svg);
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initializePipelineCharts);
} else {
  initializePipelineCharts();
}

function parseCsvHeader(text) {
  text = text.replace(/^\uFEFF/, '');
  const headers = [];
  let value = '';
  let insideQuotes = false;
  for (let index = 0; index < text.length; index += 1) {
    const character = text[index];
    if (character === '"') {
      if (insideQuotes && text[index + 1] === '"') {
        value += '"';
        index += 1;
      } else {
        insideQuotes = !insideQuotes;
      }
    } else if (character === ',' && !insideQuotes) {
      headers.push(value.trim());
      value = '';
    } else if ((character === '\n' || character === '\r') && !insideQuotes) {
      break;
    } else {
      value += character;
    }
  }
  headers.push(value.trim().replace(/^\uFEFF/, ''));
  return headers.filter(Boolean);
}

function initializePipelineTargetSuggestions() {
  const targetInput = document.querySelector('[name="target_column"]');
  const suggestions = document.getElementById('pipeline-target-options');
  const status = document.querySelector('[data-target-suggestion-status]');
  const fileInput = document.querySelector('[name="file"]');
  const pastedCsv = document.querySelector('[name="csv_text"]');
  if (!targetInput || !suggestions || !status || (!fileInput && !pastedCsv)) {
    return;
  }

  function updateSuggestions(text) {
    const headers = parseCsvHeader(text);
    suggestions.replaceChildren();
    headers.forEach((header) => {
      const option = document.createElement('option');
      option.value = header;
      suggestions.append(option);
    });
    status.textContent = headers.length
      ? `${headers.length} column${headers.length === 1 ? '' : 's'} found. Choose a target or leave blank for automatic detection.`
      : 'Choose a column after selecting a file or pasting CSV data.';
  }

  if (pastedCsv) {
    pastedCsv.addEventListener('input', () => updateSuggestions(pastedCsv.value));
    if (pastedCsv.value) {
      updateSuggestions(pastedCsv.value);
    }
  }

  if (fileInput) {
    fileInput.addEventListener('change', async () => {
      const file = fileInput.files && fileInput.files[0];
      if (!file) {
        if (pastedCsv && pastedCsv.value) {
          updateSuggestions(pastedCsv.value);
        }
        return;
      }
      try {
        updateSuggestions(await file.slice(0, 65536).text());
      } catch (error) {
        console.error('Unable to read CSV headers for target suggestions.', error);
        status.textContent = 'Could not read the file headers. You can still enter the target name.';
      }
    });
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initializePipelineTargetSuggestions);
} else {
  initializePipelineTargetSuggestions();
}

function initializeStatisticalAnalysisFields() {
  const type = document.querySelector('[name="analysis_type"]');
  const groupFields = document.querySelector('[data-statistical-group-fields]');
  const pairFields = document.querySelector('[data-statistical-pair-fields]');
  const correlationFields = document.querySelector('[data-statistical-correlation-fields]');
  const associationNote = document.querySelector('[data-statistical-association-note]');
  if (!type || !groupFields || !pairFields || !correlationFields || !associationNote) {
    return;
  }

  function updateFields() {
    const isGroupComparison = type.value === 'GROUP_COMPARISON';
    const isCorrelation = type.value === 'CORRELATION';
    groupFields.hidden = !isGroupComparison;
    pairFields.hidden = isGroupComparison;
    correlationFields.hidden = !isCorrelation;
    associationNote.hidden = isGroupComparison || isCorrelation;
  }
  type.addEventListener('change', updateFields);
  updateFields();
}

function initializeStatisticalColumnSuggestions() {
  const form = document.querySelector('[data-statistical-form]');
  const fileInput = form && form.querySelector('[name="file"]');
  const suggestions = document.getElementById('statistical-column-options');
  if (!fileInput || !suggestions) {
    return;
  }

  function updateSuggestions(text) {
    suggestions.replaceChildren();
    parseCsvHeader(text).forEach((header) => {
      const option = document.createElement('option');
      option.value = header;
      suggestions.append(option);
    });
    form.querySelectorAll('[data-statistical-column]').forEach((input) => {
      input.setAttribute('list', 'statistical-column-options');
    });
  }

  fileInput.addEventListener('change', async () => {
    const file = fileInput.files && fileInput.files[0];
    if (!file) {
      suggestions.replaceChildren();
      return;
    }
    try {
      updateSuggestions(await file.slice(0, 65536).text());
    } catch (error) {
      console.error('Unable to read statistical analysis column suggestions.', error);
    }
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initializeStatisticalAnalysisFields);
  document.addEventListener('DOMContentLoaded', initializeStatisticalColumnSuggestions);
} else {
  initializeStatisticalAnalysisFields();
  initializeStatisticalColumnSuggestions();
}

function initializeValidationStrategyFields() {
  const strategy = document.querySelector('[name="validation_strategy"]');
  const timeColumnField = document.querySelector('[data-time-column-field]');
  const timeColumnInput = document.querySelector('[name="time_column"]');
  const groupColumnField = document.querySelector('[data-group-column-field]');
  const groupColumnInput = document.querySelector('[name="group_column"]');
  if (!strategy || !timeColumnField || !timeColumnInput || !groupColumnField || !groupColumnInput) {
    return;
  }

  function updateValidationFieldVisibility() {
    const isTimeOrdered = strategy.value === 'TIME';
    const isGroupSeparated = strategy.value === 'GROUP';
    timeColumnField.hidden = !isTimeOrdered;
    groupColumnField.hidden = !isGroupSeparated;
    if (!isTimeOrdered) {
      timeColumnInput.value = '';
    }
    if (!isGroupSeparated) {
      groupColumnInput.value = '';
    }
  }

  strategy.addEventListener('change', updateValidationFieldVisibility);
  updateValidationFieldVisibility();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initializeValidationStrategyFields);
} else {
  initializeValidationStrategyFields();
}

function initializePipelineStatusPolling() {
  const statusPanel = document.querySelector('[data-pipeline-run-status]');
  const progress = statusPanel && statusPanel.querySelector('[data-run-progress]');
  if (!statusPanel || !progress || !statusPanel.dataset.statusUrl) {
    return;
  }

  async function refreshStatus() {
    try {
      const response = await fetch(statusPanel.dataset.statusUrl, {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (!response.ok) {
        throw new Error(`Pipeline status request failed (${response.status}).`);
      }
      const result = await response.json();
      if (result.status === 'COMPLETED' || result.status === 'FAILED') {
        window.location.reload();
        return;
      }
      progress.textContent = result.progress_message || `${result.status_display}…`;
    } catch (error) {
      console.error('Unable to refresh pipeline status.', error);
      progress.textContent = 'Status could not be refreshed. Use the refresh link to try again.';
    }
  }

  window.setInterval(refreshStatus, 5000);
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initializePipelineStatusPolling);
} else {
  initializePipelineStatusPolling();
}

function parseCsvPreview(text) {
  const rows = [];
  let row = [];
  let field = '';
  let inQuotes = false;
  let afterQuote = false;
  let recordStarted = false;

  for (let index = 0; index < text.length; index += 1) {
    const character = text[index];
    if (inQuotes) {
      if (character === '"') {
        if (text[index + 1] === '"') {
          field += '"';
          index += 1;
        } else {
          inQuotes = false;
          afterQuote = true;
        }
      } else {
        field += character;
      }
      continue;
    }

    const isNewline = character === '\n' || character === '\r';
    if (afterQuote && character !== ',' && !isNewline) {
      throw new Error('Unexpected text after a quoted CSV field.');
    }
    if (character === '"') {
      if (field) {
        throw new Error('A quoted CSV field must start at the beginning of a cell.');
      }
      inQuotes = true;
      recordStarted = true;
    } else if (character === ',') {
      row.push(field);
      field = '';
      recordStarted = true;
      afterQuote = false;
    } else if (isNewline) {
      if (recordStarted || row.length) {
        row.push(field);
        rows.push(row);
        if (rows.length > 5001) {
          throw new Error('This preview supports up to 5,000 data rows.');
        }
      }
      row = [];
      field = '';
      recordStarted = false;
      afterQuote = false;
      if (character === '\r' && text[index + 1] === '\n') {
        index += 1;
      }
    } else {
      field += character;
      recordStarted = true;
      afterQuote = false;
    }
  }

  if (inQuotes) {
    throw new Error('A quoted CSV field was not closed.');
  }
  if (recordStarted || row.length) {
    row.push(field);
    rows.push(row);
  }
  if (!rows.length || !rows[0].length || rows[0].every((value) => !value.trim())) {
    throw new Error('Add a CSV header row before scanning.');
  }
  if (rows[0].length > 200) {
    throw new Error('This preview supports up to 200 columns.');
  }

  const headers = rows.shift();
  headers[0] = headers[0].replace(/^\uFEFF/, '');
  const dataRows = rows.filter((values) => values.length > 0);
  if (dataRows.length > 5000) {
    throw new Error('This preview supports up to 5,000 data rows.');
  }
  if (dataRows.some((values) => values.length !== headers.length)) {
    throw new Error('Each row must contain the same number of columns as the header.');
  }
  if (!dataRows.length) {
    throw new Error('Add at least one data row before scanning.');
  }
  return { headers, rows: dataRows };
}

function initializeCsvPreflight() {
  const panel = document.querySelector('[data-csv-preflight]');
  const form = document.querySelector('.pipeline-upload-form');
  if (!panel || !form) {
    return;
  }

  const fileInput = form.querySelector('input[type="file"]');
  const pastedCsv = form.querySelector('[name="csv_text"]');
  const targetInput = form.querySelector('[name="target_column"]');
  const problemType = form.querySelector('[name="problem_type"]');
  const picker = form.querySelector('[data-pipeline-file-picker]');
  const status = panel.querySelector('[data-preflight-status]');
  const metrics = panel.querySelector('[data-preflight-metrics]');
  const findings = panel.querySelector('[data-preflight-findings]');
  const columns = panel.querySelector('[data-preflight-columns]');
  if ((!fileInput && !pastedCsv) || !status || !metrics || !findings || !columns) {
    return;
  }

  let lastText = '';
  let scanSequence = 0;
  let debounceTimer;

  const isMissing = (value) => (
    !value || ['na', 'n/a', 'null', 'none', 'nan'].includes(value.trim().toLowerCase())
  );
  const cleanHeader = (value, index) => {
    let cleaned = value.trim().toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
    if (!cleaned) {
      cleaned = `column_${index + 1}`;
    }
    if (/^\d/.test(cleaned)) {
      cleaned = `column_${cleaned}`;
    }
    return cleaned.slice(0, 120);
  };
  const addMetric = (label, value, note) => {
    const card = document.createElement('div');
    card.className = 'pipeline-preflight-metric';
    const name = document.createElement('span');
    name.textContent = label;
    const number = document.createElement('strong');
    number.textContent = value;
    const detail = document.createElement('small');
    detail.textContent = note;
    card.append(name, number, detail);
    metrics.append(card);
  };

  function renderScan(text) {
    lastText = text;
    panel.hidden = false;
    status.textContent = 'Scanning in your browser…';
    status.classList.remove('is-ready', 'has-warnings');
    metrics.replaceChildren();
    findings.replaceChildren();
    columns.replaceChildren();

    if (new Blob([text]).size > 3 * 1024 * 1024) {
      status.textContent = 'File is over the 3 MB limit';
      findings.textContent = 'Choose a smaller CSV; the workflow accepts files up to 3 MB.';
      return;
    }

    let parsed;
    try {
      parsed = parseCsvPreview(text);
    } catch (error) {
      status.textContent = 'Preview unavailable';
      findings.textContent = error instanceof Error
        ? `${error.message} The workflow will validate the CSV when submitted.`
        : 'The CSV could not be previewed. The workflow will validate it when submitted.';
      return;
    }

    const { headers, rows } = parsed;
    const columnStats = headers.map((header, index) => ({
      name: header.trim() || `Column ${index + 1}`,
      missing: rows.reduce((count, values) => count + Number(isMissing(values[index])), 0),
    }));
    const missingCells = columnStats.reduce((total, column) => total + column.missing, 0);
    const missingPercentage = (missingCells / (rows.length * headers.length)) * 100;
    const rowKeys = new Set();
    let duplicateRows = 0;
    rows.forEach((values) => {
      const key = JSON.stringify(values);
      if (rowKeys.has(key)) {
        duplicateRows += 1;
      } else {
        rowKeys.add(key);
      }
    });

    let targetIndex = -1;
    let targetName = '';
    const requestedTarget = targetInput ? targetInput.value.trim().toLowerCase() : '';
    if (requestedTarget) {
      targetIndex = headers.findIndex((header, index) => (
        header.trim().toLowerCase() === requestedTarget
        || cleanHeader(header, index) === requestedTarget
      ));
    } else {
      const conventionalNames = [
        'target', 'label', 'outcome', 'response', 'y', 'class',
        'potability', 'survived', 'churn', 'is_fraud', 'fraud',
        'default', 'diagnosis', 'quality', 'sale_price',
      ];
      targetIndex = headers.findIndex((header, index) => (
        conventionalNames.includes(cleanHeader(header, index))
      ));
    }
    if (targetIndex >= 0) {
      targetName = headers[targetIndex].trim() || `Column ${targetIndex + 1}`;
    }

    const labeledRows = targetIndex >= 0
      ? rows.filter((values) => !isMissing(values[targetIndex])).length
      : 0;
    const classCounts = new Map();
    if (targetIndex >= 0) {
      rows.forEach((values) => {
        const value = values[targetIndex].trim();
        if (!isMissing(value)) {
          classCounts.set(value, (classCounts.get(value) || 0) + 1);
        }
      });
    }
    const largestClassShare = labeledRows
      ? Math.max(...classCounts.values()) / labeledRows
      : 0;

    addMetric('Rows', rows.length.toLocaleString(), 'observations');
    addMetric('Columns', headers.length.toLocaleString(), 'features & target');
    addMetric('Missing cells', `${missingPercentage.toFixed(1)}%`, `${missingCells.toLocaleString()} cells`);
    addMetric('Duplicate rows', duplicateRows.toLocaleString(), 'exact matches');
    addMetric(
      'Target coverage',
      targetIndex >= 0 ? `${((labeledRows / rows.length) * 100).toFixed(1)}%` : 'Not set',
      targetIndex >= 0 ? `${labeledRows.toLocaleString()} labeled · ${targetName}` : 'choose a target above',
    );

    const warnings = [];
    if (rows.length < 30) {
      warnings.push(`Small sample: ${rows.length} rows may make validation unstable.`);
    }
    const highMissingColumns = columnStats.filter((column) => (
      (column.missing / rows.length) * 100 >= 40
    ));
    if (highMissingColumns.length) {
      const names = highMissingColumns.slice(0, 3).map((column) => column.name).join(', ');
      const noun = highMissingColumns.length === 1 ? 'column is' : 'columns are';
      warnings.push(`${highMissingColumns.length} ${noun} at least 40% missing${names ? ` (${names})` : ''}.`);
    }
    if (duplicateRows) {
      warnings.push(`${duplicateRows} exact duplicate row${duplicateRows === 1 ? '' : 's'} found; confirm whether these are valid repeats.`);
    }
    if (requestedTarget && targetIndex < 0) {
      warnings.push(`Target column "${targetInput.value.trim()}" was not found in this CSV.`);
    }
    if (problemType && ['REGRESSION', 'CLASSIFICATION'].includes(problemType.value) && targetIndex < 0) {
      warnings.push('Choose a target column before running a supervised analysis.');
    }
    if (problemType && problemType.value === 'UNSUPERVISED' && requestedTarget) {
      warnings.push('Clear the target column for an unsupervised analysis.');
    }
    if (targetIndex >= 0 && labeledRows < rows.length) {
      warnings.push(`${rows.length - labeledRows} rows have no value for the selected target.`);
    }
    if (targetIndex >= 0 && problemType && problemType.value === 'CLASSIFICATION' && largestClassShare >= 0.8) {
      warnings.push(`The largest target class is ${(largestClassShare * 100).toFixed(1)}% of labeled rows; check for class imbalance.`);
    }

    status.textContent = warnings.length ? 'Review these signals' : 'No obvious red flags';
    status.classList.add(warnings.length ? 'has-warnings' : 'is-ready');
    if (warnings.length) {
      const list = document.createElement('ul');
      warnings.forEach((warning) => {
        const item = document.createElement('li');
        item.textContent = warning;
        list.append(item);
      });
      findings.append(list);
    } else {
      const note = document.createElement('p');
      note.textContent = 'The quick checks found no high-priority signals. This is a preflight—not a guarantee of data quality or model validity.';
      findings.append(note);
    }

    const table = document.createElement('table');
    table.className = 'pipeline-preflight-table';
    const caption = document.createElement('caption');
    caption.textContent = 'Columns with the most missing values';
    const headerRow = document.createElement('tr');
    ['Column', 'Missing', 'Share'].forEach((label) => {
      const cell = document.createElement('th');
      cell.scope = 'col';
      cell.textContent = label;
      headerRow.append(cell);
    });
    const head = document.createElement('thead');
    head.append(headerRow);
    const body = document.createElement('tbody');
    columnStats
      .sort((left, right) => right.missing - left.missing)
      .slice(0, 6)
      .forEach((column) => {
        const row = document.createElement('tr');
        const name = document.createElement('th');
        name.scope = 'row';
        name.textContent = column.name;
        const count = document.createElement('td');
        count.textContent = `${column.missing.toLocaleString()} / ${rows.length.toLocaleString()}`;
        const share = document.createElement('td');
        const percentage = (column.missing / rows.length) * 100;
        const bar = document.createElement('span');
        bar.className = 'pipeline-preflight-bar';
        bar.setAttribute('aria-hidden', 'true');
        bar.style.width = `${percentage}%`;
        share.textContent = `${percentage.toFixed(1)}% `;
        share.append(bar);
        row.append(name, count, share);
        body.append(row);
      });
    table.append(caption, head, body);
    columns.append(table);
  }

  function scheduleScan(text) {
    window.clearTimeout(debounceTimer);
    if (!text.trim()) {
      lastText = '';
      panel.hidden = true;
      return;
    }
    debounceTimer = window.setTimeout(() => renderScan(text), 300);
  }

  if (pastedCsv) {
    pastedCsv.addEventListener('input', () => {
      scanSequence += 1;
      if (fileInput && pastedCsv.value) {
        fileInput.value = '';
      }
      scheduleScan(pastedCsv.value);
    });
  }
  if (fileInput) {
    fileInput.addEventListener('change', async () => {
      const file = fileInput.files && fileInput.files[0];
      if (!file) {
        scheduleScan(pastedCsv ? pastedCsv.value : '');
        return;
      }
      if (pastedCsv) {
        pastedCsv.value = '';
      }
      const sequence = ++scanSequence;
      panel.hidden = false;
      status.textContent = 'Reading CSV in your browser…';
      if (file.size > 3 * 1024 * 1024) {
        lastText = '';
        status.textContent = 'File is over the 3 MB limit';
        metrics.replaceChildren();
        findings.textContent = 'Choose a smaller CSV; the workflow accepts files up to 3 MB.';
        columns.replaceChildren();
        return;
      }
      try {
        const text = await file.text();
        if (sequence !== scanSequence) {
          return;
        }
        lastText = text;
        renderScan(text);
      } catch (error) {
        console.error('Unable to read the CSV for preflight.', error);
        status.textContent = 'Could not read this file';
        findings.textContent = 'Try another CSV or paste the data into the text area.';
      }
    });
  }
  if (targetInput) {
    targetInput.addEventListener('input', () => {
      if (lastText) {
        renderScan(lastText);
      }
    });
  }
  if (problemType) {
    problemType.addEventListener('change', () => {
      if (lastText) {
        renderScan(lastText);
      }
    });
  }

  if (picker && fileInput) {
    picker.addEventListener('dragover', (event) => {
      event.preventDefault();
      picker.classList.add('is-dragging');
    });
    picker.addEventListener('dragleave', (event) => {
      if (!picker.contains(event.relatedTarget)) {
        picker.classList.remove('is-dragging');
      }
    });
    picker.addEventListener('drop', (event) => {
      event.preventDefault();
      picker.classList.remove('is-dragging');
      if (!event.dataTransfer || !event.dataTransfer.files.length) {
        return;
      }
      fileInput.files = event.dataTransfer.files;
      fileInput.dispatchEvent(new Event('change', { bubbles: true }));
    });
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initializeCsvPreflight);
} else {
  initializeCsvPreflight();
}

document.addEventListener('click', async (event) => {
  if (!(event.target instanceof Element)) {
    return;
  }
  const openReport = event.target.closest('[data-open-report]');
  if (openReport) {
    const dialog = document.querySelector('[data-report-dialog]');
    if (dialog && !dialog.open) {
      if (typeof dialog.showModal === 'function') {
        dialog.showModal();
      } else {
        dialog.setAttribute('open', '');
      }
    }
    return;
  }

  const closeReport = event.target.closest('[data-close-report]');
  if (closeReport) {
    const dialog = closeReport.closest('[data-report-dialog]');
    if (dialog && dialog.open) {
      if (typeof dialog.close === 'function') {
        dialog.close();
      } else {
        dialog.removeAttribute('open');
      }
    }
    return;
  }

  const button = event.target.closest('[data-copy-pipeline-report]');
  if (!button) {
    return;
  }
  const report = document.getElementById('pipeline-report-copy');
  const status = document.querySelector('[data-copy-status]');
  if (!report || !status) {
    return;
  }
  try {
    await navigator.clipboard.writeText(report.textContent);
    status.textContent = 'Report copied to clipboard.';
  } catch (error) {
    console.error('Unable to copy the pipeline report.', error);
    status.textContent = 'Clipboard access is unavailable in this browser.';
  }
});

document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') {
    return;
  }
  const dialog = document.querySelector('[data-report-dialog]');
  if (dialog && dialog.open) {
    dialog.close();
  }
});
