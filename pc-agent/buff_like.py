"""chaysk.com -> AutoBuffTrangCaNhan / legacy AutoBuffDoHot localhost API."""
import argparse
import getpass
import http.client
import json
import os
import ssl
import socket
import sys
from datetime import datetime
from pathlib import Path
import time
import urllib.request
import urllib.error
import urllib.parse
import uuid
import re
from contextlib import contextmanager


class ApiError(RuntimeError):
    def __init__(self, message, *, engine=False, status=None, transient=False, engine_message=''):
        super().__init__(message)
        self.engine = engine
        self.status = status
        self.transient = transient
        self.engine_message = engine_message

    @property
    def reconnect_web(self):
        return not self.engine and (self.transient or self.status == 401)


def describe_network_error(error):
    reason = getattr(error, 'reason', error)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return 'HTTPS certificate invalid. Check Windows clock and server certificate.'
    if isinstance(reason, ssl.SSLError):
        return 'TLS connection failed. Check VPN/proxy and Windows certificates.'
    if isinstance(reason, socket.gaierror):
        return 'DNS lookup failed. Check Internet and DNS.'
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return 'Connection timed out.'
    return 'Connection failed. Check engine API port, Internet, firewall or proxy.'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError('Unexpected redirect; request not replayed')


def safe_engine_message(value):
    if not isinstance(value, str):
        return ''
    # Only engine-supplied message/error fields, never whole responses/account lists.
    text = re.sub(r'(?i)(password|passwd|token|authorization|cookie|session|api[_-]?key)\s*[:=]\s*\S+', r'\1=[ẩn]', value)
    return ''.join(ch for ch in text if ch in '\n\t' or ord(ch) >= 32)[:1000]


class Bridge:
    def __init__(self, backend, port, state_path, max_jobs=10):
        if urllib.parse.urlsplit(backend).scheme != 'https':
            raise ValueError('Backend requires HTTPS')
        self.backend = backend.rstrip('/')
        self.engine = f'http://127.0.0.1:{port}'
        self.path = Path(state_path)
        self.state = json.loads(self.path.read_text('utf-8')) if self.path.exists() else {'deviceId': str(uuid.uuid4())}
        self.max_jobs = max_jobs
        self.state.setdefault('jobs', {})
        if self.state.get('active'):
            old = self.state.pop('active')
            self.state['jobs'][old['order_id']] = old
            self.state.pop('claimToken', None)
        self.token = ''
        self.engine_tool = None
        self.on_event = None
        self.save()
        self.remote = urllib.request.build_opener(NoRedirect())
        self.local = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))

    def emit(self, kind, **data):
        if self.on_event:
            self.on_event(kind, data)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stage = self.path.with_suffix('.tmp')
        with stage.open('w', encoding='utf-8') as stream:
            json.dump(self.state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stage, self.path)

    def request(self, path, data=None, engine=False):
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if not engine and self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        req = urllib.request.Request((self.engine if engine else self.backend) + path,
            data=None if data is None else json.dumps(data).encode(), headers=headers)
        source = 'ENGINE localhost' if engine else 'WEB backend'
        try:
            with (self.local if engine else self.remote).open(req, timeout=20) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            message = ''
            if engine:
                try:
                    body = json.loads(exc.read(8192))
                    message = safe_engine_message(body.get('error') or body.get('message'))
                except (ValueError, OSError, AttributeError):
                    pass
            hint = {
                401: 'Check engine license.' if engine else 'Wrong login or expired session.',
                403: 'Access denied; check admin permissions or engine license.',
                404: 'Wrong API port/path or backend version.',
                409: 'Order conflict; inspect existing claim/engine before retrying.',
                429: 'Too many requests; wait before logging in again.',
            }.get(exc.code, 'Server returned an error.')
            status = exc.code
            exc.close()
            raise ApiError(f'{source} {path}: HTTP {status}. {message or hint}', engine=engine,
                           status=status, transient=status in (408, 425, 429, 500, 502, 503, 504), engine_message=message) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise ApiError(f'{source} {path}: {describe_network_error(exc)}', engine=engine, transient=True) from None
        except (ValueError, UnicodeError):
            raise ApiError(f'{source} {path}: response is not valid JSON; check API address.', engine=engine, transient=not engine) from None
        if engine and isinstance(result, dict) and result.get('ok') is False:
            message = safe_engine_message(result.get('error') or result.get('message'))
            # Without HTTP rejection semantics the POST outcome is still ambiguous.
            raise ApiError(message or 'Engine rejected response', engine=True, engine_message=message)
        if not isinstance(result, (dict, list)) or (isinstance(result, dict) and result.get('ok') is False):
            raise RuntimeError('Invalid API response')
        return result

    def login(self, email, password):
        result = self.request('/api/v1/auth/login', {'email': email, 'password': password})
        if result.get('user', {}).get('role') != 'admin':
            raise RuntimeError('Admin account required')
        self.token = result['accessToken']
        self.emit('web', connected=True, message='Đã kết nối web (admin)')

    def validate_engine(self):
        status = self.request('/api/status', engine=True)
        slots = self.request('/api/slots', engine=True)
        modes = {'AutoBuffTrangCaNhan_Khach': 'homepage', 'AutoBuffDoHot_Khach': 'moments'}
        tool = status.get('tool')
        if tool not in modes or status.get('license_valid') is False:
            self.emit('engine', connected=False, message='Sai engine hoặc bản quyền không hợp lệ')
            raise RuntimeError('Mở engine đã kích hoạt bản quyền: AutoBuffTrangCaNhan (18802) hoặc engine cũ (18801).')
        if slots.get('mode') != modes[tool] or not isinstance(slots.get('orders'), list):
            self.emit('engine', connected=False, message='Engine API trả sai chế độ')
            raise RuntimeError('Engine API không đúng chế độ trang cá nhân / Khoảnh Khắc.')
        if status.get('pool_size', 0) <= 0:
            self.emit('engine', connected=False, message='Kho tài khoản engine trống — cần nạp acc_khach.txt')
            raise RuntimeError('Kho tài khoản engine trống. Nạp acc_khach.txt trên engine trước.')
        self.engine_tool = tool
        self.emit('engine', connected=True, message=f'{tool} · {status.get("pool_size")} tài khoản · {modes[tool]}')
        return status

    def report(self, active, state, done, stopped, engine_status='', engine_message=''):
        payload = dict(deviceId=self.state['deviceId'], claimToken=active['claimToken'],
            orderId=active['order_id'], engineOrderId=active.get('engineId', ''),
            generation=active.get('generation', 0),
            state=state, done=done, engineStopped=stopped)
        if engine_status:
            payload['engineStatus'] = str(engine_status)[:50]
        if engine_message:
            payload['engineMessage'] = safe_engine_message(engine_message)
        active.update(state=state, done=done, engineStatus=engine_status, engineMessage=safe_engine_message(engine_message))
        self.emit('job', job=dict(active))
        self.state['pendingReport'] = payload
        self.save()
        self.flush_report()

    def flush_report(self):
        payload = self.state.get('pendingReport')
        if not payload:
            return
        result = self.request('/api/v1/admin/buff-like/report', payload)
        if not isinstance(result, dict) or result.get('ok') is not True:
            raise RuntimeError('Report not acknowledged; retaining exact payload')
        self.state.pop('pendingReport')
        if result.get('closed') is True:
            print(f"{payload['orderId']}: WEB order closed ({result.get('orderStatus')}). Removed from receiver; verify this order is stopped in engine.", flush=True)
        if (payload['state'] == 'completed' and not result.get('superseded')) or result.get('closed') is True:
            self.state['jobs'].pop(payload['orderId'], None)
            self.emit('closed', order_id=payload['orderId'], status=result.get('orderStatus', 'completed'))
        self.save()

    def tick(self):
        self.flush_report()
        for active in list(self.state['jobs'].values()):
            try:
                self.process_job(active)
            except (ApiError, RuntimeError, TimeoutError) as error:
                if isinstance(error, ApiError) and error.reconnect_web:
                    raise
                print(f"{active['order_id']}: {error}", flush=True)
                self.emit('error', order_id=active['order_id'], message=str(error))
                if self.state.get('pendingReport'):
                    return
        if len(self.state['jobs']) < self.max_jobs:
            self.validate_engine()
            self.state.setdefault('claimToken', str(uuid.uuid4()))
            self.save()  # persist before any claim request
            result = self.request('/api/v1/admin/buff-like/claim', {
                'deviceId': self.state['deviceId'], 'claimToken': self.state['claimToken']})
            job = result.get('job')
            if not job:
                return
            if job['state'] != 'claimed':
                raise RuntimeError('Claim already executed; inspect journal before continuing')
            active = dict(job, claimToken=self.state['claimToken'])
            self.state['jobs'][active['order_id']] = active
            self.state.pop('claimToken', None)
            self.save()
            try:
                self.process_job(active)
            except (ApiError, RuntimeError, TimeoutError) as error:
                if isinstance(error, ApiError) and error.reconnect_web:
                    raise
                print(f"{active['order_id']}: {error}", flush=True)
                self.emit('error', order_id=active['order_id'], message=str(error))

    def process_job(self, active):
        if not self.sync_job(active):
            return
        if active.get('needsReview'):
            return
        if active.get('engineId') and self.engine_tool is None:
            self.validate_engine()
        if active.get('engineId') and self.engine_tool:
            previous_tool = active.get('engineTool', 'AutoBuffDoHot_Khach')
            if previous_tool != self.engine_tool:
                raise RuntimeError('Đơn thuộc engine cũ. Không chuyển mã đơn sang engine khác: dùng cổng cũ để hoàn tất/xử lý đơn trước.')
        if not active.get('engineId'):
            if active.get('submissionIntent'):
                raise RuntimeError('Ambiguous engine submission: inspect engine; do not delete journal or retry order')
            self.validate_engine()
            active['submissionIntent'] = True
            self.save()  # engine POST is deliberately never retried
            active['engineTool'] = self.engine_tool or 'AutoBuffTrangCaNhan_Khach'
            self.save()
            try:
                result = self.request('/api/order', {'target_name': active['target_name'], 'amount': active['requested'] - active.get('baseDone', 0)}, engine=True)
            except ApiError as error:
                if error.engine and error.status in (400, 422):
                    active.pop('submissionIntent', None)
                    active['needsReview'] = True
                    self.report(active, 'needs_review', active.get('done', active.get('baseDone', 0)), True,
                                'REJECTED', error.engine_message or str(error))
                    return
                # Timeout/5xx/invalid JSON might follow creation. Never resubmit.
                raise
            if not result.get('order_id'):
                raise RuntimeError('Missing engine order ID; inspect engine')
            active['engineId'] = str(result['order_id'])
            self.save()
        try:
            result = self.request('/api/order/' + urllib.parse.quote(active['engineId'], safe=''), engine=True)
        except ApiError as error:
            if error.engine and error.status == 404:
                self.validate_engine()
                self.sync_job(active, missing=True)
                print(f"{active['order_id']}: engine history missing; reconciled with WEB. Unfinished order resumes from last saved progress on next check; no refund.", flush=True)
                return
            raise
        if str(result.get('order_id')) != active['engineId']:
            raise RuntimeError('Engine order identity mismatch')
        done = result.get('added_likes')
        base = active.get('baseDone', 0)
        if not isinstance(done, int) or isinstance(done, bool) or done < 0 or base + done < active.get('done', 0):
            raise RuntimeError('Invalid engine progress')
        done = min(base + done, active['requested'])
        status = str(result.get('status', '')).upper()
        if status not in ('QUEUED', 'SCOUTING', 'READY', 'RUNNING', 'DONE', 'STOPPED', 'ERROR', 'FAILED'):
            raise RuntimeError('Engine trả trạng thái không nhận diện; giữ đơn để kiểm tra.')
        stopped = status in ('DONE', 'STOPPED', 'ERROR', 'FAILED')
        state = 'completed' if status == 'DONE' and done == active['requested'] else ('needs_review' if stopped else 'running')
        active['done'] = done
        message = safe_engine_message(result.get('message') or result.get('error'))
        if state == 'needs_review' and not message:
            message = f'Engine {status}: dừng trước khi đủ số like yêu cầu.'
        self.report(active, state, done, stopped, status, message)
        print(f"{active['order_id']}: {state} {done}/{active['requested']}", flush=True)
        if state == 'needs_review':
            active['needsReview'] = True
            self.save()
            print('Engine stopped before quota: review required; other jobs continue.', flush=True)

    def sync_job(self, active, missing=False):
        payload = dict(deviceId=self.state['deviceId'], claimToken=active['claimToken'],
                       orderId=active['order_id'], generation=active.get('generation', 0))
        if missing:
            payload.update(missingEngineOrderId=active['engineId'], observedDone=active.get('done', 0), autoResumeMissing=True)
        if active.get('submissionIntent') and not active.get('engineId'):
            payload['uncertainSubmission'] = True
        result = self.request('/api/v1/admin/buff-like/sync', payload)
        if result.get('ok') is not True:
            raise RuntimeError('WEB sync not acknowledged')
        if result.get('closed'):
            self.state['jobs'].pop(active['order_id'], None)
            self.emit('closed', order_id=active['order_id'], status=result.get('orderStatus'))
            self.save()
            print(f"{active['order_id']}: WEB {result.get('orderStatus')}; old tracking removed. Ensure old engine job is stopped.", flush=True)
            return False
        job = result.get('job')
        if not isinstance(job, dict) or job.get('order_id') != active['order_id']:
            raise RuntimeError('WEB sync identity mismatch')
        generation = job.get('generation', 0)
        active['state'] = job.get('state', active.get('state', 'claimed'))
        active['engineStatus'] = job.get('engine_status') or active.get('engineStatus', '')
        active['engineMessage'] = job.get('engine_message') or active.get('engineMessage', '')
        self.emit('job', job=dict(active))
        if generation < active.get('generation', 0):
            raise RuntimeError('WEB recovery generation moved backwards; inspect before continuing')
        if generation != active.get('generation', 0):
            # Admin-authorized generation fences old reports; persist before POST.
            active.pop('engineId', None)
            active.pop('submissionIntent', None)
            active.pop('needsReview', None)
            active.pop('reviewNoticeShown', None)
            active['generation'] = generation
            active['baseDone'] = job['recovery_base']
            active['done'] = job['done']
            print(f"{active['order_id']}: WEB recovery authorized; remaining {active['requested'] - active['baseDone']} likes.", flush=True)
        if job.get('state') == 'needs_review' and job.get('recovery_reason') == 'engine_order_missing' and active.get('engineId'):
            # v6 may have parked this job. Recheck the old ID; only a fresh
            # 404 on a healthy engine may authorize automatic continuation.
            active.pop('needsReview', None)
        elif job.get('state') == 'needs_review':
            active['needsReview'] = True
            if not active.get('reviewNoticeShown'):
                print(f"{active['order_id']}: waiting for WEB admin to confirm old engine stopped and actual delivered likes before recovery.", flush=True)
                active['reviewNoticeShown'] = True
        self.save()
        return True


def receive_loop(bridge, email, password, stop_event=None):
    """Retry only safe web operations; claim tokens/reports remain persisted."""
    logged_in = None
    retry_delay = 5
    while stop_event is None or not stop_event.is_set():
        try:
            if logged_in is None or time.monotonic() - logged_in > 600:
                logged_in = None
                bridge.login(email, password)
                logged_in = time.monotonic()
                print('WEB login OK (admin). Connected/reconnected.', flush=True)
            bridge.tick()
            bridge.emit('snapshot', jobs=[dict(job) for job in bridge.state['jobs'].values()])
            retry_delay = 5
        except ApiError as error:
            bridge.emit('engine' if error.engine else 'web', connected=False, message=str(error))
            if not error.reconnect_web and not (error.engine and error.transient):
                raise
            # A real login rejection is not a deployment outage. Avoid endless
            # password retries; an expired token on other routes gets one login.
            if error.status == 401 and logged_in is None:
                raise
            if error.status == 401:
                logged_in = None
                bridge.token = ''
            print(f'Connection temporarily unavailable: {error}. Retry in {retry_delay}s; journal retained.', flush=True)
            if stop_event is None:
                time.sleep(retry_delay)
            elif stop_event.wait(retry_delay):
                return
            retry_delay = min(retry_delay * 2, 30)
            continue
        except RuntimeError as error:
            if stop_event is None:
                raise
            bridge.emit('error', message=str(error))
            if stop_event.wait(5):
                return
            continue
        if stop_event is None:
            time.sleep(5)
        elif stop_event.wait(5):
            return


@contextmanager
def journal_lock(state_path):
    lock_path = Path(str(state_path) + '.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+b') as lock:
        lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                if lock_path.stat().st_size == 0:
                    lock.write(b'0'); lock.flush(); lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError('Receiver khác đang dùng state.json này. Tắt bản cũ trước khi mở bản mới.') from None
        yield


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--backend', default='https://api.chaysk.com')
    parser.add_argument('--port', type=int, default=18802)
    parser.add_argument('--max-jobs', type=int, choices=range(1, 11), default=10, help='Maximum simultaneous owned orders (1-10)')
    parser.add_argument('--state', default=str(Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'ChaySKBuffLike' / 'state.json'))
    args = parser.parse_args()
    # OS lock prevents two receivers sharing the same journal.
    with journal_lock(args.state):
        bridge = Bridge(args.backend, args.port, args.state, args.max_jobs)
        email = input('Admin email: ').strip()
        password = getpass.getpass('Admin password: ')
        print('Connecting to WEB backend...', flush=True)
        print('Checking ENGINE localhost port ' + str(args.port) + '...', flush=True)
        print('Receiver starting. Ctrl+C stops receiver, not the engine. Keep journal for recovery.')
        receive_loop(bridge, email, password)


def run_console():
    try:
        main()
    except KeyboardInterrupt:
        print('\nReceiver stopped. Engine may still be running; journal retained.')
    except Exception as error:
        # Never record request bodies, passwords, access tokens or raw network errors.
        detail = str(error) if isinstance(error, (ApiError, RuntimeError)) else (
            describe_network_error(error) if isinstance(error, OSError)
            else f'{type(error).__name__}: unable to continue; check configuration and journal.')
        print('\nERROR: ' + detail, flush=True)
        print('No automatic resubmit. Keep state.json. Check the error before reopening.', flush=True)
        log = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'ChaySKBuffLike' / 'diagnostics.log'
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open('a', encoding='utf-8') as stream:
                stream.write(datetime.now().isoformat(timespec='seconds') + ' ' + detail + '\n')
            print('Diagnostic log: ' + str(log))
        except OSError:
            print('Could not write diagnostic log.')
    finally:
        if getattr(sys, 'frozen', False) and '--help' not in sys.argv and '-h' not in sys.argv:
            try:
                input('\nPress Enter to close this window...')
            except (EOFError, KeyboardInterrupt):
                pass


if __name__ == '__main__':
    run_console()
