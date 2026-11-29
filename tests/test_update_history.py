"""Contract tests for the persisted successful-update journal."""

import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import client
import torrent_updater as updater

from _fixtures import metainfo


class UpdateHistoryContracts(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.history = self.directory / 'torrent_updates.log'
        self.run_log = self.directory / 'torrent_updater.log'
        self.current = dict(hash='old-hash', name='Old release', save_path='/downloads',
                            category='tv', tags='', state='stoppedUP')
        self.candidate_name = 'Release'
        owner = self

        class Candidate:
            def __init__(self, auth, topic_id, session=None):
                self.display_id = str(topic_id)
                self.fingerprint = 'new-hash'
                self.session = session

            def download_torrent(self):
                return metainfo(owner.candidate_name.encode())

        self.adapter = Candidate
        self.client = client.QBT.__new__(client.QBT)
        self.client.get_torrent_by_topic = Mock(return_value=self.current)
        self.client.skipped = Mock(return_value=False)
        self.client.refresh_torrent = Mock(return_value=self.current)
        self.client.replace_torrent = Mock(return_value=client.ReplacementResult.UPDATED)
        definition = SimpleNamespace(adapter=Candidate, fingerprint='hash',
                                     prepare_topics=None, access='public')
        self.config = SimpleNamespace(
            client=self.client, work_dir=directory.name, dry_run=False, network={},
            registry={'rutor': definition}, tracker_ids={'rutor': ['123']},
            auth={'rutor': {'url': 'https://rutor.invalid', 'attempts': 1, 'timeout': 1}},
            log_filter=lambda: logging.Filter(),
        )
        self.root_handlers = logging.getLogger().handlers[:]
        self.history_handlers = logging.getLogger('torrupd.updates').handlers[:]
        self.addCleanup(self.clean_handlers)

    def clean_handlers(self, include_history=True):
        pairs = [(logging.getLogger(), self.root_handlers)]
        if include_history:
            pairs.append((logging.getLogger('torrupd.updates'), self.history_handlers))
        for logger, saved in pairs:
            for handler in logger.handlers:
                if handler not in saved:
                    handler.close()
            logger.handlers[:] = saved

    def run_main(self):
        with patch.object(updater, 'Conf', return_value=self.config), \
                patch.object(updater, 'log_file_path', return_value=str(self.run_log)), \
                patch.object(updater.requests, 'get', return_value=SimpleNamespace(status_code=200)):
            try:
                updater.main()
            finally:
                self.clean_handlers(include_history=False)

    def lines(self):
        return self.history.read_text(encoding='utf-8').splitlines() if self.history.exists() else []

    def test_success_has_timestamp_tracker_name_and_topic_then_appends_next_run(self):
        self.run_main()
        self.assertEqual(len(self.lines()), 1)
        self.assertRegex(
            self.lines()[0],
            r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[rutor\] Release updated '
            r'\(topic 123, category tv\)$',
        )
        self.run_main()
        self.assertEqual(len(self.lines()), 2)
        self.assertNotIn('TorrUpd run started', self.history.read_text())
        self.client.replace_torrent.assert_called()

    def test_failed_qbittorrent_replacement_and_dry_run_have_no_history(self):
        for result in (client.ReplacementResult.SKIPPED, client.ReplacementResult.ROLLED_BACK,
                       client.ReplacementResult.NEEDS_REVIEW):
            with self.subTest(result=result):
                self.client.replace_torrent.return_value = result
                self.run_main()
                self.assertEqual(self.lines(), [])
        self.config.dry_run = True
        self.client.replace_torrent.reset_mock()
        self.run_main()
        self.assertEqual(self.lines(), [])
        self.client.replace_torrent.assert_not_called()

    def test_unchanged_torrent_has_no_history(self):
        self.current['hash'] = 'new-hash'
        self.run_main()
        self.assertEqual(self.lines(), [])
        self.client.replace_torrent.assert_not_called()

    def test_torrent_name_and_category_are_one_line(self):
        self.candidate_name = 'Release\r\nsecond\tpart'
        self.current['category'] = 'tv\nanime'
        self.run_main()
        self.assertEqual(len(self.lines()), 1)
        self.assertIn('Release second part updated (topic 123, category tv anime)', self.lines()[0])

    def test_history_uses_credential_redaction(self):
        from config import SecretFilter

        self.candidate_name = 'Release sample-secret'
        self.config.log_filter = lambda: SecretFilter(['sample-secret'])
        self.run_main()
        self.assertNotIn('sample-secret', self.history.read_text())
        self.assertIn('Release [redacted] updated', self.lines()[0])

    def test_history_handler_is_removed_when_run_raises(self):
        before = logging.getLogger('torrupd.updates').handlers[:]
        failure = patch.object(updater, 'run', side_effect=RuntimeError('injected client error'))
        with failure, self.assertRaisesRegex(RuntimeError, 'injected client error'):
            self.run_main()
        self.assertEqual(logging.getLogger('torrupd.updates').handlers, before)
        self.assertEqual(self.lines(), [])

    def test_transmission_failure_is_excluded_and_labels_retry_success_is_recorded(self):
        transmission = client.TM.__new__(client.TM)
        transmission.get_torrent_by_topic = Mock(return_value=self.current)
        transmission.skipped = Mock(return_value=False)
        transmission.refresh_torrent = Mock(return_value=self.current)
        transmission.remove_torrent = Mock()
        transmission.client = Mock()
        self.config.client = transmission
        transmission.client.add_torrent.side_effect = RuntimeError('client unavailable')
        self.run_main()
        self.assertEqual(self.lines(), [])
        self.current['tags'] = ['archive']
        transmission.client.add_torrent.side_effect = [RuntimeError('labels unsupported'), Mock()]
        self.run_main()
        self.assertEqual(len(self.lines()), 1)
        self.assertIn('[rutor] Release updated (topic 123, category tv)', self.lines()[0])


if __name__ == '__main__':
    unittest.main()
