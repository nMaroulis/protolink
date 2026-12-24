# LLM authentication

Use `auth=` on a model to choose how it connects to its provider. Keep using
a provider alias, the usual environment variables or `api_key=` if those
already meet your needs. The agent's [authenticator](authentication.md)
controls who can call the agent. Its model can use a separate identity.

## Start with one model

Install `protolink[azure]`, sign in with Azure CLI for development and set
`AZURE_OPENAI_BASE_URL` to your deployment's v1 service URL. Use your
deployment name for `model`.

```python
import os

from protolink import Agent, Auth
from protolink.llms import OpenAILLM

with Auth.azure() as auth:
    llm = OpenAILLM(model="support", base_url=os.environ["AZURE_OPENAI_BASE_URL"], auth=auth)
    agent = Agent(name="support", llm=llm)
    print(agent.sync.invoke("Draft a short message about a delayed order."))
```

The [factory](llm.md) forwards the same arguments to the same constructor.

```python
from protolink import Auth, create_llm

identity = Auth.azure()
model = create_llm(
    "openai:support",
    base_url="https://my-resource.openai.azure.com/openai/v1/",
    auth=identity,
)
```

You can share `identity` with another model in the same service. Call
`identity.close()` after all its requests and streams have finished. In an
async service, use `async with Auth.azure() as identity` or `await identity.aclose()`.
Models close their request-owned SDK clients. Credentials and sessions you
pass in remain yours to close.

**Try it offline.** Run `python examples/llm_auth_gateway.py`. The example
serves a local gateway and routes two concurrent support requests using
different bearer tokens. It uses synthetic credentials and only the base package.

## Choose a compatible mechanism

| Adapter | Supported `Auth` factories | Install |
| --- | --- | --- |
| `OpenAILLM` | `api_key`, `bearer`, `oauth2`, `azure` | `[openai]` or `[azure]` |
| `OpenAICompatibleLLM` | `api_key`, `bearer`, `oauth2`, `basic`, `headers`, `azure` | `[openai-compatible]`, add `[azure]` for Entra |
| `AnthropicLLM` | `api_key` for the provider key, `bearer` or `oauth2` for access tokens | `[anthropic]` |
| `DeepSeekLLM`, `HuggingFaceLLM` | `api_key`, `bearer`, `oauth2` | `[deepseek]` or `[huggingface]` |
| `GeminiLLM` | `api_key` for the developer API, `google` for Vertex AI | `[gemini]` or `[google]` |
| `BedrockLLM` | `aws`, selected by default | `[aws]` or `[bedrock]` |
| `GrokLLM`, `OllamaLLM`, `LlamaCPPServerLLM`, `VLLMLLM`, `LMStudioLLM` | `api_key`, `bearer`, `oauth2`, `basic`, `headers` | Matching [provider extra](llm.md#install-configure-and-make-the-first-call) |

Combine extras as needed, for example `pip install "protolink[openai-compatible,oauth]"`.
The table describes what each adapter can send. Your endpoint must accept
the mechanism and its token audience. In-process models need no authentication.
Cloud SDKs remain optional. The base install still requires only Pydantic.

## Keys, tokens and custom providers

```python
from protolink import Auth, create_llm

model = create_llm("openai:gpt-4o-mini", auth=Auth.api_key(env="TEAM_MODEL_KEY"))
```

| Factory | What happens at request time |
| --- | --- |
| `Auth.api_key(key)` | Pass the key to the provider SDK or use the server adapter's bearer header. |
| `Auth.api_key(env="NAME")` | Read that variable on every request, including after rotation. |
| `Auth.bearer(token)` | Supply the raw token. Omit the `Bearer ` prefix. |
| `Auth.basic(username, password)` | Send an HTTP Basic authorization header. |
| `Auth.headers(mapping)` | Add private gateway headers, for example `X-Tenant-Key`. |

`api_key`, `bearer` and `headers` also accept a zero-argument callable or
callable object. Return a string for keys and tokens, or a mapping of header
names to values for `headers`. The callable may be synchronous or asynchronous.
ProtoLink calls it again for each model request. The application owns caching
and renewal for these callbacks.

```python
from protolink import Agent, Auth, current_request_context, request_context
from protolink.llms import OpenAICompatibleLLM


async def access_token() -> str:
    vault = current_request_context()["vault"]
    return await vault.read("support-model")


model = OpenAICompatibleLLM(
    base_url="https://gateway.example.com/v1",
    model="support",
    auth=Auth.bearer(access_token),
)
agent = Agent(name="triage", llm=model)


async def handle_ticket(tenant_vault, ticket, session_id):
    with request_context({"vault": tenant_vault}):
        return await agent.invoke(ticket, session_id=session_id)
```

Resolve the caller and tenant in trusted application code. Use a distinct
conversation and shared-memory session for each tenant. For a different model
or endpoint per request, use [llm_factory](application-runtime.md#private-request-context-and-frozen-model-choices).
A [swarm](swarm.md) worker receives only the private dependencies you list
in `request_context(..., inherit=["vault"])`. Grant that access only to
trusted local workers. Remote peers resolve their own credentials.

A synchronous SDK call runs its async callback on a worker loop during
inference. Use loop-independent clients there. For callbacks tied to your
application's event loop, resolve the credential in an async model factory
or use the streaming path. Avoid calling synchronous `llm.call()` or
`validate_connection()` with an async provider from inside an active loop.

## OAuth service accounts

Use `Auth.oauth2` with a confidential service registered for the
[client credentials grant](https://www.rfc-editor.org/rfc/rfc6749.html#section-4.4).
For a user login flow, let your existing identity library complete sign-in
and provide an access token through `Auth.bearer(callback)`.

```python
import os

from protolink import Auth, create_llm

auth = Auth.oauth2(
    token_url="https://identity.example.com/oauth/token",
    client_id="dispatch",
    client_secret=os.environ["CLIENT_SECRET"],
    scopes=["llm.inference"],
)
llm = create_llm("openai-compatible:dispatch", base_url="https://gateway.example.com/v1", auth=auth)
```

The token request uses HTTPS, HTTP Basic client authentication and a
15-second timeout by default. Token responses are limited to 2 MiB.
Set `client_auth="post"` for form credentials
or `timeout=5` for a shorter timeout. `scopes` defaults to an empty sequence.
The client sends a space-separated scope field only when scopes are provided.
It obtains a new token before `expires_in` elapses. With no expiry it obtains
a token on each request. The client secret goes only to the token endpoint.

## Cloud identities

### Microsoft Foundry and Azure OpenAI

`Auth.azure()` uses the [Azure Identity credential chain](https://learn.microsoft.com/en-us/azure/developer/python/sdk/authentication/credential-chains).
Select a user-assigned managed identity with
`Auth.azure(managed_identity_client_id=client_id)`. For more control,
pass a synchronous Azure credential, for example
`Auth.azure(credential=ManagedIdentityCredential())`.

Use an explicit HTTPS endpoint in one of these forms for the
[Azure OpenAI v1 API](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle).

- `https://RESOURCE.openai.azure.com/openai/v1/`
- `https://RESOURCE.services.ai.azure.com/openai/v1/`

The default Entra scope is `https://ai.azure.com/.default`. Set `scope=` on
`Auth.azure` if your resource requires a different audience. Choose
`OpenAILLM` for Responses or `OpenAICompatibleLLM` for Chat Completions.
An agent project URL and a model deployment URL have different contracts.

### AWS Bedrock

```python
from protolink import Auth
from protolink.llms import BedrockLLM

llm = BedrockLLM(
    model="your-model-id",
    region="eu-west-1",
    auth=Auth.aws(profile="engineering"),
    model_params={"maxTokens": 512},
)
```

Omit `auth` for the [boto3 credential chain](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html)
or supply `Auth.aws(session=my_boto3_session)`. The SDK handles IAM signing
and temporary credentials. Use the region where the model or inference
profile is available. See [BedrockLLM](llm.md#bedrockllm) for the action
protocol and streaming behavior.

### Google Cloud

```python
from protolink import Auth
from protolink.llms import GeminiLLM

llm = GeminiLLM(
    model="your-model-id",
    project="my-project",
    location="us-central1",
    auth=Auth.google(),
)
```

`Auth.google()` uses [Application Default Credentials](https://cloud.google.com/docs/authentication/application-default-credentials).
Pass `credential=` to use your own scoped Google credentials. Supply both
`project` and `location`. The adapter selects the Google endpoint for the
location, including `global`. Custom `base_url` overrides are rejected in this mode.

## Diagnostics and recovery

- `await auth.check()` returns an `AuthStatus` with `authenticated` and
  `expires_at` (Unix seconds or `None`). Static values are validated locally.
  This check can contact an identity service. It cannot confirm model permissions.
- Explicit `auth=` defers connection probes when constructing models or
  agents. Use `llm.validate_connection()` for an adapter-specific probe.
  Some endpoints allow generation but restrict discovery or token counting.
  The Hugging Face probe generates one token and may incur a charge.
- Service token renewal is coordinated within one `Auth` instance across
  workers. Share it within one identity, scope and audience. Give separate
  tenants or routed fallback models their own identities when permissions differ.
- A credential failure raises `AuthenticationError` at the adapter. A 401
  invalidates the cached resolution for the next request. ProtoLink never
  replays a generation to refresh a token. The normal inference loop wraps
  provider errors in `RuntimeError` and keeps the cause.
- Choose one of `auth=`, `api_key=` and static authorization headers.
  Keep credentials out of prompts, URLs, `model_params`, application logs and
  task metadata. Use HTTPS. Plain HTTP is permitted only for loopback testing.
- With explicit `auth=`, remove authorization and host overrides from
  `OPENAI_CUSTOM_HEADERS`, `ANTHROPIC_CUSTOM_HEADERS` and per-request settings.
  Configure Gemini's destination on the adapter. Its generation settings can
  still include HTTP timeouts and tracing headers.
- When a gateway serves Ollama or llama.cpp under a prefix, include it in
  `base_url`. For example, `https://gateway.example.com/team` sends Ollama
  chat requests to `/team/api/chat` and health checks to `/team/api/tags`.
- An authenticated model's serialized agent configuration records a
  reconnection marker. Restore it with `Agent.from_dict(saved, llm=model)`
  or `llm_factory=`. Reconnect the original cloud destination before resuming
  durable work. Use application authorization to decide who may resume it.

## Run a live example

The [cloud example](https://github.com/nMaroulis/protolink/blob/main/examples/llm_auth_cloud.py)
previews commands offline. Select one service and supply its settings to make
a billable request using a synthetic shipment update.

| `--live` | Environment for the example |
| --- | --- |
| `azure` | `AZURE_OPENAI_BASE_URL` and Azure Identity credentials |
| `aws` | `AWS_REGION` and an AWS credential source |
| `google` | `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION` and Google credentials |
| `oauth` | `GATEWAY_URL`, `TOKEN_URL`, `CLIENT_ID` and `CLIENT_SECRET` |

```bash
python examples/llm_auth_cloud.py --live azure --model YOUR_DEPLOYMENT
```
