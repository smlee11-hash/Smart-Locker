import time
import serial
import adafruit_fingerprint as af

from statistics import median
from gpiozero import AngularServo, DistanceSensor, Button
from gpiozero.pins.lgpio import LGPIOFactory


# ==========================================
# 1. 기본 설정
# ==========================================

UART_PORT = "/dev/ttyAMA0"
BAUDRATE = 57600

# GPIO 번호 (BCM)
SERVO_GPIO = 18
TRIG_GPIO = 23
ECHO_GPIO = 24
BUTTON_GPIO = 25

# 등록할 주인 지문 ID
OWNER_ID = 1

# 서보모터 각도
OPEN_ANGLE = 0
CLOSE_ANGLE = 90

# 직접 테스트한 PWM 설정
MIN_PULSE = 0.5 / 1000
MAX_PULSE = 2.5 / 1000

# 서보모터 이동 시간
SERVO_MOVE_TIME = 1.0

# 초음파센서 물건 감지 기준
DISTANCE_THRESHOLD = 30.0


# ==========================================
# 2. 서보모터 제어
# ==========================================

def move_servo(servo, angle):
    servo.angle = angle

    print(f">> 서보모터 {angle}도 이동")

    time.sleep(SERVO_MOVE_TIME)

    # 지터 감소를 위해 PWM 차단
    servo.detach()


def open_door(servo):
    print("\n>> 문 열기 시작")

    move_servo(servo, OPEN_ANGLE)

    print(">> 문 열림 완료 (0도)")


def close_door(servo):
    print("\n>> 문 닫기 시작")

    move_servo(servo, CLOSE_ANGLE)

    print(">> 문 닫힘 완료 (90도)")


# ==========================================
# 3. 초음파센서 거리 측정
# ==========================================

def measure_distance(sensor):
    distances = []

    for _ in range(7):

        distance = sensor.distance * 100

        # 유효한 측정값만 저장
        if 2.0 <= distance < 98.0:
            distances.append(distance)

        time.sleep(0.1)

    if len(distances) < 4:
        print(">> 초음파센서 측정 실패")
        return None

    return median(distances)


# ==========================================
# 4. 물건 유무 판단
# ==========================================

def check_object(sensor):

    distance = measure_distance(sensor)

    if distance is None:
        print(">> 물건 유무 판단 불가")
        return None

    print(f">> 측정 거리: {distance:.2f}cm")

    if distance < DISTANCE_THRESHOLD:

        print(">> [보관 중] 물건이 있습니다.")
        return True

    else:

        print(">> [비어 있음] 물건이 없습니다.")
        return False


# ==========================================
# 5. 손가락 제거 대기
# ==========================================

def wait_finger_removed(finger, timeout=15):

    print(">> 손가락을 떼주세요.")

    start = time.monotonic()

    while time.monotonic() - start < timeout:

        result = finger.get_image()

        if result == af.NOFINGER:
            print(">> 손가락 제거 확인")
            return True

        if result != af.OK:
            print(f">> 지문센서 응답 오류: {result}")
            return False

        time.sleep(0.2)

    print(">> 손가락 제거 시간 초과")
    return False


# ==========================================
# 6. 지문 이미지 획득 및 특징 추출
# ==========================================

def capture_fingerprint(finger, slot, timeout=20):

    print(">> 손가락을 센서에 올려주세요.")

    start = time.monotonic()

    while time.monotonic() - start < timeout:

        result = finger.get_image()

        if result == af.OK:

            print(">> 지문 이미지 획득 성공")

            result = finger.image_2_tz(slot)

            if result == af.OK:
                print(">> 지문 특징 추출 성공")
                return True

            print(f">> 지문 특징 추출 실패: {result}")
            return False

        elif result != af.NOFINGER:

            print(f">> 지문 이미지 획득 오류: {result}")
            return False

        time.sleep(0.1)

    print(">> 지문 입력 시간 초과")
    return False


# ==========================================
# 7. 주인 지문 등록
# ==========================================

def enroll_fingerprint(finger):

    print("\n================================")
    print("         주인 지문 등록")
    print("================================")

    print(f">> 등록할 사용자 ID: {OWNER_ID}")
    print(">> 기존 ID 1에 등록된 지문은 덮어써질 수 있습니다.")

    confirm = input("등록하시겠습니까? (y/n): ").strip().lower()

    if confirm != "y":
        print(">> 지문 등록 취소")
        return

    # 첫 번째 지문 입력
    print("\n[1/2] 첫 번째 지문 입력")

    if not capture_fingerprint(finger, 1):
        print(">> 첫 번째 지문 입력 실패")
        return

    # 손가락 제거
    if not wait_finger_removed(finger):
        return

    time.sleep(0.5)

    # 두 번째 지문 입력
    print("\n[2/2] 같은 손가락을 다시 올려주세요.")

    if not capture_fingerprint(finger, 2):
        print(">> 두 번째 지문 입력 실패")
        return

    # 두 지문 비교
    print("\n>> 두 지문 비교 중...")

    result = finger.create_model()

    if result != af.OK:
        print(f">> 지문 비교 실패: {result}")
        return

    print(">> 두 지문 일치!")

    # AS608 내부 메모리에 저장
    result = finger.store_model(OWNER_ID)

    if result == af.OK:

        print("\n================================")
        print("         지문 등록 성공!")
        print(f"         사용자 ID: {OWNER_ID}")
        print("================================")

    else:

        print(f">> 지문 저장 실패: {result}")

    wait_finger_removed(finger)


# ==========================================
# 8. 지문 인증
# ==========================================

def verify_fingerprint(finger):

    result = finger.get_image()

    # 손가락이 없으면 계속 대기
    if result == af.NOFINGER:
        return None

    if result != af.OK:

        print(f">> 지문 이미지 획득 오류: {result}")

        wait_finger_removed(finger)
        return False

    # 지문 특징 추출
    result = finger.image_2_tz(1)

    if result != af.OK:

        print(">> 지문 특징 추출 실패")

        wait_finger_removed(finger)
        return False

    # 등록된 지문 검색
    result = finger.finger_fast_search()

    if result != af.OK:

        print("\n>> 지문 인증 실패!")
        print(">> 등록되지 않은 지문입니다.")

        wait_finger_removed(finger)
        return False

    # 인증된 사용자 ID
    user_id = finger.finger_id

    print(f"\n>> 인식된 사용자 ID: {user_id}")

    if user_id == OWNER_ID:

        print(">> 주인 지문 인증 성공!")
        return True

    else:

        print(">> 인증 실패: 주인이 아닙니다.")

        wait_finger_removed(finger)
        return False


# ==========================================
# 9. 문 닫기 스위치
# ==========================================

def wait_close_button(button):

    print("\n>> 물건을 넣거나 꺼내세요.")
    print(">> 문을 닫으려면 스위치를 누르세요.")

    # 이미 눌려 있다면 먼저 떼기
    if button.is_pressed:
        button.wait_for_release()

    # 새로운 스위치 입력 대기
    button.wait_for_press()

    print(">> 스위치 입력 확인")


# ==========================================
# 10. 스마트 보관함 시스템
# ==========================================

def run_locker(finger, servo, sensor, button):

    print("\n================================")
    print("       스마트 개인 보관함 시작")
    print("================================")

    # 초기 물건 유무 확인
    object_exists = check_object(sensor)

    if object_exists is None:
        print(">> 초기 보관 상태를 확인하지 못했습니다.")

    print("\n>> 지문 인증 대기 중...")
    print(">> Ctrl+C : 종료")

    while True:

        # 지문 인증
        result = verify_fingerprint(finger)

        if result is None:

            time.sleep(0.2)
            continue

        # 인증 실패
        if result is False:

            print(">> 문 열림 거부")
            print(">> 다음 지문 인증 대기 중...")
            continue

        # ----------------------------------
        # 인증 성공 -> 0도 문 열림
        # ----------------------------------

        print("\n>> 인증 성공: 문을 엽니다.")

        open_door(servo)

        # 손가락 중복 인식 방지
        wait_finger_removed(finger)

        # ----------------------------------
        # 문 닫기 스위치 입력 대기
        # ----------------------------------

        wait_close_button(button)

        # ----------------------------------
        # 버튼 입력 -> 90도 문 닫힘
        # ----------------------------------

        close_door(servo)

        time.sleep(0.5)

        # ----------------------------------
        # 초음파센서로 물건 유무 확인
        # ----------------------------------

        object_exists = check_object(sensor)

        if object_exists is True:

            print("\n>> 보관함 상태: 사용 중")

        elif object_exists is False:

            print("\n>> 보관함 상태: 비어 있음")

        else:

            print("\n>> 보관함 상태: 확인 필요")

        print("\n>> 다음 지문 인증 대기 중...")


# ==========================================
# 11. 메인 프로그램
# ==========================================

def main():

    factory = None
    uart = None
    servo = None
    sensor = None
    button = None

    try:

        print("\n===== 스마트 개인 보관함 =====")

        # Raspberry Pi 5 GPIO
        factory = LGPIOFactory()

        # ----------------------------------
        # AS608 지문센서 초기화
        # ----------------------------------

        uart = serial.Serial(
            port=UART_PORT,
            baudrate=BAUDRATE,
            timeout=1
        )

        finger = af.Adafruit_Fingerprint(uart)

        print(">> AS608 연결 완료")

        # ----------------------------------
        # 서보모터 초기화 (GPIO18)
        # ----------------------------------

        servo = AngularServo(
            SERVO_GPIO,
            min_angle=0,
            max_angle=180,
            min_pulse_width=MIN_PULSE,
            max_pulse_width=MAX_PULSE,
            initial_angle=None,
            pin_factory=factory
        )

        print(">> 서보모터 GPIO18 초기화 완료")

        # ----------------------------------
        # 초음파센서 초기화
        # ----------------------------------

        sensor = DistanceSensor(
            echo=ECHO_GPIO,
            trigger=TRIG_GPIO,
            max_distance=1.0,
            pin_factory=factory
        )

        print(">> 초음파센서 초기화 완료")

        # ----------------------------------
        # 문 닫기 스위치 초기화
        # ----------------------------------

        button = Button(
            BUTTON_GPIO,
            pull_up=True,
            bounce_time=0.1,
            pin_factory=factory
        )

        print(">> 스위치 초기화 완료")

        # ----------------------------------
        # 초기 문 닫힘 (90도)
        # ----------------------------------

        close_door(servo)

        # ----------------------------------
        # 터미널 메뉴
        # ----------------------------------

        while True:

            print("\n================================")
            print("       스마트 개인 보관함")
            print("================================")
            print("1. 주인 지문 등록 (ID 1)")
            print("2. 보관함 시스템 시작")
            print("3. 종료")
            print("================================")

            choice = input("메뉴 선택: ").strip()

            if choice == "1":

                enroll_fingerprint(finger)

            elif choice == "2":

                run_locker(
                    finger,
                    servo,
                    sensor,
                    button
                )

            elif choice == "3":

                print(">> 프로그램 종료")
                break

            else:

                print(">> 1~3 중에서 선택하세요.")

    except KeyboardInterrupt:

        print("\n>> 프로그램 종료")

    except Exception as e:

        print(f">> 오류 발생: {type(e).__name__}: {e}")

    finally:

        if servo is not None:
            servo.detach()
            servo.close()

        if sensor is not None:
            sensor.close()

        if button is not None:
            button.close()

        if uart is not None:
            uart.close()

        if factory is not None:
            factory.close()

        print(">> 리소스 정리 완료")


if __name__ == "__main__":
    main()