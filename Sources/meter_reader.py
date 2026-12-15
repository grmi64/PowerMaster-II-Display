import json, multiprocessing, time, math, select, termios
from powermaster_diagnostic import Link, Parser

class MeterUpdates:
    """One reader, one display. Keep only the newest update of each kind."""
    def __init__(self):
        self.lock = multiprocessing.Lock()
        # Even escaped ASCII payloads and notices fit together at the parser limit.
        self.buffer = multiprocessing.RawArray('c', 128 * 1024)
        self.length = multiprocessing.RawValue('i', 0)

    def _pending(self):
        return json.loads(self.buffer[:self.length.value]) if self.length.value else {}

    def put(self, event):
        kind, data = event
        if not self.lock.acquire(timeout=.5):
            raise TimeoutError('Meter display did not release the update buffer.')
        try:
            pending = self._pending()
            # Preserve order: a disconnect after a reading must win, and a
            # new valid reading after Connecting must restore Live.
            pending.pop(kind, None)
            pending[kind] = data
            encoded = json.dumps(pending, separators=(',', ':')).encode()
            if len(encoded) > len(self.buffer):
                raise ValueError('Meter update exceeds the display buffer.')
            self.buffer[:len(encoded)] = encoded
            self.length.value = len(encoded)
        finally:
            self.lock.release()

    def take(self):
        # A terminated writer can leave the lock held. Never wait for it.
        # Recovery replaces the entire buffer before starting another reader.
        if not self.lock.acquire(False):
            return ()
        try:
            pending = self._pending()
            self.length.value = 0
            return pending.items()
        finally:
            self.lock.release()


class StopFlag:
    """One-way request; setting it cannot block behind a dead child."""
    def __init__(self):
        self.requested = multiprocessing.RawValue('b', 0)

    def set(self):
        self.requested.value = 1

    def is_set(self):
        parent = multiprocessing.parent_process()
        return bool(self.requested.value) or (parent is not None and not parent.is_alive())

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while not self.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(.025, remaining))
        return True


class Reader(multiprocessing.Process):
    def __init__(self, port, events, demo=False, baud=38400):
        super().__init__(daemon=True)
        self.port, self.events, self.demo = port, events, demo
        self.stop_event = StopFlag()
        self.baud = baud

    def emit(self, kind, value):
        self.events.put((kind, value))

    @staticmethod
    def explain(exc):
        import errno
        code = getattr(exc, 'errno', None)
        if isinstance(exc, termios.error) and exc.args and exc.args[0] == errno.EINVAL:
            return 'macOS could not configure the meter USB connection. Unplug the PowerMaster USB cable, wait a few seconds, reconnect it, then click Connect / Apply. If it still fails, check that the selected USB port and baud match the meter.'
        if code == errno.ENOENT:
            return 'Saved USB port is unavailable. Plug in the meter, or refresh and select its port.'
        if code in (errno.EACCES, errno.EPERM):
            return 'Access to the serial port was denied. Check macOS permissions and close other meter software.'
        if code == errno.EBUSY:
            return 'Serial port is busy. Close the other meter reader and reconnect.'
        return str(exc)

    def run(self):
        link = Link(self.port, self.baud)
        parser = Parser()
        count = 0
        started = time.monotonic()
        try:
            while not self.stop_event.is_set():
                if self.demo:
                    active = int(time.monotonic()-started) % 12 < 8
                    fwd = 25 + math.sin(time.monotonic()) if active else 0
                    self.emit('reading', ((fwd,.15,1.17) if active else (0,0,0), '0;0;0;0;0', '--', 'SIMULATION', count, 0, 0, time.time()))
                    count += 1
                    self.stop_event.wait(.2)
                    continue
                try:
                    self.emit('status', 'Connecting')
                    link.connect()
                    parser.buffer.clear()
                    last = time.monotonic()
                    while not self.stop_event.is_set():
                        ready,_,_ = select.select([link.fd],[],[],.1)
                        if ready:
                            import os
                            try:data = os.read(link.fd,4096)
                            except (BlockingIOError,InterruptedError):
                                self.stop_event.wait(.02)
                                continue
                            if not data:
                                # Empty nonblocking reads are not proof of USB removal.
                                self.stop_event.wait(.02)
                                continue
                            for values, flags, crc, raw in parser.feed(data):
                                if values is None:
                                    self.emit('notice',raw)
                                else:
                                    last = time.monotonic()
                                    count += 1
                                    self.emit('reading',(values,flags,crc,raw,count,parser.bad,parser.crc_bad,time.time()))
                            self.emit('counts',(parser.bad,parser.crc_bad))
                except Exception as exc:
                    self.emit('status','Reconnecting')
                    self.emit('notice',self.explain(exc))
                finally:
                    link.close()
                return  # Parent watchdog owns the bounded retry budget.
        finally:
            link.close()

