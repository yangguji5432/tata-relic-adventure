import threading
import unittest
from unittest.mock import Mock, patch
from PIL import Image

import engine


class CatalogScanTests(unittest.TestCase):
    def scan(self, readings, opened=True):
        baseline = engine.INITIAL_CATALOG.copy()
        stop = Mock(wraps=threading.Event())
        stop.wait.return_value = False
        stop.is_set.return_value = False
        events=[]
        def capture(hwnd):
            events.append('capture')
            return Image.new('RGB',(20,40))
        with patch.object(engine,'confirm_catalog_open',return_value=opened), \
             patch.object(engine,'capture',side_effect=capture), \
             patch.object(engine,'catalog_columns',return_value=(Mock(),)), \
             patch.object(engine,'read_catalog_column',side_effect=readings), \
             patch.object(engine,'scroll',side_effect=lambda hwnd,amount:events.append(amount)), \
             patch.object(engine,'require_focus'), \
             patch.object(engine,'atomic_save') as persisted:
            result=engine.scan_catalog_pages(None,baseline,stop,lambda message:None)
        persisted.assert_not_called()
        self.assertEqual(baseline,engine.INITIAL_CATALOG)
        return result,events

    def test_bottom_start_moves_up_before_first_page_and_deduplicates(self):
        names=engine.KNOWN
        top={name:12 for name in names[:15]}
        bottom={name:12 for name in names[5:]}
        (data,warnings,confirmed),events=self.scan([(top,top),(bottom,bottom)])
        self.assertEqual(events,['capture',2400,2400,'capture',-2400,'capture'])
        self.assertEqual(confirmed,set(names))
        self.assertEqual(set(data.values()),{12})
        self.assertEqual(warnings,[])

    def test_repeated_bottom_is_incomplete_and_conflict_preserves_baseline(self):
        bottom={name:12 for name in engine.KNOWN[5:]}
        conflict=next(iter(bottom))
        conflicting=dict(bottom);conflicting[conflict]=42
        (data,warnings,confirmed),_=self.scan([(bottom,bottom),(conflicting,conflicting)])
        self.assertEqual(len(confirmed),14)
        self.assertEqual(data[conflict],0)
        self.assertTrue(any('底部没有新增' in warning for warning in warnings))

    def test_unrecognized_catalog_is_not_scrolled(self):
        with patch.object(engine,'capture',return_value=None), \
             patch.object(engine,'confirm_catalog_open',return_value=False), \
             patch.object(engine,'scroll') as scroll:
            with self.assertRaisesRegex(RuntimeError,'未能确认'):
                engine.scan_catalog_pages(None,{},threading.Event(),lambda text:None)
            scroll.assert_not_called()
