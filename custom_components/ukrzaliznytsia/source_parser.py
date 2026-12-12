"""Parse and validate the public Ukrzaliznytsia timetable representations."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Tag

from .model import StopTime, Trip

KYIV = ZoneInfo("Europe/Kyiv")
_DATE_RANGE = re.compile(r"minDate: '(\d{4}-\d\d-\d\d)', maxDate: '(\d{4}-\d\d-\d\d)'")
_EMPTY_DIRECT = "Не знайдено маршрутів за вказаними параметрами"
_CLOCK = re.compile(r"\d\d:\d\d")
_DASHES = {"", "-", "–", "—"}
_BOARD_HEADER = ("№", "", "Обіг", "Маршрут прямування", "приб.", "відпр.", "з", "по")
_TRAIN_HEADER = ("№", "Пункт", "приб.", "відпр.", "стоянка", "Географія", "Δ км", "Σ км")


class TimetableError(ValueError):
    """The response cannot be used as verified timetable data."""


@dataclass(frozen=True)
class BoardRow:
    tid: str
    number: str
    arrival: time | None
    departure: time | None
    valid_from: date
    valid_until: date
    operating_days: str


@dataclass(frozen=True)
class Call:
    sequence: int
    sid: str
    arrival: time | None
    departure: time | None
    station_name: str | None = None


@dataclass(frozen=True)
class Train:
    tid: str
    number: str
    calls: tuple[Call, ...]


def _link_id(cell: Tag, key: str) -> str | None:
    for link in cell.find_all("a", href=True):
        values = parse_qs(urlsplit(link["href"]).query).get(key, [])
        if len(values) == 1 and re.fullmatch(r"[0-9]+", values[0]):
            return values[0]
    return None


def _rows(table: Tag) -> list[list[Tag]]:
    return [
        tr.find_all(["th", "td"], recursive=False)
        for tr in table.find_all("tr")
        if tr.find_parent("table") is table
    ]


def _text(cell: Tag) -> str:
    return cell.get_text(" ", strip=True)


def _table(soup: BeautifulSoup, heading: tuple[str, ...]) -> Tag:
    matches = [
        table
        for table in soup.select("table.td_center")
        if any(tuple(map(_text, row)) == heading for row in _rows(table))
    ]
    if len(matches) != 1:
        raise TimetableError("unrecognized timetable table")
    return matches[0]


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as err:
        raise TimetableError("invalid operating date") from err


def _parse_clock(cell: Tag) -> time | None:
    text = _text(cell)
    if text in _DASHES:
        return None
    if _CLOCK.fullmatch(text):
        try:
            return time.fromisoformat(text)
        except ValueError as err:
            raise TimetableError("invalid stop time") from err
    raise TimetableError("unrecognized stop time")


def _validate_dated_page(html: str, soup: BeautifulSoup, day: date) -> None:
    field = soup.select_one("input[name=eventdate]")
    limits = _DATE_RANGE.search(html)
    if (
        field is None
        or field.get("value") != day.isoformat()
        or limits is None
        or not _day(limits[1]) <= day <= _day(limits[2])
    ):
        raise TimetableError("date outside the source calendar or not confirmed")


def parse_board(html: str, sid: str, day: date) -> tuple[BoardRow, ...]:
    soup = BeautifulSoup(html, "html.parser")
    _validate_dated_page(html, soup, day)
    if not any(
        parse_qs(urlsplit(link["href"]).query).get("sid") == [sid]
        and parse_qs(urlsplit(link["href"]).query).get("eventdate") == [day.isoformat()]
        for link in soup.select('a:has(img[src="/img/lng/ukr_off.gif"])')
    ):
        raise TimetableError("station identity was not confirmed")
    table = _table(soup, _BOARD_HEADER)
    result = []
    for row in _rows(table):
        texts = tuple(map(_text, row))
        if (
            not any(texts)
            or texts == _BOARD_HEADER
            or (len(row) == 2 and texts[-1] == "Термін дії")
        ):
            continue
        if len(row) != 8 or (tid := _link_id(row[0], "tid")) is None:
            raise TimetableError("unexpected station row")
        first, last = _day(_text(row[6])), _day(_text(row[7]))
        if first > last:
            raise TimetableError("reversed validity interval")
        number_link = row[0].find("a", href=re.compile(rf"(?:[?&])tid={tid}(?:&|$)"))
        if number_link is None or not _text(number_link):
            raise TimetableError("station row is missing the train number")
        result.append(
            BoardRow(
                tid,
                _text(number_link),
                _parse_clock(row[4]),
                _parse_clock(row[5]),
                first,
                last,
                _text(row[2]),
            )
        )
    # A blank station page is not the equivalent of an explicit empty direct search.
    if not result:
        raise TimetableError("station timetable has no verifiable rows")
    return tuple(result)


def parse_direct(html: str, day: date, stations: tuple[str, str] | None = None) -> frozenset[str]:
    """Identify direct candidates only, excluding transfer tables."""
    soup = BeautifulSoup(html, "html.parser")
    _validate_dated_page(html, soup, day)
    if stations:
        links = (
            parse_qs(urlsplit(link["href"]).query)
            for link in soup.select('a:has(img[src="/img/lng/ukr_off.gif"])')
        )
        if not any(
            params.get("sid1") == [stations[0]] and params.get("sid2") == [stations[1]]
            for params in links
        ):
            raise TimetableError("station pair was not confirmed")
    table = soup.select_one("table#geo2g")
    if table is None or "Прямі потяги" not in _text(table):
        raise TimetableError("direct-search table missing")
    candidates = set()
    for row in _rows(table):
        if not row:
            continue
        tid = _link_id(row[0], "tid")
        if tid:
            if len(row) != 14 or not _link_id(row[5], "sid") or not _link_id(row[8], "sid"):
                raise TimetableError("invalid direct-search row")
            candidates.add(tid)
        elif len(row) == 14 and _text(row[0]) != "№":
            raise TimetableError("direct row is missing a trip identifier")
    explicit_empty = _EMPTY_DIRECT in _text(table)
    if bool(candidates) == explicit_empty:
        raise TimetableError("direct-search result is missing or contradictory")
    return frozenset(candidates)


def parse_train(html: str, tid: str) -> Train:
    soup = BeautifulSoup(html, "html.parser")
    link = soup.find("a", href=re.compile(rf"(?:[?&])tid={re.escape(tid)}(?:&|$)"))
    if link is None:
        raise TimetableError("train identity was not confirmed")
    table = _table(soup, _TRAIN_HEADER)
    rows = _rows(table)
    headers = [row for row in rows if len(row) == 4 and _text(row[-1]) == "Відстань"]
    if len(headers) != 1 or not _text(headers[0][2]):
        raise TimetableError("train number is missing")
    number = _text(headers[0][2]).split()[0]
    calls: list[Call] = []
    for row in rows:
        texts = tuple(map(_text, row))
        if not any(texts) or texts == _TRAIN_HEADER or row == headers[0]:
            continue
        if len(row) != 8:
            raise TimetableError("unexpected train stop row")
        sid = _link_id(row[1], "sid")
        if sid is None or not _text(row[0]).isdecimal():
            raise TimetableError("train stop is missing its identity")
        if calls and int(_text(row[0])) <= calls[-1].sequence:
            raise TimetableError("train stop sequence is not increasing")
        arrival, departure = _parse_clock(row[2]), _parse_clock(row[3])
        if arrival is not None or departure is not None:
            calls.append(Call(int(_text(row[0])), sid, arrival, departure, _text(row[1]) or None))
    if len(calls) < 2 or calls[0].departure is None or calls[-1].arrival is None:
        raise TimetableError("train stop list does not have a start and end")
    return Train(tid, number, tuple(calls))


def _offsets(train: Train) -> list[tuple[Call, int | None, int | None]]:
    result = []
    previous = None
    offset = 0
    for call in train.calls:
        offsets = []
        for clock in (call.arrival, call.departure):
            if clock is None:
                offsets.append(None)
                continue
            if previous is not None and clock < previous:
                if previous.hour < 20 or clock.hour >= 6:
                    raise TimetableError("non-monotonic stop times")
                offset += 1
            previous = clock
            offsets.append(offset)
        result.append((call, *offsets))
    return result


def _resolve(day: date, clock: time, previous: datetime | None) -> datetime:
    wall = datetime.combine(day, clock)
    candidates = {
        point.astimezone(UTC)
        for fold in (0, 1)
        if (point := wall.replace(tzinfo=KYIV, fold=fold))
        .astimezone(UTC)
        .astimezone(KYIV)
        .replace(tzinfo=None)
        == wall
    }
    options = [point for point in candidates if previous is None or point >= previous]
    if len(options) != 1:
        raise TimetableError("unknown or ambiguous local train time")
    return options[0].astimezone(KYIV)


def materialize(train: Train, row: BoardRow, anchor: str, day: date) -> Trip:
    """Align the full stop list with the actual local date at the anchor."""
    if train.number != row.number:
        raise TimetableError("train number does not agree with the station board")
    offsets = _offsets(train)
    days = {
        day - timedelta(days=arrival if departure is None else departure)
        for call, arrival, departure in offsets
        if call.sid == anchor and (call.arrival, call.departure) == (row.arrival, row.departure)
    }
    if len(days) != 1:
        raise TimetableError("station and train stop times do not agree")
    service_day = days.pop()
    if not row.valid_from <= service_day <= row.valid_until:
        raise TimetableError("trip does not fit the operating interval")
    stops = []
    previous = None
    for call, arrival_offset, departure_offset in offsets:
        times = []
        for clock, offset in ((call.arrival, arrival_offset), (call.departure, departure_offset)):
            value = (
                _resolve(service_day + timedelta(days=offset), clock, previous)
                if clock is not None and offset is not None
                else None
            )
            if value is not None:
                previous = value.astimezone(UTC)
            times.append(value)
        stops.append(StopTime(call.sid, call.sequence, *times, station_name=call.station_name))
    return Trip(
        f"uz:{service_day}:{train.tid}",
        train.tid,
        train.number,
        service_day,
        tuple(stops),
        row.valid_from,
        row.valid_until,
        row.operating_days,
    )
