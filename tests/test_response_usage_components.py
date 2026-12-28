from types import SimpleNamespace

import pytest

from forge_pge.forge_runtime.usage import response_total_tokens


@pytest.mark.parametrize("total", [None, True, -1, "25"])
def test_exact_usage_components_precede_native_fallback(total):
    response = {
        "usage": {"total_tokens": total, "prompt_tokens": 18, "completion_tokens": 7},
        "prompt_eval_count": 6,
        "eval_count": 4,
    }
    assert response_total_tokens(response) == 25


def test_exact_usage_components_support_mapping_and_attributes():
    assert response_total_tokens({"usage": {"prompt_tokens": 18, "completion_tokens": 7}}) == 25
    response = SimpleNamespace(
        usage=SimpleNamespace(total_tokens=None, prompt_tokens=31, completion_tokens=0)
    )
    assert response_total_tokens(response) == 31
    assert response_total_tokens({
        "usage": {"total_tokens": 25, "prompt_tokens": 3, "completion_tokens": 1}
    }) == 25


@pytest.mark.parametrize("invalid", [True, -1, "7", None])
def test_invalid_usage_components_cannot_be_used(invalid):
    assert response_total_tokens({
        "usage": {"prompt_tokens": 18, "completion_tokens": invalid}
    }) is None
    assert response_total_tokens({
        "usage": {"prompt_tokens": invalid, "completion_tokens": 7}
    }) is None
    assert response_total_tokens({"usage": {"prompt_tokens": 18}}) is None
    assert response_total_tokens({
        "usage": {"prompt_tokens": 18}, "prompt_eval_count": 6, "eval_count": 4
    }) == 10


@pytest.mark.parametrize("invalid", [True, -1, "7"])
def test_malformed_usage_component_does_not_fall_back_to_native_fields(invalid):
    assert response_total_tokens({
        "usage": {"prompt_tokens": 18, "completion_tokens": invalid},
        "prompt_eval_count": 6,
        "eval_count": 4,
    }) is None
    assert response_total_tokens({
        "usage": {"prompt_tokens": invalid, "completion_tokens": 7},
        "prompt_eval_count": 6,
        "eval_count": 4,
    }) is None
