#!/usr/bin/env python3
"""Local PowerMaster II display and connection controller."""
import multiprocessing
import argparse
import glob
import json
import os
import signal
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from meter_reader import MeterUpdates, Reader
from station_bridge_discovery import discover
from bridge_reader import BridgeReader, DEFAULT_ADDRESS, bridge_address, same_bridge_address, shared_bridge_address
HTML = Path(__file__).with_name('powermaster_ui.html').read_text()
DISPLAY_JS = Path(__file__).with_name('display.js').read_text()
BAUDS = (9600,19200,38400)

def ports():
    return sorted(set(glob.glob('/dev/cu.usbserial*')+glob.glob('/dev/cu.usbmodem*')))

class Controller:
    def __init__(self, settings, demo=False, port=None, baud=None):
        self.settings, self.demo, self.worker = settings, demo, None
        self.bridge = None
        self.bridge_scan = {'state': 'idle', 'bridges': []}
        saved = {}
        try:saved=json.loads(settings.read_text())
        except (OSError,ValueError):pass
        if not isinstance(saved, dict): saved = {}
        self.share_readings = saved.get('share_readings',False) is True
        self.source = 'bridge' if saved.get('source') == 'bridge' and port is None and not demo else 'usb'
        self.manual_bridge_address = saved.get('manual_bridge_address', saved.get('bridge_address')) or DEFAULT_ADDRESS
        self.shared_bridge_address = shared_bridge_address() or saved.get('last_shared_bridge_address') or ''
        self.bridge_address_mode = saved.get('bridge_address_mode')
        if self.bridge_address_mode not in ('follow', 'manual'):
            matches = same_bridge_address(self.manual_bridge_address, self.shared_bridge_address)
            self.bridge_address_mode = 'follow' if self.shared_bridge_address and (matches or not saved.get('bridge_address')) else 'manual'
        self.bridge_address = self.manual_bridge_address
        self.shared_checked = time.monotonic()
        available=ports()
        self.port=port if port is not None else saved.get('port',available[0] if len(available)==1 else '')
        self.baud=baud or saved.get('baud',38400)
        if self.baud not in BAUDS:self.baud=38400
        self.reset()
        self.recovery_attempts=0;self.recovery_due=None;self.stable_since=None;self.attempt_started=time.time()
        if self.source == 'bridge':
            try:
                self.connect_bridge(self.manual_bridge_address, save=self.bridge_address_mode == 'follow', mode=self.bridge_address_mode)
            except (ValueError, OSError) as exc:
                self.state['notice'] = str(exc)
        elif self.port or self.demo:
            self.connect(self.port,self.baud,save=False)

    def reset(self):
        self.events=MeterUpdates();self.last=None
        self.state=dict(status='Disconnected',values=[0,0,0],notice='',frames=0,crc_failures=0,malformed=0,port=self.port,baud=self.baud,demo=self.demo,checksum='—',payload='—',status_fields='—')

    def disconnect(self):
        if self.bridge:
            self.bridge.stop()
            self.bridge = None
        if self.worker:
            self.worker.stop_event.set();self.worker.join(timeout=2)
            if self.worker.is_alive():
                self.worker.terminate();self.worker.join(timeout=1)
                if self.worker.is_alive():raise RuntimeError('USB driver is not responding. Unplug the meter USB cable and try again.')
            self.worker=None
        self.reset()

    def connect(self,port,baud,save=True):
        if baud not in BAUDS:raise ValueError('Select a supported baud rate.')
        if not self.demo and (not isinstance(port,str) or not port.startswith('/dev/cu.') or '/' in port[8:]):
            raise ValueError('Select a valid /dev/cu. serial port.')
        self.disconnect()
        self.source = 'usb'
        self.port,self.baud=port,baud
        self.state.update(port=port,baud=baud)
        self.recovery_attempts=0;self.recovery_due=None;self.stable_since=None;self.attempt_started=time.time()
        if save:
            self.save_settings()
        self.worker=Reader(port,self.events,self.demo,baud)
        self.state['status']='Connecting';self.worker.start()

    def connect_bridge(self, address, save=True, mode='manual'):
        shared = self.shared_bridge_address
        if mode == 'follow':
            shared = shared_bridge_address() or shared
            if not shared:
                raise ValueError('Save a Station Bridge address in DX Caliber first, or choose Manual address.')
            address = shared
        elif mode != 'manual':
            raise ValueError('Choose how to get the Station Bridge address.')
        address = bridge_address(address)
        previous = (self.source, self.bridge_address, self.bridge_address_mode,
                    self.manual_bridge_address, self.shared_bridge_address)
        self.disconnect()
        self.source, self.bridge_address, self.bridge_address_mode = 'bridge', address, mode
        if mode == 'manual':
            self.manual_bridge_address = address
        self.shared_bridge_address = shared
        if save:
            try:
                self.save_settings()
            except OSError:
                (self.source, self.bridge_address, self.bridge_address_mode,
                 self.manual_bridge_address, self.shared_bridge_address) = previous
                raise
        self.bridge = BridgeReader(address)

    def refresh_shared_bridge(self):
        now = time.monotonic()
        if now - self.shared_checked < 2:
            return
        self.shared_checked = now
        address = shared_bridge_address()
        if not address or address == self.shared_bridge_address:
            return
        self.shared_bridge_address = address
        if self.source == 'bridge' and self.bridge and self.bridge_address_mode == 'follow':
            self.connect_bridge(address, save=False, mode='follow')
            try:
                self.save_settings()
            except OSError:
                pass

    def save_settings(self):
        self.settings.parent.mkdir(parents=True,exist_ok=True)
        tmp=self.settings.with_suffix('.tmp')
        tmp.write_text(json.dumps(dict(port=self.port, baud=self.baud, share_readings=self.share_readings,
                                      source=self.source, bridge_address=self.bridge_address,
                                      bridge_address_mode=self.bridge_address_mode,
                                      manual_bridge_address=self.manual_bridge_address,
                                      last_shared_bridge_address=self.shared_bridge_address)))
        tmp.replace(self.settings)

    def find_bridges(self):
        if self.bridge_scan['state'] == 'scanning':
            return
        self.bridge_scan = {'state': 'scanning', 'bridges': []}

        def scan():
            try:
                self.bridge_scan = {'state': 'done', 'bridges': discover()}
            except (OSError, ValueError) as exc:
                self.bridge_scan = {'state': 'error', 'bridges': [], 'message': str(exc)}

        threading.Thread(target=scan, name='station-bridge-discovery', daemon=True).start()

    def set_sharing(self, enabled):
        if type(enabled) is not bool:raise ValueError('Choose whether to share readings.')
        previous=self.share_readings
        self.share_readings=enabled
        try:self.save_settings()
        except OSError:
            self.share_readings=previous
            raise

    def telemetry(self):
        state=self.snapshot()
        age=state['age']
        live=state['status']=='Live' and age is not None and age<2
        values=state['values']
        return dict(schema_version=1,meter_id='powermaster-ii',model='PowerMaster II',
                    sequence=state['frames'],timestamp=None if age is None else time.time()-age,
                    age_seconds=age,status='live' if live else 'disconnected' if not state['connected'] or (self.source == 'bridge' and state['status'] == 'Disconnected') else 'stale',
                    forward_watts=values[0] if live else None,reflected_watts=values[1] if live else None,
                    swr=values[2] if live and values[0]>0 and values[2]>=1 else None,
                    measurement='meter_reported',demo=state['demo'])

    def recover_if_needed(self):
        # Meter-only watchdog. No radio/CAT access. Manual Connect resets the budget.
        if not self.worker or self.demo:return
        now=time.time();fresh=self.last is not None and now-self.last<2 and self.state['status']=='Live'
        if fresh:
            self.recovery_due=None
            if self.stable_since is None:self.stable_since=now
            if now-self.stable_since>=30:self.recovery_attempts=0
            return
        self.stable_since=None
        if now-max(self.last or 0,self.attempt_started)<8 and self.worker.is_alive():return
        if self.recovery_attempts>=3:
            self.state.update(status='Recovery stopped',notice='Automatic recovery stopped after 3 attempts. Check that the PowerMaster is on. Unplug its USB cable, wait a few seconds, reconnect it, then click Connect / Apply. If it still fails, check the selected USB port and baud rate.')
            return
        if self.recovery_due is None:
            self.recovery_due=now+(2,5,10)[self.recovery_attempts]
            self.state.update(status='Reconnecting',notice='Reconnecting meter · attempt %d of 3…'%(self.recovery_attempts+1))
            return
        if now<self.recovery_due:return
        self.worker.stop_event.set()
        if self.worker.is_alive():self.worker.terminate()
        self.worker.join(timeout=.1)
        if self.worker.is_alive():
            self.recovery_attempts=3
            self.state.update(status='Recovery stopped',notice='USB driver is not responding. Reconnect the meter USB cable, then click Connect / Apply.')
            return
        self.events=MeterUpdates()
        self.last=None
        self.recovery_attempts+=1;self.recovery_due=None;self.attempt_started=now
        self.state.update(status='Reconnecting',notice='Reconnecting meter · attempt %d of 3…'%self.recovery_attempts)
        self.worker=Reader(self.port,self.events,self.demo,self.baud);self.worker.start()

    def snapshot(self):
        self.refresh_shared_bridge()
        connection = dict(source=self.source, bridge_address=self.bridge_address,
                          bridge_address_mode=self.bridge_address_mode, manual_bridge_address=self.manual_bridge_address,
                          shared_bridge_address=self.shared_bridge_address, bridge_scan=self.bridge_scan, ports=ports(), share_readings=self.share_readings)
        if self.source == 'bridge':
            reading = self.bridge.snapshot() if self.bridge else dict(age=None, demo=False)
            return dict(self.state, **connection, connected=self.bridge is not None) | reading
        for kind,data in self.events.take():
            if kind=='reading':
                values,flags,crc,raw,count,bad,crc_bad,observed=data
                self.state.update(status='Live',values=values,status_fields=flags,checksum=crc,payload=raw,frames=count,malformed=bad,crc_failures=crc_bad)
                self.last=observed
            elif kind=='status':self.state['status']=data
            elif kind=='notice':self.state['notice']=data
            elif kind=='counts':self.state.update(malformed=data[0],crc_failures=data[1])
        self.recover_if_needed()
        return dict(self.state,age=None if self.last is None else max(0,time.time()-self.last),connected=self.worker is not None, **connection)

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--port');ap.add_argument('--baud',type=int,choices=BAUDS)
    ap.add_argument('--settings',type=Path,default=Path.home()/'Library'/'Application Support'/'com.grmi64.PowerMasterIIDisplay'/'connection.json')
    ap.add_argument('--http-port',type=int,default=0)
    ap.add_argument('--demo',action='store_true');ap.add_argument('--no-browser',action='store_true')
    ap.add_argument('--parent-pid',type=int)
    args=ap.parse_args()
    if args.parent_pid is not None and args.parent_pid != os.getppid():return
    stopping = False
    def stop_service(signum, frame):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop_service)
    controller=Controller(args.settings,args.demo,args.port,args.baud)
    token=secrets.token_urlsafe(24)
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(2)
        def log_message(self,*a):pass
        def reply(self,body,status=200,mime='application/json'):
            if not isinstance(body,bytes):body=json.dumps(body).encode()
            self.send_response(status);self.send_header('Content-Type',mime);self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def do_GET(self):
            if self.headers.get('Host') != '127.0.0.1:%s'%self.server.server_port:
                self.send_error(403);return
            if self.path=='/api/v1/telemetry':
                if not controller.share_readings:self.reply({'error':'Sharing is disabled in PowerMaster II Display.'},403)
                else:self.reply(controller.telemetry())
                return
            if self.path=='/'+token+'/':self.reply(HTML.encode(),mime='text/html; charset=utf-8')
            elif self.path=='/'+token+'/display.js':self.reply(DISPLAY_JS.encode(),mime='text/javascript; charset=utf-8')
            elif self.path=='/'+token+'/state':self.reply(controller.snapshot())
            else:self.send_error(404)
        def do_POST(self):
            if self.path!='/'+token+'/connection' or self.headers.get('X-Meter-Token')!=token:
                self.send_error(403);return
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<4096:raise ValueError('Invalid request size')
                data=json.loads(self.rfile.read(length))
                if data.get('action')=='sharing':controller.set_sharing(data.get('enabled'))
                elif data.get('action')=='disconnect':controller.disconnect()
                elif data.get('action')=='find-bridge':controller.find_bridges()
                elif data.get('action') == 'connect':
                    source = data.get('source', 'usb')
                    if source == 'bridge':
                        controller.connect_bridge(data.get('bridge_address'), mode=data.get('bridge_address_mode', 'manual'))
                    elif source == 'usb':
                        controller.connect(data.get('port'), int(data.get('baud', 0)))
                    else:
                        raise ValueError('Choose Local USB or Station Bridge.')
                else:raise ValueError('Unknown connection action')
                self.reply(controller.snapshot())
            except (ValueError,TypeError,OSError,RuntimeError) as exc:self.reply(dict(error=str(exc)),400)
    class MeterServer(HTTPServer):
        def service_actions(self):
            if stopping or (args.parent_pid is not None and args.parent_pid != os.getppid()):
                raise KeyboardInterrupt
            controller.snapshot()
    server=MeterServer(('127.0.0.1',args.http_port),Handler)
    url=f'http://127.0.0.1:{server.server_port}/{token}/'
    print('PowerMaster II graphical display:',url,flush=True)
    if not args.no_browser:webbrowser.open(url)
    try:server.serve_forever(poll_interval=.2)
    except KeyboardInterrupt:pass
    finally:server.server_close();controller.disconnect()
if __name__=='__main__':
    multiprocessing.freeze_support()
    main()
