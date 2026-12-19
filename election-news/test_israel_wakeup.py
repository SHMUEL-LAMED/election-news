import threading, unittest
import urllib.error
from unittest.mock import patch
import collector as c

class IsraelWakeup(unittest.TestCase):
    def setUp(self):
        c.ISRAEL_STATE['down']=False
    tearDown=setUp

    def test_cold_start_kan_recovers(self):
        err=urllib.error.HTTPError('https://example.com',503,'unavailable',None,None)
        with patch.object(c,'direct_fetch',side_effect=[err,b'{"ok":true}',b'{"links":{}}']) as fetch:
            self.assertEqual(c.israel_fetch('/kan'),b'{"links":{}}')
            self.assertEqual([args.args[0].rsplit('/',1)[-1] for args in fetch.call_args_list],['kan','health','kan'])

    def test_denied_request_not_retried(self):
        err=urllib.error.HTTPError('https://example.com',403,'forbidden',None,None)
        with patch.object(c,'direct_fetch',side_effect=err) as fetch:
            with self.assertRaises(urllib.error.HTTPError):c.israel_fetch('/catalog')
            fetch.assert_called_once()

    def test_waits_longer_than_old_75_seconds(self):
        err=urllib.error.HTTPError('https://example.com',503,'unavailable',None,None)
        clock=[0.0]
        def sleep(seconds):clock[0]+=seconds
        replies=[err]+[err]*6+[b'{"ok":true}',b'{"items":{}}']
        with patch.object(c,'direct_fetch',side_effect=replies),patch.object(c.time,'sleep',side_effect=sleep),patch.object(c.time,'monotonic',side_effect=lambda:clock[0]):
            self.assertEqual(c.israel_fetch('/catalog'),b'{"items":{}}')
        self.assertGreater(clock[0],75)
        self.assertLessEqual(clock[0],c.ISRAEL_WAKE_SECONDS)

    def test_gives_up_then_next_route_fails_fast(self):
        err=urllib.error.HTTPError('https://example.com',503,'unavailable',None,None)
        clock=[0.0]
        def sleep(seconds):clock[0]+=seconds
        with patch.object(c,'direct_fetch',side_effect=lambda *a,**k:(_ for _ in ()).throw(err)) as fetch,patch.object(c.time,'sleep',side_effect=sleep),patch.object(c.time,'monotonic',side_effect=lambda:clock[0]):
            with self.assertRaises(urllib.error.HTTPError):c.israel_fetch('/catalog')
            self.assertGreaterEqual(clock[0],c.ISRAEL_WAKE_SECONDS)
            calls=fetch.call_count
            with self.assertRaises(TimeoutError):c.israel_fetch('/kan')
            self.assertEqual(fetch.call_count,calls)

    def test_routes_are_asked_one_at_a_time(self):
        active=[0];peak=[0];gate=threading.Lock()
        def fetch(url,timeout=None):
            with gate:
                active[0]+=1;peak[0]=max(peak[0],active[0])
            c.time.sleep(0.05)
            with gate:active[0]-=1
            return b'{}'
        with patch.object(c,'direct_fetch',side_effect=fetch):
            threads=[threading.Thread(target=c.israel_fetch,args=(r,)) for r in ('/catalog','/kan')]
            for t in threads:t.start()
            for t in threads:t.join()
        self.assertEqual(peak[0],1)

if __name__=='__main__':unittest.main()
