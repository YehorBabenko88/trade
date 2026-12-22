"""Binary websocket JSON uses strict UTF-8, not encoding autodetection."""
import pytest
from market_data.public_trades import decode_frame, MAX_FRAME_BYTES


@pytest.mark.parametrize('encoding', [
    'utf-16-le', 'utf-16-be', 'utf-32-le', 'utf-32-be',
    'utf-16', 'utf-32', 'utf-8-sig',
])
def test_alternate_encoding_or_bom_refused(encoding):
    raw = '{"op":"subscribe","success":true}'.encode(encoding)
    with pytest.raises(ValueError, match='invalid public trade JSON'):
        decode_frame(raw)


@pytest.mark.parametrize('binary', [False, True])
def test_utf8_exact_byte_count(binary):
    text = '{"message":"\u00e4\u20ac"}'
    raw = text.encode('utf-8') if binary else text
    assert decode_frame(raw) == ({'message': '\u00e4\u20ac'}, len(text.encode('utf-8')))


@pytest.mark.parametrize('raw', [b'{"x":"\xff"}', b'{"x":1,"x":2}', b'{"x":NaN}'])
def test_existing_invalid_json_refusals(raw):
    with pytest.raises(ValueError, match='invalid public trade JSON'):
        decode_frame(raw)


def test_multibyte_frame_size_bound():
    text = '{"x":"' + '\u00e4' * (MAX_FRAME_BYTES // 2) + '"}'
    with pytest.raises(ValueError, match='byte limit'):
        decode_frame(text)
