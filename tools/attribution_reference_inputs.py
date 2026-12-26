"""Extract the provider model series the attribution return source reads.

``portfolio_attribution_returns`` reads CSV columns only. Four providers publish their
model another way, so each extraction here writes one CSV of daily (QSI: weekly) returns
from the provider's own file, and nothing is filled or carried:

* ``tt``: TuringTrader performance charts, one return column per component, on the days
  every component has a value; ``value_columns`` then gives the equal-weight composite.
* ``qsi``: the Stratum 3x weekly returns in the subscriber workbook
  ``stratum_data_combined.xlsx`` (gross and net of the provider's stated costs).
* ``robuxio``: the published High Vol cumulative track record.
* ``eu``: the designer-model path in USD through the governed EUR/USD generation.
"""

from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
import io
import json
from pathlib import Path
import re
from typing import Any
from xml.etree import ElementTree
import zipfile

import portfolio_provider_track_record as track_record
import portfolio_provider_track_record_union as union

QSI_MEMBER = "Quanta 72 Paid Sub Files/Weekly_File_Drops/stratum_data_combined.xlsx"
QSI_COLUMNS = {"A": "date", "C": "stratum_3x", "D": "stratum_3x_net"}
QSI_HEADERS = {"A": "Week Ending Date", "C": "Stratum 3x Returns"}
_XLSX = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


class ReferenceInputError(ValueError):
    """A provider file does not have the shape this extraction reads."""


def _csv_text(rows: list[dict[str, str]]) -> str:
    if not rows:
        raise ReferenceInputError("the provider file holds no returns")
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def turingtrader(charts: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    levels = {}
    for slug, chart in charts.items():
        points = {
            datetime.strptime(row[0], "%m/%d/%Y").date(): Decimal(str(row[1]))
            for row in chart["data"]
        }
        if len(points) != len(chart["data"]) or min(points.values()) <= 0:
            raise ReferenceInputError(f"{slug}: repeated date or non-positive level")
        levels[slug] = points
    days = sorted(set.intersection(*(set(points) for points in levels.values())))
    return [
        {
            "date": day.isoformat(),
            **{
                slug: str(points[day] / points[previous] - 1)
                for slug, points in sorted(levels.items())
            },
        }
        for previous, day in zip(days, days[1:], strict=False)
    ]


def stratum(workbook: bytes) -> list[dict[str, str]]:
    """Read the sheet XML: the provider's file declares a one-cell sheet dimension."""

    with zipfile.ZipFile(io.BytesIO(workbook)) as archive:
        shared = [
            "".join(node.text or "" for node in item.iter(f"{_XLSX}t"))
            for item in ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
        ]
        sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    table = []
    for row in sheet.iter(f"{_XLSX}row"):
        cells = {}
        for cell in row.iter(f"{_XLSX}c"):
            value = cell.findtext(f"{_XLSX}v")
            if value is not None:
                column = re.sub(r"\d+$", "", cell.get("r", ""))
                cells[column] = shared[int(value)] if cell.get("t") == "s" else value
        if cells:
            table.append(cells)
    if not table or any(table[0].get(c) != name for c, name in QSI_HEADERS.items()):
        raise ReferenceInputError("the Stratum weekly file has other columns")
    rows = []
    for cells in table[1:]:
        if not all(cells.get(column) for column in QSI_COLUMNS):
            raise ReferenceInputError(f"incomplete Stratum week: {cells}")
        # Excel serial day 1 is 1900-01-01 with the 1900 leap-year error
        day = date(1899, 12, 30) + timedelta(days=int(Decimal(cells["A"])))
        rows.append(
            {"date": day.isoformat()}
            | {
                name: str(Decimal(cells[column]))
                for column, name in QSI_COLUMNS.items()
                if column != "A"
            }
        )
    days = [row["date"] for row in rows]
    if days != sorted(set(days)):
        raise ReferenceInputError("Stratum weeks are not strictly ordered")
    return rows


def robuxio(report: dict[str, Any]) -> list[dict[str, str]]:
    return track_record.report_series(report)[0]


def eu_model(returns: Path, fx_root: Path) -> str:
    rows = [
        row
        for row in csv.DictReader(io.StringIO(returns.read_text(encoding="utf-8")))
        if row["evidence_layer"] == "PROVIDER_MODEL_LIVE"
    ]
    first = date.fromisoformat(rows[0]["date"])
    # the first live return is measured from the last close before it
    opening = first - timedelta(days=3 if first.weekday() == 0 else 1)
    return union.convert_returns("eu", rows, opening, "EUR", fx_root)[0].decode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tt-charts", type=Path, required=True)
    parser.add_argument("--qsi-archive", type=Path, required=True)
    parser.add_argument("--robuxio-report", type=Path, required=True)
    parser.add_argument("--eu-returns", type=Path, required=True)
    parser.add_argument("--eu-fx-generation", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    suffix = "__performance-chart.json"
    charts = {
        path.name.removesuffix(suffix): json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(args.tt_charts.glob(f"*{suffix}"))
    }
    if not charts:
        raise ReferenceInputError(f"no TuringTrader charts in {args.tt_charts}")
    with zipfile.ZipFile(args.qsi_archive) as archive:
        workbook = archive.read(QSI_MEMBER)
    outputs = {
        "tt-components.csv": _csv_text(turingtrader(charts)),
        "qsi-stratum-weekly.csv": _csv_text(stratum(workbook)),
        "robuxio-high-vol.csv": _csv_text(
            robuxio(json.loads(args.robuxio_report.read_text(encoding="utf-8")))
        ),
        "eu-model-usd.csv": eu_model(args.eu_returns, args.eu_fx_generation),
    }
    args.output_dir.mkdir(parents=True)
    for name, text in outputs.items():
        (args.output_dir / name).write_text(text, encoding="utf-8", newline="")
    print(json.dumps({name: text.count("\n") - 1 for name, text in outputs.items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
