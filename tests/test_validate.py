import pytest

from quota_router.sensors._validate import ParseError, loads


@pytest.mark.parametrize("text", ['{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'])
def test_loads_rejects_non_json_constants(text):  # R3-4
    with pytest.raises(ParseError):
        loads(text)


def test_loads_rejects_duplicate_keys():
    with pytest.raises(ParseError, match="duplicate key"):
        loads('{"a": 1, "a": 2}')
