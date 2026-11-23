import io
import struct
import sys
import threading
import time
import unittest
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import av
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from activity_transport import DesktopFishing, StreamSession


class StreamTests(unittest.TestCase):
    def test_decodes_framed_h264_and_crops_to_calibrated_game(self):
        encoder = av.CodecContext.create('libx264', 'w')
        encoder.width, encoder.height = 112, 192
        encoder.pix_fmt = 'yuv420p'
        encoder.time_base = Fraction(1, 60)
        encoder.options = {'tune': 'zerolatency', 'preset': 'ultrafast'}
        image = av.VideoFrame.from_ndarray(np.zeros((192, 112, 3), dtype=np.uint8), format='bgr24')
        packets = list(encoder.encode(image)) + list(encoder.encode(None))
        session = SimpleNamespace(raw_size=(224, 384), box=lambda: (8, 12, 216, 372))
        player = StreamSession(session, Mock(), None, observe=True)
        player.size = (112, 192)
        feed = io.BytesIO(b''.join(struct.pack('>QI', 1_000_000, packet.size) + bytes(packet)
                                   for packet in packets))
        def receive(size):
            data = feed.read(min(size, 19))
            if not data:
                player.closed.wait(4)
            return data
        player.video = Mock()
        player.video.recv.side_effect = receive
        player.reader = threading.Thread(target=player.decode, args=(av,), daemon=True)
        try:
            player.reader.start()
            self.assertEqual(player.capture_bgr().shape, (180, 104, 3))
            self.assertLess(time.perf_counter() - player.frame_time, .2)
        finally:
            player.close()


class DesktopTests(unittest.TestCase):
    def test_touch_routes_to_android_and_blocks_after_occlusion(self):
        stop = threading.Event()
        client = Mock()
        session = SimpleNamespace(point=lambda name: (110, 300), client=client,
                                  target=SimpleNamespace(logical_id=2), stop=stop)
        area = [0, 0, 240, 426]
        with patch('activity_transport.window_at', return_value=7) as window, \
             patch('activity_transport.window_name', return_value=['MuMu', 'Game']), \
             patch('activity_transport.window_bounds', return_value=area):
            player = DesktopFishing(session, Mock(), Mock(),
                                    {'box': area, 'bounds': area, 'window': ['MuMu', 'Game']})
            player.frame_time = time.perf_counter()
            self.assertTrue(player.tap('fish_action', lambda: True))
            client.run.assert_called_once_with(
                ['shell', 'input', '-d', '2', 'tap', '110', '300'], stop=stop)
            window.return_value = 8
            with self.assertRaisesRegex(RuntimeError, '遮挡'):
                player.tap('fish_action', lambda: True)
            self.assertEqual(client.run.call_count, 1)

    def test_touch_scales_coordinates_and_skips_stale_or_cancelled_input(self):
        session = SimpleNamespace(raw_size=(224, 384), point=lambda name: (110, 300))
        player = StreamSession(session, Mock(), None, observe=False)
        player.size = (112, 192)
        player.control = Mock()
        fmt = '>BBQiiHHHII'
        try:
            player.frame_time = time.perf_counter()-1
            self.assertFalse(player.tap('fish_action', lambda: True))
            player.frame_time = time.perf_counter()
            player.latest = (player.frame_time, None)
            self.assertFalse(player.tap('fish_action', lambda: False))
            self.assertTrue(player.tap('fish_action', lambda: True))
            player.control.sendall.assert_called_once()
            messages = list(struct.iter_unpack(fmt, player.control.sendall.call_args.args[0]))
            self.assertEqual(messages, [(2, action, (1 << 64)-2, 55, 150, 112, 192, pressure, 0, 0)
                                        for action, pressure in ((0, 65535), (1, 0))])
        finally:
            player.close()

    def test_catalog_swipe_uses_stream_and_releases_pointer_on_stop(self):
        for stopped in (False, True):
            session = SimpleNamespace(raw_size=(224, 384), box=lambda: (0, 0, 224, 384),
                                      stop=Mock())
            session.stop.wait.return_value = stopped
            player = StreamSession(session, Mock(), None, observe=False)
            player.size = (112, 192)
            player.latest = (time.perf_counter(), None)
            player.control = Mock()
            player.swipe_catalog()
            packets = [struct.unpack('>BBQiiHHHII', call.args[0])
                       for call in player.control.sendall.call_args_list]
            self.assertEqual([p[1] for p in packets], [0, 1] if stopped else [0]+[2]*16+[1])
            if not stopped:
                self.assertGreater(packets[0][4], packets[-1][4])
