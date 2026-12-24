"""Exercise identities through real adapter entry points without external services."""

import asyncio
import base64
import io
import json
import pickle
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from protolink import Agent, Auth, AuthenticationError, RoutedLLM, create_llm, current_request_context, request_context
from protolink.llms import OpenAICompatibleLLM
from protolink.llms.history import ConversationHistory
from protolink.security import credentials

HISTORY = ConversationHistory()
HISTORY.add_user("Check the invoice")
AZURE = "https://demo.openai.azure.com/openai/v1/"
GATEWAY = "https://gateway.example/v1"


def capture(monkeypatch, status=200):
    requests = []

    def send(self, request, timeout):
        requests.append(dict(request.header_items()))
        if status != 200:
            raise urllib.error.HTTPError(
                request.full_url, status, "sensitive-token", {}, io.BytesIO(b"sensitive-token")
            )
        text = json.dumps({"type": "final", "content": "paid"})
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": text}}]}).encode())

    monkeypatch.setattr(OpenAICompatibleLLM, "_open", send)
    return requests


@pytest.mark.parametrize(
    ("auth", "expected"),
    [
        (Auth.api_key("sensitive-token"), {"Authorization": "Bearer sensitive-token"}),
        (Auth.bearer(lambda: "sensitive-token"), {"Authorization": "Bearer sensitive-token"}),
        (
            Auth.basic("team", "sensitive-token"),
            {"Authorization": "Basic " + base64.b64encode(b"team:sensitive-token").decode()},
        ),
        (Auth.headers({"X-Gateway": "sensitive-token"}), {"X-gateway": "sensitive-token"}),
        (Auth.headers(lambda: {"X-Project": "sensitive-token"}), {"X-project": "sensitive-token"}),
    ],
)
def test_direct_and_factory_resolve_per_request(monkeypatch, auth, expected):
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "wrong")
    requests = capture(monkeypatch)
    for model in (
        OpenAICompatibleLLM(model="demo", auth=auth, base_url=GATEWAY),
        create_llm("openai-compatible:demo", auth=auth, base_url=GATEWAY),
    ):
        assert model.auth is auth
        assert model.call_action(HISTORY, tools={}).action.content == "paid"
        assert expected.items() <= requests[-1].items()
        assert "wrong" not in str(requests)
        assert "sensitive-token" not in repr(model.headers)
    assert len(requests) == 2


def test_lazy_identity_and_serialization(monkeypatch):
    calls = []

    def source():
        calls.append(True)
        return "sensitive-token"

    identity = Auth.bearer(source)
    model = OpenAICompatibleLLM(auth=identity, base_url=GATEWAY)
    agent = Agent(name="test", llm=model, verbosity=0)
    Agent(name="route", llm=RoutedLLM({"primary": model}), verbosity=0)
    assert agent.card.capabilities.has_llm
    config = agent.to_dict()
    assert config["llm"]["auth"] == {"kind": "bearer", "reconnect_required": True}
    assert "sensitive-token" not in json.dumps(config) + repr(identity) + agent.to_yaml_string()
    with pytest.raises(TypeError, match="pickling"):
        pickle.dumps(identity)
    with pytest.raises(ValueError, match="Reconnect"):
        Agent.from_dict(config)
    restored = Agent.from_dict(config, llm=model)
    restored_factory = Agent.from_dict(config, llm_factory=lambda: model)
    assert not calls
    capture(monkeypatch)
    assert restored.sync.invoke("status") == "paid"
    assert restored_factory.sync.invoke("status") == "paid"
    assert calls == [True, True]


@pytest.mark.asyncio
async def test_auth_check_reads_rotated_environment_and_closes(monkeypatch):
    calls = capture(monkeypatch)
    auth = Auth.api_key(env="TEAM_TOKEN")
    model = OpenAICompatibleLLM(auth=auth)
    monkeypatch.delenv("TEAM_TOKEN", raising=False)
    assert not (await auth.check()).authenticated
    async with auth:
        for value in ["old", "new"]:
            monkeypatch.setenv("TEAM_TOKEN", value)
            assert (await auth.check()).authenticated
            model.call(HISTORY)
    assert [r["Authorization"] for r in calls] == ["Bearer old", "Bearer new"]
    with pytest.raises(AuthenticationError, match="closed"):
        model.call(HISTORY)


@pytest.mark.asyncio
async def test_concurrent_async_callbacks_use_private_request_context(monkeypatch):
    async def token():
        await asyncio.sleep(0)
        return current_request_context()["token"]

    requests = capture(monkeypatch)
    model = OpenAICompatibleLLM(auth=Auth.bearer(token), base_url=GATEWAY)
    agent = Agent(name="test", llm=model, verbosity=0)

    async def run(tenant):
        with request_context({"token": tenant}):
            assert await agent.invoke("test", session_id=tenant) == "paid"

    await asyncio.gather(run("alpha"), run("beta"))
    assert sorted(req["Authorization"] for req in requests) == ["Bearer alpha", "Bearer beta"]
    assert "Authorization" not in model.headers
    with pytest.raises(AuthenticationError, match="worker"):
        model.call(HISTORY)


@pytest.mark.parametrize("status", [401, 403])
def test_rejection_is_sanitized_and_never_replayed(monkeypatch, status):
    requests = capture(monkeypatch, status)
    model = OpenAICompatibleLLM(auth=Auth.bearer("sensitive-token"), base_url=GATEWAY)
    with pytest.raises(AuthenticationError, match=str(status)) as error:
        model.call(HISTORY)
    assert "sensitive-token" not in str(error.value)
    assert len(requests) == 1


def test_callback_exception_never_reaches_run_report_or_retry(monkeypatch, caplog):
    def bad():
        raise ValueError("sensitive-token 500")

    requests = capture(monkeypatch)
    model = OpenAICompatibleLLM(auth=Auth.bearer(bad))
    agent = Agent(name="test", llm=model, verbosity=0)
    with pytest.raises(RuntimeError) as error:
        agent.sync.invoke("test")
    assert isinstance(error.value.__cause__, AuthenticationError)
    assert not requests
    assert "sensitive-token" not in str(error.value) + caplog.text


@pytest.mark.parametrize(
    "options",
    [
        {"api_key": "key", "auth": Auth.bearer("value")},
        {"headers": {"aUtHoRiZaTiOn": "x"}, "auth": Auth.bearer("value")},
        {"auth": Auth.aws()},
        {"auth": Auth.bearer("demo"), "model_params": {"extra_headers": {"AUTHORIZATION": "other"}}},
        {"auth": Auth.azure(), "base_url": "https://demo.openai.azure.com.invalid/openai/v1"},
        {"auth": Auth.azure(), "base_url": "https://demo.openai.azure.com/openai/v1/?key=abc"},
        {"auth": Auth.azure(), "base_url": "https://demo.openai.azure.com@attacker.example/openai/v1/"},
        {"auth": Auth.azure(), "base_url": "https://demo.openai.azure.com/other"},
        {"auth": Auth.headers({"X-Key": "x"}), "base_url": "http://gateway.example/v1"},
    ],
)
def test_reject_ambiguous_auth_before_dispatch(options):
    with pytest.raises(ValueError):
        OpenAICompatibleLLM(**options)


def test_refuse_endpoint_changes_before_source_resolution():
    model = OpenAICompatibleLLM(auth=Auth.bearer(lambda: pytest.fail("must not resolve")), base_url=GATEWAY)
    model.base_url = "https://elsewhere.example"
    with pytest.raises(ValueError, match="endpoint"):
        model.call(HISTORY)


@pytest.mark.parametrize(
    "bad",
    [
        lambda: Auth.api_key(),
        lambda: Auth.api_key("token", env="API_KEY"),
        lambda: Auth.basic("user:admin", "pass"),
        lambda: Auth.bearer("token\r\nheader"),
        lambda: Auth.headers({"host": "foo"}),
        lambda: Auth.headers({"X-Token": "a", "x-token": "b"}),
        lambda: Auth.azure(credential=object(), managed_identity_client_id="other"),
        lambda: Auth.aws(session=object(), profile="other"),
        lambda: Auth.oauth2(token_url="http://insecure/token", client_id="x", client_secret="x"),
    ],
)
def test_invalid_credentials(bad):
    with pytest.raises(ValueError):
        bad()


@pytest.mark.parametrize("client_auth", ["basic", "post"])
def test_oauth_grant_single_refresh_across_workers(monkeypatch, client_auth):
    http = pytest.importorskip("httpx2")
    calls = []
    clock = [time.time()]
    monkeypatch.setattr(credentials, "time", SimpleNamespace(time=lambda: clock[0]))

    def grant(request):
        calls.append(request)
        return http.Response(
            200, json={"access_token": f"token-{len(calls)}", "expires_in": 120, "token_type": "Bearer"}
        )

    client = http.Client
    monkeypatch.setattr(http, "Client", lambda **options: client(transport=http.MockTransport(grant), **options))
    auth = Auth.oauth2(
        token_url="https://id.example/token",
        client_id="a",
        client_secret="b",
        scopes=["read", "write"],
        client_auth=client_auth,
    )
    requests = capture(monkeypatch)
    models = [OpenAICompatibleLLM(auth=auth, base_url=GATEWAY) for _ in range(10)]
    assert not calls
    with ThreadPoolExecutor(max_workers=10) as pool:
        for i in [1, 2]:
            list(pool.map(lambda model: model.call(HISTORY), models))
            assert len(calls) == i
            assert requests[-1]["Authorization"] == f"Bearer token-{i}"
            clock[0] += 100
    fields = parse_qs(calls[0].content.decode())
    assert fields["grant_type"] == ["client_credentials"] and fields["scope"] == ["read write"]
    if client_auth == "basic":
        assert "client_secret" not in fields
        assert calls[0].headers["Authorization"] == "Basic YTpi"
    else:
        assert fields["client_secret"] == ["b"]
        assert "Authorization" not in calls[0].headers


@pytest.mark.asyncio
async def test_azure_cache_ownership_and_rejection(monkeypatch):
    class Credential:
        calls = 0
        closed = False

        def get_token(self, scope):
            self.calls += 1
            assert scope == "https://ai.azure.com/.default"
            return SimpleNamespace(token=f"token-{self.calls}", expires_on=time.time() + 1800)

        def close(self):
            self.closed = True

    credential = Credential()
    async with Auth.azure(credential=credential) as auth:
        model = OpenAICompatibleLLM(auth=auth, base_url=AZURE)
        statuses = await asyncio.gather(*(auth.check() for _ in range(8)))
        assert all(status.authenticated and status.expires_at for status in statuses)
        assert credential.calls == 1
        capture(monkeypatch, 401)
        with pytest.raises(AuthenticationError):
            model.call(HISTORY)
        requests = capture(monkeypatch)
        model.call(HISTORY)
        assert requests[0]["Authorization"] == "Bearer token-2"
    assert not credential.closed
    identity = pytest.importorskip("azure.identity")

    def managed(client_id):
        assert client_id == "my-id"
        return credential

    monkeypatch.setattr(identity, "ManagedIdentityCredential", managed)
    async with Auth.azure(managed_identity_client_id="my-id") as auth:
        assert (await auth.check()).authenticated
    assert credential.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["ollama", "openai-compatible", "llama.cpp-server", "vllm", "lmstudio", "grok"])
async def test_stream_headers_follow_each_tenant(monkeypatch, provider):
    http = pytest.importorskip("httpx2")
    requests = []

    async def token():
        return current_request_context()["token"]

    def respond(request):
        requests.append(request)
        if provider == "ollama":
            return http.Response(200, json={"message": {"content": "hi"}, "done": True})
        return http.Response(200, content='data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n')

    client = http.AsyncClient
    monkeypatch.setattr(http, "AsyncClient", lambda **options: client(transport=http.MockTransport(respond), **options))
    llm = create_llm(
        provider, model="demo", base_url="https://gateway.example", auth=Auth.bearer(token), tool_calling="json"
    )
    for value in ["one", "two"]:
        with request_context({"token": value}):
            assert [chunk async for chunk in llm.call_stream(HISTORY)] == ["hi"]
    assert [r.headers["Authorization"] for r in requests] == ["Bearer one", "Bearer two"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 400, 503])
async def test_oauth_errors_stop_before_generation(monkeypatch, status, caplog):
    http = pytest.importorskip("httpx2")
    grants = []

    def reject(request):
        grants.append(request)
        return http.Response(status, headers={"Location": "https://other.example"}, text="sensitive-token")

    client = http.Client
    monkeypatch.setattr(http, "Client", lambda **kw: client(transport=http.MockTransport(reject), **kw))
    auth = Auth.oauth2(token_url="https://identity.example/token", client_id="test", client_secret="sensitive-token")
    requests = capture(monkeypatch)
    assert not (await auth.check()).authenticated
    assert len(grants) == 1
    with pytest.raises(AuthenticationError) as exc:
        OpenAICompatibleLLM(auth=auth, base_url=GATEWAY).call(HISTORY)
    assert len(grants) == 2 and not requests
    assert "sensitive-token" not in str(exc.value) + caplog.text


@pytest.mark.asyncio
async def test_credentials_stay_out_of_durable_runs(monkeypatch, tmp_path):
    from protolink import RunContext, Task
    from protolink.core.durable import configuration_fingerprint

    capture(monkeypatch)

    def make(key):
        model = OpenAICompatibleLLM(auth=Auth.api_key(key), base_url=GATEWAY)
        return Agent(name="billing", llm=model, verbosity=0, durability=tmp_path / "billing.db")

    agent = make("sensitive-token")
    task = Task.create_infer("status")
    await agent.run_task(task)
    record = agent.durability.get(RunContext.from_task(task).run_id)
    assert "sensitive-token" not in str(record.data)
    assert configuration_fingerprint(agent) == configuration_fingerprint(make("rotated"))


def test_failed_model_probe_does_not_log_credentials(monkeypatch, caplog):
    requests = capture(monkeypatch, 401)
    model = OpenAICompatibleLLM(auth=Auth.bearer("sensitive-token"), base_url=GATEWAY)
    assert not model.validate_connection()
    assert len(requests) == 1 and "sensitive-token" not in caplog.text


def test_azure_rejects_async_credential_before_use():
    class Credential:
        async def get_token(self, scope):
            pytest.fail("should not run")

    with pytest.raises(TypeError, match="synchronous"):
        Auth.azure(credential=Credential())


@pytest.mark.asyncio
async def test_oauth_expiry_and_token_validation(monkeypatch):
    http = pytest.importorskip("httpx2")
    tokens = iter(
        [
            {"access_token": "first"},
            {"access_token": "second"},
            {"access_token": "expired", "expires_in": 0},
            {"access_token": "wrong-kind", "token_type": "Basic"},
            {"access_token": "oversized", "padding": "x" * (2 * 1024 * 1024)},
        ]
    )

    def respond(request):
        return http.Response(200, json=next(tokens))

    client = http.Client
    monkeypatch.setattr(http, "Client", lambda **kw: client(transport=http.MockTransport(respond), **kw))
    auth = Auth.oauth2(token_url="https://identity.example/token", client_id="test", client_secret="secret")
    requests = capture(monkeypatch)
    model = OpenAICompatibleLLM(auth=auth, base_url=GATEWAY)
    model.call(HISTORY)
    model.call(HISTORY)
    assert [r["Authorization"] for r in requests] == ["Bearer first", "Bearer second"]
    for _ in range(3):
        assert not (await auth.check()).authenticated


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", ['{"error":"sensitive-token 500"}', '["sensitive-token"]', "sensitive-token"])
async def test_gateway_error_frame_cannot_expose_credentials_or_trigger_retry(monkeypatch, caplog, frame):
    http = pytest.importorskip("httpx2")
    requests = []

    def respond(request):
        requests.append(request)
        return http.Response(200, content=f"data: {frame}\n\n")

    client = http.AsyncClient
    monkeypatch.setattr(http, "AsyncClient", lambda **kw: client(transport=http.MockTransport(respond), **kw))
    model = OpenAICompatibleLLM(auth=Auth.bearer("sensitive-token"), base_url=GATEWAY)
    agent = Agent(name="billing", llm=model, verbosity=0)
    result = await agent.start_run("check").result()
    assert result.status == "failed"
    assert len(requests) == 1
    assert "sensitive-token" not in repr(result.task.to_dict()) + caplog.text


@pytest.mark.parametrize("provider", ["ollama", "llama.cpp-server"])
def test_private_server_diagnostics_do_not_echo_credentials(monkeypatch, provider):
    model = create_llm(provider, model="demo", base_url=GATEWAY, auth=Auth.bearer("sensitive-token"))
    response = SimpleNamespace(status=200, read=lambda: b'{"error":"sensitive-token"}')
    conn = SimpleNamespace(request=lambda **kw: None, getresponse=lambda: response, close=lambda: None)
    monkeypatch.setattr(model, "_new_connection", lambda: conn)
    with pytest.raises(RuntimeError) as error:
        model.call(HISTORY)
    assert "sensitive-token" not in str(error.value)


@pytest.mark.parametrize(
    ("provider", "chat", "probe"),
    [
        ("ollama", "/api/chat", "/api/tags"),
        ("llama.cpp-server", "/v1/chat/completions", "/health"),
    ],
)
def test_server_calls_and_probes_keep_the_tenant_gateway_prefix(monkeypatch, provider, chat, probe):
    from unittest.mock import Mock

    gateway = "https://gateway.example/teams/dispatch/"
    model = create_llm(provider, model="demo", base_url=gateway, auth=Auth.bearer("demo-token"))
    conn = Mock()
    conn.getresponse.return_value.status = 200
    conn.getresponse.return_value.read.return_value = (
        b'{"message":{"content":"ok"},"choices":[{"message":{"content":"ok"}}]}'
    )
    monkeypatch.setattr(model, "_new_connection", lambda **kw: conn)
    assert model.call(HISTORY) == "ok"
    assert model.validate_connection()
    generation, validation = conn.request.call_args_list
    assert generation.kwargs["url"] == "/teams/dispatch" + chat
    assert validation.args[1] == "/teams/dispatch" + probe
    assert all(call.kwargs["headers"]["Authorization"] == "Bearer demo-token" for call in (generation, validation))


@pytest.mark.asyncio
async def test_swarm_delegates_only_the_explicitly_inherited_identity(monkeypatch):
    from protolink import Swarm, SwarmBudget
    from protolink.llms import MockLLM

    calls = capture(monkeypatch)

    async def token():
        context = current_request_context()
        assert "root_only" not in context
        return context["worker_token"]

    # Both specialists share an adapter. Concurrent submissions have distinct
    # credentials and budgets even when model and worker objects are reused.
    model = OpenAICompatibleLLM(auth=Auth.bearer(token), base_url=GATEWAY)
    lead = Agent(name="lead", llm=MockLLM(default_response="checked"), verbosity=0)
    workers = [Agent(name=name, llm=model, verbosity=0) for name in ("billing", "orders")]
    team = Swarm([lead, *workers], strategy="parallel", budget=SwarmBudget(max_concurrency=1), memory="shared")

    async def run(tenant):
        with (
            request_context({"root_only": "private", "worker_token": tenant}, inherit=["worker_token"]),
            team.bind() as tracker,
        ):
            assert await team.invoke("Check payment", session_id=tenant) == "checked"
            assert tracker.usage.llm_calls == 3

    async with asyncio.timeout(5):
        await asyncio.gather(run("south"), run("north"))
    assert sorted(req["Authorization"] for req in calls) == ["Bearer north"] * 2 + ["Bearer south"] * 2


@pytest.mark.asyncio
async def test_google_default_credentials_refresh_once_for_concurrent_workers(monkeypatch):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    google_auth = pytest.importorskip("google.auth")
    transport = pytest.importorskip("google.auth.transport.requests")
    credential = Mock(valid=False, token=None, expiry=None)

    def refresh(request):
        credential.token = "sensitive-token"
        credential.expiry = (datetime.now(UTC) + timedelta(hours=1)).replace(tzinfo=None)
        credential.valid = True

    credential.refresh.side_effect = refresh
    default = Mock(return_value=(credential, "project"))
    request = Mock()
    monkeypatch.setattr(google_auth, "default", default)
    monkeypatch.setattr(transport, "Request", lambda: request)
    async with Auth.google() as auth:
        default.assert_not_called()
        statuses = await asyncio.gather(*(auth.check() for _ in range(10)))
        assert all(status.authenticated and status.expires_at > time.time() for status in statuses)
        assert "sensitive-token" not in repr(statuses)
    default.assert_called_once_with(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    credential.refresh.assert_called_once_with(request)
    request.session.close.assert_called_once()
