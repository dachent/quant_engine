from __future__ import annotations

from decimal import Decimal
import io
from pathlib import Path
import sys
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import attribution_reference_inputs as inputs

_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def test_turingtrader_returns_use_only_days_every_component_has() -> None:
    rows = inputs.turingtrader(
        {
            "b": {"data": [["01/02/2026", 10], ["01/05/2026", 11], ["01/06/2026", 22]]},
            "a": {"data": [["01/02/2026", 100], ["01/06/2026", 110]]},
        }
    )
    assert [row["date"] for row in rows] == ["2026-01-06"]
    assert Decimal(rows[0]["a"]) == Decimal("0.1")
    assert Decimal(rows[0]["b"]) == Decimal("1.2")


@pytest.mark.parametrize(
    "data", [[["01/02/2026", 1], ["01/02/2026", 2]], [["01/02/2026", 0]]]
)
def test_turingtrader_refuses_a_repeated_date_or_a_non_positive_level(data) -> None:
    with pytest.raises(inputs.ReferenceInputError):
        inputs.turingtrader({"a": {"data": data}})


def _workbook(rows: list[list[str]], header: str = "Stratum 3x Returns") -> bytes:
    strings = ["Week Ending Date", "SPY", header, "Net"]
    shared = "".join(f"<si><t>{text}</t></si>" for text in strings)
    top = "".join(f'<c r="{c}1" t="s"><v>{i}</v></c>' for i, c in enumerate("ABCD"))
    body = ""
    for n, row in enumerate(rows, 2):
        cells = zip("ABCD", row, strict=False)
        body += "<row>"
        body += "".join(f'<c r="{c}{n}"><v>{v}</v></c>' for c, v in cells if v)
        body += "</row>"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{_NS}">{shared}</sst>')
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{_NS}"><dimension ref="A1"/><sheetData>'
            f"<row>{top}</row>{body}</sheetData></worksheet>",
        )
    return out.getvalue()


def test_stratum_reads_every_week_and_the_excel_dates() -> None:
    rows = inputs.stratum(
        _workbook([["46031", "0.01", "0.03", "0.029"], ["46038", "0", "-1E-2", "0"]])
    )
    assert rows[0] == {
        "date": "2026-01-09",
        "stratum_3x": "0.03",
        "stratum_3x_net": "0.029",
    }
    assert (rows[1]["date"], Decimal(rows[1]["stratum_3x"])) == (
        "2026-01-16",
        Decimal("-0.01"),
    )


@pytest.mark.parametrize(
    "workbook",
    [
        _workbook([["46031", "0", "0.03", "0.02"]], header="Something else"),
        _workbook([["46031", "0", "", "0.02"]]),
        _workbook([["46038", "0", "1", "1"], ["46031", "0", "1", "1"]]),
    ],
    ids=["other-column", "gap", "disorder"],
)
def test_stratum_refuses_other_columns_gaps_and_disorder(workbook: bytes) -> None:
    with pytest.raises(inputs.ReferenceInputError):
        inputs.stratum(workbook)
