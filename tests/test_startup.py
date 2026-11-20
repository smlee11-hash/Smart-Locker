"""서버 포트 충돌 시 하드웨어 접근 금지와 정상 종료의 자원 정리."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import main


class StartupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.args = ['app.py', '--data-dir', directory.name]

    def test_busy_port_does_not_start_hardware_worker(self):
        with patch.object(sys, 'argv', self.args), \
                patch('controller.LockerWorker') as worker, \
                patch('hardware.PiHardware') as hardware, \
                patch('waitress.create_server', side_effect=OSError(98, 'Address already in use')):
            with self.assertRaises(SystemExit) as failure:
                main()
            self.assertEqual(failure.exception.code, 2)
            worker.return_value.start.assert_not_called()
            worker.return_value.stop.assert_not_called()
            hardware.assert_not_called()

    def test_bind_precedes_worker_start_and_interrupt_cleans_up(self):
        lifecycle = Mock()
        server = Mock()
        server.run.side_effect = KeyboardInterrupt
        with patch.object(sys, 'argv', self.args), \
                patch('controller.LockerWorker') as worker, \
                patch('waitress.create_server', return_value=server) as bind:
            lifecycle.attach_mock(bind, 'bind')
            lifecycle.attach_mock(worker.return_value.start, 'start')
            lifecycle.attach_mock(worker.return_value.stop, 'stop')
            lifecycle.attach_mock(server.run, 'run')
            lifecycle.attach_mock(server.close, 'close')
            main()
            self.assertEqual(bind.call_args.kwargs['host'],'0.0.0.0')
            self.assertTrue(worker.call_args.args[1].servo_hold_open)
        self.assertEqual([call[0] for call in lifecycle.mock_calls],
                         ['bind', 'start', 'run', 'stop', 'close'])

    def test_open_test_option_is_passed_to_worker_config(self):
        server = Mock()
        server.run.side_effect = KeyboardInterrupt
        with patch.object(sys, 'argv', self.args + ['--servo-open-test']), \
                patch('controller.LockerWorker') as worker, \
                patch('waitress.create_server', return_value=server):
            main()
        config = worker.call_args.args[1]
        self.assertEqual(config.servo_open_test_seconds, 5.0)
        self.assertFalse(config.servo_hold_open)
        self.assertEqual(config.servo_move_seconds, 1.0)
        self.assertEqual((config.open_angle, config.close_angle), (0, 90))


if __name__ == '__main__':
    unittest.main()
