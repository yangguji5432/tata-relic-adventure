"""Shared activity transport and optional Windows capture for fishing."""
import ctypes
from ctypes import wintypes
from fractions import Fraction
import math
import secrets
import socket
import struct
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from zipfile import BadZipFile, ZipFile
from PIL import Image

from adb_backend import AdbError

SCRCPY_VERSION = '3.3.4'
FRESH_SECONDS = .18


def window_at(x, y):
    user = ctypes.windll.user32
    user.WindowFromPhysicalPoint.argtypes = (wintypes.POINT,)
    user.WindowFromPhysicalPoint.restype = wintypes.HWND
    user.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user.GetAncestor.restype = wintypes.HWND
    return user.GetAncestor(user.WindowFromPhysicalPoint(wintypes.POINT(x, y)), 2)


def window_name(hwnd):
    user = ctypes.windll.user32
    title = ctypes.create_unicode_buffer(512)
    name = ctypes.create_unicode_buffer(256)
    user.GetWindowTextW(wintypes.HWND(hwnd), title, len(title))
    user.GetClassNameW(wintypes.HWND(hwnd), name, len(name))
    return [name.value, title.value]


def window_bounds(hwnd):
    rect = wintypes.RECT()
    if not ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), 9, ctypes.byref(rect), ctypes.sizeof(rect)):
        return [rect.left, rect.top, rect.right, rect.bottom]
    raise AdbError('无法读取 MuMu 窗口位置，请重新框选。')


class TargetWatch:
    """Keep slow ADB queries off the frame and timing paths."""
    def __init__(self, session):
        self.session = session
        self.closed = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self.poll, daemon=True)

    def poll(self):
        while not self.closed.wait(.25):
            if self.session.stop.is_set():
                return
            try:
                self.session.guard(force=True)
            except Exception as exc:
                self.error = exc
                return

    def check(self):
        if self.error is not None:
            raise self.error
        if self.session.stop.is_set():
            raise AdbError('任务已停止。')
        if time.monotonic() - self.session.last_check > 1.2:
            raise AdbError('无法及时确认安卓游戏画面，任务已暂停。')


class DesktopFishing:
    def __init__(self, session, watch, screen, calibration):
        self.session = session
        self.watch = watch
        self.screen = screen
        x0, y0, x1, y1 = calibration['box']
        self.area = dict(left=x0, top=y0, width=x1-x0, height=y1-y0)
        self.probes = [
            (x, y) for x in (x0+2, (x0+x1)//2, x1-3)
            for y in (y0+2, (y0+y1)//2, y1-3)
        ]
        self.window = window_at(*self.probes[4])
        self.bounds = calibration['bounds']
        if not self.window or window_name(self.window) != calibration['window']:
            raise AdbError('前台选区找不到已校准的窗口，请显示 MuMu 或重新框选。')
        self.check_visible()

    def check_visible(self):
        if (window_bounds(self.window) != self.bounds
                or any(window_at(x, y) != self.window for x, y in self.probes)):
            raise AdbError('前台钓鱼选区被遮挡或窗口位置已变，请显示完整画面后重启。')

    def capture_game(self):
        import numpy as np
        self.watch.check()
        self.check_visible()
        started = time.perf_counter()
        shot = self.screen.grab(self.area)
        self.frame_time = (started + time.perf_counter()) / 2
        return np.asarray(shot)[:, :, :3]

    def tap(self, name, before_input):
        if not before_input():
            return False
        self.watch.check()
        self.check_visible()
        if time.perf_counter() - self.frame_time > FRESH_SECONDS:
            return False
        x, y = self.session.point(name)
        self.session.client.run(['shell', 'input', '-d', str(self.session.target.logical_id),
                                 'tap', str(x), str(y)], stop=self.session.stop)
        return True


def read_exact(conn, size):
    data = bytearray()
    while len(data) < size:
        chunk = conn.recv(size-len(data))
        if not chunk:
            raise EOFError('scrcpy 已断开')
        data.extend(chunk)
    return bytes(data)


def touch_packet(action, x, y, width, height):
    # scrcpy 3.3.4 INJECT_TOUCH_EVENT, using finger pointer ID (-2).
    return struct.pack('>BBQiiHHHII', 2, action, (1 << 64)-2, x, y, width, height,
                       0 if action == 1 else 65535, 0, 0)


class StreamSession:
    def __init__(self, session, watch, server, observe, max_size=1600):
        self.session = session
        self.watch = watch
        self.server = server
        self.observe = observe
        self.max_size = max_size
        self.video = self.control = self.process = self.reader = self.port = None
        self.latest = self.error = None
        self.condition = threading.Condition()
        self.closed = threading.Event()
        self.last_frame = None

    def start(self):
        import av
        try:
            with ZipFile(self.server) as archive:
                archive.getinfo('classes.dex')
        except (BadZipFile, KeyError, OSError) as exc:
            raise AdbError('请选择 scrcpy 3.3.4 压缩包解压后的 scrcpy-server 文件。') from exc
        client = self.session.client
        stop = self.session.stop
        stream_id = secrets.token_hex(4)
        # The server expects a nonnegative 31-bit session ID.
        stream_id = f'{int(stream_id, 16) & 0x7fffffff:08x}'
        remote = f'/data/local/tmp/tata-scrcpy-{stream_id}.jar'
        self.remote = remote
        client.run(['push', str(self.server), remote], stop=stop)
        self.port = int(client.run(['forward', 'tcp:0', f'localabstract:scrcpy_{stream_id}'],
                                   stop=stop).strip())
        self.process = subprocess.Popen(
            [client.path, '-s', client.serial, 'shell', f'CLASSPATH={remote}',
             'app_process', '/', 'com.genymobile.scrcpy.Server', SCRCPY_VERSION,
             f'scid={stream_id}', 'tunnel_forward=true', 'audio=false',
             f'control={str(not self.observe).lower()}', 'send_device_meta=false',
             f'display_id={self.session.target.logical_id}', f'max_size={self.max_size}', 'max_fps=60',
             'clipboard_autosync=false', 'cleanup=false', 'log_level=warn'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        deadline = time.monotonic()+8
        while not stop.is_set() and time.monotonic() < deadline and self.process.poll() is None:
            try:
                candidate = socket.create_connection(('127.0.0.1', self.port), timeout=.3)
                try:
                    if read_exact(candidate, 1) != b'\0':
                        raise EOFError('scrcpy 握手异常')
                except (OSError, EOFError):
                    candidate.close()
                    raise
                self.video = candidate
                break
            except (OSError, EOFError):
                stop.wait(.05)
        if self.video is None:
            raise AdbError('scrcpy 握手失败，请核对 3.3.4 服务文件及 MuMu 游戏画面。')
        if not self.observe:
            self.control = socket.create_connection(('127.0.0.1', self.port), timeout=1)
            self.control.settimeout(.12)
            self.control.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.video.settimeout(4)
        header = read_exact(self.video, 12)
        codec, width, height = struct.unpack('>4sII', header)
        if codec != b'h264' or width < 100 or height < 180:
            raise AdbError('scrcpy 视频格式或画面尺寸异常。')
        self.size = (width, height)
        android_w, android_h = self.session.raw_size
        if abs(width/height - android_w/android_h) > .015:
            raise AdbError('后台视频与 ADB 校准画面比例不一致，请核对游戏显示画面。')
        self.reader = threading.Thread(target=self.decode, args=(av,), daemon=True)
        self.reader.start()

    def decode(self, av):
        try:
            decoder = av.CodecContext.create('h264', 'r')
            decoder.thread_count = 1
            config = b''
            offset = math.inf
            while not self.closed.is_set():
                flags, size = struct.unpack('>QI', read_exact(self.video, 12))
                if not 0 < size <= 8_000_000:
                    raise ValueError('scrcpy 视频包大小异常')
                payload = read_exact(self.video, size)
                if flags >> 63:
                    config += payload
                    if len(config) > 1_000_000:
                        raise ValueError('scrcpy 视频配置异常')
                    continue
                pts = flags & ((1 << 62)-1)
                offset = min(offset, time.perf_counter() - pts/1e6)
                packet = av.Packet(config + payload)
                config = b''
                packet.pts = pts
                packet.time_base = Fraction(1, 1_000_000)
                for frame in decoder.decode(packet):
                    if (frame.width, frame.height) != self.size:
                        raise ValueError('后台视频尺寸变化，请重新启动活动。')
                    timestamp = offset + (frame.pts if frame.pts is not None else pts)/1e6
                    with self.condition:
                        self.latest = (timestamp, frame)
                        self.condition.notify()
        except Exception as exc:
            with self.condition:
                self.error = exc
                self.condition.notify_all()

    def guard(self):
        self.watch.check()
        if self.error is not None:
            raise AdbError(f'后台视频中断，任务已暂停。{self.error}') from self.error

    def next_frame(self):
        deadline = time.monotonic()+4
        with self.condition:
            while True:
                self.guard()
                if self.latest is not None and self.latest is not self.last_frame:
                    self.last_frame = self.latest
                    self.frame_time, frame = self.latest
                    return frame
                if time.monotonic() >= deadline:
                    raise AdbError('后台视频长时间没有新帧，任务已暂停。')
                self.condition.wait(.05)

    def capture_bgr(self):
        frame = self.next_frame()
        l, t, r, b = self.scaled_box()
        return frame.to_ndarray(format='bgr24')[t:b, l:r]

    def capture_game(self):
        frame = self.next_frame()
        return frame.to_image().crop(self.scaled_box()).resize((994, 1768))

    def scaled_box(self):
        w, h = self.size
        aw, ah = self.session.raw_size
        l, t, r, b = self.session.box()
        return round(l*w/aw), round(t*h/ah), round(r*w/aw), round(b*h/ah)

    def packet_at(self, action, x, y):
        w, h = self.size
        aw, ah = self.session.raw_size
        return touch_packet(action, min(w-1, round(x*w/aw)), min(h-1, round(y*h/ah)), w, h)

    def require_control(self):
        self.guard()
        if self.control is None:
            raise AdbError('当前后台视频连接仅供观察。')
        if self.latest is None:
            self.next_frame()
        if time.perf_counter() - self.latest[0] > 1:
            raise AdbError('后台视频没有及时更新，任务已暂停。')

    def tap(self, name, before_input=None):
        if before_input is not None:
            if not before_input() or time.perf_counter() - self.frame_time > FRESH_SECONDS:
                return False
        self.require_control()
        x, y = self.session.point(name)
        self.control.sendall(self.packet_at(0, x, y) + self.packet_at(1, x, y))
        return True

    def swipe_catalog(self, down=True):
        self.require_control()
        l, t, r, b = self.session.box()
        x = round(l+(r-l)*.8)
        start, end = (.78, .22) if down else (.22, .78)
        y = round(t+(b-t)*start)
        self.control.sendall(self.packet_at(0, x, y))
        try:
            for step in range(1, 17):
                if self.session.stop.wait(.025):
                    break
                self.guard()
                y = round(t+(b-t)*(start+(end-start)*step/16))
                self.control.sendall(self.packet_at(2, x, y))
        finally:
            # Release the pointer even if F9 interrupts the gesture.
            self.control.sendall(self.packet_at(1, x, y))

    def close(self):
        self.closed.set()
        for connection in (self.video, self.control):
            if connection is not None:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                connection.close()
        if self.reader is not None:
            self.reader.join(timeout=.5)
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.port is not None:
            try:
                self.session.client.run(['forward', '--remove', f'tcp:{self.port}'], timeout=2)
            except AdbError:
                pass
        if hasattr(self, 'remote'):
            try:
                self.session.client.run(['shell', 'rm', '-f', self.remote], timeout=2)
            except AdbError:
                pass


@contextmanager
def transport(session, mode='stream', calibration=None, server=None, observe=True, max_size=1600):
    session.raw_capture()
    if mode == 'adb':
        yield session
        return
    watch = TargetWatch(session)
    watch.thread.start()
    try:
        if mode == 'desktop':
            import mss
            with mss.MSS() as screen:
                yield DesktopFishing(session, watch, screen, calibration)
        else:
            stream = StreamSession(session, watch, Path(server), observe, max_size)
            try:
                stream.start()
                yield stream
            finally:
                stream.close()
    finally:
        watch.closed.set()
