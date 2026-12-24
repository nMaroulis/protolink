"""Draft a customer update with a cloud identity or an enterprise OAuth gateway.

Preview the adapters with python examples/llm_auth_cloud.py. To send a real
request, choose a provider explicitly and supply the settings described in
the LLM authentication guide. A live invocation can incur model charges.
"""

from __future__ import annotations

import argparse
import os

from protolink import Agent, Auth, RunBudget, create_llm
from protolink.llms import BedrockLLM, GeminiLLM, OpenAILLM
from protolink.llms.base import LLM


def connection(provider: str, model: str, auth: Auth) -> LLM:
    """Select an endpoint independently of the outbound identity."""
    if provider == "azure":
        return OpenAILLM(model=model, base_url=os.environ["AZURE_OPENAI_BASE_URL"], auth=auth)
    if provider == "aws":
        return BedrockLLM(model=model, region=os.environ["AWS_REGION"], auth=auth)
    if provider == "google":
        return GeminiLLM(
            model=model,
            project=os.environ["GOOGLE_CLOUD_PROJECT"],
            location=os.environ["GOOGLE_CLOUD_LOCATION"],
            auth=auth,
        )
    return create_llm("openai-compatible", model=model, base_url=os.environ["GATEWAY_URL"], auth=auth)


def gateway() -> Auth:
    """Use a confidential client registered with the gateway's identity provider."""
    return Auth.oauth2(
        token_url=os.environ["TOKEN_URL"],
        client_id=os.environ["CLIENT_ID"],
        client_secret=os.environ["CLIENT_SECRET"],
        scopes=["llm.inference"],
    )


def main() -> None:
    """Make at most one model call through ProtoLink's normal agent runtime."""
    identities = {"azure": Auth.azure, "aws": Auth.aws, "google": Auth.google, "oauth": gateway}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", choices=identities)
    parser.add_argument("--model", help="Deployment name for Azure, model ID for other services")
    args = parser.parse_args()
    if not args.live:
        print("Offline preview. Choose --live and --model to send a request.")
        for provider in identities:
            print(f"  {provider}: python examples/llm_auth_cloud.py --live {provider} --model MODEL")
        return
    if not args.model:
        parser.error("--live requires --model")

    with identities[args.live]() as auth:
        llm = connection(args.live, args.model, auth)
        agent = Agent(name="dispatch", llm=llm, verbosity=0)
        print(
            agent.sync.invoke(
                "Order 4042 has shipped. A delay moved its arrival from Monday to Wednesday. "
                "Draft a two-sentence customer update with the revised arrival day.",
                budget=RunBudget(max_llm_calls=1),
            )
        )


if __name__ == "__main__":
    main()
