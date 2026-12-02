import csv
import io
import math
from pathlib import Path


MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CSV_ROWS = 5000
MAX_CSV_COLUMNS = 200
_MISSING_VALUES = {'', 'na', 'n/a', 'null', 'none', 'nan'}


class CSVProfileError(ValueError):
    pass


def _is_missing(value):
    return value.strip().casefold() in _MISSING_VALUES


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _quantile(sorted_values, quantile):
    position = (len(sorted_values) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_values[lower]
    fraction = position - lower
    return sorted_values[lower] * (1 - fraction) + sorted_values[upper] * fraction


def profile_csv(uploaded_file):
    try:
        return _profile_csv(uploaded_file)
    finally:
        close = getattr(uploaded_file, 'close', None)
        if callable(close):
            close()


def _profile_csv(uploaded_file):
    filename = getattr(uploaded_file, 'name', '')
    if Path(filename).suffix.casefold() != '.csv':
        raise CSVProfileError('Upload a file with the .csv extension.')

    size = getattr(uploaded_file, 'size', None)
    if size is not None and size > MAX_CSV_BYTES:
        raise CSVProfileError('CSV files must be 2 MB or smaller.')

    content = uploaded_file.read(MAX_CSV_BYTES + 1)
    if len(content) > MAX_CSV_BYTES:
        raise CSVProfileError('CSV files must be 2 MB or smaller.')
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise CSVProfileError('CSV files must use UTF-8 encoding.') from exc

    reader = csv.reader(io.StringIO(text, newline=''), strict=True)
    try:
        headers = next(reader, None)
        if not headers:
            raise CSVProfileError('The CSV file must include a header row.')
        headers = [header.strip() for header in headers]
        if (
            len(headers) > MAX_CSV_COLUMNS
            or any(not header for header in headers)
            or len(set(headers)) != len(headers)
        ):
            raise CSVProfileError(
                'CSV columns must have unique, non-empty names (up to 200 columns).'
            )

        columns = [[] for _ in headers]
        row_count = 0
        for row in reader:
            if not row:
                continue
            if len(row) != len(headers):
                raise CSVProfileError('Every data row must match the header column count.')
            row_count += 1
            if row_count > MAX_CSV_ROWS:
                raise CSVProfileError('CSV files may contain at most 5,000 data rows.')
            for values, value in zip(columns, row):
                values.append(value)
    except csv.Error as exc:
        raise CSVProfileError('The CSV file is malformed.') from exc

    missingness_summary = {}
    schema_summary = {}
    for name, values in zip(headers, columns):
        missing_count = sum(_is_missing(value) for value in values)
        observed = [value for value in values if not _is_missing(value)]
        missingness_summary[name] = {
            'missing_count': missing_count,
            'missing_percentage': (
                round(missing_count / row_count * 100, 2) if row_count else 0
            ),
        }

        numeric_values = [_number(value) for value in observed]
        if observed and all(value is not None for value in numeric_values):
            ordered = sorted(numeric_values)
            is_integer = all(value.is_integer() for value in ordered)
            schema_summary[name] = {
                'type': 'integer' if is_integer else 'number',
                'non_missing_count': len(ordered),
                'min': ordered[0],
                'median': _quantile(ordered, 0.5),
                'max': ordered[-1],
                'p95': _quantile(ordered, 0.95),
                'p99': _quantile(ordered, 0.99),
            }
        else:
            schema_summary[name] = {
                'type': 'categorical' if observed else 'unknown',
                'non_missing_count': len(observed),
                'unique_count': len(set(observed)),
            }

    return {
        'row_count': row_count,
        'column_count': len(headers),
        'schema_summary': schema_summary,
        'missingness_summary': missingness_summary,
    }
