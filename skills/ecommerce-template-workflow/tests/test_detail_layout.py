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
        self.payload = {'model': 'gpt-image-2.5-ext', 'version': 'flare',
                        'prompt': 'Empty red studio', 'size': '4:5', 'resolution': '1K', 'n': 1}

    @patch.object(layout, 'save_layout', return_value=[896, 1120])
    @patch.object(layout, 'api_request')
    def test_cli_submits_default_ext_request(self, api, save):
        prompt = self.receipt.with_name('prompt.txt')
        prompt.write_text(self.payload['prompt'], encoding='utf-8')
        for name, response in (
            ('accepted', {'data': {'id': 'task_test'}}),
            ('submitted', {'data': [{'task_id': 'task_test'}]}),
        ):
            with self.subTest(name=name):
                output = self.receipt.with_name(f'{name}.png')
                api.reset_mock()
                api.side_effect = [response, {'data': {'status': 'completed'}}]
                with patch.object(sys, 'argv', ['generate_detail_layout.py', str(prompt), '--out', str(output)]):
                    with patch.dict(layout.os.environ, {'APIMART_API_KEY': 'key'}):
                        layout.main()
                self.assertEqual(api.call_args_list[0].args, ('/images/generations', 'key', self.payload))
                receipt = json.loads(output.with_suffix('.task.json').read_text(encoding='utf-8'))
                self.assertEqual(receipt['request'], self.payload)
                self.assertEqual(receipt['task_id'], 'task_test')
                self.assertEqual(receipt['status'], 'completed')
                save.assert_called_with({'status': 'completed'}, output)

    @patch.object(layout, 'save_layout', return_value=[1792, 2240])
    @patch.object(layout, 'api_request', return_value={'data': {'status': 'completed'}})
    def test_cli_resumes_legacy_receipt_without_changing_original_request(self, api, _save):
        old_request = {'model': 'gpt-image-2-official', 'prompt': self.payload['prompt'],
                       'size': '4:5', 'resolution': '2k', 'quality': 'high', 'n': 1}
        layout.write_receipt(self.receipt, {'request': old_request, 'task_id': 'task_old', 'status': 'submitted'})
        prompt = self.receipt.with_name('prompt.txt')
        prompt.write_text(old_request['prompt'], encoding='utf-8')
        output = self.receipt.with_name('scene.png')
        with patch.object(sys, 'argv', ['generate_detail_layout.py', str(prompt), '--out', str(output)]):
            with patch.dict(layout.os.environ, {'APIMART_API_KEY': 'key'}):
                layout.main()
        api.assert_called_once_with('/tasks/task_old?language=zh', 'key')
        receipt = json.loads(self.receipt.read_text(encoding='utf-8'))
        self.assertEqual(receipt['request'], old_request)
        self.assertEqual(receipt['status'], 'completed')

    @patch.object(layout, 'api_request')
    def test_resume_existing_task_instead_of_posting_again(self, api):
        api.return_value = {'data': [{'task_id': 'task_test'}]}
        for _ in range(2):
            receipt = layout.submit_or_resume(self.receipt, self.payload, 'key')
            self.assertEqual(receipt['task_id'], 'task_test')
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
