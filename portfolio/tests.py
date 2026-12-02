import hashlib
import hmac
import json
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import joblib
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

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
from .forms import (
    DatasetUploadForm,
    PipelineUploadForm,
    StatisticalAnalysisForm,
)
from .pipeline_service import (
    MAX_PIPELINE_FILE_BYTES,
    PipelineError,
    _bootstrap_holdout_intervals,
    _cross_validation_folds,
    _group_cross_validation_folds,
    _group_ordered_split_indices,
    _target_leakage_screen,
    _time_ordered_cross_validation_folds,
    _time_ordered_split_indices,
    _unsupervised_candidates,
    _validation_agreement,
    run_rugged_data_pipeline,
)
from .pipeline_jobs import process_next_pipeline_run
from .statistical_service import run_statistical_analysis
from .services import CSVProfileError, MAX_CSV_BYTES, profile_csv
from .templatetags.pipeline_filters import preview_value


class DemoScoringModel:
    classes_ = ['low', 'high']

    def _value(self, inputs):
        age, vehicle_class = inputs[0]
        return age / 10 + (1.5 if vehicle_class == 'suv' else 0)

    def predict(self, inputs):
        return [self._value(inputs)]

    def predict_interval(self, inputs):
        value = self._value(inputs)
        return [[value - 0.5, value + 0.5]]

    def risk_metrics(self, inputs):
        return {'tail_score': round(self._value(inputs) / 10, 3)}

    def predict_proba(self, inputs):
        return [[0.35, 0.65] if self._value(inputs) else [0.65, 0.35]]


class PostCommentTests(TestCase):
    def setUp(self):
        self.author = User.objects.create_user(
            username='story-author',
            password='Temporary-test-password-9021',
        )
        self.commenter = User.objects.create_user(
            username='commenter',
            password='Temporary-test-password-9021',
        )
        self.post = Post.objects.create(
            title='Public story',
            content='A story for the community.',
            author=self.author,
        )
        self.comment_url = reverse('post-comment-create', kwargs={'pk': self.post.pk})

    def test_signed_in_comment_tags_and_notifies_mentioned_user(self):
        self.client.force_login(self.commenter)

        response = self.client.post(
            self.comment_url,
            {'body': 'Hello @story-author, great story!'},
        )

        comment = PostComment.objects.get(post=self.post)
        self.assertRedirects(response, self.post.get_absolute_url())
        self.assertEqual(list(comment.mentions.all()), [self.author])
        self.assertTrue(
            MentionNotification.objects.filter(
                recipient=self.author,
                comment=comment,
                read_at__isnull=True,
            ).exists()
        )

    def test_post_cards_show_activity_and_load_comment_text_on_demand(self):
        PostComment.objects.create(
            post=self.post,
            author=self.commenter,
            body='This reply should only appear after opening the conversation.',
        )

        response = self.client.get(reverse('story-feed'))

        self.assertContains(response, 'Conversation')
        self.assertContains(response, '1')
        self.assertContains(response, 'comment')
        self.assertContains(response, 'Active ')
        self.assertContains(response, 'class="story-grid"')
        self.assertContains(response, 'Read story')
        self.assertContains(response, 'Join conversation')
        self.assertContains(
            response,
            f'href="{self.post.get_absolute_url()}#comments-heading"',
        )
        self.assertNotContains(
            response,
            'This reply should only appear after opening the conversation.',
        )

        preview = self.client.get(
            reverse('post-comments-preview', kwargs={'pk': self.post.pk})
        )

        self.assertContains(
            preview,
            'This reply should only appear after opening the conversation.',
        )
        self.assertContains(preview, 'Join the conversation')

    def test_comment_preview_shows_only_three_latest_comments(self):
        for index in range(6):
            PostComment.objects.create(
                post=self.post,
                author=self.commenter,
                body=f'Reply {index}',
            )

        response = self.client.get(
            reverse('post-comments-preview', kwargs={'pk': self.post.pk})
        )

        self.assertContains(response, 'View all 6 comments')
        self.assertContains(
            response,
            '<article class="comment-card preview-comment">',
            count=3,
        )
        for index in range(3):
            self.assertNotContains(response, f'Reply {index}')
        for index in range(3, 6):
            self.assertContains(response, f'Reply {index}')
        self.assertContains(
            response,
            f'href="{self.post.get_absolute_url()}#comments-heading"',
        )

    def test_mentions_render_as_links_and_user_input_stays_escaped(self):
        comment = PostComment.objects.create(
            post=self.post,
            author=self.commenter,
            body='<script>alert(1)</script> @story-author',
        )
        comment.mentions.add(self.author)
        self.client.force_login(self.commenter)

        response = self.client.get(self.post.get_absolute_url())

        self.assertContains(
            response,
            f'href="{reverse("user-posts", kwargs={"username": self.author.username})}"',
        )
        self.assertContains(response, '&lt;script&gt;alert(1)&lt;/script&gt;')
        self.assertNotContains(response, '<script>alert(1)</script>')

    def test_punctuation_after_mention_does_not_prevent_notification(self):
        self.client.force_login(self.commenter)

        response = self.client.post(
            self.comment_url,
            {'body': 'Hello @story-author. Welcome!'},
        )

        self.assertRedirects(response, self.post.get_absolute_url())
        self.assertTrue(
            MentionNotification.objects.filter(recipient=self.author).exists()
        )

    def test_anonymous_user_cannot_comment(self):
        response = self.client.post(self.comment_url, {'body': 'A comment'})

        self.assertRedirects(
            response,
            f'{reverse("login")}?next={self.comment_url}',
        )
        self.assertFalse(PostComment.objects.filter(post=self.post).exists())

    def test_mentions_page_and_open_action_are_private_to_recipient(self):
        comment = PostComment.objects.create(
            post=self.post,
            author=self.commenter,
            body='@story-author take a look',
        )
        notification = MentionNotification.objects.create(
            recipient=self.author,
            comment=comment,
        )
        self.client.force_login(self.commenter)

        self.assertEqual(
            self.client.get(reverse('notifications')).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                reverse('notification-open', kwargs={'pk': notification.pk})
            ).status_code,
            404,
        )

        self.client.force_login(self.author)
        response = self.client.post(
            reverse('notification-open', kwargs={'pk': notification.pk})
        )

        self.assertRedirects(response, self.post.get_absolute_url())
        notification.refresh_from_db()
        self.assertIsNotNone(notification.read_at)

    def test_blank_comment_is_rejected(self):
        self.client.force_login(self.commenter)

        response = self.client.post(self.comment_url, {'body': '   '})

        self.assertEqual(response.status_code, 400)
        self.assertFalse(PostComment.objects.filter(post=self.post).exists())


class AnalysisPlatformTests(TestCase):
    def setUp(self):
        self.author = User.objects.create_user(
            username='analysis-author',
            password='Temporary-test-password-9021',
        )
        self.challenger = User.objects.create_user(
            username='peer-reviewer',
            password='Temporary-test-password-9021',
        )
        self.analysis = AnalysisPost.objects.create(
            title='Frequency stress test for a motor portfolio',
            slug='motor-frequency-stress-test',
            author=self.author,
            domain=AnalysisPost.Domain.ACTUARIAL,
            key_claim='A 10% frequency increase lifts the indicated premium by 8.7%.',
            uncertainty_summary='Bootstrap interval: 5.2% to 12.4%',
            sample_window='2019–2024 earned exposures',
            assumptions=['Exposure is measured consistently across accident years.'],
            scenario_grid={
                'base_case': {
                    'label': 'Base case',
                    'metrics': {'indicated_rate_change': '0.0%'},
                    'assumptions': ['Observed claim frequency.'],
                },
                'frequency_plus_10pct': {
                    'label': 'Frequency +10%',
                    'metrics': {'indicated_rate_change': '8.7%'},
                    'assumptions': ['Claim frequency increases by 10%.'],
                },
            },
            limitations='Illustrative synthetic portfolio.',
            body='This analysis compares frequency scenarios.',
            pro_asset_url='https://assets.example.test/private-toolkit.zip',
        )

    def test_feed_filters_by_domain_and_search_and_reports_challenge_counts(self):
        PeerChallenge.objects.create(
            post=self.analysis,
            challenger=self.challenger,
            category=PeerChallenge.Category.DRIFT,
            critique='Check whether the latest accident year is fully developed.',
        )
        response = self.client.get(
            reverse('portfolio-home'),
            {'domain': 'ACTUARIAL', 'q': 'frequency'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.analysis.title)
        self.assertContains(response, self.analysis.key_claim)
        self.assertContains(response, self.analysis.uncertainty_summary)
        self.assertContains(response, '2019–2024 earned exposures')
        self.assertContains(response, '1 open')

        filtered_out = self.client.get(
            reverse('portfolio-home'),
            {'domain': 'TAIL_RISK'},
        )
        self.assertNotContains(filtered_out, self.analysis.title)

    def test_detail_renders_scenario_data_and_authenticated_user_can_challenge(self):
        detail_url = self.analysis.get_absolute_url()
        response = self.client.get(detail_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Scenario explorer')
        self.assertContains(response, 'base_case')
        self.assertContains(response, 'Frequency +10%')
        self.assertContains(response, 'Illustrative synthetic portfolio.')
        self.assertContains(response, 'No peer challenges yet.')

        self.client.force_login(self.challenger)
        challenge_response = self.client.post(
            reverse('peer-challenge-create', kwargs={'slug': self.analysis.slug}),
            {
                'category': PeerChallenge.Category.TAIL,
                'critique': 'The stress level may understate tail dependence.',
                'proposed_check': 'Compare the result under a heavier-tailed severity model.',
            },
        )

        self.assertRedirects(challenge_response, detail_url)
        challenge = PeerChallenge.objects.get(post=self.analysis)
        self.assertEqual(challenge.challenger, self.challenger)
        self.assertIsNone(challenge.resolved_in_version)

    def test_analysis_rejects_unknown_domain_choices(self):
        self.analysis.domain = 'UNKNOWN'

        with self.assertRaises(ValidationError):
            self.analysis.full_clean()

    def test_detail_gracefully_handles_an_empty_scenario_grid(self):
        self.analysis.scenario_grid = {}
        self.analysis.save(update_fields=['scenario_grid'])

        response = self.client.get(self.analysis.get_absolute_url())

        self.assertContains(response, 'No pre-computed scenario grid is available')
        self.assertNotContains(response, 'id="scenario-select"')

    def test_invalid_peer_challenge_renders_form_errors(self):
        self.client.force_login(self.challenger)

        response = self.client.post(
            reverse('peer-challenge-create', kwargs={'slug': self.analysis.slug}),
            {'category': 'UNKNOWN', 'critique': ''},
        )

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'Select a valid choice', status_code=400)
        self.assertContains(response, 'This field is required.', status_code=400)
        self.assertFalse(PeerChallenge.objects.exists())

    def test_pro_toolkit_hides_asset_until_subscription_is_current(self):
        self.analysis.is_pro = True
        self.analysis.save(update_fields=['is_pro'])
        response = self.client.get(
            reverse('analysis-toolkit', kwargs={'slug': self.analysis.slug})
        )
        self.assertContains(response, 'Explore Pro access')
        self.assertNotContains(response, self.analysis.pro_asset_url)

        expired_subscription = ProSubscription.objects.create(
            user=self.author,
            is_active=True,
            provider=ProSubscription.Provider.PAYSTACK,
            reference='expired-toolkit-ref',
            expires_at=timezone.now() - timedelta(days=1),
        )
        self.client.force_login(self.author)
        expired_response = self.client.get(
            reverse('analysis-toolkit', kwargs={'slug': self.analysis.slug})
        )
        self.assertContains(expired_response, 'Explore Pro access')
        self.assertNotContains(expired_response, self.analysis.pro_asset_url)

        expired_subscription.expires_at = timezone.now() + timedelta(days=4)
        expired_subscription.save(update_fields=['expires_at'])
        active_response = self.client.get(
            reverse('analysis-toolkit', kwargs={'slug': self.analysis.slug})
        )
        self.assertContains(active_response, self.analysis.pro_asset_url)

    def test_checkout_creates_pending_reference_without_granting_pro_access(self):
        self.client.force_login(self.challenger)

        response = self.client.post(
            reverse('pro-checkout'),
            {'provider': ProSubscription.Provider.PAYSTACK},
        )

        subscription = ProSubscription.objects.get(user=self.challenger)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, subscription.reference)
        self.assertEqual(subscription.provider, ProSubscription.Provider.PAYSTACK)
        self.assertFalse(subscription.is_active)

    def test_paystack_webhook_verifies_and_deduplicates_payment(self):
        reference = 'paystack-checkout-reference'
        subscription = ProSubscription.objects.create(
            user=self.author,
            is_active=False,
            provider=ProSubscription.Provider.PAYSTACK,
            reference=reference,
            expires_at=timezone.now(),
        )
        payload = json.dumps({
            'event': 'charge.success',
            'data': {
                'id': 81726,
                'reference': reference,
                'status': 'success',
            },
        }).encode()
        secret = 'test-paystack-secret'
        signature = hmac.new(secret.encode(), payload, hashlib.sha512).hexdigest()
        webhook_url = reverse(
            'pro-payment-webhook',
            kwargs={'provider': ProSubscription.Provider.PAYSTACK},
        )

        with patch.dict('os.environ', {'PAYSTACK_SECRET_KEY': secret}):
            invalid_response = self.client.post(
                webhook_url,
                data=payload,
                content_type='application/json',
                HTTP_X_PAYSTACK_SIGNATURE='invalid-signature',
            )
            first_response = self.client.post(
                webhook_url,
                data=payload,
                content_type='application/json',
                HTTP_X_PAYSTACK_SIGNATURE=signature,
            )
            subscription.refresh_from_db()
            first_expiry = subscription.expires_at
            duplicate_response = self.client.post(
                webhook_url,
                data=payload,
                content_type='application/json',
                HTTP_X_PAYSTACK_SIGNATURE=signature,
            )

        self.assertEqual(invalid_response.status_code, 403)
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(duplicate_response.status_code, 200)
        self.assertTrue(subscription.is_active)
        self.assertGreater(subscription.expires_at, timezone.now())
        self.assertEqual(subscription.expires_at, first_expiry)
        self.assertEqual(ProcessedProPayment.objects.count(), 1)

    def test_mpesa_callback_requires_configured_token_and_activates(self):
        reference = 'mpesa-checkout-reference'
        subscription = ProSubscription.objects.create(
            user=self.author,
            is_active=False,
            provider=ProSubscription.Provider.MPESA,
            reference=reference,
            expires_at=timezone.now(),
        )
        payload = json.dumps({
            'Body': {
                'stkCallback': {
                    'ResultCode': 0,
                    'CallbackMetadata': {
                        'Item': [
                            {'Name': 'AccountReference', 'Value': reference},
                            {'Name': 'MpesaReceiptNumber', 'Value': 'QWE123456'},
                        ],
                    },
                },
            },
        }).encode()
        webhook_url = reverse(
            'pro-payment-webhook',
            kwargs={'provider': ProSubscription.Provider.MPESA},
        )

        with patch.dict('os.environ', {'MPESA_CALLBACK_TOKEN': 'test-callback-token'}):
            invalid_response = self.client.post(
                webhook_url,
                data=payload,
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer incorrect-token',
            )
            response = self.client.post(
                webhook_url,
                data=payload,
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer test-callback-token',
            )

        self.assertEqual(invalid_response.status_code, 403)
        self.assertEqual(response.status_code, 200)
        subscription.refresh_from_db()
        self.assertTrue(subscription.is_active)
        self.assertTrue(
            ProcessedProPayment.objects.filter(
                provider=ProSubscription.Provider.MPESA,
                transaction_reference='QWE123456',
            ).exists()
        )


class AnalysisSeedCommandTests(TestCase):
    def test_seed_command_is_repeatable_and_creates_demo_analyses(self):
        call_command('seed_analyses', verbosity=0)
        call_command('seed_analyses', verbosity=0)

        self.assertEqual(AnalysisPost.objects.count(), 2)
        self.assertTrue(
            AnalysisPost.objects.filter(
                slug='motor-frequency-stress-test',
                scenario_grid__frequency_plus_10pct__isnull=False,
            ).exists()
        )
        self.assertTrue(
            AnalysisPost.objects.filter(
                slug='tail-risk-reserving-toolkit',
                is_pro=True,
            ).exists()
        )
        self.assertEqual(PeerChallenge.objects.count(), 3)
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertEqual(ModelArtifact.objects.count(), 1)


class DatasetUploadTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='dataset-uploader',
            password='Temporary-test-password-9021',
        )

    def test_csv_profile_computes_numeric_quantiles_and_missingness(self):
        uploaded_file = SimpleUploadedFile(
            'claims.csv',
            b'amount,segment\n10,retail\n,commercial\n30,retail\n',
            content_type='text/csv',
        )

        profile = profile_csv(uploaded_file)

        self.assertEqual(profile['row_count'], 3)
        self.assertEqual(profile['column_count'], 2)
        self.assertEqual(profile['schema_summary']['amount']['median'], 20)
        self.assertEqual(profile['schema_summary']['amount']['p95'], 29)
        self.assertEqual(
            profile['missingness_summary']['amount'],
            {'missing_count': 1, 'missing_percentage': 33.33},
        )

    def test_csv_profile_rejects_more_than_5000_rows(self):
        uploaded_file = SimpleUploadedFile(
            'large-rows.csv',
            b'value\n' + (b'1\n' * 5001),
            content_type='text/csv',
        )

        with self.assertRaisesMessage(CSVProfileError, 'at most 5,000'):
            profile_csv(uploaded_file)

    def test_csv_profile_accepts_exactly_5000_rows(self):
        uploaded_file = SimpleUploadedFile(
            'at-limit.csv',
            b'value\n' + (b'1\n' * 5000),
            content_type='text/csv',
        )

        self.assertEqual(profile_csv(uploaded_file)['row_count'], 5000)

    def test_upload_form_rejects_oversized_and_non_csv_files(self):
        oversized = SimpleUploadedFile(
            'large.csv',
            b'x' * (MAX_CSV_BYTES + 1),
            content_type='text/csv',
        )
        oversized_form = DatasetUploadForm(
            data={'name': 'Large', 'description': 'Example'},
            files={'file': oversized},
        )
        self.assertFalse(oversized_form.is_valid())
        self.assertIn('2 MB or smaller', str(oversized_form.errors))

        at_limit = SimpleUploadedFile(
            'at-limit.csv',
            b'x' * MAX_CSV_BYTES,
            content_type='text/csv',
        )
        at_limit_form = DatasetUploadForm(
            data={'name': 'At limit', 'description': 'Example'},
            files={'file': at_limit},
        )
        self.assertTrue(at_limit_form.is_valid())

        wrong_extension = SimpleUploadedFile(
            'claims.txt',
            b'value\n1\n',
            content_type='text/plain',
        )
        extension_form = DatasetUploadForm(
            data={'name': 'Wrong extension', 'description': 'Example'},
            files={'file': wrong_extension},
        )
        self.assertFalse(extension_form.is_valid())
        self.assertIn('.csv extension', str(extension_form.errors))

    def test_authenticated_upload_persists_only_profile_and_shows_privacy_notice(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('dataset-upload'),
            {
                'name': 'Synthetic claims',
                'description': 'A non-sensitive example.',
                'source_notes': 'Synthetic data only.',
                'file': SimpleUploadedFile(
                    'claims.csv',
                    b'amount\n10\n20\n',
                    content_type='text/csv',
                ),
            },
        )

        dataset = Dataset.objects.get(slug='synthetic-claims')
        self.assertRedirects(response, dataset.get_absolute_url())
        self.assertEqual(dataset.row_count, 2)
        self.assertEqual(dataset.schema_summary['amount']['median'], 15)
        self.assertEqual(dataset.file_url, '')

        detail = self.client.get(dataset.get_absolute_url())
        self.assertContains(detail, 'Delete profile')
        upload_page = self.client.get(reverse('dataset-upload'))
        self.assertContains(upload_page, 'Never upload PII')

    def test_dataset_deletion_requires_owner_and_confirmation_post(self):
        other_user = User.objects.create_user(
            username='dataset-observer',
            password='Temporary-test-password-9021',
        )
        dataset = Dataset.objects.create(
            name='Delete test profile',
            slug='delete-test-profile',
            uploader=self.user,
            description='A profile for deletion tests.',
        )
        delete_url = reverse('dataset-delete', kwargs={'slug': dataset.slug})

        self.client.force_login(other_user)
        self.assertEqual(self.client.get(delete_url).status_code, 404)
        self.assertEqual(self.client.post(delete_url).status_code, 404)
        self.assertTrue(Dataset.objects.filter(pk=dataset.pk).exists())

        self.client.force_login(self.user)
        confirmation = self.client.get(delete_url)
        self.assertEqual(confirmation.status_code, 200)
        self.assertTrue(Dataset.objects.filter(pk=dataset.pk).exists())
        self.assertContains(confirmation, 'Yes, delete profile')
        response = self.client.post(delete_url)

        self.assertRedirects(response, reverse('dataset-list'))
        self.assertFalse(Dataset.objects.filter(pk=dataset.pk).exists())

    def test_pro_dataset_schema_is_hidden_until_access_is_active(self):
        dataset = Dataset.objects.create(
            name='Private profile',
            slug='private-profile',
            uploader=self.user,
            description='A restricted dataset profile.',
            row_count=1,
            column_count=1,
            schema_summary={
                'restricted_metric': {
                    'type': 'number',
                    'non_missing_count': 1,
                    'min': 1,
                    'median': 1,
                    'max': 1,
                    'p95': 1,
                    'p99': 1,
                },
            },
            missingness_summary={
                'restricted_metric': {
                    'missing_count': 0,
                    'missing_percentage': 0,
                },
            },
            is_pro_only=True,
        )
        detail_url = dataset.get_absolute_url()

        response = self.client.get(detail_url)
        self.assertContains(response, 'Unlock the full dataset profile')
        self.assertNotContains(response, 'restricted_metric')

        ProSubscription.objects.create(
            user=self.user,
            is_active=True,
            provider=ProSubscription.Provider.PAYSTACK,
            reference='dataset-pro-access',
            expires_at=timezone.now() + timedelta(days=1),
        )
        self.client.force_login(self.user)
        active_response = self.client.get(detail_url)
        self.assertContains(active_response, 'restricted_metric')
        self.assertContains(active_response, 'Schema &amp; missingness')

        subscription = self.user.pro_access
        subscription.expires_at = timezone.now() - timedelta(seconds=1)
        subscription.save(update_fields=['expires_at'])
        expired_response = self.client.get(detail_url)
        self.assertNotContains(expired_response, 'restricted_metric')


class ModelScoringTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='model-user',
            password='Temporary-test-password-9021',
        )
        self.analysis = AnalysisPost.objects.create(
            title='Pricing model scoring example',
            slug='pricing-model-scoring-example',
            author=self.user,
            domain=AnalysisPost.Domain.ACTUARIAL,
            key_claim='Scores vary with the submitted policy profile.',
            uncertainty_summary='Illustrative output; no calibrated interval.',
            sample_window='Synthetic training records',
            body='Test-only analysis content.',
        )
        self.model_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.model_directory.cleanup)
        settings_override = override_settings(
            MODEL_ARTIFACT_ROOT=Path(self.model_directory.name),
        )
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        joblib.dump(
            DemoScoringModel(),
            Path(self.model_directory.name) / 'pricing-demo.joblib',
        )
        self.artifact = ModelArtifact.objects.create(
            post=self.analysis,
            name='Illustrative pricing estimator',
            version='1.0',
            model_type='DemoScoringModel',
            artifact_path='pricing-demo.joblib',
            input_schema={
                'driver_age': {
                    'type': 'number',
                    'label': 'Driver age',
                    'minimum': 18,
                    'maximum': 90,
                },
                'vehicle_class': {
                    'type': 'categorical',
                    'label': 'Vehicle class',
                    'choices': ['sedan', 'suv'],
                },
            },
            default_inputs={
                'driver_age': 35,
                'vehicle_class': 'sedan',
            },
            training_data_scope='Synthetic training records from 2021–2024.',
            uncertainty_summary='The example interval is not a calibrated confidence interval.',
        )
        self.score_url = reverse(
            'analysis-model-score',
            kwargs={
                'slug': self.analysis.slug,
                'artifact_id': self.artifact.pk,
            },
        )
        self.client.force_login(self.user)

    def test_analysis_detail_shows_attached_model_and_scope_disclaimers(self):
        response = self.client.get(self.analysis.get_absolute_url())

        self.assertContains(response, 'Try the Model')
        self.assertContains(response, 'Driver age')
        self.assertContains(response, 'Synthetic training records from 2021–2024.')
        self.assertContains(response, 'not a calibrated confidence interval')
        self.assertContains(response, 'data-model-test-form')

    def test_scoring_validates_inputs_and_returns_optional_metrics(self):
        response = self.client.post(
            self.score_url,
            data=json.dumps({
                'driver_age': 40,
                'vehicle_class': 'suv',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                'prediction': 5.5,
                'interval': [5.0, 6.0],
                'risk_metrics': {'tail_score': 0.55},
                'probabilities': [0.35, 0.65],
                'classes': ['low', 'high'],
                'output_label': 'Predicted Risk / Value',
                'demo_mode': False,
                'disclaimer': {
                    'training_data_scope': 'Synthetic training records from 2021–2024.',
                    'uncertainty': 'The example interval is not a calibrated confidence interval.',
                    'methodology': '',
                },
            },
        )

        invalid_response = self.client.post(
            self.score_url,
            data=json.dumps({
                'driver_age': 120,
                'vehicle_class': 'truck',
            }),
            content_type='application/json',
        )
        self.assertEqual(invalid_response.status_code, 400)
        self.assertIn('driver_age', invalid_response.json()['error'])

        invalid_category_response = self.client.post(
            self.score_url,
            data=json.dumps({
                'driver_age': 40,
                'vehicle_class': 'truck',
            }),
            content_type='application/json',
        )
        self.assertEqual(invalid_category_response.status_code, 400)
        self.assertIn('vehicle_class', invalid_category_response.json()['error'])

    def test_default_inputs_are_used_and_cached_model_is_loaded_once(self):
        original_load = joblib.load
        with patch('portfolio.scoring.joblib.load', wraps=original_load) as load:
            first_response = self.client.post(
                self.score_url,
                data=json.dumps({'driver_age': 30}),
                content_type='application/json',
            )
            second_response = self.client.post(
                self.score_url,
                data=json.dumps({'driver_age': 30}),
                content_type='application/json',
            )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(first_response.json()['prediction'], 3.0)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(load.call_count, 1)

    def test_form_encoded_inputs_are_supported_without_javascript(self):
        response = self.client.post(
            self.score_url,
            {
                'driver_age': '30',
                'vehicle_class': 'sedan',
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['prediction'], 3.0)

    def test_list_schema_uses_demo_formula_and_returns_disclaimer(self):
        self.artifact.input_schema = [
            {
                'name': 'frequency_change_pct',
                'label': 'Frequency change (%)',
                'type': 'number',
                'min': -50,
                'max': 100,
                'default': 10,
            },
            {
                'name': 'segment',
                'type': 'categorical',
                'choices': ['private', 'commercial'],
                'default': 'private',
            },
        ]
        self.artifact.default_inputs = {}
        self.artifact.artifact_path = ''
        self.artifact.save()

        response = self.client.post(
            self.score_url,
            data=json.dumps({'frequency_change_pct': 20}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['prediction'], 20.0)
        self.assertTrue(response.json()['demo_mode'])
        self.assertIn('demonstration only', response.json()['note'])
        self.assertEqual(
            response.json()['disclaimer']['training_data_scope'],
            self.artifact.training_data_scope,
        )

    def test_artifact_path_cannot_escape_configured_root(self):
        self.artifact.artifact_path = '../outside.joblib'
        self.artifact.save(update_fields=['artifact_path'])

        response = self.client.post(
            self.score_url,
            data=json.dumps({
                'driver_age': 30,
                'vehicle_class': 'sedan',
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error'], 'This model is temporarily unavailable.')


class StatisticalAnalysisWorkspaceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='statistical-owner',
            password='Temporary-test-password-9021',
        )

    @staticmethod
    def upload(contents):
        return SimpleUploadedFile(
            'sample.csv',
            contents.encode(),
            content_type='text/csv',
        )

    def test_group_comparison_reports_effect_intervals_and_holm_adjustment(self):
        lines = ['group,outcome,other_outcome']
        for index in range(10):
            lines.append(f'control,{index},{index * 2}')
            lines.append(f'treatment,{index + 5},{index * 2 + 5}')

        result = run_statistical_analysis(
            self.upload('\n'.join(lines)),
            analysis_type='GROUP_COMPARISON',
            outcome_columns='outcome, other_outcome',
            group_column='group',
            test='WELCH',
        )

        tests = result['result']['results']
        self.assertEqual(len(tests), 2)
        self.assertEqual(result['result']['multiple_testing'].split()[0], 'Holm')
        for test in tests:
            self.assertEqual(test['effect_name'], 'Hedges g')
            self.assertIsNotNone(test['difference_ci_95'])
            self.assertGreaterEqual(test['p_value_holm'], test['p_value'])
        json.dumps(result, allow_nan=False)

    def test_correlation_and_sparse_categorical_association_include_effect_intervals(self):
        correlation = run_statistical_analysis(
            self.upload(
                'x,y\n1,3\n2,5\n3,7\n4,8\n5,11\n6,13'
            ),
            analysis_type='CORRELATION',
            correlation_method='PEARSON',
            column_a='x',
            column_b='y',
        )['result']
        self.assertEqual(correlation['test_label'], 'Pearson correlation')
        self.assertEqual(correlation['effect_name'], 'correlation coefficient')
        self.assertIsNotNone(correlation['effect_ci_95'])

        association = run_statistical_analysis(
            self.upload(
                'treatment,outcome\n'
                'A,yes\nA,yes\nA,no\nB,yes\nB,no\nB,no'
            ),
            analysis_type='CATEGORICAL_ASSOCIATION',
            column_a='treatment',
            column_b='outcome',
        )['result']
        self.assertEqual(association['test_label'], 'Fisher exact test')
        self.assertEqual(association['effect_name'], 'Cramér’s V')
        self.assertEqual(len(association['contingency_table']['rows']), 2)
        self.assertIsNotNone(association['effect_ci_95'])

    def test_statistical_runs_are_private_and_export_a_reproducibility_manifest(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('statistical-analysis'),
            {
                'title': 'Treatment comparison',
                'analysis_type': 'GROUP_COMPARISON',
                'outcome_columns': 'outcome',
                'group_column': 'group',
                'test': 'WELCH',
                'file': self.upload('group,outcome\nA,1\nA,2\nA,3\nB,4\nB,5\nB,6'),
            },
        )
        run = AnalysisRun.objects.get(owner=self.user)
        self.assertRedirects(response, run.get_absolute_url())
        self.assertEqual(run.workflow_type, AnalysisRun.WorkflowType.STATISTICAL)
        self.assertEqual(run.status, AnalysisRun.Status.COMPLETED)
        self.assertIsNone(run.source_csv)
        self.assertEqual(run.analysis_manifest['random_seed'], 42)
        detail = self.client.get(run.get_absolute_url())
        self.assertContains(detail, 'Welch two-sample t-test')
        self.assertContains(detail, 'Hedges g')
        manifest = self.client.get(
            reverse('analysis-manifest', kwargs={'pk': run.pk})
        )
        self.assertEqual(manifest.status_code, 200)
        self.assertIn('attachment;', manifest['Content-Disposition'])

        other_user = User.objects.create_user(
            username='statistical-observer',
            password='Temporary-test-password-9021',
        )
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(run.get_absolute_url()).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse('analysis-manifest', kwargs={'pk': run.pk})
            ).status_code,
            404,
        )

    def test_analysis_guide_routes_by_intent(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('analysis-start'),
            {'goal': 'RELATIONSHIP'},
        )
        self.assertRedirects(
            response,
            f"{reverse('statistical-analysis')}?analysis_type=CORRELATION",
        )


class RuggedDataPipelineTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='pipeline-owner',
            password='Temporary-test-password-9021',
        )
        self.other_user = User.objects.create_user(
            username='pipeline-observer',
            password='Temporary-test-password-9021',
        )

    def test_preview_values_are_readable_without_dropping_tiny_numbers(self):
        self.assertEqual(preview_value(2024.0), '2,024')
        self.assertEqual(preview_value(0.03041859915), '0.0304')
        self.assertEqual(preview_value(0.00000012345), '1.235e-07')
        self.assertEqual(preview_value('retail'), 'retail')

    def test_validation_agreement_surfaces_regression_leader_disagreement(self):
        models = [
            {
                'name': 'Ridge',
                'status': 'evaluated',
                'cross_validation': {'metrics': {'rmse': {'mean': 2.0}}},
                'metrics': {'rmse': 3.0},
            },
            {
                'name': 'Random forest',
                'status': 'evaluated',
                'cross_validation': {'metrics': {'rmse': {'mean': 2.5}}},
                'metrics': {'rmse': 1.0},
            },
        ]

        evidence = _validation_agreement(models, 'REGRESSION')

        self.assertEqual(evidence['status'], 'diverged')
        self.assertEqual(evidence['cv_leader'], 'Ridge')
        self.assertEqual(evidence['holdout_leader'], 'Random forest')
        self.assertEqual(evidence['candidate_count'], 2)

    def test_validation_agreement_maximizes_classification_metric(self):
        models = [
            {
                'name': 'Logistic regression',
                'status': 'evaluated',
                'cross_validation': {
                    'metrics': {'balanced_accuracy': {'mean': 0.8}},
                },
                'metrics': {'balanced_accuracy': 0.75},
            },
            {
                'name': 'Random forest',
                'status': 'evaluated',
                'cross_validation': {
                    'metrics': {'balanced_accuracy': {'mean': 0.7}},
                },
                'metrics': {'balanced_accuracy': 0.7},
            },
        ]

        evidence = _validation_agreement(models, 'CLASSIFICATION')

        self.assertEqual(evidence['status'], 'aligned')
        self.assertEqual(evidence['cv_leader'], 'Logistic regression')
        self.assertEqual(evidence['holdout_leader'], 'Logistic regression')
        self.assertEqual(evidence['metric'], 'balanced_accuracy')

    def test_validation_agreement_explains_when_scores_are_insufficient(self):
        evidence = _validation_agreement(
            [{
                'name': 'Mean baseline',
                'status': 'evaluated',
                'metrics': {'rmse': 2.0},
            }],
            'REGRESSION',
        )

        self.assertEqual(evidence['status'], 'insufficient')
        self.assertEqual(evidence['candidate_count'], 0)
        self.assertIn('At least two', evidence['note'])

    @staticmethod
    def make_csv(rows=12):
        lines = ['Exposure,Premium,Segment,Accident Date,Target']
        for index in range(rows):
            exposure = '' if index == 2 else str(100 + index * 10)
            segment = 'rare' if index == rows - 1 else 'retail'
            lines.append(
                f'{exposure},{50 + index * 5},{segment},'
                f'2024-01-{index + 1:02d},{1000 + index * 20}'
            )
        return '\n'.join(lines).encode()

    def test_pipeline_profiles_cleans_engineers_and_returns_serializable_outputs(self):
        uploaded_file = SimpleUploadedFile(
            'portfolio.csv',
            self.make_csv(),
            content_type='text/csv',
        )

        result = run_rugged_data_pipeline(
            uploaded_file,
            target_column='Target',
            recipe_overrides={'scale_numeric': True},
        )

        self.assertEqual(result['problem_type'], 'REGRESSION')
        self.assertEqual(result['raw_profile']['rows'], 12)
        self.assertEqual(result['raw_profile']['missingness_by_column']['exposure']['count'], 1)
        self.assertEqual(result['raw_profile']['numeric_summary']['exposure']['median'], 160)
        self.assertTrue(result['raw_profile']['top_correlations'])
        self.assertTrue(result['raw_profile']['quality_alerts'])
        self.assertTrue(result['raw_profile']['identifier_candidates'])
        self.assertEqual(result['raw_profile']['missingness_pattern_count'], 1)
        self.assertTrue(result['raw_profile']['common_missingness_patterns'])
        self.assertIn('exposure', result['cleaning_recipe']['imputed_columns'])
        self.assertIn('segment', result['cleaning_recipe']['rare_category_groups'])
        self.assertTrue(result['cleaning_recipe']['date_features'])
        self.assertTrue(result['cleaning_recipe']['interaction_features'])
        self.assertEqual(
            result['cleaning_recipe']['target_excluded_from_feature_engineering'],
            'target',
        )
        self.assertEqual(
            result['results_payload']['summary']['rows_missing_target'],
            0,
        )
        self.assertTrue(result['recommended_models'][0]['metrics'])
        self.assertTrue(result['results_payload']['chart_specs'])
        self.assertIn('Methodological limitations', result['report_markdown'])
        self.assertTrue(result['results_payload']['summary']['sklearn_available'])
        self.assertTrue({
            'Ridge regression',
            'Elastic Net regression',
            'K-nearest neighbors regressor',
            'Decision tree regressor',
            'Random forest regressor',
            'Extra Trees regressor',
            'Histogram gradient boosting regressor',
        }.issubset({model['name'] for model in result['recommended_models']}))
        json.dumps(result, allow_nan=False)

    def test_target_leakage_screen_flags_copies_and_near_perfect_numeric_features(self):
        lines = ['signal,copy,linear,target']
        for value in range(12):
            lines.append(f'{value},{value},{3 - 2 * value},{value}')

        result = run_rugged_data_pipeline(
            SimpleUploadedFile(
                'leakage.csv',
                '\n'.join(lines).encode(),
                content_type='text/csv',
            ),
            target_column='target',
            problem_type='REGRESSION',
            selected_outputs=['report'],
        )

        screen = result['raw_profile']['target_leakage_screen']
        candidates = {item['feature']: item for item in screen['candidates']}
        self.assertEqual(screen['status'], 'review')
        self.assertEqual(candidates['copy']['signal'], 'exact_target_copy')
        self.assertEqual(candidates['copy']['overlap_rows'], 12)
        self.assertEqual(
            candidates['copy']['target_coverage_percentage'],
            100.0,
        )
        self.assertEqual(
            candidates['linear']['signal'],
            'near_perfect_numeric_association',
        )
        self.assertEqual(candidates['linear']['correlation'], -1.0)
        self.assertIn('## Target leakage screen', result['report_markdown'])
        self.assertIn('not proof of leakage', result['report_markdown'])

    def test_target_leakage_screen_requires_enough_feature_coverage(self):
        headers = ['complete_copy', 'sparse_copy', 'target']
        rows = [
            [
                str(value),
                str(value) if value < 9 else '',
                str(value),
            ]
            for value in range(12)
        ]
        screen = _target_leakage_screen(
            {'dtypes': {name: 'number' for name in headers}},
            rows,
            headers,
            'target',
            'REGRESSION',
        )

        self.assertEqual(screen['status'], 'review')
        self.assertEqual(
            [item['feature'] for item in screen['candidates']],
            ['complete_copy'],
        )

    def test_classification_selection_uses_balanced_accuracy_and_stratified_holdout(self):
        lines = ['signal,outcome']
        for index in range(20):
            outcome = 'rare' if index >= 18 else 'common'
            lines.append(f'{index},{outcome}')
        result = run_rugged_data_pipeline(
            SimpleUploadedFile(
                'classes.csv',
                '\n'.join(lines).encode(),
                content_type='text/csv',
            ),
            target_column='outcome',
            problem_type='CLASSIFICATION',
            selected_outputs=['report'],
        )

        self.assertEqual(result['problem_type'], 'CLASSIFICATION')
        self.assertEqual(
            result['results_payload']['summary']['selection_metric'],
            'balanced_accuracy',
        )
        self.assertIn(
            'imbalanced',
            ' '.join(result['raw_profile']['quality_alerts']),
        )
        self.assertTrue(
            any(
                'balanced_accuracy' in model.get('metrics', {})
                and 'macro_f1' in model.get('metrics', {})
                for model in result['recommended_models']
            )
        )
        self.assertEqual(
            result['results_payload']['model_summary']['cross_validation_folds'],
            0,
        )

    def test_cross_validation_ranks_classifiers_and_reports_probability_metrics(self):
        lines = ['signal,noise,outcome']
        for index in range(120):
            positive = index % 3 == 0
            lines.append(
                f'{10 if positive else 0},{index % 7},'
                f'{"positive" if positive else "negative"}'
            )

        result = run_rugged_data_pipeline(
            SimpleUploadedFile(
                'classification-cv.csv',
                '\n'.join(lines).encode(),
                content_type='text/csv',
            ),
            target_column='outcome',
            problem_type='CLASSIFICATION',
            selected_outputs=['report'],
        )

        summary = result['results_payload']['model_summary']
        self.assertEqual(summary['cross_validation_folds'], 5)
        self.assertIn('5-fold cross-validation', summary['validation_method'])
        best = next(
            model for model in result['recommended_models']
            if model['name'] == summary['best_model']
        )
        self.assertEqual(best['cross_validation']['folds'], 5)
        self.assertIn(
            'balanced_accuracy',
            best['cross_validation']['metrics'],
        )
        self.assertTrue(
            any(
                {'roc_auc', 'log_loss', 'brier_score'}.issubset(model['metrics'])
                for model in result['recommended_models']
                if model['name'].endswith('classifier')
            )
        )
        self.assertTrue({
            'Gaussian Naive Bayes',
            'K-nearest neighbors classifier',
            'Decision tree classifier',
        }.issubset({model['name'] for model in result['recommended_models']}))
        json.dumps(result, allow_nan=False)

    def test_cross_validation_ranks_regression_candidates(self):
        lines = ['signal,noise,target']
        for index in range(80):
            lines.append(f'{index},{index % 5},{3 * index + (index % 4)}')

        result = run_rugged_data_pipeline(
            SimpleUploadedFile(
                'regression-cv.csv',
                '\n'.join(lines).encode(),
                content_type='text/csv',
            ),
            target_column='target',
            problem_type='REGRESSION',
            selected_outputs=['report'],
        )

        summary = result['results_payload']['model_summary']
        self.assertEqual(summary['cross_validation_folds'], 5)
        self.assertIn('rmse', summary['cross_validation_metrics'])
        self.assertIn('mae', summary['holdout_metrics'])
        self.assertTrue(
            all(
                model['cross_validation']['folds'] == 5
                for model in result['recommended_models']
                if model.get('is_best')
            )
        )

    def test_large_datasets_use_three_cross_validation_folds(self):
        rows = [{'__target': index} for index in range(1200)]

        folds = _cross_validation_folds(rows, 'REGRESSION')

        self.assertEqual(len(folds), 3)
        self.assertEqual(
            sum(len(validation_rows) for _, validation_rows in folds),
            len(rows),
        )

    def test_time_validation_holds_out_later_dates_and_uses_expanding_folds(self):
        lines = ['event_date,signal,target']
        for index in range(80):
            event_date = date(2024, 1, 1) + timedelta(days=index)
            lines.append(f'{event_date.isoformat()},{index},{index * 3 + index % 4}')

        result = run_rugged_data_pipeline(
            SimpleUploadedFile(
                'temporal-regression.csv',
                '\n'.join(lines).encode(),
                content_type='text/csv',
            ),
            target_column='target',
            problem_type='REGRESSION',
            validation_strategy='TIME',
            time_column='event_date',
            selected_outputs=['report'],
        )

        summary = result['results_payload']['model_summary']
        self.assertEqual(summary['validation_strategy'], 'TIME')
        self.assertEqual(summary['time_column'], 'event_date')
        self.assertEqual(summary['training_end'], '2024-03-04')
        self.assertEqual(summary['validation_start'], '2024-03-05')
        self.assertEqual(summary['validation_end'], '2024-03-20')
        self.assertEqual(summary['cross_validation_folds'], 5)
        self.assertIn('Expanding-window', summary['validation_method'])
        self.assertIn(
            'rows with the same date stay together',
            result['report_markdown'].casefold(),
        )

    def test_time_splits_keep_equal_dates_together_and_expand_training_window(self):
        rows = []
        for day_index in range(12):
            event_date = date(2024, 1, 1) + timedelta(days=day_index)
            for observation in range(2):
                rows.append({
                    '__time': event_date,
                    '__target': day_index + observation,
                })

        train_indices, test_indices = _time_ordered_split_indices(rows)
        self.assertLess(
            max(rows[index]['__time'] for index in train_indices),
            min(rows[index]['__time'] for index in test_indices),
        )

        folds = _time_ordered_cross_validation_folds(rows)
        self.assertEqual(len(folds), 5)
        previous_training_size = 0
        for training_rows, validation_rows in folds:
            self.assertLess(
                max(row['__time'] for row in training_rows),
                min(row['__time'] for row in validation_rows),
            )
            self.assertGreater(len(training_rows), previous_training_size)
            previous_training_size = len(training_rows)

    def test_time_validation_rejects_non_date_time_columns(self):
        with self.assertRaisesMessage(PipelineError, 'requires a date column'):
            run_rugged_data_pipeline(
                SimpleUploadedFile(
                    'invalid-time.csv',
                    b'event_date,signal,target\n'
                    b'not-a-date,1,5\n'
                    b'also-not-a-date,2,7\n'
                    b'and-not-a-date,3,9\n',
                    content_type='text/csv',
                ),
                target_column='target',
                problem_type='REGRESSION',
                validation_strategy='TIME',
                time_column='event_date',
                selected_outputs=['report'],
            )

    def test_auto_target_detection_recognizes_common_domain_target_names(self):
        lines = ['ph,potability']
        for index in range(20):
            lines.append(f'{index + 1},{1 if index % 3 == 0 else 0}')

        result = run_rugged_data_pipeline(
            SimpleUploadedFile(
                'water.csv',
                '\n'.join(lines).encode(),
                content_type='text/csv',
            )
        )

        self.assertEqual(result['target_column'], 'potability')
        self.assertEqual(result['problem_type'], 'CLASSIFICATION')

    def test_unsupervised_run_reports_algorithms_without_claiming_predictive_winner(self):
        uploaded_file = SimpleUploadedFile(
            'no-target.csv',
            b'exposure,segment\n10,retail\n12,retail\n15,commercial\n'
            b'18,retail\n20,commercial\n22,retail\n25,commercial\n'
            b'28,retail\n30,commercial\n33,retail\n36,commercial\n90,retail\n',
            content_type='text/csv',
        )

        result = run_rugged_data_pipeline(
            uploaded_file,
            problem_type='UNSUPERVISED',
            selected_outputs=['report'],
        )

        self.assertEqual(result['problem_type'], 'UNSUPERVISED')
        self.assertEqual(
            result['raw_profile']['target_leakage_screen']['status'],
            'not_applicable',
        )
        self.assertIsNone(result['results_payload']['summary']['best_model'])
        self.assertEqual(
            result['results_payload']['summary']['selection_metric'],
            'descriptive outlier profile',
        )
        self.assertTrue(
            {'Isolation Forest', 'Principal component analysis'}.issubset(
                {model['name'] for model in result['recommended_models']}
            )
        )
        clustering_models = [
            model for model in result['recommended_models']
            if model['name'].startswith((
                'K-means clustering',
                'MiniBatch K-means clustering',
            ))
        ]
        self.assertTrue(clustering_models)
        self.assertTrue(all(model['status'] == 'evaluated' for model in clustering_models))
        self.assertTrue(all(
            -1 <= model['metrics']['silhouette_score'] <= 1
            and model['metrics']['fit_rows'] <= 2000
            for model in clustering_models
        ))
        json.dumps({
            'raw_profile': result['raw_profile'],
            'recommended_models': result['recommended_models'],
            'results_payload': result['results_payload'],
        })

    def test_clustering_runtime_and_silhouette_are_bounded_on_large_inputs(self):
        rows = [{'exposure': float(index % 100)} for index in range(2001)]

        candidates, sklearn_available = _unsupervised_candidates(
            rows,
            ['exposure'],
            [],
        )

        self.assertTrue(sklearn_available)
        clustering_models = [
            model for model in candidates
            if model['name'].startswith((
                'K-means clustering',
                'MiniBatch K-means clustering',
            ))
        ]
        self.assertTrue(clustering_models)
        self.assertTrue(all(
            model['metrics']['fit_rows'] == 2000
            and model['metrics']['silhouette_sample_size'] == 500
            for model in clustering_models
        ))

    def test_pasted_unsupervised_run_persists_json_safe_diagnostics(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('pipeline-upload'),
            {
                'csv_text': (
                    'exposure,segment\n10,retail\n12,retail\n15,commercial\n'
                    '18,retail\n20,commercial\n22,retail\n25,commercial\n'
                    '28,retail\n30,commercial\n33,retail\n36,commercial\n90,retail\n'
                ),
                'problem_type': 'UNSUPERVISED',
                'outputs': ['report'],
            },
        )
        self.assertTrue(process_next_pipeline_run())

        run = AnalysisRun.objects.get(owner=self.user)
        run.refresh_from_db()
        self.assertRedirects(response, run.get_absolute_url())
        self.assertEqual(run.status, AnalysisRun.Status.COMPLETED)
        json.dumps(run.recommended_models)

    def test_pipeline_upload_queues_private_csv_and_worker_removes_source(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('pipeline-upload'),
            {
                'target_column': 'Target',
                'outputs': ['report'],
                'file': SimpleUploadedFile(
                    'queued.csv',
                    self.make_csv(),
                    content_type='text/csv',
                ),
            },
        )
        run = AnalysisRun.objects.get(owner=self.user)
        self.assertRedirects(response, run.get_absolute_url())
        self.assertEqual(run.status, AnalysisRun.Status.PENDING)
        self.assertTrue(run.source_csv)
        status = self.client.get(
            reverse('pipeline-status', kwargs={'pk': run.pk})
        )
        self.assertEqual(status.json()['status'], AnalysisRun.Status.PENDING)

        self.assertTrue(process_next_pipeline_run())
        run.refresh_from_db()
        self.assertEqual(run.status, AnalysisRun.Status.COMPLETED)
        self.assertIsNone(run.source_csv)
        self.assertEqual(run.attempt_count, 1)
        self.assertIn('runtime', run.analysis_manifest)

    def test_group_validation_keeps_groups_separate_in_holdout_and_folds(self):
        rows = [
            {'__group': f'group-{group}', '__target': group + row}
            for group in range(6)
            for row in range(5)
        ]
        train_indices, test_indices = _group_ordered_split_indices(rows)
        train_groups = {rows[index]['__group'] for index in train_indices}
        test_groups = {rows[index]['__group'] for index in test_indices}
        self.assertTrue(train_indices)
        self.assertTrue(test_indices)
        self.assertFalse(train_groups & test_groups)

        folds = _group_cross_validation_folds(rows)
        self.assertEqual(len(folds), 5)
        for train_rows, validation_rows in folds:
            self.assertFalse(
                {row['__group'] for row in train_rows}
                & {row['__group'] for row in validation_rows}
            )

    def test_pipeline_supports_group_split_and_excludes_group_feature(self):
        lines = ['member,signal,target']
        for group in range(10):
            for record in range(2):
                lines.append(
                    f'member-{group},{record},{group * 10 + record}'
                )
        lines.append(',1,999')

        result = run_rugged_data_pipeline(
            SimpleUploadedFile(
                'grouped.csv',
                '\n'.join(lines).encode(),
                content_type='text/csv',
            ),
            target_column='target',
            problem_type='REGRESSION',
            validation_strategy='GROUP',
            group_column='member',
            selected_outputs=['report'],
        )

        summary = result['results_payload']['model_summary']
        self.assertEqual(summary['validation_strategy'], 'GROUP')
        self.assertEqual(summary['group_column'], 'member')
        self.assertEqual(summary['cross_validation_folds'], 0)
        self.assertEqual(result['results_payload']['summary']['rows_missing_group'], 1)
        self.assertEqual(
            result['results_payload']['summary']['rows_used_for_modeling'],
            20,
        )
        self.assertNotIn(
            'member',
            [item['feature'] for item in result['results_payload']['feature_importances']],
        )
        json.dumps(result, allow_nan=False)

    def test_holdout_bootstrap_intervals_are_available_and_caveated(self):
        actual = ['yes' if index % 2 else 'no' for index in range(40)]
        predicted = [
            value if index % 5 else ('no' if value == 'yes' else 'yes')
            for index, value in enumerate(actual)
        ]

        intervals = _bootstrap_holdout_intervals(
            'CLASSIFICATION',
            actual,
            predicted,
        )

        self.assertTrue(intervals['available'])
        self.assertIn('balanced_accuracy', intervals['metrics'])
        self.assertIn('do not account', intervals['note'])

    def test_pipeline_rejects_extension_size_and_row_limit_violations(self):
        with self.assertRaisesMessage(PipelineError, '.csv extension'):
            run_rugged_data_pipeline(
                SimpleUploadedFile('portfolio.txt', b'value\n1\n'),
            )

        oversized = SimpleUploadedFile(
            'oversized.csv',
            b'x' * (MAX_PIPELINE_FILE_BYTES + 1),
        )
        with self.assertRaisesMessage(PipelineError, '3 MB or smaller'):
            run_rugged_data_pipeline(oversized)

        too_many_rows = SimpleUploadedFile(
            'too-many.csv',
            b'value\n' + (b'1\n' * 5001),
        )
        with self.assertRaisesMessage(PipelineError, 'at most 5,000'):
            run_rugged_data_pipeline(too_many_rows)

        extreme_values = SimpleUploadedFile(
            'extreme.csv',
            b'value\n1e76\n2\n',
        )
        with self.assertRaisesMessage(PipelineError, 'supported magnitude of 1e75'):
            run_rugged_data_pipeline(extreme_values)

    def test_selected_outputs_control_report_and_preview_retention(self):
        uploaded_file = SimpleUploadedFile(
            'portfolio.csv',
            self.make_csv(),
            content_type='text/csv',
        )

        result = run_rugged_data_pipeline(
            uploaded_file,
            target_column='Target',
            selected_outputs=['charts'],
        )

        self.assertEqual(result['selected_outputs'], ['charts'])
        self.assertEqual(result['report_markdown'], '')
        self.assertNotIn('cleaned_preview', result['results_payload'])
        self.assertTrue(result['results_payload']['chart_specs'])

    def test_upload_form_validates_extension_and_output_choices(self):
        valid_file = SimpleUploadedFile(
            'data.csv',
            b'value\n1\n',
            content_type='text/csv',
        )
        form = PipelineUploadForm(
            data={'outputs': ['charts', 'report']},
            files={'file': valid_file},
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['title'], 'data')

        invalid_file = SimpleUploadedFile('data.xls', b'value\n1\n')
        invalid_form = PipelineUploadForm(
            data={'outputs': ['charts', 'unknown']},
            files={'file': invalid_file},
        )
        self.assertFalse(invalid_form.is_valid())
        self.assertIn('file', invalid_form.errors)
        self.assertIn('outputs', invalid_form.errors)

        paste_form = PipelineUploadForm(
            data={
                'csv_text': 'amount,target\n1,10\n2,20',
                'target_column': 'target',
                'problem_type': 'REGRESSION',
                'outputs': ['report'],
            }
        )
        self.assertTrue(paste_form.is_valid(), paste_form.errors)
        both_inputs_form = PipelineUploadForm(
            data={'csv_text': 'amount,target\n1,10', 'outputs': ['report']},
            files={'file': SimpleUploadedFile('data.csv', b'amount,target\n1,10')},
        )
        self.assertFalse(both_inputs_form.is_valid())

    def test_pasted_csv_can_complete_a_selected_report_run(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('pipeline-upload'),
            {
                'csv_text': (
                    'copy,target\n'
                    '1,1\n2,2\n3,3\n4,4\n5,5\n6,6\n'
                    '7,7\n8,8\n9,9\n10,10\n11,11\n12,12'
                ),
                'target_column': 'target',
                'problem_type': 'REGRESSION',
                'outputs': ['report'],
            },
        )
        self.assertTrue(process_next_pipeline_run())

        run = AnalysisRun.objects.get(owner=self.user)
        run.refresh_from_db()
        self.assertRedirects(response, run.get_absolute_url())
        self.assertEqual(run.status, AnalysisRun.Status.COMPLETED)
        self.assertEqual(run.problem_type, 'REGRESSION')
        self.assertIn('Automated Data Workflow Report', run.report_markdown)
        self.assertIn('Target leakage screen', run.report_markdown)
        detail = self.client.get(run.get_absolute_url())
        self.assertContains(detail, 'Target-leakage screen')
        self.assertContains(detail, 'Exact target copy')
        self.assertNotIn('cleaned_preview', run.results_payload)

    def test_pipeline_views_keep_runs_private_and_serve_only_selected_outputs(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('pipeline-upload'),
            {
                'target_column': 'Target',
                'outputs': ['report', 'cleaned_preview'],
                'scale_numeric': 'on',
                'impute_missing': 'on',
                'missing_indicators': 'on',
                'group_rare_categories': 'on',
                'derive_date_features': 'on',
                'engineer_interactions': 'on',
                'file': SimpleUploadedFile(
                    'private portfolio.csv',
                    self.make_csv(),
                    content_type='text/csv',
                ),
            },
        )
        self.assertTrue(process_next_pipeline_run())

        run = AnalysisRun.objects.get(owner=self.user)
        run.refresh_from_db()
        self.assertRedirects(response, run.get_absolute_url())
        self.assertEqual(run.status, AnalysisRun.Status.COMPLETED)
        self.assertEqual(run.selected_outputs, ['report', 'cleaned_preview'])
        self.assertEqual(run.results_payload['chart_specs'], [])
        self.assertIn('validation_agreement', run.results_payload)

        detail = self.client.get(run.get_absolute_url())
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Data health')
        self.assertContains(detail, 'Analytical report')
        self.assertContains(detail, 'Selection-sensitivity check')
        self.assertContains(detail, 'Do cross-validation and holdout point')
        self.assertContains(detail, 'Root mean squared error')
        self.assertContains(detail, 'data-report-dialog')
        self.assertContains(detail, 'data-open-report')
        self.assertContains(detail, 'pipeline-model-card')
        self.assertContains(detail, 'pipeline-report-reading-grid has-preview')
        self.assertContains(detail, 'report-preview-heading')
        self.assertIn(
            '<section class="pipeline-report-section"><h2>Data health</h2>',
            detail.content.decode('utf-8'),
        )
        self.assertContains(detail, 'Delete run')
        self.assertContains(detail, 'Each row is one cleaned record')
        self.assertContains(detail, 'standard deviation away')
        first_preview_value = run.results_payload['cleaned_preview']['rows'][0][0]
        self.assertIsInstance(first_preview_value, float)
        self.assertContains(
            detail,
            f'<td>{preview_value(first_preview_value)}</td>',
            html=True,
        )
        self.assertContains(
            detail,
            '<h1>Automated Data Workflow Report</h1>',
            html=True,
        )
        self.assertNotContains(detail, 'Interactive workflow charts')

        markdown = self.client.get(
            reverse('pipeline-report-md', kwargs={'pk': run.pk})
        )
        html_report = self.client.get(
            reverse('pipeline-report-html', kwargs={'pk': run.pk})
        )
        cleaned_csv = self.client.get(
            reverse('pipeline-cleaned-csv', kwargs={'pk': run.pk})
        )
        self.assertEqual(markdown.status_code, 200)
        self.assertIn('attachment;', markdown['Content-Disposition'])
        self.assertEqual(html_report.status_code, 200)
        self.assertIn(
            '<section class="pipeline-report-section">',
            html_report.content.decode('utf-8'),
        )
        self.assertEqual(cleaned_csv.status_code, 200)
        self.assertIn('attachment;', cleaned_csv['Content-Disposition'])
        self.assertIn(
            str(first_preview_value),
            cleaned_csv.content.decode('utf-8'),
        )

        selected_preview_download = self.client.get(
            reverse('pipeline-cleaned-csv', kwargs={'pk': run.pk})
        )
        self.assertEqual(selected_preview_download.status_code, 200)

        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(run.get_absolute_url()).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse('pipeline-report-md', kwargs={'pk': run.pk})
            ).status_code,
            404,
        )

    def test_pipeline_run_deletion_requires_owner_and_confirmation_post(self):
        run = AnalysisRun.objects.create(
            owner=self.user,
            title='Delete test run',
            status=AnalysisRun.Status.COMPLETED,
            selected_outputs=['report'],
            report_markdown='Saved output',
        )
        delete_url = reverse('pipeline-delete', kwargs={'pk': run.pk})

        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(delete_url).status_code, 404)
        self.assertEqual(self.client.post(delete_url).status_code, 404)
        self.assertTrue(AnalysisRun.objects.filter(pk=run.pk).exists())

        self.client.force_login(self.user)
        confirmation = self.client.get(delete_url)
        self.assertEqual(confirmation.status_code, 200)
        self.assertTrue(AnalysisRun.objects.filter(pk=run.pk).exists())
        self.assertContains(confirmation, 'Yes, delete run')
        response = self.client.post(delete_url)

        self.assertRedirects(response, reverse('pipeline-history'))
        self.assertFalse(AnalysisRun.objects.filter(pk=run.pk).exists())

    def test_pipeline_report_endpoint_rejects_unselected_report(self):
        run = AnalysisRun.objects.create(
            owner=self.user,
            title='Private output selection',
            status=AnalysisRun.Status.COMPLETED,
            selected_outputs=['charts'],
            results_payload={'chart_specs': []},
        )
        self.client.force_login(self.user)

        response = self.client.get(
            reverse('pipeline-report-md', kwargs={'pk': run.pk})
        )

        self.assertEqual(response.status_code, 404)

# Create your tests here.
