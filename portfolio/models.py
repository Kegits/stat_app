from django.db import models
from django.utils import timezone
from django.contrib.auth.models import User
from django.urls import reverse


# Create your models here.
class Dataset(models.Model):
    name = models.CharField(max_length=200)
    slug = models.SlugField(unique=True)
    uploader = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='uploaded_datasets',
    )
    description = models.TextField()
    source_notes = models.TextField(blank=True)
    file_url = models.URLField(blank=True)
    row_count = models.PositiveIntegerField(default=0)
    column_count = models.PositiveIntegerField(default=0)
    schema_summary = models.JSONField(default=dict)
    missingness_summary = models.JSONField(default=dict)
    is_pro_only = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    @property
    def missing_percentage(self):
        total_cells = self.row_count * self.column_count
        if not total_cells or not isinstance(self.missingness_summary, dict):
            return 0
        missing_count = sum(
            detail.get('missing_count', 0)
            for detail in self.missingness_summary.values()
            if isinstance(detail, dict)
        )
        return round(missing_count / total_cells * 100, 2)

    def get_absolute_url(self):
        return reverse('dataset-detail', kwargs={'slug': self.slug})


class AnalysisRun(models.Model):
    class WorkflowType(models.TextChoices):
        PIPELINE = 'PIPELINE', 'Data pipeline'
        STATISTICAL = 'STATISTICAL', 'Statistical analysis'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        RUNNING = 'RUNNING', 'Running'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'

    owner = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='pipeline_runs',
    )
    title = models.CharField(max_length=200)
    workflow_type = models.CharField(
        max_length=12,
        choices=WorkflowType.choices,
        default=WorkflowType.PIPELINE,
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
    )
    target_column = models.CharField(max_length=120, blank=True)
    problem_type = models.CharField(max_length=40, blank=True)
    raw_profile = models.JSONField(default=dict)
    cleaning_recipe = models.JSONField(default=dict)
    recommended_models = models.JSONField(default=list)
    results_payload = models.JSONField(default=dict)
    selected_outputs = models.JSONField(default=list)
    report_markdown = models.TextField(blank=True)
    error_message = models.TextField(blank=True)
    analysis_manifest = models.JSONField(default=dict)
    job_options = models.JSONField(default=dict, blank=True)
    source_filename = models.CharField(max_length=255, blank=True)
    source_csv = models.BinaryField(null=True, blank=True, editable=False)
    processing_started_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    progress_message = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.title} ({self.get_status_display()})'

    def get_absolute_url(self):
        return reverse('pipeline-detail', kwargs={'pk': self.pk})


class AnalysisPost(models.Model):
    class Domain(models.TextChoices):
        ACTUARIAL = 'ACTUARIAL', 'Actuarial Pricing & Reserving'
        TAIL_RISK = 'TAIL_RISK', 'Tail Risk & Extreme Values'
        UNCERTAINTY = 'UNCERTAINTY', 'Conformal & Uncertainty Quantification'
        CAUSAL = 'CAUSAL', 'Causal Inference & Proxy Fairness'
        TABULAR_ML = 'TABULAR_ML', 'Tabular ML & Distribution Shift'

    DOMAIN_CHOICES = Domain.choices

    title = models.CharField(max_length=220)
    slug = models.SlugField(unique=True)
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='analyses')
    domain = models.CharField(
        max_length=20,
        choices=DOMAIN_CHOICES,
        default=Domain.ACTUARIAL,
    )
    datasets = models.ManyToManyField(Dataset, blank=True, related_name='analyses')
    key_claim = models.CharField(max_length=300)
    uncertainty_summary = models.CharField(max_length=200)
    sample_window = models.CharField(max_length=120)
    assumptions = models.JSONField(default=list)
    scenario_grid = models.JSONField(default=dict, blank=True)
    limitations = models.TextField(blank=True)
    body = models.TextField()
    version = models.PositiveIntegerField(default=1)
    is_pro = models.BooleanField(default=False)
    pro_asset_url = models.URLField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse('analysis-detail', kwargs={'slug': self.slug})


class PeerChallenge(models.Model):
    class Category(models.TextChoices):
        LEAKAGE = 'LEAKAGE', 'Post-Selection / Data Leakage'
        DRIFT = 'DRIFT', 'Distribution / Covariate Shift'
        TAIL = 'TAIL', 'Tail Risk / Extreme Sensitivity'
        BIAS = 'BIAS', 'Unmeasured Confounding / Proxy Bias'
        MISSING = 'MISSING', 'Missingness / Data Quality'

    CHALLENGE_TYPES = Category.choices

    post = models.ForeignKey(
        AnalysisPost,
        on_delete=models.CASCADE,
        related_name='challenges',
    )
    challenger = models.ForeignKey(User, on_delete=models.CASCADE)
    category = models.CharField(max_length=15, choices=Category.choices)
    critique = models.TextField()
    proposed_check = models.TextField(blank=True)
    resolved_in_version = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.get_category_display()} challenge on {self.post}'


class ProSubscription(models.Model):
    class Provider(models.TextChoices):
        MPESA = 'MPESA', 'M-Pesa'
        PAYSTACK = 'PAYSTACK', 'Paystack'

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='pro_access',
    )
    is_active = models.BooleanField(default=False)
    provider = models.CharField(max_length=30, choices=Provider.choices)
    reference = models.CharField(max_length=120, unique=True)
    expires_at = models.DateTimeField()

    def __str__(self):
        return f'Pro access for {self.user}'


class ProcessedProPayment(models.Model):
    class Provider(models.TextChoices):
        MPESA = 'MPESA', 'M-Pesa'
        PAYSTACK = 'PAYSTACK', 'Paystack'

    provider = models.CharField(max_length=10, choices=Provider.choices)
    transaction_reference = models.CharField(max_length=120)
    subscription = models.ForeignKey(
        ProSubscription,
        on_delete=models.PROTECT,
        related_name='payments',
    )
    processed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['provider', 'transaction_reference'],
                name='unique_processed_pro_payment',
            ),
        ]

    def __str__(self):
        return f'{self.provider} payment {self.transaction_reference}'


class ModelArtifact(models.Model):
    post = models.ForeignKey(
        AnalysisPost,
        on_delete=models.CASCADE,
        related_name='model_artifacts',
    )
    name = models.CharField(max_length=150)
    version = models.CharField(max_length=30, default='v1')
    model_type = models.CharField(max_length=100)
    artifact_path = models.CharField(max_length=255, blank=True)
    input_schema = models.JSONField(default=list)
    default_inputs = models.JSONField(default=dict, blank=True)
    output_label = models.CharField(
        max_length=120,
        default='Predicted Risk / Value',
    )
    methodology_note = models.TextField(blank=True)
    training_data_scope = models.CharField(max_length=300, blank=True, default='')
    uncertainty_summary = models.TextField(blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'version']

    def __str__(self):
        return f'{self.name} {self.display_version}'

    @property
    def display_version(self):
        return (
            self.version
            if self.version.startswith('v')
            else f'v{self.version}'
        )

    @property
    def analysis(self):
        return self.post

    @analysis.setter
    def analysis(self, value):
        self.post = value

    @property
    def input_fields(self):
        from .model_schema import InputSchemaError, normalize_input_schema

        try:
            return normalize_input_schema(self)
        except InputSchemaError:
            return []


class Post(models.Model):
    title = models.CharField(max_length=100)
    content = models.TextField()
    date_posted = models.DateTimeField(default=timezone.now)
    author = models.ForeignKey(User, on_delete=models.CASCADE)

    def __str__(self):
        return self.title
    
    def get_absolute_url(self):
        return reverse('post-detail', kwargs={'pk': self.pk})


class PostComment(models.Model):
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='post_comments',
    )
    body = models.CharField(max_length=2000)
    mentions = models.ManyToManyField(
        User,
        through='CommentMention',
        related_name='mentioned_in_comments',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f'Comment by {self.author} on {self.post}'


class CommentMention(models.Model):
    comment = models.ForeignKey(
        PostComment,
        on_delete=models.CASCADE,
        related_name='mention_links',
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='comment_mentions',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['comment', 'user'],
                name='unique_user_mention_per_comment',
            ),
        ]


class MentionNotification(models.Model):
    recipient = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='mention_notifications',
    )
    comment = models.ForeignKey(
        PostComment,
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['recipient', 'comment'],
                name='unique_mention_notification',
            ),
        ]

    def __str__(self):
        return f'Mention for {self.recipient} by {self.comment.author}'