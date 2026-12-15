"""Exercise the real process boundary without opening any USB or Bridge connection."""
import os
import pathlib
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'Sources'))
from meter_reader import Reader, StopFlag
from powermaster_diagnostic import Parser, crc8
from powermaster_web import Controller


class BurstReader(Reader):
    def run(self):
        payload = b'D,25.0,0.15,1.17,0;0;0;0;0' + b'0' * 275
        frame = b'\x02' + payload + b'\x03' + ('%02X' % crc8(payload)).encode() + b'\r\n'
        values, flags, crc, text = Parser().feed(frame)[0]
        self.emit('status', 'Connecting')
        self.emit('notice', 'Test notice')
        for count in range(1, 2501):
            self.emit('reading', (values, flags, crc, text, count, 1, 2, time.time() - 10))
        self.emit('counts', (3, 4))


class InterruptedReader(Reader):
    def run(self):
        self.events.lock.acquire()
        self.events.buffer[:3] = b'bad'
        self.events.length.value = 3
        os._exit(7)


class USBBacklogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name, value in [('ports', []), ('shared_bridge_address', '')]:
            mock = patch('powermaster_web.' + name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.c = Controller(pathlib.Path(folder.name) / 'settings.json', port='')

    def bounded(self, fn):
        results = queue.Queue()
        def run():
            try:
                results.put(fn())
            except Exception as exc:
                results.put(exc)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive(), 'Blocked waiting for a USB update')
        result = results.get_nowait()
        if isinstance(result, Exception):
            raise result
        return result

    def finish_reader(self, reader_type):
        worker = reader_type('', self.c.events, demo=True)
        worker.start()
        worker.join(5)
        if worker.is_alive():
            worker.kill()
            worker.join(2)
            self.fail('Writer needed the display to drain a backlog before exit')
        return worker

    def test_unattended_burst_preserves_latest_sample_age_notice_and_counts(self):
        worker = self.finish_reader(BurstReader)
        self.assertEqual(worker.exitcode, 0)
        self.c.worker = worker
        self.c.demo = True  # suppress automatic recovery in this test
        s = self.bounded(self.c.snapshot)
        self.assertEqual((s['frames'], s['status']), (2500, 'Live'))
        self.assertEqual((s['malformed'], s['crc_failures']), (3, 4))
        self.assertEqual(s['notice'], 'Test notice')
        self.assertGreaterEqual(s['age'], 10)
        self.assertIsNone(self.c.telemetry()['forward_watts'])
        self.bounded(self.c.disconnect)

    def test_interrupted_publication_does_not_block_watchdog_or_recovery(self):
        self.c.worker = self.finish_reader(InterruptedReader)
        self.assertEqual(self.c.worker.exitcode, 7)
        old = self.c.events
        self.assertEqual(self.bounded(self.c.snapshot)['status'], 'Reconnecting')
        self.c.recovery_due = time.time() - 1
        with patch('powermaster_web.Reader') as factory:
            factory.return_value.is_alive.return_value = False
            self.bounded(self.c.snapshot)
            factory.assert_called_once()
            self.assertIsNot(old, self.c.events)
            self.assertIsNone(self.c.last)
            self.c.events.put(('reading', ([0, 0, 0], '', '', '', 1, 0, 0, time.time())))
            self.assertEqual(self.c.telemetry()['forward_watts'], 0)
            self.bounded(self.c.disconnect)

    def test_disconnect_abandons_unfinished_write_and_discards_old_data(self):
        old = self.c.events
        with old.lock:
            self.assertEqual(self.bounded(self.c.snapshot)['frames'], 0)
            self.bounded(self.c.disconnect)
        old.put(('notice', 'obsolete'))
        self.assertEqual(self.c.snapshot()['notice'], '')

    def test_error_after_reading_takes_precedence(self):
        self.c.events.put(('reading', ([10, 1, 2], '', '', '', 1, 0, 0, time.time())))
        self.c.events.put(('status', 'Reconnecting'))
        self.assertEqual(self.c.snapshot()['status'], 'Reconnecting')
        self.assertIsNone(self.c.telemetry()['forward_watts'])

    def test_stop_after_parent_exit(self):
        with patch('meter_reader.multiprocessing.parent_process') as parent:
            parent.return_value.is_alive.return_value = False
            self.assertTrue(StopFlag().wait(0))


if __name__ == '__main__':
    unittest.main()
