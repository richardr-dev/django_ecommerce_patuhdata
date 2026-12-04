"""Read a marketplace export (.xlsx or .csv) as rows of text, the same way for every parser."""
import csv
import datetime
import io

import openpyxl

from apps.channels.services import ChannelImportError


def text(value):
    """A cell as text. A whole number stays whole (an 18-digit order ID typed as a number in Excel must not
    become ``5.86865e+17``); a date keeps its datetime so ``parse_marketplace_time`` can read it."""
    if value is None:
        return ""
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def rows_of(upload):
    """Every row of the first sheet (or the CSV) as a list of cells."""
    name = (getattr(upload, "name", "") or "").lower()
    if name.endswith(".csv"):
        raw = upload.read() if hasattr(upload, "read") else upload
        try:
            content = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        except UnicodeDecodeError:
            content = raw.decode("latin-1")
        try:
            dialect = csv.Sniffer().sniff(content[:4000], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        return [[cell.strip() for cell in row] for row in csv.reader(io.StringIO(content), dialect)]
    try:
        workbook = openpyxl.load_workbook(upload, data_only=True)
    except Exception as exc:  # any unreadable workbook is the same message
        raise ChannelImportError(f"File tidak dapat dibaca sebagai Excel: {exc}") from exc
    return [[text(cell) for cell in row] for row in workbook.active.iter_rows(values_only=True)]


def get(row, index, key, default=""):
    position = index.get(key)
    if position is None or position >= len(row):
        return default
    value = row[position]
    if value is None or value == "":
        return default
    return value if isinstance(value, (datetime.datetime, datetime.date)) else str(value).strip()
