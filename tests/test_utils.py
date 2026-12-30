"""Tests for shared helpers in synapse_mcp.utils."""

import pytest

from synapse_mcp.utils import validate_synapse_id


@pytest.mark.parametrize("value", ["syn1", "syn123456", "syn63663299"])
def test_given_syn_prefixed_ascii_digits_then_valid(value):
    assert validate_synapse_id(value) is True


@pytest.mark.parametrize(
    "value",
    [
        "",
        "syn",
        "123",
        "4505",
        "SYN123",
        "syn12a",
        "syn123.4",
        "syn 123",
        "syn\u00b2",  # superscript two: str.isdigit() is True
        "syn\u0663",  # Arabic-Indic three: str.isdigit() is True
    ],
)
def test_given_anything_else_then_invalid(value):
    assert validate_synapse_id(value) is False
