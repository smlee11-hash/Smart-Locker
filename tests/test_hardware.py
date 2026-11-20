"""EF01 backend tests with scripted UART only; no Raspberry Pi devices are opened."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

from hardware import HardwareError, FingerprintQualityError, PiHardware


def ack(payload, address=b"\xff\xff\xff\xff", packet_type=7):
    payload = bytes(payload)
    length = len(payload) + 2
    header = b"\xef\x01" + address + bytes((packet_type, length >> 8, length & 255))
    checksum = (sum(header[6:]) + sum(payload)) & 65535
    return header + payload + checksum.to_bytes(2, "big")


def parameters(capacity=162):
    return ack((0, 0, 0, 0, 0, capacity >> 8, capacity & 255,
                0, 3, 255, 255, 255, 255, 0, 0, 0, 6))


def index_table(offsets=()):
    result = bytearray(33)
    for offset in offsets:
        result[1 + offset // 8] |= 1 << (offset % 8)
    return ack(result)


class ScriptedUART:
    def __init__(self, responses=(), read_chunk=100, write_chunk=100):
        self.responses = list(responses)
        self.read_chunk = read_chunk
        self.write_chunk = write_chunk
        self.timeout, self.write_timeout = 0.5, 0.7
        self.pending = bytearray()
        self.buffer = bytearray()
        self.commands = []
        self.read_error = None

    def write(self, data):
        count = min(len(data), self.write_chunk)
        self.pending.extend(data[:count])
        if len(self.pending) >= 9:
            total = 9 + int.from_bytes(self.pending[7:9], "big")
            if len(self.pending) == total:
                packet = bytes(self.pending)
                if packet[:2] != b"\xef\x01" or packet[6] != 1:
                    raise AssertionError("incorrect command framing")
                if (sum(packet[6:-2]) & 65535) != int.from_bytes(packet[-2:], "big"):
                    raise AssertionError("incorrect command checksum")
                self.commands.append(tuple(packet[9:-2]))
                self.pending.clear()
                response = self.responses.pop(0) if self.responses else b""
                if isinstance(response, Exception):
                    self.read_error = response
                else:
                    self.buffer.extend(response)
        return count

    def read(self, count):
        if self.read_error is not None:
            error, self.read_error = self.read_error, None
            raise error
        count = min(count, self.read_chunk, len(self.buffer))
        result = bytes(self.buffer[:count])
        del self.buffer[:count]
        return result


def hardware(responses=(), **uart_options):
    result = PiHardware.__new__(PiHardware)
    result.finger = SimpleNamespace(address=[255, 255, 255, 255])
    result.uart = ScriptedUART(responses, **uart_options)
    result._capacity = None
    result.config = SimpleNamespace(open_angle=0, close_angle=90, servo_move_seconds=1,
                                    servo_open_test_seconds=None, servo_hold_open=False)
    return result


class ProtocolTests(unittest.TestCase):
    def test_partial_read_and_write_validate_packet_and_restore_timeouts(self):
        backend = hardware((ack((0,)),), read_chunk=1, write_chunk=2)
        self.assertEqual(backend.capture_image(), "CAPTURED")
        self.assertEqual(backend.uart.commands, [(1,)])
        self.assertEqual((backend.uart.timeout, backend.uart.write_timeout), (0.5, 0.7))

    def test_checksum_corruption_is_sensor_error_not_auth_denial(self):
        packet = bytearray(ack((0,)))
        packet[-1] ^= 1
        backend = hardware((packet,))
        result = backend.poll_fingerprint()
        self.assertEqual(result["result"], "SENSOR_ERROR")
        self.assertIn("체크섬", result["message"])

    def test_invalid_headers_ack_lengths_and_success_lengths_are_rejected(self):
        malformed = [ack((0,), address=b"\x00\x00\x00\x00"), ack((0,), packet_type=2)]
        start = bytearray(ack((0,)))
        start[0] = 0
        malformed.append(start)
        for length in (2, 36):
            packet = bytearray(ack((0,)))
            packet[7:9] = length.to_bytes(2, "big")
            malformed.append(packet)
        malformed.append(ack((0, 0)))
        for packet in malformed:
            with self.subTest(packet=packet):
                with self.assertRaises(HardwareError):
                    hardware((packet,)).capture_image()

    def test_truncated_ack_and_io_exception_are_communication_errors(self):
        for packet in (ack((0,))[:-1], OSError("UART disconnected")):
            with self.subTest(packet=packet):
                backend = hardware((packet,))
                self.assertEqual(backend.poll_fingerprint()["result"], "SENSOR_ERROR")
                self.assertEqual((backend.uart.timeout, backend.uart.write_timeout), (0.5, 0.7))

    def test_total_deadline_expires_before_send_without_hardware_motion(self):
        backend = hardware()
        with patch("hardware.time.monotonic", side_effect=(10, 12)):
            with self.assertRaisesRegex(HardwareError, "제한시간"):
                backend.capture_image()
        self.assertEqual(backend.uart.commands, [])


class FingerprintTests(unittest.TestCase):
    def test_no_finger_and_present_only_do_not_extract_or_search(self):
        no_finger = hardware((ack((2,)),))
        self.assertEqual(no_finger.poll_fingerprint(), {"result": "NO_FINGER"})
        self.assertEqual(no_finger.uart.commands, [(1,)])
        present = hardware((ack((0,)),))
        self.assertEqual(present.poll_fingerprint(identify=False), {"result": "PRESENT"})
        self.assertEqual(present.uart.commands, [(1,)])

    def test_multiuser_success_includes_registered_id_not_only_owner_one(self):
        backend = hardware((ack((0,)), ack((0,)), parameters(), ack((0, 0, 7, 0, 120))))
        self.assertEqual(backend.poll_fingerprint()["user_id"], 7)
        self.assertEqual(backend.uart.commands, [(1,), (2, 1), (15,), (4, 1, 0, 0, 0, 162)])

    def test_short_not_found_and_nomatch_ack_are_normal_denials(self):
        for code in (8, 9):
            with self.subTest(code=code):
                backend = hardware((ack((0,)), ack((0,)), parameters(), ack((code,))))
                self.assertEqual(backend.poll_fingerprint()["result"], "DENIED")

    def test_image_quality_features_quality_and_protocol_fault_are_distinct(self):
        for responses, expected in (
                ((ack((3,)),), "QUALITY_ERROR"),
                ((ack((0,)), ack((7,))), "QUALITY_ERROR"),
                ((ack((0,)), ack((1,))), "SENSOR_ERROR")):
            with self.subTest(expected=expected):
                self.assertEqual(hardware(responses).poll_fingerprint()["result"], expected)

    def test_search_uses_requested_buffer_and_checks_returned_id(self):
        backend = hardware((parameters(300), ack((0, 1, 0, 0, 80))))
        self.assertEqual(backend.find_template(2), 256)
        self.assertEqual(backend.uart.commands[-1], (4, 2, 0, 0, 1, 44))
        with self.assertRaises(HardwareError):
            hardware((parameters(162), ack((0, 0, 200, 0, 80)))).find_template()

    def test_invalid_feature_buffer_is_rejected_before_uart(self):
        for slot in (0, 3, True, "1"):
            backend = hardware()
            with self.assertRaises(HardwareError):
                backend.image_to_template(slot)
            with self.assertRaises(HardwareError):
                backend.find_template(slot)
            self.assertEqual(backend.uart.commands, [])

    def test_model_mismatch_is_recoverable_quality_error(self):
        with self.assertRaises(FingerprintQualityError):
            hardware((ack((10,)),)).create_model()
        with self.assertRaises(HardwareError):
            hardware((ack((1,)),)).create_model()


class EnrollmentSlotsTests(unittest.TestCase):
    def test_capacity_zero_is_rejected(self):
        with self.assertRaises(HardwareError):
            hardware((parameters(0),)).fingerprint_capacity()

    def test_all_pages_and_bit_order_are_checked(self):
        backend = hardware((parameters(300), index_table((0, 1, 255)), index_table((0, 43))))
        self.assertEqual(backend.fingerprint_slots(), {0, 1, 255, 256, 299})
        self.assertEqual(backend.uart.commands, [(15,), (31, 0), (31, 1)])

    def test_page_failure_cannot_return_an_incomplete_slot_set(self):
        for responses in ((parameters(300), ack((1,)), index_table()),
                          (parameters(300), index_table((1,)), ack((1,)))):
            with self.subTest(responses=responses):
                with self.assertRaises(HardwareError):
                    hardware(responses).fingerprint_slots()

    def test_bitmap_outside_reported_capacity_is_rejected(self):
        with self.assertRaises(HardwareError):
            hardware((parameters(162), index_table((200,)))).fingerprint_slots()

    def test_existing_template_is_never_overwritten(self):
        backend = hardware((parameters(), index_table((1,))))
        with self.assertRaisesRegex(HardwareError, "기존 지문"):
            backend.store_model(1)
        self.assertFalse(any(command[0] == 6 for command in backend.uart.commands))

    def test_store_then_verify_slot_before_returning_success(self):
        backend = hardware((parameters(), index_table((1,)), ack((0,)), parameters(), index_table((1, 2))))
        self.assertIsNone(backend.store_model(2))
        self.assertEqual(backend.uart.commands, [(15,), (31, 0), (6, 1, 0, 2), (15,), (31, 0)])

    def test_lost_store_ack_reports_uncertainty_and_never_retries_store(self):
        backend = hardware((parameters(), index_table((1,)), b""))
        with self.assertRaisesRegex(HardwareError, "저장 결과"):
            backend.store_model(2)
        self.assertEqual(sum(command[0] == 6 for command in backend.uart.commands), 1)

    def test_missing_slot_after_success_ack_is_not_success(self):
        backend = hardware((parameters(), index_table(), ack((0,)), parameters(), index_table()))
        with self.assertRaisesRegex(HardwareError, "존재"):
            backend.store_model(2)

    def test_invalid_template_ids_cannot_send_store(self):
        for template_id in (-1, 65536, True, "1"):
            backend = hardware()
            with self.assertRaises(HardwareError):
                backend.store_model(template_id)
            self.assertEqual(backend.uart.commands, [])


class DeleteTemplateTests(unittest.TestCase):
    def test_delete_exactly_one_slot_and_verify_absence(self):
        backend=hardware((parameters(),index_table((1,2,3)),ack((0,)),parameters(),index_table((1,3))))
        backend.delete_model(2)
        self.assertEqual(backend.uart.commands,[(15,),(31,0),(12,0,2,0,1),(15,),(31,0)])

    def test_absent_slot_is_confirmed_without_resending_delete(self):
        backend=hardware((parameters(),index_table((1,3))))
        backend.delete_model(2)
        self.assertEqual(backend.uart.commands,[(15,),(31,0)])

    def test_ack_loss_does_not_retry_delete(self):
        backend=hardware((parameters(),index_table((2,)),b''))
        with self.assertRaises(HardwareError):
            backend.delete_model(2)
        self.assertEqual(sum(command[0]==12 for command in backend.uart.commands),1)

    def test_success_ack_with_remaining_template_is_not_success(self):
        backend=hardware((parameters(),index_table((2,)),ack((0,)),parameters(),index_table((2,))))
        with self.assertRaisesRegex(HardwareError,'남아'):
            backend.delete_model(2)

    def test_invalid_id_and_inventory_failure_never_delete(self):
        for fid in (0,-1,65536,True,'2'):
            backend=hardware()
            with self.assertRaises(HardwareError): backend.delete_model(fid)
            self.assertEqual(backend.uart.commands,[])
        backend=hardware((parameters(),ack((1,))))
        with self.assertRaises(HardwareError): backend.delete_model(2)
        self.assertFalse(any(command[0]==12 for command in backend.uart.commands))


class OutputTests(unittest.TestCase):
    def test_led_colors_only_follow_occupancy_not_authentication(self):
        backend=hardware();backend.green_led=Mock();backend.red_led=Mock();backend.buzzer=Mock()
        backend.set_indication('OCCUPIED')
        backend.red_led.on.assert_called_once()
        backend.green_led.on.assert_not_called()
        backend.green_led.reset_mock();backend.red_led.reset_mock()
        for event in ('READY','SUCCESS','ENROLL_SUCCESS','DENIED','ERROR'):
            backend.set_indication(event)
        self.assertEqual(backend.green_led.mock_calls,[])
        self.assertEqual(backend.red_led.mock_calls,[])
        backend.buzzer.off.assert_not_called()
        backend.set_indication('EMPTY')
        backend.green_led.on.assert_called_once()
        backend.red_led.off.assert_called_once()
        backend.green_led.reset_mock();backend.red_led.reset_mock()
        backend.set_indication('UNKNOWN')
        backend.green_led.off.assert_called_once();backend.red_led.off.assert_called_once()

    def test_passive_buzzer_alarm_uses_half_duty_pwm_three_times(self):
        backend=hardware()
        values=[]
        class Tone:
            @property
            def value(self):return 0
            @value.setter
            def value(self,value):values.append(value)
            def off(self):values.append(0)
        backend.buzzer=Tone()
        with patch('hardware.time.sleep') as sleep:
            backend.set_indication('ALARM')
        self.assertEqual(values,[.5,0,.5,0,.5,0])
        self.assertEqual([call.args[0] for call in sleep.call_args_list],[.2,.12,.2,.12,.2])

    def test_buzzer_is_stopped_even_if_alarm_wait_fails(self):
        backend=hardware();backend.buzzer=Mock()
        with patch('hardware.time.sleep',side_effect=RuntimeError('wait test')):
            with self.assertRaises(RuntimeError):backend.set_indication('ALARM')
        backend.buzzer.off.assert_called_once()

    def test_no_optional_pins_means_no_indication_io_or_wait(self):
        backend = hardware()
        with patch("hardware.time.sleep") as sleep:
            backend.set_indication("SUCCESS")
        sleep.assert_not_called()

    def test_servo_command_angles_and_detach_remain_exact(self):
        backend = hardware()
        calls = []
        backend.servo = SimpleNamespace(angle=None, detach=lambda: calls.append("detach"))
        with patch("hardware.time.sleep") as sleep:
            backend.move_servo("OPEN")
            self.assertEqual(backend.servo.angle, 0)
            backend.move_servo("CLOSE")
            self.assertEqual(backend.servo.angle, 90)
        self.assertEqual(calls, ["detach", "detach"])
        self.assertEqual(sleep.call_args_list[0].args, (1,))
        with self.assertRaises(HardwareError):
            backend.move_servo("unexpected")
        self.assertEqual(calls, ["detach", "detach"])

    def test_open_test_holds_only_open_and_detaches_after_wait(self):
        backend = hardware()
        backend.config.servo_open_test_seconds = 5.0
        calls = []
        backend.servo = SimpleNamespace(angle=None, detach=lambda: calls.append("detach"))
        with patch("hardware.time.sleep", side_effect=lambda seconds: calls.append(seconds)):
            backend.move_servo("OPEN")
            self.assertEqual(backend.servo.angle, 0)
            backend.move_servo("CLOSE")
            self.assertEqual(backend.servo.angle, 90)
        self.assertEqual(calls, [5.0, "detach", 1, "detach"])

    def test_open_test_detaches_even_if_wait_fails(self):
        backend = hardware()
        backend.config.servo_open_test_seconds = 5.0
        backend.servo = Mock()
        with patch("hardware.time.sleep", side_effect=RuntimeError("wait")):
            with self.assertRaises(RuntimeError):
                backend.move_servo("OPEN")
        backend.servo.detach.assert_called_once()

    def test_hold_open_returns_after_movement_then_close_detaches(self):
        backend = hardware()
        backend.config.servo_hold_open = True
        backend.servo = Mock()
        with patch('hardware.time.sleep') as sleep:
            backend.move_servo('OPEN')
            self.assertEqual(backend.servo.angle, 0)
            sleep.assert_called_once_with(1)
            backend.servo.detach.assert_not_called()
            backend.move_servo('CLOSE')
            self.assertEqual(backend.servo.angle, 90)
            backend.servo.detach.assert_called_once()
            self.assertEqual([call.args for call in sleep.call_args_list], [(1,), (1,)])

    def test_hold_open_wait_failure_still_detaches(self):
        backend = hardware()
        backend.config.servo_hold_open = True
        backend.servo = Mock()
        with patch('hardware.time.sleep', side_effect=RuntimeError('movement')):
            with self.assertRaises(RuntimeError):
                backend.move_servo('OPEN')
        backend.servo.detach.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
