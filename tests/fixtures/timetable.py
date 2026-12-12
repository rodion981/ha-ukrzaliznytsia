"""Artificial HTML samples for parser tests; no actual timetable data."""

DATE = "<input name=\"eventdate\" value=\"2026-12-14\"><script>minDate: '2026-12-01', maxDate: '2026-12-31'</script>"
FLAG = '<img src="/img/lng/ukr_off.gif">'
BOARD_HEADER = ("№", "", "Обіг", "Маршрут прямування", "приб.", "відпр.", "з", "по")
TRAIN_HEADER = ("№", "Пункт", "приб.", "відпр.", "стоянка", "Географія", "Δ км", "Σ км")


def row(*cells):
    return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"


def link(key, value, label):
    return f'<a href="?{key}={value}">{label}</a>'


board_rows = [
    row(
        link("tid", tid, number),
        "",
        "щоденно",
        "Умовний маршрут",
        arrival,
        departure,
        "2026-12-01",
        "2026-12-31",
    )
    for tid, number, arrival, departure in (
        ("31141", "6614", "11:00", "11:02"),
        ("30318", "6601", "13:00", "-"),
        ("25751", "6610", "15:00", "15:02"),
    )
]
board = (
    DATE
    + f'<a href="?sid=88&eventdate=2026-12-14">{FLAG}</a>'
    + '<table class="td_center">'
    + row(*BOARD_HEADER)
    + "".join(board_rows)
    + "</table>"
)


def direct_row(tid):
    cells = [""] * 14
    cells[0] = link("tid", tid, "умовний поїзд")
    cells[5] = link("sid", "88", "А")
    cells[8] = link("sid", "85", "Б")
    return row(*cells)


direct = (
    DATE
    + f'<a href="?sid1=88&sid2=85">{FLAG}</a>'
    + '<table id="geo2g">'
    + row("Прямі потяги")
    + direct_row("31141")
    + direct_row("25751")
    + "</table>"
    + '<table id="transfers">'
    + row("Пересадки")
    + direct_row("29046")
    + "</table>"
)
empty = (
    DATE
    + '<table id="geo2g">'
    + row("Прямі потяги")
    + row("Не знайдено маршрутів за вказаними параметрами")
    + "</table>"
)


def train(tid, number, calls):
    stops = "".join(
        row(str(i), link("sid", sid, f"Станція {sid}"), arrival, departure, "", "", "", "")
        for i, (sid, arrival, departure) in enumerate(calls, 1)
    )
    return (
        link("tid", tid, number)
        + '<table class="td_center">'
        + row("", "", number, "Відстань")
        + row(*TRAIN_HEADER)
        + stops
        + "</table>"
    )


FIXTURES = {
    "board-irpin": board,
    "direct-and-transfers": direct,
    "direct-empty": empty,
    "train-6614": train(
        "31141", "6614", [("88", "11:00", "11:02"), ("85", "11:30", "11:31"), ("2", "11:50", "-")]
    ),
    "train-6601": train(
        "30318", "6601", [("2", "-", "12:10"), ("85", "12:30", "12:31"), ("88", "13:00", "-")]
    ),
}
