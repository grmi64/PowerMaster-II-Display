"""Read decoded PowerMaster II telemetry from a Station Bridge."""
import json
import math
import ssl
import sys
import re
import threading
import time
from pathlib import Path
from http.client import HTTPException
from urllib.error import URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, build_opener

DEFAULT_ADDRESS = 'http://127.0.0.1:51890'
POLL_INTERVAL = .25
STALE_AFTER = 2
MAX_RESPONSE_BYTES = 8192


def bridge_address(value):
    address = value.strip() if isinstance(value, str) else ''
    if not address or len(address) > 512 or any(c.isspace() or ord(c) < 32 for c in address):
        raise ValueError('Enter a Station Bridge address, such as http://127.0.0.1:51890.')
    if '://' not in address:
        address = 'http://' + address
    try:
        url = urlsplit(address)
        port = url.port
    except ValueError:
        raise ValueError('Enter a valid Station Bridge host and port.') from None
    if (url.scheme not in ('http', 'https') or not url.hostname or url.username is not None
            or url.path not in ('', '/') or '?' in address or '#' in address or port == 0
            or not re.fullmatch(r'[A-Za-z0-9._:\[\]-]+', url.netloc)):
        raise ValueError('Use a Station Bridge HTTP or HTTPS address with a host and optional port.')
    return urlunsplit((url.scheme, url.netloc, '', '', ''))


def shared_bridge_address():
    path = Path.home() / 'Library' / 'Application Support' / 'DX Caliber Station' / 'bridge.json'
    try:
        with path.open('rb') as stream:
            profile = json.loads(stream.read(4096))
        if type(profile.get('schema')) is int and profile['schema'] == 1:
            return bridge_address(profile.get('address'))
    except (OSError, ValueError, AttributeError):
        pass
    return None


def same_bridge_address(first, second):
    def endpoint(value):
        url = urlsplit(bridge_address(value))
        host = url.hostname
        if host in ('localhost', '127.0.0.1', '::1'):
            host = 'loopback'
        return url.scheme, host, url.port or (443 if url.scheme == 'https' else 80)
    try:
        return endpoint(first) == endpoint(second)
    except ValueError:
        return False


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class BridgeReader:
    def __init__(self, address):
        self.url = address + '/api/v1/telemetry'
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.status = 'Connecting'
        self.notice = 'Connecting to Station Bridge.'
        self.demo = False
        self.values = (0, 0, 0)
        self.frame = 0
        self.sample = None
        self.observed = None
        handlers = [ProxyHandler({}), NoRedirects()]
        if sys.platform == 'darwin':
            try:
                from truststore import SSLContext
                handlers.append(HTTPSHandler(context=SSLContext(ssl.PROTOCOL_TLS_CLIENT)))
            except ImportError:
                pass
        opener = build_opener(*handlers)
        self.thread = threading.Thread(target=self._run, args=(opener,), daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()

    def _run(self, opener):
        while not self.stop_event.is_set():
            try:
                with opener.open(self.url, timeout=1) as response:
                    body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ValueError('Station Bridge telemetry is too large.')
                data = json.loads(body)
                self._accept(data)
            except URLError as exc:
                if isinstance(exc.reason, ssl.SSLError):
                    self._set_status('Unavailable', 'Could not verify the Station Bridge certificate.')
                else:
                    self._set_status('Disconnected', 'Station Bridge is unavailable. Retrying…')
            except (OSError, HTTPException):
                self._set_status('Disconnected', 'Station Bridge is unavailable. Retrying…')
            except (ValueError, TypeError, OverflowError):
                self._set_status('Unavailable', 'Address did not return compatible PowerMaster II readings. Retrying…')
            self.stop_event.wait(POLL_INTERVAL)

    def _set_status(self, status, notice, demo=None):
        with self.lock:
            self.status, self.notice = status, notice
            if demo is not None:
                self.demo = demo

    def _accept(self, data):
        if (not isinstance(data, dict) or data.get('schema_version') != 1
                or data.get('meter_id') != 'powermaster-ii' or data.get('measurement') != 'meter_reported'):
            raise ValueError('Unsupported Station Bridge telemetry.')
        demo = data.get('demo') is True
        status = data.get('status')
        if status != 'live':
            label, notice = {
                'setup required': ('Disconnected', 'Assign PowerMaster II in Station Bridge USB setup.'),
                'connecting': ('Connecting', 'Station Bridge is connecting to PowerMaster II.'),
                'stale': ('Stale', 'Station Bridge stopped receiving valid meter readings.'),
                'disconnected': ('Disconnected', 'PowerMaster II is disconnected from Station Bridge.'),
            }.get(status, ('Unavailable', 'Waiting for valid readings from Station Bridge.'))
            self._set_status(label, notice, demo)
            return

        values = tuple(data.get(field) for field in ('forward_watts', 'reflected_watts', 'swr'))
        forward, reflected, swr = values
        if (not all(type(value) in (int, float) and math.isfinite(value) and value >= 0
                    for value in (forward, reflected))
                or (swr is not None and (type(swr) not in (int, float) or not math.isfinite(swr) or swr < 1))):
            raise ValueError('Invalid PowerMaster II measurements.')
        sequence, timestamp = data.get('sequence'), data.get('timestamp')
        if type(sequence) is not int or sequence < 0 or not isinstance(timestamp, str) or not timestamp:
            raise ValueError('Missing Station Bridge sample identity.')
        sample = (sequence, timestamp)
        with self.lock:
            if sample != self.sample:
                self.observed = time.monotonic()
                self.sample = sample
                self.frame += 1
            self.values = (forward, reflected, swr if swr is not None else 0)
            self.status, self.notice, self.demo = 'Live', '', demo

    def snapshot(self):
        with self.lock:
            age = None if self.observed is None else time.monotonic() - self.observed
            status, notice = self.status, self.notice
            if status == 'Live' and age >= STALE_AFTER:
                status, notice = 'Stale', 'Station Bridge is repeating an older meter reading.'
            return dict(status=status, notice=notice, demo=self.demo, frames=self.frame,
                        age=age, values=self.values if status == 'Live' else (0, 0, 0))
