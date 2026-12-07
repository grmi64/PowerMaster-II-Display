"""Browse the local Bonjour domain for Station Bridge HTTP endpoints."""
import ctypes as c
import ipaddress
import re
import selectors
import socket
import sys
import time

SERVICE_TYPE = b'_dxcsb._tcp'
DOMAIN = b'local.'
LOCAL_ONLY = 0xffffffff
ADD = 2
PRIVATE_IPV4 = tuple(ipaddress.IPv4Network(cidr) for cidr in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
BROWSE_REPLY = c.CFUNCTYPE(None, c.c_void_p, c.c_uint32, c.c_uint32, c.c_int32,
                          c.c_char_p, c.c_char_p, c.c_char_p, c.c_void_p)
RESOLVE_REPLY = c.CFUNCTYPE(None, c.c_void_p, c.c_uint32, c.c_uint32, c.c_int32,
                           c.c_char_p, c.c_char_p, c.c_uint16, c.c_uint16, c.c_void_p, c.c_void_p)


def bonjour_library():
    api = c.CDLL('/usr/lib/libSystem.B.dylib')
    ref = c.c_void_p
    signatures = {
        'DNSServiceBrowse': (c.c_int32, c.POINTER(ref), c.c_uint32, c.c_uint32,
                             c.c_char_p, c.c_char_p, BROWSE_REPLY, c.c_void_p),
        'DNSServiceResolve': (c.c_int32, c.POINTER(ref), c.c_uint32, c.c_uint32,
                              c.c_char_p, c.c_char_p, c.c_char_p, RESOLVE_REPLY, c.c_void_p),
        'DNSServiceRefSockFD': (c.c_int, ref),
        'DNSServiceProcessResult': (c.c_int32, ref),
        'DNSServiceRefDeallocate': (None, ref),
    }
    for name, (result, *args) in signatures.items():
        function = getattr(api, name)
        function.restype = result
        function.argtypes = args
    return api


def endpoint(host, port, *, local, txt=b''):
    metadata = {}
    while txt:
        size, txt = txt[0], txt[1:]
        if size > len(txt):
            return None
        field, txt = txt[:size], txt[size:]
        key, _, value = field.partition(b'=')
        metadata[key.lower()] = value
    if b'scheme' in metadata:
        if metadata[b'scheme'] != b'https' or not port or local:
            return None
        try:
            ip = ipaddress.IPv4Address(metadata.get(b'ip', b'').decode('ascii'))
        except ValueError:
            return None
        if not any(ip in network for network in PRIVATE_IPV4):
            return None
        return f'https://{ip}:{port}'

    host = host.rstrip(b'.').lower()
    if not port:
        return None
    if local and host == b'localhost':
        return f'http://localhost:{port}'
    if not re.fullmatch(rb'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+local', host):
        return None
    return f"http://{host.decode('ascii')}:{port}"


def check_bonjour(code):
    if code:
        raise ValueError(f'Bonjour discovery is unavailable ({code}). '
                         'Check Local Network access for DX Caliber or enter the address manually.')


def process_replies(api, refs, timeout):
    with selectors.DefaultSelector() as selector:
        for ref in refs:
            fd = api.DNSServiceRefSockFD(ref)
            if fd >= 0:
                selector.register(fd, selectors.EVENT_READ, ref)
        deadline = time.monotonic() + timeout
        while selector.get_map() and time.monotonic() < deadline:
            for key, _ in selector.select(max(0, deadline - time.monotonic())):
                check_bonjour(api.DNSServiceProcessResult(key.data))


def discover():
    if sys.platform != 'darwin':
        raise ValueError('Bonjour discovery is available on macOS. Enter the Bridge address manually.')
    api = bonjour_library()
    instances = {}
    results = {}
    browsed = c.c_void_p()
    pending = []

    @BROWSE_REPLY
    def on_browse(_ref, flags, interface, error, name, service_type, domain, _context):
        if error:
            instances[None] = error
        elif name and service_type and service_type.rstrip(b'.') == SERVICE_TYPE and domain == DOMAIN:
            key = (interface, name, service_type, domain)
            if flags & ADD:
                if len(instances) < 32:
                    instances[key] = True
            else:
                instances.pop(key, None)

    check_bonjour(api.DNSServiceBrowse(c.byref(browsed), 0, 0, SERVICE_TYPE, DOMAIN, on_browse, None))
    try:
        process_replies(api, [browsed], 1.8)
        check_bonjour(instances.pop(None, 0))
        for interface, name, service_type, domain in instances:
            ref = c.c_void_p()

            @RESOLVE_REPLY
            def on_resolve(_ref, _flags, _resolved_interface, error, _fullname, host, port,
                           _txt_length, _txt, _context, name=name, interface=interface):
                if error or not host:
                    return
                local = interface == LOCAL_ONLY
                txt = c.string_at(_txt, _txt_length) if _txt and _txt_length <= 1024 else b''
                address = endpoint(host, socket.ntohs(port), local=local, txt=txt)
                if address:
                    label = name.decode('utf-8', errors='replace')
                    results[(label, address)] = {'name': label, 'address': address, 'local': local}

            if not api.DNSServiceResolve(c.byref(ref), 0, interface, name, service_type, domain,
                                         on_resolve, None):
                pending.append((ref, on_resolve))
        if pending:
            process_replies(api, [ref for ref, _ in pending], 1.2)
    finally:
        for ref, _ in pending:
            api.DNSServiceRefDeallocate(ref)
        api.DNSServiceRefDeallocate(browsed)
    return sorted(results.values(), key=lambda row: (not row['local'], row['name'].casefold(), row['address']))
