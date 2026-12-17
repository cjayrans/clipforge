"""B3: Anthropic client: request shape, retries, cost recording, spend-cap guard, stop reasons."""

from __future__ import annotations

import anthropic
import pytest
from sqlalchemy import select

from clipforge import costs
from clipforge.db import CostRow
from clipforge.rank.claude_client import ClaudeClient, RankError, nullable, strict_object
from tests.rank.anthropic_mock import FakeAnthropic, error, json_text, message, tool_use

SCHEMA = strict_object({"x": {"type": "integer"}})


def call_tool(client: ClaudeClient):
    return client.forced_tool(
        model="claude-haiku-5-5",
        system="sys",
        user="hi",
        tool_name="t",
        tool_description="d",
        input_schema=SCHEMA,
    )


def call_json(client: ClaudeClient, **kw):
    return client.json_output(model="claude-sonnet-5-5", system="sys", user="hi", schema=SCHEMA, **kw)


def test_forced_tool_request_shape_and_result(client, fake: FakeAnthropic):
    fake.add(tool_use("t", {"x": 3}))
    result = call_tool(client)
    assert result.data == {"x": 3}
    assert (result.input_tokens, result.output_tokens, result.attempts) == (1000, 200, 1)
    body = fake.requests[0]
    assert fake.paths == ["/v1/messages"]
    assert body["model"] == "claude-haiku-5-5"
    assert body["system"] == "sys"
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["tool_choice"] == {"type": "tool", "name": "t"}
    assert body["tools"][0]["strict"] is True
    assert body["tools"][0]["input_schema"]["additionalProperties"] is False
    for banned in ("temperature", "top_p", "top_k", "thinking"):
        assert banned not in body
    # anthropic 2.x sends the key as a bearer token and pins API version 2026-10-21 (no sampling params at all).
    assert fake.headers[0]["authorization"] == "Bearer sk-test-not-a-real-key"
    assert fake.headers[0]["anthropic-version"] == "2026-10-21"


def test_effort_goes_in_output_config(client, fake):
    fake.add(tool_use("t", {"x": 1}))
    client.forced_tool(
        model="claude-haiku-5-5", system="s", user="u", tool_name="t", tool_description="d",
        input_schema=SCHEMA, effort="low",
    )  # fmt: skip
    assert fake.requests[0]["output_config"] == {"effort": "low"}


def test_json_output_request_shape(client, fake):
    fake.add(json_text({"x": 5}))
    result = call_json(client, effort="low")
    assert result.data == {"x": 5}
    body = fake.requests[0]
    assert body["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}, "effort": "low"}
    assert "tool_choice" not in body  # Sonnet 5.5 rejects forced tool choice
    assert "tools" not in body
    assert "temperature" not in body


def test_costs_recorded_per_call(client, fake, session):
    fake.add(tool_use("t", {"x": 1}, input_tokens=2_000_000, output_tokens=1_000_000))
    call_tool(client)
    rows = session.scalars(select(CostRow).order_by(CostRow.id)).all()
    assert [(r.service, r.model, r.unit_kind, r.units) for r in rows] == [
        ("anthropic", "claude-haiku-5-5", "input_tokens", 2_000_000),
        ("anthropic", "claude-haiku-5-5", "output_tokens", 1_000_000),
    ]
    # example config: haiku $0.10 in / $0.50 out per MTok
    assert sum(r.usd for r in rows) == pytest.approx(0.2 + 0.5)


def test_cost_priced_by_requested_model(client, fake, session):
    fake.add(json_text({"x": 1}, model="claude-sonnet-5-5-some-snapshot", input_tokens=1_000_000, output_tokens=0))
    call_json(client)
    rows = session.scalars(select(CostRow)).all()
    assert {r.model for r in rows} == {"claude-sonnet-5-5"}
    assert sum(r.usd for r in rows) == pytest.approx(2.0)


@pytest.mark.parametrize("status", [429, 500, 529, 408])
def test_retries_then_succeeds(client, fake, session, status):
    fake.add(error(status), tool_use("t", {"x": 1}))
    result = call_tool(client)
    assert result.attempts == 2
    assert len(fake.requests) == 2
    assert len(session.scalars(select(CostRow)).all()) == 2  # only the successful call is billed


def test_gives_up_after_three_attempts(client, fake, session):
    fake.add(error(529, "overloaded_error"), error(529, "overloaded_error"), error(529, "overloaded_error"))
    with pytest.raises(anthropic.InternalServerError):
        call_tool(client)
    assert len(fake.requests) == 3
    assert session.scalars(select(CostRow)).all() == []


def test_client_errors_are_not_retried(client, fake):
    fake.add(error(400, "invalid_request_error"))
    with pytest.raises(anthropic.BadRequestError):
        call_tool(client)
    assert len(fake.requests) == 1


def test_spend_cap_blocks_before_any_request(client, fake, session):
    costs.pause(session, "test cap")
    session.commit()
    with pytest.raises(costs.SpendCapReached):
        call_tool(client)
    assert fake.requests == []


def test_month_to_date_over_cap_blocks(client, fake, session, app_config):
    costs.record(session, app_config, "anthropic", "claude-sonnet-5-5", 10_000_000, "output_tokens")  # $100
    session.commit()
    with pytest.raises(costs.SpendCapReached):
        call_json(client)
    assert fake.requests == []


def test_refusal_raises(client, fake, session):
    fake.add(
        message(
            [{"type": "text", "text": ""}],
            stop_reason="refusal",
            stop_details={"type": "refusal", "category": "cyber", "explanation": None},
        )
    )
    with pytest.raises(RankError, match="refusal"):
        call_tool(client)
    assert len(session.scalars(select(CostRow)).all()) == 2  # a refused call is still billed


def test_max_tokens_raises(client, fake):
    fake.add(json_text({"x": 1}, stop_reason="max_tokens"))
    with pytest.raises(RankError, match="max_tokens"):
        call_json(client)


def test_missing_tool_call_raises(client, fake):
    fake.add(message([{"type": "text", "text": "no tool"}], stop_reason="end_turn"))
    with pytest.raises(RankError, match="did not call"):
        call_tool(client)


def test_bad_json_raises(client, fake):
    fake.add(message([{"type": "text", "text": "{not json"}], model="claude-sonnet-5-5"))
    with pytest.raises(RankError, match="invalid JSON"):
        call_json(client)


def test_empty_text_raises(client, fake):
    fake.add(message([{"type": "thinking", "thinking": "", "signature": "s"}], model="claude-sonnet-5-5"))
    with pytest.raises(RankError, match="no text"):
        call_json(client)


@pytest.mark.parametrize("key", [None, ""])
def test_missing_key_is_a_clear_error(ledger, app_config, key):
    with pytest.raises(RankError, match="ANTHROPIC_API_KEY is not set"):
        ClaudeClient(key, ledger=ledger, app=app_config)


def test_from_settings_uses_secret(settings, ledger):
    with pytest.raises(RankError, match="not set"):
        ClaudeClient.from_settings(settings, ledger)


def test_cost_rows_survive_caller_rollback(client, fake, session, ledger):
    """COMPLIANCE #12: spend is committed at once, so a caller's rollback can't erase it."""
    fake.add(tool_use("t", {"x": 1}, input_tokens=0, output_tokens=2_000_000))
    call_tool(client)
    session.rollback()  # e.g. the pipeline's own transaction fails after ranking
    with ledger() as fresh:
        assert len(fresh.scalars(select(CostRow)).all()) == 2
        assert costs.month_to_date(fresh, client.app) == pytest.approx(1.0)


def test_schema_helpers():
    assert nullable({"type": "number"}) == {"anyOf": [{"type": "number"}, {"type": "null"}]}
    obj = strict_object({"a": {"type": "string"}, "b": {"type": "string"}}, required=["a"])
    assert obj == {
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
        "required": ["a"],
        "additionalProperties": False,
    }


NO_CREDIT = (
    "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase "
    "credits."
)


def test_out_of_credit_alerts_once_and_stops_calls_for_the_day(client, fake, ledger):
    """2026-12-09: the account's credit ran out; every call failed and each failure was its own alert (26 a night).
    Now: one alert, a flag for the day, and later calls are refused before any request."""
    from clipforge.db import EventRow, FlagRow, session_scope

    fake.add(error(400, "invalid_request_error", NO_CREDIT))
    with pytest.raises(costs.AnthropicOutOfCredit):
        call_json(client)
    with pytest.raises(costs.AnthropicOutOfCredit):
        call_tool(client)
    assert len(fake.requests) == 1  # the second call never reached the API
    with session_scope(ledger) as s:
        alerts = [e.to_state for e in s.scalars(select(EventRow).where(EventRow.entity == "alert"))]
        assert alerts == ["anthropic_no_credit"]
        assert s.get(FlagRow, costs.ANTHROPIC_NO_CREDIT_FLAG) is not None


def test_out_of_credit_flag_only_holds_for_that_day(client, fake, ledger, app_config):
    from datetime import UTC, datetime, timedelta

    from clipforge.db import FlagRow, session_scope

    with session_scope(ledger) as s:
        yesterday = datetime.now(UTC) - timedelta(days=1)
        assert costs.mark_anthropic_no_credit(s, app_config, now=yesterday)
        assert not costs.mark_anthropic_no_credit(s, app_config, now=yesterday)  # alerted once that day
        assert not costs.anthropic_no_credit_today(s, app_config)
        assert s.get(FlagRow, costs.ANTHROPIC_NO_CREDIT_FLAG) is not None
    fake.add(tool_use("t", {"x": 1}))
    assert call_tool(client).data == {"x": 1}  # a new day tries again


def test_other_bad_requests_are_not_out_of_credit(client, fake, ledger):
    from clipforge.db import EventRow, session_scope
    from clipforge.rank.claude_client import is_out_of_credit

    fake.add(error(400, "invalid_request_error", "max_tokens: too large"))
    with pytest.raises(anthropic.BadRequestError) as exc:
        call_tool(client)
    assert not is_out_of_credit(exc.value)
    with session_scope(ledger) as s:
        assert s.scalars(select(EventRow).where(EventRow.entity == "alert")).all() == []


# --- tool loop (Ask Clipforge investigates, 2026-12-17) -----------------------------------------------------------

TOOLS = [{"name": "jobs", "description": "d", "strict": True, "input_schema": strict_object({})}]


def call_loop(client: ClaudeClient, run_tool, **kw):
    return client.tool_loop(
        model="claude-sonnet-5-5", system="sys", messages=[{"role": "user", "content": "why?"}], tools=TOOLS,
        run_tool=run_tool, schema=SCHEMA, service="assistant", **kw,
    )  # fmt: skip


def test_tool_loop_runs_tools_and_feeds_results_back(client, fake):
    fake.add(tool_use("jobs", {}, model="claude-sonnet-5-5"), json_text({"x": 3}))
    seen: list[tuple[str, dict]] = []

    def run(name, args):
        seen.append((name, args))
        return "nightly_pipeline: FAILED"

    result = call_loop(client, run)
    assert result.data == {"x": 3}
    assert result.extra["tool_calls"] == ["jobs"]
    assert seen == [("jobs", {})]
    first, second = fake.requests
    assert first["tool_choice"] == {"type": "auto"}
    assert first["output_config"]["format"]["type"] == "json_schema"  # tools and structured output together
    assistant_turn, results = second["messages"][1], second["messages"][2]
    assert assistant_turn["role"] == "assistant"
    assert assistant_turn["content"][0]["type"] == "tool_use"  # the assistant's content goes back unchanged
    assert results["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_test", "content": "nightly_pipeline: FAILED", "is_error": False}
    ]
    with session_scope_rows(client) as rows:
        assert {r.service for r in rows} == {"assistant"}
        assert len(rows) == 4  # two calls, input + output each


def test_tool_loop_reports_tool_errors_and_stops_at_the_round_limit(client, fake):
    fake.add(tool_use("jobs", {}, model="claude-sonnet-5-5"), json_text({"x": 1}))

    def boom(_name, _args):
        raise ValueError("no file")

    result = call_loop(client, boom, max_rounds=1)
    assert result.data == {"x": 1}
    second = fake.requests[1]
    err = second["messages"][2]["content"][0]
    assert err["is_error"] is True
    assert "no file" in err["content"]
    assert second["tool_choice"] == {"type": "none"}  # last round: answer now
    assert len(fake.requests) == 2


def session_scope_rows(client: ClaudeClient):
    from contextlib import contextmanager

    from clipforge.db import session_scope

    @contextmanager
    def rows():
        with session_scope(client.ledger) as s:
            yield list(s.scalars(select(CostRow)))

    return rows()
