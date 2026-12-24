"""Exercise IAM signing and both Converse request paths offline."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from protolink import Agent, Auth, create_llm
from protolink.llms import BedrockLLM
from protolink.llms.history import ConversationHistory

HISTORY = ConversationHistory(system_prompt="Summarize")
HISTORY.add_user("Check this")
TEXT = '{"type":"final","content":"verified"}'
USAGE = {"inputTokens": 12, "outputTokens": 6, "totalTokens": 18}


def test_bedrock_uses_real_sdk_signing_without_network(monkeypatch):
    boto3 = pytest.importorskip("boto3")
    from botocore.awsrequest import AWSResponse
    from botocore.httpsession import URLLib3Session

    requests = []

    def send(self, request):
        requests.append(request)
        payload = {
            "output": {"message": {"role": "assistant", "content": [{"text": TEXT}]}},
            "usage": USAGE,
            "stopReason": "end_turn",
            "metrics": {"latencyMs": 3},
        }
        stream = SimpleNamespace(stream=lambda: [json.dumps(payload).encode()])
        return AWSResponse(request.url, 200, {"content-type": "application/json"}, stream)

    monkeypatch.setattr(URLLib3Session, "send", send)
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://unrelated.invalid")
    session = boto3.Session(aws_access_key_id="offline", aws_secret_access_key="test-key")
    llm = create_llm(
        "bedrock:demo:0", region="eu-west-1", auth=Auth.aws(session=session), model_params={"maxTokens": 50}
    )
    result = llm.call_action(HISTORY, tools={})
    assert result.action.content == "verified"
    assert result.metadata["usage"]["total_tokens"] == 18
    (request,) = requests
    assert request.url.startswith("https://bedrock-runtime.eu-west-1.amazonaws.com/")
    assert request.headers["Authorization"].startswith(b"AWS4-HMAC-SHA256 ")
    body = json.loads(request.body)
    assert body["system"] == [{"text": "Summarize"}]
    assert body["inferenceConfig"] == {"maxTokens": 50}
    assert body["messages"] == [{"role": "user", "content": [{"text": "Check this"}]}]


@pytest.mark.asyncio
async def test_bedrock_closes_stream_and_client(monkeypatch):
    pytest.importorskip("boto3")
    event_stream = Mock()
    event_stream.__iter__ = lambda self: iter(
        [
            {"contentBlockDelta": {"delta": {"text": TEXT}}},
            {"messageStop": {"stopReason": "end_turn"}},
            {"metadata": {"usage": USAGE}},
        ]
    )
    session = Mock()
    client = session.client.return_value
    client.converse_stream.return_value = {"stream": event_stream}
    llm = BedrockLLM(model="demo", auth=Auth.aws(session=session), region="eu-west-1")
    agent = Agent(name="investigator", llm=llm, verbosity=0)
    assert not session.mock_calls
    result = await llm.call_action_stream(HISTORY, tools={})
    assert result.action.content == "verified"
    assert result.metadata["usage"]["input_tokens"] == 12
    event_stream.close.assert_called_once()
    client.close.assert_called_once()
    stream = llm.call_stream(HISTORY)
    assert await anext(stream) == TEXT
    await stream.aclose()
    assert event_stream.close.call_count == client.close.call_count == 2
    client.converse.return_value = {
        "output": {"message": {"content": [{"text": TEXT}]}},
        "usage": USAGE,
        "stopReason": "stop_sequence",
    }
    assert await agent.invoke("test") == "verified"
    await llm.auth.aclose()
    session.close.assert_not_called()


def test_bedrock_contract_validation_is_local():
    with pytest.raises(ValueError, match=r"Auth\.api_key"):
        BedrockLLM(model="demo", auth=Auth.api_key("x"))
    with pytest.raises(ValueError, match="inferenceConfig"):
        BedrockLLM(model="demo", model_params={"modelId": "another"})


def test_bedrock_fingerprint_covers_the_destination():
    from protolink.core.durable import configuration_fingerprint

    def fingerprint(region):
        llm = BedrockLLM(model="demo", region=region)
        return configuration_fingerprint(Agent(name="test", llm=llm, verbosity=0))

    assert fingerprint("eu-west-1") != fingerprint("us-east-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["max_tokens", "content_filtered", "guardrail_intervened", "tool_use", None])
@pytest.mark.parametrize("stream", [False, True])
async def test_bedrock_never_dispatches_a_blocked_or_incomplete_action(reason, stream):
    pytest.importorskip("boto3")
    effects = []

    def send():
        effects.append(True)

    text = json.dumps({"type": "tool_call", "tool": "send", "args": {}})
    session = Mock()
    client = session.client.return_value
    client.converse.return_value = {
        "output": {"message": {"content": [{"text": text}]}},
        "stopReason": reason,
    }
    events = [{"contentBlockDelta": {"delta": {"text": text}}}]
    if reason is not None:
        events.append({"messageStop": {"stopReason": reason}})
    client.converse_stream.return_value = {"stream": events}
    agent = Agent(
        name="billing", llm=BedrockLLM(model="demo", auth=Auth.aws(session=session)), tools=[send], verbosity=0
    )
    if stream:
        result = await agent.start_run("send").result()
        assert result.status == "failed"
        client.converse_stream.assert_called_once()
    else:
        with pytest.raises(RuntimeError, match="Bedrock"):
            await agent.invoke("send")
        client.converse.assert_called_once()
    assert not effects
    client.close.assert_called_once()


def test_bedrock_profile_auth_failure_is_terminal_and_private(monkeypatch):
    from protolink import AuthenticationError

    boto3 = pytest.importorskip("boto3")
    from botocore.exceptions import ClientError

    factory = Mock()
    monkeypatch.setattr(boto3, "Session", factory)
    model = BedrockLLM(model="demo", auth=Auth.aws(profile="engineering"))
    factory.assert_not_called()
    client = factory.return_value.client.return_value
    client.converse.side_effect = ClientError(
        {
            "Error": {"Code": "ExpiredTokenException", "Message": "sensitive-token"},
            "ResponseMetadata": {"HTTPStatusCode": 400},
        },
        "Converse",
    )
    with pytest.raises(AuthenticationError) as error:
        model.call(HISTORY)
    assert "sensitive-token" not in str(error.value)
    factory.assert_called_once_with(profile_name="engineering")
    client.converse.assert_called_once()
    client.close.assert_called_once()
