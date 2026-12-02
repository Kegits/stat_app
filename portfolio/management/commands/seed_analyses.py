from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.db import transaction

from portfolio.models import AnalysisPost, Dataset, ModelArtifact, PeerChallenge


class Command(BaseCommand):
    help = 'Create representative analysis briefs and peer challenges.'

    @transaction.atomic
    def handle(self, *args, **options):
        author, author_created = User.objects.get_or_create(
            username='greenline-analyst',
            defaults={'email': 'analyst@example.invalid'},
        )
        if author_created:
            author.set_unusable_password()
            author.save(update_fields=['password'])

        reviewer, reviewer_created = User.objects.get_or_create(
            username='greenline-reviewer',
            defaults={'email': 'reviewer@example.invalid'},
        )
        if reviewer_created:
            reviewer.set_unusable_password()
            reviewer.save(update_fields=['password'])

        frequency_analysis, _ = AnalysisPost.objects.update_or_create(
            slug='motor-frequency-stress-test',
            defaults={
                'title': 'Motor frequency stress test: earned premium adequacy',
                'author': author,
                'domain': AnalysisPost.Domain.ACTUARIAL,
                'key_claim': (
                    'A 10% increase in claim frequency raises the indicated '
                    'earned premium by approximately 8.7% in this illustrative portfolio.'
                ),
                'uncertainty_summary': (
                    'Bootstrap 90% interval for the indicated change: 5.2% to 12.4%.'
                ),
                'sample_window': '2019–2024 earned exposures; synthetic example data',
                'assumptions': [
                    'Exposure is measured consistently across accident years.',
                    'Reported claims are developed to a common maturity basis.',
                    'Severity and expense levels are held constant in this frequency-only shock.',
                ],
                'scenario_grid': {
                    'base_case': {
                        'label': 'Base case',
                        'metrics': {
                            'indicated_rate_change': '0.0%',
                            'annual_expected_loss': 'KES 18.4 million',
                            'tail_loss_at_99pct': 'KES 61.2 million',
                        },
                        'assumptions': [
                            'Observed frequency and severity.',
                            'Current exposure mix is representative.',
                        ],
                    },
                    'frequency_plus_10pct': {
                        'label': 'Claim frequency +10%',
                        'metrics': {
                            'indicated_rate_change': '+8.7%',
                            'annual_expected_loss': 'KES 20.2 million',
                            'tail_loss_at_99pct': 'KES 67.8 million',
                        },
                        'assumptions': [
                            'Claim frequency increases by 10%.',
                            'Severity and exposure mix remain unchanged.',
                        ],
                    },
                    'frequency_plus_20pct': {
                        'label': 'Claim frequency +20%',
                        'metrics': {
                            'indicated_rate_change': '+17.5%',
                            'annual_expected_loss': 'KES 22.1 million',
                            'tail_loss_at_99pct': 'KES 74.4 million',
                        },
                        'assumptions': [
                            'Claim frequency increases by 20%.',
                            'No behavioral response or portfolio re-mix is modeled.',
                        ],
                    },
                },
                'limitations': (
                    'Synthetic demonstration values only. Actual pricing decisions require '
                    'validated exposure, development, expense, and reinsurance data.'
                ),
                'body': (
                    'This brief isolates frequency risk to make the stress response visible. '
                    'The scenario grid contains stored outputs and does not run simulations '
                    'during a page request. The premium response is not a causal estimate '
                    'and should not be interpreted as a market indication.'
                ),
                'version': 1,
                'is_pro': False,
                'pro_asset_url': '',
            },
        )

        tail_analysis, _ = AnalysisPost.objects.update_or_create(
            slug='tail-risk-reserving-toolkit',
            defaults={
                'title': 'Tail-risk reserve diagnostics under severity drift',
                'author': author,
                'domain': AnalysisPost.Domain.TAIL_RISK,
                'key_claim': (
                    'A heavier severity tail can materially widen the reserve range '
                    'even when the central estimate is stable.'
                ),
                'uncertainty_summary': (
                    'Illustrative 95% reserve range: KES 42 million to KES 68 million.'
                ),
                'sample_window': 'Synthetic development triangles; 12 origin periods',
                'assumptions': [
                    'Triangle structure is suitable for the selected development method.',
                    'Extreme observations are reviewed rather than automatically removed.',
                ],
                'scenario_grid': {
                    'baseline_tail': {
                        'label': 'Baseline severity tail',
                        'metrics': {
                            'central_reserve': 'KES 51 million',
                            '95pct_upper_estimate': 'KES 63 million',
                        },
                    },
                    'heavier_tail': {
                        'label': 'Heavier severity tail',
                        'metrics': {
                            'central_reserve': 'KES 53 million',
                            '95pct_upper_estimate': 'KES 68 million',
                        },
                        'assumptions': [
                            'Severity tail index reduced in a sensitivity-only scenario.',
                        ],
                    },
                },
                'limitations': (
                    'Synthetic values for demonstration; no implied reserving advice.'
                ),
                'body': (
                    'The purpose of this brief is to compare tail-sensitive diagnostics, '
                    'not to select a reserve point estimate. Model fit, settlement patterns, '
                    'and external inflation assumptions require separate validation.'
                ),
                'version': 1,
                'is_pro': True,
                'pro_asset_url': 'https://example.invalid/pro/tail-risk-reserving-toolkit',
            },
        )

        motor_dataset, _ = Dataset.objects.update_or_create(
            slug='synthetic-motor-frequency-profile',
            defaults={
                'name': 'Synthetic motor frequency profile',
                'uploader': author,
                'description': (
                    'A synthetic, aggregate-only exposure and claim-frequency '
                    'profile for demonstrating pricing stress tests.'
                ),
                'source_notes': (
                    'Generated example data; no real policyholder or claim records.'
                ),
                'row_count': 1200,
                'column_count': 4,
                'schema_summary': {
                    'accident_year': {
                        'type': 'integer',
                        'non_missing_count': 1200,
                        'min': 2019,
                        'median': 2021,
                        'max': 2024,
                        'p95': 2024,
                        'p99': 2024,
                    },
                    'vehicle_class': {
                        'type': 'categorical',
                        'non_missing_count': 1194,
                        'unique_count': 4,
                    },
                    'earned_exposure': {
                        'type': 'number',
                        'non_missing_count': 1198,
                        'min': 0.1,
                        'median': 1.0,
                        'max': 12.0,
                        'p95': 3.2,
                        'p99': 6.7,
                    },
                    'claim_count': {
                        'type': 'integer',
                        'non_missing_count': 1196,
                        'min': 0,
                        'median': 0,
                        'max': 9,
                        'p95': 3,
                        'p99': 5,
                    },
                },
                'missingness_summary': {
                    'accident_year': {
                        'missing_count': 0,
                        'missing_percentage': 0,
                    },
                    'vehicle_class': {
                        'missing_count': 6,
                        'missing_percentage': 0.5,
                    },
                    'earned_exposure': {
                        'missing_count': 2,
                        'missing_percentage': 0.17,
                    },
                    'claim_count': {
                        'missing_count': 4,
                        'missing_percentage': 0.33,
                    },
                },
                'is_pro_only': False,
            },
        )
        frequency_analysis.datasets.set([motor_dataset])

        ModelArtifact.objects.update_or_create(
            post=frequency_analysis,
            name='Motor premium demo scorer',
            defaults={
                'version': 'v1',
                'model_type': 'Illustrative GLM-style demo',
                'artifact_path': '',
                'input_schema': [
                    {
                        'name': 'frequency_change_pct',
                        'label': 'Claim frequency change (%)',
                        'type': 'number',
                        'min': -50,
                        'max': 100,
                        'default': 10,
                    },
                    {
                        'name': 'vehicle_class',
                        'label': 'Vehicle class',
                        'type': 'categorical',
                        'choices': ['private', 'commercial', 'motorcycle'],
                        'default': 'private',
                    },
                ],
                'default_inputs': {},
                'output_label': 'Illustrative premium change',
                'methodology_note': (
                    'No trained model artifact is attached. The endpoint uses a '
                    'simple numeric-input average solely to demonstrate the interface.'
                ),
                'training_data_scope': (
                    'Synthetic demonstration inputs; no production training data.'
                ),
                'uncertainty_summary': (
                    'No calibrated prediction interval is available in demo mode.'
                ),
            },
        )

        PeerChallenge.objects.get_or_create(
            post=frequency_analysis,
            challenger=reviewer,
            category=PeerChallenge.Category.DRIFT,
            critique=(
                'Check whether the latest earned exposure mix differs from the training window.'
            ),
            defaults={
                'proposed_check': (
                    'Compare frequency by vehicle class and policy tenure across accident years.'
                ),
            },
        )
        PeerChallenge.objects.get_or_create(
            post=frequency_analysis,
            challenger=reviewer,
            category=PeerChallenge.Category.TAIL,
            critique=(
                'The 99th-percentile stress may be sensitive to a small number of large claims.'
            ),
            defaults={
                'proposed_check': (
                    'Report leave-one-large-claim-out sensitivity and compare tail models.'
                ),
                'resolved_in_version': 2,
            },
        )
        PeerChallenge.objects.get_or_create(
            post=tail_analysis,
            challenger=reviewer,
            category=PeerChallenge.Category.MISSING,
            critique=(
                'Clarify how immature origin periods and missing development cells are handled.'
            ),
            defaults={
                'proposed_check': (
                    'Show a maturity mask and rerun diagnostics on fully developed periods.'
                ),
            },
        )

        self.stdout.write(
            self.style.SUCCESS(
                'Seeded analyses, a dataset profile, a demo scorer, and peer challenges.'
            )
        )
