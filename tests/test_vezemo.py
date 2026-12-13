"""Exercise UZ Vezemo using compact synthetic examples of its public HTML."""

from datetime import UTC, date, datetime, time

import pytest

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
