import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import generate_detail_layout as layout


class LayoutSubmissionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.receipt = Path(directory.name) / 'scene.task.json'
        self.payload = {'model': layout.MODEL, 'prompt': 'Empty red studio',
                        'size': '4:5', 'resolution': '2k', 'quality': 'high', 'n': 1}

    @patch.object(layout, 'api_request')
    def test_resume_existing_task_instead_of_posting_again(self, api):
        api.return_value = {'data': [{'task_id': 'task_test'}]}
        for _ in range(2):
            self.assertEqual(layout.submit_or_resume(self.receipt, self.payload, 'key'), 'task_test')
        api.assert_called_once_with('/images/generations', 'key', self.payload)
        self.assertEqual(json.loads(self.receipt.read_text())['task_id'], 'task_test')

    @patch.object(layout, 'api_request')
    def test_ambiguous_submit_does_not_trigger_second_charge(self, api):
        api.side_effect = URLError('connection interrupted')
        with self.assertRaises(URLError):
            layout.submit_or_resume(self.receipt, self.payload, 'key')
        with self.assertRaises(layout.LayoutError):
            layout.submit_or_resume(self.receipt, self.payload, 'key')
        self.assertEqual(api.call_count, 1)

    @patch.object(layout, 'api_request')
    def test_explicit_rejection_allows_retry_after_fixing_configuration(self, api):
        api.side_effect = HTTPError(layout.API, 401, 'rejected', None, None)
        with self.assertRaises(HTTPError):
            layout.submit_or_resume(self.receipt, self.payload, 'key')
        self.assertFalse(self.receipt.exists())
