"""Two support teams sharing one agent through an authenticated model gateway.

Run python examples/llm_auth_gateway.py with just the base package. A loopback
HTTP server stands in for the company's Chat Completions gateway. Test tokens
are synthetic. Never send real credentials to the demo server.
"""

from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from protolink import Agent, Auth, current_request_context, request_context
from protolink.llms import OpenAICompatibleLLM


class Gateway(BaseHTTPRequestHandler):
    """Select a team's queue from its bearer token and return a scripted response."""

    def do_POST(self) -> None:
        queue = {"Bearer demo-a": "returns", "Bearer demo-b": "repair"}.get(self.headers.get("Authorization"))
        if self.path != "/v1/chat/completions" or queue is None:
            self.send_error(401)
            return
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if b"demo-" in body:
            self.send_error(400)
            return
        answer = json.dumps({"type": "final", "content": f"Open the {queue} queue."})
        data = json.dumps({"choices": [{"message": {"role": "assistant", "content": answer}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


async def triage(endpoint: str) -> None:
    """Keep the request's credential and conversation separate for each tenant."""

    def access_token() -> str:
        # In a service, look up the caller's authorized credential in your vault.
        return current_request_context()["gateway_token"]

    async with Auth.bearer(access_token) as auth:
        model = OpenAICompatibleLLM(model="support", base_url=endpoint, auth=auth)
        agent = Agent(name="support", llm=model, verbosity=0)

        async def route(tenant: str, token: str) -> str:
            with request_context({"gateway_token": token}):
                return await agent.invoke("Where should I route today's tickets?", session_id=tenant)

        answers = await asyncio.gather(route("north", "demo-a"), route("south", "demo-b"))
        assert answers == ["Open the returns queue.", "Open the repair queue."]
        assert "demo-" not in json.dumps(agent.to_dict())
        print(*answers, sep="\n")


def main() -> None:
    """Start the test gateway and tear it down even if a request fails."""
    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            asyncio.run(triage(f"http://127.0.0.1:{server.server_port}/v1"))
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    main()
