from importlib.resources import files

import pytest


@pytest.mark.parametrize("name", ["plan", "implement", "fix_ci", "fix_review", "fix_rebase"])
def test_run_prompt_has_fixed_rules(name):
    text = (files("tq") / "prompts" / f"{name}.md").read_text()
    assert "tq add --proposed" in text
    assert "max 80 characters" in text
    assert "tq note" in text
