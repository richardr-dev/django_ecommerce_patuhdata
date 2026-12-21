"""Read an uploaded CSV or Excel sheet as a list of rows keyed by lower-case header (used by the data
migration imports: products and customers)."""
import csv
import io

MAX_BYTES = 10 * 1024 * 1024


def _cell(value):
    """An Excel cell as text: whole numbers without ``.0``, dates as 31/12/2026."""
    import datetime
    if value is None:
        return ""
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.strftime("%d/%m/%Y")
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value).strip()


def read_rows(upload, *, max_rows=10000, merges=None, numbers=None):
    """Rows of ``upload`` (.csv or .xlsx) as dicts. Raises ValueError with a message for the screen.

    Pass a dict as ``merges`` to read an Excel sheet with merged cells: a cell merged over several rows (an order's
    date or buyer written once beside its items) gives its value to every row it covers, and ``merges`` receives
    ``{header: [[row index, ...], ...]}`` for each such block (indexes into the returned rows), so a caller can
    tell an amount written once for the whole block from one repeated on each row. Pass a list as ``numbers`` to
    receive each returned row's line number in the file (Excel's row number), for messages the person can find."""
    if upload.size > MAX_BYTES:
        raise ValueError("Ukuran file maksimal 10 MB.")
    name = upload.name.lower()
    if name.endswith(".xlsx"):
        sheet = _workbook(upload, read_only=merges is None).worksheets[0]
        table, spans = _sheet_table(sheet, merges is not None)
    elif name.endswith(".csv"):
        table, spans = _csv_table(upload), []
    else:
        raise ValueError("Gunakan file .csv atau .xlsx.")
    return _rows(table, spans, max_rows=max_rows, merges=merges, numbers=numbers)


def read_sheets(upload, *, max_rows=10000):
    """Every sheet of an Excel file that holds a table: ``[(title, headers, rows, merges, numbers)]``, each read as
    ``read_rows`` reads one (merged cells given to every row, ``numbers`` = Excel row numbers). An empty sheet is
    left out. A CSV is one sheet titled "". Raises ValueError when nothing could be read."""
    if upload.size > MAX_BYTES:
        raise ValueError("Ukuran file maksimal 10 MB.")
    name = upload.name.lower()
    if name.endswith(".csv"):
        merges, numbers = {}, []
        headers, rows = _rows(_csv_table(upload), [], max_rows=max_rows, merges=merges, numbers=numbers)
        return [("", headers, rows, merges, numbers)]
    if not name.endswith(".xlsx"):
        raise ValueError("Gunakan file .csv atau .xlsx.")
    found, total = [], 0
    for sheet in _workbook(upload, read_only=False).worksheets:
        table, spans = _sheet_table(sheet, True)
        merges, numbers = {}, []
        try:
            headers, rows = _rows(table, spans, max_rows=max_rows, merges=merges, numbers=numbers)
        except ValueError:
            continue                                   # an empty sheet, or titles with nothing under them
        total += len(rows)
        if total > max_rows:
            raise ValueError(f"Maksimal {max_rows:,} baris per impor.".replace(",", "."))
        found.append((sheet.title, headers, rows, merges, numbers))
    if not found:
        raise ValueError("File kosong.")
    return found


def _workbook(upload, *, read_only):
    from openpyxl import load_workbook
    upload.seek(0)
    try:
        # read_only mode does not know merged ranges, so ask for the full workbook only when they matter.
        return load_workbook(io.BytesIO(upload.read()), read_only=read_only, data_only=True)
    except Exception:  # noqa: BLE001 - any unreadable workbook is the same message
        raise ValueError("File Excel tidak dapat dibaca.") from None


def _sheet_table(sheet, with_merges):
    table = [[_cell(cell) for cell in row] for row in sheet.iter_rows(values_only=True)]
    spans = []
    if with_merges:
        for block in sheet.merged_cells.ranges:
            top, left = block.min_row - 1, block.min_col - 1
            value = table[top][left] if top < len(table) and left < len(table[top]) else ""
            for r in range(top, min(block.max_row, len(table))):
                row = table[r]
                row.extend([""] * (block.max_col - len(row)))
                for c in range(left, block.max_col):
                    row[c] = value
            if block.max_row > block.min_row:
                spans.append((top, block.max_row - 1, left, block.max_col - 1))
    return table, spans


def _csv_table(upload):
    upload.seek(0)
    text = upload.read().decode("utf-8-sig")
    try:
        dialect = csv.Sniffer().sniff(text[:2000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    return list(csv.reader(io.StringIO(text), dialect))


def _rows(table, spans, *, max_rows, merges, numbers):
    kept = [i for i, row in enumerate(table) if any(str(cell).strip() for cell in row)]
    if not kept:
        raise ValueError("File kosong.")
    head_at, kept = kept[0], kept[1:]
    headers = [str(h).strip().lower() for h in table[head_at]]
    rows = [{headers[i]: str(value).strip() for i, value in enumerate(table[r]) if i < len(headers) and headers[i]}
            for r in kept]
    if not rows:
        raise ValueError("File tidak berisi data di bawah judul kolom.")
    if len(rows) > max_rows:
        raise ValueError(f"Maksimal {max_rows:,} baris per impor.".replace(",", "."))
    if numbers is not None:
        numbers.extend(r + 1 for r in kept)
    if merges is not None:
        position = {r: n for n, r in enumerate(kept)}
        for top, bottom, left, right in spans:
            covered = [position[r] for r in range(top, bottom + 1) if r in position]
            if len(covered) < 2:
                continue
            for c in range(left, right + 1):
                if c < len(headers) and headers[c]:
                    merges.setdefault(headers[c], []).append(covered)
    return headers, rows


class RowProblems(ValueError):
    """Every row of an imported file that cannot be read, so the person fixes them all in one go (2026-12-21,
    onboarding: imports used to stop at the first bad row and name only that one). The file stays all or nothing;
    ``problems`` holds one message per row for pages that list them."""

    SHOWN = 8

    def __init__(self, problems):
        self.problems = list(problems)
        head = "; ".join(problem.rstrip(".") for problem in self.problems[:self.SHOWN])
        more = len(self.problems) - self.SHOWN
        super().__init__(f"{len(self.problems)} baris perlu diperbaiki, file belum disimpan: {head}"
                         + (f"; dan {more} baris lainnya." if more > 0 else "."))
