import unittest
import urllib.error
from unittest.mock import patch
import collector as c

class IsraelWakeup(unittest.TestCase):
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

if __name__=='__main__':unittest.main()
