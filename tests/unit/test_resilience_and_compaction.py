from __future__ import annotations

from pathlib import Path

from forgex.agents.base import compact_transcript
from forgex.cli.commands.config import ProviderSetupInfo, SetupAnswers, apply_setup
from forgex.config import load_config
from forgex.config.schema import AgentModelBinding, FallbackConfig, ForgexConfig, ProviderConfig
from forgex.models.base import Message, ModelRequest, ModelResponse
from forgex.models.router import ModelRouter
from forgex.schemas.error import AuthenticationError, ProviderError


class _FakeProvider:
    def __init__(self, name: str, *, error: Exception | None = None) -> None:
        self.name = name
        self.error = error
        self.calls: list[ModelRequest] = []

    async def generate(self, req: ModelRequest) -> ModelResponse:
        self.calls.append(req)
        if self.error is not None:
            raise self.error
        return ModelResponse(content="ok", model=req.model, provider=self.name)

    async def aclose(self) -> None:
        pass


def _multi_cfg(fallback: FallbackConfig | None = None) -> ForgexConfig:
    cfg = ForgexConfig()
    cfg.providers = {
        "p1": ProviderConfig(type="openai_compatible", default_model="m1"),
        "p2": ProviderConfig(type="openai_compatible", default_model="m2"),
        "p3": ProviderConfig(type="openai_compatible", default_model="m3"),
    }
    cfg.models.architect = AgentModelBinding(provider="p1", model="m1")
    cfg.models.builder = AgentModelBinding(provider="p2", model="m2")
    cfg.fallback = fallback or FallbackConfig(enabled=False, providers=["p2", "p3"], on_endpoint_error=True)
    return cfg


async def test_router_auto_failover_on_404_not_a_chat_model():
    p1 = _FakeProvider("p1", error=ProviderError("Error from p1 (404): This is not a chat model", retryable=False))
    p2 = _FakeProvider("p2")
    fakes = {"p1": p1, "p2": p2}
    router = ModelRouter(_multi_cfg(), provider_builder=lambda n, c: fakes[n])

    resp = await router.generate("architect", messages=[Message(role="user", content="hello")])
    assert resp.provider == "p2"
    assert resp.model == "m2"
    # Second call should skip dead p1 immediately via cooldown
    resp2 = await router.generate("architect", messages=[Message(role="user", content="again")])
    assert resp2.provider == "p2"
    assert len(p1.calls) == 1


async def test_router_auto_failover_on_auth_error():
    p1 = _FakeProvider("p1", error=AuthenticationError("expired_secret_key"))
    p2 = _FakeProvider("p2")
    fakes = {"p1": p1, "p2": p2}
    router = ModelRouter(_multi_cfg(), provider_builder=lambda n, c: fakes[n])

    resp = await router.generate("architect", messages=[Message(role="user", content="hi")])
    assert resp.provider == "p2"


async def test_router_auto_failover_and_cooldown_on_413_request_too_large():
    p1 = _FakeProvider("p1", error=ProviderError("Error from groq (413): Request too large for model", retryable=False))
    p2 = _FakeProvider("p2")
    fakes = {"p1": p1, "p2": p2}
    router = ModelRouter(_multi_cfg(), provider_builder=lambda n, c: fakes[n])

    resp = await router.generate("architect", messages=[Message(role="user", content="hi")])
    assert resp.provider == "p2"
    assert router._is_rate_limited("p1") is True


def test_router_candidate_pool_returns_diverse_bindings():
    cfg = _multi_cfg()
    router = ModelRouter(cfg, provider_builder=lambda n, c: _FakeProvider(n))
    pool = router.candidate_pool("architect", max_count=3)
    assert pool == [("p1", "m1"), ("p2", "m2"), ("p3", "m3")]


def test_apply_setup_auto_populates_fallback_for_multi_provider(isolated_home: Path):
    answers = SetupAnswers(
        providers=[
            ProviderSetupInfo(name="groq", type="groq", base_url="https://api.groq.com/openai/v1", api_key_env="FORGEX_GROQ_API_KEY", api_key="gsk_1"),
            ProviderSetupInfo(name="openrouter", type="openai_compatible", base_url="https://openrouter.ai/api/v1", api_key_env="FORGEX_OPENROUTER_API_KEY", api_key="sk-or-1"),
        ],
        role_bindings={
            "architect": ("groq", "llama-3.3-70b-versatile"),
            "builder": ("openrouter", "qwen/qwen3-coder"),
            "supervisor": ("groq", "llama-3.3-70b-versatile"),
            "expert_coder": ("openrouter", "qwen/qwen3-coder"),
        },
    )
    apply_setup(answers, global_dir=isolated_home / ".forgex")
    cfg = load_config()
    assert cfg.fallback.enabled is True
    assert cfg.fallback.providers == ["groq", "openrouter"]
    assert cfg.providers["groq"].default_model == "llama-3.3-70b-versatile"
    assert cfg.providers["openrouter"].default_model == "qwen/qwen3-coder"


def test_compact_transcript_shrinks_old_tool_outputs_preserving_recent():
    big_output = "HEAD_INFO " + ("x" * 2000) + " TAIL_INFO"
    messages = [
        Message(role="user", content="initial task instruction"),
        Message(role="assistant", content="", tool_calls=[{"id": "1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]),
        Message(role="tool", tool_call_id="1", name="read_file", content=big_output),
        Message(role="assistant", content="thinking"),
        Message(role="user", content='{"tool_result": "' + ("y" * 1500) + '"}'),
        Message(role="assistant", content="recent 1"),
        Message(role="user", content="recent 2"),
        Message(role="assistant", content="recent 3"),
        Message(role="user", content="recent 4"),
    ]
    compacted, saved = compact_transcript(messages, keep_recent=4, max_old_chars=360)
    assert saved > 2500
    assert compacted[0].content == "initial task instruction"
    assert "[Compacted earlier tool output" in (compacted[2].content or "")
    assert "HEAD_INFO" in (compacted[2].content or "")
    assert "TAIL_INFO" in (compacted[2].content or "")
    # Recent messages preserved verbatim
    assert compacted[-1].content == "recent 4"
