import pytest
import desktop.imeanchor as mod

CASES = [
    ("ime_caret_rect", (1,)),
    ("ime_top_window", (1,)),
    ("ime_anchor_recalc", (1,)),
    ("ime_active_screen", (1,)),
    ("ime_follow_throttle", (1,)),
    ("ime_click_hit", (1,)),
    ("load_imeanchor", (1,)),
    ("build_imeanchor", (1,)),
    ("render_imeanchor", (1,)),
    ("validate_imeanchor", (1,)),
    ("metrics_imeanchor", (1,)),
    ("audit_imeanchor", (1,)),
    ("fallback_imeanchor", (1,)),
    ("determinism_imeanchor", (1,)),
    ("replay_imeanchor", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
