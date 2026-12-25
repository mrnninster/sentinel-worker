"""Pipeline skips a 429 provider, then probes it after the cooldown."""

from __future__ import annotations

import sys
from pathlib import Path

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

import llm_circuit
from jobs.intelligence_extract import extract_intelligence


class _RateLimited(Exception):
    status_code = 429


class _Message:
    def __init__(self, content: str) -> None:
        self.content = content


class _Choice:
    def __init__(self, content: str) -> None:
        self.message = _Message(content)


class _Response:
    def __init__(self, content: str) -> None:
        self.choices = [_Choice(content)]
        self.usage = None


class _OkClient:
    class chat:
        class completions:
            @staticmethod
            def create(**kwargs):
                system = kwargs["messages"][0]["content"]
                if "Summarize ONLY" in system:
                    return _Response(
                        '{"headline":"RFP","summary":"The council will issue an RFP.","key_points":["RFP"]}'
                    )
                return _Response('{"events":[]}')


def setup_function() -> None:
    llm_circuit.reset_local()
    llm_circuit.bind_command()


def test_429_skips_primary_on_the_next_meeting(monkeypatch) -> None:
    from jobs import intelligence_extract

    calls: list[str] = []

    class _FailingClient:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    calls.append("primary")
                    raise _RateLimited("Error code: 429")

    def fake_client(*, api_key, base_url=None, timeout=90.0):
        if api_key == "primary-key":
            return _FailingClient()
        calls.append("secondary")
        return _OkClient()

    monkeypatch.setattr(intelligence_extract, "_openai_client", fake_client)
    configs = [
        {"role": "primary", "provider": "openai", "model": "gpt-6.1-terra", "api_key": "primary-key"},
        {
            "role": "secondary",
            "provider": "gemini",
            "model": "gemini-3.5-flash-lite",
            "api_key": "secondary-key",
        },
    ]
    first = extract_intelligence(
        pages=[(1, "The council will issue an RFP.")],
        title="Council",
        location_name="Austin, TX",
        meeting_name="Council",
        session_date="2026-12-21",
        llm_configs=configs,
        hybrid=False,
    )
    assert first["provider"] == "gemini"
    assert calls == ["primary", "secondary"]

    calls.clear()
    second = extract_intelligence(
        pages=[(1, "The council will issue an RFP.")],
        title="Council",
        location_name="Austin, TX",
        meeting_name="Council",
        session_date="2026-12-21",
        llm_configs=configs,
        hybrid=False,
    )
    assert second["provider"] == "gemini"
    assert calls == ["secondary"]
    assert second["llm_tried"][0]["called"] is False
    assert second["llm_tried"][0]["status_code"] == "429"


def test_both_providers_429_still_records_both_failures(monkeypatch) -> None:
    from jobs import intelligence_extract

    class _FailingClient:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    raise _RateLimited("Error code: 429")

    monkeypatch.setattr(
        intelligence_extract,
        "_openai_client",
        lambda **kwargs: _FailingClient(),
    )
    try:
        extract_intelligence(
            pages=[(1, "The council will issue an RFP.")],
            title="Council",
            location_name="Austin, TX",
            meeting_name="Council",
            session_date="2026-12-21",
            llm_configs=[
                {"role": "primary", "provider": "openai", "model": "gpt-6.1-terra", "api_key": "a"},
                {"role": "secondary", "provider": "gemini", "model": "flash", "api_key": "b"},
            ],
            hybrid=False,
        )
    except Exception as exc:
        tried = getattr(exc, "llm_tried", [])
        assert [item["provider"] for item in tried] == ["openai", "gemini"]
        assert all(item["ok"] is False for item in tried)
        assert tried[-1]["failover"] == "skipped"
    else:
        raise AssertionError("expected both providers to fail")
