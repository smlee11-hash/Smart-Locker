"""UART/GPIO 소유자. 모듈을 import하는 것만으로 장치를 열지 않습니다."""
from collections import deque
from datetime import datetime, timezone
import math
from queue import Empty, SimpleQueue
from statistics import median
from threading import Lock
import time


def iso_now():
    return datetime.now(timezone.utc).isoformat()


class HardwareError(RuntimeError):
    """UART/프로토콜 오류 또는 안전하게 계속할 수 없는 센서 오류."""


class FingerprintQualityError(HardwareError):
    """손가락 위치/이미지 품질/서로 다른 두 지문 때문에 재입력이 필요한 경우."""


class DistanceWindow:
    """같은 캐시 값을 반복해서 읽지 않고, 실제 새 측정만 7개 보관합니다."""
    def __init__(self):
        self.lock = Lock()
        self.samples = deque(maxlen=7)
        self.sequence = 0

    def record(self, cm, now=None, wall=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            self.sequence += 1
            # 무응답도 한 측정 결과로 넣어 과거 유효값이 계속 남지 않게 합니다.
            valid = cm is not None and math.isfinite(cm) and 2.0 <= cm < 98.0
            self.samples.append((now, cm if valid else None, wall or iso_now()))

    def snapshot(self, ttl, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            sequence = self.sequence
            fresh = [item for item in self.samples if now - item[0] <= ttl]
        good = [item for item in fresh if item[1] is not None]
        if len(good) < 4:
            return {"sequence": sequence, "cm": None, "at": None, "age_seconds": None}
        return {"sequence": sequence, "cm": median(item[1] for item in good),
                "at": good[-1][2], "age_seconds": max(0.0, now - good[-1][0])}

    def clear(self):
        with self.lock:
            self.samples.clear()
            self.sequence += 1


class PiHardware:
    def __init__(self, config):
        self.config = config
        self.factory = self.uart = self.servo = self.sensor = self.button = None
        self.green_led = self.red_led = self.buzzer = None
        self._capacity = None
        self._lock_file = None
        self._button_events = SimpleQueue()
        # 실물 모드에서만 GPIO 라이브러리를 불러옵니다.
        import fcntl
        import serial
        import adafruit_fingerprint as af
        from gpiozero import AngularServo, DistanceSensor, Button, LED, PWMOutputDevice
        from gpiozero.pins.lgpio import LGPIOFactory
        self.af = af
        try:
            self._lock_file = open("/tmp/smart-locker-web.lock", "a")
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.factory = LGPIOFactory()
            self.uart = serial.Serial(config.uart_port, config.baudrate, timeout=1, write_timeout=1,
                                      exclusive=True)
            self.finger = af.Adafruit_Fingerprint(self.uart)
            self.servo = AngularServo(
                config.servo_gpio, min_angle=0, max_angle=180,
                min_pulse_width=config.min_pulse, max_pulse_width=config.max_pulse,
                initial_angle=None, pin_factory=self.factory)
            window = DistanceWindow()
            self.distance_window = window

            class ObservedDistanceSensor(DistanceSensor):
                # gpiozero 2.x의 _read() 확장: 각 원시 측정의 성공/실패를 추적합니다.
                # .distance 내부 캐시는 무응답 시 예전 값이 남을 수 있어 사용하지 않습니다.
                def _read(sensor_self):
                    value = super()._read()
                    window.record(None if value is None else value * 100.0)
                    return value

            self.sensor = ObservedDistanceSensor(
                echo=config.echo_gpio, trigger=config.trig_gpio,
                max_distance=1.0, queue_len=7, partial=True, pin_factory=self.factory)
            self.button = Button(config.button_gpio, pull_up=True, bounce_time=0.1,
                                 pin_factory=self.factory)
            # UART 응답을 기다리는 동안 눌렀다 뗀 짧은 버튼 입력도 보관합니다.
            self.button.when_pressed = lambda: self._button_events.put("PRESS")
            self.button.when_released = lambda: self._button_events.put("RELEASE")
            # LED는 물건 유무, P-Buzzer는 PWM 경고용입니다. None이면 해당 장치를 생략합니다.
            if getattr(config, "green_led_gpio", None) is not None:
                self.green_led = LED(config.green_led_gpio, initial_value=False, pin_factory=self.factory)
            if getattr(config, "red_led_gpio", None) is not None:
                self.red_led = LED(config.red_led_gpio, initial_value=False, pin_factory=self.factory)
            if getattr(config, "buzzer_gpio", None) is not None:
                self.buzzer = PWMOutputDevice(config.buzzer_gpio, initial_value=0,
                    frequency=config.buzzer_frequency_hz, pin_factory=self.factory)
        except BaseException:
            self.close()
            raise

    def read_distance(self):
        return self.distance_window.snapshot(self.config.distance_ttl_seconds)

    def button_pressed(self):
        return self.button.is_pressed

    def reset_distance(self):
        self.distance_window.clear()

    def button_events(self):
        result = []
        while True:
            try:
                result.append(self._button_events.get_nowait())
            except Empty:
                return result

    def _command(self, payload, success_length, operation):
        """EF01 명령/가변 길이 ACK. 전체 거래는 최대 1초, CRC와 부분 I/O를 확인합니다.

        Adafruit의 초기화/비밀번호 확인은 그대로 사용합니다. 자체 ACK 읽기는
        라이브러리의 고정 길이 읽기와 index-table 중간 페이지 오류 은폐를 피합니다.
        공식 명령 정의: Adafruit_CircuitPython_Fingerprint/adafruit_fingerprint.py.
        센서 UART는 LockerWorker 한 개에서만 호출해야 합니다.
        """
        address_values = getattr(self.finger, "address", (255, 255, 255, 255))
        if (not isinstance(address_values, (list, tuple, bytes, bytearray))
                or len(address_values) != 4
                or any(type(value) is not int or not 0 <= value <= 255 for value in address_values)):
            raise HardwareError("지문 센서 주소는 4바이트여야 합니다.")
        address = bytes(address_values)
        data = bytes(payload)
        length = len(data) + 2
        packet = b"\xef\x01" + address + bytes((1, length >> 8, length & 255)) + data
        packet += (sum(packet[6:]) & 0xFFFF).to_bytes(2, "big")
        deadline = time.monotonic() + 1.0
        old_timeout = self.uart.timeout
        old_write_timeout = self.uart.write_timeout
        try:
            sent = 0
            while sent < len(packet):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise HardwareError(f"{operation}: UART 쓰기 제한시간 초과")
                self.uart.write_timeout = min(1.0, left)
                count = self.uart.write(packet[sent:])
                if type(count) is not int or count <= 0 or count > len(packet) - sent:
                    raise HardwareError(f"{operation}: UART 쓰기가 진행되지 않습니다.")
                sent += count

            def read_exact(count):
                result = bytearray()
                while len(result) < count:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise HardwareError(f"{operation}: UART 응답 제한시간 초과")
                    self.uart.timeout = min(1.0, left)
                    part = self.uart.read(count - len(result))
                    if not part:
                        raise HardwareError(f"{operation}: UART 응답이 없거나 잘렸습니다.")
                    result.extend(part)
                return bytes(result)

            header = read_exact(9)
            if header[:2] != b"\xef\x01" or header[2:6] != address or header[6] != 7:
                raise HardwareError(f"{operation}: 잘못된 EF01 주소/ACK 헤더")
            reply_length = int.from_bytes(header[7:9], "big")
            if not 3 <= reply_length <= 35:
                raise HardwareError(f"{operation}: 잘못된 ACK 길이")
            body = read_exact(reply_length)
            if (sum(header[6:]) + sum(body[:-2])) & 0xFFFF != int.from_bytes(body[-2:], "big"):
                raise HardwareError(f"{operation}: ACK 체크섬 오류")
            reply = body[:-2]
            if reply[0] == 0 and len(reply) != success_length:
                raise HardwareError(f"{operation}: 성공 ACK 데이터 길이 오류")
            return reply
        except HardwareError:
            raise
        except Exception as error:
            raise HardwareError(f"{operation}: UART 통신 오류 ({type(error).__name__}: {error})") from error
        finally:
            self.uart.timeout = old_timeout
            self.uart.write_timeout = old_write_timeout

    @staticmethod
    def _expect_ok(code, operation, quality=False, mismatch=False):
        if code == 0:
            return
        message = f"{operation}: 센서 응답 코드 0x{code:02X}"
        if (quality and code in (0x03, 0x06, 0x07, 0x15)) or (mismatch and code == 0x0A):
            raise FingerprintQualityError(message)
        raise HardwareError(message)

    @staticmethod
    def _check_slot(slot):
        if type(slot) is not int or slot not in (1, 2):
            raise HardwareError("특징 버퍼는 1 또는 2여야 합니다.")

    def fingerprint_capacity(self):
        reply = self._command((0x0F,), 17, "지문 시스템 파라미터")
        self._expect_ok(reply[0], "지문 시스템 파라미터")
        capacity = int.from_bytes(reply[5:7], "big")
        if not 1 <= capacity <= 65535:
            raise HardwareError("지문 센서 저장 용량이 유효하지 않습니다.")
        self._capacity = capacity
        return capacity

    def fingerprint_slots(self):
        capacity = self.fingerprint_capacity()
        slots = set()
        # read_templates()는 중간 페이지 실패를 숨길 수 있어 각 ACK를 직접 확인합니다.
        for page in range((capacity + 255) // 256):
            reply = self._command((0x1F, page), 33, f"지문 슬롯 목록 페이지 {page}")
            self._expect_ok(reply[0], f"지문 슬롯 목록 페이지 {page}")
            for offset in range(256):
                if reply[1 + offset // 8] & (1 << (offset % 8)):
                    template_id = page * 256 + offset
                    if template_id >= capacity:
                        raise HardwareError("센서가 저장 용량 밖의 지문 슬롯을 보고했습니다.")
                    slots.add(template_id)
        return slots

    def capture_image(self):
        code = self._command((0x01,), 1, "지문 이미지 취득")[0]
        if code == 2:
            return "NO_FINGER"
        if code in (0x03, 0x06, 0x07, 0x15):
            return "QUALITY_ERROR"
        self._expect_ok(code, "지문 이미지 취득")
        return "CAPTURED"

    def image_to_template(self, slot):
        self._check_slot(slot)
        code = self._command((0x02, slot), 1, "지문 특징 추출")[0]
        self._expect_ok(code, "지문 특징 추출", quality=True)

    def find_template(self, slot=1):
        self._check_slot(slot)
        capacity = self._capacity or self.fingerprint_capacity()
        reply = self._command((0x04, slot, 0, 0, capacity >> 8, capacity & 255), 5, "등록 지문 검색")
        if reply[0] in (0x08, 0x09):
            return None
        self._expect_ok(reply[0], "등록 지문 검색")
        template_id = int.from_bytes(reply[1:3], "big")
        if not 0 <= template_id < capacity:
            raise HardwareError("검색된 지문 ID가 센서 저장 용량을 벗어납니다.")
        return template_id

    def create_model(self):
        code = self._command((0x05,), 1, "두 지문 모델 결합")[0]
        self._expect_ok(code, "두 지문 모델 결합", quality=True, mismatch=True)

    def store_model(self, template_id):
        if type(template_id) is not int or not 0 <= template_id <= 65535:
            raise HardwareError("등록할 지문 ID는 0~65535 정수여야 합니다.")
        slots = self.fingerprint_slots()  # 저장 직전 전체 목록을 다시 확인합니다.
        if type(template_id) is not int or not 0 <= template_id < self._capacity:
            raise HardwareError("등록할 지문 ID가 센서 저장 용량을 벗어납니다.")
        if template_id in slots:
            raise HardwareError(f"기존 지문 ID {template_id}를 보호하기 위해 저장을 거부했습니다.")
        try:
            code = self._command((0x06, 1, template_id >> 8, template_id & 255), 1, "지문 모델 저장")[0]
            self._expect_ok(code, "지문 모델 저장")
        except HardwareError as error:
            raise HardwareError(f"저장 결과를 확인해야 합니다. ID {template_id}를 다시 덮어쓰지 마세요. {error}") from error
        if template_id not in self.fingerprint_slots():
            raise HardwareError(f"저장 ACK 이후 ID {template_id}의 존재를 확인하지 못했습니다.")

    def delete_model(self, template_id):
        if type(template_id) is not int or not 1 <= template_id <= 65535:
            raise HardwareError('삭제할 지문 ID 범위를 확인하세요.')
        slots = self.fingerprint_slots()
        if template_id >= self._capacity:
            raise HardwareError('삭제할 지문 ID가 센서 저장 용량을 벗어납니다.')
        if template_id not in slots:
            return  # 이전 삭제 ACK 유실 뒤 재확인: 없는 슬롯에는 삭제 명령을 보내지 않습니다.
        code = self._command((0x0C, template_id >> 8, template_id & 255, 0, 1), 1, '선택 지문 삭제')[0]
        self._expect_ok(code, '선택 지문 삭제')
        if template_id in self.fingerprint_slots():
            raise HardwareError('삭제 ACK 이후에도 지문이 남아 있습니다. 삭제 완료를 확인하지 못했습니다.')

    def poll_fingerprint(self, identify=True):
        try:
            capture = self.capture_image()
            if capture == "NO_FINGER":
                return {"result": "NO_FINGER"}
            if capture == "QUALITY_ERROR":
                return {"result": "QUALITY_ERROR", "message": "지문 이미지 품질 오류"}
            if not identify:
                return {"result": "PRESENT"}
            self.image_to_template(1)
            template_id = self.find_template(1)
            if template_id is None:
                return {"result": "DENIED", "user_id": None, "message": "미등록 지문"}
            # 실제 사용자 존재/권한/예약 일치는 controller/database에서 판정합니다.
            return {"result": "SUCCESS", "user_id": template_id, "message": "등록 지문 일치"}
        except FingerprintQualityError as error:
            return {"result": "QUALITY_ERROR", "message": str(error)}
        except HardwareError as error:
            return {"result": "SENSOR_ERROR", "message": str(error)}

    def set_indication(self, event):
        """물체 상태 LED와 ACEBOTT 수동형 부저. 인증 결과가 LED 색을 바꾸지 않습니다."""
        event = str(event).upper()
        green = getattr(self, "green_led", None)
        red = getattr(self, "red_led", None)
        buzzer = getattr(self, "buzzer", None)
        if event in ('EMPTY','OCCUPIED','UNKNOWN','STOPPED'):
            if event != getattr(self, '_occupancy_led_state', None):
                # 먼저 둘 다 꺼서 전환 중 두 LED가 함께 켜지지 않게 합니다.
                if green is not None: green.off()
                if red is not None: red.off()
                if event == 'EMPTY' and green is not None: green.on()
                if event == 'OCCUPIED' and red is not None: red.on()
                self._occupancy_led_state = event
            if event == 'STOPPED' and buzzer is not None:
                buzzer.off()
        if event == 'ALARM' and buzzer is not None:
            # 50% PWM으로 2.5kHz를 내며, 짧은 3회 경고 동안 버튼 입력은 큐에 보존됩니다.
            for index in range(3):
                try:
                    buzzer.value = 0.5
                    time.sleep(0.2)
                finally:
                    buzzer.off()
                if index < 2:
                    time.sleep(0.12)

    def move_servo(self, command):
        if command not in ("OPEN", "CLOSE"):
            raise HardwareError("서보 명령은 OPEN 또는 CLOSE여야 합니다.")
        angle = self.config.open_angle if command == "OPEN" else self.config.close_angle
        seconds = self.config.servo_move_seconds
        if command == "OPEN" and self.config.servo_open_test_seconds is not None:
            seconds = self.config.servo_open_test_seconds
        hold_open = False
        try:
            self.servo.angle = angle
            time.sleep(seconds)
            # 기다리는 루프 없이 복귀하므로 작업자는 물리 스위치를 계속 처리합니다.
            hold_open = command == "OPEN" and self.config.servo_hold_open
        finally:
            if not hold_open:
                self.servo.detach()

    def close(self):
        # 종료/오류 때 문을 강제로 닫지 않고 자원만 정리합니다.
        try:
            self.set_indication('STOPPED')
        except Exception:
            pass
        if self.button is not None:
            self.button.when_pressed = self.button.when_released = None
        for device in (self.sensor, self.button, self.servo, self.green_led, self.red_led,
                       self.buzzer, self.uart, self.factory):
            if device is not None:
                try:
                    device.close()
                except Exception:
                    pass
        if self._lock_file is not None:
            self._lock_file.close()
