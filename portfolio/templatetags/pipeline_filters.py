import math

from django import template

register = template.Library()

_METRIC_LABELS = {
    'accuracy': 'Accuracy',
    'balanced_accuracy': 'Balanced accuracy',
    'brier_score': 'Brier score',
    'clusters': 'Clusters found',
    'fit_rows': 'Rows used to fit',
    'silhouette_sample_size': 'Silhouette sample size',
    'silhouette_score': 'Silhouette score',
    'log_loss': 'Log loss',
    'macro_f1': 'Macro F1',
    'mae': 'Mean absolute error',
    'r2': 'R-squared',
    'rmse': 'Root mean squared error',
    'roc_auc': 'ROC AUC',
}


@register.filter
def metric_label(metric):
    value = str(metric)
    return _METRIC_LABELS.get(value, value.replace('_', ' ').capitalize())


@register.filter
def preview_value(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        return '—'
    if isinstance(value, int) or value.is_integer():
        return f'{int(value):,}'
    if abs(value) < 0.0001:
        return format(value, '.4g')
    return f'{value:,.4f}'.rstrip('0').rstrip('.')
