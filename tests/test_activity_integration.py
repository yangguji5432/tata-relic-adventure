from pathlib import Path
import sys,tempfile,threading,unittest
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from audio_alert import AudioPlayer
import app

class CustomAudioTests(unittest.TestCase):
    def test_selected_wav_is_played_asynchronously(self):
        source=Path(__file__).resolve().parents[1]/'assets/hunt/shaman_alert.wav'
        player=AudioPlayer()
        with patch('winsound.PlaySound') as play:
            player.play(str(source))
        self.assertEqual(Path(play.call_args.args[0]),source)
        import winsound
        self.assertTrue(play.call_args.args[1]&winsound.SND_ASYNC)

    def test_mp3_rewinds_cached_alias_without_opening_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            source=Path(directory)/'我的 提示音.mp3';source.write_bytes(b'test')
            player=AudioPlayer()
            with patch.object(player,'command') as command,patch('winsound.PlaySound'):
                player.play(str(source));player.play(str(source))
            commands=[call.args[0] for call in command.call_args_list]
            self.assertEqual(sum(c.startswith('open ') for c in commands),1)
            self.assertEqual(sum(c.startswith('seek ') for c in commands),2)

    def test_missing_or_unsupported_files_are_rejected(self):
        with self.assertRaises(ValueError):AudioPlayer.validate('missing.wav')
        with tempfile.NamedTemporaryFile(suffix='.txt') as source:
            with self.assertRaises(ValueError):AudioPlayer.validate(source.name)

class ActivityExclusionTests(unittest.TestCase):
    def ui(self):
        ui=app.App.__new__(app.App);ui.worker=None;return ui

    def test_fishing_worker_blocks_other_activity(self):
        ui=self.ui();ui.worker=Mock();ui.worker.is_alive.return_value=True
        self.assertTrue(ui.busy())
        with patch('app.messagebox.showinfo'):
            self.assertFalse(ui.idle())

    def test_other_activity_blocks_fishing(self):
        ui=self.ui();ui.worker=Mock();ui.worker.is_alive.return_value=True;ui.get_session=Mock()
        with patch('app.messagebox.showinfo'):
            ui.start_fishing()
        ui.get_session.assert_not_called()

    def test_stop_signals_shared_adb_worker(self):
        ui=self.ui();ui.stop=threading.Event();ui.status=Mock()
        ui.request_stop();self.assertTrue(ui.stop.is_set())


    def test_activity_entry_ignores_legacy_mode_and_uses_shared_stream(self):
        from contextlib import nullcontext
        with tempfile.NamedTemporaryFile() as fake_server:
            ui=self.ui()
            ui.q=Mock()
            ui.stream_server=Mock()
            ui.stream_server.get.return_value=fake_server.name
            ui.settings={'fish_mode':'desktop','activity_mode':'adb'}
            session=Mock()
            stream=Mock()
            fn=Mock()
            ui.begin=Mock(side_effect=lambda label,work,delay:work())
            with patch('app.activity_transport.transport',return_value=nullcontext(stream)) as transport:
                ui.run_activity('钓鱼助手',fn,session=session,observe=True,max_size=960)
            transport.assert_called_once_with(session,fake_server.name,True,960)
            fn.assert_called_once_with(stream)
            ui.q.reset_mock()
            sentinel=object()
            stream.on_tap(sentinel)
            ui.q.put.assert_called_once_with(('tap_log',('钓鱼助手',sentinel)))

    def test_tap_log_formats_named_action_and_both_coordinates(self):
        record=app.activity_transport.TapRecord('retreat',12,(250,700),(125,350),811,True)
        self.assertEqual(app.format_tap_log('遗迹探险',record),
                         '[遗迹探险] 点击「撤离」：已发送｜安卓 (250, 700)｜视频 (125, 350)｜参考帧距点击 811 ms')
        record=app.activity_transport.TapRecord('hunt_lock',12,(950,700),(475,350),None,False)
        actual=app.format_tap_log('围猎萨满',record)
        self.assertIn('点击「围猎：锁定」：发送失败',actual)
        self.assertNotIn('参考帧',actual)

    def test_missing_scrcpy_server_does_not_start_fallback_activity(self):
        ui=self.ui()
        ui.stream_server=Mock()
        ui.stream_server.get.return_value=''
        ui.begin=Mock()
        with patch('app.messagebox.showerror') as error:
            ui.run_activity('围猎萨满',Mock(),session=Mock())
        error.assert_called_once()
        ui.begin.assert_not_called()
