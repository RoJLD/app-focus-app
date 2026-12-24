"""A small ``.xlsx`` writer for the tests, with the standard library: invented questions laid out as the reader
expects (id in A, question in B, choices in C-E, the right one filled light green), as shared or inline strings."""

from __future__ import annotations

import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

GREEN = "FFD6E3BC"
WHITE = "FFFFFFFF"

CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
{sheets}
<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>
</Types>"""
ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
STYLES = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="4"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="{GREEN}"/><bgColor indexed="64"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="{WHITE}"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="1"><border/></borders>
<cellXfs count="3"><xf fontId="0" fillId="0" borderId="0"/><xf fontId="0" fillId="2" borderId="0" applyFill="1"/>
<xf fontId="0" fillId="3" borderId="0" applyFill="1"/></cellXfs>
</styleSheet>"""
RIGHT, PLAIN = 1, 2   # the cell styles: the right choice (green), any other cell (white)


def right(text: str) -> tuple[str, int]:
    """A choice marked right."""
    return (text, RIGHT)


def make_workbook(path: Path, sheets: dict[str, list[list]], shared: bool = True) -> Path:
    """Write ``sheets`` (name -> rows; a cell is a str, a number, ``right(text)`` or None) to ``path``."""
    strings: list[str] = []
    parts = {}
    for n, (name, rows) in enumerate(sheets.items(), start=1):
        xml_rows = []
        for r, row in enumerate(rows, start=1):
            cells = []
            for c, value in enumerate(row):
                if value is None:
                    continue
                ref = f"{chr(ord('A') + c)}{r}"
                text, style = value if isinstance(value, tuple) else (value, PLAIN)
                if isinstance(text, (int, float)):
                    cells.append(f'<c r="{ref}" s="{style}"><v>{text}</v></c>')
                elif shared:
                    strings.append(text)
                    cells.append(f'<c r="{ref}" s="{style}" t="s"><v>{len(strings) - 1}</v></c>')
                else:
                    cells.append(f'<c r="{ref}" s="{style}" t="inlineStr"><is><t>{escape(text)}</t></is></c>')
            xml_rows.append(f'<row r="{r}">{"".join(cells)}</row>')
        parts[f"xl/worksheets/sheet{n}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(xml_rows)}</sheetData></worksheet>')
    names = list(sheets)
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                + "".join(f'<sheet name="{escape(nm)}" sheetId="{i}" r:id="rId{i}"/>'
                          for i, nm in enumerate(names, start=1))
                + "</sheets></workbook>")
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                      f'relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(names) + 1))
            + "</Relationships>")
    shared_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                  '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                  + "".join(f"<si><t>{escape(s)}</t></si>" for s in strings) + "</sst>")
    sheet_types = "\n".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/'
        f'vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1, len(names) + 1))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES.format(sheets=sheet_types))
        z.writestr("_rels/.rels", ROOT_RELS)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/styles.xml", STYLES)
        z.writestr("xl/sharedStrings.xml", shared_xml)
        for name, body in parts.items():
            z.writestr(name, body)
    return path


def quiz_rows(n: int = 6) -> list[list]:
    """A title, a header and ``n`` invented questions on an orchard, the right choice cycling through A, B, C."""
    rows = [["ORCHARD QUIZ"], ["Id question", "Question", "Choice A", "Choice B", "Choice C"]]
    for i in range(1, n + 1):
        choices = [f"Variety {i}-{k}" for k in "abc"]
        choices[(i - 1) % 3] = right(choices[(i - 1) % 3])
        rows.append([i, f"{i} - Which apple ripens in week {i}?", *choices])
    return rows
