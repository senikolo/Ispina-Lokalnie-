#!/usr/bin/env python3
"""Publish only departures independently verified against reviewed official PDFs.

KMŁ has two different bus feeds. The commercial ald-gtfs.zip is obsolete;
discover the operational MLD GTFS.zip on the operator's official data index.
No WordPress credentials, plugins, or Android changes are involved.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime, timedelta
import hashlib
from html.parser import HTMLParser
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
import sys
import urllib.parse
import urllib.request
import zipfile
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
TZ = ZoneInfo('Europe/Warsaw')
INDEX = 'https://gtfs.kolejemalopolskie.com.pl/'
PDF_INDEX = 'https://kolejemalopolskie.com.pl/pl/rozklad-jazdy/rozklady-autobusowe'
ROUTES = ('A4', 'A7', 'A65')
MAX_ZIP = 35_000_000
MAX_UNPACKED = 180_000_000
STOPS = {
    'wislisko': {'name': 'Ispina Wiślisko', 'source_name': 'Ispina Wiślisko', 'north': '4222', 'south': '4076', 'parent': '12515000000'},
    'dom-ludowy': {'name': 'Ispina Dom Ludowy', 'source_name': 'Ispina Dom Ludowy', 'north': '4533', 'south': '4352', 'parent': '12516000000'},
    'most': {'name': 'Ispina Most', 'source_name': 'Ispina', 'north': '119', 'south': '67', 'parent': '10216000000'},
}
# Two additional A7-only on-request stops; other MLD routes do not serve them.
# Independently checked on both pages of official A7 PDFs from 30 Aug / 25 Oct 2026:
# towards Podłęże: +1 and +2 minutes from Ispina Most; towards Proszowice:
# -1 and -2 minutes from Ispina Most, respectively, for all service-day groups.
# The source PDF is still fingerprint-checked in verify_day before these are issued.
A7_EXTRA_STOPS = {
    'przedszkole': {'name': 'Ispina Przedszkole', 'north_delta': -1, 'south_delta': 1},
    'lesniczowka': {'name': 'Ispina Leśniczówka', 'north_delta': -2, 'south_delta': 2},
}
DISPLAY_STOPS = {**STOPS, **A7_EXTRA_STOPS}
BLUE, MID, INK, LIGHT, WHITE = '#174875', '#367cad', '#243f59', '#f3f7fc', '#ffffff'


class Links(HTMLParser):
    def __init__(self):
        super().__init__(); self.href = None; self.label = []; self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a': self.href = dict(attrs).get('href'); self.label = []

    def handle_data(self, data):
        if self.href: self.label.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self.href:
            self.links.append((self.href, ' '.join(' '.join(self.label).split())))
            self.href = None


def download(url, limit=MAX_ZIP):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname not in {'gtfs.kolejemalopolskie.com.pl', 'kolejemalopolskie.com.pl', 'www.kolejemalopolskie.com.pl', 'helpdesk.kolejemalopolskie.com.pl'}:
        raise ValueError('Niedozwolony adres źródła')
    req = urllib.request.Request(url, headers={'User-Agent': 'IspinaLokalnieTimetable/2.0 (+https://ispinalokalnie.com)'})
    with urllib.request.urlopen(req, timeout=40) as resp:
        final = urllib.parse.urlparse(resp.url)
        if final.scheme != 'https' or final.hostname != parsed.hostname:
            raise ValueError('Nieoczekiwane przekierowanie źródła')
        raw = resp.read(limit + 1)
    if len(raw) > limit: raise ValueError('Źródło przekroczyło limit rozmiaru')
    return raw


def discover_feed(html):
    p = Links(); p.feed(html)
    candidates = [urllib.parse.urljoin(INDEX, u) for u, name in p.links if name == 'GTFS.zip']
    if len(candidates) != 1: raise ValueError('Nie można jednoznacznie ustalić operacyjnego pliku MLD GTFS.zip')
    return candidates[0]


def load_gtfs(raw):
    if len(raw) > MAX_ZIP: raise ValueError('GTFS przekroczył limit rozmiaru')
    files = {}
    with zipfile.ZipFile(BytesIO(raw)) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED: raise ValueError('GTFS przekroczył limit po rozpakowaniu')
        names = [Path(n).name.lower() for n in z.namelist()]
        if len(names) != len(set(names)): raise ValueError('Powtórzone pliki GTFS')
        for n in z.namelist():
            part = Path(n).name.lower()
            if part in {'stops.txt', 'routes.txt', 'trips.txt', 'stop_times.txt', 'calendar.txt', 'calendar_dates.txt', 'feed_info.txt', 'agency.txt'}:
                files[part] = list(csv.DictReader(StringIO(z.read(n).decode('utf-8-sig'))))
    for part in ('stops.txt', 'routes.txt', 'trips.txt', 'stop_times.txt', 'feed_info.txt'):
        if not files.get(part): raise ValueError('Brak wymaganego pliku: ' + part)
    if not files.get('calendar.txt') and not files.get('calendar_dates.txt'): raise ValueError('Brak kalendarza')
    for name, key in [('stops.txt', 'stop_id'), ('routes.txt', 'route_id'), ('trips.txt', 'trip_id')]:
        ids = [r[key] for r in files[name]]
        if len(ids) != len(set(ids)) or '' in ids: raise ValueError('Niejednoznaczne identyfikatory: ' + name)
    if any(a.get('agency_timezone') != 'Europe/Warsaw' for a in files.get('agency.txt', [])):
        raise ValueError('Nieobsługiwana strefa czasowa GTFS')
    return files


def active_services(files, target):
    day = target.strftime('%Y%m%d')
    dow = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')[target.weekday()]
    active = {c['service_id'] for c in files.get('calendar.txt', []) if c['start_date'] <= day <= c['end_date'] and c.get(dow) == '1'}
    for c in files.get('calendar_dates.txt', []):
        if c['date'] == day:
            if c['exception_type'] == '1': active.add(c['service_id'])
            elif c['exception_type'] == '2': active.discard(c['service_id'])
            else: raise ValueError('Niepoprawny wyjątek kalendarza')
    return active


def parse_time(raw):
    if not re.fullmatch(r'\d{1,2}:\d{2}:\d{2}', raw or ''): raise ValueError('Niepoprawna godzina GTFS')
    h, m, s = map(int, raw.split(':'))
    if h > 47 or m > 59 or s > 59 or s != 0: raise ValueError('Niepoprawna lub niepełnominutowa godzina GTFS')
    return h * 60 + m


def validate_stops(files):
    stops = {s['stop_id']: s for s in files['stops.txt']}
    for spec in STOPS.values():
        for direction in ('north', 'south'):
            s = stops.get(spec[direction], {})
            if s.get('stop_name') != spec['source_name'] or s.get('parent_station') != spec['parent'] or s.get('location_type', '0') != '0':
                raise ValueError('Zmieniła się identyfikacja przystanku ' + spec['name'])
            if not (50.113 < float(s['stop_lat']) < 50.119 and 20.382 < float(s['stop_lon']) < 20.398):
                raise ValueError('Niepoprawne współrzędne ' + spec['name'])
    return stops


def raw_departures(files, target):
    info = files['feed_info.txt'][0]
    if not info.get('feed_start_date', '') <= target.strftime('%Y%m%d') <= info.get('feed_end_date', ''):
        raise ValueError('GTFS nie obejmuje wybranego dnia')
    stops = validate_stops(files)
    routes = {r['route_id']: r['route_short_name'] for r in files['routes.txt'] if r.get('route_short_name') in ROUTES}
    if set(routes.values()) != set(ROUTES): raise ValueError('Brak jednej z wymaganych linii')
    platform = {s[d]: (slug, d) for slug, s in STOPS.items() for d in ('north', 'south')}
    all_trips = {t['trip_id']: t for t in files['trips.txt'] if t.get('route_id') in routes}
    times = defaultdict(list)
    for row in files['stop_times.txt']:
        if row['trip_id'] in all_trips: times[row['trip_id']].append(row)
    result = []
    # Include the previous service day so a valid 24:xx departure is never silently lost.
    for service_day, offset in [(target - timedelta(days=1), -1440), (target, 0)]:
        active = active_services(files, service_day)
        for tid, trip in all_trips.items():
            if trip['service_id'] not in active: continue
            rows = sorted(times[tid], key=lambda r: int(r['stop_sequence']))
            previous = -1
            for row in rows:
                minute = parse_time(row.get('departure_time') or row.get('arrival_time'))
                if minute < previous: raise ValueError('Godziny kursu nie są uporządkowane')
                previous = minute
                local = minute + offset
                if row['stop_id'] not in platform or not 0 <= local < 1440: continue
                if row.get('pickup_type', '0') == '1': continue
                slug, direction = platform[row['stop_id']]
                destination = stops[rows[-1]['stop_id']]['stop_name']
                result.append({'stop': slug, 'stop_id': row['stop_id'], 'line': routes[trip['route_id']], 'direction': direction,
                               'time': f'{local // 60:02d}:{local % 60:02d}', 'destination': destination, 'trip_id': tid})
    return sorted(result, key=lambda r: (r['time'], r['line'], r['destination']))


def official_versions(html):
    """Read dated PDFs from each exact bus section; refuse unknown layouts."""
    versions = {}
    for line in ROUTES:
        pattern = r'<strong>\s*' + line + r'\s*</strong>(.*?)(?=<div class="bus_name">|\Z)'
        sections = re.findall(pattern, html, re.S)
        if len(sections) != 1: raise ValueError('Zmienił się układ strony oficjalnych rozkładów')
        p = Links(); p.feed(sections[0]); versions[line] = []
        for href, text in p.links:
            if '.pdf' not in href.lower(): continue
            match = re.search(r'(\d{1,2})\.(\d{2})\.(\d{4})', text)
            if not match: raise ValueError('PDF bez daty obowiązywania dla ' + line)
            d, m, y = map(int, match.groups())
            versions[line].append((date(y, m, d), urllib.parse.urljoin(PDF_INDEX, href)))
        if not versions[line]: raise ValueError('Nie znaleziono PDF dla ' + line)
    return versions


def easter_sunday(year):
    a = year % 19; b = year // 100; c = year % 100
    d = b // 4; e = b % 4; f = (b + 8) // 25; g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4; k = c % 4; l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def polish_holidays(year):
    easter = easter_sunday(year)
    return {
        date(year, 1, 1), date(year, 1, 6), date(year, 5, 1),
        date(year, 5, 3), date(year, 8, 15), date(year, 11, 1),
        date(year, 11, 11), date(year, 12, 24), date(year, 12, 25),
        date(year, 12, 26), easter, easter + timedelta(days=1),
        easter + timedelta(days=60)
    }


def day_type(target):
    if target in polish_holidays(target.year) or target.weekday() == 6:
        return 'sunday'
    return 'saturday' if target.weekday() == 5 else 'weekday'


SPECIAL_MLD_DATES = {
    date(2026, 12, 24), date(2026, 12, 25),
    date(2026, 12, 31), date(2027, 1, 1)
}


def gtfs_subset_pdf_departures(raw, ref, target, line):
    """Use GTFS calendar exceptions only on dates with an official KMŁ notice.

    Every active GTFS departure must match a reviewed PDF minute (±1 min);
    no additional trip is allowed. On 25 XII the official notice confirms
    that A4/A7/A65 do not operate, so an empty result is valid only then.
    """
    if target not in SPECIAL_MLD_DATES:
        return None
    result = []
    actual_total = 0
    for slug, stop in STOPS.items():
        for direction in ('north', 'south'):
            row = next((r for r in ref.get('rows', [])
                        if r['stop'] == stop['name'] and r['direction'] == direction), None)
            expected = sorted(row[day_type(target)] if row else [])
            actual = sorted((r for r in raw
                             if r['line'] == line and r['stop'] == slug and r['direction'] == direction),
                            key=lambda r: r['time'])
            if len(set(expected)) != len(expected) or len({r['time'] for r in actual}) != len(actual):
                return None
            unused = list(expected)
            for trip in actual:
                ah, am = (int(v) for v in trip['time'].split(':'))
                match = next((i for i, planned in enumerate(unused)
                              if abs((int(planned[:2]) * 60 + int(planned[3:])) - (ah * 60 + am)) <= 1), None)
                if match is None:
                    return None
                unused.pop(match)
                result.append(dict(trip, source='GTFS + PDF (wyjątek datowy)'))
                actual_total += 1
    if target == date(2026, 12, 25):
        return [] if actual_total == 0 else None
    return result if actual_total > 0 else None




def a7_checked_pdf_departures(raw, ref, target):
    """Match every A7 departure 1:1 with independently reviewed PDF minutes.

    A PDF minute wins only if every platform/direction has the same trip count,
    unique planned times and an order-preserving match within one minute.
    Any mismatch hides A7 rather than guessing or changing A4/A65.
    """
    result = []
    for slug, stop in STOPS.items():
        for direction in ('north', 'south'):
            row = next((r for r in ref['rows']
                        if r['stop'] == stop['name'] and r['direction'] == direction), None)
            expected = sorted(row[day_type(target)] if row else [])
            actual = sorted((r for r in raw
                             if r['line'] == 'A7' and r['stop'] == slug and r['direction'] == direction),
                            key=lambda r: r['time'])
            if len(expected) != len(actual) or len(set(expected)) != len(expected):
                return None
            for planned, trip in zip(expected, actual):
                hh, mm = (int(v) for v in planned.split(':'))
                ah, am = (int(v) for v in trip['time'].split(':'))
                if not (0 <= hh < 24 and 0 <= mm < 60) or abs(hh * 60 + mm - (ah * 60 + am)) > 1:
                    return None
                result.append(dict(trip, time=planned, gtfs_time=trip['time'],
                                   source='PDF przewoźnika'))
    return result


def verify_day(files, target, references, versions, pdf_bytes, allow_a7_pdf_fallback=False):
    if target.isoformat() > references['review_valid_until'] or target.isoformat() < references['reviewed_at']:
        raise ValueError('Wymagana ponowna kontrola rozkładów przez redakcję')
    raw = raw_departures(files, target)
    published, validation = [], {}
    for line in ROUTES:
        current = sorted((d, u) for d, u in versions[line] if d <= target)
        if not current:
            validation[line] = {'valid': False, 'reason': 'Brak oficjalnego PDF na wybrany dzień'}; continue
        effective, url = current[-1]
        ref = next((s for s in references['specs'] if s['line'] == line and s['url'] == url and s['valid_from'] == effective.isoformat()), None)
        if not ref or hashlib.sha256(pdf_bytes[url]).hexdigest() != ref['sha256']:
            validation[line] = {'valid': False, 'reason': 'Nowy lub zmieniony PDF wymaga kontroli', 'pdf': url}; continue
        differences = []
        for slug, spec in STOPS.items():
            for direction in ('north', 'south'):
                row = next((r for r in ref['rows'] if r['stop'] == spec['name'] and r['direction'] == direction), None)
                expected = Counter(row[day_type(target)] if row else [])
                actual = Counter(r['time'] for r in raw if r['stop'] == slug and r['line'] == line and r['direction'] == direction)
                if actual != expected:
                    differences.append({'stop': slug, 'direction': direction, 'only_gtfs': list((actual - expected).elements()), 'only_pdf': list((expected - actual).elements())})
        verified_pdf_rows = None
        if differences and target in SPECIAL_MLD_DATES:
            verified_pdf_rows = gtfs_subset_pdf_departures(raw, ref, target, line)
        elif differences and line == 'A7' and allow_a7_pdf_fallback:
            verified_pdf_rows = a7_checked_pdf_departures(raw, ref, target)
        valid = not differences or verified_pdf_rows is not None
        source = (verified_pdf_rows[0].get('source') if verified_pdf_rows else
                  'GTFS + PDF (wyjątek datowy)' if verified_pdf_rows == [] and target in SPECIAL_MLD_DATES else
                  'PDF przewoźnika' if verified_pdf_rows is not None else 'GTFS + PDF')
        validation[line] = {'valid': valid, 'pdf': url, 'pdf_sha256': ref['sha256'],
                            'differences': differences, 'source': source}
        if valid:
            published.extend(verified_pdf_rows if verified_pdf_rows is not None
                             else (r for r in raw if r['line'] == line))
    return {'date': target.isoformat(), 'departures': sorted(published, key=lambda r: (r['time'], r['line'], r['destination'])), 'validation': validation}


def a7_extra_departures(day):
    """Use audited A7 PDFs for two request stops; never extrapolate unverified A7.

    The day validator first confirms the currently published A7 PDF fingerprint
    and a bijective GTFS↔PDF match at Most. The printed timetable has identical
    service groups at Przedszkole and Leśniczówka, exactly shifted by the
    reviewed per-direction number of minutes. No LIVE data is claimed here.
    """
    if not day['validation']['A7']['valid']:
        return []
    base = [r for r in day['departures'] if r['line'] == 'A7' and r['stop'] == 'most']
    if not base or set(r['direction'] for r in base) != {'north', 'south'}:
        return []
    extra = []
    for slug, spec in A7_EXTRA_STOPS.items():
        for r in base:
            delta = spec[r['direction'] + '_delta']
            hour, minute = map(int, r['time'].split(':'))
            value = hour * 60 + minute + delta
            if not 0 <= value < 24 * 60:
                raise ValueError('A7: przesunięcie godzin poza dobę')
            extra.append(dict(r, stop=slug,
                              time=f'{value // 60:02d}:{value % 60:02d}',
                              source='PDF przewoźnika'))
    return extra


def font(size, bold=False):
    path = '/usr/share/fonts/truetype/dejavu/DejaVuSans' + ('-Bold' if bold else '') + '.ttf'
    return ImageFont.truetype(path, size)


def draw_image(path, target, slug, day=None, error=None):
    # One chronological column makes the phone timetable unambiguous to read.
    width = 480
    groups = []
    if day:
        for line in ROUTES:
            rows = [r for r in day['departures'] if r['stop'] == slug and r['line'] == line]
            for direction in ('north', 'south'):
                selected = [r for r in rows if r['direction'] == direction]
                if selected:
                    dest = 'Nowe Brzesko / Proszowice' if direction == 'north' and line == 'A7' else 'Nowe Brzesko' if direction == 'north' else 'Podłęże' if line == 'A7' else 'Bochnia'
                    groups.append((line + ' → ' + dest, sorted(r['time'] for r in selected)))
    available_lines = ('A7',) if slug in A7_EXTRA_STOPS else ROUTES
    blocked = [line for line in available_lines
               if (line != 'A7' or slug in ('most', *A7_EXTRA_STOPS))
               and (not day or not day['validation'][line]['valid'])]
    wrapped_groups = []
    for heading, times in groups:
        lines, current = [], ''
        for word in heading.split():
            candidate = (current + ' ' + word).strip()
            if font(29, True).getlength(candidate) > width - 40 and current:
                lines.append(current); current = word
            else: current = candidate
        if current: lines.append(current)
        wrapped_groups.append((lines, times))
    height = 180 + sum(len(lines) * 40 + 10 + len(times) * 46 + 20 for lines, times in wrapped_groups) + (135 if blocked else 0) + 95
    img = Image.new('RGB', (width, height), WHITE); d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, width - 3, height - 3), radius=20, outline='#dbe5ef', width=2)
    d.rounded_rectangle((3, 3, width - 4, 151), radius=20, fill=BLUE)
    d.rectangle((3, 125, width - 4, 151), fill=BLUE)
    d.text((20, 20), 'ISPINA LOKALNIE • ODJAZDY PLANOWE', font=font(16, True), fill=WHITE)
    d.text((20, 52), DISPLAY_STOPS[slug]['name'], font=font(32, True), fill=WHITE)
    date_text = target.strftime('%d.%m.%Y')
    weekday = ('poniedziałek', 'wtorek', 'środa', 'czwartek', 'piątek', 'sobota', 'niedziela')[target.weekday()]
    date_font = font(30, True)
    d.text((20, 103), date_text, font=date_font, fill=WHITE)
    weekday_x = 20 + date_font.getlength(date_text) + 13
    d.text((weekday_x, 109), '· ' + weekday, font=font(21, True), fill=WHITE)
    y = 180
    for lines, times in wrapped_groups:
        for line in lines:
            d.text((20, y), line, font=font(29, True), fill=BLUE); y += 40
        y += 10
        for value in times:
            d.rounded_rectangle((20, y, width - 20, y + 42), radius=8, fill=LIGHT)
            d.text((width // 2, y + 4), value, font=font(33, True), fill=INK, anchor='mt')
            y += 46
        y += 20
    if blocked:
        d.rounded_rectangle((12, y, width - 12, y + 118), radius=12, fill=LIGHT)
        d.text((22, y + 10), ', '.join(blocked) + ' — sprawdź rozkład KMŁ', font=font(22, True), fill=BLUE)
        d.text((22, y + 45), 'Godziny wymagają potwierdzenia.', font=font(21), fill=INK)
        d.text((22, y + 78), 'Odnośniki i tabela pod obrazem.', font=font(21), fill=INK)
    d.text((20, height - 68), 'Sprawdź datę przed podróżą.', font=font(24, True), fill=BLUE)
    d.text((20, height - 35), 'Źródło: KMŁ • Rozkład planowy.', font=font(21), fill=INK)
    img.save(path, 'PNG', optimize=True)


def write_details(folder, metadata):
    lines = ['# Ispina Lokalnie — planowe odjazdy', '', '**Sprawdź datę podróży. Starszy dokument nie potwierdza dzisiejszych odjazdów.**', '',
             'Kontrola danych: ' + metadata['generated_at'], '', '[Oficjalne rozkłady i komunikaty KMŁ](' + PDF_INDEX + ')', '',
             '[KiedyPrzyjedzie: Nowe Brzesko / Proszowice](https://kolejemalopolskie.kiedyprzyjedzie.pl/#/stops/690378:741882/departures) · '
             '[KiedyPrzyjedzie: Bochnia / Podłęże](https://kolejemalopolskie.kiedyprzyjedzie.pl/#/stops/690378:741881/departures)', '',
             'Czasy są planowe, bez opóźnień na żywo. Linia gminna pozostaje na stronie Ispina Lokalnie.', '']
    if metadata.get('error'): lines += ['**Nie udało się potwierdzić aktualności danych. Godziny zostały ukryte.**', '']
    for day in metadata.get('days', []):
        lines += ['## ' + day['date'], '']
        for line, v in day['validation'].items():
            label = ('potwierdzone godziny z PDF (GTFS: różnica do 1 min)' if v['valid'] and v.get('source') == 'PDF przewoźnika'
                     else 'potwierdzona zgodność GTFS z PDF' if v['valid']
                     else 'godziny ukryte — sprawdź oficjalny rozkład')
            lines += [f'**{line}: {label}.** [PDF przewoźnika]({v.get("pdf", PDF_INDEX)})', '']
        for slug, spec in DISPLAY_STOPS.items():
            lines += ['### ' + spec['name'], '', '| Godzina | Linia | Kierunek / przystanek końcowy |', '| --- | --- | --- |']
            for row in day['departures']:
                if row['stop'] == slug:
                    lines.append('| ' + row['time'] + ' | ' + row['line'] + ' | ' + row['destination'].replace('|', '/') + ' |')
            lines += ['']
    (folder / 'README.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--output', default=str(ROOT / 'out'))
    p.add_argument('--input-zip', help='Offline audit only; requires --offline-directory')
    p.add_argument('--offline-directory', type=Path)
    p.add_argument('--date', help='Audit date; never used by scheduled production workflow')
    args = p.parse_args()
    folder = Path(args.output); folder.mkdir(parents=True, exist_ok=True)
    today = date.fromisoformat(args.date) if args.date else datetime.now(TZ).date()
    metadata = {'generated_at': datetime.now(TZ).isoformat(), 'timezone': 'Europe/Warsaw', 'data_type': 'scheduled_not_realtime',
                'date': today.isoformat(), 'valid': False, 'status': 'unavailable', 'days': []}
    # Delete all prior outputs, including JSON/tables, before producing a new result.
    for stale in folder.iterdir():
        if stale.is_file(): stale.unlink()
    try:
        ref = json.loads((ROOT / 'reference.json').read_text())
        if args.input_zip:
            if not args.offline_directory: raise ValueError('Brak lokalnych źródeł PDF do audytu')
            raw = Path(args.input_zip).read_bytes(); metadata['source'] = 'offline_audit'
            html = (args.offline_directory / 'page.html').read_text()
        else:
            url = discover_feed(download(INDEX, 2_000_000).decode('utf-8'))
            raw = download(url); metadata['source'] = url
            html = download(PDF_INDEX, 3_000_000).decode('utf-8')
        files = load_gtfs(raw); metadata['feed_sha256'] = hashlib.sha256(raw).hexdigest()
        metadata['feed_info'] = files['feed_info.txt'][0]
        versions = official_versions(html)
        needed = {u for line in ROUTES for d, u in versions[line] if d <= today + timedelta(days=20)}
        def get_pdf(url):
            if args.offline_directory:
                s = next(s for s in ref['specs'] if s['url'] == url)
                period = 'new' if s['valid_from'] == '2026-10-25' else 'old'
                return url, (args.offline_directory / (s['line'] + '-' + period + '.pdf')).read_bytes()
            return url, download(url, 5_000_000)
        with ThreadPoolExecutor(max_workers=4) as pool: pdfs = dict(pool.map(get_pdf, sorted(needed)))
        days = [verify_day(files, today + timedelta(days=i), ref, versions, pdfs,
                           allow_a7_pdf_fallback=True) for i in range(21)]
        for day in days:
            day['departures'].extend(a7_extra_departures(day))
            day['departures'].sort(key=lambda r: (r['time'], r['line'], r['destination']))
        metadata['days'] = days
        metadata['valid'] = all(v['valid'] for day in days for v in day['validation'].values())
        metadata['status'] = 'verified' if metadata['valid'] else 'partial' if any(day['departures'] for day in days) else 'unavailable'
    except Exception as exc:
        metadata['error'] = str(exc)
        metadata['days'] = []
    for i, label in enumerate(('dzis', 'jutro')):
        target = today + timedelta(days=i)
        day = metadata['days'][i] if len(metadata['days']) > i else None
        for slug in DISPLAY_STOPS: draw_image(folder / f'{label}-{slug}-czytelne.png', target, slug, day, metadata.get('error'))
    (folder / 'rozklady.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    write_details(folder, metadata)
    print(json.dumps({k: metadata.get(k) for k in ('status', 'valid', 'date', 'error')}, ensure_ascii=False))
    # Partial is intentional: only independently verified lines have hours.
    return 0 if metadata['status'] in {'verified', 'partial'} else 1


if __name__ == '__main__': sys.exit(main())
