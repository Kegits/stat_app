import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from portfolio.pipeline_jobs import process_next_pipeline_run


class Command(BaseCommand):
    help = 'Process queued statistical analysis pipeline runs.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--poll-interval',
            type=float,
            default=3,
            help='Seconds to wait when no queued work is available.',
        )
        parser.add_argument(
            '--once',
            action='store_true',
            help='Process at most one queued run, then exit.',
        )

    def handle(self, *args, **options):
        poll_interval = options['poll_interval']
        if poll_interval <= 0:
            raise CommandError('--poll-interval must be greater than zero.')
        self.stdout.write('Pipeline worker started.')
        while True:
            close_old_connections()
            processed = process_next_pipeline_run()
            if processed:
                self.stdout.write('Processed one pipeline run.')
            if options['once']:
                break
            if not processed:
                time.sleep(poll_interval)
