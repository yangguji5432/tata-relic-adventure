from contextlib import ExitStack
from pathlib import Path
import queue
import sys
import threading
import unittest
from unittest.mock import patch
from PIL import Image

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import engine


class ProtectionTests(unittest.TestCase):
    def run_flow(self,frames,initial=100,save_error=None,normal=20,protected=60,
                 expected_error=None,stop_on=None,observe_only=False):
        runner=engine.Runner();runner.stop=threading.Event();runner.q=queue.Queue()
        catalog={'古代盛装':initial};clock=[0.];index=[-1];actions=[]
        def capture(_):
            index[0]+=1
            frame=frames[index[0]]
            if frame[0]=='finish': runner.stop.set()
            shade=frame[4] if len(frame)>4 else 80
            return Image.new('RGB',(994,1768),(shade,shade,shade))
        def observe(_):
            frame=frames[index[0]]
            kind,treasure=frame[:2]
            chance=frame[2] if len(frame)>2 else 45
            button=frame[3] if len(frame)>3 else True
            scores={'retreat':.9} if kind=='enemy' and button else {}
            detection.update(scores=scores,chance_reads=[chance,chance] if chance is not None else [])
            return kind,[{'text':'test','treasure':treasure,'chance':chance},
                         {'text':'探险第9层','y':20}]
        def identify(lines,_):return lines[0]['treasure']
        def send(_hwnd,key,_stop):
            actions.append((frames[index[0]][0],key))
            if index[0]==len(frames)-1 or (len(actions),key)==stop_on:runner.stop.set()
            return not runner.stop.is_set()
        def wait(_hwnd,_stop,seconds):clock[0]+=seconds;return True
        with ExitStack() as patches:
            for name,replacement in [('capture',capture),('observe_game',observe),
                                     ('identify',identify),('send_key',send),('wait_game',wait)]:
                patches.enter_context(patch.object(engine,name,side_effect=replacement))
            patches.enter_context(patch.object(engine,'require_focus'))
            detection={}
            patches.enter_context(patch.object(engine,'LAST_DETECTION',detection))
            patches.enter_context(patch.object(engine,'read_chance',side_effect=lambda lines:lines[0]['chance']))
            patches.enter_context(patch.object(engine,'read_multiplier',return_value=1))
            patches.enter_context(patch.object(engine.time,'monotonic',side_effect=lambda:clock[0]))
            save=patches.enter_context(patch.object(engine,'atomic_save',side_effect=save_error))
            if save_error:
                with self.assertRaisesRegex(OSError,'save failed'):
                    runner.run_game(None,catalog,normal,protected,True,observe_only)
            elif expected_error:
                with self.assertRaisesRegex(RuntimeError,expected_error):
                    runner.run_game(None,catalog,normal,protected,True,observe_only)
            else:
                runner.run_game(None,catalog,normal,protected,True,observe_only)
        messages=list(runner.q.queue)
        return actions,catalog,save,messages

    def test_mid_round_enemy_uses_normal_threshold(self):
        actions,_,save,messages=self.run_flow([('enemy',(None,None))]*2)
        self.assertEqual(actions,[('enemy','d')]);save.assert_not_called()
        readings=[v for k,v in messages if k=='relic_chance']
        self.assertIn('45%',readings[-1])
        self.assertIn('普通撤离阈值：≤20%',readings[-1])
        self.assertIn('判定：战斗',readings[-1])

    def test_conflicting_readings_show_unconfirmed_not_a_fake_rate(self):
        summary=engine.relic_chance_summary(None,20,False,[18,81],'等待确认，不操作')
        self.assertIn('胜率：未确认',summary)
        self.assertIn('18% / 81%',summary)
        self.assertNotIn('判定：战斗',summary)

    def test_unknown_recovery_does_not_protect(self):
        actions,_,save,_=self.run_flow([('unknown',(None,None))]*2+[('enemy',(None,None))]*2)
        self.assertEqual(actions[-1],('enemy','d'));save.assert_not_called()

    def test_unreadable_treasure_does_not_protect(self):
        actions,_,save,_=self.run_flow([('treasure',(None,None))]*2+[('enemy',(None,None))]*2)
        self.assertEqual(actions[-1],('enemy','d'));save.assert_not_called()

    def test_lower_and_equal_records_do_not_protect(self):
        for value in (1521,2413):
            with self.subTest(value=value):
                actions,catalog,save,_=self.run_flow([('treasure',('古代盛装',value))]*2+[('enemy',(None,None))]*2,initial=2413)
                self.assertEqual(actions[-1],('enemy','d'));save.assert_not_called()
                self.assertEqual(catalog['古代盛装'],2413)

    def test_inconsistent_higher_record_does_not_protect(self):
        actions,_,save,_=self.run_flow([('treasure',('古代盛装',200)),('treasure',('古代盛装',300))]+[('enemy',(None,None))]*2)
        self.assertEqual(actions[-1],('enemy','d'));save.assert_not_called()

    def test_confirmed_saved_record_enables_protection(self):
        actions,catalog,save,messages=self.run_flow([('treasure',('古代盛装',200))]*2+[('enemy',(None,None))]*2)
        self.assertEqual(actions[-1],('enemy','a'));save.assert_called_once()
        self.assertEqual(catalog['古代盛装'],200)
        self.assertEqual(len([m for m in messages if m[0]=='catalog_update']),1)
        logs=[m[1] for m in messages if m[0]=='log']
        self.assertTrue(any('图鉴已自动保存' in log for log in logs))
        self.assertTrue(any('保护模式=True' in log for log in logs))
        readings=[v for k,v in messages if k=='relic_chance']
        self.assertIn('保护撤离阈值：≤60%',readings[-1])
        self.assertIn('判定：撤离',readings[-1])

    def test_invalid_catalog_promotion_does_not_protect(self):
        actions,_,save,_=self.run_flow([('treasure',('不在图鉴的名称',999))]*2+[('enemy',(None,None))]*2)
        self.assertEqual(actions[-1],('enemy','d'));save.assert_not_called()

    def test_protection_stays_after_lower_unreadable_and_unknown(self):
        frames=([('treasure',('古代盛装',200))]*2+[('forward',(None,None))]*2
                +[('treasure',('古代盛装',50))]*2+[('forward',(None,None))]*2
                +[('treasure',(None,None))]*2+[('unknown',(None,None))]*2
                +[('enemy',(None,None))]*2)
        actions,_,save,_=self.run_flow(frames)
        self.assertEqual(actions[-1],('enemy','a'));save.assert_called_once()

    def test_new_round_resets_protection(self):
        frames=([('treasure',('古代盛装',200))]*2+[('enemy',(None,None))]*2
                +[('result',(None,None))]*2+[('home',(None,None))]*2
                +[('enemy',(None,None))]*2)
        actions,_,save,_=self.run_flow(frames)
        self.assertEqual([action for action in actions if action[0]=='enemy'],[('enemy','a'),('enemy','d')])
        save.assert_called_once()

    def test_threshold_equality_and_confirmed_settlement_no_retry(self):
        enemy=('enemy',(None,None),20)
        frames=[enemy]*2+[('unknown',(None,None))]+[('result',(None,None))]*2
        actions,_,_,messages=self.run_flow(frames)
        self.assertEqual(actions,[('enemy','a'),('result','space')])
        self.assertTrue(any('已确认到达结算' in value for key,value in messages if key=='relic_chance'))
        self.assertTrue(any('普通 20%，保护 60%' in value for key,value in messages if key=='log'))

    def test_same_choice_retries_once_then_pauses(self):
        enemy=('enemy',(None,None),20)
        actions,_,_,messages=self.run_flow([enemy]*25,expected_error='未能确认撤离成功')
        self.assertEqual(actions,[('enemy','a'),('enemy','a')])
        self.assertIn('已暂停',[v for k,v in messages if k=='relic_chance'][-1])

    def test_retry_then_confirmed_home_resumes_existing_flow(self):
        enemy=('enemy',(None,None),20)
        frames=[enemy]*4+[('home',(None,None))]*2
        actions,_,_,messages=self.run_flow(frames)
        self.assertEqual(actions,[('enemy','a'),('enemy','a'),('home','space')])
        self.assertTrue(any('已确认到达活动主页' in value for key,value in messages if key=='relic_chance'))

    def test_unknown_or_ambiguous_transition_never_clicks_continue(self):
        enemy=('enemy',(None,None),20)
        frames=[enemy]*2+[('result',(None,None)),('unknown',(None,None))]*6
        actions,_,_,_=self.run_flow(frames,expected_error='未能确认撤离成功')
        self.assertEqual(actions,[('enemy','a')])

    def test_cannot_retry_if_button_missing_or_encounter_changes(self):
        enemy=('enemy',(None,None),20)
        for after in (('enemy',(None,None),20,False),
                      ('enemy',(None,None),20,True,150),
                      ('enemy',(None,None),None,True),
                      ('enemy',(None,None),45,True)):
            with self.subTest(after=after):
                actions,_,_,_=self.run_flow([enemy]*2+[after]*12,expected_error='未能确认撤离成功')
                self.assertEqual(actions,[('enemy','a')])

    def test_different_enemy_blocks_retry_even_if_original_rate_returns(self):
        enemy=('enemy',(None,None),20)
        frames=[enemy]*2+[('enemy',(None,None),45)]+[enemy]*12
        actions,_,_,_=self.run_flow(frames,expected_error='未能确认撤离成功')
        self.assertEqual(actions,[('enemy','a')])

    def test_stop_during_retry_wait_does_not_send_a_second_click(self):
        enemy=('enemy',(None,None),20)
        actions,_,_,_=self.run_flow([enemy]*3+[('finish',(None,None))])
        self.assertEqual(actions,[('enemy','a')])

    def test_observe_mode_never_sends_retreat_even_below_threshold(self):
        actions,_,_,messages=self.run_flow([('enemy',(None,None),10)]*2,observe_only=True)
        self.assertEqual(actions,[])
        self.assertIn('仅观察',[v for k,v in messages if k=='relic_chance'][-1])

    def test_button_text_must_be_in_actual_retreat_area(self):
        image=Image.new('RGB',(994,1768))
        with patch.object(engine,'LAST_DETECTION',{}):
            self.assertTrue(engine.retreat_button_visible([{'text':'撤离','x':200,'y':1340}],image))
            self.assertFalse(engine.retreat_button_visible([{'text':'撤离','x':200,'y':200}],image))
            self.assertFalse(engine.retreat_button_visible([{'text':'保住全部宝藏并撤离','x':200,'y':1340}],image))

    def test_save_failure_does_not_report_protection_or_change_catalog(self):
        _,catalog,_,messages=self.run_flow([('treasure',('古代盛装',200))]*2,save_error=OSError('save failed'))
        self.assertEqual(catalog['古代盛装'],100)
        self.assertFalse(any(key=='catalog_update' for key,_ in messages))
        self.assertFalse(any('本局开启保护模式' in str(value) for _,value in messages))


if __name__=='__main__':unittest.main()
