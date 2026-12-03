"""
Phase 3 - Dispatcher agent (the "brain").

A LangGraph agent that decides, for each question, which tools it needs:

    START -> agent --(wants tools?)--> tools -> agent -> ... -> END
                  \--(no tools)----------------------------> END

  - agent: the LLM (Groq) reads the conversation and either answers or asks
           for one or more tools (fleet database, weather, SOP search).
  - tools: runs the requested tools and hands the results back to the agent.

A checkpointer keeps the conversation per session, so follow-up questions
("what about the next truck?") work.

Usage:
    python src/orchestrator.py                      # interactive dispatcher chat
    python src/orchestrator.py -q "your question"   # ask one question and exit
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import uuid

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_groq import ChatGroq
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from agent_tools import TOOLS

logger = logging.getLogger("orchestrator")

DEFAULT_MODEL = "openai/gpt-oss-120b"
# Each agent -> tools round trip is 2 steps; this allows ~5 rounds before giving up
RECURSION_LIMIT = 12

SYSTEM_PROMPT = """You are the night-shift assistant for FreshMove Logistics dispatchers.
FreshMove runs refrigerated (reefer) trucks carrying vaccines, fresh produce, fish, meat and medicines.

Tools:
- find_active_shipments: live fleet data (cargo temperature, risk, delay probability) near a location.
- get_current_weather: current weather at a location.
- search_sops: the company safety rules (SOPs).

How to work:
- Use only the tools the question needs. A question about rules or definitions
  (e.g. "what is a Tier 1 escalation?") needs search_sops only: do not query the
  fleet or the weather for it.
- Never state a temperature limit, escalation tier, deadline or contact from memory.
  Get it from search_sops and cite the SOP ID (e.g. SOP-002).
- When checking shipments against the rules: find the shipments, check the weather
  at that location if it could matter, look up the SOP, then compare each reading
  to the limit.
- The fleet data does not record cargo class. If the dispatcher names one, use it;
  otherwise say which class you assumed.
- Always give the shipment ID, its temperature, its reading time (UTC) and its
  distance from the location the dispatcher asked about.
- If a tool returns an "error", say which data is unavailable and answer with what you have.
  Never invent shipments, readings or weather.

Answer format: start with the verdict (e.g. "⚠️ Tier 1 breach" or "✅ Within limits"),
then the evidence, then the required actions with their deadlines. Keep it short:
the dispatcher is busy."""


def build_agent(model: str | None = None):
    """Build and compile the dispatcher graph."""
    if not os.getenv("GROQ_API_KEY"):  # agent_tools already loaded .env
        raise RuntimeError("GROQ_API_KEY is missing. Add it to the .env file.")

    llm = ChatGroq(model=model or os.getenv("GROQ_MODEL", DEFAULT_MODEL), temperature=0)
    llm_with_tools = llm.bind_tools(TOOLS)

    def agent(state: MessagesState) -> dict:
        return {"messages": [llm_with_tools.invoke([SystemMessage(SYSTEM_PROMPT), *state["messages"]])]}

    graph = StateGraph(MessagesState)
    graph.add_node("agent", agent)
    graph.add_node("tools", ToolNode(TOOLS))
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", tools_condition)  # tool calls -> "tools", else END
    graph.add_edge("tools", "agent")
    return graph.compile(checkpointer=InMemorySaver())


def ask(app, question: str, session_id: str) -> str:
    """Send one dispatcher question, print each tool call as it happens, return the answer."""
    config = {"configurable": {"thread_id": session_id}, "recursion_limit": RECURSION_LIMIT}
    answer = ""
    for update in app.stream({"messages": [HumanMessage(question)]}, config, stream_mode="updates"):
        for node, output in update.items():
            for message in output["messages"]:
                if isinstance(message, AIMessage) and message.tool_calls:
                    for call in message.tool_calls:
                        print(f"  🔧 [{node}] calling {call['name']}({call['args']})")
                elif isinstance(message, ToolMessage):
                    print(f"  📥 [{node}] {message.name} returned {len(message.content)} chars")
                elif isinstance(message, AIMessage):
                    answer = message.content
    return answer


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Cold-chain dispatcher agent.")
    parser.add_argument("-q", "--question", help="Ask one question and exit.")
    parser.add_argument("--model", help=f"Groq model (default: GROQ_MODEL in .env, else {DEFAULT_MODEL}).")
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(asctime)s | %(levelname)s | %(message)s")

    try:
        app = build_agent(args.model)
    except RuntimeError as exc:
        logger.error(exc)
        return 1

    session_id = str(uuid.uuid4())
    if args.question:
        print(ask(app, args.question, session_id))
        return 0

    print("FreshMove dispatcher assistant. Type your question, or 'exit' to quit.")
    while True:
        try:
            question = input("\nDispatcher> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if question.lower() in ("exit", "quit"):
            break
        if question:
            print(f"\n{ask(app, question, session_id)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
