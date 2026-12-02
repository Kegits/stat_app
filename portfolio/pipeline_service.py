import csv
import importlib
import importlib.util
import io
import math
import platform
import random
import re
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path


MAX_PIPELINE_FILE_BYTES = 3 * 1024 * 1024
MAX_PIPELINE_ROWS = 5000
MAX_PIPELINE_COLUMNS = 200
MAX_CV_FOLDS = 5
LARGE_DATASET_CV_ROWS = 1000
LARGE_DATASET_CV_FOLDS = 3
MAX_ABS_NUMERIC_VALUE = 1e75
MAX_PREVIEW_ROWS = 100
MAX_PREVIEW_COLUMNS = 40
MIN_LEAKAGE_SCREEN_ROWS = 10
MIN_LEAKAGE_SCREEN_COVERAGE = 0.8
NEAR_PERFECT_TARGET_CORRELATION = 0.9999
PIPELINE_ENGINE_VERSION = '1.0'
MISSING_VALUES = {'', 'na', 'n/a', 'null', 'none', 'nan'}
OUTPUT_CHOICES = ('charts', 'report', 'cleaned_preview')
RECIPE_DEFAULTS = {
    'impute_missing': True,
    'missing_indicators': True,
    'group_rare_categories': True,
    'scale_numeric': False,
    'log_transform': False,
    'clip_outliers': False,
    'derive_date_features': True,
    'engineer_interactions': True,
}


class PipelineError(ValueError):
    pass


def _is_missing(value):
    return not value or value.strip().casefold() in MISSING_VALUES


def _parse_number(value):
    if value is None:
        return None
    try:
        number = float(value.strip().replace(',', ''))
    except (AttributeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _parse_date(value):
    if not value:
        return None
    candidate = value.strip()
    try:
        return datetime.fromisoformat(candidate.replace('Z', '+00:00')).date()
    except ValueError:
        pass
    for pattern in ('%Y/%m/%d', '%m/%d/%Y', '%d/%m/%Y', '%Y-%m'):
        try:
            return datetime.strptime(candidate, pattern).date()
        except ValueError:
            continue
    return None


def _infer_type(values):
    observed = [value for value in values if not _is_missing(value)]
    if not observed:
        return 'unknown'
    numeric = [_parse_number(value) for value in observed]
    if sum(value is not None for value in numeric) / len(observed) >= 0.8:
        return 'number'
    dates = [_parse_date(value) for value in observed]
    if sum(value is not None for value in dates) / len(observed) >= 0.8:
        return 'date'
    return 'categorical'


def _quantile(values, fraction):
    ordered = sorted(values)
    if not ordered:
        return None
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _clean_column_names(headers):
    normalized = []
    mapping = []
    used = set()
    for index, header in enumerate(headers, start=1):
        original = header.strip()
        base = re.sub(r'[^a-zA-Z0-9]+', '_', original.casefold()).strip('_')
        if not base:
            base = f'column_{index}'
        if base[0].isdigit():
            base = f'column_{base}'
        base = base[:120]
        candidate = base
        suffix = 2
        while candidate in used:
            marker = f'_{suffix}'
            candidate = f'{base[:120 - len(marker)]}{marker}'
            suffix += 1
        used.add(candidate)
        normalized.append(candidate)
        mapping.append({'source': original, 'clean': candidate})
    return normalized, mapping


def _reserve_feature_name(base, used_names):
    candidate = base[:120]
    suffix = 2
    while candidate in used_names:
        marker = f'_{suffix}'
        candidate = f'{base[:120 - len(marker)]}{marker}'
        suffix += 1
    used_names.add(candidate)
    return candidate


def _read_csv(uploaded_file):
    filename = getattr(uploaded_file, 'name', '')
    if Path(filename).suffix.casefold() != '.csv':
        raise PipelineError('Upload a file with the .csv extension.')
    size = getattr(uploaded_file, 'size', None)
    if size is not None and size > MAX_PIPELINE_FILE_BYTES:
        raise PipelineError('CSV files must be 3 MB or smaller.')
    content = uploaded_file.read(MAX_PIPELINE_FILE_BYTES + 1)
    if len(content) > MAX_PIPELINE_FILE_BYTES:
        raise PipelineError('CSV files must be 3 MB or smaller.')
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise PipelineError('CSV files must use UTF-8 encoding.') from exc

    try:
        reader = csv.reader(io.StringIO(text, newline=''), strict=True)
        raw_headers = next(reader, None)
        if not raw_headers:
            raise PipelineError('The CSV must include a header row.')
        if len(raw_headers) > MAX_PIPELINE_COLUMNS:
            raise PipelineError('CSV files may contain at most 200 columns.')
        if any(len(header) > 120 for header in raw_headers):
            raise PipelineError('Column names must be 120 characters or fewer.')
        if len({header.strip().casefold() for header in raw_headers}) != len(raw_headers):
            raise PipelineError('Column names must be unique after trimming.')

        headers, column_mapping = _clean_column_names(raw_headers)
        raw_rows = []
        for row in reader:
            if not row:
                continue
            if len(row) != len(raw_headers):
                raise PipelineError('Every data row must match the header column count.')
            raw_rows.append(row)
            if len(raw_rows) > MAX_PIPELINE_ROWS:
                raise PipelineError('CSV files may contain at most 5,000 data rows.')
    except csv.Error as exc:
        raise PipelineError('The CSV file is malformed.') from exc
    if not raw_rows:
        raise PipelineError('The CSV must contain at least one data row.')
    return raw_headers, headers, column_mapping, raw_rows


def _resolve_target(target_column, raw_headers, headers):
    requested = (target_column or '').strip()
    if requested:
        matches = [
            clean
            for raw, clean in zip(raw_headers, headers)
            if requested.casefold() in (raw.strip().casefold(), clean.casefold())
        ]
        if not matches:
            raise PipelineError(
                f'Target column "{requested}" was not found. Use a source or cleaned column name.'
            )
        return matches[0]
    conventional_names = (
        'target',
        'label',
        'outcome',
        'response',
        'y',
        'class',
        'potability',
        'survived',
        'churn',
        'is_fraud',
        'fraud',
        'default',
        'diagnosis',
        'quality',
        'sale_price',
    )
    return next((name for name in conventional_names if name in headers), '')


def _resolve_column_name(column, raw_headers, headers, label):
    requested = (column or '').strip()
    if not requested:
        raise PipelineError(f'Choose a column for {label}.')
    matches = [
        clean
        for raw, clean in zip(raw_headers, headers)
        if requested.casefold() in (raw.strip().casefold(), clean.casefold())
    ]
    if not matches:
        raise PipelineError(
            f'{label.capitalize()} column "{requested}" was not found. '
            'Use a source or cleaned column name.'
        )
    return matches[0]


def _resolve_time_column(time_column, raw_headers, headers):
    return _resolve_column_name(
        time_column,
        raw_headers,
        headers,
        'time-ordered validation',
    )


def _profile(raw_headers, headers, raw_rows):
    column_values = {
        clean: [row[index] for row in raw_rows]
        for index, clean in enumerate(headers)
    }
    dtypes = {
        name: _infer_type(values)
        for name, values in column_values.items()
    }
    for name, values in column_values.items():
        if dtypes[name] != 'number':
            continue
        if any(
            abs(number) > MAX_ABS_NUMERIC_VALUE
            for value in values
            if (number := _parse_number(value)) is not None
        ):
            raise PipelineError(
                f'Numeric values in "{name}" exceed the supported magnitude of 1e75.'
            )
    missingness = {
        name: {
            'count': sum(_is_missing(value) for value in values),
            'percentage': round(
                sum(_is_missing(value) for value in values) / len(raw_rows) * 100,
                2,
            ),
        }
        for name, values in column_values.items()
    }
    numeric_summary = {}
    categorical_summary = {}
    date_summary = {}
    coercion_failures = {}
    for name, values in column_values.items():
        if dtypes[name] == 'number':
            numbers = [
                number for value in values
                if (number := _parse_number(value)) is not None
            ]
            if numbers:
                numeric_summary[name] = {
                    'count': len(numbers),
                    'min': round(min(numbers), 6),
                    'q1': round(_quantile(numbers, 0.25), 6),
                    'median': round(_quantile(numbers, 0.5), 6),
                    'mean': round(statistics.mean(numbers), 6),
                    'standard_deviation': round(statistics.pstdev(numbers), 6),
                    'q3': round(_quantile(numbers, 0.75), 6),
                    'p95': round(_quantile(numbers, 0.95), 6),
                    'p99': round(_quantile(numbers, 0.99), 6),
                    'max': round(max(numbers), 6),
                }
            coercion_failures[name] = sum(
                not _is_missing(value) and _parse_number(value) is None
                for value in values
            )
        elif dtypes[name] == 'categorical':
            observed = [value.strip() for value in values if not _is_missing(value)]
            counts = Counter(observed)
            categorical_summary[name] = {
                'unique_count': len(counts),
                'most_frequent_count': counts.most_common(1)[0][1] if counts else 0,
                'most_frequent_percentage': round(
                    counts.most_common(1)[0][1] / len(observed) * 100,
                    2,
                ) if observed else 0,
            }
        elif dtypes[name] == 'date':
            dates = [
                parsed for value in values
                if (parsed := _parse_date(value)) is not None
            ]
            if dates:
                date_summary[name] = {
                    'count': len(dates),
                    'earliest': min(dates).isoformat(),
                    'latest': max(dates).isoformat(),
                }
            coercion_failures[name] = sum(
                not _is_missing(value) and _parse_date(value) is None
                for value in values
            )
    duplicate_rows = len(raw_rows) - len({tuple(row) for row in raw_rows})
    identifier_candidates = []
    for name, values in column_values.items():
        observed = [value.strip() for value in values if not _is_missing(value)]
        if len(observed) >= 10:
            unique_count = len(set(observed))
            unique_percentage = unique_count / len(observed) * 100
            if unique_percentage >= 90:
                identifier_candidates.append({
                    'column': name,
                    'unique_count': unique_count,
                    'unique_percentage': round(unique_percentage, 2),
                })
    missing_patterns = Counter(
        tuple(
            headers[index]
            for index, value in enumerate(row)
            if _is_missing(value)
        )
        for row in raw_rows
    )
    missingness_patterns = [
        {
            'missing_columns': list(pattern),
            'rows': count,
            'percentage': round(count / len(raw_rows) * 100, 2),
        }
        for pattern, count in missing_patterns.most_common(10)
        if pattern
    ]
    outlier_flags = {}
    flagged_rows = set()
    for name, values in column_values.items():
        if dtypes[name] != 'number':
            continue
        numeric = [
            (index, _parse_number(value))
            for index, value in enumerate(values)
            if not _is_missing(value)
        ]
        numbers = [value for _, value in numeric if value is not None]
        if len(numbers) < 4:
            continue
        q1 = _quantile(numbers, 0.25)
        q3 = _quantile(numbers, 0.75)
        spread = q3 - q1
        lower = q1 - 1.5 * spread
        upper = q3 + 1.5 * spread
        indices = {
            index
            for index, value in numeric
            if value is not None and (value < lower or value > upper)
        }
        flagged_rows.update(indices)
        outlier_flags[name] = {
            'count': len(indices),
            'percentage': round(len(indices) / len(raw_rows) * 100, 2),
            'lower_fence': round(lower, 6),
            'upper_fence': round(upper, 6),
        }
    missing_cells = sum(item['count'] for item in missingness.values())
    return {
        'rows': len(raw_rows),
        'cols': len(headers),
        'columns': headers,
        'column_mapping': [
            {'source': raw.strip(), 'clean': clean}
            for raw, clean in zip(raw_headers, headers)
        ],
        'missingness_percent': round(
            missing_cells / (len(raw_rows) * len(headers)) * 100,
            2,
        ),
        'missingness_by_column': missingness,
        'dtypes': dtypes,
        'numeric_summary': numeric_summary,
        'categorical_summary': categorical_summary,
        'date_summary': date_summary,
        'coercion_failures': coercion_failures,
        'duplicate_rows': duplicate_rows,
        'identifier_candidates': identifier_candidates,
        'missingness_pattern_count': sum(bool(pattern) for pattern in missing_patterns),
        'common_missingness_patterns': missingness_patterns,
        'outlier_flags': outlier_flags,
        'rows_with_outliers': len(flagged_rows),
    }


def _pearson_correlation(left, right):
    pairs = [
        (x, y)
        for x_value, y_value in zip(left, right)
        if (x := _parse_number(x_value)) is not None
        and (y := _parse_number(y_value)) is not None
    ]
    if len(pairs) < 3:
        return None
    x_mean = statistics.mean(x for x, _ in pairs)
    y_mean = statistics.mean(y for _, y in pairs)
    centered_x = [x - x_mean for x, _ in pairs]
    centered_y = [y - y_mean for _, y in pairs]
    sum_x_squared = sum(value * value for value in centered_x)
    sum_y_squared = sum(value * value for value in centered_y)
    denominator = math.sqrt(sum_x_squared * sum_y_squared)
    if not denominator:
        return None
    covariance = sum(x * y for x, y in zip(centered_x, centered_y))
    return round(max(-1.0, min(1.0, covariance / denominator)), 4)


def _target_leakage_screen(profile, raw_rows, headers, target, problem_type):
    if not target or problem_type == 'UNSUPERVISED':
        return {'status': 'not_applicable', 'candidates': []}

    target_index = headers.index(target)
    labeled_rows = [
        row for row in raw_rows
        if not _is_missing(row[target_index])
    ]
    minimum_rows = max(
        MIN_LEAKAGE_SCREEN_ROWS,
        math.ceil(len(labeled_rows) * MIN_LEAKAGE_SCREEN_COVERAGE),
    )
    candidates = []

    for feature_index, feature in enumerate(headers):
        if feature == target:
            continue
        pairs = [
            (row[feature_index], row[target_index])
            for row in labeled_rows
            if not _is_missing(row[feature_index])
        ]
        numeric_pair = (
            profile['dtypes'].get(feature) == 'number'
            and profile['dtypes'].get(target) == 'number'
        )
        numeric_values = [
            (feature_value, target_value)
            for feature_value, target_value in pairs
            if (feature_number := _parse_number(feature_value)) is not None
            and (target_number := _parse_number(target_value)) is not None
        ] if numeric_pair else []
        usable_rows = len(numeric_values) if numeric_pair else len(pairs)
        if usable_rows < minimum_rows:
            continue

        target_coverage = round(usable_rows / len(labeled_rows) * 100, 2)
        exact_matches = 0
        for feature_value, target_value in pairs:
            if numeric_pair:
                feature_number = _parse_number(feature_value)
                target_number = _parse_number(target_value)
                exact_matches += (
                    feature_number is not None
                    and target_number is not None
                    and feature_number == target_number
                )
            else:
                exact_matches += feature_value.strip() == target_value.strip()

        if exact_matches == len(pairs):
            candidates.append({
                'feature': feature,
                'signal': 'exact_target_copy',
                'overlap_rows': len(pairs),
                'target_coverage_percentage': target_coverage,
            })
        elif numeric_pair:
            correlation = _pearson_correlation(
                [feature_value for feature_value, _ in numeric_values],
                [target_value for _, target_value in numeric_values],
            )
            if (
                correlation is not None
                and abs(correlation) >= NEAR_PERFECT_TARGET_CORRELATION
            ):
                candidates.append({
                    'feature': feature,
                    'signal': 'near_perfect_numeric_association',
                    'overlap_rows': usable_rows,
                    'target_coverage_percentage': target_coverage,
                    'correlation': correlation,
                })

    candidates.sort(
        key=lambda item: (
            item['signal'] != 'exact_target_copy',
            -item['overlap_rows'],
            item['feature'],
        )
    )
    return {
        'status': 'review' if candidates else 'no_obvious_signals',
        'candidates': candidates[:20],
    }


def _build_eda_summary(profile, raw_rows, headers, target, problem_type):
    alerts = []
    if profile['rows'] < 30:
        alerts.append('Small sample: fewer than 30 rows can make estimates and validation unstable.')
    if profile['duplicate_rows']:
        alerts.append(f"{profile['duplicate_rows']} duplicate rows were found.")
    for name, detail in profile['missingness_by_column'].items():
        if detail['percentage'] >= 40:
            alerts.append(f'"{name}" is at least 40% missing.')
    for name, detail in profile['categorical_summary'].items():
        if detail['unique_count'] == 1:
            alerts.append(f'"{name}" is constant and carries no variation.')
        elif detail['unique_count'] > max(20, math.sqrt(profile['rows']) * 2):
            alerts.append(f'"{name}" has high cardinality and may need specialized encoding.')
    for candidate in profile.get('identifier_candidates', []):
        alerts.append(
            f'"{candidate["column"]}" has {candidate["unique_percentage"]}% unique '
            'observed values and may be an identifier; confirm its meaning before modeling.'
        )
    for name, detail in profile['numeric_summary'].items():
        if detail['min'] == detail['max']:
            alerts.append(f'"{name}" is constant and carries no variation.')
    if target and problem_type == 'CLASSIFICATION':
        target_index = headers.index(target)
        values = [
            row[target_index].strip()
            for row in raw_rows
            if not _is_missing(row[target_index])
        ]
        counts = Counter(values)
        if counts:
            largest_class_share = max(counts.values()) / len(values)
            if largest_class_share >= 0.8:
                alerts.append(
                    'The target is imbalanced: one class makes up at least 80% of labeled rows.'
                )
            target_summary = {
                'kind': 'classification',
                'labeled_rows': len(values),
                'class_count': len(counts),
                'largest_class_percentage': round(largest_class_share * 100, 2),
            }
        else:
            target_summary = {'kind': 'classification', 'labeled_rows': 0, 'class_count': 0}
    elif target:
        target_summary = {
            'kind': 'regression',
            'labeled_rows': profile['rows'] - profile['missingness_by_column'][target]['count'],
            'distribution': profile['numeric_summary'].get(target, {}),
        }
    else:
        target_summary = {'kind': 'unsupervised', 'labeled_rows': profile['rows']}

    numeric_columns = [
        name for name, dtype in profile['dtypes'].items()
        if dtype == 'number'
    ][:20]
    column_values = {
        name: [row[headers.index(name)] for row in raw_rows]
        for name in numeric_columns
    }
    correlations = []
    for left_index, left in enumerate(numeric_columns):
        for right in numeric_columns[left_index + 1:]:
            correlation = _pearson_correlation(
                column_values[left],
                column_values[right],
            )
            if correlation is not None:
                correlations.append({
                    'left': left,
                    'right': right,
                    'correlation': correlation,
                })
    correlations.sort(key=lambda item: abs(item['correlation']), reverse=True)

    for name, count in profile['coercion_failures'].items():
        if count:
            alerts.append(f'"{name}" has {count} non-empty value(s) that could not be parsed.')

    return {
        'quality_alerts': alerts[:20],
        'target_summary': target_summary,
        'target_leakage_screen': _target_leakage_screen(
            profile,
            raw_rows,
            headers,
            target,
            problem_type,
        ),
        'top_correlations': correlations[:10],
    }


def _mode(values):
    observed = [value for value in values if value is not None]
    if not observed:
        return '__MISSING__'
    counts = Counter(observed)
    return max(counts, key=counts.get)


def _variance(values):
    clean = [value for value in values if isinstance(value, (int, float))]
    return statistics.pvariance(clean) if len(clean) > 1 else 0.0


def _clean_rows(headers, raw_rows, dtypes, target, recipe):
    cleaned = []
    used_names = set(headers)
    for raw_row in raw_rows:
        row = {}
        for name, value in zip(headers, raw_row):
            if _is_missing(value):
                row[name] = None
            elif dtypes[name] == 'number':
                row[name] = _parse_number(value)
            elif dtypes[name] == 'date':
                row[name] = _parse_date(value)
            else:
                row[name] = value.strip()
        cleaned.append(row)

    feature_columns = [name for name in headers if name != target]
    missing_count_feature = None
    if recipe['missing_indicators']:
        missing_count_feature = _reserve_feature_name(
            'missing_value_count',
            used_names,
        )
        for row in cleaned:
            row[missing_count_feature] = sum(
                row[name] is None for name in feature_columns
            )

    imputed_columns = {}
    if recipe['impute_missing']:
        for name in feature_columns:
            missing_count = sum(row[name] is None for row in cleaned)
            if not missing_count:
                continue
            strategy = 'median' if dtypes[name] == 'number' else 'mode'
            replacement = (
                statistics.median(
                    row[name]
                    for row in cleaned
                    if isinstance(row[name], (int, float))
                )
                if strategy == 'median'
                and any(isinstance(row[name], (int, float)) for row in cleaned)
                else _mode([row[name] for row in cleaned])
            )
            for row in cleaned:
                if row[name] is None:
                    row[name] = replacement
            imputed_columns[name] = {
                'strategy': strategy,
                'count': missing_count,
            }

    rare_groups = {}
    if recipe['group_rare_categories']:
        threshold = max(2, math.ceil(len(cleaned) * 0.01))
        for name in feature_columns:
            if dtypes[name] != 'categorical':
                continue
            counts = Counter(row[name] for row in cleaned if row[name] is not None)
            rare_values = {
                value for value, count in counts.items() if count < threshold
            }
            if rare_values:
                for row in cleaned:
                    if row[name] in rare_values:
                        row[name] = '__RARE__'
                rare_groups[name] = {
                    'category_count': len(rare_values),
                    'minimum_frequency': threshold,
                }

    clipped_columns = {}
    scaled_columns = {}
    logged_columns = []
    numeric_features = [name for name in feature_columns if dtypes[name] == 'number']
    for name in numeric_features:
        values = [
            row[name] for row in cleaned
            if isinstance(row[name], (int, float)) and math.isfinite(row[name])
        ]
        if not values:
            continue
        if recipe['clip_outliers'] and len(values) >= 4:
            q1 = _quantile(values, 0.25)
            q3 = _quantile(values, 0.75)
            spread = q3 - q1
            lower = q1 - 1.5 * spread
            upper = q3 + 1.5 * spread
            count = 0
            for row in cleaned:
                value = row[name]
                if not isinstance(value, (int, float)):
                    continue
                clipped = min(max(value, lower), upper)
                count += clipped != value
                row[name] = clipped
            if count:
                clipped_columns[name] = {
                    'count': count,
                    'lower': round(lower, 6),
                    'upper': round(upper, 6),
                }
            values = [row[name] for row in cleaned if isinstance(row[name], (int, float))]
        if recipe['log_transform']:
            if all(value >= 0 for value in values):
                for row in cleaned:
                    if isinstance(row[name], (int, float)):
                        row[name] = math.log1p(row[name])
                logged_columns.append(name)
                values = [row[name] for row in cleaned if isinstance(row[name], (int, float))]
        if recipe['scale_numeric']:
            mean = statistics.mean(values)
            standard_deviation = statistics.pstdev(values)
            if standard_deviation:
                for row in cleaned:
                    if isinstance(row[name], (int, float)):
                        row[name] = (row[name] - mean) / standard_deviation
                scaled_columns[name] = {
                    'mean': round(mean, 6),
                    'standard_deviation': round(standard_deviation, 6),
                }

    date_features = []
    if recipe['derive_date_features']:
        for name in feature_columns:
            if dtypes[name] != 'date':
                continue
            for suffix in ('year', 'month', 'day', 'weekday'):
                derived_name = _reserve_feature_name(
                    f'{name}_{suffix}',
                    used_names,
                )
                for row in cleaned:
                    value = row[name]
                    if not isinstance(value, date):
                        row[derived_name] = None
                    elif suffix == 'weekday':
                        row[derived_name] = value.weekday()
                    else:
                        row[derived_name] = getattr(value, suffix)
                date_features.append(derived_name)

    interaction_features = []
    if recipe['engineer_interactions']:
        ranked_numeric = sorted(
            (name for name in numeric_features if name in cleaned[0]),
            key=lambda name: _variance([row.get(name) for row in cleaned]),
            reverse=True,
        )[:4]
        for left_index, left in enumerate(ranked_numeric):
            for right in ranked_numeric[left_index + 1:]:
                product_name = _reserve_feature_name(
                    f'interaction_{left}_{right}',
                    used_names,
                )
                ratio_name = _reserve_feature_name(
                    f'ratio_{left}_{right}',
                    used_names,
                )
                for row in cleaned:
                    first = row.get(left)
                    second = row.get(right)
                    if isinstance(first, (int, float)) and isinstance(second, (int, float)):
                        row[product_name] = first * second
                        row[ratio_name] = first / second if abs(second) > 1e-12 else None
                    else:
                        row[product_name] = None
                        row[ratio_name] = None
                interaction_features.extend([product_name, ratio_name])

    numeric_features = list(dict.fromkeys(
        numeric_features
        + date_features
        + interaction_features
        + ([missing_count_feature] if missing_count_feature else [])
    ))
    categorical_features = [
        name for name in feature_columns if dtypes[name] == 'categorical'
    ]
    return cleaned, {
        'steps': dict(recipe),
        'imputed_columns': imputed_columns,
        'rare_category_groups': rare_groups,
        'clipped_columns': clipped_columns,
        'scaled_columns': scaled_columns,
        'log_transformed_columns': logged_columns,
        'date_features': date_features,
        'interaction_features': interaction_features,
        'target_excluded_from_feature_engineering': target or None,
    }, numeric_features, categorical_features


def _build_model_rows(
    headers,
    raw_rows,
    dtypes,
    target,
    recipe,
    time_column='',
    group_column='',
):
    used_names = set(headers)
    date_fields = {}
    numeric_features = [
        name for name in headers
        if name not in {target, group_column} and dtypes[name] == 'number'
    ]
    categorical_features = [
        name for name in headers
        if name not in {target, group_column} and dtypes[name] == 'categorical'
    ]
    if recipe['derive_date_features']:
        for name in headers:
            if name in {target, group_column} or dtypes[name] != 'date':
                continue
            date_fields[name] = [
                _reserve_feature_name(f'{name}_{part}', used_names)
                for part in ('year', 'month', 'day', 'weekday')
            ]
            numeric_features.extend(date_fields[name])
    else:
        for name in headers:
            if name not in {target, group_column} and dtypes[name] == 'date':
                numeric_features.append(name)

    missing_count_name = None
    if recipe['missing_indicators']:
        missing_count_name = _reserve_feature_name('missing_value_count', used_names)
        numeric_features.append(missing_count_name)

    rows = []
    time_index = headers.index(time_column) if time_column else None
    group_index = headers.index(group_column) if group_column else None
    for raw_row in raw_rows:
        row = {}
        missing_count = 0
        if time_index is not None:
            row['__time'] = _parse_date(raw_row[time_index])
        if group_index is not None:
            group_value = raw_row[group_index]
            row['__group'] = (
                None
                if _is_missing(group_value)
                else group_value.strip()
            )
        for name, value in zip(headers, raw_row):
            if name == target:
                continue
            if _is_missing(value):
                row[name] = None
                missing_count += 1
            elif dtypes[name] == 'number':
                parsed_number = _parse_number(value)
                row[name] = parsed_number
                missing_count += parsed_number is None
            elif dtypes[name] == 'date':
                parsed = _parse_date(value)
                missing_count += parsed is None
                if recipe['derive_date_features']:
                    for part, feature_name in zip(
                        ('year', 'month', 'day', 'weekday'),
                        date_fields.get(name, []),
                    ):
                        row[feature_name] = (
                            getattr(parsed, part)
                            if parsed and part != 'weekday'
                            else parsed.weekday()
                            if parsed and part == 'weekday'
                            else None
                        )
                else:
                    row[name] = parsed.toordinal() if parsed else None
            else:
                row[name] = value.strip()
        if missing_count_name:
            row[missing_count_name] = missing_count

        if target:
            value = raw_row[headers.index(target)]
            if _is_missing(value):
                row['__target'] = None
            elif dtypes[target] == 'number':
                row['__target'] = _parse_number(value)
            elif dtypes[target] == 'date':
                parsed_target = _parse_date(value)
                row['__target'] = parsed_target.isoformat() if parsed_target else None
            else:
                row['__target'] = value.strip()
        rows.append(row)
    return rows, numeric_features, categorical_features


def _prepare_model_split(train_rows, test_rows, numeric_features, categorical_features, recipe):
    numeric_features = list(numeric_features)
    categorical_features = list(categorical_features)

    for feature in categorical_features:
        training_values = [
            row.get(feature) for row in train_rows
            if row.get(feature) is not None
        ]
        if recipe['group_rare_categories'] and training_values:
            counts = Counter(training_values)
            threshold = max(2, math.ceil(len(train_rows) * 0.01))
            rare_values = {
                value for value, count in counts.items()
                if count < threshold
            }
            if rare_values:
                for row in train_rows + test_rows:
                    if row.get(feature) in rare_values:
                        row[feature] = '__RARE__'
        if recipe['impute_missing']:
            replacement = _mode([row.get(feature) for row in train_rows])
            for row in train_rows + test_rows:
                if row.get(feature) is None:
                    row[feature] = replacement

    for feature in numeric_features:
        training_values = [
            row.get(feature) for row in train_rows
            if isinstance(row.get(feature), (int, float))
            and math.isfinite(row[feature])
        ]
        if not training_values:
            continue
        if recipe['clip_outliers'] and len(training_values) >= 4:
            q1 = _quantile(training_values, 0.25)
            q3 = _quantile(training_values, 0.75)
            spread = q3 - q1
            lower = q1 - 1.5 * spread
            upper = q3 + 1.5 * spread
            for row in train_rows + test_rows:
                value = row.get(feature)
                if isinstance(value, (int, float)):
                    row[feature] = min(max(value, lower), upper)
            training_values = [
                row[feature] for row in train_rows
                if isinstance(row.get(feature), (int, float))
            ]
        if recipe['impute_missing']:
            replacement = statistics.median(training_values)
            for row in train_rows + test_rows:
                if row.get(feature) is None:
                    row[feature] = replacement
        if recipe['log_transform'] and all(value >= 0 for value in training_values):
            for row in train_rows + test_rows:
                value = row.get(feature)
                if isinstance(value, (int, float)):
                    row[feature] = math.log1p(max(value, 0))
        if recipe['scale_numeric']:
            fitted_values = [
                row[feature] for row in train_rows
                if isinstance(row.get(feature), (int, float))
            ]
            if fitted_values:
                mean = statistics.mean(fitted_values)
                standard_deviation = statistics.pstdev(fitted_values)
                if standard_deviation:
                    for row in train_rows + test_rows:
                        value = row.get(feature)
                        if isinstance(value, (int, float)):
                            row[feature] = (value - mean) / standard_deviation

    if recipe['engineer_interactions']:
        ranked_numeric = sorted(
            numeric_features,
            key=lambda feature: _variance([row.get(feature) for row in train_rows]),
            reverse=True,
        )[:4]
        used_names = set(numeric_features) | set(categorical_features)
        for left_index, left in enumerate(ranked_numeric):
            for right in ranked_numeric[left_index + 1:]:
                product_name = _reserve_feature_name(
                    f'interaction_{left}_{right}',
                    used_names,
                )
                ratio_name = _reserve_feature_name(
                    f'ratio_{left}_{right}',
                    used_names,
                )
                for row in train_rows + test_rows:
                    first = row.get(left)
                    second = row.get(right)
                    if isinstance(first, (int, float)) and isinstance(second, (int, float)):
                        row[product_name] = first * second
                        row[ratio_name] = first / second if abs(second) > 1e-12 else None
                    else:
                        row[product_name] = None
                        row[ratio_name] = None
                numeric_features.extend([product_name, ratio_name])

    return train_rows, test_rows, numeric_features, categorical_features


def _target_type(target, dtype, rows, requested='AUTO'):
    if requested not in {'AUTO', 'REGRESSION', 'CLASSIFICATION', 'UNSUPERVISED'}:
        raise PipelineError('Choose a supported modeling problem type.')
    if requested == 'UNSUPERVISED':
        if target:
            raise PipelineError('Clear the target column for an unsupervised analysis.')
        return 'UNSUPERVISED'
    if not target:
        if requested != 'AUTO':
            raise PipelineError('Choose a target column for supervised modeling.')
        return 'UNSUPERVISED'
    values = [row[target] for row in rows if row.get(target) is not None]
    if not values:
        raise PipelineError('The target column contains no usable values.')
    if requested == 'REGRESSION':
        if dtype != 'number':
            raise PipelineError('Regression requires a numeric target column.')
        return 'REGRESSION'
    if requested == 'CLASSIFICATION':
        return 'CLASSIFICATION'
    distinct_count = len(set(values))
    threshold = max(10, math.ceil(math.sqrt(len(values))))
    if dtype == 'number' and distinct_count > threshold:
        return 'REGRESSION'
    return 'CLASSIFICATION'


def _split_indices(count, labels=None):
    if count < 5:
        return [], []
    if labels is not None and len(labels) == count:
        groups = defaultdict(list)
        for index, label in enumerate(labels):
            groups[label].append(index)
        rng = random.Random(42)
        train_indices = []
        test_indices = []
        for indices in groups.values():
            rng.shuffle(indices)
            test_count = (
                min(max(1, math.ceil(len(indices) * 0.2)), len(indices) - 1)
                if len(indices) > 1
                else 0
            )
            test_indices.extend(indices[:test_count])
            train_indices.extend(indices[test_count:])
        if test_indices and train_indices:
            return train_indices, test_indices
    indices = list(range(count))
    random.Random(42).shuffle(indices)
    test_count = max(1, math.ceil(count * 0.2))
    return indices[test_count:], indices[:test_count]


def _group_ordered_split_indices(rows):
    groups = defaultdict(list)
    for index, row in enumerate(rows):
        group = row.get('__group')
        if group is None:
            return [], []
        groups[group].append(index)
    if len(groups) < 2:
        return [], []

    ordered_groups = sorted(groups, key=str)
    random.Random(42).shuffle(ordered_groups)
    target_test_rows = max(1, math.ceil(len(rows) * 0.2))
    test_indices = []
    train_indices = []
    for group in ordered_groups[:-1]:
        if len(test_indices) < target_test_rows:
            test_indices.extend(groups[group])
        else:
            train_indices.extend(groups[group])
    train_indices.extend(groups[ordered_groups[-1]])
    if not test_indices or not train_indices:
        return [], []
    return train_indices, test_indices


def _time_ordered_split_indices(rows):
    if len(rows) < 5:
        return [], []

    times = [row.get('__time') for row in rows]
    if any(not isinstance(value, date) for value in times):
        return [], []

    desired_test_rows = max(1, math.ceil(len(rows) * 0.2))
    boundaries = [
        index for index in range(4, len(rows))
        if times[index - 1] < times[index]
    ]
    if not boundaries:
        return [], []
    split_index = min(
        boundaries,
        key=lambda index: abs((len(rows) - index) - desired_test_rows),
    )
    return list(range(split_index)), list(range(split_index, len(rows)))


def _regression_metrics(actual, predicted):
    errors = [prediction - truth for truth, prediction in zip(actual, predicted)]
    mae = statistics.mean(abs(error) for error in errors)
    rmse = math.sqrt(statistics.mean(error * error for error in errors))
    mean_actual = statistics.mean(actual)
    total = sum((value - mean_actual) ** 2 for value in actual)
    residual = sum(error * error for error in errors)
    r_squared = 1 - residual / total if total else 0.0
    return {
        'mae': round(float(mae), 6),
        'rmse': round(float(rmse), 6),
        'r2': round(float(r_squared), 6),
    }


def _class_metrics(actual, predicted):
    if not actual:
        return {'accuracy': 0.0, 'balanced_accuracy': 0.0}
    accuracy = sum(a == p for a, p in zip(actual, predicted)) / len(actual)
    recalls = []
    f1_scores = []
    for label in set(actual):
        support = sum(value == label for value in actual)
        true_positive = sum(
            truth == label and prediction == label
            for truth, prediction in zip(actual, predicted)
        )
        recall = true_positive / support if support else 0.0
        predicted_count = sum(value == label for value in predicted)
        precision = true_positive / predicted_count if predicted_count else 0.0
        recalls.append(recall)
        f1_scores.append(
            2 * precision * recall / (precision + recall)
            if precision + recall
            else 0.0
        )
    return {
        'accuracy': round(float(accuracy), 6),
        'balanced_accuracy': round(float(statistics.mean(recalls)), 6),
        'macro_f1': round(float(statistics.mean(f1_scores)), 6),
    }


def _bootstrap_holdout_intervals(problem_type, actual, predicted):
    if len(actual) < 20:
        return {
            'available': False,
            'note': 'At least 20 holdout rows are required for an approximate interval.',
            'metrics': {},
        }

    rng = random.Random(42)
    sample_count = len(actual)
    metric_values = defaultdict(list)
    if problem_type == 'CLASSIFICATION':
        class_indices = defaultdict(list)
        for index, label in enumerate(actual):
            class_indices[label].append(index)
        if len(class_indices) < 2:
            return {
                'available': False,
                'note': 'At least two observed holdout classes are required.',
                'metrics': {},
            }
    for _ in range(300):
        if problem_type == 'REGRESSION':
            indices = [rng.randrange(sample_count) for _ in range(sample_count)]
        else:
            indices = [
                rng.choice(class_indices[label])
                for label in sorted(class_indices, key=str)
                for _ in class_indices[label]
            ]
        sample_actual = [actual[index] for index in indices]
        sample_predicted = [predicted[index] for index in indices]
        metrics = (
            _regression_metrics(sample_actual, sample_predicted)
            if problem_type == 'REGRESSION'
            else _class_metrics(sample_actual, sample_predicted)
        )
        selected_metrics = (
            ('rmse', 'mae')
            if problem_type == 'REGRESSION'
            else ('balanced_accuracy',)
        )
        for metric in selected_metrics:
            metric_values[metric].append(metrics[metric])
    return {
        'available': True,
        'method': '300-replicate paired-row percentile bootstrap; classification resampled within class',
        'note': (
            'Intervals describe holdout sampling uncertainty only; they do not '
            'account for training, model-selection, or distribution-shift uncertainty.'
        ),
        'metrics': {
            metric: {
                'lower': round(_quantile(values, 0.025), 6),
                'upper': round(_quantile(values, 0.975), 6),
            }
            for metric, values in metric_values.items()
        },
    }


def _classification_probability_metrics(actual, classes, probabilities):
    class_indices = {label: index for index, label in enumerate(classes)}
    if (
        not actual
        or len(probabilities) == 0
        or any(label not in class_indices for label in actual)
    ):
        return {}

    positive_label = classes[-1] if len(classes) == 2 else None
    positive_scores = []
    positive_actual = []
    losses = []
    brier_scores = []
    for truth, row in zip(actual, probabilities):
        truth_index = class_indices[truth]
        probability = min(1 - 1e-15, max(1e-15, float(row[truth_index])))
        losses.append(-math.log(probability))
        if positive_label is not None:
            positive_probability = float(row[class_indices[positive_label]])
            positive_scores.append(positive_probability)
            positive_actual.append(truth == positive_label)
            brier_scores.append(
                (positive_probability - float(truth == positive_label)) ** 2
            )

    metrics = {'log_loss': round(statistics.mean(losses), 6)}
    if positive_label is not None:
        positive = [
            score for score, actual_is_positive
            in zip(positive_scores, positive_actual)
            if actual_is_positive
        ]
        negative = [
            score for score, actual_is_positive
            in zip(positive_scores, positive_actual)
            if not actual_is_positive
        ]
        if positive and negative:
            wins = sum(
                1.0 if positive_score > negative_score
                else 0.5 if positive_score == negative_score
                else 0.0
                for positive_score in positive
                for negative_score in negative
            )
            metrics['roc_auc'] = round(wins / (len(positive) * len(negative)), 6)
            metrics['brier_score'] = round(statistics.mean(brier_scores), 6)
    return metrics


def _fit_linear(train_rows, feature):
    pairs = [
        (row[feature], row['__target'])
        for row in train_rows
        if isinstance(row.get(feature), (int, float))
    ]
    if not pairs:
        return 0.0, statistics.mean(row['__target'] for row in train_rows)
    mean_x = statistics.mean(pair[0] for pair in pairs)
    mean_y = statistics.mean(pair[1] for pair in pairs)
    variance = sum((x - mean_x) ** 2 for x, _ in pairs)
    slope = (
        sum((x - mean_x) * (y - mean_y) for x, y in pairs) / variance
        if variance
        else 0.0
    )
    return slope, mean_y - slope * mean_x


def _bucket_numeric(value, thresholds):
    if not isinstance(value, (int, float)):
        return '__MISSING__'
    return sum(value > threshold for threshold in thresholds)


def _classification_feature(train_rows, test_rows, feature, numeric):
    if numeric:
        values = [row[feature] for row in train_rows if isinstance(row.get(feature), (int, float))]
        thresholds = sorted({
            _quantile(values, fraction)
            for fraction in (0.25, 0.5, 0.75)
        }) if values else []
        key_for = lambda row: _bucket_numeric(row.get(feature), thresholds)
    else:
        key_for = lambda row: row.get(feature) if row.get(feature) is not None else '__MISSING__'
    groups = defaultdict(list)
    for row in train_rows:
        groups[key_for(row)].append(row['__target'])
    fallback = _mode([row['__target'] for row in train_rows])
    predictions = [
        _mode(groups[key_for(row)]) if key_for(row) in groups else fallback
        for row in test_rows
    ]
    return predictions


def _encode_feature_matrices(
    train_rows,
    test_rows,
    numeric_features,
    categorical_features,
):
    encoded_feature_names = []
    numeric_specs = []
    categorical_specs = []
    for feature in numeric_features[:20]:
        observed = [
            row[feature] for row in train_rows
            if isinstance(row.get(feature), (int, float))
            and math.isfinite(row[feature])
        ]
        median = statistics.median(observed) if observed else 0.0
        mean = statistics.mean(observed) if observed else 0.0
        standard_deviation = statistics.pstdev(observed) if observed else 0.0
        scale = standard_deviation or 1.0
        numeric_specs.append((feature, median, mean, scale))
        encoded_feature_names.append(f'{feature} [numeric]')

    for feature in categorical_features[:10]:
        counts = Counter(
            row.get(feature) for row in train_rows
            if row.get(feature) is not None
        )
        levels = [value for value, _ in counts.most_common(10)]
        categorical_specs.append((feature, levels))
        encoded_feature_names.extend(
            f'{feature} [category {index + 1}]'
            for index in range(len(levels))
        )
        encoded_feature_names.extend([
            f'{feature} [missing]',
            f'{feature} [other]',
        ])

    def matrix(rows):
        encoded_rows = []
        for row in rows:
            encoded = []
            for feature, median, mean, scale in numeric_specs:
                value = row.get(feature)
                if not isinstance(value, (int, float)) or not math.isfinite(value):
                    value = median
                encoded.append((value - mean) / scale)
            for feature, levels in categorical_specs:
                value = row.get(feature)
                encoded.extend(1.0 if value == level else 0.0 for level in levels)
                encoded.append(1.0 if value is None else 0.0)
                encoded.append(
                    1.0
                    if value is not None and value not in levels
                    else 0.0
                )
            encoded_rows.append(encoded)
        return encoded_rows

    return matrix(train_rows), matrix(test_rows), encoded_feature_names


def _sklearn_candidates(
    problem_type,
    train_rows,
    test_rows,
    numeric_features,
    categorical_features,
):
    try:
        if importlib.util.find_spec('sklearn') is None:
            return [], {}, False, {}
        linear_model = importlib.import_module('sklearn.linear_model')
        ensemble = importlib.import_module('sklearn.ensemble')
        tree = importlib.import_module('sklearn.tree')
    except (ImportError, ModuleNotFoundError, ValueError):
        return [], {}, False, {}

    x_train, x_test, encoded_feature_names = _encode_feature_matrices(
        train_rows,
        test_rows,
        numeric_features,
        categorical_features,
    )
    if not encoded_feature_names:
        return [], {}, True, {}
    y_train = [row['__target'] for row in train_rows]
    y_test = [row['__target'] for row in test_rows]

    if problem_type == 'REGRESSION':
        estimators = [
            ('Ridge regression', linear_model.Ridge()),
            (
                'Elastic Net regression',
                linear_model.ElasticNet(
                    alpha=0.1,
                    l1_ratio=0.25,
                    max_iter=5000,
                ),
            ),
            (
                'K-nearest neighbors regressor',
                importlib.import_module('sklearn.neighbors').KNeighborsRegressor(
                    n_neighbors=5,
                    weights='distance',
                ),
            ),
            (
                'Decision tree regressor',
                tree.DecisionTreeRegressor(
                    max_depth=8,
                    min_samples_leaf=2,
                    random_state=42,
                ),
            ),
            (
                'Random forest regressor',
                ensemble.RandomForestRegressor(
                    n_estimators=60,
                    max_depth=8,
                    min_samples_leaf=2,
                    random_state=42,
                    n_jobs=1,
                ),
            ),
            (
                'Extra Trees regressor',
                ensemble.ExtraTreesRegressor(
                    n_estimators=60,
                    max_depth=8,
                    min_samples_leaf=2,
                    random_state=42,
                    n_jobs=1,
                ),
            ),
            (
                'Histogram gradient boosting regressor',
                ensemble.HistGradientBoostingRegressor(
                    max_iter=60,
                    max_leaf_nodes=15,
                    l2_regularization=1.0,
                    early_stopping=False,
                    random_state=42,
                ),
            ),
        ]
    else:
        if len(set(y_train)) < 2:
            return [], {}, True, {}
        naive_bayes = importlib.import_module('sklearn.naive_bayes')
        neighbors = importlib.import_module('sklearn.neighbors')
        estimators = [
            ('Logistic regression', linear_model.LogisticRegression(max_iter=200)),
            ('Gaussian Naive Bayes', naive_bayes.GaussianNB()),
            (
                'K-nearest neighbors classifier',
                neighbors.KNeighborsClassifier(
                    n_neighbors=5,
                    weights='distance',
                ),
            ),
            (
                'Decision tree classifier',
                tree.DecisionTreeClassifier(
                    max_depth=8,
                    min_samples_leaf=2,
                    random_state=42,
                ),
            ),
            (
                'Random forest classifier',
                ensemble.RandomForestClassifier(
                    n_estimators=60,
                    max_depth=8,
                    min_samples_leaf=2,
                    random_state=42,
                    n_jobs=1,
                ),
            ),
            (
                'Extra Trees classifier',
                ensemble.ExtraTreesClassifier(
                    n_estimators=60,
                    max_depth=8,
                    min_samples_leaf=2,
                    random_state=42,
                    n_jobs=1,
                ),
            ),
            (
                'Histogram gradient boosting classifier',
                ensemble.HistGradientBoostingClassifier(
                    max_iter=60,
                    max_leaf_nodes=15,
                    l2_regularization=1.0,
                    early_stopping=False,
                    random_state=42,
                ),
            ),
        ]

    evaluated = []
    importances_by_model = {}
    predictions_by_model = {}
    for name, estimator in estimators:
        try:
            estimator.fit(x_train, y_train)
            prediction = list(estimator.predict(x_test))
            predictions_by_model[name] = prediction
            metrics = (
                _regression_metrics(y_test, prediction)
                if problem_type == 'REGRESSION'
                else _class_metrics(y_test, prediction)
            )
            if (
                problem_type == 'CLASSIFICATION'
                and hasattr(estimator, 'predict_proba')
            ):
                metrics.update(
                    _classification_probability_metrics(
                        y_test,
                        list(estimator.classes_),
                        estimator.predict_proba(x_test),
                    )
                )
            evaluated.append({
                'name': name,
                'status': 'evaluated',
                'reason': 'Preprocessing was fitted on training rows and evaluated on unseen rows.',
                'metrics': metrics,
            })
            weights = getattr(estimator, 'feature_importances_', None)
            if weights is None and hasattr(estimator, 'coef_'):
                coefficients = estimator.coef_
                if getattr(coefficients, 'ndim', 1) == 1:
                    weights = [abs(value) for value in coefficients]
                else:
                    weights = [
                        max(abs(row[index]) for row in coefficients)
                        for index in range(len(encoded_feature_names))
                    ]
            if weights is not None:
                importance_rows = [
                    {
                        'feature': feature,
                        'importance': round(float(weight), 6),
                    }
                    for feature, weight in zip(encoded_feature_names, weights)
                ]
                importances_by_model[name] = sorted(
                    importance_rows,
                    key=lambda item: abs(item['importance']),
                    reverse=True,
                )[:20]
        except (ValueError, TypeError, ArithmeticError) as exc:
            evaluated.append({
                'name': name,
                'status': 'skipped',
                'reason': f'Model could not be fit on this split: {str(exc)[:180]}',
            })
    return evaluated, importances_by_model, True, predictions_by_model


def _unsupervised_candidates(rows, numeric_features, categorical_features):
    try:
        if importlib.util.find_spec('sklearn') is None:
            return [
                {
                    'name': name,
                    'status': 'recommended',
                    'reason': 'Install scikit-learn to run this unlabeled benchmark.',
                }
                for name in (
                    'Isolation Forest',
                    'K-means clustering',
                    'MiniBatch K-means clustering',
                    'Principal component analysis',
                )
            ], False
        ensemble = importlib.import_module('sklearn.ensemble')
        decomposition = importlib.import_module('sklearn.decomposition')
        cluster = importlib.import_module('sklearn.cluster')
        metrics = importlib.import_module('sklearn.metrics')
    except (ImportError, ModuleNotFoundError, ValueError):
        return [
            {
                'name': name,
                'status': 'recommended',
                'reason': 'The optional scikit-learn algorithms are unavailable in this runtime.',
            }
            for name in (
                'Isolation Forest',
                'K-means clustering',
                'MiniBatch K-means clustering',
                'Principal component analysis',
            )
        ], False

    matrix, _, feature_names = _encode_feature_matrices(
        rows,
        rows,
        numeric_features,
        categorical_features,
    )
    if not feature_names or len(rows) < 2:
        return [{
            'name': 'Isolation Forest',
            'status': 'recommended',
            'reason': 'At least two rows and one usable feature are needed for an anomaly benchmark.',
        }], True

    candidates = []
    try:
        estimator = ensemble.IsolationForest(
            n_estimators=60,
            max_samples='auto',
            contamination='auto',
            random_state=42,
            n_jobs=1,
        )
        predictions = estimator.fit_predict(matrix)
        outlier_count = int(sum(bool(value == -1) for value in predictions))
        candidates.append({
            'name': 'Isolation Forest',
            'status': 'evaluated',
            'reason': 'Unlabeled anomaly ranking; flagged rows are not verified errors.',
            'metrics': {
                'flagged_rows': outlier_count,
                'flagged_percentage': round(outlier_count / len(rows) * 100, 2),
            },
        })
    except (ValueError, TypeError, ArithmeticError):
        candidates.append({
            'name': 'Isolation Forest',
            'status': 'skipped',
            'reason': 'The estimator could not fit these features.',
        })

    try:
        component_count = min(3, len(feature_names), len(rows) - 1)
        estimator = decomposition.PCA(
            n_components=component_count,
            random_state=42,
        )
        estimator.fit(matrix)
        explained_variance = sum(estimator.explained_variance_ratio_)
        if math.isfinite(explained_variance):
            candidates.append({
                'name': 'Principal component analysis',
                'status': 'evaluated',
                'reason': 'Descriptive dimension reduction; not a predictive accuracy score.',
                'metrics': {
                    'components': component_count,
                    'variance_explained': round(explained_variance, 6),
                },
            })
        else:
            candidates.append({
                'name': 'Principal component analysis',
                'status': 'skipped',
                'reason': 'The feature matrix has no stable variance to decompose.',
            })
    except (ValueError, TypeError, ArithmeticError):
        candidates.append({
            'name': 'Principal component analysis',
            'status': 'skipped',
            'reason': 'The feature matrix could not be decomposed.',
        })

    if len(matrix) < 3:
        candidates.append({
            'name': 'K-means clustering',
            'status': 'recommended',
            'reason': 'At least three rows are needed to compare cluster separation.',
        })
        return candidates, True

    clustering_rows = rows
    max_clustering_rows = 2000
    if len(clustering_rows) > max_clustering_rows:
        selected_indices = sorted(
            random.Random(42).sample(
                range(len(clustering_rows)),
                max_clustering_rows,
            )
        )
        clustering_rows = [rows[index] for index in selected_indices]
    cluster_matrix, _, _ = _encode_feature_matrices(
        clustering_rows,
        clustering_rows,
        numeric_features,
        categorical_features,
    )

    cluster_count_options = range(2, min(4, len(cluster_matrix) - 1) + 1)
    clusterers = (
        (
            'K-means clustering',
            cluster.KMeans,
            {'n_init': 3, 'max_iter': 50},
        ),
        (
            'MiniBatch K-means clustering',
            cluster.MiniBatchKMeans,
            {
                'n_init': 3,
                'max_iter': 50,
                'batch_size': min(256, len(cluster_matrix)),
            },
        ),
    )
    silhouette_sample_size = min(500, len(cluster_matrix))
    for name, estimator_type, options in clusterers:
        for cluster_count in cluster_count_options:
            model_name = f'{name} (k={cluster_count})'
            try:
                estimator = estimator_type(
                    n_clusters=cluster_count,
                    random_state=42,
                    **options,
                )
                labels = estimator.fit_predict(cluster_matrix)
                distinct_labels = len(set(labels))
                if distinct_labels < 2 or distinct_labels >= len(cluster_matrix):
                    raise ValueError('The fitted model found too few usable clusters.')
                silhouette = metrics.silhouette_score(
                    cluster_matrix,
                    labels,
                    sample_size=silhouette_sample_size,
                    random_state=42,
                )
                candidates.append({
                    'name': model_name,
                    'status': 'evaluated',
                    'reason': (
                        'Unlabeled clustering; silhouette measures separation, '
                        'not predictive accuracy. The score uses a deterministic '
                        'sample of up to 500 rows.'
                    ),
                    'metrics': {
                        'clusters': distinct_labels,
                        'silhouette_score': round(float(silhouette), 6),
                        'silhouette_sample_size': silhouette_sample_size,
                        'fit_rows': len(cluster_matrix),
                    },
                })
            except (ValueError, TypeError, ArithmeticError):
                candidates.append({
                    'name': model_name,
                    'status': 'skipped',
                    'reason': 'The clustering model could not produce a valid partition.',
                })
    return candidates, True


def _cross_validation_fold_limit(rows):
    return (
        LARGE_DATASET_CV_FOLDS
        if len(rows) >= LARGE_DATASET_CV_ROWS
        else MAX_CV_FOLDS
    )


def _time_ordered_cross_validation_folds(rows):
    if len(rows) < 24:
        return []

    time_groups = []
    for row in rows:
        current_time = row.get('__time')
        if not isinstance(current_time, date):
            return []
        if not time_groups or time_groups[-1][0] != current_time:
            time_groups.append((current_time, [dict(row)]))
        else:
            time_groups[-1][1].append(dict(row))

    if len(time_groups) < 5:
        return []
    initial_group_count = max(2, len(time_groups) // 2)
    remaining_groups = len(time_groups) - initial_group_count
    fold_count = min(_cross_validation_fold_limit(rows), remaining_groups)
    if fold_count < 3:
        return []

    folds = []
    for fold_index in range(fold_count):
        start = initial_group_count + (fold_index * remaining_groups) // fold_count
        end = initial_group_count + ((fold_index + 1) * remaining_groups) // fold_count
        training_rows = [
            dict(row)
            for _, group_rows in time_groups[:start]
            for row in group_rows
        ]
        validation_rows = [
            dict(row)
            for _, group_rows in time_groups[start:end]
            for row in group_rows
        ]
        if training_rows and validation_rows:
            folds.append((training_rows, validation_rows))
    return folds


def _group_cross_validation_folds(rows):
    if len(rows) < 24:
        return []
    groups = defaultdict(list)
    for index, row in enumerate(rows):
        group = row.get('__group')
        if group is None:
            return []
        groups[group].append(index)
    if len(groups) < 3:
        return []

    fold_count = min(_cross_validation_fold_limit(rows), len(groups))
    ordered_groups = sorted(
        groups,
        key=lambda group: (-len(groups[group]), str(group)),
    )
    fold_groups = [[] for _ in range(fold_count)]
    fold_sizes = [0] * fold_count
    for group in ordered_groups:
        fold_index = min(range(fold_count), key=fold_sizes.__getitem__)
        fold_groups[fold_index].append(group)
        fold_sizes[fold_index] += len(groups[group])

    all_indices = set(range(len(rows)))
    folds = []
    for validation_groups in fold_groups:
        validation_indices = {
            index
            for group in validation_groups
            for index in groups[group]
        }
        training_indices = all_indices - validation_indices
        if training_indices and validation_indices:
            folds.append((
                [dict(rows[index]) for index in sorted(training_indices)],
                [dict(rows[index]) for index in sorted(validation_indices)],
            ))
    return folds


def _cross_validation_folds(rows, problem_type, validation_strategy='RANDOM'):
    if validation_strategy == 'TIME':
        return _time_ordered_cross_validation_folds(rows)
    if validation_strategy == 'GROUP':
        return _group_cross_validation_folds(rows)
    if len(rows) < 24:
        return []

    indices = list(range(len(rows)))
    rng = random.Random(42)
    if problem_type == 'CLASSIFICATION':
        groups = defaultdict(list)
        for index, row in enumerate(rows):
            groups[row['__target']].append(index)
        smallest_class = min(len(group) for group in groups.values())
        if smallest_class < 3:
            return []
        fold_count = min(_cross_validation_fold_limit(rows), smallest_class)
        fold_indices = [[] for _ in range(fold_count)]
        for group in groups.values():
            rng.shuffle(group)
            for position, index in enumerate(group):
                fold_indices[position % fold_count].append(index)
    else:
        fold_count = (
            3 if len(rows) < 50 else _cross_validation_fold_limit(rows)
        )
        rng.shuffle(indices)
        fold_indices = [indices[index::fold_count] for index in range(fold_count)]

    folds = []
    for validation_indices in fold_indices:
        validation_set = set(validation_indices)
        training_rows = [
            dict(row) for index, row in enumerate(rows)
            if index not in validation_set
        ]
        validation_rows = [
            dict(rows[index]) for index in validation_indices
        ]
        if training_rows and validation_rows:
            folds.append((training_rows, validation_rows))
    return folds


def _evaluate_supervised_candidates(
    problem_type,
    train_rows,
    test_rows,
    numeric_features,
    categorical_features,
):
    actual = [row['__target'] for row in test_rows]
    fitted_predictions = {}
    if problem_type == 'REGRESSION':
        baseline = statistics.mean(row['__target'] for row in train_rows)
        predictions = [baseline] * len(test_rows)
        candidates = [{
            'name': 'Mean baseline',
            'status': 'evaluated',
            'reason': 'Predicts the training-set target mean for every validation row.',
            'metrics': _regression_metrics(actual, predictions),
        }]
        fitted_predictions['Mean baseline'] = predictions
        for feature in numeric_features[:20]:
            slope, intercept = _fit_linear(train_rows, feature)
            predicted = [
                slope * row[feature] + intercept
                if isinstance(row.get(feature), (int, float))
                else baseline
                for row in test_rows
            ]
            name = f'Univariate linear baseline ({feature})'
            candidates.append({
                'name': name,
                'status': 'evaluated',
                'reason': f'Fits a single-feature least-squares baseline on {feature}.',
                'metrics': _regression_metrics(actual, predicted),
            })
            fitted_predictions[name] = predicted
        for feature in categorical_features[:10]:
            groups = defaultdict(list)
            for row in train_rows:
                groups[row.get(feature)].append(row['__target'])
            predicted = [
                statistics.mean(groups[row.get(feature)])
                if row.get(feature) in groups
                else baseline
                for row in test_rows
            ]
            name = f'Category-mean baseline ({feature})'
            candidates.append({
                'name': name,
                'status': 'evaluated',
                'reason': f'Uses training-set target means grouped by {feature}.',
                'metrics': _regression_metrics(actual, predicted),
            })
            fitted_predictions[name] = predicted
    else:
        majority = _mode([row['__target'] for row in train_rows])
        predictions = [majority] * len(test_rows)
        candidates = [{
            'name': 'Majority-class baseline',
            'status': 'evaluated',
            'reason': 'Predicts the most frequent training label for every validation row.',
            'metrics': _class_metrics(actual, predictions),
        }]
        fitted_predictions['Majority-class baseline'] = predictions
        for feature in numeric_features[:20] + categorical_features[:10]:
            predicted = _classification_feature(
                train_rows,
                test_rows,
                feature,
                feature in numeric_features,
            )
            name = f'One-feature decision baseline ({feature})'
            candidates.append({
                'name': name,
                'status': 'evaluated',
                'reason': f'Uses training-set label groups for {feature}.',
                'metrics': _class_metrics(actual, predicted),
            })
            fitted_predictions[name] = predicted

    sklearn_models, importances, sklearn_available, model_predictions = (
        _sklearn_candidates(
            problem_type,
            train_rows,
            test_rows,
            numeric_features,
            categorical_features,
        )
    )
    candidates.extend(sklearn_models)
    return candidates, fitted_predictions, model_predictions, importances, sklearn_available


def _cross_validate_candidates(
    problem_type,
    rows,
    numeric_features,
    categorical_features,
    recipe,
    validation_strategy='RANDOM',
):
    folds = _cross_validation_folds(rows, problem_type, validation_strategy)
    if not folds:
        return {}

    metric_values = defaultdict(lambda: defaultdict(list))
    for train_rows, validation_rows in folds:
        (
            train_rows,
            validation_rows,
            fold_numeric_features,
            fold_categorical_features,
        ) = _prepare_model_split(
            train_rows,
            validation_rows,
            numeric_features,
            categorical_features,
            recipe,
        )
        candidates, _, _, _, _ = _evaluate_supervised_candidates(
            problem_type,
            train_rows,
            validation_rows,
            fold_numeric_features,
            fold_categorical_features,
        )
        for candidate in candidates:
            if candidate.get('status') != 'evaluated':
                continue
            for metric, value in candidate.get('metrics', {}).items():
                if isinstance(value, (int, float)) and math.isfinite(value):
                    metric_values[candidate['name']][metric].append(float(value))

    fold_count = len(folds)
    cross_validation = {}
    for name, metrics in metric_values.items():
        selection_metric = 'rmse' if problem_type == 'REGRESSION' else 'balanced_accuracy'
        if len(metrics.get(selection_metric, [])) != fold_count:
            continue
        cross_validation[name] = {
            'folds': fold_count,
            'metrics': {
                metric: {
                    'mean': round(statistics.mean(values), 6),
                    'std': round(statistics.pstdev(values), 6),
                }
                for metric, values in metrics.items()
                if len(values) == fold_count
            },
        }
    return cross_validation


def _validation_agreement(models, problem_type):
    if problem_type not in {'REGRESSION', 'CLASSIFICATION'}:
        return {
            'status': 'not_applicable',
            'candidate_count': 0,
            'note': 'This diagnostic applies to supervised model comparisons only.',
        }

    metric = 'rmse' if problem_type == 'REGRESSION' else 'balanced_accuracy'
    comparable = []
    for model in models:
        cv_metric = (
            model.get('cross_validation', {})
            .get('metrics', {})
            .get(metric, {})
        )
        holdout_score = model.get('metrics', {}).get(metric)
        cv_score = cv_metric.get('mean')
        if (
            model.get('status') == 'evaluated'
            and isinstance(cv_score, (int, float))
            and math.isfinite(cv_score)
            and isinstance(holdout_score, (int, float))
            and math.isfinite(holdout_score)
        ):
            comparable.append({
                'name': model['name'],
                'cv_score': cv_score,
                'holdout_score': holdout_score,
            })

    if len(comparable) < 2:
        return {
            'status': 'insufficient',
            'metric': metric,
            'candidate_count': len(comparable),
            'note': (
                'At least two evaluated candidates with both cross-validation '
                'and holdout scores are needed for this comparison.'
            ),
        }

    minimize_metric = problem_type == 'REGRESSION'
    cv_leader = min(
        comparable,
        key=lambda item: item['cv_score'] if minimize_metric else -item['cv_score'],
    )
    holdout_leader = min(
        comparable,
        key=lambda item: (
            item['holdout_score']
            if minimize_metric
            else -item['holdout_score']
        ),
    )
    aligned = cv_leader['name'] == holdout_leader['name']
    return {
        'status': 'aligned' if aligned else 'diverged',
        'metric': metric,
        'candidate_count': len(comparable),
        'cv_leader': cv_leader['name'],
        'holdout_leader': holdout_leader['name'],
        'note': (
            'The same candidate led both comparisons.'
            if aligned
            else 'Different candidates led cross-validation and holdout comparisons.'
        ),
    }


def _evaluate_models(
    problem_type,
    rows,
    numeric_features,
    categorical_features,
    recipe=None,
    validation_strategy='RANDOM',
    time_column='',
    group_column='',
):
    recipe = {**RECIPE_DEFAULTS, **(recipe or {})}
    if problem_type == 'UNSUPERVISED':
        flagged_rows = set()
        for feature in numeric_features:
            values = [
                (index, row.get(feature))
                for index, row in enumerate(rows)
                if isinstance(row.get(feature), (int, float))
                and math.isfinite(row[feature])
            ]
            numeric = [value for _, value in values]
            if len(numeric) < 4:
                continue
            lower = _quantile(numeric, 0.25)
            upper = _quantile(numeric, 0.75)
            spread = upper - lower
            for index, value in values:
                if value < lower - 1.5 * spread or value > upper + 1.5 * spread:
                    flagged_rows.add(index)
        candidates, sklearn_available = _unsupervised_candidates(
            rows,
            numeric_features,
            categorical_features,
        )
        return (
            [{
                'name': 'IQR robust outlier scan',
                'status': 'descriptive',
                'reason': 'Univariate profile using 1.5×IQR fences; no labeled target is available.',
                'metrics': {
                    'rows_with_outliers': len(flagged_rows),
                    'numeric_features': len(numeric_features),
                },
            }] + candidates,
            {
                'best_model': None,
                'validation_method': 'unlabeled descriptive benchmarks; no predictive selection metric',
            },
            [],
            [],
            sklearn_available,
        )

    usable = [
        row for row in rows
        if row.get('__target') is not None
        and (
            validation_strategy != 'GROUP'
            or row.get('__group') is not None
        )
    ]
    labels = (
        [row['__target'] for row in usable]
        if problem_type == 'CLASSIFICATION'
        else None
    )
    if validation_strategy == 'TIME':
        train_indices, test_indices = _time_ordered_split_indices(usable)
    elif validation_strategy == 'GROUP':
        train_indices, test_indices = _group_ordered_split_indices(usable)
    else:
        train_indices, test_indices = _split_indices(len(usable), labels)
    if not train_indices:
        fallback_name = 'Mean baseline' if problem_type == 'REGRESSION' else 'Majority-class baseline'
        return (
            [{
                'name': fallback_name,
                'status': 'recommended',
                'reason': 'At least five non-missing target rows are required for holdout evaluation.',
            }],
            {
                'best_model': None,
                'validation_method': 'not available; insufficient labeled rows',
                'validation_strategy': validation_strategy,
                'time_column': time_column or None,
                'group_column': group_column or None,
            },
            [],
            [],
            False,
        )

    train_rows = [dict(usable[index]) for index in train_indices]
    test_rows = [dict(usable[index]) for index in test_indices]
    cross_validation_rows = [dict(row) for row in train_rows]
    base_numeric_features = list(numeric_features)
    base_categorical_features = list(categorical_features)
    (
        train_rows,
        test_rows,
        numeric_features,
        categorical_features,
    ) = _prepare_model_split(
        train_rows,
        test_rows,
        numeric_features,
        categorical_features,
        recipe,
    )
    (
        candidates,
        fitted_predictions,
        sklearn_predictions,
        sklearn_importances,
        sklearn_available,
    ) = _evaluate_supervised_candidates(
        problem_type,
        train_rows,
        test_rows,
        numeric_features,
        categorical_features,
    )
    cross_validation = _cross_validate_candidates(
        problem_type,
        cross_validation_rows,
        base_numeric_features,
        base_categorical_features,
        recipe,
        validation_strategy=validation_strategy,
    )
    for candidate in candidates:
        if candidate['name'] in cross_validation:
            candidate['cross_validation'] = cross_validation[candidate['name']]

    selection_metric = 'rmse' if problem_type == 'REGRESSION' else 'balanced_accuracy'
    minimize_metric = problem_type == 'REGRESSION'

    def candidate_rank(candidate):
        cv_metric = (
            candidate.get('cross_validation', {})
            .get('metrics', {})
            .get(selection_metric)
        )
        if cv_metric:
            score = cv_metric['mean']
            return (0, score if minimize_metric else -score)
        holdout_metric = candidate.get('metrics', {}).get(selection_metric)
        if holdout_metric is not None:
            return (1, holdout_metric if minimize_metric else -holdout_metric)
        return (2, 0)

    candidates.sort(key=candidate_rank)
    best = next(
        (
            candidate for candidate in candidates
            if candidate.get('status') == 'evaluated'
            and candidate.get('metrics')
        ),
        candidates[0],
    )
    best['is_best'] = True
    if not sklearn_available:
        candidates.append({
            'name': (
                'Ridge / Random Forest regressors'
                if problem_type == 'REGRESSION'
                else 'Logistic regression / Random forest classifier'
            ),
            'status': 'recommended',
            'reason': 'Install scikit-learn to evaluate the full multivariate model set; lightweight baselines are used here.',
        })

    actual = [row['__target'] for row in test_rows]
    best_predictions = (
        fitted_predictions.get(best['name'])
        or sklearn_predictions.get(best['name'])
    )
    residual_stats = {}
    if problem_type == 'REGRESSION':
        if best_predictions is None:
            best_predictions = [
                statistics.mean(row['__target'] for row in train_rows)
            ] * len(test_rows)
        errors = [
            prediction - truth
            for truth, prediction in zip(actual, best_predictions)
        ]
        residual_stats = {
            **_regression_metrics(actual, best_predictions),
            'mean_error': round(float(statistics.mean(errors)), 6),
            'error_buckets': {
                'below_minus_1': int(sum(error < -1 for error in errors)),
                'minus_1_to_0': int(sum(-1 <= error < 0 for error in errors)),
                '0_to_1': int(sum(0 <= error <= 1 for error in errors)),
                'above_1': int(sum(error > 1 for error in errors)),
            },
        }
    holdout_metric_intervals = (
        _bootstrap_holdout_intervals(problem_type, actual, best_predictions)
        if best_predictions is not None
        else {
            'available': False,
            'note': 'Prediction values were unavailable for bootstrap intervals.',
            'metrics': {},
        }
    )

    importances = sklearn_importances.get(best['name'], [])
    if not importances and '(' in best['name']:
        importance = (
            best['metrics'].get('balanced_accuracy', 0.0)
            if problem_type == 'CLASSIFICATION'
            else max(
                0.0,
                1 - best['metrics']['rmse'] / next(
                    (
                        candidate['metrics']['rmse']
                        for candidate in candidates
                        if candidate['name'] == 'Mean baseline'
                    ),
                    1,
                ),
            )
        )
        importances = [{
            'feature': best['name'].partition('(')[2].rstrip(')'),
            'importance': round(importance, 6),
        }]

    cv_folds = best.get('cross_validation', {}).get('folds')
    if validation_strategy == 'TIME':
        validation_method = (
            f'Expanding-window {cv_folds}-fold cross-validation; '
            f'out-of-time holdout using {time_column}'
            if cv_folds
            else f'Out-of-time holdout using {time_column}; expanding-window CV unavailable'
        )
    elif validation_strategy == 'GROUP':
        validation_method = (
            f'Group-separated {cv_folds}-fold cross-validation; '
            f'group-separated 20% holdout using {group_column}'
            if cv_folds
            else f'Group-separated holdout using {group_column}; '
            'group-aware cross-validation unavailable'
        )
    else:
        validation_method = (
            f'{cv_folds}-fold cross-validation on training rows; '
            'deterministic 20% holdout reported separately'
            if cv_folds
            else 'deterministic random 80/20 holdout'
        )
    summary = {
        'best_model': best['name'],
        'validation_method': validation_method,
        'validation_strategy': validation_strategy,
        'time_column': time_column or None,
        'group_column': group_column or None,
        'cross_validation_folds': cv_folds or 0,
        'selection_metric': selection_metric,
        'training_rows': len(train_rows),
        'validation_rows': len(test_rows),
        'holdout_metrics': best.get('metrics', {}),
        'holdout_metric_intervals': holdout_metric_intervals,
        'cross_validation_metrics': (
            best.get('cross_validation', {}).get('metrics', {})
        ),
        'residual_stats': residual_stats,
    }
    if validation_strategy == 'TIME':
        summary.update({
            'training_end': max(row['__time'] for row in train_rows).isoformat(),
            'validation_start': min(row['__time'] for row in test_rows).isoformat(),
            'validation_end': max(row['__time'] for row in test_rows).isoformat(),
        })
    return candidates, summary, importances, residual_stats, sklearn_available


def _histogram(values, bins=10):
    numeric = [value for value in values if isinstance(value, (int, float)) and math.isfinite(value)]
    if not numeric:
        return None
    minimum = min(numeric)
    maximum = max(numeric)
    if minimum == maximum:
        return {'labels': [str(round(minimum, 4))], 'values': [len(numeric)]}
    width = (maximum - minimum) / bins
    counts = [0] * bins
    for value in numeric:
        index = min(int((value - minimum) / width), bins - 1)
        counts[index] += 1
    labels = [
        f'{minimum + index * width:.3g}–{minimum + (index + 1) * width:.3g}'
        for index in range(bins)
    ]
    return {'labels': labels, 'values': counts}


def _chart_specs(
    profile,
    rows,
    numeric_features,
    models,
    problem_type,
    residual_stats,
    target,
):
    charts = []
    missing = profile['missingness_by_column']
    missing_items = sorted(
        missing.items(),
        key=lambda item: item[1]['percentage'],
        reverse=True,
    )[:20]
    if missing_items:
        charts.append({
            'title': 'Missingness by column',
            'type': 'bar',
            'labels': [name for name, _ in missing_items],
            'values': [detail['percentage'] for _, detail in missing_items],
            'unit': '% missing',
        })
    if target and problem_type == 'REGRESSION':
        target_histogram = _histogram([row.get(target) for row in rows])
        if target_histogram:
            charts.append({
                'title': f'Target distribution · {target}',
                'type': 'bar',
                'labels': target_histogram['labels'],
                'values': target_histogram['values'],
                'unit': 'rows',
            })
    elif target and problem_type == 'CLASSIFICATION':
        target_counts = Counter(
            row[target] for row in rows if row.get(target) is not None
        ).most_common(10)
        if target_counts:
            charts.append({
                'title': 'Target class balance',
                'type': 'bar',
                'labels': [f'Class {index + 1}' for index in range(len(target_counts))],
                'values': [count for _, count in target_counts],
                'unit': 'rows',
            })
    for name in numeric_features[:5]:
        histogram = _histogram([row.get(name) for row in rows])
        if histogram:
            charts.append({
                'title': f'Distribution · {name}',
                'type': 'bar',
                'labels': histogram['labels'],
                'values': histogram['values'],
                'unit': 'rows',
            })
    metric_key = (
        'rmse'
        if problem_type == 'REGRESSION'
        else 'balanced_accuracy'
    )
    model_items = [
        item for item in models
        if item.get('status') == 'evaluated'
        and (
            item.get('cross_validation', {})
            .get('metrics', {})
            .get(metric_key, {})
            .get('mean') is not None
            or item.get('metrics', {}).get(metric_key) is not None
        )
    ][:8]
    if model_items:
        uses_cross_validation = all(
            item.get('cross_validation', {})
            .get('metrics', {})
            .get(metric_key, {})
            .get('mean') is not None
            for item in model_items
        )
        charts.append({
            'title': (
                f'Cross-validation mean · {metric_key}'
                if uses_cross_validation
                else f'Holdout model comparison · {metric_key}'
            ),
            'type': 'bar',
            'labels': [item['name'] for item in model_items],
            'values': [
                item['cross_validation']['metrics'][metric_key]['mean']
                if item.get('cross_validation', {})
                .get('metrics', {})
                .get(metric_key, {})
                .get('mean') is not None
                else item['metrics'][metric_key]
                for item in model_items
            ],
            'unit': metric_key,
        })
    if residual_stats:
        buckets = residual_stats.get('error_buckets', {})
        if buckets:
            charts.append({
                'title': 'Validation residual buckets',
                'type': 'bar',
                'labels': list(buckets),
                'values': list(buckets.values()),
                'unit': 'rows',
            })
    return charts[:8]


def _to_preview_value(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return ''
    return value


def _build_report(
    profile,
    recipe,
    eda_summary,
    models,
    summary,
    target,
    problem_type,
    sklearn_available,
):
    lines = [
        '# Automated Data Workflow Report',
        '',
        '## Data health',
        f"- Rows: {profile['rows']:,}",
        f"- Columns: {profile['cols']:,}",
        f"- Overall missingness: {profile['missingness_percent']}%",
        f"- Duplicate rows: {profile['duplicate_rows']:,}",
        f"- Rows with IQR outliers: {profile['rows_with_outliers']:,}",
        f"- Target: {target or 'not selected'}",
        f"- Problem type: {problem_type}",
        '',
        '## Exploratory analysis',
        f"- Numeric columns summarized: {len(profile['numeric_summary'])}",
        f"- Categorical columns summarized: {len(profile['categorical_summary'])}",
        f"- Date columns summarized: {len(profile['date_summary'])}",
        f"- Quality alerts: {len(eda_summary['quality_alerts'])}",
    ]
    for alert in eda_summary['quality_alerts']:
        lines.append(f'- {alert}')
    leakage_screen = eda_summary['target_leakage_screen']
    lines.extend([
        '',
        '## Target leakage screen',
    ])
    if leakage_screen['status'] == 'not_applicable':
        lines.append('- Not run: this workflow has no supervised target.')
    elif leakage_screen['candidates']:
        for candidate in leakage_screen['candidates']:
            detail = (
                f"{candidate['overlap_rows']} rows; "
                f"{candidate['target_coverage_percentage']}% target coverage"
            )
            if 'correlation' in candidate:
                detail += f"; Pearson r={candidate['correlation']}"
            lines.append(
                f"- Review `{candidate['feature']}`: "
                f"{candidate['signal'].replace('_', ' ')} ({detail})."
            )
        lines.append(
            '- These are screening signals, not proof of leakage. Confirm each feature '
            'was available at prediction time and review data provenance and splitting.'
        )
    else:
        lines.append(
            '- No exact target copies or near-perfect numeric associations were detected '
            'with at least 10 overlapping rows and 80% target coverage. This limited '
            'screen cannot rule out temporal, group, preprocessing, or provenance leakage.'
        )
    lines.extend([
        '',
        '| Numeric column | Min | Median | P95 | P99 | Max |',
        '|---|---:|---:|---:|---:|---:|',
    ])
    for name, stats in list(profile['numeric_summary'].items())[:12]:
        lines.append(
            f"| {name} | {stats['min']} | {stats['median']} | "
            f"{stats['p95']} | {stats['p99']} | {stats['max']} |"
        )
    if eda_summary['top_correlations']:
        lines.extend([
            '',
            '| Numeric pair | Pearson correlation |',
            '|---|---:|',
        ])
        for pair in eda_summary['top_correlations'][:8]:
            lines.append(
                f"| {pair['left']} / {pair['right']} | {pair['correlation']} |"
            )
    target_summary = eda_summary['target_summary']
    if target_summary.get('kind') == 'classification':
        lines.append(
            f"- Classification target: {target_summary['class_count']} classes; "
            f"largest class {target_summary['largest_class_percentage']}%."
        )
    lines.extend([
        '',
        '## Cleaning and feature engineering',
        f"- Missing-value imputation: {'enabled' if recipe['steps']['impute_missing'] else 'disabled'}",
        f"- Imputed columns: {len(recipe['imputed_columns'])}",
        f"- Rare-category groups: {len(recipe['rare_category_groups'])}",
        f"- Numeric clipping: {len(recipe['clipped_columns'])} columns",
        f"- Numeric scaling: {len(recipe['scaled_columns'])} columns",
        f"- Date-derived features: {len(recipe['date_features'])}",
        f"- Interaction/ratio features: {len(recipe['interaction_features'])}",
        f"- Target was excluded from feature engineering: {'yes' if target else 'not applicable'}",
        '',
        '## Model recommendations and validation',
        f"- Best evaluated model: {summary.get('best_model') or 'not available'}",
        f"- Validation: {summary.get('validation_method', 'not available')}",
        f"- Candidate selection metric: {summary.get('selection_metric', 'descriptive outlier profile')}",
        f"- scikit-learn available: {'yes' if sklearn_available else 'no; lightweight baselines used'}",
    ])
    if summary.get('validation_strategy') == 'TIME':
        lines.extend([
            f"- Time column: {summary.get('time_column')}",
            f"- Training data through: {summary.get('training_end') or 'not available'}",
            f"- Holdout window: {summary.get('validation_start') or 'not available'} to {summary.get('validation_end') or 'not available'}",
        ])
    elif summary.get('validation_strategy') == 'GROUP':
        lines.append(
            f"- Group column: {summary.get('group_column') or 'not available'}"
        )
    interval_summary = summary.get('holdout_metric_intervals', {})
    if interval_summary.get('available'):
        lines.extend([
            '',
            '### Holdout metric uncertainty',
            f"- Method: {interval_summary.get('method')}",
            f"- Caveat: {interval_summary.get('note')}",
        ])
        for metric, interval in interval_summary.get('metrics', {}).items():
            lines.append(
                f"- {metric} 95% interval: {interval['lower']} to {interval['upper']}"
            )
    elif problem_type in {'REGRESSION', 'CLASSIFICATION'}:
        lines.append(
            f"- Holdout metric intervals unavailable: {interval_summary.get('note', 'not calculated')}."
        )
    agreement = summary.get('validation_agreement', {})
    lines.extend([
        '',
        '## Selection-sensitivity check',
    ])
    if agreement.get('status') in {'aligned', 'diverged'}:
        lines.extend([
            f"- Candidates with both scores: {agreement['candidate_count']}",
            f"- Cross-validation leader ({agreement['metric']}): {agreement['cv_leader']}",
            f"- Holdout leader ({agreement['metric']}): {agreement['holdout_leader']}",
            f"- Finding: {agreement['note']}",
        ])
    else:
        lines.append(f"- {agreement.get('note', 'Not available for this run.')}")
    if problem_type in {'REGRESSION', 'CLASSIFICATION'}:
        lines.append(
            '- This is a selection-sensitivity prompt, not a model-selection rule. '
            'Do not repeatedly tune against the holdout; use external or deployment-matched '
            'validation before relying on a model.'
        )
    lines.extend([
        '',
        '| Model | Status | Cross-validation (mean ± SD) | Holdout metrics |',
        '|---|---|---|---|',
    ])
    for model in models:
        metrics = model.get('metrics', {})
        metric_text = ', '.join(
            f'{key}={value}'
            for key, value in metrics.items()
            if isinstance(value, (int, float))
        )
        cv_metrics = model.get('cross_validation', {}).get('metrics', {})
        cv_text = ', '.join(
            f'{key}={values["mean"]} ± {values["std"]}'
            for key, values in cv_metrics.items()
        )
        lines.append(
            f"| {model['name']} | {model.get('status', 'recommended')} | "
            f"{cv_text or 'not available'} | {metric_text or 'not run'} |"
        )
    lines.extend([
        '',
        '## Methodological limitations',
        '- Imputation, category grouping, scaling, clipping, and interaction selection are fitted separately inside each training fold.',
    ])
    if problem_type == 'UNSUPERVISED':
        lines.append(
            '- No target was supplied, so anomaly, clustering, and dimension-reduction results are descriptive; they are not predictive accuracy estimates. Silhouette scores summarize cluster separation, not decision quality.'
        )
        lines.append(
            '- Clustering fits a deterministic sample of at most 2,000 rows and estimates silhouette on at most 500 rows to bound runtime; inspect the reported sample sizes before interpreting results.'
        )
    elif summary.get('validation_strategy') == 'TIME':
        lines.extend([
            '- Validation preserves time order: the holdout contains later dates, and rows with the same date stay together. Expanding-window folds are grouped by date; irregular date spacing can make their calendar durations differ.',
            '- This is only appropriate when the selected date represents the information available at prediction time. No embargo gap is applied; review labels spanning future windows and possible target leakage before trusting scores.',
        ])
    elif summary.get('validation_strategy') == 'GROUP':
        lines.extend([
            '- Group-separated validation keeps every row from a group in a single partition. The group column is excluded from model features.',
            '- Group separation is only meaningful when the chosen group matches the dependence and deployment structure. It does not guard against temporal leakage or other unmeasured dependencies.',
            '- Rows missing the group value are excluded from supervised evaluation.',
        ])
    elif summary.get('cross_validation_folds'):
        lines.extend([
            '- Candidates are ranked by cross-validation on the training partition; the separate 20% holdout is reported as a final check. Repeated decisions based on holdout results can still overfit.',
            '- Random splitting can overstate performance on time-dependent, grouped, or duplicate-linked records. Use a time-aware or group-aware validation design for those data.',
        ])
    else:
        lines.append(
            '- Small samples or very rare classes did not support cross-validation; results use one deterministic, stratified-when-possible holdout and are exploratory.'
        )
    lines.extend([
        '- Probability metrics are not evidence of calibrated probabilities; assess calibration separately before threshold-based decisions.',
        '- Baselines use a limited feature set and are not production-ready pricing, credit, clinical, or operational models.',
        '- Correlations and feature signals are descriptive, model-dependent associations; they do not establish causal effects.',
        '- Review target definition, data provenance, leakage, fairness, and out-of-time drift before making decisions.',
    ])
    return '\n'.join(lines)


def _installed_version(package):
    try:
        return package_version(package)
    except PackageNotFoundError:
        return 'unavailable'


def run_rugged_data_pipeline(
    uploaded_file,
    target_column='',
    recipe_overrides=None,
    selected_outputs=None,
    problem_type='AUTO',
    validation_strategy='RANDOM',
    time_column='',
    group_column='',
):
    try:
        raw_headers, headers, column_mapping, raw_rows = _read_csv(uploaded_file)
    finally:
        close = getattr(uploaded_file, 'close', None)
        if callable(close):
            close()

    profile = _profile(raw_headers, headers, raw_rows)
    target = _resolve_target(target_column, raw_headers, headers)
    if validation_strategy not in {'RANDOM', 'TIME', 'GROUP'}:
        raise PipelineError('Choose a supported validation strategy.')
    requested_time_column = (time_column or '').strip()
    requested_group_column = (group_column or '').strip()
    resolved_time_column = (
        _resolve_time_column(requested_time_column, raw_headers, headers)
        if validation_strategy == 'TIME'
        else ''
    )
    resolved_group_column = (
        _resolve_column_name(
            requested_group_column,
            raw_headers,
            headers,
            'group-aware validation',
        )
        if validation_strategy == 'GROUP'
        else ''
    )
    recipe = {**RECIPE_DEFAULTS, **(recipe_overrides or {})}
    recipe = {
        key: bool(recipe.get(key, default))
        for key, default in RECIPE_DEFAULTS.items()
    }

    dtypes = profile['dtypes']
    rows, cleaning_recipe, numeric_features, categorical_features = _clean_rows(
        headers,
        raw_rows,
        dtypes,
        target,
        recipe,
    )
    cleaning_recipe['column_mapping'] = {
        item['source']: item['clean'] for item in column_mapping
    }
    problem_type = _target_type(
        target,
        dtypes.get(target),
        rows,
        requested=problem_type,
    )
    if validation_strategy == 'TIME':
        if problem_type == 'UNSUPERVISED':
            raise PipelineError(
                'Time-ordered validation is available for supervised modeling only.'
            )
        if resolved_time_column == target:
            raise PipelineError(
                'The time column must be different from the target column.'
            )
        if dtypes.get(resolved_time_column) != 'date':
            raise PipelineError(
                'Time-ordered validation requires a date column with consistently parseable dates.'
            )
        time_index = headers.index(resolved_time_column)
        parsed_times = [_parse_date(row[time_index]) for row in raw_rows]
        if any(value is None for value in parsed_times):
            raise PipelineError(
                'Every row needs a valid date in the selected time column.'
            )
        if len(set(parsed_times)) < 2:
            raise PipelineError(
                'Time-ordered validation needs at least two distinct dates.'
            )
    if validation_strategy == 'GROUP':
        if problem_type == 'UNSUPERVISED':
            raise PipelineError(
                'Group-aware validation is available for supervised modeling only.'
            )
        if resolved_group_column == target:
            raise PipelineError(
                'The group column must be different from the target column.'
            )
        group_index = headers.index(resolved_group_column)
        target_index = headers.index(target)
        groups = {
            raw_row[group_index].strip()
            for raw_row in raw_rows
            if not _is_missing(raw_row[group_index])
            and not _is_missing(raw_row[target_index])
        }
        if len(groups) < 2:
            raise PipelineError(
                'Group-aware validation needs at least two non-missing groups with target values.'
            )
    eda_summary = _build_eda_summary(
        profile,
        raw_rows,
        headers,
        target,
        problem_type,
    )
    profile.update(eda_summary)
    for row in rows:
        if target and dtypes[target] == 'number':
            row['__target'] = row.get(target)
        elif target:
            value = row.get(target)
            row['__target'] = str(value) if value is not None else None

    if problem_type == 'UNSUPERVISED':
        model_rows = rows
        model_numeric_features = numeric_features
        model_categorical_features = categorical_features
    else:
        (
            model_rows,
            model_numeric_features,
            model_categorical_features,
        ) = _build_model_rows(
            headers,
            raw_rows,
            dtypes,
            target,
            recipe,
            time_column=resolved_time_column,
            group_column=resolved_group_column,
        )
        if validation_strategy == 'TIME':
            model_rows.sort(key=lambda row: row['__time'])
    models, model_summary, importances, residual_stats, sklearn_available = (
        _evaluate_models(
            problem_type,
            model_rows,
            model_numeric_features,
            model_categorical_features,
            recipe=recipe,
            validation_strategy=validation_strategy,
            time_column=requested_time_column,
            group_column=requested_group_column,
        )
    )
    validation_agreement = _validation_agreement(models, problem_type)
    model_summary['validation_agreement'] = validation_agreement
    requested_outputs = OUTPUT_CHOICES if selected_outputs is None else selected_outputs
    outputs = [output for output in requested_outputs if output in OUTPUT_CHOICES]
    summary = {
        'rows_used_for_modeling': sum(
            row.get('__target') is not None
            and (
                not resolved_group_column
                or row.get('__group') is not None
            )
            for row in model_rows
        ) if target else len(rows),
        'rows_missing_target': sum(
            row.get('__target') is None for row in rows
        ) if target else 0,
        'best_model': model_summary.get('best_model'),
        'validation_method': model_summary.get('validation_method'),
        'validation_strategy': model_summary.get('validation_strategy', 'RANDOM'),
        'time_column': model_summary.get('time_column'),
        'group_column': model_summary.get('group_column'),
        'rows_missing_group': (
            sum(
                row.get('__target') is not None
                and row.get('__group') is None
                for row in model_rows
            )
            if resolved_group_column
            else 0
        ),
        'training_end': model_summary.get('training_end'),
        'validation_start': model_summary.get('validation_start'),
        'validation_end': model_summary.get('validation_end'),
        'selection_metric': (
            'rmse' if problem_type == 'REGRESSION'
            else 'balanced_accuracy' if problem_type == 'CLASSIFICATION'
            else 'descriptive outlier profile'
        ),
        'sklearn_available': sklearn_available,
    }
    analysis_manifest = {
        'engine': 'Greenline Analytics data pipeline',
        'engine_version': PIPELINE_ENGINE_VERSION,
        'created_at': datetime.now().astimezone().isoformat(),
        'random_seed': 42,
        'runtime': {
            'python': platform.python_version(),
            'django': _installed_version('Django'),
            'scikit_learn': _installed_version('scikit-learn'),
            'scipy': _installed_version('scipy'),
        },
        'dataset_summary': {
            'rows': profile['rows'],
            'columns': profile['columns'],
            'column_types': profile['dtypes'],
        },
        'analysis': {
            'target_column': target or None,
            'problem_type': problem_type,
            'validation_strategy': validation_strategy,
            'time_column': resolved_time_column or None,
            'group_column': resolved_group_column or None,
            'cleaning_recipe': cleaning_recipe,
            'selected_outputs': outputs,
        },
    }
    result_payload = {
        'summary': summary,
        'model_summary': model_summary,
        'validation_agreement': validation_agreement,
        'feature_importances': importances[:20],
        'residual_stats': residual_stats,
        'chart_specs': [],
    }
    if 'charts' in outputs:
        result_payload['chart_specs'] = _chart_specs(
            profile,
            rows,
            numeric_features,
            models,
            problem_type,
            residual_stats,
            target,
        )
    if 'cleaned_preview' in outputs:
        preview_columns = list(headers)
        engineered_columns = [
            name for name in rows[0]
            if name not in headers and name != '__target'
        ]
        preview_columns.extend(engineered_columns[:MAX_PREVIEW_COLUMNS - len(headers)])
        preview_columns = preview_columns[:MAX_PREVIEW_COLUMNS]
        result_payload['cleaned_preview'] = {
            'columns': preview_columns,
            'rows': [
                [_to_preview_value(row.get(name)) for name in preview_columns]
                for row in rows[:MAX_PREVIEW_ROWS]
            ],
            'row_limit': MAX_PREVIEW_ROWS,
            'column_limit': MAX_PREVIEW_COLUMNS,
        }

    report = _build_report(
        profile,
        cleaning_recipe,
        eda_summary,
        models,
        model_summary,
        target,
        problem_type,
        sklearn_available,
    )
    if 'report' not in outputs:
        report = ''
    else:
        report += (
            '\n\n## Reproducibility\n'
            f"- Analysis engine: {analysis_manifest['engine_version']}\n"
            f"- Random seed: {analysis_manifest['random_seed']}\n"
            f"- Validation strategy: {validation_strategy}\n"
            '- The original CSV is not included in this report or manifest.'
        )
    return {
        'target_column': target,
        'problem_type': problem_type,
        'raw_profile': profile,
        'cleaning_recipe': cleaning_recipe,
        'recommended_models': models,
        'results_payload': result_payload,
        'report_markdown': report,
        'analysis_manifest': analysis_manifest,
        'selected_outputs': outputs,
    }
