import io
import json
import unittest
import subprocess
import sys
import traceback
import uuid
from pathlib import Path
from unittest.mock import patch

from deploy.web import certificate_copy
from tools import draft_certificate_copy


class CertificateCopyTests(unittest.TestCase):
    task = {
        'task_id': 'L-public-example',
        'statement': 'Every even integer is divisible by two.',
        'context': 'A parity lemma for use in later tasks.',
    }
    fields = {
        'statement_zh': '每个偶整数都能被二整除。',
        'value_zh': '可作为后续任务中的奇偶性引理。',
        'statement_en': 'Every even integer is divisible by two.',
        'value_en': 'A parity lemma for later tasks.',
    }

    def setUp(self):
        self.api_key = uuid.uuid4().hex
        environment = patch.object(certificate_copy, 'os')
        self.addCleanup(environment.stop)
        self.env = environment.start().environ = {'MINIMAX_MPLAN_API_KEY': self.api_key}
        connection_patch = patch('http.client.HTTPSConnection')
        self.addCleanup(connection_patch.stop)
        self.connect = connection_patch.start()
        self.connection = self.connect.return_value
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.set_completion(json.dumps(self.fields))

    def set_completion(self, content, finish_reason='end_turn'):
        self.response.read.return_value = json.dumps({
            'stop_reason': finish_reason,
            'content': [{'type': 'thinking', 'thinking': 'not-for-output'},
                        {'type': 'text', 'text': content}],
        }).encode('utf-8')

    def run_cli(self, task=None, *, raw=None):
        if raw is None:
            raw = json.dumps(self.task if task is None else task).encode('utf-8')
        stdin = io.TextIOWrapper(io.BytesIO(raw), encoding='utf-8')
        stdout, stderr = io.StringIO(), io.StringIO()
        with stdin, patch.multiple('sys', stdin=stdin, stdout=stdout, stderr=stderr):
            status = draft_certificate_copy.main()
        return status, stdout.getvalue(), stderr.getvalue()

    def assert_rejected(self, result):
        status, stdout, stderr = result
        self.assertNotEqual(status, 0)
        self.assertEqual(stdout, '')
        self.assertTrue(stderr)
        self.assertNotIn(self.api_key, stderr)
        self.assertNotIn('not-for-output', stderr)

    def test_posts_only_public_text_and_prints_review_json(self):
        status, stdout, stderr = self.run_cli(dict(
            self.task, contributor={'name': 'private-person', 'login': 'private-login'},
            email='private-email', verdict='private-verdict',
        ))
        self.assertEqual((status, stderr), (0, ''))
        self.assertEqual(json.loads(stdout), {self.task['task_id']: self.fields})
        self.connect.assert_called_once_with('api.minimax.cn', timeout=30)
        self.response.read.assert_called_once_with(certificate_copy.MAX_RESPONSE_BYTES + 1)
        self.connection.close.assert_called_once_with()
        self.connection.request.assert_called_once()
        args, kwargs = self.connection.request.call_args
        self.assertEqual(args, ('POST', '/anthropic/v1/messages'))
        self.assertEqual(kwargs['headers']['x-api-key'], self.api_key)
        self.assertEqual(kwargs['headers']['anthropic-version'], '2023-06-01')
        self.assertEqual(kwargs['headers']['Content-Type'], 'application/json')
        payload = json.loads(kwargs['body'])
        self.assertEqual(set(payload), {'model', 'max_tokens', 'output_config', 'system', 'messages'})
        self.assertEqual(payload['model'], 'MiniMax-M4')
        self.assertEqual(payload['output_config'], {'effort': 'high'})
        self.assertGreater(payload['max_tokens'], 0)
        user, = payload['messages']
        self.assertEqual(user['role'], 'user')
        self.assertEqual(set(user), {'role', 'content'})
        self.assertEqual(json.loads(user['content']), {
            'statement': self.task['statement'], 'context': self.task['context'],
        })
        for field in self.fields:
            self.assertIn(field, payload['system'])
        for omitted in (self.api_key, self.task['task_id'], 'private-person', 'private-login',
                        'private-email', 'private-verdict'):
            self.assertNotIn(omitted, kwargs['body'].decode('utf-8'))

    def test_invalid_input_never_connects(self):
        for raw in (b'{', b'[]', b'\xff', b'{"task_id":"a","task_id":"b"}'):
            with self.subTest(raw=raw):
                self.assert_rejected(self.run_cli(raw=raw))
        for field in self.task:
            for invalid in (' ', None, []):
                with self.subTest(field=field, invalid=invalid):
                    self.assert_rejected(self.run_cli(dict(self.task, **{field: invalid})))
        self.assert_rejected(self.run_cli(dict(self.task, context=self.api_key)))
        self.assert_rejected(self.run_cli(dict(self.task, task_id=self.api_key)))
        self.connect.assert_not_called()

    def test_missing_environment_key_never_connects(self):
        del self.env['MINIMAX_MPLAN_API_KEY']
        result = self.run_cli()
        self.assert_rejected(result)
        self.assertIn('缺少 MINIMAX_MPLAN_API_KEY', result[2])
        self.connect.assert_not_called()

    def test_environment_overrides_request_configuration(self):
        self.env.update(MINIMAX_MPLAN_MODEL=' MiniMax-Mock ', MINIMAX_MPLAN_EFFORT=' medium ',
                        MINIMAX_MPLAN_BASE_URL='https://api.minimax.cn/anthropic/')
        status, stdout, stderr = self.run_cli()
        self.assertEqual((status, stderr), (0, ''))
        self.assertEqual(json.loads(stdout), {self.task['task_id']: self.fields})
        args, kwargs = self.connection.request.call_args
        self.assertEqual(args, ('POST', '/anthropic/v1/messages'))
        payload = json.loads(kwargs['body'])
        self.assertEqual(payload['model'], 'MiniMax-Mock')
        self.assertEqual(payload['output_config'], {'effort': 'medium'})

    def test_rejects_untrusted_base_url_before_sending_key(self):
        self.env['MINIMAX_MPLAN_BASE_URL'] = 'https://example.org/anthropic'
        result = self.run_cli()
        self.assert_rejected(result)
        self.assertIn('MINIMAX_MPLAN_BASE_URL', result[2])
        self.connect.assert_not_called()

    def test_blank_environment_model_uses_default(self):
        self.env['MINIMAX_MPLAN_MODEL'] = ' '
        status, _, stderr = self.run_cli()
        self.assertEqual((status, stderr), (0, ''))
        self.assertEqual(json.loads(self.connection.request.call_args.kwargs['body'])['model'],
                         'MiniMax-M4')

    def test_invalid_environment_model_never_connects_or_leaks(self):
        for model in ('not-for-output bad model', self.api_key):
            self.env['MINIMAX_MPLAN_MODEL'] = model
            self.assert_rejected(self.run_cli())
        self.connect.assert_not_called()

    def test_rejects_invalid_or_overlong_model_content(self):
        valid = json.dumps(self.fields)
        invalid_contents = (
            None, [], '```json\n' + valid + '\n```', valid + ' not-for-output',
            valid[:-1] + ', "value_en": "duplicate"}',
            json.dumps({'statement_zh': '缺少字段'}),
            json.dumps(dict(self.fields, extra='not-for-output')),
            json.dumps(dict(self.fields, statement_zh=' ')),
            json.dumps(dict(self.fields, value_zh=27)),
            json.dumps(dict(self.fields, statement_zh='字' * 81)),
            json.dumps(dict(self.fields, value_zh='字' * 101)),
            json.dumps(dict(self.fields, statement_en='word ' * 36)),
            json.dumps(dict(self.fields, value_en='word ' * 46)),
            json.dumps(dict(self.fields, value_en='x' * 301)),
            json.dumps(dict(self.fields, statement_en='Line\n break.')),
            json.dumps(dict(self.fields, value_en=self.api_key)),
        )
        for content in invalid_contents:
            with self.subTest(content_type=type(content).__name__):
                self.set_completion(content)
                self.assert_rejected(self.run_cli())

    def test_rejects_incomplete_or_malformed_api_response(self):
        for reason in ('max_tokens', 'refusal', None):
            with self.subTest(reason=reason):
                self.set_completion(json.dumps(self.fields), finish_reason=reason)
                self.assert_rejected(self.run_cli())
        for body in (b'not-for-output', b'{"stop_reason":"end_turn","content":[]}',
                     b'{"stop_reason":"end_turn","content":[null]}', b'\xff'):
            with self.subTest(body=body):
                self.response.read.return_value = body
                self.assert_rejected(self.run_cli())

    def test_http_errors_and_redirects_do_not_read_body_or_retry(self):
        for status in (302, 401, 429, 500):
            with self.subTest(status=status):
                self.connection.request.reset_mock()
                self.response.status = status
                self.assert_rejected(self.run_cli())
                self.response.read.assert_not_called()
                self.connection.request.assert_called_once()

    def test_generate_copy_returns_public_fields_without_cli_wrapper(self):
        self.assertEqual(certificate_copy.generate_copy(self.task['statement'], self.task['context']),
                         self.fields)
        prompt = json.loads(self.connection.request.call_args.kwargs['body'])['system']
        self.assertIn('published automatically', prompt)
        self.assertIn('Preserve all assumptions', prompt)
        self.assertIn('supported by the supplied text', prompt)

    def test_generate_copy_rejects_invalid_public_input_without_connecting(self):
        for statement, context in ((None, 'context'), ('statement', '\ud800'),
                                   ('statement', self.api_key)):
            with self.subTest(invalid_type=type(statement).__name__):
                with self.assertRaises(ValueError) as caught:
                    certificate_copy.generate_copy(statement, context)
                self.assertNotIn(self.api_key, str(caught.exception))
        self.connect.assert_not_called()

    def test_generate_copy_sanitizes_network_errors(self):
        self.connection.request.side_effect = TimeoutError('not-for-output ' + self.api_key)
        try:
            certificate_copy.generate_copy(self.task['statement'], self.task['context'])
        except ValueError as error:
            details = ''.join(traceback.format_exception(type(error), error, error.__traceback__))
            self.assertNotIn(self.api_key, details)
            self.assertNotIn('not-for-output', details)
        else:
            self.fail('Expected a sanitized ValueError')

    def test_production_import_from_deploy_directory(self):
        deploy = Path(__file__).resolve().parents[1] / 'deploy'
        result = subprocess.run(
            [sys.executable, '-E', '-B', '-c', 'from web.certificate_copy import generate_copy'],
            cwd=deploy, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_network_failure_does_not_leak_exception_details(self):
        self.connection.request.side_effect = TimeoutError('not-for-output ' + self.api_key)
        self.assert_rejected(self.run_cli())
        self.connection.close.assert_called_once()

    def test_error_metadata_classifies_http_status_retry_after_network_and_draft_without_leaks(self):
        self.response.status = 429
        self.response.getheader.return_value = '120'
        with self.assertRaises(certificate_copy.CertificateCopyError) as caught:
            certificate_copy.generate_copy(self.task['statement'], self.task['context'])
        self.assertIsInstance(caught.exception, ValueError)
        self.assertEqual(caught.exception.reason, 'http_error')
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.retry_after, 120)
        self.response.read.assert_not_called()

        self.response.status = 401
        self.response.getheader.return_value = 'invalid-header'
        with self.assertRaises(certificate_copy.CertificateCopyError) as caught:
            certificate_copy.generate_copy(self.task['statement'], self.task['context'])
        self.assertEqual((caught.exception.reason, caught.exception.status_code, caught.exception.retry_after),
                         ('http_error', 401, None))

        self.response.status = 200
        self.set_completion(json.dumps(dict(self.fields, statement_zh='字' * 81)))
        with self.assertRaises(certificate_copy.CertificateCopyError) as caught:
            certificate_copy.generate_copy(self.task['statement'], self.task['context'])
        self.assertEqual((caught.exception.reason, caught.exception.status_code), ('invalid_draft', None))

        self.set_completion(json.dumps(self.fields), finish_reason='max_tokens')
        with self.assertRaises(certificate_copy.CertificateCopyError) as caught:
            certificate_copy.generate_copy(self.task['statement'], self.task['context'])
        self.assertEqual((caught.exception.reason, caught.exception.status_code), ('invalid_response', None))

        self.connection.request.side_effect = TimeoutError('not-for-output ' + self.api_key)
        with self.assertRaises(certificate_copy.CertificateCopyError) as caught:
            certificate_copy.generate_copy(self.task['statement'], self.task['context'])
        self.assertEqual((caught.exception.reason, caught.exception.status_code), ('network_error', None))
        self.assertIsNone(caught.exception.__context__)


if __name__ == '__main__':
    unittest.main()
