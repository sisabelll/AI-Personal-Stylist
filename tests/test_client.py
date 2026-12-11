from types import SimpleNamespace

from pydantic import BaseModel

from services.client import OpenAIClient


class _V(BaseModel):
    ok: bool


def _capture(model):
    seen = {}

    def parse(**params):
        seen.update(params)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=_V(ok=True)))])

    c = OpenAIClient.__new__(OpenAIClient)
    c.client = SimpleNamespace(beta=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=parse))))
    c.structured(model=model, system="s", user="u", response_model=_V, temperature=0.7, max_tokens=2500)
    return seen


def test_reasoning_models_get_no_temperature_and_room_to_think():
    p = _capture("gpt-5.4-mini-2026-03-17")
    assert "temperature" not in p and "max_tokens" not in p
    assert p["max_completion_tokens"] >= 16000


def test_chat_models_keep_temperature_and_max_tokens():
    p = _capture("gpt-4.1-2025-04-14")
    assert p["temperature"] == 0.7 and p["max_tokens"] == 2500
