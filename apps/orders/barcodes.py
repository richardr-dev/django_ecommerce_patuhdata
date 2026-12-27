"""Code 128 barcodes as inline SVG, for shipping labels. Couriers scan the tracking number in
this symbology; code set B covers every printable ASCII character a tracking number uses."""
from django.utils.html import format_html
from django.utils.safestring import mark_safe

# Bar and space widths (in modules) for symbol values 0-106; 104 is Start B, 106 is Stop.
PATTERNS = [
    "212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312", "132212",
    "221213", "221312", "231212", "112232", "122132", "122231", "113222", "123122", "123221",
    "223211", "221132", "221231", "213212", "223112", "312131", "311222", "321122", "321221",
    "312212", "322112", "322211", "212123", "212321", "232121", "111323", "131123", "131321",
    "112313", "132113", "132311", "211313", "231113", "231311", "112133", "112331", "132131",
    "113123", "113321", "133121", "313121", "211331", "231131", "213113", "213311", "213131",
    "311123", "311321", "331121", "312113", "312311", "332111", "314111", "221411", "431111",
    "111224", "111422", "121124", "121421", "141122", "141221", "112214", "112412", "122114",
    "122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111", "111242",
    "121142", "121241", "114212", "124112", "124211", "411212", "421112", "421211", "212141",
    "214121", "412121", "111143", "111341", "131141", "114113", "114311", "411113", "411311",
    "113141", "114131", "311141", "411131", "211412", "211214", "211232", "2331112",
]
START_B, START_C, CODE_C, STOP = 104, 105, 99, 106
QUIET_ZONE = 10  # modules of white on each side, so scanners find the edges


def code128_values(text):
    """Symbol values for `text`, with start, checksum and stop: code set B, or set C for a code of digits only
    (two digits per symbol), which makes an EAN barcode half as wide and so easier to scan on a small label."""
    if not text or any(not 32 <= ord(character) <= 126 for character in text):
        raise ValueError("Code 128 B encodes printable ASCII only.")
    start, data = START_B, [ord(character) - 32 for character in text]
    if len(text) >= 4 and all(character in "0123456789" for character in text):
        odd = len(text) % 2
        pairs = [int(text[index:index + 2]) for index in range(odd, len(text), 2)]
        start, data = (START_B, [ord(text[0]) - 32, CODE_C, *pairs]) if odd else (START_C, pairs)
    checksum = (start + sum(position * value for position, value in enumerate(data, 1))) % 103
    return [start, *data, checksum, STOP]


def module_count(text):
    """How many of the thinnest bars wide the printed symbol is, white edges included; 0 when it cannot be encoded."""
    try:
        values = code128_values(text)
    except ValueError:
        return 0
    return 11 * (len(values) - 1) + 13 + 2 * QUIET_ZONE


def qr_svg(text):
    """A QR code as inline SVG that scales to its box; empty for an empty text."""
    import segno
    if not text:
        return ""
    rows = [bytes(row) for row in segno.make(str(text), error="m", micro=False).matrix]
    edge, bars = 2, []
    for y, row in enumerate(rows):
        x = 0
        while x < len(row):
            run = 0
            while x + run < len(row) and row[x + run]:
                run += 1
            if run:
                bars.append(f'<rect x="{x + edge}" y="{y + edge}" width="{run}" height="1"/>')
            x += run or 1
    size = len(rows) + 2 * edge
    return format_html('<svg class="qr" viewBox="0 0 {} {}" shape-rendering="crispEdges" role="img" aria-label="Kode QR" '
        'xmlns="http://www.w3.org/2000/svg"><rect width="100%" height="100%" fill="#fff"/><g fill="#000">{}</g></svg>',
        size, size, mark_safe("".join(bars)))


def code128_svg(text, *, height=56):
    """An SVG barcode that scales to its container's width; empty for unencodable text."""
    try:
        values = code128_values(text)
    except ValueError:
        return ""
    bars, x = [], QUIET_ZONE
    for value in values:
        for index, width in enumerate(PATTERNS[value]):
            if index % 2 == 0:  # even positions are bars, odd ones spaces
                bars.append(f'<rect x="{x}" width="{width}" height="{height}"/>')
            x += int(width)
    width = x + QUIET_ZONE
    return format_html('<svg class="barcode" viewBox="0 0 {} {}" preserveAspectRatio="none" '
        'role="img" aria-label="Barcode {}" xmlns="http://www.w3.org/2000/svg">'
        '<rect width="100%" height="100%" fill="#fff"/><g fill="#000">{}</g></svg>',
        width, height, text, mark_safe("".join(bars)))
