"""GPIO 없이 상태 전이와 측정 유효성의 안전 조건을 검증합니다."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config
from controller import LockerWorker, SubmissionError
import hardware as hardware_module
from hardware import DistanceWindow, iso_now
from storage import Storage


class FakeHardware:
    """AS608/GPIO 계약만 흉내 냅니다. 실제 모듈 import나 백그라운드 스레드는 없습니다."""
    def __init__(self, slots=(1, 2), pressed=False):
        self.slots = set(slots)
        self.pressed = pressed
        self.events = []
        self.distance_cm = 45.0
        self.distance_sequence = 0
        self.distance_age = 0.0
        self.finger = {"result": "NO_FINGER"}
        self.capture_status = "NO_FINGER"
        self.found_id = None
        self.commands = []
        self.calls = []
        self.indications = []
        self.template_slots = []
        self.stored_ids = []
        self.create_count = 0
        self.create_quality_error = False
        self.before_open = None
        self.before_identify = None
        self.open_error = False
        self.store_ack_lost = False
        self.closed = False

    def fingerprint_capacity(self):
        self.calls.append("capacity")
        return 32

    def fingerprint_slots(self):
        self.calls.append("inventory")
        return self.slots.copy()

    def read_distance(self):
        self.calls.append("distance")
        self.distance_sequence += 1
        return {"sequence": self.distance_sequence, "cm": self.distance_cm,
                "at": iso_now() if self.distance_cm is not None else None,
                "age_seconds": self.distance_age}

    def reset_distance(self):
        self.calls.append("reset_distance")
        self.distance_cm = None
        self.distance_sequence += 1

    def button_pressed(self):
        return self.pressed

    def button_events(self):
        events, self.events = self.events, []
        return events

    def press(self):
        self.pressed = True
        self.events.append("PRESS")

    def release(self):
        self.pressed = False
        self.events.append("RELEASE")

    def poll_fingerprint(self, identify=True):
        self.calls.append(("finger", identify))
        if identify and self.before_identify is not None:
            callback, self.before_identify = self.before_identify, None
            callback()
        if self.finger["result"] == "SUCCESS" and not identify:
            return {"result": "PRESENT"}
        return self.finger.copy()

    def capture_image(self):
        self.calls.append("capture")
        return self.capture_status

    def image_to_template(self, slot):
        self.template_slots.append(slot)

    def find_template(self, slot=1):
        self.calls.append(("find", slot))
        return self.found_id

    def create_model(self):
        self.create_count += 1
        if self.create_quality_error:
            raise hardware_module.FingerprintQualityError("두 지문이 일치하지 않습니다.")

    def store_model(self, fingerprint_id):
        if fingerprint_id in self.slots:
            raise hardware_module.HardwareError("기존 지문을 덮어쓰려고 했습니다.")
        self.stored_ids.append(fingerprint_id)
        self.slots.add(fingerprint_id)
        if self.store_ack_lost:
            raise hardware_module.HardwareError("센서에는 저장됐지만 ACK가 유실됐습니다.")

    def delete_model(self, fingerprint_id):
        self.calls.append(('delete',fingerprint_id))
        self.slots.discard(fingerprint_id)

    def move_servo(self, command):
        if command == "OPEN" and self.before_open is not None:
            self.before_open()
        self.commands.append(command)
        if command == "OPEN" and self.open_error:
            raise hardware_module.HardwareError("열기 명령 응답 유실")

    def set_indication(self, event):
        self.indications.append(event)

    def close(self):
        self.closed = True


class ControllerFixture(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database_path = Path(self.directory.name) / "locker.sqlite3"
        self.storage = Storage(self.database_path)
        self.config = replace(Config(), stable_seconds=0.0, servo_move_seconds=0.0)
        self.now = 100.0
        self.hardware = FakeHardware()
        self.worker = self.make_worker(self.hardware)

    def make_worker(self, hardware):
        return LockerWorker(lambda: hardware, self.config, self.storage, mode="HARDWARE")

    def initialize(self):
        with patch("controller.time.monotonic", return_value=self.now):
            self.worker.initialize()

    def tick(self, count=1, advance=0.1):
        for _ in range(count):
            self.now += advance
            with patch("controller.time.monotonic", return_value=self.now):
                self.worker.step(now=self.now)

    def settle_distance(self, cm):
        self.hardware.distance_cm = cm
        self.hardware.distance_age = 0.0
        self.tick(3)

    def close_with_button(self, cm):
        self.hardware.release()
        self.tick()
        self.hardware.press()
        self.tick()
        self.hardware.release()
        self.settle_distance(cm)

    def ready_empty(self):
        self.initialize()
        self.close_with_button(45.0)

    def seed_occupied(self, user_id=1):
        self.storage.import_sensor_users({user_id})
        self.storage.commit_locker(
            "TEST_OCCUPIED", "시험 시작 전 보관 상태", user_id,
            owner_id=user_id, occupancy="OCCUPIED", operation=None, servo_command="CLOSE")
        self.hardware.distance_cm = 18.0
        self.initialize()
        self.close_with_button(18.0)

    def auth(self, intent, user_id):
        with patch("controller.time.monotonic", return_value=self.now):
            job = self.worker.submit_auth(intent, requester="test-admin")
        self.hardware.finger = {"result": "NO_FINGER"}
        self.tick(3)
        self.hardware.finger = {"result": "SUCCESS", "user_id": user_id}
        self.tick(3)
        return job

    def finish_enrollment(self, name="새 사용자"):
        with patch("controller.time.monotonic", return_value=self.now):
            job = self.worker.submit_enroll(name, requester="test-admin")
        self.hardware.capture_status = "NO_FINGER"
        self.tick(3)
        self.hardware.capture_status = "CAPTURED"
        self.tick()
        self.hardware.capture_status = "NO_FINGER"
        self.tick(2)
        self.hardware.capture_status = "CAPTURED"
        self.tick(3)
        return job


class ControllerSafetyTests(ControllerFixture):
    def test_initialize_never_moves_the_servo_or_reuses_old_button_events(self):
        self.hardware.events = ["PRESS", "RELEASE"]
        self.initialize()
        self.tick(3)
        self.assertEqual(self.hardware.commands, [])
        self.assertEqual(self.worker.state["phase"], "INIT")
        self.assertEqual(self.worker.state["servo_command"], "UNKNOWN")

    def test_button_held_at_start_must_be_released_and_pressed_again(self):
        self.hardware.pressed = True
        self.initialize()
        self.hardware.events.append("PRESS")
        self.tick(2)
        self.assertEqual(self.hardware.commands, [])
        self.hardware.release()
        self.tick()
        self.hardware.press()
        self.tick()
        self.assertEqual(self.hardware.commands, ["CLOSE"])

    def test_concurrent_requests_accept_one_without_touching_hardware(self):
        self.ready_empty()
        calls_before = self.hardware.calls.copy()
        commands_before = self.hardware.commands.copy()

        def submit(index):
            try:
                return self.worker.submit_auth("USE", requester=f"client-{index}")["id"]
            except SubmissionError as error:
                self.assertEqual(error.status, 409)
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            accepted = list(pool.map(submit, range(8)))
        self.assertEqual(sum(job_id is not None for job_id in accepted), 1)
        self.assertEqual(self.hardware.calls, calls_before)
        self.assertEqual(self.hardware.commands, commands_before)

    def test_repeated_request_id_returns_the_same_job(self):
        self.ready_empty()
        first = self.worker.submit_auth("USE", requester="client", request_id="same-request")
        retry = self.worker.submit_auth("USE", requester="client", request_id="same-request")
        self.assertEqual(first["id"], retry["id"])
        self.assertEqual(len(self.worker.jobs), 1)

    def test_owner_is_persisted_before_open_and_deposit_survives_restart(self):
        self.ready_empty()

        def check_owner_before_open():
            durable = Storage(self.database_path).get_locker()
            self.assertEqual(durable["owner_id"], 1)
            self.assertEqual(durable["operation"], "USE")

        self.hardware.before_open = check_owner_before_open
        job = self.auth("USE", 1)
        self.assertEqual(self.hardware.commands.count("OPEN"), 1)
        self.hardware.finger = {"result": "NO_FINGER"}
        self.close_with_button(18.0)
        self.assertEqual(self.worker.get_job(job["id"])["status"], "SUCCEEDED")
        persisted = Storage(self.database_path).get_locker()
        self.assertEqual(persisted["owner_id"], 1)
        self.assertEqual(persisted["occupancy"], "OCCUPIED")
        self.assertIsNone(persisted["operation"])

    def test_failed_owner_transaction_prevents_open(self):
        self.ready_empty()
        real_commit = self.storage.commit_locker

        def fail_reservation(event, message, user_id=None, **values):
            if values.get("operation") == "USE" and values.get("owner_id") is not None:
                raise OSError("시험 DB 저장 실패")
            return real_commit(event, message, user_id, **values)

        with patch.object(self.storage, "commit_locker", side_effect=fail_reservation):
            with self.assertRaises(OSError):
                self.auth("USE", 1)
        self.assertNotIn("OPEN", self.hardware.commands)
        self.assertIsNone(Storage(self.database_path).get_locker()["owner_id"])

    def test_open_failure_preserves_the_durable_reservation(self):
        self.ready_empty()
        self.hardware.open_error = True
        with self.assertRaises(hardware_module.HardwareError):
            self.auth("USE", 1)
        persisted = Storage(self.database_path).get_locker()
        self.assertEqual(persisted["owner_id"], 1)
        self.assertEqual(persisted["operation"], "USE")
        self.assertEqual(self.hardware.commands.count("CLOSE"), 1)  # 초기 확인의 CLOSE만 존재

    def test_other_users_cannot_pick_up_the_current_owners_item(self):
        self.seed_occupied(1)
        job = self.auth("PICKUP", 2)
        self.assertNotIn("OPEN", self.hardware.commands)
        self.assertEqual(self.worker.get_job(job["id"])["status"], "FAILED")
        self.assertEqual(self.storage.get_locker()["owner_id"], 1)

    def test_empty_measurement_before_close_does_not_release_owner(self):
        self.seed_occupied(1)
        job = self.auth("PICKUP", 1)
        self.hardware.finger = {"result": "NO_FINGER"}
        self.settle_distance(45.0)
        self.assertEqual(self.storage.get_locker()["owner_id"], 1)
        self.close_with_button(45.0)
        self.assertIsNone(self.storage.get_locker()["owner_id"])
        self.assertEqual(self.worker.get_job(job["id"])["status"], "SUCCEEDED")
        self.assertTrue(any(row["event"] == "PICKUP" for row in self.storage.list_events()))

    def test_item_left_inside_after_pickup_keeps_the_owner(self):
        self.seed_occupied(1)
        self.auth("PICKUP", 1)
        self.hardware.finger = {"result": "NO_FINGER"}
        self.close_with_button(18.0)
        persisted = self.storage.get_locker()
        self.assertEqual(persisted["owner_id"], 1)
        self.assertEqual(persisted["occupancy"], "OCCUPIED")
        self.assertEqual(persisted["last_outcome"], "ITEM_REMAINS")

    def test_unknown_distance_after_close_never_releases_the_owner(self):
        self.seed_occupied(1)
        job = self.auth("PICKUP", 1)
        self.hardware.finger = {"result": "NO_FINGER"}
        self.close_with_button(None)
        self.tick(advance=self.config.verify_timeout_seconds + 1)
        self.assertEqual(self.storage.get_locker()["owner_id"], 1)
        self.assertEqual(self.worker.get_job(job["id"])["status"], "FAILED")
        self.assertEqual(self.worker.state["phase"], "ERROR")

    def test_restart_empty_reading_cannot_clear_an_occupied_owner(self):
        self.storage.import_sensor_users({1})
        self.storage.commit_locker(
            "TEST_OCCUPIED", "재시작 전 보관 상태", 1,
            owner_id=1, occupancy="OCCUPIED", operation=None, servo_command="CLOSE")
        self.worker = self.make_worker(self.hardware)
        self.initialize()
        self.assertEqual(self.hardware.commands, [])
        self.close_with_button(45.0)
        self.assertEqual(self.storage.get_locker()["owner_id"], 1)
        self.assertEqual(self.worker.state["phase"], "ERROR")
        with patch("controller.time.monotonic", return_value=self.now):
            self.assertTrue(self.worker.snapshot()["can_pickup"])

    def test_distance_lost_during_uart_authentication_blocks_open(self):
        self.ready_empty()
        self.hardware.before_identify = lambda: setattr(self.hardware, "distance_cm", None)
        job = self.auth("USE", 1)
        self.assertNotIn("OPEN", self.hardware.commands)
        self.assertIsNone(self.storage.get_locker()["owner_id"])
        self.assertEqual(self.worker.get_job(job["id"])["status"], "FAILED")

    def test_held_finger_is_not_reused_for_a_new_request(self):
        self.ready_empty()
        self.hardware.capture_status = "CAPTURED"
        self.hardware.finger = {"result": "SUCCESS", "user_id": 1}
        self.worker.submit_auth("USE", requester="test-admin")
        self.tick(5)
        self.assertNotIn("OPEN", self.hardware.commands)
        self.hardware.capture_status = "NO_FINGER"
        self.tick()
        self.hardware.capture_status = "CAPTURED"
        self.tick(4)
        self.assertEqual(self.hardware.commands.count("OPEN"), 1)

    def test_auth_timeout_never_moves_the_servo(self):
        self.ready_empty()
        job = self.worker.submit_auth("USE", requester="test-admin")
        self.tick()
        self.tick(advance=self.config.auth_timeout_seconds + 1)
        self.assertEqual(self.worker.get_job(job["id"])["status"], "FAILED")
        self.assertNotIn("OPEN", self.hardware.commands)

    def test_stop_flag_prevents_a_queued_request_from_actuating(self):
        self.ready_empty()
        self.worker.submit_auth("USE", requester="test-admin")
        self.worker.stop_event.set()
        self.hardware.finger = {"result": "SUCCESS", "user_id": 1}
        self.tick(4)
        self.assertNotIn("OPEN", self.hardware.commands)

    def test_cancellation_before_authentication_does_not_open(self):
        self.ready_empty()
        job = self.worker.submit_auth("USE", requester="test-admin")
        self.worker.submit_cancel(job["id"], requester="test-admin")
        self.tick(3)
        self.assertEqual(self.worker.get_job(job["id"])["status"], "CANCELLED")
        self.assertNotIn("OPEN", self.hardware.commands)

    def test_cancellation_after_open_cannot_release_owner(self):
        self.ready_empty()
        job = self.auth("USE", 1)
        with self.assertRaises(SubmissionError):
            self.worker.submit_cancel(job["id"], requester="test-admin")
        self.assertEqual(self.storage.get_locker()["owner_id"], 1)
        self.assertEqual(self.worker.get_job(job["id"])["status"], "RUNNING")

    def test_job_details_and_cancellation_belong_to_the_requesting_session(self):
        self.ready_empty()
        job = self.worker.submit_auth("USE", requester="one-session")
        self.assertIsNone(self.worker.get_job(job["id"], requester="another-session"))
        with self.assertRaises(SubmissionError) as failure:
            self.worker.submit_cancel(job["id"], requester="another-session")
        self.assertEqual(failure.exception.status, 404)

    def test_quality_error_requires_removal_before_retrying_authentication(self):
        self.ready_empty()
        job = self.worker.submit_auth("USE", requester="test-admin")
        self.tick(2)
        self.hardware.finger = {"result": "QUALITY_ERROR"}
        self.tick()
        self.assertNotIn("OPEN", self.hardware.commands)
        self.assertEqual(self.worker.get_job(job["id"])["stage"], "RETRY_REMOVE")
        self.hardware.capture_status = "CAPTURED"
        self.hardware.finger = {"result": "SUCCESS", "user_id": 1}
        self.tick(3)
        self.assertNotIn("OPEN", self.hardware.commands)
        self.hardware.capture_status = "NO_FINGER"
        self.tick()
        self.tick()
        self.assertEqual(self.hardware.commands.count("OPEN"), 1)

    def test_open_error_discards_old_buttons_but_accepts_a_new_close_confirmation(self):
        self.ready_empty()
        self.hardware.open_error = True

        def old_button_during_open():
            self.hardware.events.extend(("PRESS", "RELEASE"))
            self.hardware.pressed = False

        self.hardware.before_open = old_button_during_open
        with self.assertRaises(hardware_module.HardwareError):
            self.auth("USE", 1)
        # 공개 step은 예외를 넘깁니다. 실제 run 루프와 동일하게 실패를 확정합니다.
        self.worker._finish("FAILED", "열기 응답 유실")
        self.worker._error("열기 응답 유실")
        self.tick(2)
        self.assertEqual(self.hardware.commands.count("CLOSE"), 1)
        self.assertEqual(self.storage.get_locker()["owner_id"], 1)
        self.hardware.open_error = False
        self.hardware.finger = {"result": "NO_FINGER"}
        self.close_with_button(18.0)
        self.assertEqual(self.hardware.commands.count("CLOSE"), 2)
        self.assertEqual(self.storage.get_locker()["owner_id"], 1)


class EnrollmentTests(ControllerFixture):
    def test_two_captures_use_slots_one_and_two_and_skip_occupied_ids(self):
        self.ready_empty()
        job = self.finish_enrollment()
        result = self.worker.get_job(job["id"])
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual(self.hardware.template_slots, [1, 2])
        self.assertEqual(self.hardware.create_count, 1)
        self.assertEqual(len(self.hardware.stored_ids), 1)
        fingerprint_id = self.hardware.stored_ids[0]
        self.assertNotIn(fingerprint_id, {0, 1, 2})
        self.assertEqual(self.storage.get_user(fingerprint_id)["status"], "ACTIVE")

    def test_ack_lost_reservation_survives_reconciliation_and_restart(self):
        self.ready_empty()
        self.hardware.store_ack_lost = True
        with self.assertRaises(hardware_module.HardwareError):
            self.finish_enrollment("불명확 등록")
        fingerprint_id = self.hardware.stored_ids[0]
        self.assertEqual(self.storage.get_user(fingerprint_id)["status"], "PENDING")
        restarted_storage = Storage(self.database_path)
        restarted_storage.import_sensor_users(self.hardware.slots)
        self.assertEqual(restarted_storage.get_user(fingerprint_id)["status"], "PENDING")
        self.assertEqual(len(self.hardware.stored_ids), 1)

    def test_existing_fingerprint_is_not_overwritten_or_duplicated(self):
        self.ready_empty()
        original = self.storage.get_user(1)
        self.hardware.found_id = 1
        job = self.finish_enrollment("다른 이름")
        self.assertEqual(self.worker.get_job(job["id"])["status"], "FAILED")
        self.assertEqual(self.hardware.stored_ids, [])
        self.assertEqual(self.storage.get_user(1), original)

    def test_enrollment_timeout_does_not_store_a_partial_fingerprint(self):
        self.ready_empty()
        job = self.worker.submit_enroll("시간 초과", requester="test-admin")
        self.tick()
        self.tick(advance=self.config.enroll_step_timeout_seconds + 1)
        self.assertEqual(self.worker.get_job(job["id"])["status"], "FAILED")
        self.assertEqual(self.hardware.stored_ids, [])
        self.assertEqual(self.hardware.create_count, 0)

    def test_pending_fingerprint_requires_explicit_admin_confirmation(self):
        self.ready_empty()
        self.storage.reserve_user(12, "응답 유실 예약")
        self.hardware.slots.add(12)
        self.storage.import_sensor_users(self.hardware.slots)
        self.assertEqual(self.storage.get_user(12)["status"], "PENDING")
        job = self.worker.submit_confirm_enrollment(12, requester="test-admin")
        self.tick()
        self.assertEqual(self.worker.get_job(job["id"])["status"], "SUCCEEDED")
        self.assertEqual(self.storage.get_user(12)["status"], "ACTIVE")
        self.assertNotIn("OPEN", self.hardware.commands)

    def test_confirmation_of_missing_sensor_slot_does_not_activate_it(self):
        self.ready_empty()
        self.storage.reserve_user(12, "센서에 없는 예약")
        job = self.worker.submit_confirm_enrollment(12, requester="test-admin")
        self.tick()
        self.assertEqual(self.worker.get_job(job["id"])["status"], "FAILED")
        self.assertEqual(self.storage.get_user(12)["status"], "PENDING")

    def test_keeping_the_first_finger_on_the_sensor_cannot_skip_the_second_capture(self):
        self.ready_empty()
        job = self.worker.submit_enroll("두 번 입력", requester="test-admin")
        self.tick(2)
        self.hardware.capture_status = "CAPTURED"
        self.tick(4)
        self.assertEqual(self.hardware.template_slots, [1])
        self.assertEqual(self.hardware.stored_ids, [])
        self.hardware.capture_status = "NO_FINGER"
        self.tick()
        self.hardware.capture_status = "CAPTURED"
        self.tick(2)
        self.assertEqual(self.worker.get_job(job["id"])["status"], "SUCCEEDED")
        self.assertEqual(self.hardware.template_slots, [1, 2])

    def test_mismatched_second_capture_is_not_saved(self):
        self.ready_empty()
        self.hardware.create_quality_error = True
        job = self.finish_enrollment("서로 다른 지문")
        self.assertEqual(self.worker.get_job(job["id"])["status"], "FAILED")
        self.assertEqual(self.hardware.stored_ids, [])
        self.assertEqual(self.hardware.template_slots, [1, 2])

    def test_pending_database_slot_is_skipped_even_if_sensor_slot_is_empty(self):
        self.ready_empty()
        self.storage.reserve_user(3, "이전 불명확 등록")
        job = self.finish_enrollment("새 등록")
        self.assertEqual(self.worker.get_job(job["id"])["status"], "SUCCEEDED")
        self.assertNotIn(3, self.hardware.stored_ids)
        self.assertEqual(self.storage.get_user(3)["status"], "PENDING")

    def test_no_free_sensor_slot_does_not_overwrite_existing_templates(self):
        self.hardware.slots = set(range(1, 32))
        self.ready_empty()
        job = self.finish_enrollment("저장 공간 없음")
        self.assertEqual(self.worker.get_job(job["id"])["status"], "FAILED")
        self.assertEqual(self.hardware.stored_ids, [])
        self.assertEqual(self.hardware.slots, set(range(1, 32)))


class ManualAdminTests(ControllerFixture):
    def test_manual_open_from_initial_wait_and_close_require_new_measurement(self):
        self.initialize()
        opened = self.worker.submit_manual_motor('OPEN',requester='admin',request_id='manual-open-id')
        self.tick()
        self.assertEqual(self.worker.state['phase'],'MANUAL_OPEN')
        self.assertEqual(self.hardware.commands,['OPEN'])
        self.assertIsNone(self.storage.get_locker()['owner_id'])
        self.assertIsNone(self.storage.get_locker()['operation'])
        repeated=self.worker.submit_manual_motor('OPEN',requester='admin',request_id='manual-open-id')
        self.assertEqual(repeated['id'],opened['id'])
        closed=self.worker.submit_manual_motor('CLOSE',requester='admin')
        self.tick()
        self.assertEqual(self.worker.state['phase'],'VERIFYING')
        self.assertIsNone(self.hardware.distance_cm)
        self.settle_distance(45.0)
        self.assertEqual(self.worker.get_job(closed['id'])['status'],'SUCCEEDED')
        self.assertEqual(self.worker.state['phase'],'IDLE')
        self.assertEqual(self.hardware.commands,['OPEN','CLOSE'])

    def test_manual_open_and_empty_close_cannot_release_existing_owner(self):
        self.seed_occupied(1)
        self.worker.submit_manual_motor('OPEN',requester='admin')
        self.tick()
        self.worker.submit_manual_motor('CLOSE',requester='admin')
        self.tick()
        self.settle_distance(45.0)
        self.assertEqual(self.storage.get_locker()['owner_id'],1)
        self.assertEqual(self.worker.state['phase'],'ERROR')

    def test_manual_close_unknown_distance_preserves_owner(self):
        self.seed_occupied(1)
        self.worker.submit_manual_motor('OPEN',requester='admin')
        self.tick()
        self.worker.submit_manual_motor('CLOSE',requester='admin')
        self.tick()
        self.tick(advance=self.config.verify_timeout_seconds+1)
        self.assertEqual(self.storage.get_locker()['owner_id'],1)
        self.assertEqual(self.worker.state['phase'],'ERROR')

    def test_manual_open_accepts_physical_switch_close(self):
        self.initialize()
        self.worker.submit_manual_motor('OPEN',requester='admin')
        self.tick()
        self.close_with_button(45.0)
        self.assertEqual(self.hardware.commands,['OPEN','CLOSE'])
        self.assertEqual(self.worker.state['phase'],'IDLE')

    def test_current_owner_cannot_be_deleted_by_admin(self):
        self.seed_occupied(1)
        job=self.worker.submit_delete_user(1,requester='admin')
        self.tick()
        self.assertEqual(self.worker.get_job(job['id'])['status'],'FAILED')
        self.assertIsNotNone(self.storage.get_user(1))
        self.assertEqual(self.storage.get_locker()['owner_id'],1)
        self.assertNotIn('OPEN',self.hardware.commands)

    def test_deleted_finger_is_removed_and_cannot_authenticate_or_reuse_id(self):
        self.ready_empty()
        job=self.worker.submit_delete_user(2,requester='admin')
        self.tick()
        self.assertEqual(self.worker.get_job(job['id'])['status'],'SUCCEEDED')
        self.assertNotIn(2,self.hardware.slots)
        denied=self.auth('USE',2)
        self.assertEqual(self.worker.get_job(denied['id'])['status'],'FAILED')
        self.assertNotIn('OPEN',self.hardware.commands)
        enrolled=self.finish_enrollment()
        self.assertNotEqual(self.worker.get_job(enrolled['id'])['fingerprint_id'],2)

    def test_admin_motor_is_blocked_while_authentication_is_active(self):
        self.ready_empty()
        self.worker.submit_auth('USE')
        self.tick()
        with self.assertRaises(SubmissionError):
            self.worker.submit_manual_motor('OPEN',requester='admin')
        self.assertNotIn('OPEN',self.hardware.commands)

    def test_sensor_delete_failure_revokes_user_but_leaves_visible_retry(self):
        self.ready_empty()
        job=self.worker.submit_delete_user(2,requester='admin')
        with patch.object(self.hardware,'delete_model',side_effect=hardware_module.HardwareError('ACK lost')):
            self.tick()
        self.assertEqual(self.worker.get_job(job['id'])['status'],'FAILED')
        self.assertIsNone(self.storage.get_user(2))
        self.assertEqual(self.storage.pending_sensor_deletions()[0]['fingerprint_id'],2)
        self.storage.import_sensor_users(self.hardware.slots)
        self.assertIsNone(self.storage.get_user(2))
        retry=self.worker.submit_delete_user(2,requester='admin')
        self.tick()
        self.assertEqual(self.worker.get_job(retry['id'])['status'],'SUCCEEDED')
        self.assertNotIn(2,self.hardware.slots)
        self.assertEqual(self.storage.pending_sensor_deletions(),[])

    def test_legacy_web_only_deletion_can_finish_sensor_cleanup(self):
        self.ready_empty()
        self.storage.delete_user(2)
        self.assertIn(2,self.hardware.slots)
        job=self.worker.submit_delete_user(2,requester='admin')
        self.tick()
        self.assertEqual(self.worker.get_job(job['id'])['status'],'SUCCEEDED')
        self.assertNotIn(2,self.hardware.slots)
        self.assertEqual(self.storage.pending_sensor_deletions(),[])

    def test_owner_and_pending_guard_run_before_any_sensor_delete(self):
        self.seed_occupied(1)
        self.storage.reserve_user(7,'pending')
        for fid in (1,7,99):
            job=self.worker.submit_delete_user(fid,requester='admin')
            self.tick()
            self.assertEqual(self.worker.get_job(job['id'])['status'],'FAILED')
        self.assertFalse(any(isinstance(call,tuple) and call[0]=='delete' for call in self.hardware.calls))


class IndicatorPolicyTests(ControllerFixture):
    def test_unregistered_finger_alarms_from_third_denial_onward(self):
        self.ready_empty()
        for attempt in range(1,5):
            self.auth('USE',None)
            self.assertEqual(self.worker.denial_streak,attempt)
            self.assertEqual(self.hardware.indications.count('ALARM'),max(0,attempt-2))
        self.assertNotIn('OPEN',self.hardware.commands)

    def test_unknown_and_other_owner_denials_share_physical_device_counter(self):
        self.seed_occupied(1)
        for uid in (2,None,2):
            self.auth('PICKUP',uid)
        self.assertEqual(self.worker.denial_streak,3)
        self.assertEqual(self.hardware.indications.count('ALARM'),1)
        self.assertEqual(self.storage.get_locker()['owner_id'],1)
        self.assertNotIn('OPEN',self.hardware.commands)

    def test_success_resets_counter_without_success_beep(self):
        self.ready_empty()
        self.auth('USE',None);self.auth('USE',None)
        self.auth('USE',1)
        self.assertEqual(self.worker.denial_streak,0)
        self.close_with_button(18.0)
        self.auth('PICKUP',2)
        self.assertEqual(self.worker.denial_streak,1)
        self.assertNotIn('ALARM',self.hardware.indications)

    def test_quality_timeout_and_sensor_errors_do_not_count_as_invalid_fingers(self):
        self.ready_empty()
        self.worker.submit_auth('USE')
        self.tick(2)
        self.hardware.finger={'result':'QUALITY_ERROR'}
        self.tick()
        self.assertEqual(self.worker.denial_streak,0)
        self.hardware.finger={'result':'NO_FINGER'}
        self.tick(advance=self.config.auth_timeout_seconds+1)
        self.assertEqual(self.worker.denial_streak,0)
        self.worker.submit_auth('USE')
        self.tick()
        self.hardware.finger={'result':'SENSOR_ERROR','message':'UART test'}
        with self.assertRaises(RuntimeError):self.tick()
        self.assertEqual(self.worker.denial_streak,0)
        self.assertNotIn('ALARM',self.hardware.indications)

    def test_duplicate_request_and_snapshot_do_not_count_as_extra_attempts(self):
        self.ready_empty()
        job=self.worker.submit_auth('USE',requester='browser',request_id='same-invalid-finger')
        self.tick(2)
        self.hardware.finger={'result':'DENIED'}
        self.tick()
        for _ in range(5):
            repeated=self.worker.submit_auth('USE',requester='browser',request_id='same-invalid-finger')
            self.assertEqual(repeated['id'],job['id'])
            self.worker.snapshot()
        self.assertEqual(self.worker.denial_streak,1)

    def test_led_follows_stable_object_reading_and_turns_unknown_on_loss(self):
        self.ready_empty()
        self.assertIn('EMPTY',self.hardware.indications)
        self.settle_distance(18.0)
        self.assertIn('OCCUPIED',self.hardware.indications)
        self.settle_distance(None)
        self.assertEqual(self.hardware.indications[-1],'UNKNOWN')


class DistanceWindowTests(unittest.TestCase):
    def test_four_fresh_valid_samples_are_required(self):
        window = DistanceWindow()
        for index, cm in enumerate((11.0, 13.0, 15.0)):
            window.record(cm, now=10.0 + index * 0.1, wall="2026-10-14T00:00:00+00:00")
        self.assertIsNone(window.snapshot(1.5, now=10.4)["cm"])
        window.record(17.0, now=10.4, wall="2026-10-14T00:00:01+00:00")
        self.assertEqual(window.snapshot(1.5, now=10.5)["cm"], 14.0)

    def test_no_echo_evicts_previously_valid_distance(self):
        window = DistanceWindow()
        for index in range(7):
            window.record(18.0, now=10.0 + index * 0.05)
        self.assertEqual(window.snapshot(1.5, now=10.4)["cm"], 18.0)
        for index in range(4):
            window.record(None, now=10.4 + index * 0.05)
        self.assertIsNone(window.snapshot(1.5, now=10.7)["cm"])

    def test_expired_distance_does_not_become_a_fresh_measurement(self):
        window = DistanceWindow()
        for index in range(7):
            window.record(45.0, now=10.0 + index * 0.05)
        first = window.snapshot(1.5, now=10.5)
        again = window.snapshot(1.5, now=10.8)
        self.assertEqual(first["sequence"], again["sequence"])
        self.assertGreater(again["age_seconds"], first["age_seconds"])
        self.assertIsNone(window.snapshot(1.5, now=12.0)["cm"])

    def test_clear_requires_new_measurements_after_close(self):
        window = DistanceWindow()
        for index in range(7):
            window.record(18.0, now=10.0 + index * 0.05)
        old_sequence = window.snapshot(1.5, now=10.4)["sequence"]
        window.clear()
        self.assertIsNone(window.snapshot(1.5, now=10.4)["cm"])
        for index in range(4):
            window.record(45.0, now=10.5 + index * 0.05)
        sample = window.snapshot(1.5, now=10.8)
        self.assertEqual(sample["cm"], 45.0)
        self.assertGreater(sample["sequence"], old_sequence)

    def test_out_of_range_and_nonfinite_samples_are_unknown(self):
        for invalid in (0.0, 1.9, 98.0, float("nan"), float("inf"), None):
            with self.subTest(invalid=invalid):
                window = DistanceWindow()
                for index in range(7):
                    window.record(invalid, now=10.0 + index * 0.05)
                self.assertIsNone(window.snapshot(1.5, now=10.4)["cm"])


if __name__ == "__main__":
    unittest.main()
