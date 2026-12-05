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
from activity_transport import StreamSession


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


    def test_touch_scales_coordinates_and_skips_stale_or_cancelled_input(self):
        session = SimpleNamespace(raw_size=(224, 384), point=lambda name: (110, 300))
        player = StreamSession(session, Mock(), None, observe=False)
        player.size = (112, 192)
        player.control = Mock()
        fmt = '>BBQiiHHHII'
        try:
            player.latest = (time.perf_counter(), None)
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

    def test_shared_tap_log_uses_the_exact_coordinates_and_frame_age(self):
        session=SimpleNamespace(raw_size=(224,384),point=lambda name:(110,300))
        player=StreamSession(session,Mock(),None,observe=False)
        player.size=(112,192)
        player.control=Mock()
        player.on_tap=Mock()
        player.frame_time=100.0
        player.latest=(100.1,None)
        for target in ('retreat','fish_action','hunt_lock'):
            with self.subTest(target=target):
                with patch('activity_transport.time.perf_counter',return_value=100.125), \
                     patch('activity_transport.time.time',return_value=123.25):
                    self.assertTrue(player.tap(target))
                record=player.on_tap.call_args.args[0]
                self.assertEqual((record.name,record.started_at),(target,123.25))
                self.assertEqual(record.android_point,(110,300))
                packet=player.control.sendall.call_args.args[0]
                xy=struct.unpack_from('>BBQiiHHHII',packet)[3:5]
                self.assertEqual(record.stream_point,xy)
                self.assertEqual(record.frame_age_ms,125)
                self.assertTrue(record.sent)
        self.assertEqual(player.on_tap.call_count,3)
        self.assertEqual(player.control.sendall.call_count,3)

    def test_unsent_work_is_not_logged_as_tap_and_socket_failure_is_visible(self):
        session=SimpleNamespace(raw_size=(224,384),point=lambda name:(110,300))
        player=StreamSession(session,Mock(),None,observe=False)
        player.size=(112,192)
        player.control=Mock()
        player.on_tap=Mock()
        player.frame_time=time.perf_counter()
        player.latest=(player.frame_time,None)
        self.assertFalse(player.tap('fish_action',lambda:False))
        player.on_tap.assert_not_called()
        player.control.sendall.assert_not_called()
        player.control.sendall.side_effect=OSError('connection closed')
        with self.assertRaisesRegex(OSError,'connection closed'):
            player.tap('hunt_exit')
        player.on_tap.assert_called_once()
        self.assertFalse(player.on_tap.call_args.args[0].sent)

    def test_wait_for_frame_releases_at_fishing_deadline(self):
        player = StreamSession(Mock(), Mock(), None, observe=True)
        sentinel = object()
        player.latest = player.last_frame = (time.perf_counter(), sentinel)
        deadline = time.perf_counter() + .01
        self.assertIsNone(player.capture_bgr_until(deadline))
        self.assertGreaterEqual(time.perf_counter(), deadline)
        player.latest = (time.perf_counter(), sentinel)
        self.assertIs(player.next_frame(), sentinel)
