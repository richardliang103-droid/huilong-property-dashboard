import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from openpyxl import Workbook

from export_excel import (
    _volatility_stripped,
    attach_source_details,
    deduplicate_active,
    eligible_active_rows,
    floor_key,
    listing_key,
    listing_sources,
    mark_pending_removal,
)


def listing(listing_id, **overrides):
    item = {
        'id': listing_id,
        '社區名稱': '捷運上郡',
        '格局': '3房2廳2衛1室',
        '建坪': 51.01,
        '主建坪': 27.73,
        '陽台坪': 2.23,
        '雨遮坪': 0.38,
        '公設坪': 12.16,
        '車位坪': 8.51,
        '車位型': '坡道平面',
        '總價(萬)': 2598,
        '樓層': '13/15',
        '屋齡(年)': 16,
        '地址': '新北市新莊區中正路',
        '來源網站': '信義房屋',
        '來源連結': f'https://example.test/{listing_id}',
        '標題': '捷運上郡高樓三房車位',
    }
    item.update(overrides)
    return item


class DeduplicateActiveTests(unittest.TestCase):
    def test_groups_the_three_huilong_cross_broker_listings(self):
        sinyi = listing('sinyi')
        yungching = listing('yungching', 社區名稱='住宅大樓', 格局='4房2廳2衛', 標題='捷運上郡四房車位', 公設坪=12.2, 來源網站='永慶房屋')
        hbhousing = listing('hbhousing', 社區名稱='近公園', 格局='4房2廳2衛', 標題='捷運上郡送家電家具', 主建坪=0, 陽台坪=0, 雨遮坪=0, 公設坪=0, 車位坪=0, 車位型=None, 來源網站='住商不動產')

        rows, audit = deduplicate_active([sinyi, yungching, hbhousing])

        self.assertEqual(audit['raw_active_count'], 3)
        self.assertEqual(audit['unique_active_count'], 1)
        self.assertEqual(rows[0]['同戶判定'], '高度可能同戶')
        self.assertEqual(rows[0]['來源網站'], '信義房屋/永慶房屋/住商不動產')
        self.assertEqual(len(rows[0]['來源物件']), 3)

    def test_different_floor_is_never_merged(self):
        rows, audit = deduplicate_active([listing('thirteen'), listing('twelve', 樓層='12/15')])

        self.assertEqual(len(rows), 2)
        self.assertEqual(audit['merged_group_count'], 0)

    def test_sparse_listing_needs_address_price_and_age_to_merge(self):
        rich = listing('rich')
        sparse = listing('sparse', 社區名稱='近公園', 標題='捷運上郡四房車位', 主建坪=0, 陽台坪=0, 雨遮坪=0, 公設坪=0, 車位坪=0, **{'總價(萬)': 2600})

        rows, _ = deduplicate_active([rich, sparse])

        self.assertEqual(len(rows), 2)

    def test_missing_floor_is_not_same_floor(self):
        for missing in (None, '', '未確認', '2~26/28'):
            with self.subTest(missing=missing):
                rows, _ = deduplicate_active([listing('a', 樓層=missing), listing('b', 樓層=missing)])
                self.assertEqual(len(rows), 2)

    def test_same_floor_in_different_formats_can_match(self):
        rows, _ = deduplicate_active([listing('a', 樓層='１３／１５樓'), listing('b', 樓層='13F/15F')])
        self.assertEqual(len(rows), 1)
        self.assertEqual(floor_key('13/15樓'), (13, 15))
        self.assertIsNone(floor_key('26/2'))

    def test_known_area_conflict_blocks_merge(self):
        rows, _ = deduplicate_active([listing('a'), listing('b', 主建坪=30)])
        self.assertEqual(len(rows), 2)

    def test_bridge_cannot_merge_conflicting_building_heights(self):
        rows, _ = deduplicate_active([listing('a', 樓層='13/15'),
                                      listing('b', 樓層='13'),
                                      listing('c', 樓層='13/28')])
        self.assertEqual(len(rows), 2)

    def test_known_community_conflict_blocks_merge(self):
        rows, _ = deduplicate_active([listing('a', 社區名稱='捷運上郡'), listing('b', 社區名稱='富利天廈')])
        self.assertEqual(len(rows), 2)

    def test_eligible_active_rows_keeps_unknown_floor_and_drops_low_floor(self):
        rows = [listing('low', 樓層='3/15'), listing('high', 樓層='8/15'),
                listing('unknown', 樓層=None), listing('weird', 樓層='2~26/28')]
        kept = eligible_active_rows(rows)
        self.assertEqual([row['id'] for row in kept], ['high', 'unknown', 'weird'])

    def test_url_less_record_from_other_broker_is_not_attached_on_blank_floor(self):
        row = listing('high', 指紋='community:興富發捷仕堡||2f2h1w', 來源網站='永慶房屋',
                      來源連結='https://buy.yungching.com.tw/house/7555335')
        attach_source_details([row], [
            {'物件指紋': 'community:興富發捷仕堡||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': '7555335',
             '來源連結': 'https://buy.yungching.com.tw/house/7555335', '狀態': '架上'},
            {'物件指紋': 'community:興富發捷仕堡||2f2h1w', '來源網站': '信義房屋', '來源物件編號': None,
             '來源連結': None, '狀態': '架上'},
        ], active=True)
        self.assertEqual([(src['網站'], src['連結']) for src in row['來源物件']],
                         [('永慶房屋', 'https://buy.yungching.com.tw/house/7555335')])
        self.assertEqual(row['來源網站'], '永慶房屋')

    def test_url_less_record_dropped_when_extra_gives_same_broker_url(self):
        row = listing('sinyi', 指紋='community:鴻邦世界花園I|15/15|3f2h2w', 來源網站='信義房屋/永慶房屋',
                      來源連結='https://www.sinyi.com.tw/buy/house/2524DX')
        attach_source_details([row], [
            {'物件指紋': 'community:鴻邦世界花園I|15/15|3f2h2w', '來源網站': '信義房屋', '來源物件編號': '2524DX',
             '來源連結': 'https://www.sinyi.com.tw/buy/house/2524DX', '狀態': '架上', '最後確認': '2026-12-20'},
            {'物件指紋': 'community:鴻邦世界花園I|15/15|3f2h2w', '來源網站': '永慶房屋', '來源物件編號': '7467005',
             '來源連結': 'https://buy.yungching.com.tw/house/7467005', '狀態': '架上', '最後確認': '2026-12-20'},
            {'物件指紋': 'community:鴻邦世界花園I|15/15|3f2h2w', '來源網站': '永慶房屋', '來源物件編號': None,
             '來源連結': None, '狀態': '架上'},
        ], active=True)
        self.assertEqual([(src['網站'], src['連結'] is not None) for src in row['來源物件']],
                         [('信義房屋', True), ('永慶房屋', True)])

    def test_missing_source_detail_keeps_own_url(self):
        row = listing('own', 指紋='community:XX||2f2h1w', 來源網站='信義房屋/永慶房屋',
                      來源連結='https://www.sinyi.com.tw/buy/house/3992KB')
        attach_source_details([row], [
            {'物件指紋': 'community:XX||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': None,
             '來源連結': None, '狀態': '架上'},
        ], active=True)
        self.assertEqual([(src['網站'], src['連結']) for src in row['來源物件']],
                         [('信義房屋', 'https://www.sinyi.com.tw/buy/house/3992KB'),
                          ('永慶房屋', None)])
        self.assertEqual(row['來源網站'], '信義房屋/永慶房屋')

    def test_url_less_record_with_code_does_not_duplicate_placeholder(self):
        row = listing('own', 指紋='community:XX||2f2h1w', 來源網站='信義房屋/永慶房屋',
                      來源連結='https://www.sinyi.com.tw/buy/house/4999ZZ')
        attach_source_details([row], [
            {'物件指紋': 'community:XX||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': '12345',
             '來源連結': None, '狀態': '架上'},
        ], active=True)
        self.assertEqual([src['網站'] for src in row['來源物件']], ['信義房屋', '永慶房屋'])
        self.assertEqual(row['來源物件'][1]['物件編號'], '12345')

    def test_row_without_link_keeps_all_declared_broker_names(self):
        row = listing('nolink', 指紋='community:XX||2f2h1w', 來源網站='信義房屋/永慶房屋', 來源連結=None)
        attach_source_details([row], [
            {'物件指紋': 'community:XX||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': None,
             '來源連結': None, '狀態': '架上'},
        ], active=True)
        self.assertEqual([(src['網站'], src['連結']) for src in row['來源物件']],
                         [('信義房屋', None), ('永慶房屋', None)])
        self.assertEqual(row['來源網站'], '信義房屋/永慶房屋')

    def test_merged_card_does_not_repeat_sources_attached_on_both_rows(self):
        fp = 'community:鴻邦世界花園I|15/15|3f2h2w'
        sinyi = listing('sinyi', 指紋=fp, 社區名稱='鴻邦世界花園I', 格局='3房2廳2衛',
                        建坪=45.19, 主建坪=18.1, 來源網站='信義房屋',
                        來源連結='https://www.sinyi.com.tw/buy/house/2524DX')
        yungching = listing('yungching', 指紋=fp, 社區名稱='鴻邦世界花園I', 格局='3房2廳2衛',
                            建坪=45.19, 主建坪=18.1, 來源網站='永慶房屋',
                            來源連結='https://buy.yungching.com.tw/house/7467005')
        attach_source_details([sinyi, yungching], [
            {'物件指紋': fp, '來源網站': '信義房屋', '來源物件編號': '2524DX',
             '來源連結': 'https://www.sinyi.com.tw/buy/house/2524DX', '狀態': '架上', '最後確認': '2026-12-20'},
            {'物件指紋': fp, '來源網站': '永慶房屋', '來源物件編號': '7467005',
             '來源連結': 'https://buy.yungching.com.tw/house/7467005', '狀態': '架上', '最後確認': '2026-12-20'},
        ], active=True)
        rows, _ = deduplicate_active([sinyi, yungching])
        self.assertEqual(len(rows), 1)
        self.assertEqual([src['物件編號'] for src in rows[0]['來源物件']], ['2524DX', '7467005'])

    def test_url_less_record_still_marks_unpublished_url_broker(self):
        row = listing('combined', 指紋='community:XX||2f2h1w', 來源網站='信義房屋/永慶房屋',
                      來源連結='https://www.sinyi.com.tw/buy/house/3992KB')
        attach_source_details([row], [
            {'物件指紋': 'community:XX||2f2h1w', '來源網站': '信義房屋', '來源物件編號': '3992KB',
             '來源連結': 'https://www.sinyi.com.tw/buy/house/3992KB', '狀態': '架上'},
            {'物件指紋': 'community:XX||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': None,
             '來源連結': None, '狀態': '架上'},
        ], active=True)
        self.assertEqual([(src['網站'], src['連結']) for src in row['來源物件']],
                         [('信義房屋', 'https://www.sinyi.com.tw/buy/house/3992KB'), ('永慶房屋', None)])
        self.assertEqual(row['來源網站'], '信義房屋/永慶房屋')

    def test_url_less_record_skipped_when_broker_already_linked(self):
        row = listing('high', 指紋='community:興富發捷仕堡||2f2h1w', 來源網站='永慶房屋',
                      來源連結='https://buy.yungching.com.tw/house/7555335')
        attach_source_details([row], [
            {'物件指紋': 'community:興富發捷仕堡||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': '7555335',
             '來源連結': 'https://buy.yungching.com.tw/house/7555335', '狀態': '架上'},
            {'物件指紋': 'community:興富發捷仕堡||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': None,
             '來源連結': None, '狀態': '架上'},
        ], active=True)
        self.assertEqual(len(row['來源物件']), 1)
        self.assertEqual(row['來源物件'][0]['物件編號'], '7555335')

    def test_fingerprint_extra_picks_latest_duplicate_record(self):
        row = listing('sinyi', 指紋='community:鴻邦世界花園I|15/15|3f2h2w', 來源網站='信義房屋',
                      來源連結='https://www.sinyi.com.tw/buy/house/2524DX')
        attach_source_details([row], [
            {'物件指紋': 'community:鴻邦世界花園I|15/15|3f2h2w', '來源網站': '信義房屋', '來源物件編號': '2524DX',
             '來源連結': 'https://www.sinyi.com.tw/buy/house/2524DX', '狀態': '架上', '最後確認': '2026-12-20'},
            {'物件指紋': 'community:鴻邦世界花園I|15/15|3f2h2w', '來源網站': '永慶房屋', '來源物件編號': '7467005',
             '來源連結': 'https://buy.yungching.com.tw/house/7467005', '狀態': '架上', '最後確認': '2026-12-10'},
            {'物件指紋': 'community:鴻邦世界花園I|15/15|3f2h2w', '來源網站': '永慶房屋', '來源物件編號': '7467005',
             '來源連結': 'https://buy.yungching.com.tw/house/7467005?utm_source=x', '狀態': '架上', '最後確認': '2026-12-20'},
        ], active=True)
        self.assertEqual([src['最後確認'] for src in row['來源物件']], ['2026-12-20', '2026-12-20'])

    def test_multiple_source_names_do_not_reuse_one_brokers_url(self):
        item = listing('combined', 來源網站='信義房屋/永慶房屋', 來源連結='https://www.sinyi.com.tw/buy/house/3992KB')

        sources = listing_sources(item)

        self.assertEqual(sources[0]['網站'], '信義房屋')
        self.assertEqual(sources[0]['連結'], 'https://www.sinyi.com.tw/buy/house/3992KB')
        self.assertEqual(sources[1]['網站'], '永慶房屋')
        self.assertIsNone(sources[1]['連結'])

    def test_listing_key_preserves_query_based_listing_identity(self):
        base = 'https://www.hbhousing.com.tw/detail?sn='
        self.assertNotEqual(listing_key(base + 'OS235631'), listing_key(base + 'TS148676'))
        self.assertEqual(listing_key(base + 'OS235631'), listing_key(base + 'OS235631&utm_source=test#photos'))

    def test_exact_url_record_keeps_metadata_even_when_status_differs(self):
        # 架上 still lists the ad with [待確認下架] while 來源明細 already says 已下架.
        row = listing('pending', 指紋='community:君泰一期|9/21|2f2h1w',
                      來源連結='https://buy.yungching.com.tw/house/7334054')
        attach_source_details([row], [
            {'物件指紋': 'community:君泰一期|9/21|2f2h1w', '來源網站': '永慶房屋',
             '來源物件編號': '7334054', '來源連結': 'https://buy.yungching.com.tw/house/7334054',
             '首次確認': '2026-10-01', '最後確認': '2026-10-01', '狀態': '已下架'},
        ], active=True)
        self.assertEqual(len(row['來源物件']), 1)
        self.assertEqual(row['來源物件'][0]['物件編號'], '7334054')
        self.assertEqual(row['來源物件'][0]['狀態'], '已下架')
        self.assertEqual(row['來源物件'][0]['首次確認'], '2026-10-01')

    def test_blank_floor_fingerprint_never_borrows_another_url(self):
        row = listing('high', 指紋='community:興富發捷仕堡||2f2h1w',
                      來源網站='永慶房屋', 來源連結='https://buy.yungching.com.tw/house/7555335')
        attach_source_details([row], [
            {'物件指紋': 'community:興富發捷仕堡||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': '7555335',
             '來源連結': 'https://buy.yungching.com.tw/house/7555335', '狀態': '架上', '最後確認': '2026-12-20'},
            {'物件指紋': 'community:興富發捷仕堡||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': '7198387',
             '來源連結': 'https://buy.yungching.com.tw/house/7198387', '狀態': '架上', '最後確認': '2026-12-20'},
        ], active=True)
        self.assertEqual([src['連結'] for src in row['來源物件']], ['https://buy.yungching.com.tw/house/7555335'])

    def test_floored_fingerprint_keeps_cross_broker_active_link(self):
        row = listing('sinyi', 指紋='community:鴻邦世界花園I|15/15|3f2h2w',
                      來源網站='信義房屋', 來源連結='https://www.sinyi.com.tw/buy/house/2524DX')
        attach_source_details([row], [
            {'物件指紋': 'community:鴻邦世界花園I|15/15|3f2h2w', '來源網站': '信義房屋', '來源物件編號': '2524DX',
             '來源連結': 'https://www.sinyi.com.tw/buy/house/2524DX', '狀態': '架上', '最後確認': '2026-12-20'},
            {'物件指紋': 'community:鴻邦世界花園I|15/15|3f2h2w', '來源網站': '永慶房屋', '來源物件編號': '7467005',
             '來源連結': 'https://buy.yungching.com.tw/house/7467005', '狀態': '架上', '最後確認': '2026-12-19'},
            {'物件指紋': 'community:鴻邦世界花園I|15/15|3f2h2w', '來源網站': '永慶房屋', '來源物件編號': '7000001',
             '來源連結': 'https://buy.yungching.com.tw/house/7000001', '狀態': '已下架', '最後確認': '2026-06-01'},
        ], active=True)
        self.assertEqual([src['網站'] for src in row['來源物件']], ['信義房屋', '永慶房屋'])
        self.assertEqual([src['物件編號'] for src in row['來源物件']], ['2524DX', '7467005'])
        self.assertEqual(row['來源網站'], '信義房屋/永慶房屋')

    def test_source_detail_sheet_dedupes_same_url_prefers_active(self):
        row = listing('grouped', 指紋='community:峰景鳳翔|14/14|3f2h2w',
                      來源連結='https://www.sinyi.com.tw/buy/house/7498JS')
        attach_source_details([row], [
            {'物件指紋': 'community:峰景鳳翔|14/14|3f2h2w', '來源網站': '信義房屋', '來源物件編號': '7498JS',
             '來源連結': 'https://www.sinyi.com.tw/buy/house/7498JS',
             '狀態': '已下架', '最後確認': '2026-08-25'},
            {'物件指紋': 'community:峰景鳳翔|14/14|3f2h2w', '來源網站': '信義房屋', '來源物件編號': '7498JS',
             '來源連結': 'https://www.sinyi.com.tw/buy/house/7498JS',
             '狀態': '架上', '最後確認': '2026-11-14'},
        ], active=True)
        self.assertEqual(len(row['來源物件']), 1)
        self.assertEqual(row['來源物件'][0]['狀態'], '架上')
        self.assertEqual(row['來源物件'][0]['最後確認'], '2026-11-14')

    def test_removed_row_takes_delisted_record_over_relisted(self):
        row = listing('gone', 指紋='community:興富發捷仕堡||2f2h1w', 樓層='2/28',
                      來源連結='https://buy.yungching.com.tw/house/7198387')
        attach_source_details([row], [
            {'物件指紋': 'community:興富發捷仕堡||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': '7198387',
             '來源連結': 'https://buy.yungching.com.tw/house/7198387', '狀態': '架上', '最後確認': '2026-12-20'},
            {'物件指紋': 'community:興富發捷仕堡||2f2h1w', '來源網站': '永慶房屋', '來源物件編號': '7198387',
             '來源連結': 'https://buy.yungching.com.tw/house/7198387', '狀態': '已下架', '最後確認': '2026-10-28'},
        ], active=False)
        self.assertEqual(len(row['來源物件']), 1)
        self.assertEqual(row['來源物件'][0]['狀態'], '已下架')


class WorkbookExportTests(unittest.TestCase):
    def test_jieshibao_collision_and_low_floor_guard(self):
        high = 'https://buy.yungching.com.tw/house/7555335'
        low = 'https://buy.yungching.com.tw/house/7198387'
        fp = 'community:興富發捷仕堡||2f2h1w'
        headers = ['指紋', '來源網站', '來源連結', '樓層', '社區名稱', '建坪']
        wb = Workbook()
        wb.active.title = '架上'
        wb.active.append(headers)
        wb.active.append([fp, '永慶房屋', high, None, '興富發捷仕堡', 34.86])
        wb.active.append([fp, '永慶房屋', low, None, '興富發捷仕堡', 38.85])
        removed = wb.create_sheet('已下架')
        removed.append(headers)
        removed.append([fp, '永慶房屋', low, None, '興富發捷仕堡', 38.85])
        sources = wb.create_sheet('來源明細')
        sources.append(['物件指紋', '來源網站', '來源物件編號', '來源連結', '狀態'])
        sources.append([fp, '永慶房屋', '7555335', high, '架上'])
        sources.append([fp, '永慶房屋', '7198387', low, '架上'])
        sources.append([fp, '永慶房屋', '7198387', low, '已下架'])
        wb.create_sheet('價格變動').append(['日期'])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            workbook, dest = path / 'fixture.xlsx', path / 'output.json'
            wb.save(workbook)
            before = workbook.read_bytes()
            env = dict(os.environ, HUILONG_EXCEL=str(workbook), HUILONG_DEST=str(dest),
                       HUILONG_STATUS_JSON=str(path / 'none.json'), HUILONG_MIN_FLOOR='6')
            subprocess.run([sys.executable, str(Path(__file__).with_name('export_excel.py'))],
                           env=env, capture_output=True, check=True)
            payload = json.loads(dest.read_text(encoding='utf-8'))
            self.assertEqual(workbook.read_bytes(), before)
        self.assertEqual(payload['deduplication']['below_floor_cutoff_count'], 1)
        self.assertEqual(len(payload['active']), 1)
        self.assertEqual(payload['active'][0]['樓層'], '26/28')
        self.assertEqual([src['連結'] for src in payload['active'][0]['來源物件']], [high])
        self.assertEqual(len(payload['removed']), 1)
        self.assertEqual(payload['removed'][0]['樓層'], '2/28')
        self.assertEqual([src['狀態'] for src in payload['removed'][0]['來源物件']], ['已下架'])


class MarkPendingRemovalTests(unittest.TestCase):
    def test_flag_is_derived_from_remark_text(self):
        pending = listing('pending', 備註='[待確認下架:2026-07-19]')
        clear = listing('clear', 備註=None)

        rows = mark_pending_removal([pending, clear])

        self.assertTrue(rows[0]['待確認下架'])
        self.assertFalse(rows[1]['待確認下架'])


class VolatilityStrippedTests(unittest.TestCase):
    def test_ignores_daily_reconfirmation_noise(self):
        def payload(day):
            return {
                'active': [{
                    '最後更新': f'2026-08-0{day}',
                    '來源物件': [{'網站': '信義房屋', '最後確認': f'2026-08-0{day}'}],
                }],
                'source_health': {
                    'checked_at': f'2026-08-0{day}T00:00:00',
                    'sources': {'sinyi': {'collected': 160 + day, 'complete': True}},
                },
            }

        self.assertEqual(_volatility_stripped(payload(1)), _volatility_stripped(payload(2)))

    def test_still_detects_a_real_listing_change(self):
        base = {'active': [{'總價(萬)': 1000, '最後更新': '2026-08-01'}], 'source_health': None}
        changed = {'active': [{'總價(萬)': 1100, '最後更新': '2026-08-02'}], 'source_health': None}

        self.assertNotEqual(_volatility_stripped(base), _volatility_stripped(changed))


if __name__ == '__main__':
    unittest.main()
