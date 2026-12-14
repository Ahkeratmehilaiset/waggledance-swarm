"""Legacy JSON verdicts must be unambiguous before becoming summary flags."""

import pytest

from waggledance.adapters.persistence._verifier_pass import stored_pass


@pytest.mark.parametrize("data", [
    "null", "[]", "true", "1", "{", '{"passed":1}', '{"passed":"true"}',
    '{"passed":true,"passed":false}', '{"passed":false,"passed":true}',
    '{"passed":true,"confidence":NaN}', '{"passed":true,"x":Infinity}',
])
def test_untrusted_or_ambiguous_verdict(data):
    assert stored_pass(data) == 0
    assert stored_pass('{"verifier_result":' + data + '}', case=True) == 0


def test_verdict_is_bound_to_the_correct_object():
    assert stored_pass('{"passed":true}') == 1
    assert stored_pass('{"passed":true}', case=True) == 0
    assert stored_pass('{"verifier_result":{"passed":true}}', case=True) == 1
    assert stored_pass('{"verifier_result":{"passed":true}}') == 0
