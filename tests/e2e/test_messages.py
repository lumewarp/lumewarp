"""Anthropic Messages through the real gateway: vLLM passthrough and OpenAI translation.

The control plane, the gateway and the mock upstream are real processes. One upstream is
`vllm` (the mock's native `/v1/messages`), one is `openai` (the mock's chat endpoint, which
the gateway translates to and from); the client always speaks Anthropic Messages with an
`x-api-key`.
"""

import json

import httpx
from stack import wait_for

ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_BETA = "prompt-caching-2024-07-31"
PASSTHROUGH = "messages-passthrough"
TRANSLATE = "messages-translate"


def _upstream(stack, name, kind):
    return stack.ok(
        "POST",
        "/upstreams",
        json={
            "name": name,
            "kind": kind,
            "base_url": f"http://127.0.0.1:{stack.mock_port}/v1",
        },
    )


def _model(stack, name, upstream_id):
    return stack.create_model(
        {
            "name": name,
            "upstream_id": upstream_id,
            "upstream_model": "mock",
            "model_type": "llm",
        }
    )


def _body(model, *, stream=False, content="hi"):
    body = {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": content}],
    }
    if stream:
        body["stream"] = True
    return body


def _post(client, gw, key, model, *, stream=False, scenario=None, body=None):
    headers = {
        "x-api-key": key,
        "anthropic-version": ANTHROPIC_VERSION,
        "anthropic-beta": ANTHROPIC_BETA,
    }
    if scenario is not None:
        headers["x-mock-scenario"] = scenario
    return client.post(
        gw.url("/v1/messages?beta=true"),
        json=_body(model, stream=stream) if body is None else body,
        headers=headers,
    )


def _events(response):
    """The named Anthropic SSE frames of one completed stream."""
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    events = []
    for block in response.text.split("\n\n"):
        name = data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line.removeprefix("event: ")
            elif line.startswith("data: "):
                data = line.removeprefix("data: ")
        if data is not None:
            events.append((name, json.loads(data)))
    return events


def _names(events):
    return [name for name, _ in events]


def _payload(events, event):
    return [value for name, value in events if name == event]


def test_messages_passthrough_translate_errors_and_usage(stack):
    seeded = stack.seed()
    vllm = _upstream(stack, "mock-vllm", "vllm")
    openai = _upstream(stack, "mock-openai", "openai")
    _model(stack, PASSTHROUGH, vllm["id"])
    _model(stack, TRANSLATE, openai["id"])

    gw = stack.start_gateway()
    key = seeded.a.secret
    bearer = {"authorization": f"Bearer {key}"}
    with httpx.Client(timeout=20) as models_client:

        def listed():
            response = models_client.get(gw.url("/v1/models"), headers=bearer)
            if response.status_code != 200:
                return False
            ids = {model["id"] for model in response.json()["data"]}
            return {PASSTHROUGH, TRANSLATE} <= ids

        wait_for(listed, 15, "the Messages models in /v1/models")

    with httpx.Client(timeout=20) as client:
        calls = 0

        # Passthrough: the vLLM upstream's own Messages body and SSE events.
        response = _post(client, gw, key, PASSTHROUGH)
        assert response.status_code == 200, response.text
        message = response.json()
        assert message["type"] == "message" and message["model"] == PASSTHROUGH
        assert message["content"][0] == {"type": "text", "text": "Hello from mock."}
        assert message["stop_reason"] == "end_turn"
        assert message["usage"]["input_tokens"] > 0
        assert message["usage"]["output_tokens"] > 0
        calls += 1

        response = _post(client, gw, key, PASSTHROUGH, stream=True)
        events = _events(response)
        names = _names(events)
        assert names[0] == "message_start" and names[-1] == "message_stop"
        assert "message_delta" in names and "content_block_stop" in names
        start = _payload(events, "message_start")[0]["message"]
        assert start["model"] == PASSTHROUGH
        delta = _payload(events, "message_delta")[-1]
        assert delta["delta"]["stop_reason"] == "end_turn"
        assert delta["usage"]["output_tokens"] > 0
        calls += 1

        # Translation, non-stream: text, tool use and thinking.
        response = _post(client, gw, key, TRANSLATE)
        assert response.status_code == 200, response.text
        message = response.json()
        assert message["model"] == TRANSLATE
        assert message["content"] == [{"type": "text", "text": "Hello from mock."}]
        assert message["stop_reason"] == "end_turn"
        assert message["usage"]["input_tokens"] > 0
        calls += 1

        response = _post(client, gw, key, TRANSLATE, scenario="tool_calls")
        assert response.status_code == 200, response.text
        message = response.json()
        assert message["stop_reason"] == "tool_use"
        tool = message["content"][0]
        assert tool["type"] == "tool_use"
        assert tool["name"] == "get_weather"
        assert tool["input"] == {"location": "Paris"}
        calls += 1

        response = _post(client, gw, key, TRANSLATE, scenario="reasoning")
        assert response.status_code == 200, response.text
        content = response.json()["content"]
        assert [block["type"] for block in content] == ["thinking", "text"]
        assert content[0]["thinking"] == "Let me check the weather first."
        assert "signature" in content[0]
        calls += 1

        # Translation, stream: the chat SSE is transcoded to named Anthropic events.
        response = _post(client, gw, key, TRANSLATE, stream=True)
        events = _events(response)
        names = _names(events)
        assert names[0] == "message_start" and names[-1] == "message_stop"
        assert names.count("content_block_start") == names.count("content_block_stop")
        assert _payload(events, "message_start")[0]["message"]["model"] == TRANSLATE
        assert (
            _payload(events, "message_delta")[-1]["delta"]["stop_reason"] == "end_turn"
        )
        calls += 1

        response = _post(client, gw, key, TRANSLATE, stream=True, scenario="tool_calls")
        events = _events(response)
        names = _names(events)
        assert names[0] == "message_start" and names[-1] == "message_stop"
        starts = _payload(events, "content_block_start")
        assert starts and starts[0]["content_block"]["type"] == "tool_use"
        partial = "".join(
            event["delta"]["partial_json"]
            for event in _payload(events, "content_block_delta")
            if event["delta"]["type"] == "input_json_delta"
        )
        assert json.loads(partial) == {"location": "Paris"}
        assert (
            _payload(events, "message_delta")[-1]["delta"]["stop_reason"] == "tool_use"
        )
        calls += 1

        response = _post(client, gw, key, TRANSLATE, stream=True, scenario="reasoning")
        events = _events(response)
        names = _names(events)
        assert names[0] == "message_start" and names[-1] == "message_stop"
        deltas = [delta["delta"] for delta in _payload(events, "content_block_delta")]
        assert any(delta["type"] == "thinking_delta" for delta in deltas)
        assert any(delta["type"] == "signature_delta" for delta in deltas)
        calls += 1

        # A body the translator cannot express as chat is a 400 Anthropic error.
        untranslatable = _body(TRANSLATE)
        untranslatable["messages"] = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "text",
                            "media_type": "text/plain",
                            "data": "x",
                        },
                    }
                ],
            }
        ]
        response = _post(client, gw, key, TRANSLATE, body=untranslatable)
        assert response.status_code == 400, response.text
        error = response.json()
        assert error["type"] == "error"
        assert error["error"]["type"] == "invalid_request_error"
        assert "document" in error["error"]["message"]

        # count_tokens is not served; Claude Code falls back to its own estimate.
        response = client.post(
            gw.url("/v1/messages/count_tokens"),
            json=_body(TRANSLATE),
            headers={"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION},
        )
        assert response.status_code == 404, response.text
        assert response.json()["error"]["type"] == "not_found_error"

    def messages_usage():
        items = stack.ok(
            "GET",
            "/usage",
            params={"team_id": seeded.team_id, "group_by": "endpoint,model_type"},
        )["items"]
        return items if any(item["endpoint"] == "messages" for item in items) else None

    items = wait_for(messages_usage, 20, "messages usage in /usage")
    assert len(items) == 1, items
    item = items[0]
    assert (item["endpoint"], item["model_type"]) == ("messages", "llm")
    assert item["requests"] == calls == 8
    assert item["prompt_tokens"] > 0 and item["completion_tokens"] > 0
