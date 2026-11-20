"""실제 SQLite + 가짜 작업자로 HTTP 인증/권한/예약 경계를 검사합니다."""
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import create_app
from controller import SubmissionError
from storage import Storage
from werkzeug.security import generate_password_hash


class FakeWorker:
    def __init__(self):
        self.jobs, self.calls = {}, []
        self.refuse = False

    def snapshot(self):
        return dict(mode="TEST", running=True, phase="IDLE", can_use=True,
                    can_pickup=False, can_enroll=True, can_recover=False)

    def event_snapshot(self):
        return {"events": [], "log_error": None}

    def _submit(self, kind, requester, **fields):
        if self.refuse:
            raise SubmissionError("현재 작업이 진행 중입니다.", 409)
        job = dict(id=uuid.uuid4().hex, kind=kind, status="QUEUED", stage="QUEUED",
                   requester=requester, message="작업 대기", **fields)
        self.jobs[job["id"]] = job
        self.calls.append((kind, requester, fields))
        return job

    def submit_auth(self, intent, requester="", request_id=None):
        return self._submit("AUTH_" + intent, requester, request_id=request_id)

    def submit_enroll(self, name, requester="", request_id=None, *, self_service=False):
        return self._submit("ENROLL", requester, name=name, request_id=request_id, self_service=self_service)

    def submit_recover(self, requester="", request_id=None):
        return self._submit("RECOVER", requester, request_id=request_id)

    def submit_confirm_enrollment(self, fingerprint_id, requester="", request_id=None):
        return self._submit("CONFIRM_ENROLL", requester, fingerprint_id=fingerprint_id, request_id=request_id)

    def submit_manual_motor(self, command, requester="", request_id=None):
        return self._submit('ADMIN_' + command, requester, request_id=request_id)

    def submit_delete_user(self, fingerprint_id, requester="", request_id=None):
        return self._submit('ADMIN_DELETE_USER', requester, target_user_id=fingerprint_id, request_id=request_id)

    def get_job(self, job_id, requester=None):
        job = self.jobs.get(job_id)
        return job if job and job["requester"] == requester else None

    def submit_cancel(self, job_id, requester=""):
        job = self.get_job(job_id, requester)
        if job is None:
            raise SubmissionError("작업 없음", 404)
        job["status"] = "CANCELLED"
        return job


class APITest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Storage(Path(self.temp.name) / "locker.sqlite3")
        # 테스트 실행시간만 줄이는 해시. 실제 CLI는 Werkzeug의 기본 scrypt를 사용합니다.
        self.password = "test-manager-password"
        self.store.set_admin_password_hash(generate_password_hash(self.password, method="pbkdf2:sha256:1000"))
        self.worker = FakeWorker()
        self.app = create_app(self.worker, self.store)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def token(self, client=None):
        return (client or self.client).get("/api/session").get_json()["csrf_token"]

    def post(self, path, data=None, client=None, extra=None):
        client = client or self.client
        headers = {"X-CSRF-Token": self.token(client)}
        headers.update(extra or {})
        return client.post(path, json=data or {}, headers=headers)

    def login(self):
        response = self.post("/api/admin/login", {"password": self.password})
        self.assertEqual(response.status_code, 200)

    def test_pages_get_never_schedule_hardware(self):
        for route in ("/", "/authenticate", "/admin", "/enroll"):
            self.assertEqual(self.client.get(route).status_code, 200)
        self.assertEqual(self.client.get("/admin/enroll").status_code, 302)
        self.assertEqual(self.worker.calls, [])

    def test_all_post_routes_require_csrf(self):
        for route in ("/api/auth/start", "/api/enroll/start", "/api/admin/login", "/api/admin/logout",
                      "/api/admin/enroll", "/api/admin/recover", "/api/admin/users/1/confirm",
                      "/api/jobs/unknown/cancel"):
            self.assertEqual(self.client.post(route, json={}).status_code, 403)
        self.assertEqual(self.worker.calls, [])

    def test_foreign_origin_and_non_ascii_token_rejected(self):
        self.assertEqual(self.post("/api/auth/start", {"intent": "USE"}, extra={"Origin": "http://evil.example"}).status_code, 403)
        self.assertEqual(self.post("/api/auth/start", {"intent": "USE"}, extra={"Origin": "http://["}).status_code, 403)
        self.assertEqual(self.client.post("/api/auth/start", json={"intent": "USE"}, headers={"X-CSRF-Token": "한글"}).status_code, 403)
        self.assertEqual(self.worker.calls, [])

    def test_admin_apis_reject_guest(self):
        for route in ("/api/admin/users", "/api/admin/events", "/api/events"):
            self.assertEqual(self.client.get(route).status_code, 401)
        for route in ("/api/admin/enroll", "/api/admin/recover", "/api/admin/users/1/confirm"):
            self.assertEqual(self.post(route, {"name": "사용자"}).status_code, 401)
        self.assertEqual(self.worker.calls, [])

    def test_registered_auth_only_enqueues_owned_job(self):
        response = self.post("/api/auth/start", {"intent": "USE", "request_id": "request-0001"})
        self.assertEqual(response.status_code, 202)
        jid = response.get_json()["job_id"]
        self.assertEqual(self.client.get("/api/jobs/" + jid).status_code, 200)
        stranger = self.app.test_client()
        self.assertEqual(stranger.get("/api/jobs/" + jid).status_code, 404)
        self.assertEqual(self.post("/api/jobs/" + jid + "/cancel", client=stranger).status_code, 404)
        self.assertEqual(self.post("/api/jobs/" + jid + "/cancel").status_code, 202)

    def test_request_validation_blocks_queue(self):
        for intent in ([], {}, 1, None, "OPEN", "USE;"):
            self.assertEqual(self.post("/api/auth/start", {"intent": intent}).status_code, 400)
        self.assertEqual(self.post("/api/auth/start", {"intent": "USE", "request_id": "!"}).status_code, 400)
        self.login()
        for name in ([], "", "a" * 41, "사용자\x00"):
            self.assertEqual(self.post("/api/admin/enroll", {"name": name}).status_code, 400)
        self.assertEqual(self.worker.calls, [])

    def test_login_rotates_csrf_and_logout_revokes_access(self):
        previous = self.token()
        self.login()
        self.assertNotEqual(previous, self.token())
        self.assertEqual(self.client.get("/admin/enroll").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/users").status_code, 200)
        self.assertEqual(self.client.post("/api/admin/enroll", json={"name": "새 사용자"}, headers={"X-CSRF-Token": previous}).status_code, 403)
        self.assertEqual(self.post("/api/admin/logout").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/users").status_code, 401)

    def test_password_change_invalidates_old_admin_session(self):
        self.login()
        jid = self.post("/api/admin/enroll", {"name": "예약 사용자"}).get_json()["job_id"]
        self.store.set_admin_password_hash(generate_password_hash("new-password", method="pbkdf2:sha256:1000"))
        self.assertEqual(self.client.get("/api/admin/users").status_code, 401)
        self.assertEqual(self.client.get("/api/jobs/" + jid).status_code, 401)

    def test_public_status_keeps_current_owner_and_hides_admin_registration(self):
        self.worker.snapshot = lambda: dict(running=True, current_user_id=1, current_user_name="현재 이용자",
            pending_enrollments=[dict(fingerprint_id=2, name="관리자 등록 사용자")],
            active_job=dict(id="private-job", name="등록할 사용자", kind="ENROLL", status="RUNNING", stage="CAPTURE_FIRST"))
        public = self.client.get("/api/status").get_json()
        self.assertEqual(public["current_user_name"], "현재 이용자")
        self.assertEqual(public["pending_enrollment_count"], 1)
        self.assertNotIn("pending_enrollments", public)
        self.assertNotIn("name", public["active_job"])
        self.assertNotIn("id", public["active_job"])
        self.login()
        protected = self.client.get("/api/status").get_json()
        self.assertEqual(protected["active_job"]["name"], "등록할 사용자")

    def test_login_throttling(self):
        for _ in range(5):
            self.assertEqual(self.post("/api/admin/login", {"password": "wrong"}).status_code, 401)
        self.assertEqual(self.post("/api/admin/login", {"password": self.password}).status_code, 429)

    def test_admin_register_recover_confirm_are_owned_queue_jobs(self):
        self.login()
        for path, data, kind in (("/api/admin/enroll", {"name": "  새 사용자  "}, "ENROLL"),
                                 ("/api/admin/recover", {}, "RECOVER"),
                                 ("/api/admin/users/1/confirm", {}, "CONFIRM_ENROLL")):
            result = self.post(path, data)
            self.assertEqual(result.status_code, 202)
            self.assertEqual(result.get_json()["job"]["kind"], kind)
        self.assertEqual(self.worker.calls[0][2]["name"], "새 사용자")

    def test_core_conflict_and_no_direct_unlock_route(self):
        self.worker.refuse = True
        self.assertEqual(self.post("/api/auth/start", {"intent": "USE"}).status_code, 409)
        self.assertEqual(self.post("/api/open").status_code, 404)
        self.assertEqual(self.post("/api/unlock").status_code, 404)

    def test_security_headers_and_payload_limit(self):
        response = self.client.get("/api/status")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertIn("script-src 'self'", response.headers["Content-Security-Policy"])
        result = self.post("/api/auth/start", {"intent": "USE", "padding": "x" * 9000})
        self.assertEqual(result.status_code, 413)

    def test_self_service_enrollment_is_private_to_requester_without_admin_rights(self):
        page = self.client.get('/enroll')
        self.assertIn(b'/api/enroll/start', page.data)
        response = self.post('/api/enroll/start', {'name': '  locker01  ', 'self_service': False})
        self.assertEqual(response.status_code, 202)
        jid = response.json['job_id']
        self.assertTrue(response.json['job']['self_service'])
        self.assertEqual(response.json['job']['name'], 'locker01')
        self.assertEqual(self.client.get('/api/jobs/' + jid).status_code, 200)
        stranger = self.app.test_client()
        self.assertEqual(stranger.get('/api/jobs/' + jid).status_code, 404)
        self.assertEqual(self.post('/api/jobs/' + jid + '/cancel', client=stranger).status_code, 404)
        self.assertEqual(self.post('/api/jobs/' + jid + '/cancel').status_code, 202)
        self.assertEqual(self.client.get('/api/admin/users').status_code, 401)
        self.assertEqual(self.post('/api/admin/users/1/confirm').status_code, 401)

    def test_public_enrollment_validates_names_and_foreign_origin(self):
        for name in (None, [], '', 'a' * 41, 'id\x00'):
            self.assertEqual(self.post('/api/enroll/start', {'name': name}).status_code, 400)
        self.assertEqual(self.post('/api/enroll/start', {'name': 'user'},
                                   extra={'Origin': 'http://elsewhere.example'}).status_code, 403)
        self.assertEqual(self.worker.calls, [])

    def test_admin_enrollment_cannot_be_downgraded_by_client_field(self):
        self.login()
        response = self.post('/api/admin/enroll', {'name': 'admin user', 'self_service': True})
        self.assertFalse(response.json['job']['self_service'])
        jid = response.json['job_id']
        self.store.set_admin_password_hash(generate_password_hash('changed', method='pbkdf2:sha256:1000'))
        self.assertEqual(self.client.get('/api/jobs/' + jid).status_code, 401)

    def test_auto_auth_is_queued_and_never_a_direct_open_request(self):
        response = self.post('/api/auth/start', {'intent': 'AUTO'})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.worker.calls[0][0], 'AUTH_AUTO')

    def test_admin_menu_requires_password_again_after_previous_login(self):
        self.assertEqual(self.client.get('/admin/panel').status_code, 302)
        self.login()
        self.assertEqual(self.client.get('/admin/panel').status_code, 200)

        response = self.client.get('/admin')
        self.assertIn(b'id="admin-login-form"', response.data)
        self.assertEqual(self.client.get('/admin/panel').status_code, 302)
        self.assertEqual(self.client.get('/api/admin/users').status_code, 401)
        self.login()
        self.assertEqual(self.client.get('/admin/panel').status_code, 200)

    def test_motor_and_delete_require_admin_csrf_and_keep_jobs_private(self):
        for path, data in [('/api/admin/motor', {'command':'OPEN'}), ('/api/admin/users/1/delete', {})]:
            self.assertEqual(self.client.post(path,json=data).status_code,403)
            self.assertEqual(self.post(path,data).status_code,401)
        self.login()
        for command in ('OPEN','CLOSE'):
            response=self.post('/api/admin/motor',{'command':command})
            self.assertEqual(response.status_code,202)
            jid=response.json['job_id']
            self.assertEqual(self.app.test_client().get('/api/jobs/'+jid).status_code,404)
        for command in ([],None,'UNLOCK',90):
            self.assertEqual(self.post('/api/admin/motor',{'command':command}).status_code,400)
        result=self.post('/api/admin/users/2/delete',{})
        self.assertEqual(result.status_code,202)
        self.assertEqual(result.json['job']['target_user_id'],2)
        self.client.get('/')
        self.assertEqual(self.post('/api/admin/motor',{'command':'OPEN'}).status_code,401)

    def test_admin_screen_has_no_logout_or_event_table(self):
        self.login()
        page=self.client.get('/admin/panel')
        self.assertIn(b'id="manual-open-button"',page.data)
        self.assertNotIn(b'id="logout-button"',page.data)
        self.assertNotIn(b'id="events-body"',page.data)


if __name__ == "__main__":
    unittest.main()
