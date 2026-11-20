"""사용자가 실제 시험한 핀·각도·PWM 설정을 보존합니다."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    uart_port: str = "/dev/ttyAMA0"
    baudrate: int = 57600
    servo_gpio: int = 18
    trig_gpio: int = 23
    echo_gpio: int = 24
    button_gpio: int = 25
    open_angle: float = 0
    close_angle: float = 90
    min_pulse: float = 0.0005
    max_pulse: float = 0.0025
    servo_move_seconds: float = 1.0
    # 열림 완료 후에도 PWM을 유지하여 문이 되밀리지 않도록 합니다.
    servo_hold_open: bool = True
    # 선택적 현장 진단: 열림 PWM 유지 시간. None이면 기존 이동 시간을 사용.
    servo_open_test_seconds: float | None = None
    threshold_cm: float = 25.0
    distance_ttl_seconds: float = 1.5
    stable_seconds: float = 0.7
    heartbeat_timeout_seconds: float = 6.0
    auth_timeout_seconds: float = 30.0
    enroll_step_timeout_seconds: float = 25.0
    verify_timeout_seconds: float = 10.0
    tick_seconds: float = 0.05
    green_led_gpio: int | None = 17
    red_led_gpio: int | None = 27
    buzzer_gpio: int | None = 12
    buzzer_frequency_hz: int = 2500
    auth_alarm_attempts: int = 3
