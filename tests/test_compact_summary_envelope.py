import pytest
from afu_context_compact.cc_prompt import format_cc_compact_summary


def test_inline_summary_template_is_data():
    text = '<summary>\nRetain BLUEBIRD42.\nCurrent task: Return a <summary>...</summary> block.\n</summary>'
    assert format_cc_compact_summary(text) == 'Summary:\nRetain BLUEBIRD42.\nCurrent task: Return a <summary>...</summary> block.'


@pytest.mark.parametrize('text', [
    '<summary>Unfinished',
    '<summary>\n<summary>nested</summary>\n</summary>',
    '<summary>text with unmatched <summary> tag</summary>',
    '<summary>text with unmatched </summary> tag</summary>',
    '<summary>text <analysis>private drafting</analysis></summary>',
])
def test_invalid_envelopes_still_rejected(text):
    with pytest.raises(ValueError):
        format_cc_compact_summary(text)
