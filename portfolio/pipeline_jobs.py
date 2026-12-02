import logging
from datetime import timedelta

from django.db import connection, transaction
from django.db.models import F, Q
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from .models import AnalysisRun
from .pipeline_service import PipelineError, run_rugged_data_pipeline


logger = logging.getLogger(__name__)
MAX_PIPELINE_ATTEMPTS = 3
PIPELINE_JOB_LEASE = timedelta(minutes=30)
MAX_QUEUED_JOB_AGE = timedelta(days=1)


def _claim_next_run():
    now = timezone.now()
    stale_before = now - PIPELINE_JOB_LEASE
    expired_before = now - MAX_QUEUED_JOB_AGE
    AnalysisRun.objects.filter(
        workflow_type=AnalysisRun.WorkflowType.PIPELINE,
        status=AnalysisRun.Status.PENDING,
        created_at__lt=expired_before,
    ).update(
        status=AnalysisRun.Status.FAILED,
        error_message='The queued analysis expired before a worker could process it.',
        source_csv=None,
        progress_message='',
        updated_at=now,
    )
    with transaction.atomic():
        candidates = AnalysisRun.objects.filter(
            workflow_type=AnalysisRun.WorkflowType.PIPELINE,
        ).filter(
            Q(status=AnalysisRun.Status.PENDING)
            | Q(
                status=AnalysisRun.Status.RUNNING,
                processing_started_at__lt=stale_before,
            )
        ).order_by('created_at', 'pk')
        if connection.features.has_select_for_update_skip_locked:
            candidates = candidates.select_for_update(skip_locked=True)
        run = candidates.first()
        if not run:
            return None
        claim_filter = AnalysisRun.objects.filter(
            pk=run.pk,
            status=run.status,
        )
        if run.processing_started_at is None:
            claim_filter = claim_filter.filter(processing_started_at__isnull=True)
        else:
            claim_filter = claim_filter.filter(
                processing_started_at=run.processing_started_at,
            )
        if run.attempt_count >= MAX_PIPELINE_ATTEMPTS:
            updated = claim_filter.update(
                status=AnalysisRun.Status.FAILED,
                error_message=(
                    'The worker could not finish this analysis after several attempts. '
                    'Submit the CSV again or contact support.'
                ),
                source_csv=None,
                processing_started_at=None,
                progress_message='',
                updated_at=now,
            )
            if not updated:
                return None
            return None
        if run.source_csv is None:
            claim_filter.update(
                status=AnalysisRun.Status.FAILED,
                error_message='The queued CSV is unavailable. Submit the analysis again.',
                processing_started_at=None,
                progress_message='',
                updated_at=now,
            )
            return None
        claimed = claim_filter.update(
            status=AnalysisRun.Status.RUNNING,
            processing_started_at=now,
            attempt_count=F('attempt_count') + 1,
            progress_message='Processing the CSV and calculating results.',
            updated_at=now,
        )
        if not claimed:
            return None
        run.refresh_from_db()
        return {
            'pk': run.pk,
            'title': run.title,
            'source_filename': run.source_filename or 'analysis.csv',
            'source_csv': bytes(run.source_csv),
            'job_options': run.job_options,
        }


def _finish_run(run_id, fields):
    fields['updated_at'] = timezone.now()
    AnalysisRun.objects.filter(
        pk=run_id,
        workflow_type=AnalysisRun.WorkflowType.PIPELINE,
    ).update(**fields)


def process_next_pipeline_run():
    job = _claim_next_run()
    if not job:
        return False

    try:
        options = job['job_options']
        uploaded_file = SimpleUploadedFile(
            job['source_filename'],
            job['source_csv'],
            content_type='text/csv',
        )
        result = run_rugged_data_pipeline(
            uploaded_file,
            target_column=options.get('target_column', ''),
            recipe_overrides=options.get('recipe', {}),
            selected_outputs=options.get('selected_outputs', []),
            problem_type=options.get('problem_type', 'AUTO'),
            validation_strategy=options.get('validation_strategy', 'RANDOM'),
            time_column=options.get('time_column', ''),
            group_column=options.get('group_column', ''),
        )
    except PipelineError as exc:
        logger.info('Pipeline run %s rejected its CSV: %s', job['pk'], exc)
        _finish_run(job['pk'], {
            'status': AnalysisRun.Status.FAILED,
            'error_message': str(exc),
            'source_csv': None,
            'processing_started_at': None,
            'progress_message': '',
        })
    except Exception:
        logger.exception('Unexpected pipeline worker failure for run %s.', job['pk'])
        _finish_run(job['pk'], {
            'status': AnalysisRun.Status.FAILED,
            'error_message': (
                'An unexpected processing error occurred. Check the CSV and try again.'
            ),
            'source_csv': None,
            'processing_started_at': None,
            'progress_message': '',
        })
    else:
        _finish_run(job['pk'], {
            'target_column': result['target_column'],
            'problem_type': result['problem_type'],
            'raw_profile': result['raw_profile'],
            'cleaning_recipe': result['cleaning_recipe'],
            'recommended_models': result['recommended_models'],
            'results_payload': result['results_payload'],
            'report_markdown': result['report_markdown'],
            'selected_outputs': result['selected_outputs'],
            'analysis_manifest': result['analysis_manifest'],
            'status': AnalysisRun.Status.COMPLETED,
            'source_csv': None,
            'processing_started_at': None,
            'progress_message': '',
            'error_message': '',
        })
    return True
