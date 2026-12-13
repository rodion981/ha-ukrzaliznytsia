"""Exercise UZ Vezemo using compact synthetic examples of its public HTML."""

from datetime import UTC, date, datetime, time, timedelta

import pytest

from custom_components.ukrzaliznytsia.model import StopTime, Trip
from custom_components.ukrzaliznytsia.operations import match_observations
from custom_components.ukrzaliznytsia.source_parser import KYIV, TimetableError
from custom_components.ukrzaliznytsia.vezemo import parse_vezemo

RECEIVED = datetime(2026, 12, 12, 22, 4, tzinfo=UTC)


def board(rows, stamp="13 грудня 00:01"):
    headers = (
        "№ поїзда (дата відправлення з початкової)",
        "Сполучення",
        "Затримка",
        "Прогноз прибуття",
        "Планове прибуття",
        "Статус поїзда",
        "Надійність прогнозу",
        "Причина",
    )
    return (
        '<div class="supply-main-title">Приміські поїзди</div>'
        f'<div class="supply-main-last-update">{stamp}</div>'
        '<table class="supply-table"><thead><tr>'
        + "".join(f"<th>{heading}</th>" for heading in headers)
        + "</tr></thead><tbody>"
        + rows
        + "</tbody></table>"
    )


def train(number, status, *, date_text="", delay="", expected="—", planned="—", route=False):
    flag = " delay-row--has-route" if route else ""
    date_node = f'<div class="supply-table-departure-date">{date_text}</div>' if date_text else ""
    return (
        f'<tr class="delay-row{flag}"><td><div class="js-delay-train-number" '
        f'data-search="9999/9998 {number}">{number}</div>{date_node}</td>'
        '<td><div class="supply-table-connections__from">Коростень →</div>'
        '<div class="supply-table-connections__to">Київ-Пас.</div></td>'
        f"<td>{delay}</td><td>{expected}</td><td>{planned}</td>"
        f"<td>{status}</td><td>—</td><td>—</td></tr>"
    )


def stop(name, delay, expected, planned, *, passed=False):
    flag = " delay-row__detail--passed" if passed else ""
    return (
        f'<tr class="delay-row__detail delay-row__detail--stop{flag}"><td></td>'
        f'<td class="delay-detail__station">{name}</td>'
        f'<td class="delay-detail__dev">{delay}</td>'
        f'<td class="delay-detail__fc">{expected}</td>'
        f'<td class="delay-detail__sched">{planned}</td>'
        "<td></td><td></td><td></td></tr>"
    )


def test_dated_cancellation_and_station_forecasts_across_midnight():
    rows = train("6626", "В дорозі", delay="+3:47", expected="01:58", planned="22:11", route=True)
    rows += stop("ІРПІНЬ", "+3:47", "00:58", "21:11")
    rows += stop("СВЯТОШИН", "+3:47", "01:14", "21:27")
    rows += stop("БУЧА", "+0:01", "19:14", "19:13", passed=True)
    rows += stop("НЕВІДОМА", "—", "18:56", "18:56")
    rows += train("6452", "Скасовано", date_text="12.12", expected="22:05")
    snapshot = parse_vezemo(board(rows), RECEIVED)
    assert snapshot.received_at == RECEIVED
    assert snapshot.published_at == datetime(2026, 12, 13, 0, 1, tzinfo=KYIV)
    delayed, cancelled = snapshot.observations
    assert (delayed.number, delayed.service_date, delayed.status) == ("6626", None, "delayed")
    assert delayed.origin == "Коростень" and delayed.destination == "Київ-Пас."
    assert delayed.terminal_delay == 227 and delayed.expected_terminal == time(1, 58)
    assert [item.station for item in delayed.stops] == ["ІРПІНЬ", "СВЯТОШИН", "БУЧА"]
    assert delayed.stops[0].delay_minutes == 227 and delayed.stops[-1].passed is True
    assert (cancelled.number, cancelled.service_date, cancelled.status) == (
        "6452",
        date(2026, 12, 12),
        "cancelled",
    )


def test_missing_or_zero_delay_is_unknown_and_undated_cancellation_is_ignored():
    rows = train("1234", "В дорозі", delay="0", expected="11:00", planned="11:00")
    rows += train("6789", "Скасовано")
    assert parse_vezemo(board(rows), RECEIVED).observations == ()


def test_reject_incomplete_rows_and_unverified_empty_responses():
    with pytest.raises(TimetableError):
        parse_vezemo(board(""), RECEIVED)
    with pytest.raises(TimetableError):
        parse_vezemo(board(train("6626", "В дорозі", route=True)), RECEIVED)
    with pytest.raises(TimetableError):
        parse_vezemo(board(train("6626", "В дорозі").replace("<td>—</td>", "", 1)), RECEIVED)
    with pytest.raises(TimetableError):
        parse_vezemo(
            board(train("6626", "В дорозі")).replace("Приміські поїзди", "Регіональні поїзди"),
            RECEIVED,
        )


def test_source_layout_gap_does_not_hide_forecasts_or_cancellations():
    # Minimal reconstruction of the decorative row observed on the 09:14 board.
    gap = (
        '<tr class="delay-row__detail delay-row__detail--gap" hidden>'
        '<td class="delay-detail__rail"><span aria-hidden="true" class="delay-detail__node"></span></td>'
        '<td colspan="7"></td></tr>'
    )
    row = train("6626", "В дорозі", delay="+3:47", expected="01:58", planned="22:11", route=True)
    detail = stop("ІРПІНЬ", "+3:47", "00:58", "21:11")
    cancellation = train("6452", "Скасовано", date_text="12.12")
    ongoing, cancelled = parse_vezemo(
        board(row + gap + detail + cancellation), RECEIVED
    ).observations
    assert [reading.station for reading in ongoing.stops] == ["ІРПІНЬ"]
    assert cancelled.status == "cancelled"
    for invalid in (
        gap + row + detail,
        row + gap,
        row + gap.replace("</td></tr>", "text</td></tr>") + detail,
    ):
        with pytest.raises(TimetableError):
            parse_vezemo(board(invalid), RECEIVED)


def test_clock_boundaries_and_validation():
    row = train("6452", "Скасовано", date_text="31.12")
    snapshot = parse_vezemo(board(row, "1 січня 00:01"), datetime(2026, 12, 31, 22, 2, tzinfo=UTC))
    assert snapshot.observations[0].service_date == date(2026, 12, 31)
    with pytest.raises(TimetableError):
        parse_vezemo(board(row, "13 грудня 00:06"), RECEIVED)
    with pytest.raises(TimetableError):
        parse_vezemo(board(row, "11 грудня 00:01"), RECEIVED)
    with pytest.raises(TimetableError):
        parse_vezemo(board(row), RECEIVED.replace(tzinfo=None))
    # The repeated local wall time has two possible UTC instants.
    with pytest.raises(TimetableError):
        parse_vezemo(board(row, "25 жовтня 03:15"), datetime(2026, 10, 25, 2, 20, tzinfo=UTC))


def test_inconsistent_stop_forecast_is_not_promoted():
    row = train("6626", "В дорозі", delay="+0:10", expected="10:10", planned="10:00", route=True)
    row += stop("ІРПІНЬ", "+0:10", "10:30", "10:00")
    (observation,) = parse_vezemo(board(row), RECEIVED).observations
    assert observation.stops == ()
    assert observation.terminal_delay == 10


def test_inconsistent_terminal_forecast_is_not_promoted():
    row = train("6626", "В дорозі", delay="+0:10", expected="10:30", planned="10:00")
    assert parse_vezemo(board(row), RECEIVED).observations == ()


def test_early_stop_does_not_discard_the_board_or_confirm_on_time():
    rows = train("6626", "В дорозі", delay="+0:10", expected="10:10", planned="10:00", route=True)
    rows += stop("ІРПІНЬ", "-0:01", "08:59", "09:00", passed=True)
    rows += stop("СВЯТОШИН", "+0:10", "09:30", "09:20")
    rows += train("6452", "Скасовано", date_text="12.12")
    forecast, cancellation = parse_vezemo(board(rows), RECEIVED).observations
    assert [item.station for item in forecast.stops] == ["СВЯТОШИН"]
    assert cancellation.status == "cancelled"


@pytest.mark.parametrize(
    ("detail", "origin"),
    [
        ("full", "station"),
        ("blank", "terminal_header"),
        ("omitted", "terminal_header"),
        ("conflicting", None),
        ("passed", None),
    ],
)
def test_reconstructed_6802_from_reported_fields(detail, origin):
    """Reconstruction, not the unavailable +57-minute HTTP response."""
    rows = train("6802", "В дорозі", delay="+0:57", expected="08:46", planned="07:49", route=True)
    rows = rows.replace("Коростень", "Київ-Волинський").replace("Київ-Пас.", "Гребінка")
    rows += stop("БОРЩАГІВКА-ТЕХН.", "—", "—", "—", passed=True)
    rows += stop("СЛОБОДА–ПЕТРІВКА", "+0:57", "08:41", "07:44")
    terminal = {
        "full": ("+0:57", "08:46", "07:49"),
        "blank": ("—", "—", "—"),
        "conflicting": ("+0:56", "08:45", "07:49"),
        "passed": ("—", "—", "—"),
    }
    if detail != "omitted":
        rows += stop("ГРЕБІНКА", *terminal[detail], passed=detail == "passed").replace(
            "delay-row__detail--stop", "delay-row__detail--stop delay-row__detail--last"
        )
    received = datetime(2026, 12, 13, 8, 14, tzinfo=KYIV)
    snap = parse_vezemo(board(rows, "13 грудня 08:13"), received)
    day = received.date()
    stops = (
        StopTime("4", 1, None, received.replace(hour=4, minute=34), station_name="Київ-Волинський"),
        StopTime(
            "81", 31, received.replace(hour=7, minute=44), None, station_name="Слобода-Петрівка"
        ),
        StopTime("82", 32, received.replace(hour=7, minute=49), None, station_name="Гребінка"),
    )
    trip = Trip("uz:2026-12-13:28529", "28529", "6802", day, stops)
    tomorrow = Trip(
        "uz:2026-12-14:28529",
        "28529",
        "6802",
        day + timedelta(days=1),
        tuple(
            StopTime(
                stop.station_id,
                stop.sequence,
                stop.arrival + timedelta(days=1) if stop.arrival else None,
                stop.departure + timedelta(days=1) if stop.departure else None,
                station_name=stop.station_name,
            )
            for stop in stops
        ),
    )
    result = match_observations(
        snap,
        [trip, tomorrow],
        received.replace(minute=30, second=6),
        partial_only=frozenset({trip.instance_id}),
    )
    matches = {item.station_id: item for item in result.observations}
    assert matches["81"].expected_arrival == received.replace(minute=41)
    if origin:
        assert matches["82"].forecast_source == origin
        assert matches["82"].expected_arrival == received.replace(minute=46)
    else:
        assert "82" not in matches and result.reasons["conflicting_terminal_forecast"] == 1
    assert all(item.instance_id == trip.instance_id for item in matches.values())
    expired = match_observations(snap, [trip, tomorrow], received.replace(minute=55, second=33))
    assert not expired.observations and expired.counts["expired_forecasts"] >= 1
