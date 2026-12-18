import pytest
from afu_protocol_adapters.claude.budget import default_trigger_ratio, trigger_ratio

@pytest.mark.parametrize("platform,large,small", [("win32",.5,.6),("darwin",.5,.6),("linux",.5,.6)])
def test_platform_boundary_and_explicit_override(monkeypatch,platform,large,small):
    monkeypatch.setattr("afu_protocol_adapters.claude.budget.sys.platform",platform)
    assert default_trigger_ratio(999999)==small
    assert default_trigger_ratio(1000000)==large
    assert default_trigger_ratio(2000000)==large
    assert trigger_ratio({},window=500000)==small
    assert trigger_ratio({"AFU_CONTEXT_CC_TRIGGER_RATIO":"0.37"},window=1000000)==.37
    assert trigger_ratio({"AFU_CONTEXT_CC_TRIGGER_RATIO":"nan"},window=1000000)==large
