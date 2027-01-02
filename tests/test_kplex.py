#!/usr/bin/env python3
"""Functional tests for kplex.  See README.md in this directory."""

import atexit
import errno
import grp
import os
import random
import re
import resource
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
KPLEX = os.path.abspath(os.environ.get('KPLEX', os.path.join(HERE, '..', 'kplex')))
VALGRIND = None if os.environ.get('KPLEX_NO_VALGRIND') else shutil.which('valgrind')
VALGRIND_OPTS = ['--quiet', '--leak-check=full', '--error-exitcode=99']
VALGRIND_VERSION = ''


def _old_valgrind_suppressions():
    """Valgrind < 3.9 misreads newer system libraries; ignore errors in them"""
    kinds = ['Cond'] + ['%s%d' % (k, n) for k in ('Value', 'Addr')
                        for n in (1, 2, 4, 8)]
    params = ['mmap2(start)', 'mmap2(length)', 'mmap2(offset)', 'mmap(start)',
              'mmap(length)', 'mmap(offset)', 'openat(filename)',
              'open(filename)', 'set_tls(addr)']
    entries = []
    # Not /usr/lib/*: that also hides errors in valgrind's own vgpreload_*
    for obj in ('/lib/*', '/usr/lib/*-linux-gnu*/*'):
        entries += ['{\n sys\n Memcheck:%s\n obj:%s\n}' % (k, obj) for k in kinds]
        entries += ['{\n sys\n Memcheck:Param\n %s\n obj:%s\n}' % (p, obj)
                    for p in params]
        # Uninitialised values reaching valgrind's malloc etc. from libc
        entries += ['{\n vg\n Memcheck:%s\n obj:*/vgpreload_memcheck*\n ...\n'
                    ' obj:%s\n}' % (k, obj) for k in kinds if k[0] != 'A']
    fd, path = tempfile.mkstemp(prefix='kplex-vg', suffix='.supp')
    with os.fdopen(fd, 'w') as f:
        f.write('\n'.join(entries) + '\n')
    atexit.register(os.remove, path)
    return path


if VALGRIND:
    VALGRIND_VERSION = subprocess.run([VALGRIND, '--version'], capture_output=True,
                                      text=True).stdout.strip()
    _m = re.search(r'(\d+)\.(\d+)', VALGRIND_VERSION)
    if _m and (int(_m.group(1)), int(_m.group(2))) >= (3, 9):
        VALGRIND_OPTS += ['--show-leak-kinds=definite',
                          '--errors-for-leak-kinds=definite']
    else:
        VALGRIND_OPTS += ['--show-possibly-lost=no',
                          '--suppressions=' + _old_valgrind_suppressions()]
SLOW = 15 if VALGRIND else 1
TIMEOUT = 5 * SLOW
# How long to wait to be sure unwanted data hasn't arrived
QUIET = 0.5 * SLOW


def checksum(body):
    c = 0
    for ch in body:
        c ^= ord(ch)
    return '%02X' % c


def sentence(body, start='$'):
    return '%s%s*%s' % (start, body, checksum(body))


def tagblock(body):
    return '\\%s*%s\\' % (body, checksum(body))


PROBE_PREFIX = '$PKPLX,probe,'


def probe(n):
    return sentence('PKPLX,probe,%d' % n)


TAG_RE = re.compile(r'^\\(?P<body>[^*\\]*)\*(?P<cs>[0-9A-F]{2})\\(?P<sen>[$!].*)$')


def is_probe(line):
    """Sync probe, with or without a TAG block in front"""
    m = TAG_RE.match(line)
    return (m.group('sen') if m else line).startswith(PROBE_PREFIX)


GGA = sentence('GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,')
GLL = sentence('GPGLL,4916.45,N,12311.12,W,225444,A')
RMC = sentence('GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W')
DBT = sentence('SDDBT,0036.8,f,0011.2,M,0006.1,F')
MWV = sentence('IIMWV,045.0,R,12.6,N,A')
VDM = sentence('AIVDM,1,1,,A,13aEOK?P00PD2wVMdLDRhgvL289?,0', start='!')
GSV = sentence('GLGSV,1,1,04,65,45,123,40,66,30,200,35,,,,,,,,')
PGRMZ = sentence('PGRMZ,246,f,3')
PAYLOAD = [GGA, GLL, RMC, DBT, MWV, VDM, GSV, PGRMZ]

# TAG block examples from the NMEA-0183 v4 reference (corrected checksums)
TAG_S_C = tagblock('s:GP0001,c:1700000000')
TAG_G = tagblock('g:1-2-1234')
TAG_S_C_AI = tagblock('s:AI0001,c:1700000000')
AIVDM_2_1 = sentence(
    'AIVDM,2,1,3,A,55?MbV02;H;s<HtKR20EHE:0@T4@Dn2222222216L961O5Gf0NSQEp6ClRp8,0',
    start='!')
AIVDM_2_2 = sentence('AIVDM,2,2,3,A,88888888880,2', start='!')


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ''


def _parse_ip():
    ifs = {}
    for line in _run(['ip', '-o', 'link', 'show']).splitlines():
        m = re.match(r'\d+:\s+([^:@\s]+)[^:]*:\s+<([^>]*)>', line)
        if m:
            ifs[m.group(1)] = {'flags': set(m.group(2).split(',')), 'addrs': []}
    for line in _run(['ip', '-o', '-4', 'addr', 'show']).splitlines():
        m = re.match(r'\d+:\s+(\S+)\s+inet (\d+\.\d+\.\d+\.\d+)/\d+'
                     r'(?: brd (\d+\.\d+\.\d+\.\d+))?', line)
        if m and m.group(1) in ifs:
            ifs[m.group(1)]['addrs'].append((m.group(2), m.group(3)))
    return ifs


def _parse_ifconfig():
    ifs = {}
    cur = None
    for line in _run(['ifconfig']).splitlines():
        m = re.match(r'^(\S+?):? .*?flags=\S*<([^>]*)>', line)
        if m:
            cur = ifs[m.group(1)] = {'flags': set(m.group(2).split(',')),
                                     'addrs': []}
            continue
        m = re.match(r'^(\S+?):?\s+Link encap', line)   # old net-tools
        if m:
            cur = ifs[m.group(1)] = {'flags': set(), 'addrs': []}
            continue
        if cur is None:
            continue
        m = re.match(r'^\s+((?:[A-Z]+ )+)\s*MTU', line)  # old net-tools flags
        if m:
            cur['flags'] |= set(m.group(1).split())
        m = re.search(r'inet (?:addr:)?(\d+\.\d+\.\d+\.\d+)'
                      r'(?:.*?(?:broadcast|Bcast:)\s*(\d+\.\d+\.\d+\.\d+))?', line)
        if m:
            cur['addrs'].append((m.group(1), m.group(2)))
    return ifs


def interfaces():
    if sys.platform.startswith('linux'):
        return _parse_ip() or _parse_ifconfig()
    return _parse_ifconfig() or _parse_ip()


def _pick_interfaces():
    """Return (loopback, broadcast, multicast) interfaces.  Multicast
    uses loopback where it supports multicast (macOS); Linux lo does not."""
    want = os.environ.get('KPLEX_TEST_IFACE')
    ifs = interfaces()
    lo = bcast = mcast = None
    for name, info in ifs.items():
        fl = info['flags']
        if 'LOOPBACK' in fl:
            lo = lo or name
            if 'MULTICAST' in fl and 'UP' in fl and info['addrs'] and not want:
                mcast = mcast or (name, info['addrs'][0][0])
    for name, info in ifs.items():
        fl = info['flags']
        if want and name != want:
            continue
        if 'LOOPBACK' in fl or 'UP' not in fl or not info['addrs']:
            continue
        if bcast is None and 'BROADCAST' in fl:
            for addr, b in info['addrs']:
                if b:
                    bcast = (name, addr, b)
                    break
        if mcast is None and 'MULTICAST' in fl:
            mcast = (name, info['addrs'][0][0])
    return lo, bcast, mcast


LOOPBACK_IF, BCAST_IF, MCAST_IF = _pick_interfaces()


def free_port(kind=socket.SOCK_STREAM):
    """Free for both TCP and UDP"""
    for _ in range(100):
        s = socket.socket(socket.AF_INET, kind)
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
        s.close()
        other = socket.socket(socket.AF_INET,
                              socket.SOCK_DGRAM if kind == socket.SOCK_STREAM
                              else socket.SOCK_STREAM)
        try:
            other.bind(('0.0.0.0', port))
        except OSError:
            continue
        finally:
            other.close()
        return port
    raise RuntimeError('no free port')


def mcast_group():
    return '239.255.%d.%d' % (random.randint(1, 254), random.randint(1, 254))


def set_reuse(sock):
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, 'SO_REUSEPORT'):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)


class Collector:

    def __init__(self, name):
        self.name = name
        self.cond = threading.Condition()
        self.buf = b''
        self.raw = []
        self.eof = False

    def feed(self, data):
        with self.cond:
            self.buf += data
            while b'\n' in self.buf:
                line, self.buf = self.buf.split(b'\n', 1)
                self.raw.append(line.decode('latin-1') + '\n')
            self.cond.notify_all()

    def set_eof(self):
        with self.cond:
            self.eof = True
            self.cond.notify_all()

    @property
    def lines(self):
        with self.cond:
            return [l.rstrip('\r\n') for l in self.raw]

    @property
    def data(self):
        return [l for l in self.lines if not is_probe(l)]

    def wait_for(self, pred, timeout):
        deadline = time.time() + timeout
        with self.cond:
            while True:
                lines = [l.rstrip('\r\n') for l in self.raw]
                if pred(lines):
                    return True
                left = deadline - time.time()
                if left <= 0:
                    return False
                self.cond.wait(left)

    def wait_data(self, n, timeout=None):
        return self.wait_for(lambda ls: len([l for l in ls if not is_probe(l)]) >= n,
                             TIMEOUT if timeout is None else timeout)


class ReaderThread(threading.Thread):

    def __init__(self, collector, readfn, fileno):
        super().__init__(daemon=True)
        self.collector = collector
        self.readfn = readfn
        self.fileno = fileno
        self.stopping = False
        self.start()

    def run(self):
        try:
            while not self.stopping:
                r, _, _ = select.select([self.fileno], [], [], 0.1)
                if not r:
                    continue
                try:
                    data = self.readfn()
                except OSError:
                    break
                if data is None:
                    continue
                if not data:
                    break
                self.collector.feed(data)
        except (OSError, ValueError):
            pass
        self.collector.set_eof()

    def stop(self):
        self.stopping = True
        self.join(2)


class Endpoint:
    can_send = False
    can_recv = False

    def __init__(self, tc, direction, extra=''):
        self.tc = tc
        self.direction = direction
        self.extra = extra
        self.collector = Collector(self.__class__.__name__)
        self.readers = []

    def opts(self, *opts):
        o = ['direction=' + self.direction] + [x for x in opts if x]
        if self.extra:
            o.append(self.extra)
        return ','.join(o)

    def pre(self):
        pass

    def post(self):
        pass

    def send(self, line):
        raise NotImplementedError

    def close(self):
        for r in self.readers:
            r.stop()


class TcpServerSide(Endpoint):

    def pre(self):
        self.port = free_port()
        self.spec = 'tcp:' + self.opts('mode=server', 'address=127.0.0.1',
                                       'port=%d' % self.port)
        self.sock = None

    def post(self):
        deadline = time.time() + TIMEOUT
        while True:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.connect(('127.0.0.1', self.port))
                break
            except OSError:
                s.close()
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        self.sock = s
        self.readers.append(ReaderThread(self.collector,
                                         lambda: s.recv(65536), s.fileno()))

    def send(self, line):
        self.sock.sendall((line + '\r\n').encode('latin-1'))

    def close(self):
        super().close()
        if self.sock:
            self.sock.close()


class TcpClientSide(Endpoint):

    def pre(self):
        self.lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        set_reuse(self.lsock)
        self.lsock.bind(('127.0.0.1', 0))
        self.lsock.listen(5)
        self.port = self.lsock.getsockname()[1]
        self.spec = 'tcp:' + self.opts('mode=client', 'address=127.0.0.1',
                                       'port=%d' % self.port)
        self.sock = None

    def post(self):
        self.lsock.settimeout(TIMEOUT)
        self.sock, _ = self.lsock.accept()
        s = self.sock
        self.readers.append(ReaderThread(self.collector,
                                         lambda: s.recv(65536), s.fileno()))

    def send(self, line):
        self.sock.sendall((line + '\r\n').encode('latin-1'))

    def close(self):
        super().close()
        if self.sock:
            self.sock.close()
        self.lsock.close()


class UdpRecvMixin:
    def start_udp_reader(self, sock, ignore=()):
        self.ignore = set(ignore)

        def rd():
            data, src = sock.recvfrom(65536)
            if src[1] in self.ignore_ports():
                return None
            self.record_source(src)
            return data
        self.readers.append(ReaderThread(self.collector, rd, sock.fileno()))

    def ignore_ports(self):
        return self.ignore

    def record_source(self, src):
        pass


class UdpUnicastSide(Endpoint, UdpRecvMixin):
    def pre(self):
        self.port = free_port(socket.SOCK_DGRAM)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if self.direction == 'out':
            self.sock.bind(('127.0.0.1', self.port))
            self.start_udp_reader(self.sock)
        else:
            self.dest = ('127.0.0.1', self.port)
        self.spec = 'udp:' + self.opts('address=127.0.0.1', 'port=%d' % self.port)

    def send(self, line):
        self.sock.sendto((line + '\r\n').encode('latin-1'), self.dest)

    def close(self):
        super().close()
        self.sock.close()


class Udp6UnicastSide(UdpUnicastSide):
    def pre(self):
        self.port = free_port(socket.SOCK_DGRAM)
        try:
            self.sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            if self.direction == 'out':
                self.sock.bind(('::1', self.port))
        except OSError:
            self.tc.skipTest('no IPv6 loopback')
        if self.direction == 'out':
            self.start_udp_reader(self.sock)
        else:
            self.dest = ('::1', self.port)
        self.spec = 'udp:' + self.opts('address=::1', 'port=%d' % self.port)


class UdpMulticastSide(Endpoint, UdpRecvMixin):
    def pre(self):
        if not MCAST_IF:
            self.tc.skipTest('no multicast-capable IPv4 interface found')
        self.port = free_port(socket.SOCK_DGRAM)
        self.group = mcast_group()
        self.spec = 'udp:' + self.opts('address=' + self.group,
                                       'port=%d' % self.port,
                                       'device=' + MCAST_IF[0])
        ifaddr = socket.inet_aton(MCAST_IF[1])
        self.tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, ifaddr)
        self.tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        self.tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        self.tx.bind((MCAST_IF[1], 0))
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        set_reuse(self.rx)
        self.rx.bind(('', self.port))
        self.rx.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                           socket.inet_aton(self.group) + ifaddr)
        self.start_udp_reader(self.rx, ignore=[self.tx.getsockname()[1]])

    def send(self, line):
        self.tx.sendto((line + '\r\n').encode('latin-1'), (self.group, self.port))

    def close(self):
        super().close()
        self.tx.close()
        self.rx.close()


class UdpGroupSide(UdpMulticastSide):
    """group= rather than address="""

    def pre(self):
        super().pre()
        self.spec = 'udp:' + self.opts('group=' + self.group,
                                       'port=%d' % self.port,
                                       'device=' + MCAST_IF[0])


class UdpBroadcastSide(Endpoint, UdpRecvMixin):
    """Sends real broadcasts on the LAN"""

    def pre(self):
        if not BCAST_IF:
            self.tc.skipTest('no broadcast-capable IPv4 interface found')
        self.port = free_port(socket.SOCK_DGRAM)
        self.bcast = BCAST_IF[2]
        self.spec = 'udp:' + self.opts('address=' + self.bcast,
                                       'port=%d' % self.port)
        self.tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.tx.bind((BCAST_IF[1], 0))
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        set_reuse(self.rx)
        self.rx.bind(('', self.port))
        self.start_udp_reader(self.rx, ignore=[self.tx.getsockname()[1]])

    def send(self, line):
        self.tx.sendto((line + '\r\n').encode('latin-1'), (self.bcast, self.port))

    def close(self):
        super().close()
        self.tx.close()
        self.rx.close()


class FileSide(Endpoint):
    """Input: a FIFO.  Output: a regular file."""

    def pre(self):
        if self.direction == 'both':
            raise ValueError('use StdioSide for bi-directional file interfaces')
        self.path = self.tc.tmpfile('fifo' if self.direction == 'in' else 'out')
        if self.direction == 'in':
            os.mkfifo(self.path)
        self.spec = 'file:' + self.opts('filename=' + self.path)
        self.fd = None

    def post(self):
        if self.direction == 'in':
            # Opening a FIFO for writing fails with ENXIO until kplex opens it
            deadline = time.time() + TIMEOUT
            while True:
                try:
                    self.fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
                    break
                except OSError as e:
                    if e.errno != errno.ENXIO or time.time() > deadline:
                        raise
                    time.sleep(0.05)
        else:
            deadline = time.time() + TIMEOUT
            while not os.path.exists(self.path):
                if time.time() > deadline:
                    raise RuntimeError('kplex did not create ' + self.path)
                time.sleep(0.05)
            f = open(self.path, 'rb')
            self.tailer = FileTailer(self.collector, f)

    def send(self, line):
        os.write(self.fd, (line + '\r\n').encode('latin-1'))

    def close(self):
        super().close()
        if self.direction == 'out' and hasattr(self, 'tailer'):
            self.tailer.stop()
        if self.fd is not None:
            os.close(self.fd)


class FileTailer(threading.Thread):
    def __init__(self, collector, f):
        super().__init__(daemon=True)
        self.collector, self.f, self.stopping = collector, f, False
        self.start()

    def run(self):
        while not self.stopping:
            data = self.f.read()
            if data:
                self.collector.feed(data)
            else:
                time.sleep(0.02)

    def stop(self):
        self.stopping = True
        self.join(2)
        self.f.close()


class PtyMasterSide(Endpoint):
    """kplex creates the master pty; the test uses the slave"""

    def pre(self):
        self.link = self.tc.tmpfile('pty')
        self.spec = 'pty:' + self.opts('mode=master', 'filename=' + self.link,
                                       'baud=38400')
        self.fd = None

    def post(self):
        deadline = time.time() + TIMEOUT
        while not os.path.islink(self.link):
            if time.time() > deadline:
                raise RuntimeError('kplex did not create pty link')
            time.sleep(0.05)
        self.fd = os.open(self.link, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(self.fd)
        fd = self.fd
        self.readers.append(ReaderThread(self.collector,
                                         lambda: os.read(fd, 65536), fd))

    def send(self, line):
        os.write(self.fd, (line + '\r\n').encode('latin-1'))

    def close(self):
        super().close()
        if self.fd is not None:
            os.close(self.fd)


class PtySlaveSide(Endpoint):
    """The test creates the pty pair; kplex opens the slave"""

    def pre(self):
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        tty.setraw(self.master)
        self.spec = 'pty:' + self.opts('mode=slave',
                                       'filename=' + os.ttyname(self.slave),
                                       'baud=38400')
        m = self.master
        self.readers.append(ReaderThread(self.collector,
                                         lambda: os.read(m, 65536), m))

    def send(self, line):
        os.write(self.master, (line + '\r\n').encode('latin-1'))

    def close(self):
        super().close()
        os.close(self.master)
        os.close(self.slave)


class StdioSide(Endpoint):
    """File interface with no filename"""

    def pre(self):
        self.spec = 'file:' + self.opts()
        self.tc.want_stdio = True

    def post(self):
        p = self.tc.kp.p
        self.wfd = p.stdin.fileno() if p.stdin else None
        if p.stdout:
            fd = p.stdout.fileno()
            self.readers.append(ReaderThread(self.collector,
                                             lambda: os.read(fd, 65536), fd))

    def send(self, line):
        os.write(self.wfd, (line + '\r\n').encode('latin-1'))


VARIANTS = {
    'tcpserver': TcpServerSide,
    'tcpclient': TcpClientSide,
    'udpunicast': UdpUnicastSide,
    'udpmulticast': UdpMulticastSide,
    'udpbroadcast': UdpBroadcastSide,
    'file': FileSide,
    'ptymaster': PtyMasterSide,
    'ptyslave': PtySlaveSide,
}


class KplexProcess:
    def __init__(self, tc, args, config=None, stdio=False, leak_check=True, debug=3):
        self.tc = tc
        self.log = tc.tmpfile('kplex.log')
        self.vglog = tc.tmpfile('valgrind.log')
        cmd = []
        if VALGRIND:
            cmd += [VALGRIND] + VALGRIND_OPTS + ['--log-file=' + self.vglog]
            if not leak_check:
                cmd.append('--leak-check=no')
        cfg = '-'
        if config is not None:
            cfg = tc.tmpfile('kplex.conf')
            with open(cfg, 'w') as f:
                f.write(config)
        cmd += [KPLEX, '-d', str(debug), '-f', cfg] + list(args)
        self.cmd = cmd
        self.logf = open(self.log, 'wb')
        pipe = subprocess.PIPE if stdio else subprocess.DEVNULL
        self.p = subprocess.Popen(cmd, stdin=pipe, stdout=pipe,
                                  stderr=self.logf)
        self.checked = False

    def stderr(self):
        with open(self.log, 'rb') as f:
            return f.read().decode('latin-1')

    def describe(self):
        return 'command: %s\nkplex stderr:\n%s' % (' '.join(self.cmd), self.stderr())

    def wait(self, timeout=TIMEOUT):
        try:
            return self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self, expect_rc=0):
        if self.checked:
            return
        self.checked = True
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
        try:
            rc = self.p.wait(10 * SLOW)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
            self.logf.close()
            raise AssertionError('kplex did not exit on SIGTERM\n' + self.describe())
        for f in (self.p.stdin, self.p.stdout):
            if f:
                f.close()
        self.logf.close()
        self.check_valgrind(rc)
        if expect_rc is not None and rc != expect_rc:
            raise AssertionError('kplex exited with status %d (expected %d)\n%s'
                                 % (rc, expect_rc, self.describe()))
        return rc

    def check_valgrind(self, rc):
        if not VALGRIND:
            return
        with open(self.vglog) as f:
            vg = f.read()
        if rc == 99 or 'definitely lost' in vg or 'Invalid ' in vg:
            raise AssertionError('valgrind reported errors\n%s\n%s'
                                 % (vg, self.describe()))


class KplexTestCase(unittest.TestCase):

    def setUp(self):
        if not os.access(KPLEX, os.X_OK):
            self.skipTest('kplex binary not found at %s (build it first)' % KPLEX)
        # Short: pty links and sockets dislike long paths
        self.tmp = tempfile.mkdtemp(prefix='kpt')
        self.counter = 0
        self.endpoints = []
        self.kp = None
        self.want_stdio = False

    def tearDown(self):
        err = None
        if self.kp:
            try:
                self.kp.stop()
            except AssertionError as e:
                err = e
        for ep in self.endpoints:
            try:
                ep.close()
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)
        if err:
            raise err

    def tmpfile(self, stem):
        self.counter += 1
        return os.path.join(self.tmp, '%s%d' % (stem, self.counter))


    def endpoint(self, kind, direction, extra=''):
        cls = VARIANTS[kind] if isinstance(kind, str) else kind
        ep = cls(self, direction, extra)
        self.endpoints.append(ep)
        ep.pre()
        return ep

    def start(self, *items, options=(), config=None, leak_check=True, debug=3):
        args = []
        for o in options:
            args += ['-o', o]
        for it in items:
            args.append(it.spec if isinstance(it, Endpoint) else it)
        self.kp = KplexProcess(self, args, config=config, stdio=self.want_stdio,
                               leak_check=leak_check, debug=debug)
        for it in items:
            if isinstance(it, Endpoint):
                try:
                    it.post()
                except Exception:
                    time.sleep(0.2)
                    raise AssertionError('setting up %s failed\n%s'
                                         % (it.spec, self.kp.describe()))
        return self.kp

    def finish(self, expect_rc=0):
        self.kp.stop(expect_rc)


    def sync(self, src, dst):
        """Send probes from src until one reaches dst"""
        deadline = time.time() + TIMEOUT * 2
        n = 0
        while time.time() < deadline:
            n += 1
            src.send(probe(n))
            if dst.collector.wait_for(lambda ls: any(is_probe(l) for l in ls),
                                      0.2 * SLOW):
                return
        self.fail('no data path from %s to %s\n%s'
                  % (src.spec, dst.spec, self.kp.describe()))

    def send_all(self, src, lines):
        for l in lines:
            src.send(l)

    def expect(self, dst, expected, msg=''):
        dst.collector.wait_data(len(expected))
        time.sleep(QUIET)
        self.assertEqual(dst.collector.data, expected,
                         '%s\n%s' % (msg, self.kp.describe()))

    def transfer(self, src, dst, lines=PAYLOAD, expected=None):
        self.sync(src, dst)
        self.send_all(src, lines)
        self.expect(dst, list(lines) if expected is None else expected)


    def file_run(self, inputs, outputs, options=(), expect_rc=0):
        """Run kplex on regular-file inputs until it exits; return output lines"""
        args = []
        for lines, extra in inputs:
            path = self.tmpfile('in')
            with open(path, 'wb') as f:
                f.write(''.join(l + '\n' for l in lines).encode('latin-1'))
            args.append('file:direction=in,filename=' + path +
                        (',' + extra if extra else ''))
        opaths = []
        for extra in outputs:
            path = self.tmpfile('out')
            opaths.append(path)
            args.append('file:direction=out,filename=' + path +
                        (',' + extra if extra else ''))
        self.start(*args, options=options)
        rc = self.kp.wait(TIMEOUT * 2)
        if rc is None:
            self.fail('kplex did not exit at end of input\n' + self.kp.describe())
        self.finish(expect_rc)
        result = []
        for path in opaths:
            with open(path, 'rb') as f:
                result.append(f.read().decode('latin-1').splitlines())
        return result


class TransportMatrix(KplexTestCase):
    """Generated: test_<input>_to_<output>"""

def _make_matrix_test(src_kind, dst_kind):
    def test(self):
        src = self.endpoint(src_kind, 'in')
        dst = self.endpoint(dst_kind, 'out')
        self.start(src, dst)
        lines = PAYLOAD + [TAG_S_C + GGA]
        self.transfer(src, dst, lines, PAYLOAD + [GGA])
        if dst_kind != 'file':
            # file interfaces default to LF
            self.assertTrue(all(l.endswith('\r\n') for l in dst.collector.raw),
                            dst.collector.raw)
        self.finish()
    test.__doc__ = 'data flows from %s input to %s output' % (src_kind, dst_kind)
    return test


for _s in VARIANTS:
    for _d in VARIANTS:
        setattr(TransportMatrix, 'test_%s_to_%s' % (_s, _d),
                _make_matrix_test(_s, _d))


class Bidirectional(KplexTestCase):

    IN_ONLY = [GGA, DBT, VDM]
    OUT_ONLY = [RMC, MWV, GLL]

    def run_both(self, kind, check_out=True, check_in=True):
        fin = self.endpoint('file', 'in', 'name=fifo')
        both = self.endpoint(kind, 'both', 'name=dut')
        fout = self.endpoint('file', 'out', 'ofilter=-all%fifo')
        self.start(fin, both, fout)
        if check_out:
            self.sync(fin, both)
            self.send_all(fin, self.OUT_ONLY)
            both.collector.wait_data(len(self.OUT_ONLY))
        if check_in:
            self.sync(both, fout)
            self.send_all(both, self.IN_ONLY)
            fout.collector.wait_data(len(self.IN_ONLY))
        time.sleep(QUIET)
        if check_in:
            # Exactly once: also shows kplex didn't re-read its own output
            self.assertEqual(fout.collector.data, self.IN_ONLY, self.kp.describe())
        if check_out:
            self.assertEqual(both.collector.data, self.OUT_ONLY, self.kp.describe())
        self.finish()

    def test_tcp_server_both(self):
        self.run_both('tcpserver')

    def test_tcp_client_both(self):
        self.run_both('tcpclient')

    def test_udp_broadcast_both(self):
        self.run_both('udpbroadcast')

    def test_udp_multicast_both(self):
        # kplex disables multicast loopback here, so only input is observable
        self.run_both('udpmulticast', check_out=False)

    def test_udp_multicast_both_ignores_own_output(self):
        fin = self.endpoint('file', 'in', 'name=fifo')
        both = self.endpoint('udpmulticast', 'both', 'name=dut')
        fout = self.endpoint('file', 'out', 'ofilter=-all%fifo')
        self.start(fin, both, fout)
        self.sync(both, fout)
        self.send_all(fin, self.OUT_ONLY)
        time.sleep(QUIET * 2)
        self.assertEqual(fout.collector.data, [], self.kp.describe())
        self.finish()

    def test_multicast_output_honours_device(self):
        if BCAST_IF and MCAST_IF[0] == BCAST_IF[0]:
            self.skipTest('multicast device is the default route interface; '
                          'this test needs them to differ')
        fin = self.endpoint('file', 'in')
        dst = self.endpoint('udpmulticast', 'out')
        self.start(fin, dst)
        self.transfer(fin, dst, [GGA])
        self.finish()

    def test_pty_master_both(self):
        self.run_both('ptymaster')

    def test_pty_slave_both(self):
        self.run_both('ptyslave')

    def test_file_stdio_both(self):
        self.run_both(StdioSide)

    def test_tcp_loopback_yes(self):
        both = self.endpoint('tcpserver', 'both', 'loopback=yes')
        fout = self.endpoint('file', 'out')
        self.start(both, fout)
        self.transfer(both, fout, [GGA, RMC])
        both.collector.wait_data(2)
        self.assertEqual(both.collector.data, [GGA, RMC])
        self.finish()

    def test_tcp_server_multiple_clients(self):
        srv = self.endpoint('tcpserver', 'both')
        fout = self.endpoint('file', 'out')
        self.start(srv, fout)
        a, b = srv, TcpServerSide(self, 'both')
        b.port, b.spec = srv.port, srv.spec
        self.endpoints.append(b)
        b.post()
        self.sync(a, b)
        self.sync(b, a)
        self.send_all(a, [GGA])
        self.send_all(b, [RMC])
        self.expect(a, [RMC])
        self.expect(b, [GGA])
        self.finish()

    def test_pty_slave_link_removed(self):
        both = self.endpoint('ptymaster', 'both')
        fout = self.endpoint('file', 'out')
        self.start(both, fout)
        self.assertTrue(os.path.islink(both.link))
        # The link appears before kplex handles SIGTERM
        self.sync(both, fout)
        self.finish()
        self.assertFalse(os.path.lexists(both.link))


def open_fds(pid):
    if os.path.isdir('/proc/%d/fd' % pid):
        return len(os.listdir('/proc/%d/fd' % pid))
    if shutil.which('lsof'):
        out = subprocess.run(['lsof', '-p', str(pid)], capture_output=True,
                             text=True).stdout
        return len(out.splitlines()) - 1
    return None


class UdpGroup(KplexTestCase):
    """group= is a synonym for address= on udp interfaces"""

    def test_group_in(self):
        src = self.endpoint(UdpGroupSide, 'in')
        dst = self.endpoint('file', 'out')
        self.start(src, dst)
        self.transfer(src, dst)
        self.finish()

    def test_group_out(self):
        src = self.endpoint('file', 'in')
        dst = self.endpoint(UdpGroupSide, 'out')
        self.start(src, dst)
        self.transfer(src, dst)
        self.finish()


class Udp6(KplexTestCase):
    """IPv6 unicast udp (KPLEX-28)"""

    def test_in(self):
        src = self.endpoint(Udp6UnicastSide, 'in')
        dst = self.endpoint('file', 'out')
        self.start(src, dst)
        self.transfer(src, dst)
        self.finish()

    def test_out(self):
        src = self.endpoint('file', 'in')
        dst = self.endpoint(Udp6UnicastSide, 'out')
        self.start(src, dst)
        self.transfer(src, dst)
        self.finish()


class UdpServiceName(KplexTestCase):
    """A named port for a device= output used the wrong byte order (KPLEX-44)"""

    def test_device_output_named_port(self):
        if not BCAST_IF:
            self.skipTest('no broadcast-capable IPv4 interface found')
        try:
            port = socket.getservbyname('ntp', 'udp')
        except OSError:
            self.skipTest('no ntp entry in the services database')
        self.start('file:direction=in,filename=/dev/null',
                   'udp:direction=out,device=%s,port=ntp' % BCAST_IF[0])
        self.assertIsNotNone(self.kp.wait())
        self.finish()
        self.assertIn('output address %s, port %d' % (BCAST_IF[2], port),
                      self.kp.stderr())


class Coalesce(KplexTestCase):
    """KPLEX-29"""

    def test_interrupted_message(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        sock.bind(('127.0.0.1', 0))
        sock.settimeout(0.2)
        src = self.endpoint('file', 'in')
        self.start(src, 'udp:direction=out,coalesce=yes,address=127.0.0.1,port=%d'
                   % sock.getsockname()[1])
        deadline = time.time() + TIMEOUT
        n = 0
        while True:
            self.assertLess(time.time(), deadline, self.kp.describe())
            n += 1
            src.send(probe(n))
            try:
                sock.recv(4096)
                break
            except socket.timeout:
                pass
        b1 = sentence('AIVDM,2,1,4,A,55?MbV02;H;s<HtKR20EHE:0@T4@Dn2222222216,0', start='!')
        b2 = sentence('AIVDM,2,2,4,A,88888888880,2', start='!')
        for line in (AIVDM_2_1, b1, b2):
            src.send(line)
        got = []
        while len(got) < 2 and time.time() < deadline:
            try:
                d = sock.recv(4096).decode('latin-1')
            except socket.timeout:
                continue
            if not d.startswith(PROBE_PREFIX):
                got.append(d)
        self.assertEqual(got, [AIVDM_2_1 + '\r\n', b1 + '\r\n' + b2 + '\r\n'])
        self.finish()


class RemovedTypes(KplexTestCase):
    """broadcast and multicast types were removed (KPLEX-23)"""

    TYPES = ('broadcast', 'bcast', 'multicast', 'mcast')

    def check_rejected(self, args):
        p = subprocess.run([KPLEX] + args + ['file:direction=out,filename=/dev/null'],
                           capture_output=True, timeout=TIMEOUT)
        self.assertEqual(p.returncode, 1)
        return p.stderr.decode('latin-1')

    def test_command_line(self):
        for t in self.TYPES:
            with self.subTest(type=t):
                err = self.check_rejected(['-f', '-', t + ':direction=in'])
                self.assertIn('Unrecognised interface type ' + t, err)

    def test_config_file(self):
        for t in self.TYPES:
            with self.subTest(type=t):
                cfg = self.tmpfile('kplex.conf')
                with open(cfg, 'w') as f:
                    f.write('[%s]\ndirection=in\n' % t)
                err = self.check_rejected(['-f', cfg])
                self.assertIn('Error parsing config file at line 1', err)


class QueueDrops(KplexTestCase):
    """Sentences dropped from full queues are counted and reported (KPLEX-22)"""

    N = 5000

    def burst(self, debug=3, qsize=4):
        fifo = self.tmpfile('fifo')
        os.mkfifo(fifo)
        fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        try:
            src = self.endpoint('file', 'in')
            self.start(src, 'file:direction=out,name=slow,qsize=%d,filename=%s' % (qsize, fifo),
                       options=['qsize=%d' % (self.N * 2)], debug=debug)
            # Sentences sent before the output is ready are lost without a drop
            deadline = time.time() + TIMEOUT
            got = b''
            while not got:
                self.assertLess(time.time(), deadline, self.kp.describe())
                src.send(probe(0))
                time.sleep(0.1)
                try:
                    got = os.read(fd, 65536)
                except BlockingIOError:
                    pass
            os.set_blocking(src.fd, True)
            os.write(src.fd, b''.join(('$GPGLL,4916.45,N,12311.12,W,%06d,A\r\n' % i).encode()
                                      for i in range(self.N)))
            src.close()
            os.set_blocking(fd, True)
            while True:
                b = os.read(fd, 65536)
                if not b:
                    break
                got += b
        finally:
            os.close(fd)
        self.assertIsNotNone(self.kp.wait())
        self.finish()
        self.got = got
        return got.count(b'$GPGLL'), self.kp.stderr()

    def test_output_drops(self):
        received, err = self.burst()
        self.assertIn("Output slow can't keep up. Sentences dropped: 1 (total 1)", err)
        self.assertIn('Total sentences dropped by output slow: %d' % (self.N - received), err)
        self.assertNotIn('inputs exceed', err.lower())

    def test_silent_without_debug(self):
        received, err = self.burst(debug=0)
        self.assertLess(received, self.N)
        self.assertNotIn('dropped', err.lower())

    def test_small_queues(self):
        for qsize in (1, 2):
            with self.subTest(qsize=qsize):
                received, err = self.burst(qsize=qsize)
                self.assertIn('Total sentences dropped by output slow: %d'
                              % (self.N - received), err)
                times = re.findall(rb'^\$GPGLL,4916\.45,N,12311\.12,W,(\d{6}),A\r?$',
                                   self.got, re.M)
                self.assertEqual(len(times), received)
                times = [int(t) for t in times]
                self.assertEqual(times, sorted(set(times)))

    def test_bad_dropinterval(self):
        for val in ('0', '-1', 'x'):
            with self.subTest(val=val):
                p = subprocess.run([KPLEX, '-f', '-', '-o', 'dropinterval=' + val,
                                    'file:direction=in,filename=/dev/null'],
                                   capture_output=True, timeout=TIMEOUT)
                self.assertEqual(p.returncode, 1)
                self.assertIn(b'Invalid drop interval: ' + val.encode(), p.stderr)


class TcpReconnect(KplexTestCase):
    """Issue #63"""

    def run_reconnects(self, direction):
        ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        set_reuse(ls)
        ls.bind(('127.0.0.1', 0))
        ls.listen(5)
        ls.settimeout(0.2)
        self.addCleanup(ls.close)
        other = self.endpoint('file', 'out' if direction == 'in' else 'in')
        self.start(other, 'tcp:mode=client,persist=yes,retry=1,direction=%s,'
                   'address=127.0.0.1,port=%d' % (direction, ls.getsockname()[1]))
        if open_fds(self.kp.p.pid) is None:
            self.skipTest('no way to count open files')
        counts = []
        for _ in range(5):
            deadline = time.time() + TIMEOUT
            while True:
                if direction != 'in':
                    other.send(GLL)
                try:
                    conn, _ = ls.accept()
                    break
                except socket.timeout:
                    if time.time() > deadline:
                        self.fail('kplex did not reconnect\n' + self.kp.describe())
            time.sleep(0.2 * SLOW)
            counts.append(open_fds(self.kp.p.pid))
            conn.close()
        self.assertEqual(len(set(counts)), 1, 'open files per reconnect: %s' % counts)
        self.finish()

    def test_client_out(self):
        self.run_reconnects('out')

    def test_client_in(self):
        self.run_reconnects('in')

    def test_client_both(self):
        self.run_reconnects('both')

    def test_fromstart_both_connects_once(self):
        """direction=both connected twice if the server started late (KPLEX-45)"""
        port = free_port(socket.SOCK_STREAM)
        dst = self.endpoint('file', 'out')
        self.start(dst, 'tcp:mode=client,persist=fromstart,retry=1,'
                   'address=127.0.0.1,port=%d' % port)
        time.sleep(1.5 * SLOW)
        ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        set_reuse(ls)
        ls.bind(('127.0.0.1', port))
        ls.listen(5)
        self.addCleanup(ls.close)
        ls.settimeout(TIMEOUT)
        conn, _ = ls.accept()
        self.addCleanup(conn.close)
        ls.settimeout(2 * SLOW)
        try:
            extra, _ = ls.accept()
            extra.close()
            self.fail('kplex made a second connection')
        except socket.timeout:
            pass
        conn.sendall((GLL + '\r\n').encode('latin-1'))
        self.assertTrue(dst.collector.wait_for(lambda ls: GLL in ls, TIMEOUT),
                        self.kp.describe())
        self.finish()

    def test_server_disconnects(self):
        """KPLEX-30"""
        port = free_port(socket.SOCK_STREAM)
        src = self.endpoint('file', 'in')
        self.start(src, 'tcp:mode=server,address=127.0.0.1,port=%d' % port)
        if open_fds(self.kp.p.pid) is None:
            self.skipTest('no way to count open files')
        counts = []
        for _ in range(6):
            c = socket.create_connection(('127.0.0.1', port), timeout=TIMEOUT)
            time.sleep(0.2 * SLOW)
            c.close()
            time.sleep(0.3 * SLOW)
            counts.append(open_fds(self.kp.p.pid))
        # The first connection is a warm-up for the baseline
        base = counts.pop(0)
        self.assertEqual(counts, [base] * 5)
        self.finish()

    def test_sigterm_after_disconnect(self):
        """SIGTERM as a client disconnected could be lost on macOS (KPLEX-38)"""
        for _ in range(6):
            port = free_port(socket.SOCK_STREAM)
            src = self.endpoint('file', 'in')
            self.start(src, 'tcp:mode=server,address=127.0.0.1,port=%d' % port)
            c = socket.create_connection(('127.0.0.1', port), timeout=TIMEOUT)
            time.sleep(0.3 * SLOW)
            c.close()
            self.finish()

    def test_server_accept_failure(self):
        """KPLEX-37: no busy loop when accept() keeps failing"""
        port = free_port(socket.SOCK_STREAM)
        errpath = self.tmpfile('err')

        def lim():
            resource.setrlimit(resource.RLIMIT_NOFILE, (16, 16))

        def failures():
            with open(errpath) as f:
                return f.read().count('accept failed')

        def connect():
            c = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            c.setblocking(False)
            c.connect_ex(('127.0.0.1', port))
            clients.append(c)
            time.sleep(0.05)

        with open(errpath, 'w') as err:
            p = subprocess.Popen([KPLEX, '-f', '-', 'file:direction=in,filename=-',
                                  'tcp:mode=server,address=127.0.0.1,port=%d' % port],
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=err, preexec_fn=lim)
        clients = []
        try:
            deadline = time.time() + TIMEOUT
            while True:
                try:
                    clients.append(socket.create_connection(('127.0.0.1', port), timeout=1))
                    break
                except OSError:
                    self.assertLess(time.time(), deadline)
                    time.sleep(0.05)
            # Paced: connections which overflow the listen queue may be dropped
            deadline = time.time() + TIMEOUT
            while failures() == 0:
                self.assertLess(time.time(), deadline)
                connect()
            for _ in range(40):
                connect()
            n = failures()
        finally:
            for c in clients:
                c.close()
            time.sleep(1)
            p.terminate()
            try:
                p.wait(TIMEOUT)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            p.stdin.close()
        self.assertLess(n, 6)


class SerialSide(PtySlaveSide):
    """A serial interface on a pty the test creates"""

    def pre(self):
        super().pre()
        self.spec = 'serial:' + self.opts('filename=' + os.ttyname(self.slave),
                                          'baud=38400')


def received(ep):
    with ep.collector.cond:
        return ''.join(ep.collector.raw) + ep.collector.buf.decode('latin-1')


class Preamble(KplexTestCase):
    """Issue #53"""

    START = r'$GPS_START\r\n'

    def check_preamble(self, kind, direction):
        dev = self.endpoint(kind, direction, 'preamble=' + self.START)
        other = self.endpoint('file', 'out' if direction == 'in' else 'in')
        self.start(dev, other)
        self.assertTrue(dev.collector.wait_for(lambda ls: ls, TIMEOUT),
                        'no preamble\n' + self.kp.describe())
        if direction == 'in':
            self.transfer(dev, other)
            self.assertEqual(received(dev), '$GPS_START\r\n')
        else:
            self.transfer(other, dev, expected=['$GPS_START'] + PAYLOAD)
        self.finish()

    def test_serial_in(self):
        self.check_preamble(SerialSide, 'in')

    def test_serial_out(self):
        self.check_preamble(SerialSide, 'out')

    def test_pty_slave_in(self):
        self.check_preamble('ptyslave', 'in')

    def test_pty_slave_out(self):
        self.check_preamble('ptyslave', 'out')

    def test_pty_slave_both(self):
        dev = self.endpoint('ptyslave', 'both', 'preamble=' + self.START)
        fin = self.endpoint('file', 'in')
        fout = self.endpoint('file', 'out')
        self.start(dev, fin, fout)
        self.transfer(dev, fout)
        self.transfer(fin, dev, expected=['$GPS_START'] + PAYLOAD)
        self.finish()

    def test_escapes(self):
        dev = self.endpoint('ptyslave', 'in', r'preamble=\x24A\tB\044\\\r\n')
        fout = self.endpoint('file', 'out')
        self.start(dev, fout)
        self.assertTrue(dev.collector.wait_for(lambda ls: ls, TIMEOUT))
        self.assertEqual(received(dev), '$A\tB$\\\r\n')
        self.finish()

    def test_tcp_client(self):
        dev = self.endpoint('tcpclient', 'in', 'preamble=' + self.START)
        fout = self.endpoint('file', 'out')
        self.start(dev, fout)
        self.assertTrue(dev.collector.wait_for(lambda ls: ls, TIMEOUT))
        self.transfer(dev, fout)
        self.assertEqual(received(dev), '$GPS_START\r\n')
        self.finish()

    def test_invalid_rejected(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        name = os.ttyname(slave)
        link = self.tmpfile('pty')
        out = self.tmpfile('out')
        accepted = []
        for spec in ['pty:mode=master,filename=%s,preamble=X' % link,
                     'pty:mode=slave,filename=%s,preamble=X,preamble=Y' % name,
                     'serial:filename=%s,preamble=X,preamble=Y' % name,
                     'serial:filename=%s,preamble=\\x2' % name,
                     'serial:filename=%s,preamble=\\x2g' % name,
                     'serial:filename=%s,preamble=\\777' % name,
                     'serial:filename=%s,preamble=X\\' % name,
                     'serial:filename=%s,preamble=%s' % (name, 'X' * 1024),
                     'udp:direction=in,preamble=X',
                     'file:direction=in,filename=/dev/null,preamble=X']:
            p = subprocess.run([KPLEX, '-f', '-', spec,
                                'file:direction=out,filename=' + out],
                               capture_output=True, timeout=TIMEOUT)
            if p.returncode == 0:
                accepted.append(spec)
        self.assertEqual(accepted, [], 'invalid preamble specs accepted')


class SerialSetup(KplexTestCase):
    """Line settings kplex applies to serial devices"""

    def check_flags(self, kind):
        dev = self.endpoint(kind, 'in')
        attrs = termios.tcgetattr(dev.slave)
        attrs[0] |= termios.IXON | termios.IXOFF | termios.IXANY
        attrs[2] |= termios.HUPCL
        if hasattr(termios, 'CRTSCTS'):
            attrs[2] |= termios.CRTSCTS
        termios.tcsetattr(dev.slave, termios.TCSANOW, attrs)
        fout = self.endpoint('file', 'out')
        self.start(dev, fout)
        self.sync(dev, fout)
        iflag, _, cflag = termios.tcgetattr(dev.slave)[:3]
        self.assertEqual(iflag & (termios.IXON | termios.IXOFF | termios.IXANY), 0,
                         'software flow control left on')
        if hasattr(termios, 'CRTSCTS'):
            self.assertEqual(cflag & termios.CRTSCTS, 0,
                             'hardware flow control left on')
        self.assertTrue(cflag & termios.HUPCL, 'unrelated flag HUPCL cleared')
        self.finish()

    def test_serial_flow_control_off(self):
        self.check_flags(SerialSide)

    def test_pty_slave_flow_control_off(self):
        self.check_flags('ptyslave')

    def start_fails(self, spec, message):
        self.start(spec, 'file:direction=out,filename=/dev/null')
        self.assertIsNotNone(self.kp.wait())
        self.finish(expect_rc=1)
        self.assertIn(message, self.kp.stderr())

    def test_serial_needs_filename(self):
        """A missing filename= used an uninitialised name (KPLEX-10)"""
        self.start_fails('serial:direction=in',
                         'Must specify a filename for a serial interface')

    def test_serial_bad_baud_names_interface(self):
        self.start_fails('serial:direction=in,name=dut,baud=1234,filename=/dev/null',
                         "Unsupported baud rate '1234' in interface specification 'dut'")

    def test_pty_bad_baud_names_interface(self):
        self.start_fails('pty:mode=master,name=dut,baud=1234',
                         "Unsupported baud rate '1234' in interface specification 'dut'")


MSGDIR = os.path.join(HERE, '..', 'msg')
SRCDIR = os.path.join(HERE, '..')
CONV_RE = re.compile(r'%(?:%|[-+ #0]*[0-9*]*(?:\.[0-9*]+)?(?:hh|h|ll|l|z|j|t|L)?[diouxXeEfgGcsp])')
CATLINE_RE = re.compile(r'^(\d+) "((?:[^"\\]|\\.)*)"$')
CATGETS_RE = re.compile(r'catgets\(\s*cat\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*((?:"(?:[^"\\]|\\.)*"\s*)+)\)')


def load_catalogue(path):
    msgs, cur, errors = {}, None, []
    with open(path, 'rb') as f:
        raw = f.read()
    if b'\r' in raw:
        errors.append('contains CR characters')
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as e:
        return {}, ['not UTF-8: %s' % e]
    for n, line in enumerate(text.split('\n'), 1):
        if not line or line == '$quote "':
            continue
        if line.startswith('$set '):
            cur = int(line.split()[1])
            continue
        m = CATLINE_RE.match(line)
        if not m or cur is None:
            errors.append('line %d malformed: %s' % (n, line))
            continue
        key = (cur, int(m.group(1)))
        if key in msgs:
            errors.append('line %d duplicates %s' % (n, key))
        msgs[key] = m.group(2)
    return msgs, errors


def code_messages():
    msgs = {}
    for name in sorted(os.listdir(SRCDIR)):
        if not name.endswith('.c'):
            continue
        with open(os.path.join(SRCDIR, name), encoding='latin-1') as f:
            for m in CATGETS_RE.finditer(f.read()):
                text = ''.join(re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(3)))
                msgs.setdefault((int(m.group(1)), int(m.group(2))), set()).add(text)
    return msgs


class StartupErrors(unittest.TestCase):
    """Fatal startup errors exit with status 1 (KPLEX-32)"""

    def check(self, args):
        p = subprocess.run([KPLEX, '-f', '-'] + args, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=TIMEOUT)
        self.assertEqual(p.returncode, 1, p.stderr)
        return p.stderr.decode('latin-1')

    def test_bad_debuglevel(self):
        self.check(['-o', 'debuglevel=x', 'file:direction=in,filename=/dev/null'])

    def test_unknown_option(self):
        self.check(['-o', 'bogus=1', 'file:direction=in,filename=/dev/null'])

    def test_duplicate_name(self):
        err = self.check(['file:direction=in,filename=/dev/null,name=a',
                          'file:direction=out,filename=/dev/null,name=a'])
        self.assertIn('a used as name for more than one interface', err)
        self.assertIn('Failed to associate interface name and id\n', err)

    def test_bad_graceperiod(self):
        self.check(['-o', 'graceperiod=x', 'file:direction=in,filename=/dev/null'])

    def test_graceperiod_zero(self):
        """graceperiod=0 was rejected (KPLEX-42)"""
        p = subprocess.run([KPLEX, '-f', '-', '-o', 'graceperiod=0',
                            'file:direction=in,filename=/dev/null',
                            'file:direction=out,filename=/dev/null'],
                           stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=TIMEOUT)
        self.assertEqual(p.returncode, 0, p.stderr)


class ConfigLocations(unittest.TestCase):
    """OS X specific config locations are no longer read (KPLEX-49)"""

    def run_home(self, *paths):
        if os.path.exists('/etc/kplex.conf'):
            self.skipTest('/etc/kplex.conf exists')
        with tempfile.TemporaryDirectory() as home:
            outs = []
            for i, path in enumerate(paths):
                out = os.path.join(home, 'out%d' % i)
                cfg = os.path.join(home, path)
                os.makedirs(os.path.dirname(cfg), exist_ok=True)
                with open(cfg, 'w') as f:
                    f.write('[file]\nfilename=/dev/null\ndirection=in\n'
                            '[file]\nfilename=%s\ndirection=out\n' % out)
                outs.append(out)
            env = {k: v for k, v in os.environ.items() if k != 'KPLEXCONF'}
            env['HOME'] = home
            subprocess.run([KPLEX], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=TIMEOUT)
            return [os.path.exists(o) for o in outs]

    def test_osx_locations_ignored(self):
        for path in ('Library/Preferences/kplex.ini',
                     'Library/Preferences/kplex.conf'):
            with self.subTest(path=path):
                self.assertEqual(self.run_home(path), [False])

    def test_home_config_read(self):
        self.assertEqual(self.run_home('.kplex.conf'), [True])


class Catalogues(unittest.TestCase):
    """Message catalogues in msg/ agree with the code and with each other"""

    @classmethod
    def setUpClass(cls):
        cls.langs = sorted(os.listdir(MSGDIR))
        cls.en, errors = load_catalogue(os.path.join(MSGDIR, 'en'))
        assert not errors, errors

    def test_code_ids_unique(self):
        dups = {k: v for k, v in code_messages().items() if len(v) > 1}
        self.assertEqual(dups, {}, 'catgets ids used for different messages')

    def test_english_matches_code(self):
        bad = []
        for key, texts in code_messages().items():
            if self.en.get(key) not in texts:
                bad.append('%s: code %r, msg/en %r' % (key, sorted(texts), self.en.get(key)))
        self.assertEqual(bad, [])

    def test_catalogues(self):
        for lang in self.langs:
            with self.subTest(lang=lang):
                msgs, errors = load_catalogue(os.path.join(MSGDIR, lang))
                self.assertEqual(errors, [])
                self.assertEqual(sorted(set(self.en) - set(msgs)), [], 'missing messages')
                self.assertEqual(sorted(set(msgs) - set(self.en)), [], 'unknown messages')
                bad = []
                for key in sorted(set(msgs) & set(self.en)):
                    for what, pat in (('conversions', CONV_RE), ('newlines', re.compile(r'\\n'))):
                        if pat.findall(msgs[key]) != pat.findall(self.en[key]):
                            bad.append('%s %s: %r vs %r' % (key, what, msgs[key], self.en[key]))
                self.assertEqual(bad, [])

    def test_catalogue_used_at_runtime(self):
        if not shutil.which('gencat'):
            self.skipTest('gencat not found')
        if not os.access(KPLEX, os.X_OK):
            self.skipTest('kplex binary not found')
        tmp = tempfile.mkdtemp(prefix='kpt')
        self.addCleanup(shutil.rmtree, tmp, True)
        for lang in self.langs:
            with self.subTest(lang=lang):
                cat = os.path.join(tmp, lang + '.cat')
                p = subprocess.run(['gencat', cat, os.path.join(MSGDIR, lang)],
                                   capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                msgs, _ = load_catalogue(os.path.join(MSGDIR, lang))
                env = dict(os.environ, NLSPATH=cat, LANG='C', LC_ALL='C')
                p = subprocess.run([KPLEX, '-f', '-', 'file:direction=in,filename=/dev/null,bogus=1'],
                                   capture_output=True, env=env, timeout=TIMEOUT)
                expected = msgs[(4, 19)].replace('\\n', '\n') % 'bogus'
                self.assertIn(expected.encode('utf-8'), p.stderr)


class FileInterface(KplexTestCase):

    def test_regular_file_to_file(self):
        out, = self.file_run([(PAYLOAD, '')], [''])
        self.assertEqual(out, PAYLOAD)

    def test_file_output_eol_n_default(self):
        self.file_run([([GGA], '')], [''])
        with open(os.path.join(self.tmp, 'out2'), 'rb') as f:
            self.assertEqual(f.read(), (GGA + '\n').encode())

    def test_file_output_eol_rn(self):
        self.file_run([([GGA], '')], ['eol=rn'])
        with open(os.path.join(self.tmp, 'out2'), 'rb') as f:
            self.assertEqual(f.read(), (GGA + '\r\n').encode())

    def test_file_output_append(self):
        path = self.tmpfile('appendout')
        with open(path, 'w') as f:
            f.write(GLL + '\n')
        inp = self.tmpfile('in')
        with open(inp, 'w') as f:
            f.write(GGA + '\n')
        self.start('file:direction=in,filename=' + inp,
                   'file:direction=out,append=yes,filename=' + path)
        self.assertIsNotNone(self.kp.wait())
        self.finish()
        with open(path) as f:
            self.assertEqual(f.read().splitlines(), [GLL, GGA])

    def test_stdin_to_stdout(self):
        self.want_stdio = True
        self.start('file:direction=in', 'file:direction=out')
        out, _ = self.kp.p.communicate(
            ''.join(l + '\n' for l in PAYLOAD).encode(), timeout=TIMEOUT)
        self.kp.p.stdin = self.kp.p.stdout = None
        self.finish()
        self.assertEqual(out.decode().splitlines(), PAYLOAD)

    def test_filenamex_percent_at_limit(self):
        """A %% at the end of a 256 byte filenamex overflowed (KPLEX-8)"""
        self.start('file:direction=in,filename=/dev/null',
                   'file:direction=out,filenamex=/' + 'a' * 254 + '%%')
        self.assertIsNotNone(self.kp.wait())
        self.finish(expect_rc=1)
        self.assertIn('Failed to expand filenamex', self.kp.stderr())

    def test_output_group(self):
        """group= naming gid 0 was ignored (KPLEX-18)"""
        groups = os.getgroups()
        gid = 0 if 0 in groups else next(
            (g for g in groups if g != os.getgid()), None)
        if gid is None:
            self.skipTest('not a member of any supplementary group')
        out = self.tmpfile('out')
        self.start('file:direction=in,filename=/dev/null',
                   'file:direction=out,filename=%s,group=%s'
                   % (out, grp.getgrgid(gid).gr_name))
        self.assertIsNotNone(self.kp.wait())
        self.finish()
        self.assertEqual(os.stat(out).st_gid, gid)

    def test_generated_names(self):
        """Digits of generated names were reversed from 10 up (KPLEX-43)"""
        self.start('file:direction=in,filename=/dev/null',
                   *['file:direction=out,filename=/dev/null'] * 11)
        self.assertIsNotNone(self.kp.wait())
        self.finish()
        names = set(re.findall(r'_file-id\d+', self.kp.stderr()))
        self.assertEqual(names, {'_file-id%d' % i for i in range(1, 13)})

    def test_config_file(self):
        inp, outp = self.tmpfile('in'), self.tmpfile('out')
        with open(inp, 'w') as f:
            f.write(''.join(l + '\n' for l in PAYLOAD))
        self.start(config='# test config\n[file]\ndirection=in\nfilename=%s\n'
                   '[file]\ndirection=out\nfilename=%s\nofilter=-SDDBT\n'
                   % (inp, outp))
        self.assertIsNotNone(self.kp.wait())
        self.finish()
        with open(outp) as f:
            self.assertEqual(f.read().splitlines(),
                             [l for l in PAYLOAD if l != DBT])

    def test_config_quotes_and_trailing_space(self):
        """Quoted values and trailing white space were rejected (KPLEX-9)"""
        inp, outp = self.tmpfile('in'), self.tmpfile('out')
        with open(inp, 'w') as f:
            f.write(''.join(l + '\n' for l in PAYLOAD))
        self.start(config='[file]\ndirection=in \t\nfilename="%s"\n'
                   "[file]\ndirection = 'out'  # comment\nfilename=%s\t\n"
                   % (inp, outp))
        self.assertIsNotNone(self.kp.wait())
        self.finish()
        with open(outp) as f:
            self.assertEqual(f.read().splitlines(), PAYLOAD)

    def test_fifo_output_reconnect(self):
        """Each FIFO reconnect leaked an fd (KPLEX-35)"""
        fifo = self.tmpfile('fifo')
        os.mkfifo(fifo)
        src = self.endpoint('file', 'in')
        self.start(src, 'file:direction=out,persist=yes,filename=' + fifo)
        if open_fds(self.kp.p.pid) is None:
            self.skipTest('no way to count open files')
        counts = []
        n = 0
        for _ in range(4):
            fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            try:
                deadline = time.time() + TIMEOUT
                got = b''
                while not got:
                    self.assertLess(time.time(), deadline, self.kp.describe())
                    n += 1
                    src.send(probe(n))
                    time.sleep(0.1)
                    try:
                        got = os.read(fd, 4096)
                    except BlockingIOError:
                        pass
                counts.append(open_fds(self.kp.p.pid))
            finally:
                os.close(fd)
            # Write with no reader so kplex gets EPIPE and re-opens
            src.send(GLL)
            time.sleep(0.2 * SLOW)
        self.assertEqual(len(set(counts)), 1, 'open files per reconnect: %s' % counts)
        self.finish()

    def test_fifo_output_heartbeat(self):
        """heartbeat= was ignored on FIFO outputs (KPLEX-40)"""
        fifo = self.tmpfile('fifo')
        os.mkfifo(fifo)
        fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        self.start(self.endpoint('file', 'in'),
                   'file:direction=out,heartbeat=1,filename=' + fifo)
        got = b''
        deadline = time.time() + TIMEOUT
        while got.count(b'$PKPXI,HB') < 2:
            self.assertLess(time.time(), deadline, self.kp.describe())
            time.sleep(0.1)
            try:
                got += os.read(fd, 4096)
            except BlockingIOError:
                pass
        self.finish()

    def test_filenamex_unterminated_keyword(self):
        """KPLEX-35"""
        self.start('file:direction=in,filename=/dev/null',
                   'file:direction=out,filenamex=%s/x%%{ho' % self.tmp)
        self.assertIsNotNone(self.kp.wait())
        self.finish(expect_rc=1)
        self.assertIn('Failed to expand filenamex', self.kp.stderr())

    def test_umask_restored_after_failure(self):
        """A failed perm= output left the umask at 0 (KPLEX-35)"""
        if os.geteuid() == 0:
            self.skipTest('chown to root succeeds as root')
        bad, good = self.tmpfile('out'), self.tmpfile('out')
        old = os.umask(0o022)
        try:
            self.start('file:direction=in,filename=/dev/null',
                       'file:direction=out,optional=yes,perm=600,owner=root,filename=' + bad,
                       'file:direction=out,filename=' + good)
        finally:
            os.umask(old)
        self.assertIsNotNone(self.kp.wait())
        self.finish()
        self.assertEqual(os.stat(good).st_mode & 0o777, 0o644)


class PidFile(KplexTestCase):
    """KPLEX-33"""

    def test_locked(self):
        pidf = self.tmpfile('pid')
        src = self.endpoint('file', 'in')
        dst = self.endpoint('file', 'out')
        self.start('-p', pidf, src, dst)
        self.sync(src, dst)
        with open(pidf) as f:
            pid = f.read()
        p = subprocess.run([KPLEX, '-f', '-', '-p', pidf,
                            'file:direction=in,filename=/dev/null'],
                           capture_output=True, timeout=TIMEOUT)
        self.assertEqual(p.returncode, 1)
        self.assertIn('currently lock by pid %s\n' % pid, p.stderr.decode())
        self.finish()

    def test_relative_background(self):
        subprocess.run([KPLEX, '-f', '-', '-p', 'rel.pid', '-o', 'mode=background',
                        'file:direction=in,filename=/dev/null',
                        'file:direction=out,filename=/dev/null'],
                       cwd=self.tmp, timeout=TIMEOUT, check=True)
        pidf = os.path.join(self.tmp, 'rel.pid')
        deadline = time.time() + TIMEOUT
        while os.path.exists(pidf) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(os.path.exists(pidf))


class LogFacility(KplexTestCase):
    """logto=localN was always rejected (KPLEX-14)"""

    def run_logto(self, fac, rc):
        self.start('file:direction=in,filename=/dev/null',
                   'file:direction=out,filename=/dev/null',
                   options=['logto=' + fac])
        self.assertIsNotNone(self.kp.wait())
        self.finish(expect_rc=rc)
        return self.kp.stderr()

    def test_local_facilities_accepted(self):
        for fac in ('local0', 'LOCAL7', 'daemon'):
            with self.subTest(fac=fac):
                self.run_logto(fac, 0)

    def test_bad_local_facilities_rejected(self):
        for fac in ('local8', 'localx', 'local', 'local00'):
            with self.subTest(fac=fac):
                self.assertIn("Unknown log facility '%s'" % fac,
                              self.run_logto(fac, 1))


class ConfigLeaks(KplexTestCase):
    """Rejected interfaces leaked names and filters (KPLEX-17)"""

    def test_rejected_argument(self):
        self.start('file:direction=in,filename=/dev/null',
                   'file:direction=out,filename=/dev/null,name=out,'
                   'ifilter=-all,ofilter=GPGGA')
        self.assertIsNotNone(self.kp.wait())
        self.finish(expect_rc=1)

    def test_rejected_config_section(self):
        self.start(config='[file]\ndirection=in\nfilename=/dev/null\n'
                   '[file]\ndirection=out\nname=out\nofilter=-all\nbogus\n')
        self.assertIsNotNone(self.kp.wait())
        self.finish(expect_rc=1)

    def test_repeated_name(self):
        out, = self.file_run([([GGA], '')], ['name=a,name=b'])
        self.assertEqual(out, [GGA])


class InitFailureLeaks(KplexTestCase):
    """Interfaces that failed to initialise leaked (KPLEX-21)"""

    def failing_specs(self):
        return (
            'file:direction=out,name=dut,ofilter=-all,filename=/nonexistent/out',
            'serial:direction=in,name=dut,filename=/nonexistent',
            'pty:mode=slave,direction=in,name=dut',
            'tcp:mode=client,direction=out,name=dut,address=127.0.0.1,port=%d'
            % free_port(),
            'udp:direction=in,name=dut,address=127.0.0.1,type=multicast',
            'gofree:direction=in,name=dut,device=nosuchif0',
        )

    def test_failed_start(self):
        for spec in self.failing_specs():
            with self.subTest(spec=spec):
                self.start('file:direction=in,filename=/dev/null', spec)
                self.assertIsNotNone(self.kp.wait())
                self.finish(expect_rc=1)

    def test_optional_failure_keeps_running(self):
        src = self.endpoint('file', 'in')
        dst = self.endpoint('file', 'out')
        self.start(src, 'file:direction=out,optional=yes,ofilter=-all,'
                   'filename=/nonexistent/out', dst)
        self.transfer(src, dst)
        self.finish()


class GoFree(KplexTestCase):
    """Connecting to and switching MFDs (KPLEX-34)"""

    class Conn:
        def __init__(self, sock):
            self.sock = sock
            self.spec = 'fake MFD'

        def send(self, line):
            self.sock.sendall((line + '\r\n').encode('latin-1'))

    def mfd(self):
        ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        set_reuse(ls)
        ls.bind(('127.0.0.1', 0))
        ls.listen(1)
        ls.settimeout(0.2)
        self.addCleanup(ls.close)
        return ls

    def announce(self, services):
        msg = '{"IP":"127.0.0.1","Services":[%s]}\n' % services
        self.ann.sendto(msg.encode(), ('239.2.1.1', 2052))

    def connect(self, ls):
        """Announce ls until kplex connects to it"""
        port = ls.getsockname()[1]
        deadline = time.time() + TIMEOUT
        while True:
            self.assertLess(time.time(), deadline, self.kp.describe())
            self.announce('{"Service":"nmea-0183","Port":%d}' % port)
            try:
                conn, _ = ls.accept()
            except socket.timeout:
                continue
            self.addCleanup(conn.close)
            return conn, port

    def setUp(self):
        super().setUp()
        if not MCAST_IF:
            self.skipTest('no multicast-capable IPv4 interface found')
        self.ann = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(self.ann.close)
        self.ann.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                            socket.inet_aton(MCAST_IF[1]))
        self.ann.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)

    def test_connect_and_switch(self):
        dst = self.endpoint('file', 'out')
        self.start('gofree:device=' + MCAST_IF[0], dst)
        a, aport = self.connect(self.mfd())
        self.sync(self.Conn(a), dst)
        self.assertIn('connected to MFD at 127.0.0.1 port %d' % aport, self.kp.stderr())
        # A different MFD is only taken over 2 s after the last connection
        time.sleep(2.5)
        b, bport = self.connect(self.mfd())
        a.settimeout(TIMEOUT)
        self.assertEqual(a.recv(4096), b'')
        self.Conn(b).send(GLL)
        self.assertTrue(dst.collector.wait_for(lambda ls: GLL in ls, TIMEOUT),
                        self.kp.describe())
        self.finish()

    def test_strict(self):
        """Connections ignored strict= (KPLEX-46)"""
        dst = self.endpoint('file', 'out')
        self.start('gofree:strict=yes,device=' + MCAST_IF[0], dst)
        a, _ = self.connect(self.mfd())
        a.sendall((GLL + '\n').encode())
        self.sync(self.Conn(a), dst)
        self.assertNotIn(GLL, dst.collector.lines)
        self.finish()

    def test_nmea_service_without_port(self):
        """A port from another service was used (KPLEX-46)"""
        dst = self.endpoint('file', 'out')
        self.start('gofree:device=' + MCAST_IF[0], dst)
        wrong = self.mfd()
        for _ in range(5):
            self.announce('{"Service":"other","Port":%d},{"Service":"nmea-0183"}'
                          % wrong.getsockname()[1])
            time.sleep(0.1)
        self.connect(self.mfd())
        self.assertRaises(socket.timeout, wrong.accept)
        self.finish()


class TagBlocks(KplexTestCase):

    def parse_tag(self, line):
        m = TAG_RE.match(line)
        self.assertIsNotNone(m, 'no well formed TAG block: %r' % line)
        self.assertEqual(m.group('cs'), checksum(m.group('body')),
                         'bad TAG block checksum: %r' % line)
        params = dict(p.split(':', 1) for p in m.group('body').split(','))
        return params, m.group('sen'), m.group('body')


    def test_single_tag_stripped(self):
        out, = self.file_run([([TAG_S_C + GGA], '')], [''])
        self.assertEqual(out, [GGA])

    def test_chained_tags_stripped(self):
        lines = [TAG_G + TAG_S_C_AI + AIVDM_2_1]
        out, = self.file_run([(lines, '')], [''])
        self.assertEqual(out, [AIVDM_2_1])

    def test_tag_with_escapes_stripped(self):
        t = tagblock('s:GP0001,t:Port^20Bow^2CGPS^5C')
        out, = self.file_run([([t + GLL], '')], [''])
        self.assertEqual(out, [GLL])

    def test_all_tag_parameters_stripped(self):
        t = tagblock('c:1700000000123,d:ECDIS1,g:1-1-42,n:1045,r:45210,s:GP0001,t:hi')
        out, = self.file_run([([t + RMC], '')], [''])
        self.assertEqual(out, [RMC])

    def test_tagged_and_untagged_mixed(self):
        lines = [GGA, TAG_S_C + GLL, RMC, TAG_G + TAG_S_C_AI + AIVDM_2_1, DBT]
        out, = self.file_run([(lines, '')], [''])
        self.assertEqual(out, [GGA, GLL, RMC, AIVDM_2_1, DBT])

    def test_tag_input_strict_crlf(self):
        src = self.endpoint('tcpserver', 'in')
        dst = self.endpoint('file', 'out')
        self.start(src, dst)
        self.transfer(src, dst, [TAG_S_C + GGA, TAG_G + TAG_S_C_AI + AIVDM_2_1],
                      [GGA, AIVDM_2_1])
        self.finish()

    def test_tag_only_line_produces_nothing(self):
        lines = [GLL, TAG_S_C, RMC]
        out, = self.file_run([(lines, '')], [''])
        self.assertEqual(out, [GLL, RMC])

    def test_tag_only_line_after_sentence_without_checksum(self):
        nocs = '$GPGLL,4916.45,N,12311.12,W,225444,A'
        lines = [nocs, TAG_S_C, RMC]
        out, = self.file_run([(lines, '')], [''])
        self.assertEqual(out, [nocs, RMC])

    def test_tag_only_first_line(self):
        out, = self.file_run([([TAG_S_C, GGA], '')], [''])
        self.assertEqual(out, [GGA])

    def test_overlong_tag_not_forwarded(self):
        """TAG blocks are limited to 80 characters"""
        t = tagblock('t:' + 'x' * 90)
        out, = self.file_run([([t + GGA, RMC], '')], [''])
        self.assertTrue(all(l in (GGA, RMC) for l in out), out)
        self.assertIn(RMC, out)

    def test_tag_at_length_limit(self):
        """An 81 character TAG block overflowed the TAG buffer (KPLEX-5)"""
        t80, t81 = (tagblock('t:' + 'x' * (n - 7)) for n in (80, 81))
        self.assertEqual((len(t80), len(t81)), (80, 81))
        out, = self.file_run([([t80 + GGA, t81 + RMC], '')], [''])
        self.assertEqual(out, [GGA, RMC])


    def test_srctag_yes_named(self):
        out, = self.file_run([([GGA, VDM], '')], ['name=myout,srctag=yes'])
        self.assertEqual(len(out), 2)
        for line, sen in zip(out, [GGA, VDM]):
            params, s, body = self.parse_tag(line)
            self.assertEqual(body, 's:myout')
            self.assertEqual(s, sen)

    def test_srctag_yes_unnamed_is_kplex(self):
        out, = self.file_run([([GGA], '')], ['srctag=yes'])
        self.assertEqual(out, ['\\s:kplex*23\\' + GGA])

    def test_srctag_truncated_to_15(self):
        out, = self.file_run([([GGA], '')], ['name=abcdefghijklmnopqrst,srctag=yes'])
        params, s, _ = self.parse_tag(out[0])
        self.assertEqual(params['s'], 'abcdefghijklmno')

    def test_srctag_input(self):
        out, = self.file_run([([GGA], 'name=gps1'), ([DBT], 'name=sounder'),
                              ([RMC], '')],
                             ['srctag=input'])
        srcs = {}
        for line in out:
            params, s, _ = self.parse_tag(line)
            srcs[s] = params['s']
        self.assertEqual(srcs, {GGA: 'gps1', DBT: 'sounder', RMC: 'kplex'})

    def test_srctag_no(self):
        out, = self.file_run([([GGA], '')], ['name=x,srctag=no'])
        self.assertEqual(out, [GGA])

    def test_timestamp_seconds(self):
        t0 = int(time.time())
        out, = self.file_run([([GGA], '')], ['timestamp=s'])
        t1 = int(time.time())
        params, s, body = self.parse_tag(out[0])
        self.assertEqual(s, GGA)
        self.assertRegex(params['c'], r'^\d{10}$')
        self.assertTrue(t0 <= int(params['c']) <= t1, (t0, params['c'], t1))

    def test_timestamp_milliseconds(self):
        t0 = int(time.time() * 1000)
        out, = self.file_run([([GGA], '')], ['timestamp=ms'])
        t1 = int(time.time() * 1000)
        params, s, _ = self.parse_tag(out[0])
        self.assertRegex(params['c'], r'^\d{13}$')
        self.assertTrue(t0 - 1000 <= int(params['c']) <= t1 + 1000)

    def test_srctag_and_timestamp_combined(self):
        out, = self.file_run([([GGA], '')], ['name=nav,srctag=yes,timestamp=s'])
        params, s, body = self.parse_tag(out[0])
        self.assertRegex(body, r'^s:nav,c:\d{10}$')

    def test_input_tag_replaced_not_passed_through(self):
        out, = self.file_run([([TAG_S_C + GGA], 'name=in1')], ['srctag=input'])
        params, s, body = self.parse_tag(out[0])
        self.assertEqual(body, 's:in1')
        self.assertEqual(s, GGA)

    def _tag_output(self, kind):
        src = self.endpoint('file', 'in')
        dst = self.endpoint(kind, 'out', 'name=tagged,srctag=yes,timestamp=ms')
        self.start(src, dst)
        self.sync(src, dst)
        self.send_all(src, [GGA, VDM])
        dst.collector.wait_data(2)
        time.sleep(QUIET)
        data = dst.collector.data
        self.assertEqual(len(data), 2, data)
        for line, sen in zip(data, [GGA, VDM]):
            params, s, _ = self.parse_tag(line)
            self.assertEqual(s, sen)
            self.assertEqual(params['s'], 'tagged')
            self.assertRegex(params['c'], r'^\d{13}$')
        self.finish()

    def test_tag_output_tcpserver(self):
        self._tag_output('tcpserver')

    def test_tag_output_tcpclient(self):
        self._tag_output('tcpclient')

    def test_tag_output_udpunicast(self):
        self._tag_output('udpunicast')

    def test_tag_output_udpmulticast(self):
        self._tag_output('udpmulticast')

    def test_tag_output_udpbroadcast(self):
        self._tag_output('udpbroadcast')

    def test_tag_output_ptymaster(self):
        self._tag_output('ptymaster')

    def test_tag_output_ptyslave(self):
        self._tag_output('ptyslave')


class ChecksumLoose(KplexTestCase):
    """KPLEX-31"""

    LINES = [GLL, GLL[:-1] + ('0' if GLL[-1] != '0' else '1'), GLL[:-3], GLL[:-1]]
    EXPECTED = [GLL, GLL[:-3]]

    def test_interface(self):
        out, = self.file_run([(self.LINES, 'checksum=loose')], [''])
        self.assertEqual(out, self.EXPECTED)

    def test_global(self):
        out, = self.file_run([(self.LINES, '')], [''], options=['checksum=loose'])
        self.assertEqual(out, self.EXPECTED)


class Filters(KplexTestCase):

    def run_ifilter(self, flt, lines=PAYLOAD):
        out, = self.file_run([(lines, 'ifilter=' + flt)], [''])
        return out

    def run_ofilter(self, flt, lines=PAYLOAD):
        out, = self.file_run([(lines, '')], ['ofilter=' + flt])
        return out

    def check_both(self, flt, expected, lines=PAYLOAD):
        self.assertEqual(self.run_ifilter(flt, lines), expected, 'ifilter=' + flt)
        self.tearDown()
        self.setUp()
        self.assertEqual(self.run_ofilter(flt, lines), expected, 'ofilter=' + flt)

    def test_no_filter_passes_all(self):
        self.check_both('+all', PAYLOAD)

    def test_deny_all(self):
        self.check_both('-all', [])

    def test_deny_one(self):
        self.check_both('-SDDBT', [l for l in PAYLOAD if l != DBT])

    def test_allow_without_deny_is_pointless(self):
        self.check_both('+GP***:+AI***:+SDDBT', PAYLOAD)

    def test_allow_list_then_deny_all(self):
        self.check_both('+GP***:+AIVDM:+SDDBT:-all', [GGA, GLL, RMC, DBT, VDM])

    def test_order_matters(self):
        self.check_both('-all:+GPGGA', [])

    def test_first_match_wins(self):
        self.check_both('+GPRMC:-GP***', [l for l in PAYLOAD if l not in (GGA, GLL)])

    def test_wildcard_any_position(self):
        self.check_both('+**G**:-all', [GGA, GLL, GSV])
        self.tearDown()
        self.setUp()
        self.check_both('+***M*:-all', [RMC, PGRMZ])

    def test_talker_wildcard(self):
        self.check_both('-GP***', [DBT, MWV, VDM, GSV, PGRMZ])

    def test_ais_encapsulation_sentence(self):
        self.check_both('+AIVDM:-all', [VDM])

    def test_proprietary(self):
        self.check_both('+PGRMZ:-all', [PGRMZ])
        self.tearDown()
        self.setUp()
        self.check_both('-P****', [l for l in PAYLOAD if l != PGRMZ])

    def test_filter_ignores_tag_block(self):
        self.check_both('+GPGGA:-all', [GGA], lines=[TAG_S_C + GGA, TAG_S_C + RMC])

    def test_ofilter_only_affects_its_output(self):
        a, b = self.file_run([(PAYLOAD, '')], ['ofilter=+GPGGA:-all', ''])
        self.assertEqual(a, [GGA])
        self.assertEqual(b, PAYLOAD)

    def test_ifilter_only_affects_its_input(self):
        out, = self.file_run([([GGA, RMC], 'ifilter=-GPGGA'), ([GGA, DBT], '')], [''])
        self.assertEqual(sorted(out), sorted([RMC, GGA, DBT]))

    def test_ifilter_then_ofilter(self):
        out, = self.file_run([(PAYLOAD, 'ifilter=-GPGGA')],
                             ['ofilter=-GPRMC'])
        self.assertEqual(out, [l for l in PAYLOAD if l not in (GGA, RMC)])

    def test_ofilter_by_source_interface(self):
        out, = self.file_run([([GGA, DBT], 'name=gps'), ([RMC, MWV], 'name=other')],
                             ['ofilter=+GP***%gps:-GP***:+SDDBT%gps:-all'])
        self.assertEqual(sorted(out), sorted([GGA, DBT]))

    def test_ofilter_all_by_source(self):
        out, = self.file_run([([GGA, DBT], 'name=gps'), ([RMC, MWV], 'name=other')],
                             ['ofilter=-all%other'])
        self.assertEqual(sorted(out), sorted([GGA, DBT]))

    def test_ifilter_ignored_on_output(self):
        out, = self.file_run([(PAYLOAD, '')], ['ifilter=-all'])
        self.assertEqual(out, PAYLOAD)

    def test_ofilter_ignored_on_input(self):
        out, = self.file_run([(PAYLOAD, 'ofilter=-all')], [''])
        self.assertEqual(out, PAYLOAD)

    def test_bidirectional_uses_ifilter_in_ofilter_out(self):
        fin = self.endpoint('file', 'in')
        both = self.endpoint('tcpserver', 'both',
                             'ifilter=+PKPLX:+GPGGA:-all,ofilter=+PKPLX:+GPRMC:-all')
        fout = self.endpoint('file', 'out')
        self.start(fin, both, fout)
        self.sync(both, fout)
        self.sync(fin, both)
        self.send_all(both, [GGA, RMC, DBT])
        self.send_all(fin, [GGA, RMC, DBT])
        self.expect(both, [RMC])
        fout.collector.wait_data(4)
        time.sleep(QUIET)
        self.assertEqual(sorted(fout.collector.data), sorted([GGA, GGA, RMC, DBT]))
        self.finish()

    def test_tcp_server_connections_inherit_ofilter(self):
        fin = self.endpoint('file', 'in')
        srv = self.endpoint('tcpserver', 'out', 'ofilter=+PKPLX:+GPGGA:-all')
        self.start(fin, srv)
        second = TcpServerSide(self, 'out')
        second.port, second.spec = srv.port, srv.spec
        self.endpoints.append(second)
        second.post()
        self.sync(fin, srv)
        self.sync(fin, second)
        self.send_all(fin, PAYLOAD)
        self.expect(srv, [GGA])
        self.expect(second, [GGA])
        self.finish()

    def test_tcp_server_input_inherits_ifilter(self):
        srv = self.endpoint('tcpserver', 'in', 'ifilter=+PKPLX:-SDDBT')
        fout = self.endpoint('file', 'out')
        self.start(srv, fout)
        self.transfer(srv, fout, PAYLOAD, [l for l in PAYLOAD if l != DBT])
        self.finish()

    def test_ofilter_on_udp_output(self):
        fin = self.endpoint('file', 'in')
        dst = self.endpoint('udpunicast', 'out', 'ofilter=+PKPLX:+**DBT:-all')
        self.start(fin, dst)
        self.transfer(fin, dst, PAYLOAD, [DBT])
        self.finish()

    def test_ifilter_on_pty_input(self):
        src = self.endpoint('ptymaster', 'in', 'ifilter=-AI***')
        fout = self.endpoint('file', 'out')
        self.start(src, fout)
        self.transfer(src, fout, PAYLOAD, [l for l in PAYLOAD if l != VDM])
        self.finish()

    def test_limit_rule(self):
        fin = self.endpoint('file', 'in')
        fout = self.endpoint('file', 'out', 'ofilter=~GPRMC/1')
        self.start(fin, fout)
        self.sync(fin, fout)
        self.send_all(fin, [RMC, GGA, RMC, RMC])
        fout.collector.wait_data(2)
        time.sleep(1.5)
        self.send_all(fin, [RMC, GGA])
        self.expect(fout, [RMC, GGA, RMC, GGA])
        self.finish()

    def test_limit_rule_per_tcp_connection(self):
        """tcp server connections shared one rate limit (KPLEX-41)"""
        port = free_port(socket.SOCK_STREAM)
        fin = self.endpoint('file', 'in')
        self.start(fin, 'tcp:mode=server,direction=out,address=127.0.0.1,'
                   'port=%d,ofilter=~GPRMC/3600' % port)
        clients = []
        for _ in range(2):
            c = socket.create_connection(('127.0.0.1', port), timeout=TIMEOUT)
            c.settimeout(0.2 * SLOW)
            self.addCleanup(c.close)
            clients.append(c)
        got = [b'', b'']

        def read_all():
            for i, c in enumerate(clients):
                try:
                    got[i] += c.recv(4096)
                except socket.timeout:
                    pass
        deadline = time.time() + TIMEOUT
        n = 0
        while not all(PROBE_PREFIX.encode() in g for g in got):
            self.assertLess(time.time(), deadline, self.kp.describe())
            n += 1
            fin.send(probe(n))
            read_all()
        self.send_all(fin, [RMC, RMC])
        time.sleep(QUIET)
        read_all()
        self.assertEqual([g.count(b'$GPRMC') for g in got], [1, 1])
        self.finish()

    def test_limit_rule_ifilter_with_deny(self):
        out, = self.file_run([([RMC, GGA, RMC, DBT, RMC], 'ifilter=~GPRMC/3600:-all')],
                             [''])
        self.assertEqual(out, [RMC])

    def test_invalid_filters_rejected(self):
        inp = self.tmpfile('in')
        open(inp, 'w').close()
        accepted = []
        for bad in ['GPGGA', '+GPGGAX', '~GPRMC', '~GPRMC/x', '+GPGGA/5',
                    '+GPGGA%nosuchif', '+GPGGA::-all']:
            out = self.tmpfile('out')
            p = subprocess.run([KPLEX, '-f', '-', 'file:direction=in,filename=' + inp,
                                'file:direction=out,filename=%s,ofilter=%s' % (out, bad)],
                               capture_output=True, timeout=TIMEOUT)
            if p.returncode == 0:
                accepted.append(bad)
        self.assertEqual(accepted, [], 'invalid filters accepted')

    def test_invalid_filters_not_leaked(self):
        """Rejected filters leaked rate limits and source names (KPLEX-13)"""
        for bad in ('~GPRMC', '+GPGGA%src/5', '+GPGGA:~GPRMC'):
            with self.subTest(filter=bad):
                self.start('file:direction=in,filename=/dev/null',
                           'file:direction=out,filename=/dev/null,ofilter=' + bad)
                self.assertIsNotNone(self.kp.wait())
                self.finish(expect_rc=1)


if __name__ == '__main__':
    print('kplex: %s' % KPLEX, file=sys.stderr)
    print('valgrind: %s' % ('%s (%s)' % (VALGRIND, VALGRIND_VERSION)
                            if VALGRIND else 'not used'), file=sys.stderr)
    print('loopback if: %s, broadcast if: %s, multicast if: %s'
          % (LOOPBACK_IF, BCAST_IF, MCAST_IF), file=sys.stderr)
    unittest.main()
