import math
import pickle
from functools import lru_cache
from pathlib import Path

import joblib
from django.conf import settings

from .model_schema import InputSchemaError, normalize_input_schema


class ModelInputError(ValueError):
    pass


class ModelArtifactError(RuntimeError):
    pass


class ModelInferenceError(RuntimeError):
    pass


def _is_number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def validate_model_inputs(artifact, submitted):
    try:
        fields = normalize_input_schema(artifact)
    except InputSchemaError as exc:
        raise ModelArtifactError(str(exc)) from exc
    if not isinstance(submitted, dict):
        raise ModelInputError('Submit model inputs as a JSON object.')

    feature_names = {field['name'] for field in fields}
    if set(submitted) - feature_names:
        raise ModelInputError('One or more submitted features are not accepted.')

    defaults = {
        field['name']: field['value']
        for field in fields
        if field['value'] is not None
    }
    values = {**defaults, **submitted}
    missing = feature_names - set(values)
    if missing:
        raise ModelInputError(
            'Provide a value for each required feature: '
            + ', '.join(sorted(missing))
            + '.'
        )

    ordered_values = []
    for field in fields:
        name = field['name']
        value_type = field['type']
        value = values[name]

        if value_type == 'number':
            minimum = field['minimum']
            maximum = field['maximum']
            if not _is_number(value):
                raise ModelInputError(f'"{name}" must be a finite number.')
            if minimum is not None and value < minimum:
                raise ModelInputError(f'"{name}" must be at least {minimum}.')
            if maximum is not None and value > maximum:
                raise ModelInputError(f'"{name}" must be no greater than {maximum}.')
        elif value_type == 'categorical':
            choices = field['choices']
            if not isinstance(value, str) or value not in choices:
                raise ModelInputError(
                    f'"{name}" must be one of: {", ".join(choices)}.'
                )
        ordered_values.append(value)
    return ordered_values


def _artifact_path(artifact):
    if not artifact.artifact_path:
        return None
    root = Path(settings.MODEL_ARTIFACT_ROOT).resolve()
    relative_path = Path(artifact.artifact_path)
    if (
        relative_path.is_absolute()
        or any(part in ('.', '..') for part in relative_path.parts)
        or relative_path.suffix.lower() != '.joblib'
    ):
        raise ModelArtifactError('The configured model artifact path is invalid.')

    path = (root / relative_path).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ModelArtifactError('The configured model artifact path is invalid.') from exc
    return path if path.is_file() else None


@lru_cache(maxsize=8)
def _load_cached_model(path, modified_ns, file_size, version):
    current_stat = Path(path).stat()
    if (
        not version
        or file_size <= 0
        or current_stat.st_mtime_ns != modified_ns
        or current_stat.st_size != file_size
    ):
        raise ValueError('Model artifact changed while it was being loaded.')
    return joblib.load(path)


def load_model(artifact):
    path = _artifact_path(artifact)
    if path is None:
        return None
    try:
        file_stat = path.stat()
        return _load_cached_model(
            str(path),
            file_stat.st_mtime_ns,
            file_stat.st_size,
            artifact.version,
        )
    except (EOFError, ImportError, OSError, pickle.UnpicklingError, ValueError) as exc:
        raise ModelArtifactError('The configured model artifact could not be loaded.') from exc


def _json_safe(value):
    if hasattr(value, 'tolist'):
        return _json_safe(value.tolist())
    if hasattr(value, 'item'):
        return _json_safe(value.item())
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ModelInferenceError('The model produced a non-finite result.')
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ModelInferenceError('The model produced an unsupported result.')
        return {key: _json_safe(item) for key, item in value.items()}
    raise ModelInferenceError('The model produced an unsupported result.')


def _first_row(value):
    if hasattr(value, 'tolist'):
        value = value.tolist()
    if isinstance(value, (list, tuple)):
        if not value:
            raise ModelInferenceError('The model returned no prediction.')
        return value[0]
    return value


def score_model(artifact, submitted):
    ordered_values = validate_model_inputs(artifact, submitted)
    model = load_model(artifact)
    if model is None:
        numeric_values = [
            value for value in ordered_values if _is_number(value)
        ]
        prediction = (
            sum(numeric_values) / len(numeric_values) if numeric_values else 0.0
        )
        return {
            'prediction': round(prediction, 6),
            'output_label': artifact.output_label,
            'demo_mode': True,
            'note': (
                'No model artifact file is available. This simple numeric-input average '
                'is a demonstration only, not a trained or calibrated prediction.'
            ),
        }

    predict = getattr(model, 'predict', None)
    if not callable(predict):
        raise ModelArtifactError('The configured artifact does not expose predict().')

    batch = [ordered_values]
    try:
        result = {'prediction': _json_safe(_first_row(predict(batch)))}

        predict_interval = getattr(model, 'predict_interval', None)
        if callable(predict_interval):
            result['interval'] = _json_safe(_first_row(predict_interval(batch)))

        risk_metrics = getattr(model, 'risk_metrics', None)
        if callable(risk_metrics):
            result['risk_metrics'] = _json_safe(risk_metrics(batch))

        predict_proba = getattr(model, 'predict_proba', None)
        if callable(predict_proba):
            result['probabilities'] = _json_safe(_first_row(predict_proba(batch)))
            classes = getattr(model, 'classes_', None)
            if classes is not None:
                result['classes'] = _json_safe(classes)
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        raise ModelInferenceError('The configured model could not score these inputs.') from exc
    result['output_label'] = artifact.output_label
    result['demo_mode'] = False
    return result
