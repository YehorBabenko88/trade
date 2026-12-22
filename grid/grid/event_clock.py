def validate_event_milliseconds(value):
    """Keep the legacy integer-ms forms without truncating fractional input."""
    if type(value) not in (int,float,str) or (type(value) is float and not value.is_integer()):
        raise ValueError("invalid micro-event timestamp")
    try:
        milliseconds=int(value)
    except (ValueError,TypeError,OverflowError):
        raise ValueError("invalid micro-event timestamp") from None
    if not 0<=milliseconds<=253402300799999:
        raise ValueError("invalid micro-event timestamp")
    return milliseconds
