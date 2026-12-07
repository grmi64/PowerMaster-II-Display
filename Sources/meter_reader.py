import queue, multiprocessing, time, math, select, termios
from powermaster_diagnostic import Link, Parser

class Reader(multiprocessing.Process):
    def __init__(self, port, events, demo=False, baud=38400):
        super().__init__(daemon=True)
        self.port, self.events, self.demo = port, events, demo
        self.stop_event = multiprocessing.Event()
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

