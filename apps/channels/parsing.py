"""What every marketplace file parser shares, with no database access: the error a parser raises and the reader for
amounts in a cell. Parsers (``apps/channels/parsers/``) import only this, ``adapters`` (the dataclasses they return)
and ``parsers/_sheet``; they never import models or services, so parsing a file can never write anything.
``tests/test_architecture.py`` pins that."""
import re
from decimal import Decimal, InvalidOperation


class ChannelImportError(ValueError):
    pass


_THOUSANDS_DOT = re.compile(r"\d{1,3}(\.\d{3})+")
_THOUSANDS_COMMA = re.compile(r"\d{1,3}(,\d{3})+")


def parse_amount(text):
    """Rupiah from a spreadsheet cell, in either locale: "15000", "15.000", "Rp 15.000", "15000,50", "15,000",
    "1,250,000.50", "1.250.000,50", "-2.500". Empty is 0; anything else unreadable raises ``ChannelImportError``."""
    raw = str(text if text is not None else "")
    text = re.sub(r"(?i)rp|idr|\s", "", raw)
    if not text:
        return Decimal(0)
    sign = ""
    if text[0] in "+-":
        sign, text = ("-" if text[0] == "-" else ""), text[1:]
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):       # 1.250.000,50
            text = text.replace(".", "").replace(",", ".")
        else:                                       # 1,250,000.50
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", "") if _THOUSANDS_COMMA.fullmatch(text) else text.replace(",", ".")
    elif _THOUSANDS_DOT.fullmatch(text):
        text = text.replace(".", "")
    try:
        return Decimal(sign + text)
    except InvalidOperation as error:
        raise ChannelImportError(f"Nominal tidak valid: {raw.strip()}") from error
