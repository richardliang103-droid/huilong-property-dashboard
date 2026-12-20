import errno
import json
import os
import re
import sys
import time
import threading
import unicodedata
from datetime import datetime
from itertools import combinations
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlparse
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

# Load configuration from environment with sensible defaults
ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.getenv(
    "HUILONG_EXCEL",
    Path.home() / 'Library/CloudStorage/SynologyDrive-HermesAgent/Houses/迴龍物件追蹤.xlsx'
))
STATUS_SOURCE = Path(os.getenv(
    "HUILONG_STATUS_JSON",
    Path.home() / '.hermes/profiles/argus/data/huilong_watch_status.json'
))
DEST = Path(os.getenv("HUILONG_DEST", ROOT / 'data/properties.json'))
MIN_FLOOR = int(os.getenv('HUILONG_MIN_FLOOR', '6'))

def clean(value):
    return value.isoformat() if hasattr(value, 'isoformat') else value

def _run_with_timeout(fn, timeout, label) -> Any:
    """在 daemon thread 內執行 fn，最多等 timeout 秒。

    macOS FileProvider 卡在核心層時 SIGALRM 無法中斷 open/read，
    用執行緒等待才不會把整個排程鎖死。
    """
    result = {}

    def _target():
        try:
            result["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 由呼叫端轉譯
            result["error"] = exc

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"{label} timed out after {timeout}s")
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _open_workbook_with_timeout(path, timeout=90):
    return _run_with_timeout(
        lambda: load_workbook(path, data_only=True), timeout, f"Loading workbook ({path})"
    )

def read_sheet(ws):
    headers = [cell.value for cell in ws[1]]
    rows = []
    for values in ws.iter_rows(min_row=2, values_only=True):
        if not any(value is not None for value in values):
            continue
        rows.append({header: clean(values[i]) for i, header in enumerate(headers) if header})
    return rows


def listing_key(url):
    """Ignore transport, fragments and tracking, but preserve identity parameters."""
    try:
        parsed = urlparse(str(url or '').strip())
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return None
        query = tuple(sorted((k.lower(), v) for k, v in parse_qsl(parsed.query)
                             if not k.lower().startswith('utm_') and k.lower() not in ('gclid', 'fbclid')))
        return parsed.netloc.lower(), parsed.path.rstrip('/'), query
    except ValueError:
        return None


# Manually verified on the original public listings, never by community fingerprint.
VERIFIED_FLOORS = {
    ('buy.yungching.com.tw', '/house/7198387', ()): '2/28',
    ('buy.yungching.com.tw', '/house/7555335', ()): '26/28',
}


def floor_key(value):
    """Return an unambiguous floor and optional building height, or None."""
    floor = unicodedata.normalize('NFKC', str(value if value is not None else ''))
    match = re.fullmatch(r'\s*(\d+)\s*(?:[Ff樓層])?\s*(?:/\s*(\d+)\s*(?:[Ff樓層])?)?\s*', floor)
    if not match:
        return None
    actual = int(match[1])
    total = int(match[2]) if match[2] else None
    if actual < 1 or (total is not None and total < actual):
        return None
    return actual, total


def fingerprint_floor(fingerprint):
    """Floor encoded in a crawler fingerprint such as ``community:社區|14/28|3f2h2w``.

    A blank floor segment means the fingerprint cannot tell two floors apart,
    so it must never be used to link another broker's ad to a card.
    """
    parts = str(fingerprint or '').rsplit('|', 2)
    return floor_key(parts[1]) if len(parts) == 3 else None


def record_identity(record):
    """Stable key for de-duplicating source records without a URL."""
    return listing_key(record.get('連結')) or (record.get('網站'), record.get('物件編號') or '')


def prune_source_records(records):
    """Drop URL-less duplicates and placeholders shadowed by a linked record."""
    linked_sites = {record['網站'] for record in records if record.get('連結')}
    kept = [record for record in records if record.get('連結')]
    best_unlinked = {}

    def rank(record):
        return (bool(record.get('物件編號')),
                record.get('狀態') in ('架上', '已下架'),
                str(record.get('最後確認') or ''))

    for record in records:
        if record.get('連結') or record['網站'] in linked_sites:
            continue
        current = best_unlinked.get(record['網站'])
        if current is None or rank(record) > rank(current):
            best_unlinked[record['網站']] = record
    return kept + list(best_unlinked.values())


def restore_verified_floors(rows):
    for row in rows:
        key = listing_key(row.get('來源連結'))
        verified = VERIFIED_FLOORS.get(key)
        if verified and not floor_key(row.get('樓層')):
            row['樓層'] = verified
    return rows


def attach_source_details(rows, source_rows, *, active):
    """Attach source metadata from 來源明細 without guessing.

    A row's own listing URL always gets its record back, with the status as
    recorded (never assumed).  Other ads in the same home are attached only
    through a crawler fingerprint that names a floor, so an ambiguous
    fingerprint like ``community:興富發捷仕堡||2f2h1w`` (blank floor) cannot
    hang a 2F listing on a 26F card.
    """
    by_listing = {}
    by_fingerprint = {}
    for source in source_rows:
        url = source.get('來源連結')
        key = listing_key(url)
        fingerprint = str(source.get('物件指紋') or '')
        if key is None and not fingerprint:
            continue
        record = {
            '網站': source_name_from_url(url) or source.get('來源網站') or '未知來源',
            '物件編號': source.get('來源物件編號') or '',
            '連結': url or None,
            '首次確認': source.get('首次確認') or None,
            '最後確認': source.get('最後確認') or None,
            '狀態': source.get('狀態') or None,
        }
        if key is not None:
            by_listing.setdefault(key, []).append(record)
        # A URL claims which ad it is; only a floor-bearing fingerprint may
        # vouch for another URL.  URL-less records carry no link, so they can
        # still be labelled (「網址未保存」) from the fingerprint alone.
        if fingerprint and (key is None or fingerprint_floor(fingerprint)):
            by_fingerprint.setdefault(fingerprint, []).append(record)

    preferred = '架上' if active else '已下架'
    for row in rows:
        key = listing_key(row.get('來源連結'))
        row_names = set(source_names(row))
        records = []
        exact = by_listing.get(key, [])
        if exact:
            # 同一 URL 可能同時留有「架上」與「已下架」列；優先取符合本表的狀態。
            records.append(max(exact, key=lambda r: (r['狀態'] == preferred,
                                                     str(r['最後確認'] or ''))))
        elif key is not None or row_names:
            # 來源明細 沒有這筆時，卡片自己的來源連結與自報仲介仍要保留，不猜測網址。
            records.extend(listing_sources(row))
        fingerprint = str(row.get('指紋') or '')
        if fingerprint:
            has_floor = fingerprint_floor(fingerprint) is not None
            seen = {record_identity(record) for record in records}
            extras = {}
            # 先處理有網址的紀錄，再處理「網址未保存」；後者只補同一列自報的仲介。
            for record in sorted(by_fingerprint.get(fingerprint, []),
                                 key=lambda r: r.get('連結') is None):
                if record['狀態'] != preferred:
                    continue
                if record['連結'] is None:
                    if record['網站'] not in row_names:
                        continue
                elif not has_floor:
                    continue
                ident = record_identity(record)
                if ident in seen:
                    continue
                current = extras.get(ident)
                if current is None or str(record['最後確認'] or '') > str(current['最後確認'] or ''):
                    extras[ident] = record
            records.extend(extras.values())
        if records:
            records = prune_source_records(records)
            row['來源物件'] = records
            row['來源網站'] = '/'.join(dict.fromkeys(record['網站'] for record in records))
        else:
            row['來源物件'] = listing_sources(row)
    return rows


def read_source_health():
    try:
        data = json.loads(STATUS_SOURCE.read_text(encoding='utf-8'))
        if isinstance(data, dict) and isinstance(data.get('sources'), dict):
            return data
    except (json.JSONDecodeError, OSError):
        pass
    return None


GENERIC_COMMUNITIES = {'住宅', '住宅大樓', '大樓', '近公園', '近捷運', '未知'}
AREA_FIELDS = ('主建坪', '陽台坪', '雨遮坪', '公設坪', '車位坪')


def normalized_text(value):
    """Normalise public-listing text without using it as a sole identifier."""
    if value is None:
        return ''
    return re.sub(r'[\s\u200b\-－_,，.。()（）]', '', str(value)).replace('臺', '台').lower()


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def close(left, right, tolerance=0.1):
    left, right = number(left), number(right)
    return left is not None and right is not None and abs(left - right) <= tolerance


def known_community(item):
    community = normalized_text(item.get('社區名稱'))
    return community if community and community not in {normalized_text(value) for value in GENERIC_COMMUNITIES} else ''


def source_names(item):
    return [name.strip() for name in str(item.get('來源網站') or '').split('/') if name.strip()]


def source_name_from_url(url):
    key = listing_key(url)
    host = key[0] if key else ''
    if host == 'sinyi.com.tw' or host.endswith('.sinyi.com.tw'):
        return '信義房屋'
    if host == 'yungching.com.tw' or host.endswith('.yungching.com.tw'):
        return '永慶房屋'
    if host == 'hbhousing.com.tw' or host.endswith('.hbhousing.com.tw'):
        return '住商不動產'
    if host == 'twhg.com.tw' or host.endswith('.twhg.com.tw'):
        return '台灣房屋'
    if host == 'u-trust.com.tw' or host.endswith('.u-trust.com.tw'):
        return '有巢氏房屋'
    return None


def listing_sources(item):
    """Preserve every original source URL when a card represents multiple ads."""
    sources = item.get('來源物件')
    if isinstance(sources, list):
        return sources
    names = source_names(item)
    # Older Excel rows sometimes state that an ad was seen on several sites
    # but retain only one URL. Preserve the source without a URL as an explicit
    # non-clickable record; never assign one broker's URL to another broker.
    if len(names) > 1:
        url = item.get('來源連結')
        known_source = source_name_from_url(url)
        records = []
        if known_source and known_source in names:
            records.append({'網站': known_source, '連結': url, '標題': item.get('標題')})
        for source in names:
            if source != known_source:
                records.append({'網站': source, '連結': None, '標題': item.get('標題'), '狀態': '網址未保存'})
        return records or [{'網站': '/'.join(names), '連結': url, '標題': item.get('標題')}]
    return [{
        '網站': source,
        '連結': item.get('來源連結'),
        '標題': item.get('標題'),
    } for source in names] or [{
        '網站': item.get('來源網站') or '未知來源',
        '連結': item.get('來源連結'),
        '標題': item.get('標題'),
    }]


def source_quality(item):
    """Prefer the record with the most useful registered-property fields."""
    fields = ('社區名稱', '地址', '主建坪', '陽台坪', '雨遮坪', '公設坪', '車位坪', '車位型', '座向')
    score = sum(bool(item.get(field)) for field in fields)
    return score + (2 if known_community(item) else 0)


def structural_match(left, right):
    """Evidence that must agree even if an anchor supplies a community hint."""
    left_floor, right_floor = floor_key(left.get('樓層')), floor_key(right.get('樓層'))
    if left_floor is None or right_floor is None or left_floor[0] != right_floor[0]:
        return False
    if left_floor[1] is not None and right_floor[1] is not None and left_floor[1] != right_floor[1]:
        return False
    left_area, right_area = number(left.get('建坪')), number(right.get('建坪'))
    if not (left_area and right_area and left_area > 0 and right_area > 0 and close(left_area, right_area)):
        return False
    for field in AREA_FIELDS:
        lv, rv = number(left.get(field)), number(right.get(field))
        if lv is not None and rv is not None and lv > 0 and rv > 0 and not close(lv, rv):
            return False
    a, b = known_community(left), known_community(right)
    return not (a and b and a != b)


def comparison(left, right):
    """Return high-confidence same-home evidence, or ``None``.

    A public listing commonly hides the door number, so the rule deliberately
    requires the same floor, building area, a community signal and either two
    registered-area components or matching address/price/age.  This catches
    cross-broker duplicates while keeping lookalikes out of the dashboard.
    """
    if not structural_match(left, right):
        return None

    left_community, right_community = known_community(left), known_community(right)
    left_title, right_title = normalized_text(left.get('標題')), normalized_text(right.get('標題'))
    community_matched = bool(
        left_community and right_community and left_community == right_community
    ) or bool(left_community and left_community in right_title) or bool(
        right_community and right_community in left_title
    )
    if not community_matched:
        return None

    reasons = ['同樓層', '建坪一致', '社區名稱或標題一致']
    score = 56
    component_matches = 0
    for field in AREA_FIELDS:
        # Zero often means the source did not publish the field, not 0 坪.
        lv, rv = number(left.get(field)), number(right.get(field))
        if lv is not None and rv is not None and lv > 0 and rv > 0 and close(lv, rv, 0.1):
            component_matches += 1
            score += 5
            reasons.append(f'{field}一致')
    if normalized_text(left.get('地址')) and normalized_text(left.get('地址')) == normalized_text(right.get('地址')):
        score += 8
        reasons.append('地址路段一致')
    if close(left.get('總價(萬)'), right.get('總價(萬)'), 1):
        score += 5
        reasons.append('開價一致')
    if close(left.get('屋齡(年)'), right.get('屋齡(年)'), 1):
        score += 3
        reasons.append('屋齡一致')
    if normalized_text(left.get('車位型')) and normalized_text(left.get('車位型')) == normalized_text(right.get('車位型')):
        score += 5
        reasons.append('車位型一致')

    # Public sources with sparse area data can still be grouped only when the
    # independent address, price and age signals all agree.
    sparse_but_decisive = all(reason in reasons for reason in ('地址路段一致', '開價一致', '屋齡一致'))
    if score < 70 or (component_matches < 2 and not sparse_but_decisive):
        return None
    return {'score': score, 'reasons': reasons}


def deduplicate_active(rows):
    """Return UI records plus an audit summary without changing the workbook."""
    comparisons_map = {}
    for left_index, right_index in combinations(range(len(rows)), 2):
        result = comparison(rows[left_index], rows[right_index])
        if result:
            comparisons_map[(left_index, right_index)] = result

    # An anchor can supply the missing community evidence, but it can never
    # override a floor, building height or recorded-area conflict in any pair.
    groups = [{index} for index in range(len(rows))]
    for (left_index, right_index), _ in sorted(comparisons_map.items(), key=lambda item: item[1]['score'], reverse=True):
        left_group = next(group for group in groups if left_index in group)
        right_group = next(group for group in groups if right_index in group)
        if left_group is right_group:
            continue
        complete_link = all(comparisons_map.get(tuple(sorted((left, right)))) for left in left_group for right in right_group)
        proposed = left_group | right_group
        anchored = all(
            structural_match(rows[left], rows[right])
            for left, right in combinations(proposed, 2)
        ) and any(
            source_quality(rows[anchor]) >= 7 and all(
                anchor == other or comparisons_map.get(tuple(sorted((anchor, other))))
                for other in proposed
            )
            for anchor in proposed
        )
        if complete_link or anchored:
            groups.remove(left_group)
            groups.remove(right_group)
            groups.append(left_group | right_group)

    deduplicated = []
    for group in sorted(groups, key=lambda item: min(item)):
        members = [rows[index] for index in sorted(group)]
        primary = dict(max(members, key=source_quality))
        if len(members) == 1:
            primary['來源物件'] = listing_sources(primary)
            primary['同戶判定'] = None
            primary['同戶比對理由'] = []
            deduplicated.append(primary)
            continue

        pair_evidence = [
            comparisons_map[tuple(sorted(pair))]
            for pair in combinations(sorted(group), 2)
            if tuple(sorted(pair)) in comparisons_map
        ]
        names = []
        for member in members:
            for name in source_names(member):
                if name not in names:
                    names.append(name)
        primary['來源網站'] = '/'.join(names)
        merged_sources = []
        seen_sources = set()
        for member in members:
            for source in listing_sources(member):
                identity = record_identity(source)
                if identity in seen_sources:
                    continue
                seen_sources.add(identity)
                merged_sources.append(source)
        primary['來源物件'] = prune_source_records(merged_sources)
        primary['同戶判定'] = '高度可能同戶'
        primary['同戶比對理由'] = sorted({reason for evidence in pair_evidence for reason in evidence['reasons']})
        primary['重複刊登數'] = len(members)
        primary['首次出現'] = min(str(member.get('首次出現') or '') for member in members) or None
        primary['最後更新'] = max(str(member.get('最後更新') or '') for member in members) or None
        deduplicated.append(primary)

    return deduplicated, {
        'raw_active_count': len(rows),
        'unique_active_count': len(deduplicated),
        'merged_listing_count': len(rows) - len(deduplicated),
        'merged_group_count': sum(len(group) > 1 for group in groups),
    }


def _volatility_stripped(payload):
    """Deep copy of payload with fields that legitimately change on every run
    removed, so day-to-day scrape noise (re-confirmation timestamps, raw
    collected counts) doesn't look like a real listing change."""
    clone = json.loads(json.dumps(payload))
    for section in ('active', 'removed'):
        for row in clone.get(section) or []:
            row.pop('最後更新', None)
            for source in row.get('來源物件') or []:
                if isinstance(source, dict):
                    source.pop('最後確認', None)
    health = clone.get('source_health')
    if isinstance(health, dict):
        health.pop('checked_at', None)
        for source in (health.get('sources') or {}).values():
            if isinstance(source, dict):
                source.pop('collected', None)
    return clone


PENDING_REMOVAL_MARKER = '[待確認下架:'


def mark_pending_removal(rows):
    """Derive an explicit boolean so the frontend doesn't parse 備註 text."""
    for row in rows:
        row['待確認下架'] = PENDING_REMOVAL_MARKER in str(row.get('備註') or '')
    return rows


def eligible_active_rows(rows):
    """Keep rows whose known floor is at or above MIN_FLOOR; unknown floors stay."""
    return [row for row in rows
            if (floor_key(row.get('樓層')) or (MIN_FLOOR,))[0] >= MIN_FLOOR]


def main():
    try:
        if not _run_with_timeout(SOURCE.exists, 15, f'stat {SOURCE}'):
            raise SystemExit(f'Excel not found: {SOURCE}')
        try:
            workbook = _open_workbook_with_timeout(SOURCE, timeout=90)
        except (TimeoutError, InvalidFileException) as e:
            print(f"Error loading workbook: {e}", file=sys.stderr)
            sys.exit(4)
        source_rows = read_sheet(workbook['來源明細']) if '來源明細' in workbook.sheetnames else []
        active_rows = restore_verified_floors(read_sheet(workbook['架上']))
        removed_rows = restore_verified_floors(read_sheet(workbook['已下架']))
        # A confirmed low floor is outside this dashboard's existing remit,
        # not an actual de-listing. Keep the workbook and history untouched.
        eligible = eligible_active_rows(active_rows)
        attach_source_details(eligible, source_rows, active=True)
        attach_source_details(removed_rows, source_rows, active=False)
        active, deduplication = deduplicate_active(eligible)
        deduplication['below_floor_cutoff_count'] = len(active_rows) - len(eligible)
        active = mark_pending_removal(active)
        payload = {
            'generated_at': datetime.now().isoformat(),
            'source': '本機迴龍物件追蹤.xlsx',
            'active': active,
            'removed': removed_rows,
            'price_changes': read_sheet(workbook['價格變動']),
            'source_health': read_source_health(),
            'deduplication': deduplication,
        }
        workbook.close()

        # Avoid a daily Git commit and Vercel deployment when nothing a visitor
        # would see actually changed. Re-confirmation timestamps and raw collected
        # counts move every run regardless, so they're excluded from the compare;
        # reusing the whole previous payload (not just generated_at) keeps the
        # serialized bytes identical so the unchanged-check below actually fires.
        if DEST.exists():
            try:
                previous = json.loads(DEST.read_text(encoding='utf-8'))
                compare_keys = ('source', 'active', 'removed', 'price_changes', 'source_health', 'deduplication')
                previous_stripped = _volatility_stripped({key: previous.get(key) for key in compare_keys})
                payload_stripped = _volatility_stripped({key: payload.get(key) for key in compare_keys})
                if previous_stripped == payload_stripped:
                    payload = previous
            except (json.JSONDecodeError, OSError):
                pass

        DEST.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'
        if DEST.exists() and DEST.read_text(encoding='utf-8') == serialized:
            print('dashboard data unchanged')
            return
        tmp_dest = DEST.with_name(f'.{DEST.name}.{os.getpid()}.tmp')
        for attempt in range(3):
            try:
                tmp_dest.write_text(serialized, encoding='utf-8')
                os.replace(tmp_dest, DEST)
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EBUSY, errno.ENOLCK) and attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                tmp_dest.unlink(missing_ok=True)
                raise
        print(f"exported active={len(payload['active'])} removed={len(payload['removed'])} price_changes={len(payload['price_changes'])}")
    except Exception as e:
        print(f"Error during export: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
