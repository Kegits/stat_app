import math
import platform
import random
import statistics
from collections import Counter
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version

from scipy import stats

from .pipeline_service import (
    PipelineError,
    _is_missing,
    _parse_number,
    _profile,
    _quantile,
    _read_csv,
)


ANALYSIS_ENGINE_VERSION = '1.0'
MAX_CATEGORICAL_LEVELS = 20
BOOTSTRAP_REPLICATES = 250
RANDOM_SEED = 42


def _resolve_columns(requested, raw_headers, headers):
    raw_lookup = {}
    cleaned_lookup = {}
    for raw, clean in zip(raw_headers, headers):
        raw_lookup[raw.strip().casefold()] = clean
        cleaned_lookup[clean.casefold()] = clean
    names = []
    for value in requested:
        key = value.strip().casefold()
        clean = raw_lookup.get(key) or cleaned_lookup.get(key)
        if not clean:
            raise PipelineError(
                f'Column "{value.strip()}" was not found. Use a source or cleaned column name.'
            )
        if clean in names:
            raise PipelineError(f'Column "{value.strip()}" was selected more than once.')
        names.append(clean)
    return names


def _package_version(package):
    try:
        return version(package)
    except PackageNotFoundError:
        return 'unavailable'


def _manifest(profile, analysis):
    return {
        'engine': 'Greenline Analytics statistical workspace',
        'engine_version': ANALYSIS_ENGINE_VERSION,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'random_seed': RANDOM_SEED,
        'runtime': {
            'python': platform.python_version(),
            'scipy': _package_version('scipy'),
            'django': _package_version('Django'),
        },
        'dataset_summary': {
            'rows': profile['rows'],
            'columns': profile['columns'],
            'column_types': profile['dtypes'],
        },
        'analysis': analysis,
    }


def _holm_adjust(p_values):
    ordered = sorted(
        range(len(p_values)),
        key=lambda index: p_values[index],
    )
    adjusted = [0.0] * len(p_values)
    previous = 0.0
    count = len(p_values)
    for rank, index in enumerate(ordered):
        corrected = min(1.0, (count - rank) * p_values[index])
        previous = max(previous, corrected)
        adjusted[index] = previous
    return adjusted


def _numeric_groups(raw_rows, group_index, outcome_index):
    groups = {}
    excluded = 0
    for row in raw_rows:
        group_value = row[group_index]
        outcome = _parse_number(row[outcome_index])
        if _is_missing(group_value) or outcome is None:
            excluded += 1
            continue
        groups.setdefault(group_value.strip(), []).append(outcome)
    return groups, excluded


def _welch_result(left, right):
    left_mean = statistics.mean(left)
    right_mean = statistics.mean(right)
    difference = left_mean - right_mean
    left_variance = statistics.variance(left)
    right_variance = statistics.variance(right)
    left_component = left_variance / len(left)
    right_component = right_variance / len(right)
    standard_error_squared = left_component + right_component
    degrees_denominator = (
        left_component ** 2 / (len(left) - 1)
        + right_component ** 2 / (len(right) - 1)
    )
    degrees_of_freedom = (
        standard_error_squared ** 2 / degrees_denominator
        if degrees_denominator
        else len(left) + len(right) - 2
    )
    standard_error = math.sqrt(standard_error_squared)
    if standard_error:
        statistic = difference / standard_error
        p_value = 2 * stats.t.sf(abs(statistic), degrees_of_freedom)
        critical = stats.t.ppf(0.975, degrees_of_freedom)
        interval = (
            difference - critical * standard_error,
            difference + critical * standard_error,
        )
    else:
        statistic = 0.0 if difference == 0 else math.copysign(math.inf, difference)
        p_value = 1.0 if difference == 0 else 0.0
        interval = (difference, difference)

    pooled_variance = (
        ((len(left) - 1) * left_variance + (len(right) - 1) * right_variance)
        / (len(left) + len(right) - 2)
    )
    pooled_standard_deviation = math.sqrt(pooled_variance)
    hedges_g = None
    if pooled_standard_deviation:
        degrees = len(left) + len(right) - 2
        correction = 1 - 3 / (4 * degrees - 1)
        hedges_g = correction * difference / pooled_standard_deviation

    return {
        'statistic': statistic,
        'p_value': p_value,
        'effect_name': 'Hedges g',
        'effect_size': hedges_g,
        'effect_ci_95': None,
        'difference_in_means': difference,
        'difference_ci_95': interval,
        'degrees_of_freedom': degrees_of_freedom,
    }


def _mann_whitney_result(left, right):
    test_result = stats.mannwhitneyu(
        left,
        right,
        alternative='two-sided',
        method='auto',
    )
    first_group_u = float(test_result.statistic)
    total_pairs = len(left) * len(right)
    effect_size = 2 * first_group_u / total_pairs - 1
    combined_counts = Counter(left + right)
    tie_sum = sum(count ** 3 - count for count in combined_counts.values())
    total_size = len(left) + len(right)
    variance_u = (
        total_pairs / 12
        * (total_size + 1 - tie_sum / (total_size * (total_size - 1)))
    )
    effect_standard_error = (
        2 * math.sqrt(max(0.0, variance_u)) / total_pairs
    )
    return {
        'statistic': first_group_u,
        'p_value': float(test_result.pvalue),
        'effect_name': 'rank-biserial correlation',
        'effect_size': effect_size,
        'effect_ci_95': (
            max(-1.0, effect_size - 1.96 * effect_standard_error),
            min(1.0, effect_size + 1.96 * effect_standard_error),
        ),
        'difference_in_means': statistics.mean(left) - statistics.mean(right),
        'difference_ci_95': None,
        'degrees_of_freedom': None,
    }


def _group_comparison(
    raw_headers,
    headers,
    raw_rows,
    outcome_columns,
    group_column,
    test,
    dtypes,
):
    outcomes = _resolve_columns(
        [value for value in outcome_columns.replace('\n', ',').split(',') if value.strip()],
        raw_headers,
        headers,
    )
    group = _resolve_columns([group_column], raw_headers, headers)[0]
    non_numeric = [name for name in outcomes if dtypes.get(name) != 'number']
    if non_numeric:
        raise PipelineError(
            'Group comparisons require numeric outcomes: '
            + ', '.join(non_numeric)
            + '.'
        )
    if group in outcomes:
        raise PipelineError('Choose a different column for the group and outcome.')
    group_index = headers.index(group)
    test = test or 'WELCH'
    test_function = {
        'WELCH': _welch_result,
        'MANN_WHITNEY': _mann_whitney_result,
    }.get(test)
    if not test_function:
        raise PipelineError('Choose a supported two-group statistical test.')

    results = []
    group_labels = None
    for outcome in outcomes:
        outcome_index = headers.index(outcome)
        groups, excluded = _numeric_groups(raw_rows, group_index, outcome_index)
        if len(groups) != 2:
            raise PipelineError(
                f'"{group}" must have exactly two observed groups for this analysis.'
            )
        group_labels = sorted(groups, key=str.casefold)
        left, right = (groups[label] for label in group_labels)
        if len(left) < 2 or len(right) < 2:
            raise PipelineError(
                f'Each group needs at least two usable values for "{outcome}".'
            )
        values = test_function(left, right)
        if not math.isfinite(values['p_value']):
            raise PipelineError(
                f'The test could not produce a finite p-value for "{outcome}".'
            )
        if test == 'WELCH':
            assumptions = [
                'Welch’s test compares group means and does not assume equal variances.',
                'Observations should be independent; small groups and severe outliers can make inference unreliable.',
            ]
        else:
            assumptions = [
                'Mann–Whitney compares rank distributions; interpret it as a median shift only when group distribution shapes are similar.',
                'Observations should be independent; the rank-biserial interval is a normal approximation.',
            ]
        if min(len(left), len(right)) < 20:
            assumptions.append(
                'At least one group has fewer than 20 usable observations; treat the approximation cautiously.'
            )
        results.append({
            'outcome': outcome,
            'group_column': group,
            'group_a': {
                'label': group_labels[0],
                'n': len(left),
                'mean': statistics.mean(left),
                'median': statistics.median(left),
            },
            'group_b': {
                'label': group_labels[1],
                'n': len(right),
                'mean': statistics.mean(right),
                'median': statistics.median(right),
            },
            'excluded_rows': excluded,
            'statistic': values['statistic'],
            'degrees_of_freedom': values['degrees_of_freedom'],
            'p_value': values['p_value'],
            'effect_name': values['effect_name'],
            'effect_size': values['effect_size'],
            'effect_ci_95': values['effect_ci_95'],
            'difference_in_means': values['difference_in_means'],
            'difference_ci_95': values['difference_ci_95'],
            'assumptions': assumptions,
        })

    adjusted = _holm_adjust([result['p_value'] for result in results])
    for result, adjusted_p in zip(results, adjusted):
        result['p_value_holm'] = adjusted_p
    return {
        'type': 'group_comparison',
        'test': test,
        'test_label': (
            'Welch two-sample t-test'
            if test == 'WELCH'
            else 'Mann–Whitney U test'
        ),
        'group_column': group,
        'group_labels': group_labels,
        'multiple_testing': 'Holm step-down correction across selected outcomes',
        'results': results,
    }


def _correlation_result(raw_rows, headers, first, second, method):
    if method not in {'PEARSON', 'SPEARMAN'}:
        raise PipelineError('Choose Pearson or Spearman correlation.')
    first_index, second_index = headers.index(first), headers.index(second)
    pairs = [
        (_parse_number(row[first_index]), _parse_number(row[second_index]))
        for row in raw_rows
    ]
    pairs = [(left, right) for left, right in pairs if left is not None and right is not None]
    if len(pairs) < 4:
        raise PipelineError('At least four complete numeric pairs are required.')
    left, right = zip(*pairs)
    test_function = stats.pearsonr if method == 'PEARSON' else stats.spearmanr
    try:
        test_result = test_function(left, right)
    except (ValueError, FloatingPointError) as exc:
        raise PipelineError('The selected columns do not support this correlation test.') from exc
    coefficient = float(test_result.statistic)
    p_value = float(test_result.pvalue)
    if not math.isfinite(coefficient) or not math.isfinite(p_value):
        raise PipelineError(
            'The selected columns have no usable variation for this correlation test.'
        )
    fisher_z = math.atanh(max(-0.999999, min(0.999999, coefficient)))
    margin = 1.96 / math.sqrt(len(pairs) - 3)
    confidence_interval = (
        math.tanh(fisher_z - margin),
        math.tanh(fisher_z + margin),
    )
    return {
        'type': 'correlation',
        'test': method,
        'test_label': 'Pearson correlation' if method == 'PEARSON' else 'Spearman rank correlation',
        'columns': [first, second],
        'n': len(pairs),
        'excluded_rows': len(raw_rows) - len(pairs),
        'statistic': coefficient,
        'p_value': p_value,
        'p_value_holm': p_value,
        'effect_name': 'correlation coefficient',
        'effect_size': coefficient,
        'effect_ci_95': confidence_interval,
        'assumptions': [
            'Pearson measures linear association; Spearman measures monotonic rank association.',
            'Correlation is not evidence of causation; inspect a scatterplot and consider confounding and outliers.',
            'The 95% interval uses a Fisher-z approximation.',
        ],
    }


def _cramers_v(table):
    row_count = len(table)
    column_count = len(table[0]) if row_count else 0
    sample_size = sum(sum(row) for row in table)
    if sample_size == 0 or min(row_count - 1, column_count - 1) <= 0:
        return None
    chi_square = stats.chi2_contingency(table, correction=False).statistic
    return math.sqrt(
        chi_square / (sample_size * min(row_count - 1, column_count - 1))
    )


def _categorical_association(raw_rows, headers, first, second):
    first_index, second_index = headers.index(first), headers.index(second)
    pairs = [
        (row[first_index].strip(), row[second_index].strip())
        for row in raw_rows
        if not _is_missing(row[first_index]) and not _is_missing(row[second_index])
    ]
    first_labels = sorted({left for left, _ in pairs}, key=str.casefold)
    second_labels = sorted({right for _, right in pairs}, key=str.casefold)
    if len(first_labels) < 2 or len(second_labels) < 2:
        raise PipelineError('Each selected categorical column needs at least two observed levels.')
    if len(first_labels) > MAX_CATEGORICAL_LEVELS or len(second_labels) > MAX_CATEGORICAL_LEVELS:
        raise PipelineError(
            f'Categorical association is limited to {MAX_CATEGORICAL_LEVELS} levels per column.'
        )
    first_positions = {label: index for index, label in enumerate(first_labels)}
    second_positions = {label: index for index, label in enumerate(second_labels)}
    table = [
        [0 for _ in second_labels]
        for _ in first_labels
    ]
    for left, right in pairs:
        table[first_positions[left]][second_positions[right]] += 1
    chi_result = stats.chi2_contingency(table, correction=False)
    small_expected = min(float(value) for value in chi_result.expected_freq.flat) < 5
    if len(first_labels) == 2 and len(second_labels) == 2 and small_expected:
        fisher_result = stats.fisher_exact(table, alternative='two-sided')
        test_label = 'Fisher exact test'
        statistic = float(fisher_result.statistic)
        p_value = float(fisher_result.pvalue)
    else:
        test_label = 'Pearson chi-square test'
        statistic = float(chi_result.statistic)
        p_value = float(chi_result.pvalue)
    effect_size = _cramers_v(table)

    rng = random.Random(RANDOM_SEED)
    bootstrap_values = []
    for _ in range(BOOTSTRAP_REPLICATES):
        sampled = [pairs[rng.randrange(len(pairs))] for _ in pairs]
        sampled_table = [
            [0 for _ in second_labels]
            for _ in first_labels
        ]
        for left, right in sampled:
            sampled_table[first_positions[left]][second_positions[right]] += 1
        try:
            value = _cramers_v(sampled_table)
        except ValueError:
            value = None
        if value is not None and math.isfinite(value):
            bootstrap_values.append(value)
    effect_interval = (
        (
            _quantile(bootstrap_values, 0.025),
            _quantile(bootstrap_values, 0.975),
        )
        if len(bootstrap_values) >= 20
        else None
    )
    assumptions = [
        'The chi-square approximation expects independent observations and adequate expected cell counts.',
        'Fisher’s exact test is used for sparse 2×2 tables.',
        'Cramér’s V describes association strength, not direction or causation; its interval is a percentile bootstrap.',
    ]
    return {
        'type': 'categorical_association',
        'test': 'FISHER' if test_label == 'Fisher exact test' else 'CHI_SQUARE',
        'test_label': test_label,
        'columns': [first, second],
        'n': len(pairs),
        'excluded_rows': len(raw_rows) - len(pairs),
        'statistic': statistic,
        'degrees_of_freedom': int(chi_result.dof),
        'p_value': p_value,
        'p_value_holm': p_value,
        'effect_name': 'Cramér’s V',
        'effect_size': effect_size,
        'effect_ci_95': effect_interval,
        'contingency_table': {
            'row_labels': first_labels,
            'column_labels': second_labels,
            'counts': table,
            'rows': [
                {'label': label, 'counts': table[index]}
                for index, label in enumerate(first_labels)
            ],
        },
        'assumptions': assumptions,
    }


def _rounded(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        return round(float(value), 6)
    return value


def _round_result(value):
    if isinstance(value, dict):
        return {key: _round_result(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_round_result(item) for item in value]
    if isinstance(value, tuple):
        return [_round_result(item) for item in value]
    return _rounded(value)


def _build_report(profile, result, manifest):
    lines = [
        '# Statistical Analysis Report',
        '',
        f"- Rows: {profile['rows']}",
        f"- Columns: {profile['cols']}",
        f"- Overall missingness: {profile['missingness_percent']}%",
        f"- Analysis: {result['test_label']}",
        '',
        '## Results',
    ]
    results = result.get('results', [result])
    for item in results:
        lines.extend([
            '',
            f"### {item.get('outcome') or 'Association'}",
            f"- Sample size: {item['n'] if 'n' in item else item['group_a']['n'] + item['group_b']['n']}",
            f"- Test statistic: {item['statistic']}",
            f"- Raw p-value: {item['p_value']}",
            f"- Holm-adjusted p-value: {item['p_value_holm']}",
            f"- Effect: {item['effect_name']} = {item['effect_size']}",
        ])
        if item.get('effect_ci_95'):
            lines.append(f"- 95% effect interval: {item['effect_ci_95']}")
        if item.get('difference_ci_95'):
            lines.append(
                f"- 95% confidence interval for the mean difference: {item['difference_ci_95']}"
            )
        if item.get('group_a'):
            lines.extend([
                f"- {item['group_a']['label']}: n={item['group_a']['n']}, "
                f"mean={item['group_a']['mean']}, median={item['group_a']['median']}",
                f"- {item['group_b']['label']}: n={item['group_b']['n']}, "
                f"mean={item['group_b']['mean']}, median={item['group_b']['median']}",
            ])
        lines.extend(['', 'Assumptions and cautions:'])
        lines.extend(f'- {assumption}' for assumption in item['assumptions'])
    lines.extend([
        '',
        '## Reproducibility',
        f"- Analysis engine: {manifest['engine_version']}",
        f"- Random seed: {manifest['random_seed']}",
        '- The original CSV is not included in this report or manifest.',
        '- Statistical significance does not establish practical importance or causation.',
    ])
    return '\n'.join(lines)


def run_statistical_analysis(
    uploaded_file,
    analysis_type,
    outcome_columns='',
    group_column='',
    test='WELCH',
    correlation_method='PEARSON',
    column_a='',
    column_b='',
):
    try:
        raw_headers, headers, _, raw_rows = _read_csv(uploaded_file)
    finally:
        close = getattr(uploaded_file, 'close', None)
        if callable(close):
            close()
    profile = _profile(raw_headers, headers, raw_rows)

    if analysis_type == 'GROUP_COMPARISON':
        result = _group_comparison(
            raw_headers,
            headers,
            raw_rows,
            outcome_columns,
            group_column,
            test,
            profile['dtypes'],
        )
        analysis_settings = {
            'type': analysis_type,
            'test': test,
            'outcome_columns': [item['outcome'] for item in result['results']],
            'group_column': result['group_column'],
        }
    elif analysis_type == 'CORRELATION':
        first, second = _resolve_columns(
            [column_a, column_b],
            raw_headers,
            headers,
        )
        dtypes = profile['dtypes']
        if dtypes[first] != 'number' or dtypes[second] != 'number':
            raise PipelineError('Correlation requires two numeric columns.')
        result = _correlation_result(
            raw_rows,
            headers,
            first,
            second,
            correlation_method,
        )
        analysis_settings = {
            'type': analysis_type,
            'test': correlation_method,
            'columns': [first, second],
        }
    elif analysis_type == 'CATEGORICAL_ASSOCIATION':
        first, second = _resolve_columns(
            [column_a, column_b],
            raw_headers,
            headers,
        )
        if first == second:
            raise PipelineError('Choose two different columns.')
        dtypes = profile['dtypes']
        if dtypes[first] != 'categorical' or dtypes[second] != 'categorical':
            raise PipelineError(
                'Categorical association requires two categorical columns.'
            )
        result = _categorical_association(raw_rows, headers, first, second)
        analysis_settings = {
            'type': analysis_type,
            'columns': [first, second],
        }
    else:
        raise PipelineError('Choose a supported statistical analysis.')

    result = _round_result(result)
    manifest = _manifest(profile, analysis_settings)
    report = _build_report(profile, result, manifest)
    return {
        'raw_profile': profile,
        'result': result,
        'report_markdown': report,
        'manifest': manifest,
    }
