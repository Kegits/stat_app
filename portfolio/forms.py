from pathlib import Path

from django import forms
from django.utils.text import slugify

from .models import PeerChallenge, PostComment
from .pipeline_service import MAX_PIPELINE_FILE_BYTES
from .services import MAX_CSV_BYTES


class CommentForm(forms.ModelForm):
    class Meta:
        model = PostComment
        fields = ['body']
        widgets = {
            'body': forms.Textarea(
                attrs={
                    'rows': 3,
                    'placeholder': 'Add to the conversation. Use @username to tag someone.',
                    'maxlength': PostComment._meta.get_field('body').max_length,
                }
            ),
        }


class PeerChallengeForm(forms.ModelForm):
    class Meta:
        model = PeerChallenge
        fields = ['category', 'critique', 'proposed_check']
        widgets = {
            'critique': forms.Textarea(
                attrs={
                    'rows': 4,
                    'placeholder': 'Identify a specific assumption, failure mode, or evidence gap.',
                }
            ),
            'proposed_check': forms.Textarea(
                attrs={
                    'rows': 3,
                    'placeholder': 'What diagnostic or sensitivity check would address it?',
                }
            ),
        }


class ProCheckoutForm(forms.Form):
    provider = forms.ChoiceField(
        choices=(
            ('PAYSTACK', 'Paystack'),
            ('MPESA', 'M-Pesa'),
        )
    )


class DatasetUploadForm(forms.Form):
    name = forms.CharField(max_length=200)
    slug = forms.SlugField(max_length=50, required=False)
    description = forms.CharField(widget=forms.Textarea(attrs={'rows': 4}))
    source_notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 3}),
    )
    file = forms.FileField(
        help_text='CSV only · maximum 2 MB, 5,000 data rows, and 200 columns.'
    )

    def clean_file(self):
        uploaded_file = self.cleaned_data['file']
        if uploaded_file.size > MAX_CSV_BYTES:
            raise forms.ValidationError('CSV files must be 2 MB or smaller.')
        if not uploaded_file.name.lower().endswith('.csv'):
            raise forms.ValidationError('Upload a file with the .csv extension.')
        return uploaded_file

    def clean_slug(self):
        slug = self.cleaned_data.get('slug', '').strip()
        return slug[:50] or slugify(self.cleaned_data.get('name', ''))[:50] or 'dataset'


class PipelineUploadForm(forms.Form):
    title = forms.CharField(
        max_length=200,
        required=False,
        help_text='Optional label for your private analysis run.',
    )
    file = forms.FileField(
        required=False,
        help_text=(
            'CSV only · maximum 3 MB, 5,000 data rows, 200 columns, '
            'and numeric magnitudes up to 1e75.'
        )
    )
    csv_text = forms.CharField(
        required=False,
        label='Or paste CSV data',
        widget=forms.Textarea(
            attrs={
                'rows': 8,
                'placeholder': 'column_a,column_b,target\n1,red,12\n2,blue,18',
                'spellcheck': 'false',
            }
        ),
        help_text='Paste the header and rows directly. The same size and row limits apply.',
    )
    target_column = forms.CharField(
        max_length=120,
        required=False,
        widget=forms.TextInput(
            attrs={
                'list': 'pipeline-target-options',
                'placeholder': 'e.g. Potability or target',
                'autocomplete': 'off',
            }
        ),
        help_text=(
            'Leave blank to detect common target names (such as target, outcome, '
            'or potability); otherwise choose a column for supervised modeling. '
            'If no common target is found, the workflow runs an unsupervised profile.'
        ),
    )
    problem_type = forms.ChoiceField(
        choices=(
            ('AUTO', 'Detect automatically'),
            ('REGRESSION', 'Regression — numeric target'),
            ('CLASSIFICATION', 'Classification — category or class target'),
            ('UNSUPERVISED', 'Unsupervised — no target'),
        ),
        required=False,
        initial='AUTO',
        help_text='Choose a task explicitly when automatic target detection is not appropriate.',
    )
    validation_strategy = forms.ChoiceField(
        choices=(
            ('RANDOM', 'Random / stratified split (default)'),
            ('TIME', 'Time-ordered split'),
            ('GROUP', 'Group-separated split'),
        ),
        required=False,
        initial='RANDOM',
        help_text=(
            'Choose time order for future prediction, or group separation when '
            'multiple rows belong to the same person, site, or entity.'
        ),
    )
    group_column = forms.CharField(
        max_length=120,
        required=False,
        widget=forms.TextInput(
            attrs={
                'list': 'pipeline-target-options',
                'placeholder': 'Choose a person, site, or group column',
                'autocomplete': 'off',
            }
        ),
        help_text=(
            'Rows with the same group stay together in training or validation. '
            'The group column is excluded as a model feature.'
        ),
    )
    time_column = forms.CharField(
        max_length=120,
        required=False,
        widget=forms.TextInput(
            attrs={
                'list': 'pipeline-target-options',
                'placeholder': 'Choose a date column',
                'autocomplete': 'off',
            }
        ),
        help_text=(
            'Select a date column with a valid date in every row. The latest dates '
            'are held out; equal dates stay together. No embargo gap is applied, '
            'so review labels that span future time windows.'
        ),
    )
    impute_missing = forms.BooleanField(required=False, initial=True)
    missing_indicators = forms.BooleanField(required=False, initial=True)
    group_rare_categories = forms.BooleanField(required=False, initial=True)
    scale_numeric = forms.BooleanField(required=False, initial=False)
    log_transform = forms.BooleanField(required=False, initial=False)
    clip_outliers = forms.BooleanField(required=False, initial=False)
    derive_date_features = forms.BooleanField(required=False, initial=True)
    engineer_interactions = forms.BooleanField(required=False, initial=True)
    outputs = forms.MultipleChoiceField(
        choices=(
            ('charts', 'Interactive charts'),
            ('report', 'Analytical report'),
            ('cleaned_preview', 'Cleaned sample preview and CSV download'),
        ),
        widget=forms.CheckboxSelectMultiple,
        initial=['charts', 'report', 'cleaned_preview'],
    )

    def clean_file(self):
        uploaded_file = self.cleaned_data.get('file')
        if not uploaded_file:
            return uploaded_file
        if Path(uploaded_file.name).suffix.casefold() != '.csv':
            raise forms.ValidationError('Upload a file with the .csv extension.')
        if uploaded_file.size > MAX_PIPELINE_FILE_BYTES:
            raise forms.ValidationError('CSV files must be 3 MB or smaller.')
        return uploaded_file

    def clean(self):
        cleaned_data = super().clean()
        uploaded_file = cleaned_data.get('file')
        csv_text = cleaned_data.get('csv_text', '')
        if bool(uploaded_file) == bool(csv_text.strip()):
            raise forms.ValidationError(
                'Provide either a CSV file or pasted CSV data, but not both.'
            )
        if len(csv_text.encode('utf-8')) > MAX_PIPELINE_FILE_BYTES:
            self.add_error('csv_text', 'Pasted CSV data must be 3 MB or smaller.')
        target_column = cleaned_data.get('target_column', '').strip()
        time_column = cleaned_data.get('time_column', '').strip()
        group_column = cleaned_data.get('group_column', '').strip()
        problem_type = cleaned_data.get('problem_type') or 'AUTO'
        validation_strategy = cleaned_data.get('validation_strategy') or 'RANDOM'
        cleaned_data['problem_type'] = problem_type
        cleaned_data['validation_strategy'] = validation_strategy
        if problem_type == 'UNSUPERVISED' and target_column:
            self.add_error(
                'target_column',
                'Clear the target column for an unsupervised analysis.',
            )
        elif problem_type in {'REGRESSION', 'CLASSIFICATION'} and not target_column:
            self.add_error(
                'target_column',
                'Choose a target column for supervised modeling.',
            )
        if validation_strategy == 'TIME':
            if not time_column:
                self.add_error(
                    'time_column',
                    'Choose a date column for time-ordered validation.',
                )
            elif target_column and time_column.casefold() == target_column.casefold():
                self.add_error(
                    'time_column',
                    'The time column must be different from the target column.',
                )
            if problem_type == 'UNSUPERVISED':
                self.add_error(
                    'validation_strategy',
                    'Time-ordered validation is available for supervised modeling only.',
                )
        elif validation_strategy == 'GROUP':
            if not group_column:
                self.add_error(
                    'group_column',
                    'Choose a group column for group-separated validation.',
                )
            elif target_column and group_column.casefold() == target_column.casefold():
                self.add_error(
                    'group_column',
                    'The group column must be different from the target column.',
                )
            if problem_type == 'UNSUPERVISED':
                self.add_error(
                    'validation_strategy',
                    'Group-separated validation is available for supervised modeling only.',
                )
        if cleaned_data and not cleaned_data.get('title'):
            cleaned_data['title'] = (
                Path(uploaded_file.name).stem[:200]
                if uploaded_file
                else 'Pasted CSV analysis'
            )
        return cleaned_data


class StatisticalAnalysisForm(forms.Form):
    GROUP_COMPARISON = 'GROUP_COMPARISON'
    CORRELATION = 'CORRELATION'
    CATEGORICAL_ASSOCIATION = 'CATEGORICAL_ASSOCIATION'
    ANALYSIS_TYPE_CHOICES = (
        (GROUP_COMPARISON, 'Compare two groups'),
        (CORRELATION, 'Measure a numeric relationship'),
        (CATEGORICAL_ASSOCIATION, 'Test categorical association'),
    )

    title = forms.CharField(max_length=200, required=False)
    file = forms.FileField(
        help_text='CSV only · maximum 3 MB, 5,000 data rows, and 200 columns.'
    )
    analysis_type = forms.ChoiceField(
        choices=ANALYSIS_TYPE_CHOICES,
        initial=GROUP_COMPARISON,
    )
    test = forms.ChoiceField(
        choices=(
            ('WELCH', 'Welch two-sample t-test'),
            ('MANN_WHITNEY', 'Mann–Whitney U test'),
        ),
        initial='WELCH',
        required=False,
    )
    correlation_method = forms.ChoiceField(
        choices=(
            ('PEARSON', 'Pearson — linear association'),
            ('SPEARMAN', 'Spearman — monotonic rank association'),
        ),
        initial='PEARSON',
        required=False,
    )
    outcome_columns = forms.CharField(
        required=False,
        max_length=1200,
        widget=forms.TextInput(
            attrs={
                'placeholder': 'e.g. premium, claim_amount',
                'autocomplete': 'off',
                'data-statistical-column': '',
            }
        ),
        help_text='Enter one or more numeric outcomes, separated by commas.',
    )
    group_column = forms.CharField(
        required=False,
        max_length=120,
        widget=forms.TextInput(
            attrs={
                'placeholder': 'e.g. treatment_group',
                'autocomplete': 'off',
                'data-statistical-column': '',
            }
        ),
    )
    column_a = forms.CharField(
        required=False,
        max_length=120,
        widget=forms.TextInput(attrs={
            'placeholder': 'First column',
            'autocomplete': 'off',
            'data-statistical-column': '',
        }),
    )
    column_b = forms.CharField(
        required=False,
        max_length=120,
        widget=forms.TextInput(attrs={
            'placeholder': 'Second column',
            'autocomplete': 'off',
            'data-statistical-column': '',
        }),
    )

    def clean_file(self):
        uploaded_file = self.cleaned_data['file']
        if Path(uploaded_file.name).suffix.casefold() != '.csv':
            raise forms.ValidationError('Upload a file with the .csv extension.')
        if uploaded_file.size > MAX_PIPELINE_FILE_BYTES:
            raise forms.ValidationError('CSV files must be 3 MB or smaller.')
        return uploaded_file

    def clean(self):
        cleaned_data = super().clean()
        analysis_type = cleaned_data.get('analysis_type')
        outcome_columns = cleaned_data.get('outcome_columns', '').strip()
        if analysis_type == self.GROUP_COMPARISON and not cleaned_data.get('test'):
            cleaned_data['test'] = 'WELCH'
        if analysis_type == self.CORRELATION and not cleaned_data.get('correlation_method'):
            cleaned_data['correlation_method'] = 'PEARSON'
        group_column = cleaned_data.get('group_column', '').strip()
        column_a = cleaned_data.get('column_a', '').strip()
        column_b = cleaned_data.get('column_b', '').strip()
        if analysis_type == self.GROUP_COMPARISON:
            if not outcome_columns:
                self.add_error('outcome_columns', 'Choose at least one numeric outcome.')
            if not group_column:
                self.add_error('group_column', 'Choose a two-level grouping column.')
        elif analysis_type in {
            self.CORRELATION,
            self.CATEGORICAL_ASSOCIATION,
        }:
            if not column_a:
                self.add_error('column_a', 'Choose the first column.')
            if not column_b:
                self.add_error('column_b', 'Choose the second column.')
            if column_a and column_b and column_a.casefold() == column_b.casefold():
                self.add_error('column_b', 'Choose a different second column.')
        if not cleaned_data.get('title'):
            uploaded_file = cleaned_data.get('file')
            cleaned_data['title'] = (
                f'{Path(uploaded_file.name).stem} statistical analysis'
                if uploaded_file
                else 'Statistical analysis'
            )[:200]
        return cleaned_data


class AnalysisGuideForm(forms.Form):
    goal = forms.ChoiceField(
        choices=(
            ('COMPARE_GROUPS', 'Compare a numeric outcome between two groups'),
            ('RELATIONSHIP', 'Measure a relationship between two columns'),
            ('PREDICT', 'Predict a numeric or categorical outcome'),
            ('EXPLORE', 'Explore data without a target'),
        ),
        widget=forms.RadioSelect,
        initial='COMPARE_GROUPS',
    )
