"""Small tool-calling agent loop on each provider's own SDK (no framework).

The model may call read-only tools a few times, then writes its final reply. One loop per wire format:
OpenAI chat completions (OpenAI, Groq, xAI), Anthropic Messages, and Google Gemini.

Rules:
- Model choice is rules-based (failover_model_chain, health-aware); no LLM picks the LLM.
- Tools are read-only, so if a provider fails mid-loop the whole run restarts on the next model.
- Tool results are data. They are passed back as tool results, never as instructions.
- Nothing here is logged except tool names, step counts and model ids (no prompts, arguments or results).
"""
import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("roundmate.agent")

ToolHandler = Callable[[Dict[str, Any]], Awaitable[Any]]
ToolCall = Tuple[str, str, Dict[str, Any]]  # (call id, tool name, arguments)


@dataclass
class Tool:
    name: str
    description: str
    parameters: Dict[str, Any]  # JSON Schema of the arguments
    handler: ToolHandler


@dataclass
class AgentResult:
    text: str
    model: str
    steps: int
    tools_called: List[str] = field(default_factory=list)


class AgentError(RuntimeError):
    """Every eligible model failed."""


TOOL_TIMEOUT_S = 5.0
MAX_TOOL_RESULT_CHARS = 4000


async def _run_tool(tools: Dict[str, Tool], name: str, args: Dict[str, Any]) -> str:
    tool = tools.get(name)
    if tool is None:
        return json.dumps({"error": f"unknown tool {name}"})
    try:
        result = await asyncio.wait_for(tool.handler(args or {}), timeout=TOOL_TIMEOUT_S)
    except Exception as exc:  # a failing tool is reported to the model, it doesn't end the run
        logger.info(f"[agent] tool {name} failed ({type(exc).__name__})")
        return json.dumps({"error": f"{name} is unavailable right now"})
    return json.dumps(result, default=str)[:MAX_TOOL_RESULT_CHARS]


# ── provider steps: each returns (final text or "", tool calls) and appends to its own message list ──

async def _openai_step(client, model: str, messages: List[Any], tools: List[Tool],
                       final: bool) -> Tuple[str, List[ToolCall]]:
    resp = await client.chat.completions.create(
        model=model, messages=messages, temperature=0.4, tool_choice="none" if final else "auto",
        tools=[{"type": "function", "function": {"name": t.name, "description": t.description,
                                                 "parameters": t.parameters}} for t in tools],
    )
    msg = resp.choices[0].message
    calls = [(c.id, c.function.name, json.loads(c.function.arguments or "{}")) for c in (msg.tool_calls or [])]
    if calls:
        messages.append({"role": "assistant", "content": msg.content or "", "tool_calls": [
            {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
            for c in msg.tool_calls]})
    return (msg.content or ""), calls


def _openai_results(messages: List[Any], results: List[Tuple[ToolCall, str]]) -> None:
    for (call_id, _, _), out in results:
        messages.append({"role": "tool", "tool_call_id": call_id, "content": out})


async def _anthropic_step(client, model: str, messages: List[Any], tools: List[Tool], system: str, final: bool):
    resp = await client.messages.create(
        # No temperature: this Anthropic SDK version doesn't accept one (the main answer path sends none either).
        model=model, max_tokens=2048, system=system, messages=messages,
        tool_choice={"type": "none"} if final else {"type": "auto"},
        tools=[{"name": t.name, "description": t.description, "input_schema": t.parameters} for t in tools],
    )
    calls = [(b.id, b.name, dict(b.input or {})) for b in resp.content if getattr(b, "type", "") == "tool_use"]
    text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")
    if calls:
        messages.append({"role": "assistant", "content": resp.content})
    return text, calls


def _anthropic_results(messages: List[Any], results: List[Tuple[ToolCall, str]]) -> None:
    messages.append({"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": call_id, "content": out} for (call_id, _, _), out in results]})


async def _gemini_step(client, model: str, contents: List[Any], tools: List[Tool], system: str, final: bool):
    from google.genai import types
    mode = types.FunctionCallingConfigMode.NONE if final else types.FunctionCallingConfigMode.AUTO
    config = types.GenerateContentConfig(
        system_instruction=system, temperature=0.4,
        tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode=mode)),
        tools=[types.Tool(function_declarations=[types.FunctionDeclaration(
            name=t.name, description=t.description, parameters_json_schema=t.parameters) for t in tools])],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )
    resp = await client.aio.models.generate_content(model=model, contents=contents, config=config)
    fcs = resp.function_calls or []
    calls = [(fc.id or fc.name, fc.name, dict(fc.args or {})) for fc in fcs]
    if calls:
        contents.append(resp.candidates[0].content)
        return "", calls
    return (resp.text or ""), []


def _gemini_results(messages: List[Any], results: List[Tuple[ToolCall, str]]) -> None:
    from google.genai import types
    messages.append(types.Content(role="user", parts=[
        types.Part.from_function_response(name=name, response={"result": out}, id=call_id if call_id != name else None)
        for (call_id, name, _), out in results]))


async def _run_on_model(provider: str, model: str, system: str, prompt: str, tools: List[Tool],
                        max_steps: int) -> AgentResult:
    from app.services import ai_service as ai
    by_name = {t.name: t for t in tools}
    called: List[str] = []
    if provider in ("openai", "groq", "xai"):
        client = {"openai": ai.get_openai_client, "groq": ai.get_groq_client, "xai": ai.get_xai_client}[provider]()
        history: List[Any] = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        def step(final: bool):
            return _openai_step(client, model, history, tools, final)
        add_results = _openai_results
    elif provider == "anthropic":
        client = ai.get_anthropic_client()
        history = [{"role": "user", "content": prompt}]
        def step(final: bool):
            return _anthropic_step(client, model, history, tools, system, final)
        add_results = _anthropic_results
    else:
        client = ai.get_gemini_client()
        from google.genai import types
        history = [types.Content(role="user", parts=[types.Part(text=prompt)])]
        def step(final: bool):
            return _gemini_step(client, model, history, tools, system, final)
        add_results = _gemini_results
    if client is None:
        raise AgentError(f"{provider} is not configured")

    for n in range(1, max_steps + 1):
        # Last step: tool calls are switched off, so the model has to write its reply.
        text, calls = await step(n == max_steps)
        if not calls:
            return AgentResult(text=text, model=model, steps=n, tools_called=called)
        results = []
        for call in calls:
            called.append(call[1])
            results.append((call, await _run_tool(by_name, call[1], call[2])))
        add_results(history, results)
    raise AgentError("no reply within the step limit")


async def run_agent(system_prompt: str, prompt: str, tools: List[Tool], model: Optional[str] = None,
                    max_steps: int = 4, timeout_s: float = 30.0,
                    accept: Callable[[str], bool] = lambda text: bool(text.strip()),
                    task: Optional[str] = None) -> AgentResult:
    """Run the tool loop on the first eligible model; on a provider error or an unusable reply
    (`accept` returns False), start again on the next model."""
    from app.services.ai_service import failover_model_chain, provider_of, record_model_outcome
    last: Optional[BaseException] = None
    for model_id in failover_model_chain(model, system_prompt, task=task):
        provider = provider_of(model_id)
        try:
            result = await asyncio.wait_for(
                _run_on_model(provider, model_id, system_prompt, prompt, tools, max_steps), timeout=timeout_s)
        except Exception as exc:
            record_model_outcome(model_id, ok=False, exc=exc)
            logger.warning(f"[agent] model={model_id} failed ({type(exc).__name__}); trying next")
            last = exc
            continue
        if not accept(result.text):
            logger.warning(f"[agent] model={model_id} gave an unusable reply; trying next")
            continue
        record_model_outcome(model_id, ok=True)
        logger.info(f"[agent] model={model_id} steps={result.steps} tools={result.tools_called}")
        return result
    raise AgentError("every eligible model failed") from last
