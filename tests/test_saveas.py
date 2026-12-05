import pytest
import desktop.saveas as mod

CASES = [
    ("sva_overwrite_confirm", (1,)),
    ("sva_illegal_filter", (1,)),
    ("sva_precheck_perm", (1,)),
    ("sva_auto_suffix", (1,)),
    ("sva_ext_validate", (1,)),
    ("sva_keep_input", (1,)),
    ("load_saveas", (1,)),
    ("build_saveas", (1,)),
    ("render_saveas", (1,)),
    ("validate_saveas", (1,)),
    ("metrics_saveas", (1,)),
    ("audit_saveas", (1,)),
    ("fallback_saveas", (1,)),
    ("determinism_saveas", (1,)),
    ("replay_saveas", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
