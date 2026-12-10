from __future__ import annotations

from pathlib import Path

from forgex.config import load_config
from forgex.sandbox.permissions import permission_set_for
from forgex.schemas.agent import AgentRole
from forgex.tools import ToolCall, ToolExecutor, build_tool_registry, create_context
from forgex.tools.filesystem import apply_surgical_edit, validate_syntax


def _exec(tmp_path: Path):
    ctx = create_context(workspace=tmp_path, config=load_config(), agent=AgentRole.BUILDER)
    return ToolExecutor(
        registry=build_tool_registry(),
        permissions=permission_set_for(AgentRole.BUILDER),
        context=ctx,
    )


async def test_surgical_edit_exact_and_multi_hunk(tmp_path: Path):
    ex = _exec(tmp_path)
    (tmp_path / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a + b\n",
        encoding="utf-8",
    )
    res = await ex.execute(
        ToolCall(
            name="edit_file",
            arguments={
                "path": "calc.py",
                "edits": [
                    {"target": "    return a - b", "replacement": "    return a + b"},
                    {"target": "def mul(a, b):\n    return a + b", "replacement": "def mul(a, b):\n    return a * b"},
                ],
            },
        )
    )
    assert res.ok, res.error
    text = (tmp_path / "calc.py").read_text(encoding="utf-8")
    assert "return a + b" in text and "return a * b" in text


def test_surgical_edit_whitespace_and_indentation_fuzzy():
    src = "class Svc:\n    def run(self):\n        x = 1   \n        return x\n"
    # Trailing spaces mismatch -> Stage 2
    out, strat = apply_surgical_edit(src, "        x = 1\n        return x", "        x = 2\n        return x")
    assert strat == "whitespace_normalized"
    assert "x = 2" in out

    # Indentation shifted by 4 spaces -> Stage 3 preserves 8-space indentation
    out2, strat2 = apply_surgical_edit(src, "x = 1\nreturn x", "x = 42\nreturn x * 2")
    assert strat2 == "indentation_adjusted"
    assert "        x = 42\n        return x * 2" in out2


async def test_edit_rejects_broken_python_syntax_before_writing(tmp_path: Path):
    ex = _exec(tmp_path)
    orig = "def greet():\n    return 'hello'\n"
    (tmp_path / "greet.py").write_text(orig, encoding="utf-8")

    res = await ex.execute(
        ToolCall(
            name="edit_file",
            arguments={
                "path": "greet.py",
                "target": "    return 'hello'",
                "replacement": "    return 'hello",  # unclosed string literal!
            },
        )
    )
    assert not res.ok
    assert "syntax error" in (res.error or "").lower()
    # Disk untouched!
    assert (tmp_path / "greet.py").read_text(encoding="utf-8") == orig


def test_validate_syntax_json_and_toml():
    assert validate_syntax(Path("a.json"), '{"ok": true}') is None
    assert validate_syntax(Path("a.json"), '{"ok": ') is not None
    assert validate_syntax(Path("a.toml"), '[x]\ny = 1\n') is None
    assert validate_syntax(Path("a.toml"), '[x\ny = 1\n') is not None


async def test_read_file_line_range_and_read_symbol(tmp_path: Path):
    ex = _exec(tmp_path)
    (tmp_path / "mod.py").write_text(
        "line1 = 1\n\nclass Greeter:\n    def say(self, who):\n        return f'hi {who}'\n\ndef tail():\n    return 99\n",
        encoding="utf-8",
    )

    r_range = await ex.execute(
        ToolCall(
            name="read_file",
            arguments={"path": "mod.py", "start_line": 3, "end_line": 5, "line_numbers": True},
        )
    )
    assert r_range.ok
    assert "3: class Greeter:" in r_range.output
    assert "tail" not in r_range.output

    r_sym = await ex.execute(
        ToolCall(name="read_symbol", arguments={"path": "mod.py", "symbol": "Greeter.say"})
    )
    assert r_sym.ok, r_sym.error
    assert "def say" in r_sym.output
    assert r_sym.data["start_line"] == 4
