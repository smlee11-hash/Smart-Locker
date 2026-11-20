"""웹 명령 큐와 상태머신. 모든 장치 명령은 단일 작업자에서만 실행합니다."""
from collections import OrderedDict
import copy
import math
from queue import Empty, Queue
from threading import Event, RLock, Thread
import time
import uuid

from hardware import FingerprintQualityError, iso_now


class SubmissionError(RuntimeError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class LockerWorker(Thread):
    def __init__(self, factory, config, storage, mode='HARDWARE'):
        super().__init__(name='locker-hardware', daemon=True)
        self.factory, self.config, self.storage = factory, config, storage
        self.stop_event = Event()
        self.state_lock = self.lock = RLock()
        self.commands = Queue()
        self.jobs, self.requests = OrderedDict(), {}
        self.pending_job = self.active = self.hardware = None
        self.registry_ready = self.button_armed = False
        self.sequence, self.candidate_since = -1, 0.0
        self.candidate = self.stable_occupancy = self.distance_time = None
        self.verify_deadline = self.error_kind = None
        self.denial_streak = 0
        self.heartbeat, self._thread_started = time.monotonic(), False
        self.saved = storage.get_locker()
        self.state = dict(mode=mode, running=False, phase='INIT', servo_command='UNKNOWN',
                          servo_command_result='NOT_SENT', servo_command_at=None,
                          actual_door_position='UNKNOWN', package_state='UNKNOWN',
                          current_user_id=self.saved['owner_id'], current_user_name=None,
                          distance_cm=None, distance_measured_at=None, updated_at=iso_now(),
                          message='하드웨어를 준비하고 있습니다.', error=None,
                          fingerprint_ready=False, active_job=None, last_outcome=self.saved['last_outcome'],
                          denial_streak=0, auth_alarm_attempts=config.auth_alarm_attempts,
                          last_auth={'result': None, 'user_id': None, 'at': None},
                          config={'threshold_cm': config.threshold_cm, 'uart_port': config.uart_port,
                                  'baudrate': config.baudrate, 'servo_gpio': config.servo_gpio,
                                  'trig_gpio': config.trig_gpio, 'echo_gpio': config.echo_gpio,
                                  'button_gpio': config.button_gpio,
                                  'green_led_gpio':config.green_led_gpio,'red_led_gpio':config.red_led_gpio,
                                  'buzzer_gpio':config.buzzer_gpio,'buzzer_frequency_hz':config.buzzer_frequency_hz})

    def update(self, **values):
        with self.lock:
            self.state.update(values)
            self.state['updated_at'] = iso_now()

    def _refresh_owner(self):
        owner = self.saved['owner_id']
        user = self.storage.get_user(owner) if owner is not None else None
        self.update(current_user_id=owner, current_user_name=user['name'] if user else None,
                    last_outcome=self.saved['last_outcome'])

    def _busy(self):
        return self.pending_job is not None or self.active is not None

    def _allowed(self, kind):
        if not self.state['running'] or self.stop_event.is_set():
            return False
        phase = self.state['phase']
        if kind == 'AUTH_USE':
            return self.registry_ready and phase == 'IDLE' and self.stable_occupancy == 'EMPTY'
        if kind == 'AUTH_PICKUP':
            return (self.saved['owner_id'] is not None and self.registry_ready and
                    self.state['servo_command'] == 'CLOSE' and self.stable_occupancy is not None and
                    (phase == 'OCCUPIED' or (phase == 'ERROR' and self.error_kind in ('SENSOR', 'DISCREPANCY'))))
        if kind in ('ENROLL', 'CONFIRM_ENROLL'):
            return self.registry_ready and phase in ('IDLE', 'OCCUPIED')
        if kind == 'ADMIN_OPEN':
            return (self.hardware is not None and self.saved['operation'] is None
                    and phase in ('INIT', 'IDLE', 'OCCUPIED', 'ERROR'))
        if kind == 'ADMIN_CLOSE':
            return self.hardware is not None and phase in ('INIT', 'IDLE', 'OCCUPIED', 'ERROR', 'MANUAL_OPEN')
        if kind == 'ADMIN_DELETE_USER':
            return self.hardware is not None and phase in ('INIT', 'IDLE', 'OCCUPIED', 'ERROR')
        return kind == 'RECOVER' and phase == 'ERROR' and self.hardware is not None

    @staticmethod
    def _public_job(job):
        return copy.deepcopy({k: v for k, v in job.items() if k not in ('requester', 'cancel_requested')})

    def snapshot(self):
        with self.lock:
            result = copy.deepcopy(self.state)
            age = max(0.0, time.monotonic() - self.heartbeat)
            da = None if self.distance_time is None else max(0.0, time.monotonic() - self.distance_time)
            for action, kind in [('use', 'AUTH_USE'), ('pickup', 'AUTH_PICKUP'), ('enroll', 'ENROLL'), ('recover', 'RECOVER')]:
                result['can_' + action] = not self._busy() and self._allowed(kind)
            for action, kind in [('manual_open', 'ADMIN_OPEN'), ('manual_close', 'ADMIN_CLOSE'), ('delete_user', 'ADMIN_DELETE_USER')]:
                result['can_' + action] = not self._busy() and self._allowed(kind)
            job_id = self.active['id'] if self.active else self.pending_job
            result['active_job'] = self._public_job(self.jobs[job_id]) if job_id else None
        result['pending_enrollments'] = [u for u in self.storage.list_users() if u['status'] == 'PENDING']
        result['distance_age_seconds'] = None if da is None else round(da, 2)
        result['worker_age_seconds'] = round(age, 2)
        if da is None or da > self.config.distance_ttl_seconds:
            result.update(distance_cm=None, package_state='UNKNOWN', can_use=False, can_pickup=False)
        if result['running'] and self._thread_started and (not self.is_alive() or age > self.config.heartbeat_timeout_seconds):
            result.update(running=False, phase='ERROR', can_use=False, can_pickup=False,
                          can_enroll=False, can_recover=False, fingerprint_ready=False,
                          can_manual_open=False, can_manual_close=False, can_delete_user=False,
                          message='하드웨어 작업자의 응답이 중단됐습니다.', error='작업자 응답 확인 필요')
        return result

    def event_snapshot(self):
        return {'events': self.storage.list_events(), 'log_error': None}

    def get_job(self, job_id, requester=None):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or (requester is not None and job['requester'] != requester):
                return None
            return self._public_job(job)

    def _submit(self, kind, requester='', request_id=None, **fields):
        with self.lock:
            key = (requester, kind, request_id) if request_id else None
            if key in self.requests:
                return self._public_job(self.jobs[self.requests[key]])
            if self._busy():
                raise SubmissionError('현재 작업이 진행 중입니다. 완료 후 다시 시도하세요.')
            if not self._allowed(kind):
                raise SubmissionError('현재 사물함 상태에서 실행할 수 없습니다. 상태 안내를 확인하세요.')
            jid = uuid.uuid4().hex
            job = dict(id=jid, kind=kind, status='QUEUED', state='QUEUED', stage='QUEUED',
                       message='하드웨어 작업을 기다립니다.', user_id=None, fingerprint_id=None,
                       created_at=iso_now(), updated_at=iso_now(), requester=requester,
                       cancel_requested=False, **fields)
            self.jobs[jid] = job
            self.pending_job = jid  # 검사·예약·큐 입력을 같은 잠금 아래 수행합니다.
            self.commands.put(jid)
            if key is not None:
                self.requests[key] = jid
            while len(self.jobs) > 100:
                removed, _ = self.jobs.popitem(last=False)
                self.requests = {k: v for k, v in self.requests.items() if v != removed}
            return self._public_job(job)

    def submit_auth(self, intent, requester='', request_id=None):
        if intent == 'AUTO':
            # 화면에 남은 예전 상태가 아니라 예약 시점의 소유권으로 목적을 결정합니다.
            with self.lock:
                if request_id:
                    for kind in ('AUTH_USE', 'AUTH_PICKUP'):
                        previous = self.requests.get((requester, kind, request_id))
                        if previous is not None:
                            return self._public_job(self.jobs[previous])
                intent = 'PICKUP' if self.saved['owner_id'] is not None else 'USE'
                return self._submit('AUTH_' + intent, requester, request_id)
        if intent not in ('USE', 'PICKUP'):
            raise SubmissionError('인증 목적이 올바르지 않습니다.', 400)
        return self._submit('AUTH_' + intent, requester, request_id)

    def submit_enroll(self, name, requester='', request_id=None, *, self_service=False):
        name = str(name).strip()
        if not name or len(name) > 60:
            raise SubmissionError('사용자 이름은 1~60자로 입력하세요.', 400)
        return self._submit('ENROLL', requester, request_id, name=name, self_service=self_service)

    def submit_recover(self, requester='', request_id=None):
        return self._submit('RECOVER', requester, request_id)

    def submit_manual_motor(self, command, requester='', request_id=None):
        if command not in ('OPEN', 'CLOSE'):
            raise SubmissionError('열기 또는 닫기 명령만 사용할 수 있습니다.', 400)
        return self._submit('ADMIN_' + command, requester, request_id)

    def submit_delete_user(self, fingerprint_id, requester='', request_id=None):
        if type(fingerprint_id) is not int or not 1 <= fingerprint_id <= 65535:
            raise SubmissionError('지문 ID 범위를 확인하세요.', 400)
        return self._submit('ADMIN_DELETE_USER', requester, request_id, target_user_id=fingerprint_id)

    def submit_confirm_enrollment(self, fingerprint_id, requester='', request_id=None):
        if isinstance(fingerprint_id, bool) or not isinstance(fingerprint_id, int) or fingerprint_id <= 0:
            raise SubmissionError('지문 ID가 올바르지 않습니다.', 400)
        return self._submit('CONFIRM_ENROLL', requester, request_id, confirm_id=fingerprint_id)

    def submit_cancel(self, job_id, requester=''):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job['requester'] != requester:
                raise SubmissionError('작업을 찾을 수 없습니다.', 404)
            if job['status'] not in ('QUEUED', 'RUNNING'):
                return self._public_job(job)
            if job['stage'] in ('OPENING', 'STORE_MODEL', 'WAIT_CLOSE', 'VERIFYING') or job['kind'] not in ('AUTH_USE', 'AUTH_PICKUP', 'ENROLL'):
                raise SubmissionError('장치 동작 이후에는 취소할 수 없습니다. 물리 스위치로 닫아 주세요.')
            job['cancel_requested'] = True
            return self._public_job(job)

    cancel_job = submit_cancel

    def _job_update(self, stage=None, message=None, **values):
        with self.lock:
            job = self.jobs[self.active['id']]
            if stage is not None:
                job['stage'] = stage
            if message is not None:
                job['message'] = message
                self.state['message'] = message
            job.update(values)
            job['state'], job['updated_at'] = job['status'], iso_now()

    def _finish(self, status, message, **values):
        self._job_update('COMPLETE' if status == 'SUCCEEDED' else status, message, status=status, **values)
        with self.lock:
            self.active = None

    def _indicate(self, event):
        try:
            self.hardware.set_indication(event)
        except Exception:
            pass  # 선택 표시장치 고장으로 인증/잠금 동작을 바꾸지 않습니다.

    def _error(self, message, kind='HARDWARE'):
        self.error_kind = kind
        if self.hardware and self.saved['operation'] is not None:
            try:
                self.hardware.button_events()
                self.button_armed = not self.hardware.button_pressed()
            except Exception:
                self.button_armed = False
        self.update(phase='ERROR', error=message, message=message, current_user_id=self.saved['owner_id'])
        try:
            self.storage.record_event('ERROR', message, self.saved['owner_id'], {'kind': kind})
        except Exception:
            self.update(error=message + ' (오류 이력 저장도 실패했습니다.)')
        if self.hardware:
            if kind != 'DISCREPANCY':
                self._indicate('UNKNOWN')
            self._indicate('ERROR')

    def _reconcile_registry(self):
        self.hardware.fingerprint_capacity()
        self.storage.import_sensor_users(self.hardware.fingerprint_slots())
        # PENDING은 ACK 유실일 수 있으므로 명시적 관리자 확인 없이 활성화하지 않습니다.
        self.registry_ready = True
        self.update(fingerprint_ready=True)

    def initialize(self):
        self.hardware = self.factory()
        self._reconcile_registry()
        self.saved = self.storage.get_locker()
        self._refresh_owner()
        self.hardware.button_events()
        self.button_armed = not self.hardware.button_pressed()
        self.update(running=True, phase='INIT', servo_command='UNKNOWN',
                    message='문 주변을 확인하고 물리 스위치를 새로 눌러 초기 닫기 확인을 진행하세요.')
        self.storage.record_event('START', '재시작: 실제 문 위치는 미확인. 물리 스위치 입력을 기다립니다.', self.saved['owner_id'])

    def run(self):
        self._thread_started = True
        try:
            try:
                self.initialize()
            except Exception as error:
                self.update(running=True)
                self._error(f'초기화 실패: {error}', 'STARTUP')
            while not self.stop_event.is_set():
                try:
                    self.step()
                except Exception as error:
                    if self.active:
                        self._finish('FAILED', f'작업 오류: {error}')
                    self._error(f'하드웨어 또는 저장소 오류: {error}')
                self.heartbeat = time.monotonic()
                self.stop_event.wait(self.config.tick_seconds)
        finally:
            if self.active:
                self._finish('FAILED', '프로그램이 종료되었습니다. 다음 시작에 보관 상태를 확인합니다.')
            if self.hardware:
                self.hardware.close()  # 종료할 때 서보를 움직이지 않습니다.
            self.update(running=False, phase='STOPPED', fingerprint_ready=False,
                        message='프로그램이 종료되었습니다. 실제 문 위치는 미확인입니다.')

    def stop(self):
        self.stop_event.set()
        if self.is_alive():
            self.join(timeout=5)

    def _refresh_distance(self, now):
        sample = self.hardware.read_distance()
        cm, age = sample.get('cm'), sample.get('age_seconds')
        valid = (isinstance(cm, (int, float)) and not isinstance(cm, bool) and math.isfinite(cm)
                 and 2 <= cm < 98 and isinstance(age, (int, float)) and 0 <= age <= self.config.distance_ttl_seconds)
        self.distance_time = now - age if valid else None
        self.update(distance_cm=round(cm, 1) if valid else None,
                    distance_measured_at=sample.get('at') if valid else None,
                    package_state=('OCCUPIED' if cm < self.config.threshold_cm else 'EMPTY') if valid else 'UNKNOWN')
        if not valid:
            self.candidate = self.stable_occupancy = None
            self._indicate('UNKNOWN')
            return
        current = 'OCCUPIED' if cm < self.config.threshold_cm else 'EMPTY'
        if sample['sequence'] == self.sequence:
            return  # 같은 캐시를 반복해서 읽어 안정 측정으로 간주하지 않습니다.
        self.sequence = sample['sequence']
        if current != self.candidate:
            self.candidate, self.candidate_since, self.stable_occupancy = current, now, None
        elif now - self.candidate_since >= self.config.stable_seconds:
            self.stable_occupancy = current
        self._indicate(self.stable_occupancy or 'UNKNOWN')

    def step(self, now=None):
        now = time.monotonic() if now is None else now
        self.heartbeat = now
        if self.stop_event.is_set() or self.hardware is None:
            return
        self._refresh_distance(now)
        for event in self.hardware.button_events():
            if event == 'RELEASE':
                self.button_armed = True
            elif event == 'PRESS':
                armed, self.button_armed = self.button_armed, False
                closable = self.state['phase'] in ('INIT', 'DOOR_OPEN', 'MANUAL_OPEN') or (
                    self.state['phase'] == 'ERROR' and self.saved['operation'] is not None)
                if armed and closable:
                    self._close(now)
        if self.state['phase'] == 'VERIFYING':
            if self.stable_occupancy is not None:
                self._complete_close(self.stable_occupancy)
            elif now >= self.verify_deadline:
                if self.active:
                    self._finish('FAILED', '문 닫기 후 물건 유무를 확인할 수 없습니다. 관리자 복구가 필요합니다.')
                self._error('초음파 측정 실패: 이용자 정보를 유지합니다. 관리자 복구 후 물리 스위치로 재확인하세요.', 'VERIFY')
            return
        if self.active is None and self.pending_job is None and self.state['phase'] in ('IDLE', 'OCCUPIED'):
            if self.state['package_state'] == 'UNKNOWN':
                self._error('초음파 측정이 유효하지 않습니다. 보관 상태를 유지하고 새 작업을 차단합니다.', 'SENSOR')
            elif self.stable_occupancy and self.stable_occupancy != self.saved['occupancy']:
                self._error('저장된 보관 상태와 센서 값이 다릅니다. 이용자 정보를 유지합니다.', 'DISCREPANCY')
        if self.active is None and self.state['phase'] == 'ERROR' and self.error_kind == 'SENSOR':
            if self.stable_occupancy == self.saved['occupancy'] and self.state['servo_command'] == 'CLOSE':
                self._return_to_base()
        if self.active is None:
            try:
                jid = self.commands.get_nowait()
            except Empty:
                return
            self._begin_job(jid, now)
        if self.active:
            self._advance_job(now)

    def _begin_job(self, jid, now):
        with self.lock:
            job = self.jobs[jid]
            self.pending_job = None
            self.active = {'id': jid, 'kind': job['kind'], 'deadline': now + self.config.auth_timeout_seconds}
            if job['cancel_requested']:
                self._finish('CANCELLED', '요청을 취소했습니다.')
                return
            if not self._allowed(job['kind']):
                self._finish('FAILED', '대기 중 상태가 바뀌어 작업을 시작하지 않았습니다.')
                return
            self._job_update(status='RUNNING')
        kind = job['kind']
        if kind.startswith('AUTH_'):
            self.update(phase='AUTHENTICATING', error=None)
            self._job_update('WAIT_REMOVE', '손가락을 센서에서 떼어 주세요. 이후 등록된 손가락을 올려 주세요.')
        elif kind == 'ENROLL':
            self.update(phase='ENROLLING', error=None)
            self.active['deadline'] = now + self.config.enroll_step_timeout_seconds
            self._job_update('WAIT_REMOVE_FIRST', '등록할 손가락을 잠시 떼어 주세요.')
        elif kind == 'RECOVER':
            self._reconcile_registry()
            self.hardware.button_events()
            self.button_armed = not self.hardware.button_pressed()
            self._job_update('WAIT_CLOSE', '문을 확인하고 물리 스위치를 새로 눌러 주세요.')
            self.update(phase='INIT', error=None, message='물리 스위치로 닫기와 보관 상태를 재확인하세요.')
        elif kind == 'CONFIRM_ENROLL':
            fid = job['confirm_id']
            if fid not in self.hardware.fingerprint_slots():
                self._finish('FAILED', '센서에 해당 지문 ID가 없습니다. 예약 ID는 보호를 위해 유지합니다.')
            else:
                self.storage.activate_user(fid)
                self._finish('SUCCEEDED', '센서 저장을 확인하고 사용자를 활성화했습니다.', fingerprint_id=fid)
        elif kind == 'ADMIN_OPEN':
            self.storage.record_event('ADMIN_OPEN_REQUEST', '관리자 비밀번호 인증으로 수동 열기를 요청했습니다.', self.saved['owner_id'])
            self._move_servo('OPEN')
            self.saved = self.storage.commit_locker('ADMIN_OPEN', '관리자 수동 열기 명령 완료. 이용자와 보관 기록을 유지합니다.',
                self.saved['owner_id'], servo_command='OPEN')
            self.hardware.button_events()
            self.button_armed = not self.hardware.button_pressed()
            self.update(phase='MANUAL_OPEN', error=None,
                message='관리자 수동 열기 명령 완료. 물리 스위치 또는 관리자 닫기로 닫아 주세요. 실제 문 위치는 미확인입니다.')
            self._finish('SUCCEEDED', self.state['message'])
        elif kind == 'ADMIN_CLOSE':
            self.storage.record_event('ADMIN_CLOSE_REQUEST', '관리자 수동 닫기 요청. 새 거리로 상태를 확인합니다.', self.saved['owner_id'])
            self._close(now)
        elif kind == 'ADMIN_DELETE_USER':
            try:
                self.storage.delete_user(job['target_user_id'])
            except ValueError as error:
                self._finish('FAILED', str(error))
            else:
                self._job_update('DELETE_FINGERPRINT', '인증 해제 완료. 선택한 센서 지문을 삭제하고 확인합니다.')
                try:
                    self.hardware.delete_model(job['target_user_id'])
                    self.storage.complete_sensor_deletion(job['target_user_id'])
                except Exception as error:
                    self._finish('FAILED', f'인증은 해제했지만 센서 삭제 확인이 필요합니다. 관리자 목록에서 다시 확인하세요. {error}')
                else:
                    self._finish('SUCCEEDED', '사용자 정보와 센서 지문을 삭제했습니다. 같은 손가락으로 새로 등록할 수 있습니다.')

    def _advance_job(self, now):
        job = self.jobs[self.active['id']]
        if job['stage'] == 'WAIT_CLOSE' or self.state['phase'] in ('DOOR_OPEN', 'INIT'):
            return
        if job['cancel_requested']:
            self.storage.record_event('CANCELLED', '사용자가 인증 또는 등록을 취소했습니다.')
            self._finish('CANCELLED', '작업을 취소했습니다.')
            self._return_to_base()
            return
        if now >= self.active['deadline']:
            self.storage.record_event('AUTH_TIMEOUT' if job['kind'].startswith('AUTH_') else 'ENROLL_TIMEOUT', '지문 입력 제한 시간이 지났습니다.')
            self._finish('FAILED', '지문 입력 시간이 지났습니다. 다시 시도하세요.')
            self._return_to_base()
            return
        if job['kind'].startswith('AUTH_'):
            self._authenticate(job, now)
        elif job['kind'] == 'ENROLL':
            self._enroll(job, now)

    def _authenticate(self, job, now):
        if job['stage'] in ('WAIT_REMOVE', 'RETRY_REMOVE'):
            if self.hardware.capture_image() == 'NO_FINGER':
                self._job_update('WAIT_FINGER', '등록된 손가락을 센서에 올려 주세요.')
            return
        result = self.hardware.poll_fingerprint(identify=True)
        status, uid = result['result'], result.get('user_id')
        if status == 'SENSOR_ERROR':
            raise RuntimeError(result.get('message', '지문 센서 통신 오류'))
        if status == 'NO_FINGER':
            return
        if status == 'QUALITY_ERROR':
            self._job_update('RETRY_REMOVE', '지문이 흐립니다. 손가락을 떼고 다시 올려 주세요.')
            return
        user = self.storage.get_user(uid) if uid is not None else None
        accepted = status == 'SUCCESS' and user is not None and user['status'] == 'ACTIVE'
        if job['kind'] == 'AUTH_PICKUP':
            accepted = accepted and uid == self.saved['owner_id']
        self.update(last_auth={'result': 'SUCCESS' if accepted else 'DENIED', 'user_id': uid, 'at': iso_now()})
        if not accepted:
            self.denial_streak += 1
            self.update(denial_streak=self.denial_streak)
            alarm = self.denial_streak >= self.config.auth_alarm_attempts
            if alarm:
                self._indicate('ALARM')
            self.storage.record_event('AUTH_DENIED', '지문 인증 거부: 미등록 사용자 또는 다른 이용자.', uid,
                {'denial_streak':self.denial_streak,'alarm_requested':alarm})
            if alarm:
                self.storage.record_event('AUTH_ALARM','연속 인증 거부로 부저 경고를 요청했습니다.',uid,
                    {'denial_streak':self.denial_streak})
            self._finish('FAILED', f'인증 실패 {self.denial_streak}회: 미등록 지문이거나 현재 이용자의 지문이 아닙니다.'
                + (' 경고 조건에 도달했습니다.' if alarm else ''), user_id=uid)
            self._return_to_base()
            return
        self.denial_streak = 0
        self.update(denial_streak=0)
        if self.stop_event.is_set() or job['cancel_requested']:
            self._finish('CANCELLED', '문을 열기 전에 취소했습니다.')
            self._return_to_base()
            return
        intent = 'USE' if job['kind'] == 'AUTH_USE' else 'PICKUP'
        # UART 변환/검색은 여러 초가 걸릴 수 있으므로 성공 후 거리의 최신성을 다시 확인합니다.
        self._refresh_distance(time.monotonic() if self._thread_started else now)
        if self.stable_occupancy is None or (intent == 'USE' and self.stable_occupancy != 'EMPTY'):
            self.storage.record_event('AUTH_SUCCESS', '지문은 일치했지만 물건 유무를 확인할 수 없어 문 열기를 보류했습니다.', uid)
            self._finish('FAILED', '물건 유무가 불명확하거나 상태가 바뀌어 문을 열지 않았습니다.')
            self._error('인증 중 초음파 상태가 바뀌어 문 열기를 중단했습니다.', 'SENSOR')
            return
        # OPEN 전 소유권을 확정합니다. DB 실패 시 OPEN은 실행되지 않습니다.
        with self.lock:
            if self.stop_event.is_set() or job['cancel_requested']:
                self._finish('CANCELLED', '문을 열기 전에 취소했습니다.')
                self._return_to_base()
                return
            self.saved = self.storage.commit_locker('AUTH_SUCCESS', '지문 인증 성공. 문 열기 전에 이용자를 저장했습니다.', uid,
                                                   owner_id=uid, operation=intent, occupancy='UNKNOWN', last_outcome=None)
            self._refresh_owner()
            self._job_update('OPENING', '지문 인증 성공. 문 열림 명령을 전송합니다.', user_id=uid)
        self._move_servo('OPEN')
        self.saved = self.storage.commit_locker('SERVO_OPEN', '문 열림 명령 완료. 실제 문 위치는 미확인입니다.', uid, servo_command='OPEN')
        self.hardware.button_events()
        self.button_armed = not self.hardware.button_pressed()
        self.update(phase='DOOR_OPEN', servo_command='OPEN', error=None)
        self._indicate('SUCCESS')
        self._job_update('WAIT_CLOSE', '문 열림 명령 완료. 물건을 넣거나 꺼낸 후 물리 스위치를 눌러 주세요.')

    def _enroll_stage(self, stage, message, now):
        self.active['deadline'] = now + self.config.enroll_step_timeout_seconds
        self._job_update(stage, message)

    def _enroll(self, job, now):
        stage = job['stage']
        if stage in ('WAIT_REMOVE_FIRST', 'WAIT_REMOVE_SECOND', 'RETRY_FIRST_REMOVE', 'RETRY_SECOND_REMOVE'):
            if self.hardware.capture_image() == 'NO_FINGER':
                second = stage in ('WAIT_REMOVE_SECOND', 'RETRY_SECOND_REMOVE')
                self._enroll_stage('CAPTURE_SECOND' if second else 'CAPTURE_FIRST',
                                   '같은 손가락을 다시 올려 주세요. (2/2)' if second else '등록할 손가락을 올려 주세요. (1/2)', now)
            return
        captured = self.hardware.capture_image()
        if captured == 'NO_FINGER':
            return
        second = stage == 'CAPTURE_SECOND'
        if captured == 'QUALITY_ERROR':
            self._enroll_stage('RETRY_SECOND_REMOVE' if second else 'RETRY_FIRST_REMOVE', '지문이 흐립니다. 손가락을 떼고 다시 올려 주세요.', now)
            return
        try:
            self.hardware.image_to_template(2 if second else 1)
            if not second:
                existing = self.hardware.find_template(1)
                if existing is not None:
                    self.storage.record_event('ENROLL_DUPLICATE', '이미 등록된 지문이므로 덮어쓰지 않았습니다.', existing)
                    self._finish('FAILED', f'이미 등록된 지문입니다. 지문 ID: {existing}', fingerprint_id=existing)
                    self._return_to_base()
                    return
                self._enroll_stage('WAIT_REMOVE_SECOND', '첫 지문을 읽었습니다. 손가락을 완전히 떼어 주세요. (1/2 완료)', now)
                return
            self.hardware.create_model()  # 같은 손가락인지를 센서가 검사합니다.
        except FingerprintQualityError as error:
            self.storage.record_event('ENROLL_QUALITY', str(error))
            self._finish('FAILED', '두 지문이 일치하지 않거나 품질이 부족합니다. 등록을 다시 시작하세요.')
            self._return_to_base()
            return
        slots = self.hardware.fingerprint_slots()
        reserved = self.storage.reserved_fingerprint_ids()
        capacity = self.hardware.fingerprint_capacity()
        fid = next((i for i in range(1, capacity) if i not in slots | reserved), None)
        if fid is None:
            self._finish('FAILED', '센서에 빈 지문 ID가 없습니다.')
            self._return_to_base()
            return
        with self.lock:
            if self.stop_event.is_set() or job['cancel_requested']:
                self._finish('CANCELLED', '지문 저장 전에 취소했습니다.')
                self._return_to_base()
                return
            self.storage.reserve_user(fid, job['name'])
            self._job_update('STORE_MODEL', '두 지문 일치 확인. 센서에 고유 ID로 저장합니다.', fingerprint_id=fid)
        self.hardware.store_model(fid)  # ACK 유실 시 예약은 남고 자동 재저장하지 않습니다.
        self.storage.activate_user(fid)
        self._indicate('ENROLL_SUCCESS')
        self._finish('SUCCEEDED', f"{job['name']}님 등록 완료. 지문 ID: {fid}", fingerprint_id=fid)
        self._return_to_base()

    def _move_servo(self, command):
        if self.stop_event.is_set():
            raise RuntimeError('종료 요청 이후 서보 명령을 차단했습니다.')
        self.update(servo_command=command, servo_command_result='IN_PROGRESS', servo_command_at=iso_now())
        try:
            self.hardware.move_servo(command)
        except Exception:
            self.update(servo_command_result='FAILED')
            raise
        self.update(servo_command_result='COMPLETED')

    def _close(self, now):
        if self.stop_event.is_set():
            return
        self._move_servo('CLOSE')
        source = '관리자 수동 닫기' if self.active and self.active['kind'] == 'ADMIN_CLOSE' else '물리 스위치'
        self.saved = self.storage.commit_locker('SERVO_CLOSE', f'{source}로 문 닫힘 명령 완료. 실제 위치는 미확인입니다.',
                                               self.saved['owner_id'], servo_command='CLOSE')
        self.hardware.reset_distance()
        self._indicate('UNKNOWN')
        self.sequence, self.candidate, self.stable_occupancy, self.distance_time = -1, None, None, None
        self.verify_deadline = (time.monotonic() if self._thread_started else now) + self.config.verify_timeout_seconds
        self.update(phase='VERIFYING', servo_command='CLOSE', package_state='UNKNOWN', distance_cm=None,
                    error=None, message='닫기 명령 완료. 새 초음파 측정으로 물건 유무를 확인합니다.')
        if self.active:
            self._job_update('VERIFYING', '닫기 명령 완료. 새 초음파 측정으로 보관·수령 결과를 확인합니다.')
        self._indicate('CLOSED')

    def _complete_close(self, occupancy):
        operation, owner = self.saved['operation'], self.saved['owner_id']
        if operation == 'USE':
            event, outcome, message = ('DEPOSIT', 'DEPOSITED', '보관 완료. 현재 이용자의 물건을 보관 중입니다.') if occupancy == 'OCCUPIED' else ('DEPOSIT_FAILED', 'DEPOSIT_FAILED', '물건이 감지되지 않아 보관하지 못했습니다. 사물함 사용으로 다시 시도하세요.')
        elif operation == 'PICKUP':
            event, outcome, message = ('PICKUP', 'PICKED_UP', '수령 완료. 사물함을 사용할 수 있습니다.') if occupancy == 'EMPTY' else ('PICKUP_REMAINING', 'ITEM_REMAINS', '물건이 남아 있어 현재 이용자 정보를 유지합니다.')
        elif owner is not None and occupancy == 'EMPTY':
            if self.active:
                self._finish('FAILED', '점유 기록과 센서 상태가 다릅니다. 현재 이용자가 물건 찾기로 인증해 정리하세요.')
            self._error('점유 기록은 있지만 물건이 감지되지 않습니다. 이용자 정보를 유지하며 소유자 수령 인증을 기다립니다.', 'DISCREPANCY')
            return
        elif owner is None and occupancy == 'OCCUPIED':
            if self.active:
                self._finish('FAILED', '이용자가 없는 물건이 감지됐습니다. 관리자 확인이 필요합니다.')
            self._error('물건이 있지만 저장된 이용자가 없습니다. 관리자 확인 후 비우고 복구하세요.', 'DISCREPANCY')
            return
        else:
            event, outcome, message = 'RESTORED', self.saved['last_outcome'], ('사용 중입니다.' if owner is not None else '사물함을 사용할 수 있습니다.')
        self.saved = self.storage.commit_locker(event, message, owner, occupancy=occupancy,
                                               owner_id=owner if occupancy == 'OCCUPIED' else None,
                                               operation=None, last_outcome=outcome)
        self._refresh_owner()
        if self.active:
            self._finish('SUCCEEDED', message, outcome=outcome)
        self._return_to_base(message)

    def _return_to_base(self, message=None):
        if not self.registry_ready:
            self._error('지문 센서 초기화가 완료되지 않았습니다. 관리자 복구로 센서 연결을 확인하세요.', 'STARTUP')
            return
        if self.saved['operation'] is not None:
            self._error('완료되지 않은 문 열기 작업이 있습니다. 이용자 정보를 유지합니다. 관리자 복구로 재확인하세요.', 'VERIFY')
            return
        expected = 'OCCUPIED' if self.saved['owner_id'] is not None else 'EMPTY'
        if self.stable_occupancy != expected:
            self._error('센서 측정이 불명확하거나 저장된 보관 상태와 다릅니다. 이용자 정보를 유지합니다.', 'SENSOR' if self.stable_occupancy is None else 'DISCREPANCY')
            return
        self.error_kind = None
        self.update(phase='OCCUPIED' if self.saved['owner_id'] is not None else 'IDLE', error=None,
                    message=message or ('사용 중입니다. 현재 이용자만 물건을 찾을 수 있습니다.' if self.saved['owner_id'] is not None else '사용 가능. 사물함 사용을 눌러 지문을 인증하세요.'))
        self._indicate('READY')
