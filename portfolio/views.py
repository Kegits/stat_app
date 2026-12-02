import hashlib
import hmac
import csv
import html
import io
import json
import logging
import os
import re
import secrets
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.models import User
from django.core.exceptions import RequestDataTooBig
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.urls import reverse, reverse_lazy
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import ListView, DetailView, CreateView, UpdateView, DeleteView

from .access import has_active_pro
from .forms import (
    AnalysisGuideForm,
    CommentForm,
    DatasetUploadForm,
    PeerChallengeForm,
    PipelineUploadForm,
    ProCheckoutForm,
    StatisticalAnalysisForm,
)
from .mentions import MENTION_PATTERN
from .model_schema import InputSchemaError, normalize_input_schema
from .scoring import (
    ModelArtifactError,
    ModelInferenceError,
    ModelInputError,
    score_model as run_model_score,
)
from .models import (
    AnalysisPost,
    AnalysisRun,
    Dataset,
    ModelArtifact,
    MentionNotification,
    PeerChallenge,
    Post,
    PostComment,
    ProcessedProPayment,
    ProSubscription,
)
from .pipeline_service import (
    MAX_PIPELINE_FILE_BYTES,
    MAX_PREVIEW_COLUMNS,
    MAX_PREVIEW_ROWS,
    PipelineError,
)
from .statistical_service import run_statistical_analysis
from .services import CSVProfileError, profile_csv

logger = logging.getLogger(__name__)

# Create your views here.
# <app>/<model>_<viewtype>.html


class AnalysisFeedView(ListView):
    model = AnalysisPost
    template_name = 'portfolio/home.html'
    context_object_name = 'analyses'
    paginate_by = 5

    def get_queryset(self):
        queryset = AnalysisPost.objects.select_related('author').prefetch_related(
            'datasets',
        ).annotate(
            open_challenge_count=Count(
                'challenges',
                filter=Q(challenges__resolved_in_version__isnull=True),
            ),
            resolved_challenge_count=Count(
                'challenges',
                filter=Q(challenges__resolved_in_version__isnull=False),
            ),
        )
        domain = self.request.GET.get('domain', '')
        if domain in AnalysisPost.Domain.values:
            queryset = queryset.filter(domain=domain)
        search = self.request.GET.get('q', '').strip()
        if search:
            queryset = queryset.filter(
                Q(title__icontains=search)
                | Q(key_claim__icontains=search)
                | Q(uncertainty_summary__icontains=search)
                | Q(body__icontains=search)
            )
        sort = self.request.GET.get('sort', 'newest')
        if sort == 'oldest':
            return queryset.order_by('created_at')
        if sort == 'most_challenged':
            return queryset.order_by('-open_challenge_count', '-created_at')
        return queryset.order_by('-created_at')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['domains'] = AnalysisPost.Domain.choices
        context['selected_domain'] = self.request.GET.get('domain', '')
        context['search_query'] = self.request.GET.get('q', '')
        context['selected_sort'] = self.request.GET.get('sort', 'newest')
        context['challenge_totals'] = PeerChallenge.objects.aggregate(
            open_count=Count('pk', filter=Q(resolved_in_version__isnull=True)),
            resolved_count=Count('pk', filter=Q(resolved_in_version__isnull=False)),
        )
        return context


class StoryListView(ListView):
    model = Post
    template_name = 'portfolio/story_feed.html'
    context_object_name = 'posts'
    ordering = ['-date_posted']
    paginate_by = 5

    def get_queryset(self):
        return (
            Post.objects.select_related('author', 'author__profile')
            .annotate(
                comment_count=Count('comments'),
                latest_comment_at=Max('comments__created_at'),
            )
            .order_by(*self.ordering)
        )


class UserPostListView(ListView):
    model = Post
    template_name = 'portfolio/user_posts.html'
    context_object_name = 'posts'
    paginate_by = 5

    def get_queryset(self):
        self.profile_user = get_object_or_404(
            User.objects.select_related('profile'),
            username=self.kwargs.get('username'),
        )
        return (
            Post.objects.filter(author=self.profile_user)
            .select_related('author', 'author__profile')
            .annotate(
                comment_count=Count('comments'),
                latest_comment_at=Max('comments__created_at'),
            )
            .order_by('-date_posted')
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['profile'] = self.profile_user.profile
        return context


class PostDetailView(DetailView):
    model = Post

    def get_queryset(self):
        return Post.objects.prefetch_related(
            'comments__author',
            'comments__mentions',
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['comment_form'] = kwargs.get('comment_form') or CommentForm()
        return context


class AnalysisDetailView(DetailView):
    model = AnalysisPost
    template_name = 'portfolio/analysis_detail.html'
    slug_field = 'slug'
    slug_url_kwarg = 'slug'

    def get_queryset(self):
        return AnalysisPost.objects.select_related('author').prefetch_related(
            'challenges__challenger',
            'model_artifacts',
            'datasets',
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['challenge_form'] = kwargs.get(
            'challenge_form',
            PeerChallengeForm(),
        )
        challenges = self.object.challenges.all()
        context['open_challenges'] = challenges.filter(
            resolved_in_version__isnull=True,
        )
        context['resolved_challenges'] = challenges.filter(
            resolved_in_version__isnull=False,
        )
        context['model_artifacts'] = self.object.model_artifacts.all()
        context['has_pro_access'] = has_active_pro(self.request.user)
        return context


@login_required
@require_POST
def score_analysis_model(request, slug, artifact_id):
    artifact = get_object_or_404(
        ModelArtifact.objects.select_related('post'),
        pk=artifact_id,
        post__slug=slug,
    )
    try:
        body = request.body
    except RequestDataTooBig:
        return JsonResponse({'error': 'Model input payload is too large.'}, status=413)
    if len(body) > 65536:
        return JsonResponse({'error': 'Model input payload is too large.'}, status=413)

    try:
        if request.content_type == 'application/json':
            submitted = json.loads(body)
        else:
            submitted = request.POST.dict()
            submitted.pop('csrfmiddlewaretoken', None)
            try:
                schema = {
                    field['name']: field
                    for field in normalize_input_schema(artifact)
                }
            except InputSchemaError as exc:
                raise ModelArtifactError(str(exc)) from exc
            for name, value in list(submitted.items()):
                feature = schema.get(name)
                if feature and feature['type'] == 'number':
                    try:
                        submitted[name] = float(value)
                    except ValueError as exc:
                        raise ModelInputError(f'"{name}" must be a finite number.') from exc
        result = run_model_score(artifact, submitted)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Submit valid JSON model inputs.'}, status=400)
    except ModelInputError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except ModelArtifactError:
        logger.exception('Unable to load model artifact %s.', artifact.pk)
        return JsonResponse(
            {'error': 'This model is temporarily unavailable.'},
            status=503,
        )
    except ModelInferenceError:
        logger.exception('Model artifact %s failed while scoring inputs.', artifact.pk)
        return JsonResponse(
            {'error': 'The model could not score these inputs.'},
            status=422,
        )
    result['disclaimer'] = {
        'training_data_scope': artifact.training_data_scope,
        'uncertainty': artifact.uncertainty_summary,
        'methodology': artifact.methodology_note,
    }
    return JsonResponse(result)


@login_required
@require_POST
def create_peer_challenge(request, slug):
    post = get_object_or_404(AnalysisPost, slug=slug)
    form = PeerChallengeForm(request.POST)
    if form.is_valid():
        challenge = form.save(commit=False)
        challenge.post = post
        challenge.challenger = request.user
        challenge.save()
        messages.success(request, 'Your peer challenge was submitted.')
        return redirect(post.get_absolute_url())

    detail_view = AnalysisDetailView()
    detail_view.object = post
    detail_view.request = request
    context = detail_view.get_context_data(object=post, challenge_form=form)
    return render(
        request,
        'portfolio/analysis_detail.html',
        context,
        status=400,
    )


def analysis_toolkit(request, slug):
    post = get_object_or_404(AnalysisPost, slug=slug)
    subscription = (
        getattr(request.user, 'pro_access', None)
        if request.user.is_authenticated
        else None
    )
    has_pro_access = has_active_pro(request.user)
    can_access_asset = not post.is_pro or has_pro_access
    return render(
        request,
        'portfolio/toolkit.html',
        {
            'post': post,
            'has_pro_access': has_pro_access,
            'can_access_asset': can_access_asset,
            'subscription': subscription,
        },
    )


def pro_toolkits(request):
    return render(
        request,
        'portfolio/pro_toolkits.html',
        {'analyses': AnalysisPost.objects.filter(is_pro=True).only('title', 'slug', 'domain')},
    )


class DatasetListView(ListView):
    model = Dataset
    template_name = 'portfolio/dataset_list.html'
    context_object_name = 'datasets'
    paginate_by = 12

    def get_queryset(self):
        return Dataset.objects.select_related('uploader').order_by('-created_at')


def dataset_detail(request, slug):
    dataset = get_object_or_404(
        Dataset.objects.select_related('uploader'),
        slug=slug,
    )
    can_access_private_details = (
        not dataset.is_pro_only or has_active_pro(request.user)
    )
    schema_columns = []
    if can_access_private_details:
        missingness = (
            dataset.missingness_summary
            if isinstance(dataset.missingness_summary, dict)
            else {}
        )
        schema = (
            dataset.schema_summary
            if isinstance(dataset.schema_summary, dict)
            else {}
        )
        schema_columns = [
            {
                'name': name,
                'details': details,
                'missing': missingness.get(name, {}),
            }
            for name, details in schema.items()
            if isinstance(details, dict)
        ]
    return render(
        request,
        'portfolio/dataset_detail.html',
        {
            'dataset': dataset,
            'can_access_private_details': can_access_private_details,
            'schema_columns': schema_columns,
        },
    )


@login_required
def dataset_upload(request):
    if request.method == 'POST':
        try:
            form = DatasetUploadForm(request.POST, request.FILES)
            if form.is_valid():
                try:
                    summary = profile_csv(form.cleaned_data['file'])
                except CSVProfileError as exc:
                    form.add_error('file', str(exc))
                else:
                    base_slug = form.cleaned_data['slug'] or slugify(
                        form.cleaned_data['name']
                    ) or 'dataset'
                    slug = base_slug
                    suffix = 2
                    while Dataset.objects.filter(slug=slug).exists():
                        slug = f'{base_slug[:45]}-{suffix}'
                        suffix += 1
                    dataset = Dataset.objects.create(
                        name=form.cleaned_data['name'],
                        slug=slug,
                        uploader=request.user,
                        description=form.cleaned_data['description'],
                        source_notes=form.cleaned_data['source_notes'],
                        **summary,
                    )
                    messages.success(
                        request,
                        'The CSV was profiled. Its raw contents were not stored.',
                    )
                    return redirect(dataset.get_absolute_url())
        except RequestDataTooBig:
            form = DatasetUploadForm()
            form.add_error('file', 'CSV files must be 2 MB or smaller.')
    else:
        form = DatasetUploadForm()
    return render(request, 'portfolio/dataset_upload.html', {'form': form})


class DatasetDeleteView(LoginRequiredMixin, DeleteView):
    model = Dataset
    template_name = 'portfolio/dataset_confirm_delete.html'
    success_url = reverse_lazy('dataset-list')

    def get_queryset(self):
        return Dataset.objects.filter(uploader=self.request.user)


class PipelineRunHistoryView(LoginRequiredMixin, ListView):
    model = AnalysisRun
    template_name = 'portfolio/pipeline_history.html'
    context_object_name = 'runs'
    paginate_by = 10

    def get_queryset(self):
        return AnalysisRun.objects.filter(owner=self.request.user)


class PipelineRunDetailView(LoginRequiredMixin, DetailView):
    model = AnalysisRun
    template_name = 'portfolio/pipeline_detail.html'
    context_object_name = 'run'

    def get_queryset(self):
        return AnalysisRun.objects.filter(owner=self.request.user)

    def get_template_names(self):
        if self.object.workflow_type == AnalysisRun.WorkflowType.STATISTICAL:
            return ['portfolio/statistical_detail.html']
        return super().get_template_names()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        payload = self.object.results_payload
        if not isinstance(payload, dict):
            payload = {}
        outputs = set(self.object.selected_outputs or [])
        context['chart_specs'] = (
            payload.get('chart_specs', [])
            if 'charts' in outputs
            else []
        )
        context['cleaned_preview'] = (
            payload.get('cleaned_preview')
            if 'cleaned_preview' in outputs
            else None
        )
        raw_profile = self.object.raw_profile
        if not isinstance(raw_profile, dict):
            raw_profile = {}
        dtypes = raw_profile.get('dtypes', {})
        missingness = raw_profile.get('missingness_by_column', {})
        outliers = raw_profile.get('outlier_flags', {})
        context['profile_columns'] = [
            {
                'name': name,
                'dtype': dtype,
                'missing': missingness.get(name, {}),
                'outliers': outliers.get(name, {}),
            }
            for name, dtype in dtypes.items()
        ] if isinstance(dtypes, dict) else []
        context['show_report'] = 'report' in outputs
        context['report_html'] = (
            _report_as_fragment(self.object.report_markdown)
            if context['show_report']
            else ''
        )
        context['status_url'] = reverse(
            'pipeline-status',
            kwargs={'pk': self.object.pk},
        )
        return context


class PipelineRunDeleteView(LoginRequiredMixin, DeleteView):
    model = AnalysisRun
    template_name = 'portfolio/pipeline_confirm_delete.html'
    success_url = reverse_lazy('pipeline-history')

    def get_queryset(self):
        return AnalysisRun.objects.filter(owner=self.request.user)


@login_required
def pipeline_upload(request):
    if request.method == 'POST':
        try:
            form = PipelineUploadForm(request.POST, request.FILES)
            if form.is_valid():
                selected_outputs = form.cleaned_data['outputs']
                uploaded_file = form.cleaned_data['file']
                if uploaded_file is None:
                    uploaded_file = SimpleUploadedFile(
                        'pasted-data.csv',
                        form.cleaned_data['csv_text'].encode('utf-8'),
                        content_type='text/csv',
                    )
                source_csv = uploaded_file.read(MAX_PIPELINE_FILE_BYTES + 1)
                if len(source_csv) > MAX_PIPELINE_FILE_BYTES:
                    form.add_error('file', 'CSV files must be 3 MB or smaller.')
                    return render(
                        request,
                        'portfolio/pipeline_upload.html',
                        {'form': form},
                    )
                recipe = {
                    field_name: form.cleaned_data[field_name]
                    for field_name in (
                        'impute_missing',
                        'missing_indicators',
                        'group_rare_categories',
                        'scale_numeric',
                        'log_transform',
                        'clip_outliers',
                        'derive_date_features',
                        'engineer_interactions',
                    )
                }
                run = AnalysisRun.objects.create(
                    owner=request.user,
                    title=form.cleaned_data['title'],
                    target_column=form.cleaned_data['target_column'],
                    workflow_type=AnalysisRun.WorkflowType.PIPELINE,
                    status=AnalysisRun.Status.PENDING,
                    selected_outputs=selected_outputs,
                    source_filename=uploaded_file.name,
                    source_csv=source_csv,
                    job_options={
                        'target_column': form.cleaned_data['target_column'],
                        'problem_type': form.cleaned_data['problem_type'],
                        'validation_strategy': form.cleaned_data['validation_strategy'],
                        'time_column': form.cleaned_data['time_column'],
                        'group_column': form.cleaned_data['group_column'],
                        'recipe': recipe,
                        'selected_outputs': selected_outputs,
                    },
                    progress_message='Waiting for a worker to start this analysis.',
                )
                messages.success(request, 'Your analysis was queued for processing.')
                return redirect(run.get_absolute_url())
        except RequestDataTooBig:
            form = PipelineUploadForm()
            form.add_error('file', 'The upload is too large to process.')
    else:
        initial = {}
        if request.GET.get('goal') == 'explore':
            initial['problem_type'] = 'UNSUPERVISED'
        form = PipelineUploadForm(initial=initial)
    return render(request, 'portfolio/pipeline_upload.html', {'form': form})


@login_required
def analysis_start(request):
    form = AnalysisGuideForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        goal = form.cleaned_data['goal']
        if goal == 'COMPARE_GROUPS':
            return redirect(
                f"{reverse('statistical-analysis')}?analysis_type=GROUP_COMPARISON"
            )
        if goal == 'RELATIONSHIP':
            return redirect(
                f"{reverse('statistical-analysis')}?analysis_type=CORRELATION"
            )
        if goal == 'PREDICT':
            return redirect(f"{reverse('pipeline-upload')}?goal=predict")
        return redirect(f"{reverse('pipeline-upload')}?goal=explore")
    return render(request, 'portfolio/analysis_start.html', {'form': form})


@login_required
def statistical_analysis(request):
    analysis_type = request.GET.get('analysis_type', '')
    valid_types = {
        choice[0]
        for choice in StatisticalAnalysisForm.ANALYSIS_TYPE_CHOICES
    }
    initial = (
        {'analysis_type': analysis_type}
        if analysis_type in valid_types
        else None
    )
    form = StatisticalAnalysisForm(
        request.POST if request.method == 'POST' else None,
        request.FILES if request.method == 'POST' else None,
        initial=initial,
    )
    if request.method == 'POST' and form.is_valid():
        try:
            result = run_statistical_analysis(
                form.cleaned_data['file'],
                analysis_type=form.cleaned_data['analysis_type'],
                outcome_columns=form.cleaned_data['outcome_columns'],
                group_column=form.cleaned_data['group_column'],
                test=form.cleaned_data['test'],
                correlation_method=form.cleaned_data['correlation_method'],
                column_a=form.cleaned_data['column_a'],
                column_b=form.cleaned_data['column_b'],
            )
        except PipelineError as exc:
            form.add_error(None, str(exc))
        except Exception:
            logger.exception(
                'Unexpected statistical analysis failure for user %s.',
                request.user.pk,
            )
            form.add_error(
                None,
                'An unexpected processing error occurred. Check the CSV and try again.',
            )
        else:
            run = AnalysisRun.objects.create(
                owner=request.user,
                title=form.cleaned_data['title'],
                workflow_type=AnalysisRun.WorkflowType.STATISTICAL,
                status=AnalysisRun.Status.COMPLETED,
                problem_type='STATISTICAL',
                raw_profile=result['raw_profile'],
                results_payload={
                    'statistical_analysis': result['result'],
                },
                selected_outputs=['report'],
                report_markdown=result['report_markdown'],
                analysis_manifest=result['manifest'],
            )
            messages.success(request, 'Your statistical analysis is ready.')
            return redirect(run.get_absolute_url())
    return render(
        request,
        'portfolio/statistical_upload.html',
        {'form': form},
    )


@login_required
@require_GET
def pipeline_run_status(request, pk):
    run = get_object_or_404(
        AnalysisRun.objects.filter(owner=request.user),
        pk=pk,
        workflow_type=AnalysisRun.WorkflowType.PIPELINE,
    )
    return JsonResponse({
        'status': run.status,
        'status_display': run.get_status_display(),
        'progress_message': run.progress_message,
        'error_message': run.error_message,
    })


@login_required
@require_GET
def download_analysis_manifest(request, pk):
    run = get_object_or_404(
        AnalysisRun,
        pk=pk,
        owner=request.user,
        status=AnalysisRun.Status.COMPLETED,
    )
    if not run.analysis_manifest:
        raise Http404('No reproducibility manifest is available for this run.')
    content = json.dumps(
        run.analysis_manifest,
        ensure_ascii=False,
        indent=2,
        allow_nan=False,
    )
    response = HttpResponse(content, content_type='application/json; charset=utf-8')
    response['Content-Disposition'] = (
        f'attachment; filename="{slugify(run.title) or "analysis"}-manifest.json"'
    )
    return response


def _pipeline_run_for_download(request, pk):
    run = get_object_or_404(
        AnalysisRun,
        pk=pk,
        owner=request.user,
        status=AnalysisRun.Status.COMPLETED,
    )
    return run


def _report_as_fragment(markdown_text):
    rendered = []
    in_list = False
    in_section = False
    for line in markdown_text.splitlines():
        escaped = str(html.escape(line))
        escaped = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', escaped)
        if line.startswith('# '):
            if in_list:
                rendered.append('</ul>')
                in_list = False
            if in_section:
                rendered.append('</section>')
                in_section = False
            rendered.append(f'<h1>{escaped[2:]}</h1>')
        elif line.startswith('## '):
            if in_list:
                rendered.append('</ul>')
                in_list = False
            if in_section:
                rendered.append('</section>')
            rendered.append('<section class="pipeline-report-section">')
            in_section = True
            rendered.append(f'<h2>{escaped[3:]}</h2>')
        elif line.startswith('- '):
            if not in_list:
                rendered.append('<ul>')
                in_list = True
            rendered.append(f'<li>{escaped[2:]}</li>')
        elif line.startswith('|'):
            if in_list:
                rendered.append('</ul>')
                in_list = False
            rendered.append(f'<p class="table-row">{escaped}</p>')
        elif line.strip():
            if in_list:
                rendered.append('</ul>')
                in_list = False
            rendered.append(f'<p>{escaped}</p>')
        elif in_list:
            rendered.append('</ul>')
            in_list = False
    if in_list:
        rendered.append('</ul>')
    if in_section:
        rendered.append('</section>')
    return ''.join(rendered)


def _report_as_html(markdown_text):
    body = _report_as_fragment(markdown_text)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Analysis run report</title><style>'
        'body{max-width:900px;margin:3rem auto;padding:0 1.25rem;color:#18251f;'
        'font:16px/1.65 system-ui,sans-serif;background:#f7f8f3}'
        'h1,h2{color:#105b38}article{display:grid;'
        'grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem;padding:2rem;'
        'background:#fff;border-radius:1rem}'
        'article>h1{grid-column:1/-1;margin:0}'
        'article>section{min-width:0;padding:1rem;border:1px solid #e4e9e1;'
        'border-radius:.9rem;background:#f7f8f3}'
        'article>section h2{margin:.25rem 0 .65rem}'
        '.table-row{font-family:ui-monospace,monospace;font-size:.88rem}'
        '@media(max-width:640px){article{grid-template-columns:1fr}}'
        '</style></head><body><article>' + body + '</article></body></html>'
    )


@login_required
def download_pipeline_report_markdown(request, pk):
    run = _pipeline_run_for_download(request, pk)
    if 'report' not in run.selected_outputs:
        raise Http404
    response = HttpResponse(run.report_markdown, content_type='text/markdown; charset=utf-8')
    response['Content-Disposition'] = (
        f'attachment; filename="{slugify(run.title) or "analysis-report"}.md"'
    )
    return response


@login_required
def download_pipeline_report_html(request, pk):
    run = _pipeline_run_for_download(request, pk)
    if 'report' not in run.selected_outputs:
        raise Http404
    response = HttpResponse(
        _report_as_html(run.report_markdown),
        content_type='text/html; charset=utf-8',
    )
    response['Content-Disposition'] = (
        f'attachment; filename="{slugify(run.title) or "analysis-report"}.html"'
    )
    return response


def _csv_safe_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


@login_required
def download_pipeline_cleaned_csv(request, pk):
    run = _pipeline_run_for_download(request, pk)
    if 'cleaned_preview' not in run.selected_outputs:
        raise Http404
    payload = run.results_payload
    preview = payload.get('cleaned_preview') if isinstance(payload, dict) else None
    if not isinstance(preview, dict):
        raise Http404
    columns = preview.get('columns', [])[:MAX_PREVIEW_COLUMNS]
    rows = preview.get('rows', [])[:MAX_PREVIEW_ROWS]
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow([_csv_safe_cell(column) for column in columns])
    for row in rows:
        writer.writerow([_csv_safe_cell(value) for value in row[:len(columns)]])
    response = HttpResponse(output.getvalue(), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = (
        f'attachment; filename="{slugify(run.title) or "cleaned-sample"}-sample.csv"'
    )
    return response


@login_required
def pro_checkout(request):
    form = ProCheckoutForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        now = timezone.now()
        subscription, _ = ProSubscription.objects.get_or_create(
            user=request.user,
            defaults={
                'provider': form.cleaned_data['provider'],
                'reference': secrets.token_urlsafe(24),
                'expires_at': now,
            },
        )
        subscription.provider = form.cleaned_data['provider']
        subscription.reference = secrets.token_urlsafe(24)
        if subscription.expires_at <= now:
            subscription.is_active = False
            subscription.expires_at = now
        subscription.save()
        return render(
            request,
            'portfolio/pro_checkout.html',
            {
                'form': form,
                'checkout_reference': subscription.reference,
                'provider': subscription.get_provider_display(),
            },
        )
    return render(request, 'portfolio/pro_checkout.html', {'form': form})


def _activate_subscription(provider, checkout_reference, transaction_reference):
    with transaction.atomic():
        try:
            subscription = ProSubscription.objects.select_for_update().get(
                reference=checkout_reference,
            )
        except ProSubscription.DoesNotExist:
            return False
        _, created = ProcessedProPayment.objects.get_or_create(
            provider=provider,
            transaction_reference=transaction_reference,
            defaults={'subscription': subscription},
        )
        if not created:
            return True

        now = timezone.now()
        subscription.expires_at = max(subscription.expires_at, now) + timedelta(days=30)
        subscription.is_active = True
        subscription.save(update_fields=['is_active', 'expires_at'])
    return True


@csrf_exempt
@require_POST
def pro_payment_webhook(request, provider):
    if provider == ProSubscription.Provider.PAYSTACK:
        secret = os.environ.get('PAYSTACK_SECRET_KEY')
        signature = request.headers.get('X-Paystack-Signature', '')
        if not secret:
            logger.error('PAYSTACK_SECRET_KEY is not configured.')
            return HttpResponse('Payment verification is not configured.', status=503)
        expected = hmac.new(
            secret.encode('utf-8'),
            request.body,
            hashlib.sha512,
        ).hexdigest()
        if not signature or not hmac.compare_digest(signature, expected):
            return HttpResponseForbidden('Invalid payment signature.')
        try:
            payload = json.loads(request.body)
            if not isinstance(payload, dict) or not isinstance(payload.get('data'), dict):
                return HttpResponse('Invalid payment payload.', status=400)
            payment = payload['data']
            if (
                payload.get('event') != 'charge.success'
                or payment.get('status') != 'success'
            ):
                return HttpResponse('Payment event ignored.', status=200)
            checkout_reference = payment['reference']
            transaction_reference = str(payment.get('id') or checkout_reference)
        except (json.JSONDecodeError, KeyError, TypeError):
            return HttpResponse('Invalid payment payload.', status=400)
    elif provider == ProSubscription.Provider.MPESA:
        callback_token = os.environ.get('MPESA_CALLBACK_TOKEN')
        if not callback_token:
            logger.error('MPESA_CALLBACK_TOKEN is not configured.')
            return HttpResponse('Payment verification is not configured.', status=503)
        authorization = request.headers.get('Authorization', '')
        expected_authorization = f'Bearer {callback_token}'
        if not hmac.compare_digest(authorization, expected_authorization):
            return HttpResponseForbidden('Invalid payment callback token.')
        try:
            payload = json.loads(request.body)
            callback = payload['Body']['stkCallback']
            if callback['ResultCode'] != 0:
                return HttpResponse('Payment event ignored.', status=200)
            metadata = callback['CallbackMetadata']['Item']
            values = {item['Name']: item.get('Value') for item in metadata}
            checkout_reference = values['AccountReference']
            transaction_reference = str(values['MpesaReceiptNumber'])
        except (json.JSONDecodeError, KeyError, TypeError):
            return HttpResponse('Invalid payment payload.', status=400)
    else:
        return JsonResponse({'error': 'Unsupported payment provider.'}, status=404)

    if (
        not isinstance(checkout_reference, str)
        or not checkout_reference
        or not isinstance(transaction_reference, str)
        or not transaction_reference
        or len(checkout_reference) > 120
        or len(transaction_reference) > 120
    ):
        return HttpResponse('Missing payment reference.', status=400)
    if not _activate_subscription(provider, checkout_reference, transaction_reference):
        return HttpResponse('Unknown checkout reference.', status=404)
    return HttpResponse('Payment verified.', status=200)


class PostCreateView(LoginRequiredMixin, CreateView):
    model = Post
    fields = ['title', 'content']

    def form_valid(self, form):
        form.instance.author = self.request.user
        return super().form_valid(form)
    

class PostUpdateView(LoginRequiredMixin, UserPassesTestMixin, UpdateView):
    model = Post
    fields = ['title', 'content']

    def form_valid(self, form):
        form.instance.author = self.request.user
        return super().form_valid(form)
    
    def test_func(self):
        post = self.get_object()
        if self.request.user == post.author:
            return True
        return False

class PostDeleteView(LoginRequiredMixin, UserPassesTestMixin, DeleteView):
    model = Post
    success_url ='/'

    def test_func(self):
        post = self.get_object()
        if self.request.user == post.author:
            return True
        return False


def about(request):
    return render(request, 'portfolio/about.html', {'title':'About'})


@require_GET
def comment_preview(request, pk):
    post = get_object_or_404(
        Post.objects.annotate(comment_count=Count('comments')),
        pk=pk,
    )
    comments = (
        PostComment.objects.filter(post=post)
        .select_related('author', 'author__profile')
        .prefetch_related('mentions')
        .order_by('-created_at')[:3]
    )
    return render(
        request,
        'portfolio/_comment_preview.html',
        {'post': post, 'comments': comments},
    )


@login_required
@require_POST
def create_comment(request, pk):
    post = get_object_or_404(Post, pk=pk)
    form = CommentForm(request.POST)
    if not form.is_valid():
        return render(
            request,
            'portfolio/post_detail.html',
            {
                'object': post,
                'comment_form': form,
            },
            status=400,
        )

    comment = form.save(commit=False)
    comment.post = post
    comment.author = request.user
    comment.body = comment.body.strip()
    if not comment.body:
        form.add_error('body', 'Write a comment before posting.')
        return render(
            request,
            'portfolio/post_detail.html',
            {
                'object': post,
                'comment_form': form,
            },
            status=400,
        )

    mentioned_usernames = {
        match.group(1)
        for match in MENTION_PATTERN.finditer(comment.body)
    }

    with transaction.atomic():
        comment.save()
        mentioned_users = list(
            User.objects.filter(
                username__in=mentioned_usernames,
                is_active=True,
            )
        )
        comment.mentions.set(mentioned_users)
        MentionNotification.objects.bulk_create(
            [
                MentionNotification(recipient=mentioned_user, comment=comment)
                for mentioned_user in mentioned_users
                if mentioned_user != request.user
            ]
        )

    messages.success(request, 'Your comment was posted.')
    return redirect(post.get_absolute_url())


@login_required
def notifications(request):
    user_notifications = (
        MentionNotification.objects.filter(recipient=request.user)
        .select_related('comment__post', 'comment__author')
        .prefetch_related('comment__mentions')
    )
    return render(
        request,
        'portfolio/notifications.html',
        {'notifications': user_notifications[:100]},
    )


@login_required
@require_POST
def open_notification(request, pk):
    notification = get_object_or_404(
        MentionNotification.objects.filter(recipient=request.user)
        .select_related('comment__post'),
        pk=pk,
    )
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=['read_at'])
    return redirect(notification.comment.post.get_absolute_url())