import pytest

from quota_router.sensors._validate import ParseError, loads


@pytest.mark.parametrize("text", ['{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'])
def test_loads_rejects_non_json_constants(text):  # R3-4
    with pytest.raises(ParseError):
        loads(text)


def test_loads_rejects_duplicate_keys():
    with pytest.raises(ParseError, match="duplicate key"):
        loads('{"a": 1, "a": 2}')


@pytest.mark.parametrize(
    "raw",
    [
        b'"\\ud800"',  # top-level string
        b'{"\\udfff": 1}',  # key
        b'{"a": [1, {"b": ["x\\ud83d"]}]}',  # nested string, high surrogate without its low half
        b'{"a": "\\ude00\\ud83d"}',  # a pair in the wrong order
        b'{"a": "\xed\xa0\x80"}',  # a surrogate encoded directly as (invalid) UTF-8 bytes
    ],
)
def test_loads_rejects_unpaired_surrogates(raw):
    with pytest.raises(ParseError):
        loads(raw)


def test_loads_accepts_surrogate_pairs():
    assert loads(b'{"k\\ud83d\\ude00": ["\\ud83d\\ude00"]}') == {"k\U0001f600": ["\U0001f600"]}
