# Expose the map parser and PNG decoder used by KAG province hit testing.

init -5 python:
    from rpkrkr.utils.ma import parse_ma, decode_ma, MaTable
    from rpkrkr.utils.png import decode_png, png_size
