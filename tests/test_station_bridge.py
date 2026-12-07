import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'Sources'))
from bridge_reader import bridge_address
from powermaster_web import Controller


class TelemetryServer(HTTPServer):
    payload = None


class TelemetryHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/api/v1/telemetry' or self.server.payload is None:
            self.send_error(503)
            return
        body = json.dumps(self.server.payload).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class StationBridgeTests(unittest.TestCase):
    def test_address_accepts_only_direct_web_roots(self):
        self.assertEqual(bridge_address('  bridge.local:51890/  '), 'http://bridge.local:51890')
        self.assertEqual(bridge_address('https://[::1]:51890'), 'https://[::1]:51890')
        for invalid in ('', 'file:///tmp', 'http://a:65536', 'http://x:0', 'http://user@host',
                        'http://a/other', 'http://a?', 'http://a#', 'http://a\nb'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                bridge_address(invalid)

    def wait_for(self, controller, condition):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            state = controller.snapshot()
            if condition(state):
                return state
            time.sleep(.05)
        self.fail(f'Timed out waiting for meter state: {controller.snapshot()}')

    def test_network_only_source_handles_stale_and_recovers_and_is_remembered(self):
        server = TelemetryServer(('127.0.0.1', 0), TelemetryHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        address = f'http://127.0.0.1:{server.server_port}'
        first = dict(schema_version=1, meter_id='powermaster-ii', measurement='meter_reported',
                     status='live', sequence=1, timestamp='2026-12-01T20:00:00.000000001Z',
                     demo=True, forward_watts=25.5, reflected_watts=.25, swr=1.22)
        server.payload = first
        try:
            with tempfile.TemporaryDirectory() as directory, patch('powermaster_web.ports', return_value=[]), patch('powermaster_web.Reader') as usb:
                path = pathlib.Path(directory) / 'connection.json'
                path.write_text(json.dumps(dict(port='', baud=19200, share_readings=True)))
                controller = Controller(path)
                try:
                    self.assertEqual(controller.snapshot()['source'], 'usb')
                    controller.connect_bridge(address)
                    live = self.wait_for(controller, lambda d: d['status'] == 'Live')
                    self.assertEqual(live['values'], (25.5, .25, 1.22))
                    self.assertTrue(live['demo'])
                    self.assertEqual(controller.telemetry()['forward_watts'], 25.5)
                    stale = self.wait_for(controller, lambda d: d['status'] == 'Stale')
                    self.assertGreaterEqual(stale['age'], 2)
                    self.assertEqual(stale['values'], (0, 0, 0))
                    server.payload = None
                    self.wait_for(controller, lambda d: d['status'] == 'Disconnected')
                    server.payload = dict(first, timestamp='2026-12-01T20:00:10Z', forward_watts=0,
                                          reflected_watts=0, swr=None)
                    no_rf = self.wait_for(controller, lambda d: d['status'] == 'Live')
                    self.assertEqual(no_rf['values'], (0, 0, 0))
                    self.assertIsNone(controller.telemetry()['swr'])
                    server.payload = dict(server.payload, status='stale')
                    self.wait_for(controller, lambda d: d['status'] == 'Stale')
                finally:
                    controller.disconnect()
                controller = Controller(path)
                try:
                    self.assertEqual(controller.snapshot()['source'], 'bridge')
                    self.assertEqual(controller.snapshot()['bridge_address'], address)
                    self.assertEqual(controller.snapshot()['baud'], 19200)
                    usb.assert_not_called()
                    usb.return_value.is_alive.return_value = False
                    controller.connect('/dev/cu.test', 19200)
                    self.assertEqual(controller.snapshot()['source'], 'usb')
                    usb.assert_called_once()
                finally:
                    controller.disconnect()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
