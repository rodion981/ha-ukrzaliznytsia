"""Collect minimal official timetable evidence locally for the Irpin corridor."""

import argparse
import hashlib
import json
import re
import time
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

from bs4 import BeautifulSoup

BASE = "https://swrailway.gov.ua/timetable/eltrain/"
STATIONS = ("88", "85", "2", "1")
PAIRS = [("88", sid) for sid in STATIONS[1:]]
PAIRS += [(end, start) for start, end in PAIRS]


def ids(node, field):
    if node is None:
        return set()
    return {
        value
        for link in node.find_all("a", href=True)
        for value in parse_qs(urlsplit(link["href"]).query).get(field, [])
        if value.isdecimal()
    }


def rows(table):
    return [
        [cell.get_text(" ", strip=True) for cell in tr.find_all(["td", "th"], recursive=False)]
        for tr in table.find_all("tr")
        if tr.find_parent("table") is table
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dates", nargs="+", type=date.fromisoformat)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    evidence = {}
    irpin = set()

    def fetch(label, params, selectors):
        url = BASE + "?" + urlencode(params)
        time.sleep(0.30)
        with urlopen(url, timeout=18) as response:
            raw = response.read()
            status = response.status
        soup = BeautifulSoup(raw, "html.parser")
        tables = soup.select(selectors)
        text = "\n".join(str(table) for table in tables)
        if text:
            date_field = soup.select_one("input[name=eventdate]")
            language_link = soup.select_one('a:has(img[src="/img/lng/ukr_off.gif"])')
            date_limits = re.search(
                r"minDate: '[0-9-]+', maxDate: '[0-9-]+'", soup.get_text()
            ) or re.search(r"minDate: '[0-9-]+', maxDate: '[0-9-]+'", raw.decode())
            if date_field:
                text = str(date_field) + "\n" + text
            if language_link:
                text = str(language_link) + "\n" + text
            if date_limits:
                text += "\n<script>" + date_limits.group() + "</script>"
            (args.output / (label + ".html")).write_text(text, encoding="utf-8")
        evidence[label] = {
            "status": status,
            "url": url,
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "tables": len(tables),
        }
        return soup, evidence[label]

    for day in args.dates:
        for sid in STATIONS:
            soup, result = fetch(
                f"{day}-station-{sid}",
                {"sid": sid, "eventdate": day},
                "table.td_center",
            )
            station = soup.select_one("table.td_center")
            result["ids"] = sorted(ids(station, "tid"))
            if sid == "88":
                irpin.update(result["ids"])
        for start, end in PAIRS:
            soup, result = fetch(
                f"{day}-pair-{start}-{end}",
                {"sid1": start, "sid2": end, "eventdate": day},
                "#geo2g, table.geo3g",
            )
            direct = soup.select_one("#geo2g")
            result["direct_ids"] = sorted(ids(direct, "tid"))
            result["transfer_ids"] = sorted(
                set().union(*(ids(table, "tid") for table in soup.select("table.geo3g")))
            )
            result["empty_marker"] = bool(
                direct and "Не знайдено маршрутів за вказаними параметрами" in direct.get_text()
            )
        for rid in ("68", "69"):
            soup, result = fetch(
                f"{day}-route-{rid}",
                {"gid": 1, "rid": rid, "reverse": 0, "eventdate": day},
                "table.td_center",
            )
            result["ids"] = sorted(
                set().union(*(ids(table, "tid") for table in soup.select("table.td_center")))
            )
    for tid in sorted(irpin):
        soup, result = fetch("train-" + tid, {"tid": tid}, "table.td_center")
        table = soup.select_one("table.td_center")
        result["station_ids"] = [
            next(iter(stops))
            for row in (table.find_all("tr") if table else [])
            if (stops := ids(row, "sid")) and len(stops) == 1
        ]
        result["header"] = rows(table)[1] if table else []

    (args.output / "evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
