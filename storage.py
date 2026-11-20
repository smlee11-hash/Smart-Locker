"""소유권, 등록 사용자, 관리자 설정, 사건 이력을 SQLite에 보존합니다."""
from contextlib import contextmanager
import json
from pathlib import Path
import secrets
import sqlite3
from threading import RLock

from hardware import iso_now


class Storage:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = RLock()
        with self._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS users(
                    fingerprint_id INTEGER PRIMARY KEY CHECK(fingerprint_id > 0),
                    name TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('ACTIVE','PENDING')),
                    created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deleted_users(
                    fingerprint_id INTEGER PRIMARY KEY, deleted_at TEXT NOT NULL,
                    sensor_deleted INTEGER NOT NULL DEFAULT 0 CHECK(sensor_deleted IN (0,1)));
                CREATE TABLE IF NOT EXISTS locker(
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    occupancy TEXT NOT NULL CHECK(occupancy IN ('EMPTY','OCCUPIED','UNKNOWN')),
                    owner_id INTEGER, operation TEXT CHECK(operation IN ('USE','PICKUP') OR operation IS NULL),
                    servo_command TEXT NOT NULL, last_outcome TEXT, updated_at TEXT NOT NULL,
                    CHECK(occupancy != 'EMPTY' OR owner_id IS NULL),
                    CHECK(operation IS NULL OR owner_id IS NOT NULL));
                CREATE TABLE IF NOT EXISTS events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
                    event TEXT NOT NULL, message TEXT NOT NULL, user_id INTEGER, details TEXT NOT NULL);
            """)
            columns = {row['name'] for row in db.execute('PRAGMA table_info(deleted_users)')}
            if 'sensor_deleted' not in columns:
                db.execute('ALTER TABLE deleted_users ADD COLUMN sensor_deleted INTEGER NOT NULL DEFAULT 0')
            db.execute("INSERT OR IGNORE INTO locker VALUES(1,'UNKNOWN',NULL,NULL,'UNKNOWN',NULL,?)",
                       (iso_now(),))
            db.execute("INSERT OR IGNORE INTO settings VALUES('session_secret',?)", (secrets.token_hex(32),))
            db.execute("INSERT OR IGNORE INTO settings VALUES('admin_revision','0')")

    @contextmanager
    def _transaction(self):
        with self.lock:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()

    def get_setting(self, key):
        with self._transaction() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    def set_setting(self, key, value):
        with self._transaction() as db:
            db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, str(value)))

    def session_secret(self):
        return self.get_setting("session_secret")

    get_or_create_secret = session_secret

    def admin_password_hash(self):
        return self.get_setting("admin_password_hash")

    def admin_revision(self):
        return int(self.get_setting("admin_revision") or 0)

    def set_admin_password_hash(self, password_hash):
        with self._transaction() as db:
            db.execute("INSERT INTO settings VALUES('admin_password_hash',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (password_hash,))
            db.execute("UPDATE settings SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT) WHERE key='admin_revision'")

    def get_locker(self):
        with self._transaction() as db:
            return dict(db.execute("SELECT * FROM locker WHERE id=1").fetchone())

    @staticmethod
    def _event(db, event, message, user_id=None, details=None):
        db.execute("INSERT INTO events(at,event,message,user_id,details) VALUES(?,?,?,?,?)",
                   (iso_now(), event, message, user_id, json.dumps(details or {}, ensure_ascii=False)))

    def record_event(self, event, message, user_id=None, details=None):
        with self._transaction() as db:
            self._event(db, event, message, user_id, details)

    def commit_locker(self, event, message, user_id=None, **values):
        allowed = {'occupancy', 'owner_id', 'operation', 'servo_command', 'last_outcome'}
        if not values.keys() <= allowed:
            raise ValueError("지원하지 않는 보관함 필드입니다.")
        values['updated_at'] = iso_now()
        with self._transaction() as db:
            columns = ','.join(f'{key}=?' for key in values)
            db.execute(f"UPDATE locker SET {columns} WHERE id=1", tuple(values.values()))
            row = dict(db.execute("SELECT * FROM locker WHERE id=1").fetchone())
            self._event(db, event, message, user_id, row)
            return row

    def list_events(self, limit=100):
        with self._transaction() as db:
            rows = db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 500)),)).fetchall()
            result = [dict(row) for row in rows]
            for row in result:
                row['details'] = json.loads(row['details'])
            return result

    def list_users(self):
        with self._transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM users ORDER BY fingerprint_id")]

    def get_user(self, fingerprint_id):
        with self._transaction() as db:
            row = db.execute("SELECT * FROM users WHERE fingerprint_id=?", (fingerprint_id,)).fetchone()
            return dict(row) if row else None

    def reserve_user(self, fingerprint_id, name):
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM deleted_users WHERE fingerprint_id=?", (fingerprint_id,)).fetchone():
                raise ValueError("삭제한 지문 ID는 재사용하지 않습니다.")
            db.execute("INSERT INTO users VALUES(?,?,'PENDING',?)", (fingerprint_id, name, iso_now()))
            self._event(db, "ENROLL_PENDING", "지문 저장 전 ID를 예약했습니다.", fingerprint_id)

    def activate_user(self, fingerprint_id):
        with self._transaction() as db:
            changed = db.execute("UPDATE users SET status='ACTIVE' WHERE fingerprint_id=? AND status='PENDING'",
                                 (fingerprint_id,)).rowcount
            if changed != 1:
                raise ValueError("확인할 등록 예약이 없습니다.")
            self._event(db, "ENROLL_SUCCESS", "지문 템플릿과 사용자를 등록했습니다.", fingerprint_id)

    def import_sensor_users(self, slots):
        with self._transaction() as db:
            for fingerprint_id in sorted(slots):
                if fingerprint_id <= 0:
                    continue  # ID 0도 센서 슬롯 조회에서 예약 불가로 보호됩니다.
                if db.execute("SELECT 1 FROM deleted_users WHERE fingerprint_id=?", (fingerprint_id,)).fetchone():
                    continue
                added = db.execute("INSERT OR IGNORE INTO users VALUES(?,?,'ACTIVE',?)",
                                   (fingerprint_id, f"기존 사용자 {fingerprint_id}", iso_now())).rowcount
                if added:
                    self._event(db, "USER_IMPORTED", "센서의 기존 지문을 사용자 목록에 연결했습니다.", fingerprint_id)

    def reserved_fingerprint_ids(self):
        with self._transaction() as db:
            return {row[0] for row in db.execute(
                "SELECT fingerprint_id FROM users UNION SELECT fingerprint_id FROM deleted_users")}

    def delete_user(self, fingerprint_id):
        with self._transaction() as db:
            owner = db.execute("SELECT owner_id FROM locker WHERE id=1").fetchone()[0]
            if owner == fingerprint_id:
                raise ValueError("현재 보관 중인 이용자는 삭제할 수 없습니다. 수령 완료 후 삭제하세요.")
            user = db.execute("SELECT status FROM users WHERE fingerprint_id=?", (fingerprint_id,)).fetchone()
            if user is None:
                if db.execute('SELECT 1 FROM deleted_users WHERE fingerprint_id=?', (fingerprint_id,)).fetchone():
                    return  # 이미 웹 정보가 삭제된 ID는 명시적 센서 정리를 재시도할 수 있습니다.
                raise ValueError("삭제할 사용자가 없습니다.")
            if user[0] == 'PENDING':
                raise ValueError("저장 결과가 보류 중인 사용자는 센서 슬롯 확인 후 삭제하세요.")
            db.execute("INSERT INTO deleted_users(fingerprint_id,deleted_at) VALUES(?,?)", (fingerprint_id, iso_now()))
            db.execute("DELETE FROM users WHERE fingerprint_id=?", (fingerprint_id,))
            self._event(db, "USER_DELETE_PENDING", "인증을 해제하고 센서 지문 삭제 확인을 기다립니다.", fingerprint_id)

    def pending_sensor_deletions(self):
        with self._transaction() as db:
            return [dict(row) for row in db.execute(
                'SELECT fingerprint_id,deleted_at FROM deleted_users WHERE sensor_deleted=0 ORDER BY fingerprint_id')]

    def complete_sensor_deletion(self, fingerprint_id):
        with self._transaction() as db:
            if db.execute('SELECT owner_id FROM locker WHERE id=1').fetchone()[0] == fingerprint_id:
                raise ValueError('현재 이용자의 지문 삭제를 완료할 수 없습니다.')
            changed = db.execute('UPDATE deleted_users SET sensor_deleted=1 WHERE fingerprint_id=? AND sensor_deleted=0',
                                 (fingerprint_id,)).rowcount
            if changed:
                self._event(db,'USER_DELETED','웹 사용자와 센서 지문 삭제를 확인했습니다. 기존 ID 예약은 유지합니다.',fingerprint_id)
