"""Flask 는 실제 하드웨어 단일 작업자에게 작업을 예약합니다."""
import argparse
from datetime import timedelta
from functools import wraps
import getpass
from pathlib import Path
import re
import secrets
from threading import Lock
import time
from urllib.parse import urlsplit

from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash


def create_app(worker, storage, *, secret_key=None):
    app = Flask(__name__)
    app.config.update(SECRET_KEY=secret_key or storage.session_secret(),
        SESSION_COOKIE_NAME="locker_session", SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_SECURE=False,
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
        MAX_CONTENT_LENGTH=8192, MAX_FORM_MEMORY_SIZE=8192, DEBUG=False)
    failures, failure_lock = {}, Lock()

    def is_admin():
        return bool(storage.admin_password_hash() and session.get("admin") is True
                    and session.get("admin_revision") == storage.admin_revision())

    def require_admin(view):
        @wraps(view)
        def guarded(*args, **kwargs):
            if not is_admin():
                if request.path.startswith("/api/"):
                    abort(401, description="관리자 로그인이 필요합니다.")
                return redirect(url_for("admin_page"))
            return view(*args, **kwargs)
        return guarded

    @app.before_request
    def session_and_csrf():
        session.setdefault("client_id", secrets.token_urlsafe(24))
        session.setdefault("csrf_token", secrets.token_urlsafe(32))
        session.permanent = True
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            token = request.headers.get("X-CSRF-Token", "")
            if not token or not token.isascii() or not secrets.compare_digest(token, session["csrf_token"]):
                abort(403, description="요청 확인 토큰이 없거나 만료되었습니다. 페이지를 새로 고쳐 주세요.")
            origin = request.headers.get("Origin")
            if origin:
                try:
                    source, target = urlsplit(origin), urlsplit(request.host_url)
                except ValueError:
                    abort(403, description="요청의 출처 형식이 올바르지 않습니다.")
                if source.scheme != target.scheme or source.netloc != target.netloc:
                    abort(403, description="다른 사이트에서 보낸 요청을 허용하지 않습니다.")

    def body():
        if not request.is_json:
            abort(415, description="JSON 요청이 필요합니다.")
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            abort(400, description="요청 내용을 확인해 주세요.")
        return data

    def request_id(data):
        value = data.get("request_id")
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", value)):
            abort(400, description="요청 번호 형식이 올바르지 않습니다.")
        return value

    def queue(call):
        try:
            job = call()
        except Exception as error:
            status = getattr(error, "status", None)
            if isinstance(status, int) and 400 <= status < 600:
                abort(status, description=str(error))
            if isinstance(error, ValueError):
                abort(400, description=str(error))
            raise
        return jsonify(job=job, job_id=job["id"]), 202

    def own_job(job_id):
        job = worker.get_job(job_id, requester=session["client_id"])
        if job is None:
            abort(404, description="이 브라우저의 작업이 없거나 작업 보관 시간이 지났습니다.")
        admin_job = str(job.get("kind", "")).startswith("ADMIN_") or job.get("kind") in {"RECOVER", "CONFIRM_ENROLL"} or (
            job.get("kind") == "ENROLL" and job.get("self_service") is not True)
        if admin_job and not is_admin():
            abort(401, description="관리자 로그인이 필요합니다.")
        return job

    @app.get("/")
    def index():
        session.pop("admin", None)
        session.pop("admin_revision", None)
        return render_template("index.html", page="main", is_admin=is_admin())

    @app.get("/authenticate")
    def authenticate_page():
        return render_template("authenticate.html", page="authenticate", is_admin=is_admin())

    @app.get("/admin")
    def admin_page():
        # 관리자 메뉴로 진입할 때는 이전 로그인 상태를 재사용하지 않습니다.
        session.pop("admin", None)
        session.pop("admin_revision", None)
        return render_template("admin.html", page="admin", is_admin=False,
                               admin_configured=bool(storage.admin_password_hash()))

    @app.get("/admin/panel")
    @require_admin
    def admin_panel():
        return render_template("admin.html", page="admin", is_admin=True,
                               admin_configured=True)

    @app.get("/admin/enroll")
    @require_admin
    def enroll_page():
        return render_template("enroll.html", page="enroll", is_admin=True, self_service=False)

    @app.get("/enroll")
    def self_enroll_page():
        return render_template("enroll.html", page="enroll", is_admin=is_admin(), self_service=True)

    @app.get("/api/session")
    def session_info():
        return jsonify(csrf_token=session["csrf_token"], is_admin=is_admin(),
                       admin_configured=bool(storage.admin_password_hash()))

    @app.get("/api/status")
    def status():
        snapshot = worker.snapshot()
        if not is_admin():
            # 현재 이용자 표시는 공개 화면 요구사항이며, 관리자 등록 목록/작업 상세는 보호합니다.
            snapshot["pending_enrollment_count"] = len(snapshot.pop("pending_enrollments", []))
            active = snapshot.get("active_job")
            if isinstance(active, dict):
                snapshot["active_job"] = {key: active.get(key) for key in ("kind", "status", "stage")}
        return jsonify(snapshot)

    @app.post("/api/auth/start")
    def auth_start():
        data = body()
        intent = data.get("intent")
        if not isinstance(intent, str) or intent not in {"USE", "PICKUP", "AUTO"}:
            abort(400, description="지문 인식(AUTO), 사용(USE), 수령(PICKUP) 중 선택해 주세요.")
        rid = request_id(data)
        return queue(lambda: worker.submit_auth(intent, requester=session["client_id"], request_id=rid))

    @app.get("/api/jobs/<job_id>")
    def job_status(job_id):
        return jsonify(job=own_job(job_id))

    @app.post("/api/jobs/<job_id>/cancel")
    def job_cancel(job_id):
        body()
        own_job(job_id)
        return queue(lambda: worker.submit_cancel(job_id, requester=session["client_id"]))

    @app.post("/api/admin/login")
    def admin_login():
        data = body()
        password = data.get("password")
        if not isinstance(password, str) or not 1 <= len(password) <= 128:
            abort(400, description="비밀번호를 입력해 주세요.")
        password_hash = storage.admin_password_hash()
        if not password_hash:
            abort(503, description="Pi 터미널에서 --set-admin-password로 관리자 비밀번호를 먼저 설정해 주세요.")
        address, now = request.remote_addr or "local", time.monotonic()
        with failure_lock:
            history = [stamp for stamp in failures.get(address, []) if now - stamp < 60]
            if len(history) >= 5:
                abort(429, description="로그인 실패가 반복되었습니다. 1분 후 다시 시도해 주세요.")
        if not check_password_hash(password_hash, password):
            with failure_lock:
                if len(failures) >= 1024:
                    failures.clear()
                failures[address] = history + [now]
            abort(401, description="관리자 비밀번호가 맞지 않습니다.")
        with failure_lock:
            failures.pop(address, None)
        session.clear()
        session.update(client_id=secrets.token_urlsafe(24), csrf_token=secrets.token_urlsafe(32),
                       admin=True, admin_revision=storage.admin_revision())
        session.permanent = True
        return jsonify(ok=True)

    @app.post("/api/admin/logout")
    @require_admin
    def admin_logout():
        body()
        session.clear()
        return jsonify(ok=True)

    @app.get("/api/admin/users")
    @require_admin
    def admin_users():
        return jsonify(users=storage.list_users(), pending_deletions=storage.pending_sensor_deletions())

    @app.get("/api/admin/events")
    @app.get("/api/events")
    @require_admin
    def admin_events():
        return jsonify(events=storage.list_events(limit=100), log_error=worker.event_snapshot().get("log_error"))

    @app.post("/api/admin/enroll")
    @require_admin
    def admin_enroll():
        return enroll_request(self_service=False)

    @app.post("/api/enroll/start")
    def self_enroll():
        return enroll_request(self_service=True)

    def enroll_request(*, self_service):
        data = body()
        name = data.get("name")
        if not isinstance(name, str):
            abort(400, description="이름 또는 아이디를 입력해 주세요.")
        name = name.strip()
        if not 1 <= len(name) <= 40 or any(ord(char) < 32 for char in name):
            abort(400, description="이름은 제어 문자 없이 1~40자로 입력해 주세요.")
        rid = request_id(data)
        return queue(lambda: worker.submit_enroll(name, requester=session["client_id"],
                                                 request_id=rid, self_service=self_service))

    @app.post("/api/admin/recover")
    @require_admin
    def admin_recover():
        data = body()
        rid = request_id(data)
        return queue(lambda: worker.submit_recover(requester=session["client_id"], request_id=rid))

    @app.post("/api/admin/motor")
    @require_admin
    def admin_motor():
        data = body()
        command = data.get('command')
        if not isinstance(command, str) or command not in {'OPEN', 'CLOSE'}:
            abort(400, description='OPEN 또는 CLOSE 명령을 선택해 주세요.')
        rid = request_id(data)
        return queue(lambda: worker.submit_manual_motor(command, requester=session['client_id'], request_id=rid))

    @app.post("/api/admin/users/<int:fingerprint_id>/delete")
    @require_admin
    def admin_delete_user(fingerprint_id):
        data = body()
        rid = request_id(data)
        return queue(lambda: worker.submit_delete_user(fingerprint_id, requester=session['client_id'], request_id=rid))

    @app.post("/api/admin/users/<int:fingerprint_id>/confirm")
    @require_admin
    def confirm_enrollment(fingerprint_id):
        data = body()
        if not 1 <= fingerprint_id <= 65535:
            abort(400, description="지문 ID 범위를 확인해 주세요.")
        rid = request_id(data)
        return queue(lambda: worker.submit_confirm_enrollment(fingerprint_id,
                          requester=session["client_id"], request_id=rid))

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.path.startswith("/api/"):
            return jsonify(error=error.description), error.code
        return error

    @app.after_request
    def response_headers(response):
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"})
        return response

    return app


def main():
    parser = argparse.ArgumentParser(description="스마트 보관함: 실제 하드웨어 + Flask")
    parser.add_argument("--hardware", action="store_true", help="호환 옵션: 실제 하드웨어가 기본값입니다.")
    parser.add_argument("--host", default="0.0.0.0", help="기본값: 같은 네트워크에서 접속 허용. Pi 내부 전용은 127.0.0.1")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).parent / "data")
    parser.add_argument("--set-admin-password", action="store_true")
    parser.add_argument("--servo-open-test", action="store_true",
                        help="진단용: 열림 PWM을 5초 유지 후 해제 (닫기는 기존 1초)")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port는 1~65535입니다.")
    from storage import Storage
    storage = Storage(args.data_dir / "locker.sqlite3")
    if args.set_admin_password:
        password = getpass.getpass("새 관리자 비밀번호 (8~128자): ")
        confirmation = getpass.getpass("비밀번호 다시 입력: ")
        if not 8 <= len(password) <= 128 or password != confirmation:
            parser.error("비밀번호 길이가 맞지 않거나 두 입력이 일치하지 않습니다.")
        storage.set_admin_password_hash(generate_password_hash(password))
        print("관리자 비밀번호 해시를 저장했습니다. 평문 비밀번호는 저장하지 않습니다.")
        return
    from config import Config
    from controller import LockerWorker
    from hardware import PiHardware
    from waitress import create_server
    config = Config(servo_hold_open=not args.servo_open_test,
                    servo_open_test_seconds=5.0 if args.servo_open_test else None)
    worker = LockerWorker(lambda: PiHardware(config), config, storage, mode="HARDWARE")
    app = create_app(worker, storage)
    # 포트 확보에 실패한 두 번째 실행은 UART/GPIO를 준비하지 않습니다.
    try:
        server = create_server(app, host=args.host, port=args.port, threads=4)
    except OSError as error:
        parser.exit(2, f"서버 주소를 열 수 없습니다 ({args.host}:{args.port}): {error}\n"
                    "이미 실행 중인 서버가 있는지 확인하세요. 하드웨어 작업자는 시작하지 않았습니다.\n")
    try:
        worker.start()
        if args.servo_open_test:
            print("서보 비교 시험: 열림 신호 5초 후 해제, 닫힘 신호 1초 후 해제", flush=True)
        else:
            print("서보: 열린 동안 신호 유지, 닫힘 명령 1초 후 해제", flush=True)
        print(f"실제 하드웨어 모드 · 수신 주소 {args.host}:{args.port}", flush=True)
        if args.host == '0.0.0.0':
            print(f"Pi 브라우저: http://127.0.0.1:{args.port} · 다른 컴퓨터: http://Pi의LAN주소:{args.port}", flush=True)
            print("Pi LAN 주소는 별도 터미널에서 hostname -I로 확인하세요.", flush=True)
        else:
            print(f"접속: http://{args.host}:{args.port}", flush=True)
        print("GPIO를 사용하는 기존 프로그램을 종료한 뒤 실행하세요. 종료: Ctrl+C", flush=True)
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        worker.stop()
        server.close()


if __name__ == "__main__":
    main()
