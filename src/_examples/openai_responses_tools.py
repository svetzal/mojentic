"""OpenAI Responses API: a tool call in two rounds.

The second lookup needs the result of the first, so the model calls the tool in two
rounds and then answers. The example does this twice: first with an ordinary call, then
with a stream. It prints the token usage of every request. When the model reasons, its
reasoning goes back to the API in each later round, and the example prints a line if the
API did not use it.

This example calls the live API and uses tokens.

Usage:
    export OPENAI_API_KEY="sk-..."
    uv run python src/_examples/openai_responses_tools.py gpt-6.2-sol
"""

import os
import sys

from mojentic.llm import CompletionConfig, LLMBroker, LLMMessage
from mojentic.llm.gateways import OpenAIGateway
from mojentic.llm.tools.llm_tool import LLMTool
from mojentic.tracer import TracerSystem
from mojentic.tracer.tracer_events import LLMResponseTracerEvent

QUESTION = """\
Account numbers are primes. Look up the account whose number is the third prime after
1000. Then look up the account whose number is the next prime after that balance.
Make one lookup at a time, and report both balances in one sentence.
"""


class LookupBalance(LLMTool):
    def run(self, account: int) -> int:
        balance = account * 7919 % 1000
        print(f"  tool: lookup_balance({account}) = {balance}")
        return balance

    @property
    def descriptor(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": "lookup_balance",
                "description": "Return the balance in cents for an account number",
                "parameters": {
                    "type": "object",
                    "properties": {"account": {"type": "integer"}},
                    "required": ["account"],
                },
            },
        }


def print_responses(tracer: TracerSystem) -> None:
    for response in tracer.get_events(event_type=LLMResponseTracerEvent):
        usage = response.usage
        reasoning = usage["output_tokens_details"]["reasoning_tokens"]
        print(
            f"  {response.finish_reason}: {usage['input_tokens']} input, "
            f"{usage['output_tokens']} output ({reasoning} reasoning)"
        )
        if removed := response.metadata.get("input_transformations"):
            print(f"  reasoning not used: {removed}")


def main(model: str) -> None:
    gateway = OpenAIGateway(api_key=os.environ["OPENAI_API_KEY"])
    config = CompletionConfig(max_tokens=2000, reasoning_effort="medium")

    print(f"Ordinary call with {model}")
    tracer = TracerSystem()
    broker = LLMBroker(model=model, gateway=gateway, tracer=tracer)
    answer = broker.generate(
        [LLMMessage(content=QUESTION)], tools=[LookupBalance()], config=config
    )
    print(f"  answer: {answer}")
    print_responses(tracer)

    print(f"Stream with {model}")
    tracer = TracerSystem()
    broker = LLMBroker(model=model, gateway=gateway, tracer=tracer)
    for text in broker.generate_stream(
        [LLMMessage(content=QUESTION)], tools=[LookupBalance()], config=config
    ):
        print(text, end="", flush=True)
    print()
    print_responses(tracer)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python src/_examples/openai_responses_tools.py <model>")
    main(sys.argv[1])
