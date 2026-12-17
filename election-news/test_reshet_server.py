import datetime
import json
import unittest
import urllib.error
from unittest.mock import patch
import reshet_server as server

class ReshetServerTests(unittest.TestCase):
    def setUp(self):
        self.date=datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.url='https://13tv.co.il/item/news/politics/test-123456/'
        self.title='סקר הבחירות החדש'
        self.item={'link':self.url,'title':self.title,'publishDate':self.date}

    def test_missing_listing_player_checked_on_own_article(self):
        own={**self.item,'video':{'kalturaId':'1_editorial'}}
        with patch.object(server,'listing_objects',return_value=[self.item]),patch.object(server,'read_public',return_value=json.dumps({'Content':{'Item':own},'Recommendations':[{'video':{'kalturaId':'wrong'}}]}).encode()):
            self.assertEqual(server.scan('/news/')[self.url]['video']['kalturaId'],'1_editorial')

    def test_wrong_title_not_accepted(self):
        own={**self.item,'title':'דיון אחר','video':{'kalturaId':'wrong'}}
        with patch.object(server,'listing_objects',return_value=[self.item]),patch.object(server,'read_public',return_value=json.dumps({'Content':{'Item':own}}).encode()):
            self.assertEqual(server.scan('/news/'),{})

    def test_explicit_denial_stops_reading(self):
        error=urllib.error.HTTPError(self.url,403,'denied',{},None)
        with patch.object(server,'read_public',side_effect=error) as read:
            with self.assertRaisesRegex(ValueError,'publisher_access_denied'):server.listing_objects('/news/')
            self.assertEqual(read.call_count,1)

    def test_denied_catalog_is_cached_even_when_empty(self):
        with patch.object(server,'CACHE',None),patch.object(server,'CACHE_TIME',0),patch.object(server,'scan',side_effect=ValueError('publisher_access_denied')) as scan,patch.object(server.collector,'official_youtube',return_value={}):
            first=server.catalog()
            self.assertEqual(first['errors'][0]['error'],'publisher_access_denied')
            self.assertEqual(server.catalog(),first)
            self.assertEqual(scan.call_count,1)
