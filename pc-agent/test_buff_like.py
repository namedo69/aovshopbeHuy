import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import patch
import urllib.error
import io
from buff_like import ApiError, run_console, receive_loop
from buff_like import Bridge, safe_engine_message


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.json'
        self.bridge = Bridge('https://example.com', 18801, self.path)
        self.bridge.engine_tool = 'AutoBuffDoHot_Khach'
        self.bridge.state['active'] = {
            'order_id': 'order', 'target_name': 'Hero', 'requested': 100,
            'claimToken': 'token', 'submissionIntent': True,
        }
        self.bridge.save()
        self.bridge.sync_job = Mock(return_value=True)

    def test_restart_after_uncertain_post_does_not_submit_again(self):
        restarted = Bridge('https://example.com', 18801, self.path)
        restarted.request = Mock()
        restarted.sync_job = Mock(return_value=True)
        with self.assertRaisesRegex(RuntimeError, 'Ambiguous'):
            restarted.process_job(restarted.state['jobs']['order'])
        restarted.request.assert_not_called()

    def test_login_error_identifies_web_without_response_secrets(self):
        self.bridge.remote.open = Mock(side_effect=urllib.error.HTTPError(
            'https://example.com/api/v1/auth/login', 401, 'secret body', {}, None))
        with self.assertRaisesRegex(ApiError, 'WEB backend.*HTTP 401') as error:
            self.bridge.login('admin@example.com', 'do-not-log-password')
        self.assertNotIn('do-not-log-password', str(error.exception))
        self.assertNotIn('secret body', str(error.exception))

    def test_packaged_console_waits_after_failure(self):
        with patch('buff_like.main', side_effect=ApiError('ENGINE unavailable')), \
             patch('buff_like.sys.frozen', True, create=True), \
             patch('buff_like.sys.argv', ['ChaySKBuffLike.exe']), \
             patch.dict('os.environ', {'LOCALAPPDATA': self.tmp.name}), \
             patch('builtins.input', return_value='') as prompt:
            run_console()
        prompt.assert_called_once()
        self.assertIn('ENGINE unavailable', (Path(self.tmp.name) / 'ChaySKBuffLike' / 'diagnostics.log').read_text())

    def test_done_below_quota_is_review_not_completion(self):
        self.bridge.state['active']['engineId'] = 'engine'
        self.bridge.request = Mock(side_effect=[{'order_id': 'engine', 'status': 'DONE', 'added_likes': 99}, {'ok': True}])
        self.bridge.process_job(self.bridge.state['active'])
        self.assertEqual(self.bridge.request.call_args.args[1]['state'], 'needs_review')
        self.assertTrue(self.bridge.state['active']['needsReview'])

    def test_report_failure_retains_exact_payload_for_restart(self):
        self.bridge.state['active']['engineId'] = 'engine'
        self.bridge.request = Mock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            self.bridge.report(self.bridge.state['active'], 'completed', 100, True)
        restarted = Bridge('https://example.com', 18801, self.path)
        payload = restarted.state['pendingReport'].copy()
        restarted.request = Mock(return_value={'ok': True})
        restarted.flush_report()
        restarted.request.assert_called_once_with('/api/v1/admin/buff-like/report', payload)
        self.assertNotIn('order', restarted.state['jobs'])

    def test_completion_keeps_other_job(self):
        self.bridge.state.pop('active')
        self.bridge.state['jobs'] = {'one': {'order_id': 'one'}, 'two': {'order_id': 'two'}}
        self.bridge.state['pendingReport'] = {'orderId': 'one', 'state': 'completed'}
        self.bridge.request = Mock(return_value={'ok': True})
        self.bridge.flush_report()
        self.assertEqual(list(self.bridge.state['jobs']), ['two'])

    def test_two_jobs_polled_independently(self):
        self.bridge.state.pop('active')
        self.bridge.max_jobs = 2
        self.bridge.state['jobs'] = {str(i): {'order_id': str(i)} for i in range(2)}
        self.bridge.process_job = Mock(side_effect=[RuntimeError('Ambiguous'), None])
        self.bridge.tick()
        self.assertEqual(self.bridge.process_job.call_count, 2)

    def test_closed_order_clears_pending_and_only_its_job(self):
        self.bridge.state.pop('active')
        self.bridge.state['jobs'] = {'one': {}, 'two': {}}
        self.bridge.state['pendingReport'] = {'orderId': 'one', 'state': 'running'}
        self.bridge.request = Mock(return_value={'ok': True, 'closed': True, 'orderStatus': 'refunded'})
        self.bridge.flush_report()
        self.assertNotIn('pendingReport', self.bridge.state)
        self.assertEqual(list(self.bridge.state['jobs']), ['two'])

    def test_web_deploy_retries_report_without_losing_payload(self):
        self.bridge.state.pop('active')
        payload = {'orderId': 'one', 'state': 'running'}
        self.bridge.state['pendingReport'] = payload
        self.bridge.save()
        self.bridge.request = Mock(side_effect=[ApiError('502', status=502, transient=True), {'ok': True}])
        self.bridge.tick = self.bridge.flush_report
        self.bridge.login = Mock()
        with patch('buff_like.time.sleep', side_effect=[None, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                receive_loop(self.bridge, 'email', 'password')
        self.assertEqual(self.bridge.request.call_count, 2)
        self.assertEqual(self.bridge.request.call_args_list[0], self.bridge.request.call_args_list[1])
        self.assertNotIn('pendingReport', self.bridge.state)

    def test_expired_session_logs_in_again(self):
        bridge = Mock()
        bridge.tick.side_effect = [ApiError('expired', status=401), KeyboardInterrupt]
        with patch('buff_like.time.sleep'):
            with self.assertRaises(KeyboardInterrupt):
                receive_loop(bridge, 'email', 'password')
        self.assertEqual(bridge.login.call_count, 2)

    def test_wrong_password_does_not_retry_forever(self):
        bridge = Mock()
        bridge.login.side_effect = ApiError('wrong password', status=401)
        with patch('buff_like.time.sleep') as wait:
            with self.assertRaises(ApiError):
                receive_loop(bridge, 'email', 'password')
        wait.assert_not_called()

    def test_engine_submission_remains_uncertain_after_network_failure(self):
        active = self.bridge.state['active']
        active.pop('submissionIntent')
        self.bridge.validate_engine = Mock()
        self.bridge.request = Mock(side_effect=ApiError('engine reset', engine=True, transient=True))
        with self.assertRaises(ApiError):
            self.bridge.process_job(active)
        with self.assertRaisesRegex(RuntimeError, 'Ambiguous'):
            self.bridge.process_job(active)
        self.assertEqual(self.bridge.request.call_count, 1)

    def test_uncertain_web_claim_reuses_saved_token(self):
        self.bridge.state.pop('active')
        self.bridge.validate_engine = Mock()
        self.bridge.request = Mock(side_effect=ApiError('deploy', status=503, transient=True))
        with self.assertRaises(ApiError):
            self.bridge.tick()
        first_payload = self.bridge.request.call_args.args[1]
        restarted = Bridge('https://example.com', 18801, self.path)
        restarted.validate_engine = Mock()
        restarted.request = Mock(return_value={'job': None})
        restarted.tick()
        self.assertEqual(first_payload, restarted.request.call_args.args[1])

    def test_missing_engine_order_enters_web_recovery_without_resubmit(self):
        self.bridge.sync_job = Mock(return_value=True)
        self.bridge.validate_engine = Mock()
        active = self.bridge.state['active']
        active['engineId'] = 'old'
        self.bridge.request = Mock(side_effect=ApiError('missing', engine=True, status=404))
        self.bridge.process_job(active)
        self.bridge.sync_job.assert_called_with(active, missing=True)
        self.assertEqual(self.bridge.request.call_count, 1)

    def test_missing_history_automatically_authorizes_remaining_without_refund(self):
        active = self.bridge.state['active']
        active.update(engineId='old', done=40)
        self.bridge.sync_job = Bridge.sync_job.__get__(self.bridge)
        self.bridge.validate_engine = Mock()
        self.bridge.request = Mock(side_effect=[
            {'ok': True, 'job': {'order_id': 'order', 'generation': 0, 'state': 'running'}},
            ApiError('gone', engine=True, status=404),
            {'ok': True, 'job': {'order_id': 'order', 'generation': 1, 'recovery_base': 40, 'done': 40, 'state': 'claimed'}},
            {'ok': True, 'job': {'order_id': 'order', 'generation': 1, 'state': 'claimed'}},
            {'order_id': 'new'}, {'order_id': 'new', 'status': 'RUNNING', 'added_likes': 10}, {'ok': True}])
        self.bridge.process_job(active)
        self.assertEqual(active['generation'], 1)
        self.assertTrue(self.bridge.request.call_args_list[2].args[1]['autoResumeMissing'])
        self.bridge.process_job(active)
        self.assertEqual(self.bridge.request.call_args_list[4].args[1]['amount'], 60)
        self.assertEqual(self.bridge.request.call_args_list[6].args[1]['done'], 50)

    def test_web_closed_is_checked_before_polling_engine(self):
        active = self.bridge.state.pop('active')
        self.bridge.state['jobs']['order'] = active
        self.bridge.sync_job = Bridge.sync_job.__get__(self.bridge)
        self.bridge.request = Mock(return_value={'ok': True, 'closed': True, 'orderStatus': 'refunded'})
        self.bridge.process_job(active)
        self.assertNotIn('order', self.bridge.state['jobs'])
        self.assertEqual(self.bridge.request.call_count, 1)

    def test_authorized_recovery_submits_remaining_and_reports_cumulative(self):
        active = self.bridge.state['active']
        active['engineId'] = 'old'
        self.bridge.sync_job = Bridge.sync_job.__get__(self.bridge)
        self.bridge.validate_engine = Mock()
        self.bridge.request = Mock(side_effect=[
            {'ok': True, 'job': {'order_id': 'order', 'generation': 1, 'recovery_base': 40, 'done': 40, 'state': 'claimed'}},
            {'order_id': 'new'}, {'order_id': 'new', 'status': 'DONE', 'added_likes': 60}, {'ok': True}])
        self.bridge.process_job(active)
        self.assertEqual(self.bridge.request.call_args_list[1].args[1]['amount'], 60)
        report = self.bridge.request.call_args_list[3].args[1]
        self.assertEqual(report['done'], 100)
        self.assertEqual(report['generation'], 1)

    def test_same_generation_never_clears_uncertain_submission(self):
        active = self.bridge.state['active']
        self.bridge.sync_job = Bridge.sync_job.__get__(self.bridge)
        self.bridge.request = Mock(return_value={'ok': True, 'job': {'order_id': 'order', 'generation': 0, 'state': 'claimed'}})
        with self.assertRaisesRegex(RuntimeError, 'Ambiguous'):
            self.bridge.process_job(active)
        self.assertEqual(self.bridge.request.call_count, 1)

    def test_profile_engine_ready_without_moments_posts(self):
        self.bridge.request = Mock(side_effect=[
            {'tool': 'AutoBuffTrangCaNhan_Khach', 'mode': 'homepage', 'license_valid': True, 'pool_size': 15},
            {'mode': 'homepage', 'orders': []}])
        self.bridge.validate_engine()
        self.assertEqual(self.bridge.engine_tool, 'AutoBuffTrangCaNhan_Khach')

    def test_profile_engine_rejects_wrong_mode(self):
        self.bridge.request = Mock(side_effect=[
            {'tool': 'AutoBuffTrangCaNhan_Khach', 'pool_size': 15}, {'mode': 'moments', 'orders': []}])
        with self.assertRaises(RuntimeError): self.bridge.validate_engine()

    def test_engine_http_error_preserves_only_message_not_full_body(self):
        self.bridge.local.open = Mock(side_effect=urllib.error.HTTPError('http://localhost', 400, 'bad', {},
            io.BytesIO(b'{"error":"Target missing", "accounts":["secret-account"]}')))
        with self.assertRaises(ApiError) as error:
            self.bridge.request('/api/order', {}, engine=True)
        self.assertEqual(error.exception.engine_message, 'Target missing')
        self.assertNotIn('secret-account', str(error.exception))

    def test_terminal_engine_error_reports_reason_to_web(self):
        active = self.bridge.state['active']; active['engineId'] = 'engine'
        self.bridge.request = Mock(side_effect=[{'order_id': 'engine', 'status': 'ERROR', 'added_likes': 0,
            'message': 'Không tìm thấy nhân vật'}, {'ok': True}])
        self.bridge.process_job(active)
        payload = self.bridge.request.call_args.args[1]
        self.assertEqual(payload['engineMessage'], 'Không tìm thấy nhân vật')
        self.assertEqual(payload['engineStatus'], 'ERROR')
        self.assertEqual(payload['state'], 'needs_review')
        self.assertTrue(payload['engineStopped'])

    def test_http_400_rejection_reports_without_reposting(self):
        active = self.bridge.state['active']; active.pop('submissionIntent')
        self.bridge.validate_engine = Mock()
        self.bridge.request = Mock(side_effect=[ApiError('Rejected', engine=True, status=400,
            engine_message='Tên nhân vật không hợp lệ'), {'ok': True}])
        self.bridge.process_job(active)
        self.bridge.process_job(active)
        self.assertEqual(self.bridge.request.call_count, 2)
        payload = self.bridge.request.call_args.args[1]
        self.assertEqual(payload['engineStatus'], 'REJECTED')
        self.assertEqual(payload['engineMessage'], 'Tên nhân vật không hợp lệ')
        self.assertTrue(payload['engineStopped'])

    def test_http_500_post_is_still_ambiguous_not_rejected(self):
        active = self.bridge.state['active']; active.pop('submissionIntent')
        self.bridge.validate_engine = Mock()
        self.bridge.request = Mock(side_effect=ApiError('Internal error', engine=True, status=500))
        with self.assertRaises(ApiError): self.bridge.process_job(active)
        with self.assertRaisesRegex(RuntimeError, 'Ambiguous'): self.bridge.process_job(active)
        self.assertEqual(self.bridge.request.call_count, 1)

    def test_never_poll_old_engine_id_on_new_profile_engine(self):
        active = self.bridge.state['active']; active['engineId'] = 'old'
        self.bridge.engine_tool = 'AutoBuffTrangCaNhan_Khach'
        self.bridge.request = Mock()
        with self.assertRaisesRegex(RuntimeError, 'engine cũ'): self.bridge.process_job(active)
        self.bridge.request.assert_not_called()

    def test_message_redacts_credentials_and_bounds_length(self):
        self.assertNotIn('supersecret', safe_engine_message('token=supersecret password=supersecret'))
        self.assertEqual(len(safe_engine_message('x' * 2000)), 1000)

    def test_gui_stop_event_prevents_login_and_requests(self):
        import threading
        event = threading.Event(); event.set()
        self.bridge.login = Mock(); self.bridge.tick = Mock()
        receive_loop(self.bridge, 'email', 'password', event)
        self.bridge.login.assert_not_called(); self.bridge.tick.assert_not_called()

    def test_profile_order_through_local_http_server_reports_failure_once(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        posts = []
        class Engine(BaseHTTPRequestHandler):
            def log_message(self, *_args): pass
            def reply(self, data):
                self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers()
                self.wfile.write(json.dumps(data).encode())
            def do_GET(self):
                if self.path == '/api/status': self.reply({'tool': 'AutoBuffTrangCaNhan_Khach', 'pool_size': 10, 'license_valid': True})
                elif self.path == '/api/slots': self.reply({'mode': 'homepage', 'orders': []})
                else: self.reply({'order_id': 'TCN00001', 'status': 'ERROR', 'added_likes': 0, 'message': 'Không tìm thấy nhân vật'})
            def do_POST(self):
                posts.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.reply({'ok': True, 'order_id': 'TCN00001'})
        server = ThreadingHTTPServer(('127.0.0.1', 0), Engine)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        self.bridge.engine = f'http://127.0.0.1:{server.server_port}'
        self.bridge.engine_tool = None
        active = self.bridge.state['active']; active.pop('submissionIntent')
        original = self.bridge.request
        reports = []
        def request(path, data=None, engine=False):
            if engine: return original(path, data, engine=True)
            reports.append(data); return {'ok': True}
        self.bridge.request = request
        self.bridge.process_job(active); self.bridge.process_job(active)
        self.assertEqual(posts, [{'target_name': 'Hero', 'amount': 100}])
        self.assertEqual(reports[0]['engineMessage'], 'Không tìm thấy nhân vật')
        self.assertEqual(active['engineTool'], 'AutoBuffTrangCaNhan_Khach')


if __name__ == '__main__':
    unittest.main()
