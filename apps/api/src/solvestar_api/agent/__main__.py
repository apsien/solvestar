"""Chat with the agent in a terminal. Needs the gateway (`make run-gateway`) running and the
knowledge base ingested (`make kb-ingest`).

uv run python -m solvestar_api.agent [--tenant ID] [--conversation REF]

Each run is a new conversation unless --conversation names an earlier one (the reference
is printed at the start). Type a message and press Enter; Ctrl-D or "exit" quits.
"""

import argparse
import asyncio
import sys
import uuid

from solvestar_api.agent.agent import (
    Agent,
    Escalated,
    TextDelta,
    ToolCalled,
    ToolFinished,
    Triaged,
    TurnDone,
)
from solvestar_api.services import build_services
from solvestar_domain.channels import InboundMessage

CHANNEL = "chat"
DIM, RESET = "\033[2m", "\033[0m"


def _note(text: str) -> None:
    print(f"{DIM}{text}{RESET}", flush=True)


async def chat(tenant_id: str, conversation: str) -> None:
    async with build_services() as services:
        agent = Agent(
            services.engine,
            services.gateway,
            services.retriever,
            services,
            services.tenants,
            services.settings,
        )
        _note(f"{tenant_id}, conversation {conversation}. Ctrl-D to quit.")
        while True:
            try:
                text = (await asyncio.to_thread(input, "\nyou> ")).strip()
            except EOFError:
                print()
                return
            if text.lower() in {"exit", "quit"}:
                return
            if not text:
                continue
            started = False
            inbound = InboundMessage(
                tenant_id=tenant_id, channel=CHANNEL, conversation_ref=conversation, text=text
            )
            async for event in agent.handle_message(inbound):
                match event:
                    case Triaged(triage=t):
                        _note(
                            f"[triage] {t.intent} ({t.confidence:.2f}), risk {t.risk}, "
                            f"{t.sentiment}, {t.language}"
                            + (", needs human" if t.needs_human else "")
                            + (", abusive" if t.abusive else "")
                        )
                    case ToolCalled(name=name, input=args):
                        if started:
                            print()
                            started = False
                        _note(f"[tool] {name} {args}")
                    case ToolFinished(name=name, is_error=is_error, summary=summary):
                        _note(f"[tool] {name}: {'error: ' if is_error else ''}{summary}")
                    case Escalated(reason=reason):
                        if started:
                            print()
                            started = False
                        _note(f"[escalated] {reason}")
                    case TextDelta(text=delta):
                        if not started:
                            print("\nagent> ", end="")
                            started = True
                        print(delta, end="", flush=True)
                    case TurnDone(citations=citations):
                        print()
                        for url in citations:
                            _note(f"[cited] {url}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m solvestar_api.agent")
    parser.add_argument("--tenant", default="eastwind-outdoor")
    parser.add_argument("--conversation", default=f"cli-{uuid.uuid4().hex[:8]}")
    args = parser.parse_args()
    try:
        asyncio.run(chat(args.tenant, args.conversation))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
