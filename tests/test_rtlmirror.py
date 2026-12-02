import pytest
import mobile.rtlmirror as mod

CASES = [
    ("rtl_para_direction", (1,)),
    ("rtl_number_isolate", (1,)),
    ("rtl_icon_mirrorable", (1,)),
    ("rtl_scroll_map", (1,)),
    ("rtl_bidi_text", (1,)),
    ("rtl_mirror_layer", (1,)),
    ("load_rtlmirror", (1,)),
    ("build_rtlmirror", (1,)),
    ("render_rtlmirror", (1,)),
    ("validate_rtlmirror", (1,)),
    ("metrics_rtlmirror", (1,)),
    ("audit_rtlmirror", (1,)),
    ("fallback_rtlmirror", (1,)),
    ("determinism_rtlmirror", (1,)),
    ("replay_rtlmirror", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
