from contextlib import ExitStack
from pathlib import Path
import queue
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine


class MultiplierTests(unittest.TestCase):
    def flow(self, frames, approved=True, error=None, observe=False, continuous=True, stop_on_click=False):
        runner=engine.Runner()
        runner.stop=threading.Event()
        runner.q=queue.Queue()
        clicks=[]; requests=[]; clock=[0.]
        source=iter(frames)
        def capture(_):
            frame=next(source, ('finished', None))
            if frame[0]=='finished': runner.stop.set()
            return frame
        def read(frame):
            tag,multiplier=frame
            return tag,[{'text':f'{multiplier}倍场'}] if multiplier is not None else []
        def confirm(_hwnd,multiplier):
            requests.append((multiplier,len(clicks)))
            if approved is None:
                runner.stop.set()
                return False
            return approved
        def send(_hwnd,key,_stop):
            clicks.append(key)
            if stop_on_click: runner.stop.set()
            return not runner.stop.is_set()
        def wait(_hwnd,_stop,seconds):
            clock[0]+=seconds
            return True
        with ExitStack() as s:
            for name, fn in [('capture',capture),('observe_game',read),
                             ('wait_game',wait),('send_key',send)]:
                s.enter_context(patch.object(engine,name,side_effect=fn))
            s.enter_context(patch.object(engine,'require_focus'))
            s.enter_context(patch.object(runner,'confirm_multiplier',side_effect=confirm))
            s.enter_context(patch.object(engine.time,'monotonic',side_effect=lambda:clock[0]))
            if error:
                with self.assertRaisesRegex(RuntimeError,error):
                    runner.run_game(None,{},20,60,continuous,observe)
            else:
                runner.run_game(None,{},20,60,continuous,observe)
        return requests,clicks,list(runner.q.queue)

    def test_one_x_starts_without_prompt(self):
        self.assertEqual(self.flow([('home',1)]*2,stop_on_click=True)[:2], ([],['space']))

    def test_two_stable_home_frames_required_before_prompt(self):
        frames=[('home',1),('home',3),('home',5),('home',None)]
        self.assertEqual(self.flow(frames)[:2], ([],[]))

    def test_high_multiplier_click_requires_approval_and_two_new_frames(self):
        for multiplier in (2,5,20):
            with self.subTest(multiplier=multiplier):
                home=('home',multiplier)
                self.assertEqual(self.flow([home]*3)[:2], ([(multiplier,0)],[]))
                result=self.flow([home]*4,stop_on_click=True)
                self.assertEqual(result[:2], ([(multiplier,0)],['space']))

    def test_cancel_and_f9_do_not_click(self):
        for approved in (False,None):
            self.assertEqual(self.flow([('home',5)]*6,approved=approved)[:2], ([(5,0)],[]))

    def test_approval_does_not_follow_changed_or_uncertain_screen(self):
        for changed in [('home',3),('home',1),('home',None),('unknown',None),('forward',None)]:
            with self.subTest(changed=changed):
                self.assertEqual(self.flow([('home',5)]*2+[changed]*4,error='未点击开局')[:2], ([(5,0)],[]))

    def test_high_entry_does_not_retry_or_click_through_unknown(self):
        for pending in [('home',5),('unknown',None)]:
            self.assertEqual(self.flow([('home',5)]*4+[pending]*20,error='不重复点击')[:2],
                             ([(5,0)],['space']))

    def test_continuous_mode_asks_again_only_after_verified_entry(self):
        frames=[('home',5)]*4+[('unknown',None)]+[('forward',None)]*2+[('result',None)]*2+[('home',5)]*4
        self.assertEqual(self.flow(frames)[:2], ([(5,0),(5,3)], ['space']*4))
        self.assertEqual(self.flow(frames,continuous=False)[:2], ([(5,0)], ['space']*3))

    def test_observe_does_not_prompt_or_click(self):
        requests,clicks,messages=self.flow([('home',5)]*2,observe=True)
        self.assertEqual((requests, clicks), ([],[]))
        self.assertIn('5 倍场', messages[-1][1])

    def test_badge_reads_must_agree_even_for_one_x(self):
        for ocr_text,regional,expected in [('1倍场',[5],None),('1倍场',[],None),
                                           ('5倍场',[5],5),('5倍场',[1,5],None),
                                           ('未读出',[3,3],3),('未读出',[3],None)]:
            with self.subTest(ocr_text=ocr_text,regional=regional):
                with patch.object(engine,'ocr',return_value=[{'text':ocr_text}]), \
                     patch.object(engine.visual,'detect',return_value=('home',1,{})), \
                     patch.object(engine,'_regional_numbers',return_value=regional.copy()):
                    kind,lines=engine.observe_game(None)
                    self.assertEqual(kind,'home')
                    self.assertEqual(engine.read_multiplier(lines),expected)


if __name__=='__main__':
    unittest.main()
