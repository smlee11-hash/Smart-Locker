"""Flask 요청 → 실제 controller → 장치 계약 → 실제 SQLite의 전체 경로 시험."""
from unittest.mock import patch
import unittest
import uuid

from app import create_app
from werkzeug.security import generate_password_hash
from test_controller import ControllerFixture


class ConnectedSystemTests(ControllerFixture):
    def setUp(self):
        super().setUp()
        self.ready_empty()
        self.storage.set_admin_password_hash(generate_password_hash('test-password', method='pbkdf2:sha256:1000'))
        self.app = create_app(self.worker, self.storage)
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()
        self.token = self.client.get('/api/session').json['csrf_token']

    def post(self, path, data):
        with patch('controller.time.monotonic', return_value=self.now):
            return self.client.post(path, json=data, headers={'X-CSRF-Token': self.token})

    def authenticate_through_web(self, intent, user_id):
        response = self.post('/api/auth/start', {'intent': intent, 'request_id': uuid.uuid4().hex})
        self.assertEqual(response.status_code, 202)
        job_id = response.json['job_id']
        self.hardware.capture_status = 'NO_FINGER'
        self.hardware.finger = {'result': 'NO_FINGER'}
        self.tick(3)
        self.hardware.finger = {'result': 'SUCCESS', 'user_id': user_id}
        self.tick(3)
        return job_id

    def test_web_deposit_wrong_owner_rejection_and_owner_pickup(self):
        job_id = self.authenticate_through_web('USE', 1)
        self.assertEqual(self.hardware.commands.count('OPEN'), 1)
        self.assertEqual(self.client.get('/api/jobs/' + job_id).json['job']['stage'], 'WAIT_CLOSE')
        self.close_with_button(18.0)
        self.assertEqual(self.client.get('/api/jobs/' + job_id).json['job']['status'], 'SUCCEEDED')
        with patch('controller.time.monotonic', return_value=self.now):
            status = self.client.get('/api/status').json
        self.assertEqual(status['current_user_id'], 1)
        self.assertTrue(status['can_pickup'])
        denied = self.authenticate_through_web('PICKUP', 2)
        self.assertEqual(self.client.get('/api/jobs/' + denied).json['job']['status'], 'FAILED')
        self.assertEqual(self.hardware.commands.count('OPEN'), 1)
        pickup = self.authenticate_through_web('PICKUP', 1)
        self.assertEqual(self.hardware.commands.count('OPEN'), 2)
        self.close_with_button(45.0)
        self.assertEqual(self.client.get('/api/jobs/' + pickup).json['job']['outcome'], 'PICKED_UP')
        persisted = self.storage.get_locker()
        self.assertEqual(persisted['occupancy'], 'EMPTY')
        self.assertIsNone(persisted['owner_id'])

    def test_http_request_without_finger_never_opens_and_duplicate_is_same_job(self):
        data = {'intent': 'USE', 'request_id': 'same-web-request'}
        first, second = self.post('/api/auth/start', data), self.post('/api/auth/start', data)
        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json['job_id'], second.json['job_id'])
        self.tick(5)
        self.assertNotIn('OPEN', self.hardware.commands)
        stranger = self.app.test_client()
        self.assertEqual(stranger.get('/api/jobs/' + first.json['job_id']).status_code, 404)

    def test_web_admin_enrollment_reads_two_images_then_authenticates_new_user(self):
        self.assertEqual(self.post('/api/admin/login', {'password': 'test-password'}).status_code, 200)
        self.token = self.client.get('/api/session').json['csrf_token']
        response = self.post('/api/admin/enroll', {'name': '새 이용자', 'request_id': uuid.uuid4().hex})
        self.assertEqual(response.status_code, 202)
        jid = response.json['job_id']
        self.tick(3)
        self.hardware.capture_status = 'CAPTURED'
        self.tick()
        first = self.client.get('/api/jobs/' + jid).json['job']
        self.assertEqual(first['stage'], 'WAIT_REMOVE_SECOND')
        self.hardware.capture_status = 'NO_FINGER'
        self.tick(2)
        self.hardware.capture_status = 'CAPTURED'
        self.tick(3)
        result = self.client.get('/api/jobs/' + jid).json['job']
        self.assertEqual(result['status'], 'SUCCEEDED')
        fid = result['fingerprint_id']
        self.assertEqual(self.hardware.template_slots, [1, 2])
        self.assertEqual(self.storage.get_user(fid)['status'], 'ACTIVE')
        self.assertNotIn('OPEN', self.hardware.commands)
        self.authenticate_through_web('USE', fid)
        self.assertEqual(self.hardware.commands.count('OPEN'), 1)
        self.assertEqual(self.storage.get_locker()['owner_id'], fid)

    def test_uncertain_close_keeps_owner_and_web_cannot_start_another_use(self):
        self.authenticate_through_web('USE', 1)
        self.close_with_button(None)
        self.tick(advance=self.config.verify_timeout_seconds + 1)
        self.assertEqual(self.storage.get_locker()['owner_id'], 1)
        self.assertEqual(self.post('/api/auth/start', {'intent': 'USE'}).status_code, 409)
        self.assertEqual(self.worker.state['phase'], 'ERROR')

    def test_self_service_enroll_then_auto_deposit_and_owner_only_pickup(self):
        response = self.post('/api/enroll/start', {'name': 'first-user'})
        self.assertEqual(response.status_code, 202)
        jid = response.json['job_id']
        self.tick(3)
        self.hardware.capture_status = 'CAPTURED'
        self.tick()
        self.assertEqual(self.client.get('/api/jobs/' + jid).json['job']['stage'], 'WAIT_REMOVE_SECOND')
        self.hardware.capture_status = 'NO_FINGER'
        self.tick(2)
        self.hardware.capture_status = 'CAPTURED'
        self.tick(3)
        registered = self.client.get('/api/jobs/' + jid).json['job']
        self.assertEqual(registered['status'], 'SUCCEEDED')
        fid = registered['fingerprint_id']
        self.assertNotIn('OPEN', self.hardware.commands)
        self.assertEqual(self.client.get('/api/admin/users').status_code, 401)

        deposit = self.authenticate_through_web('AUTO', fid)
        self.assertEqual(self.worker.get_job(deposit)['kind'], 'AUTH_USE')
        self.assertEqual(self.hardware.commands.count('OPEN'), 1)
        self.close_with_button(18.0)
        self.assertEqual(self.storage.get_locker()['owner_id'], fid)
        for other in (1, None):
            denied = self.authenticate_through_web('AUTO', other)
            self.assertEqual(self.worker.get_job(denied)['kind'], 'AUTH_PICKUP')
            self.assertEqual(self.worker.get_job(denied)['status'], 'FAILED')
            self.assertEqual(self.hardware.commands.count('OPEN'), 1)
            self.assertEqual(self.storage.get_locker()['owner_id'], fid)
        pickup = self.authenticate_through_web('AUTO', fid)
        self.assertEqual(self.hardware.commands.count('OPEN'), 2)
        self.close_with_button(45.0)
        self.assertEqual(self.worker.get_job(pickup)['outcome'], 'PICKED_UP')
        self.assertIsNone(self.storage.get_locker()['owner_id'])

    def test_auto_request_retry_after_deposit_returns_original_job(self):
        rid = 'auto-deposit-retry'
        data = {'intent': 'AUTO', 'request_id': rid}
        first = self.post('/api/auth/start', data)
        self.hardware.capture_status = 'NO_FINGER'
        self.tick(3)
        self.hardware.finger = {'result': 'SUCCESS', 'user_id': 1}
        self.tick(3)
        self.close_with_button(18.0)
        again = self.post('/api/auth/start', data)
        self.assertEqual(again.json['job_id'], first.json['job_id'])
        self.assertEqual(again.json['job']['kind'], 'AUTH_USE')
        self.assertEqual(self.hardware.commands.count('OPEN'), 1)

    def test_self_service_lost_ack_stays_pending_and_is_not_publicly_confirmable(self):
        self.hardware.store_ack_lost = True
        response = self.post('/api/enroll/start', {'name': 'pending-user'})
        self.tick(2)
        self.hardware.capture_status = 'CAPTURED'
        self.tick()
        self.hardware.capture_status = 'NO_FINGER'
        self.tick()
        self.hardware.capture_status = 'CAPTURED'
        with self.assertRaises(Exception):
            self.tick()
        fid = self.hardware.stored_ids[0]
        self.assertEqual(self.storage.get_user(fid)['status'], 'PENDING')
        self.assertEqual(self.post(f'/api/admin/users/{fid}/confirm', {}).status_code, 401)
        self.assertNotIn('OPEN', self.hardware.commands)

    def test_admin_manual_motor_uses_worker_without_finger_and_rechecks_close(self):
        self.assertEqual(self.post('/api/admin/login',{'password':'test-password'}).status_code,200)
        self.token=self.client.get('/api/session').json['csrf_token']
        opened=self.post('/api/admin/motor',{'command':'OPEN','request_id':'manual-open-web'})
        self.assertEqual(opened.status_code,202)
        self.assertNotIn('OPEN',self.hardware.commands)
        self.tick()
        self.assertEqual(self.hardware.commands.count('OPEN'),1)
        self.assertEqual(self.worker.state['phase'],'MANUAL_OPEN')
        closed=self.post('/api/admin/motor',{'command':'CLOSE'})
        self.tick()
        self.assertEqual(self.worker.state['phase'],'VERIFYING')
        self.settle_distance(45.0)
        self.assertEqual(self.client.get('/api/jobs/'+closed.json['job_id']).json['job']['status'],'SUCCEEDED')
        self.client.get('/')
        self.token=self.client.get('/api/session').json['csrf_token']
        self.assertEqual(self.post('/api/admin/motor',{'command':'OPEN'}).status_code,401)

    def test_admin_delete_keeps_owner_and_revokes_other_finger(self):
        self.authenticate_through_web('USE',1)
        self.close_with_button(18.0)
        self.post('/api/admin/login',{'password':'test-password'})
        self.token=self.client.get('/api/session').json['csrf_token']
        blocked=self.post('/api/admin/users/1/delete',{})
        self.tick()
        self.assertEqual(self.client.get('/api/jobs/'+blocked.json['job_id']).json['job']['status'],'FAILED')
        self.assertEqual(self.storage.get_locker()['owner_id'],1)

        deleted=self.post('/api/admin/users/2/delete',{})
        self.tick()
        self.assertEqual(self.client.get('/api/jobs/'+deleted.json['job_id']).json['job']['status'],'SUCCEEDED')
        self.assertIsNone(self.storage.get_user(2))
        self.assertNotIn(2,self.hardware.slots)
        self.storage.import_sensor_users(self.hardware.slots)
        self.assertIsNone(self.storage.get_user(2))
        self.assertEqual(self.storage.get_locker()['owner_id'],1)

    def test_legacy_fingerprint_cleanup_allows_same_finger_enrollment_again(self):
        self.storage.delete_user(2)
        self.post('/api/admin/login',{'password':'test-password'})
        self.token=self.client.get('/api/session').json['csrf_token']
        self.assertEqual(self.client.get('/api/admin/users').json['pending_deletions'][0]['fingerprint_id'],2)
        response=self.post('/api/admin/users/2/delete',{})
        self.tick()
        self.assertEqual(self.client.get('/api/jobs/'+response.json['job_id']).json['job']['status'],'SUCCEEDED')
        self.assertNotIn(2,self.hardware.slots)
        self.assertEqual(self.client.get('/api/admin/users').json['pending_deletions'],[])
        enrolled=self.post('/api/enroll/start',{'name':'same-finger-new-user'})
        self.tick(2)
        self.hardware.capture_status='CAPTURED'
        self.tick()
        self.hardware.capture_status='NO_FINGER'
        self.tick()
        self.hardware.capture_status='CAPTURED'
        self.tick(3)
        registered=self.client.get('/api/jobs/'+enrolled.json['job_id']).json['job']
        self.assertEqual(registered['status'],'SUCCEEDED')
        self.assertNotEqual(registered['fingerprint_id'],2)
        self.assertEqual(self.storage.get_user(registered['fingerprint_id'])['status'],'ACTIVE')


if __name__ == '__main__':
    unittest.main()
