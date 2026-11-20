"""임시 SQLite 파일만 사용해 소유권과 등록 예약의 영속성을 검증합니다."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from storage import Storage


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "locker.sqlite3"
        self.storage = Storage(self.path)

    def active_user(self, user_id=7, name="시험 사용자"):
        self.storage.reserve_user(user_id, name)
        self.storage.activate_user(user_id)
        return user_id

    def user(self, user_id, storage=None):
        source = self.storage if storage is None else storage
        return next(row for row in source.list_users() if row["fingerprint_id"] == user_id)

    def test_owner_and_operation_survive_a_new_storage_instance(self):
        user_id = self.active_user()
        self.storage.commit_locker(
            "USE_RESERVED", "열기 전 소유권 확정", user_id,
            owner_id=user_id, occupancy="OCCUPIED", operation="USE", servo_command="UNKNOWN")
        restarted = Storage(self.path)
        locker = restarted.get_locker()
        self.assertEqual(locker["owner_id"], user_id)
        self.assertEqual(locker["occupancy"], "OCCUPIED")
        self.assertEqual(locker["operation"], "USE")
        self.assertEqual(locker["servo_command"], "UNKNOWN")
        self.assertTrue(any(row["event"] == "USE_RESERVED" for row in restarted.list_events()))

    def test_event_failure_rolls_back_the_owner_update(self):
        user_id = self.active_user()
        before = self.storage.get_locker()
        before_events = self.storage.list_events()
        # 실제 SQLite 실패를 유발해 상태 갱신과 이벤트가 한 거래인지 검증합니다.
        with closing(sqlite3.connect(self.path)) as connection:
            with connection:
                connection.execute(
                    "CREATE TRIGGER test_reject_event BEFORE INSERT ON events "
                    "BEGIN SELECT RAISE(ABORT, 'test event write failure'); END")
        with self.assertRaises(Exception):
            self.storage.commit_locker(
                "USE_RESERVED", "기록 실패 시 개방을 금지해야 함", user_id,
                owner_id=user_id, occupancy="OCCUPIED", operation="USE")
        self.assertEqual(self.storage.get_locker(), before)
        self.assertEqual(self.storage.list_events(), before_events)
        self.assertEqual(Storage(self.path).get_locker(), before)

    def test_pending_registration_is_not_activated_by_sensor_inventory(self):
        self.storage.reserve_user(12, "응답 유실 시험 사용자")
        pending_status = self.user(12)["status"]
        self.storage.import_sensor_users({7, 12})
        self.assertEqual(self.user(12)["status"], pending_status)
        restarted = Storage(self.path)
        self.assertEqual(self.user(12, restarted)["status"], pending_status)
        self.assertIn(7, {row["fingerprint_id"] for row in restarted.list_users()})

    def test_reserved_slot_cannot_be_overwritten_after_restart(self):
        self.storage.reserve_user(12, "예약한 사용자")
        restarted = Storage(self.path)
        with self.assertRaises(Exception):
            restarted.reserve_user(12, "다른 사용자")
        self.assertEqual(self.user(12, restarted)["name"], "예약한 사용자")

    def test_sensor_inventory_does_not_rename_an_existing_user(self):
        self.active_user(7, "기존 이름")
        self.storage.import_sensor_users({7, 9})
        self.assertEqual(self.user(7)["name"], "기존 이름")
        self.assertIn(9, {row["fingerprint_id"] for row in self.storage.list_users()})

    def test_duplicate_concurrent_reservations_accept_exactly_one(self):
        def reserve(index):
            try:
                self.storage.reserve_user(20, f"사용자 {index}")
                return True
            except Exception:
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(reserve, range(8)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(sum(row["fingerprint_id"] == 20 for row in self.storage.list_users()), 1)

    def test_admin_credentials_have_no_default_and_secret_survives_restart(self):
        self.assertIsNone(self.storage.admin_password_hash())
        secret = self.storage.session_secret()
        self.assertIsInstance(secret, str)
        self.assertGreaterEqual(len(secret), 32)
        self.assertEqual(Storage(self.path).session_secret(), secret)

    def test_admin_password_change_persists_and_invalidates_the_revision(self):
        self.storage.set_admin_password_hash("test-hashed-password-one")
        first_revision = self.storage.admin_revision()
        self.storage.set_admin_password_hash("test-hashed-password-two")
        restarted = Storage(self.path)
        self.assertEqual(restarted.admin_password_hash(), "test-hashed-password-two")
        self.assertEqual(restarted.admin_revision(), first_revision + 1)

    def test_releasing_owner_and_pickup_event_persist_together(self):
        user_id = self.active_user()
        self.storage.commit_locker(
            "USE_RESERVED", "소유권 확정", user_id,
            owner_id=user_id, occupancy="OCCUPIED", operation="PICKUP")
        self.storage.commit_locker(
            "PICKUP", "인증·닫기·새 빈 상태 확인 완료", user_id,
            owner_id=None, occupancy="EMPTY", operation=None,
            servo_command="CLOSE", last_outcome="PICKUP")
        restarted = Storage(self.path)
        self.assertIsNone(restarted.get_locker()["owner_id"])
        self.assertEqual(restarted.get_locker()["occupancy"], "EMPTY")
        self.assertTrue(any(row["event"] == "PICKUP" and row["user_id"] == user_id
                            for row in restarted.list_events()))

    def test_deleted_user_is_not_reimported_and_id_stays_reserved(self):
        self.active_user(7)
        self.storage.delete_user(7)
        restarted=Storage(self.path)
        restarted.import_sensor_users({7,9})
        self.assertIsNone(restarted.get_user(7))
        self.assertIsNotNone(restarted.get_user(9))
        self.assertIn(7,restarted.reserved_fingerprint_ids())
        with self.assertRaises(ValueError):
            restarted.reserve_user(7,'overwrite')

    def test_owner_and_pending_deletion_are_rejected_atomically(self):
        self.active_user(7)
        self.storage.commit_locker('TEST','owner',owner_id=7,occupancy='OCCUPIED')
        before=self.storage.get_locker()
        with self.assertRaises(ValueError):
            self.storage.delete_user(7)
        self.assertIsNotNone(self.storage.get_user(7))
        self.assertEqual(self.storage.get_locker(),before)
        self.storage.reserve_user(8,'pending')
        with self.assertRaises(ValueError):
            self.storage.delete_user(8)
        self.assertEqual(self.storage.get_user(8)['status'],'PENDING')

    def test_deletion_progress_survives_restart_and_completion_keeps_id_reserved(self):
        self.active_user(7)
        self.storage.delete_user(7)
        restarted=Storage(self.path)
        self.assertEqual([row['fingerprint_id'] for row in restarted.pending_sensor_deletions()],[7])
        restarted.delete_user(7)
        restarted.complete_sensor_deletion(7)
        self.assertEqual(restarted.pending_sensor_deletions(),[])
        self.assertIn(7,restarted.reserved_fingerprint_ids())
        restarted.import_sensor_users({7})
        self.assertIsNone(restarted.get_user(7))

    def test_legacy_web_deleted_table_is_migrated_without_losing_ids(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('ALTER TABLE deleted_users RENAME TO deleted_users_new')
            db.execute('CREATE TABLE deleted_users(fingerprint_id INTEGER PRIMARY KEY, deleted_at TEXT NOT NULL)')
            db.execute("INSERT INTO deleted_users VALUES(12,'legacy')")
            db.commit()
        restarted=Storage(self.path)
        self.assertEqual(restarted.pending_sensor_deletions(),[{'fingerprint_id':12,'deleted_at':'legacy'}])


if __name__ == "__main__":
    unittest.main()
