"""Parse the public UZ Vezemo suburban delay board without inferring live status."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from bs4 import BeautifulSoup, Tag

from .source_parser import KYIV, TimetableError

_MONTHS = {
    "січня": 1,
    "лютого": 2,
    "березня": 3,
    "квітня": 4,
    "травня": 5,
    "червня": 6,
    "липня": 7,
    "серпня": 8,
    "вересня": 9,
    "жовтня": 10,
    "листопада": 11,
    "грудня": 12,
}
_HEADERS = (
    "№ поїзда (дата відправлення з початкової)",
    "Сполучення",
    "Затримка",
    "Прогноз прибуття",
    "Планове прибуття",
    "Статус поїзда",
    "Надійність прогнозу",
    "Причина",
)
_DASHES = {"", "-", "–", "—"}


@dataclass(frozen=True)
class VezemoStop:
    station: str
    planned_arrival: time
    expected_arrival: time
    delay_minutes: int
    passed: bool = False


@dataclass(frozen=True)
class VezemoStopEvidence:
    station: str
    planned_arrival: time | None
    expected_arrival: time | None
    delay_minutes: int | None
    passed: bool
    terminal: bool


@dataclass(frozen=True)
class VezemoObservation:
    number: str
    service_date: date | None
    origin: str
    destination: str
    status: str
    planned_terminal: time | None = None
    expected_terminal: time | None = None
    terminal_delay: int | None = None
    stops: tuple[VezemoStop, ...] = ()
    stop_evidence: tuple[VezemoStopEvidence, ...] = ()


@dataclass(frozen=True)
class VezemoSnapshot:
    published_at: datetime
    received_at: datetime
    observations: tuple[VezemoObservation, ...]


def _text(node: Tag | None) -> str:
    return node.get_text(" ", strip=True) if node else ""


def _published(value: str, received_at: datetime) -> datetime:
    match = re.fullmatch(r"(\d{1,2})\s+([а-яіїєґ]+)\s+(\d\d:\d\d)", value.casefold())
    if not match or match[2] not in _MONTHS:
        raise TimetableError("unrecognized operational publication time")
    now = received_at.astimezone(UTC)
    local_year = received_at.astimezone(KYIV).year
    candidates = set()
    for year in (local_year - 1, local_year, local_year + 1):
        try:
            wall = datetime.combine(
                date(year, _MONTHS[match[2]], int(match[1])), time.fromisoformat(match[3])
            )
        except ValueError:
            continue
        for fold in (0, 1):
            point = wall.replace(tzinfo=KYIV, fold=fold).astimezone(UTC)
            if point.astimezone(KYIV).replace(tzinfo=None) == wall:
                candidates.add(point)
    recent = sorted(
        point for point in candidates if timedelta(0) <= now - point <= timedelta(hours=24)
    )
    if len(recent) != 1 or any(
        other != recent[0]
        and other.astimezone(KYIV).replace(tzinfo=None)
        == recent[0].astimezone(KYIV).replace(tzinfo=None)
        for other in candidates
    ):
        raise TimetableError("operational publication time is stale, future, or ambiguous")
    return recent[0].astimezone(KYIV)


def _service_date(value: str, published_at: datetime) -> date | None:
    if not value:
        return None
    match = re.fullmatch(r"(\d{1,2})\.(\d{1,2})", value)
    if not match:
        raise TimetableError("unrecognized operational service date")
    candidates = []
    for year in (published_at.year - 1, published_at.year, published_at.year + 1):
        try:
            candidate = date(year, int(match[2]), int(match[1]))
        except ValueError:
            continue
        candidates.append(candidate)
    if not candidates:
        raise TimetableError("invalid operational service date")
    distances = sorted((abs((item - published_at.date()).days), item) for item in candidates)
    if len(distances) > 1 and distances[0][0] == distances[1][0]:
        raise TimetableError("ambiguous operational service date")
    return distances[0][1]


def _clock(value: str) -> time | None:
    if value in _DASHES:
        return None
    if not re.fullmatch(r"\d\d:\d\d", value):
        raise TimetableError("invalid operational clock")
    try:
        return time.fromisoformat(value)
    except ValueError as err:
        raise TimetableError("invalid operational clock") from err


def _delay(value: str) -> int | None:
    if value in _DASHES:
        return None
    if value in {"0", "0:00"}:
        return 0
    match = re.fullmatch(r"([+−-])(\d{1,3}):(\d\d)", value)
    if not match or int(match[3]) >= 60:
        raise TimetableError("invalid operational delay")
    minutes = int(match[2]) * 60 + int(match[3])
    return minutes if match[1] == "+" else -minutes


def _stop(row: Tag) -> VezemoStopEvidence:
    cells = row.find_all("td", recursive=False)
    if len(cells) != 8 or not all(
        row.select_one(f".delay-detail__{key}") for key in ("station", "dev", "fc", "sched")
    ):
        raise TimetableError("invalid operational stop row")
    station = _text(row.select_one(".delay-detail__station"))
    if not station:
        raise TimetableError("operational stop name missing")
    delay = _delay(_text(row.select_one(".delay-detail__dev")))
    expected = _clock(_text(row.select_one(".delay-detail__fc")))
    planned = _clock(_text(row.select_one(".delay-detail__sched")))
    classes = row.get("class", [])
    return VezemoStopEvidence(
        station,
        planned,
        expected,
        delay,
        "delay-row__detail--passed" in classes,
        "delay-row__detail--last" in classes,
    )


def _positive_stop(detail: VezemoStopEvidence) -> VezemoStop | None:
    planned, expected, delay = detail.planned_arrival, detail.expected_arrival, detail.delay_minutes
    if delay is None or delay <= 0 or expected is None or planned is None:
        return None
    expected_minutes = expected.hour * 60 + expected.minute
    planned_minutes = planned.hour * 60 + planned.minute
    if (expected_minutes - planned_minutes) % 1440 != delay % 1440:
        return None
    return VezemoStop(detail.station, planned, expected, delay, detail.passed)


def parse_vezemo(html: str, received_at: datetime) -> VezemoSnapshot:
    """Parse positive cancellation or delay observations from a valid board.

    Missing rows and blank delay cells convey no operational status. The date
    displayed on the board belongs to departure at the route's first station.
    """
    if received_at.utcoffset() is None:
        raise TimetableError("operational receipt time must include a timezone")
    soup = BeautifulSoup(html, "html.parser")
    titles = soup.select(".supply-main-title")
    updates = soup.select(".supply-main-last-update")
    tables = soup.select("table.supply-table")
    if (
        len(titles) != 1
        or _text(titles[0]) != "Приміські поїзди"
        or len(updates) != 1
        or len(tables) != 1
    ):
        raise TimetableError("operational board heading or table missing")
    published = _published(_text(updates[0]), received_at)
    table = tables[0]
    if tuple(_text(node) for node in table.select("thead th")) != _HEADERS:
        raise TimetableError("unrecognized operational board columns")
    bodies = table.find_all("tbody", recursive=False)
    if len(bodies) != 1:
        raise TimetableError("operational board body missing")
    rows = bodies[0].find_all("tr", recursive=False)
    if not rows:
        raise TimetableError("empty operational board has no verified empty marker")
    observations = []
    current = None
    details = []

    def finish():
        if current is None:
            return
        number, service_day, origin, destination, status, planned, expected, delay, has_route = (
            current
        )
        if has_route and not details:
            raise TimetableError("operational route details missing")
        if status == "Скасовано" and service_day is not None:
            observations.append(
                VezemoObservation(number, service_day, origin, destination, "cancelled")
            )
        elif status == "В дорозі":
            forecasts = tuple(stop for detail in details if (stop := _positive_stop(detail)))
            if delay and planned is not None and expected is not None:
                planned_minutes = planned.hour * 60 + planned.minute
                expected_minutes = expected.hour * 60 + expected.minute
                if (expected_minutes - planned_minutes) % 1440 != delay % 1440:
                    planned = expected = delay = None
            if not delay and not forecasts:
                return
            observations.append(
                VezemoObservation(
                    number,
                    service_day,
                    origin,
                    destination,
                    "delayed",
                    planned,
                    expected,
                    delay,
                    forecasts,
                    tuple(details),
                )
            )

    for row in rows:
        classes = row.get("class", [])
        if "delay-row" in classes:
            finish()
            cells = row.find_all("td", recursive=False)
            number = _text(row.select_one(".js-delay-train-number"))
            origin = (
                _text(row.select_one(".supply-table-connections__from")).removesuffix("→").strip()
            )
            destination = _text(row.select_one(".supply-table-connections__to"))
            if (
                len(cells) != 8
                or not re.fullmatch(r"\d+(?:/\d+)?", number)
                or not origin
                or not destination
            ):
                raise TimetableError("invalid operational train row")
            current = (
                number,
                _service_date(_text(row.select_one(".supply-table-departure-date")), published),
                origin,
                destination,
                _text(cells[5]),
                _clock(_text(cells[4])),
                _clock(_text(cells[3])),
                _delay(_text(cells[2])),
                "delay-row--has-route" in classes,
            )
            details = []
        elif "delay-row__detail--stop" in classes and current is not None:
            details.append(_stop(row))
        elif "delay-row__detail--gap" in classes and current is not None and current[-1]:
            cells = row.find_all("td", recursive=False)
            if (
                "delay-row__detail" not in classes
                or len(cells) != 2
                or "delay-detail__rail" not in cells[0].get("class", [])
                or cells[1].get("colspan") != "7"
                or _text(row)
                or cells[1].find() is not None
            ):
                raise TimetableError("invalid operational route separator")
        else:
            raise TimetableError("unexpected operational board row")
    finish()
    return VezemoSnapshot(published, received_at, tuple(observations))
