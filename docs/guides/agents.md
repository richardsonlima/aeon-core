# Build an agent

`aeon.agents` builds and runs LLM agents whose tool calls all go through the gate. No provider SDK is needed: the clients use the standard library. A blocked call comes back to the model as text, a `BLOCK` puts the agent in Safe State and stops the loop, and every decision lands in the audit log.

## The smallest agent

```python
from aeon.agents import Agent
from aeon.axioms import Gate
from aeon.axioms.builtin import deny_tools


def read_file(path: str) -> str:
    """Read a text file and return its contents."""
    return open(path).read()


def delete_file(path: str) -> str:
    """Delete a file permanently."""
    ...


agent = Agent(
    "openrouter:openai/gpt-4o-mini",
    tools=[read_file, delete_file],
    gate=Gate([deny_tools(["delete_file"])], mode="enforce"),
    instructions="You are an ops assistant. Use the tools.",
)
agent.print_response("Summarise notes.txt")
```

Tools are plain functions: the signature becomes the JSON schema and the first docstring line the description. `run()` returns a `RunOutput` with `content`, `status` (`completed`, `paused`, `stopped`), `stop_reason`, `tool_calls` (each with `blocked`), `tokens`, `duration_s` and the full `messages`.

## Models

`model` is `provider:model`. The key comes from the environment.

| Provider | Example | Key |
|---|---|---|
| OpenRouter | `openrouter:openai/gpt-4o-mini` | `OPENROUTER_API_KEY` |
| OpenAI | `openai:gpt-4o-mini` | `OPENAI_API_KEY` |
| Anthropic | `anthropic:claude-haiku-5.5` | `ANTHROPIC_API_KEY` |
| Groq | `groq:llama-3.1-8b-instant` | `GROQ_API_KEY` |
| Ollama | `ollama:qwen2.5:3b` | none |
| Any Chat Completions server | `resolve_model("compatible:m", base_url=...)` | `OPENAI_API_KEY`, optional |

You can also pass an official SDK client: `Agent("gpt-4o-mini", tools, client=openai.OpenAI())`. Reasoning fields the provider returns (`reasoning_details`) are sent back unchanged.

### Fallback models

`fallback_models` lists models to try, in order, when a request fails with a transient error: an unreachable server, a timeout, HTTP 404 (the model is gone or has no endpoint for the request), 408, 429 or 5xx.

```python
agent = Agent(
    "openrouter:openai/gpt-4o-mini",
    tools=[read_file],
    fallback_models=["openrouter:qwen/qwen3-32b", "groq:llama-3.1-8b-instant"],
)
```

Once a fallback answers, the run stays on it; the next run starts on the primary again. Each switch emits a `ModelFallback` event, adds an entry to `run.fallbacks` (`model`, `provider`, `next`, `next_provider`, `error`, `step`) and writes a `model_fallback` record to the gate's audit log, so a conversation that moved to another provider is on record. `run.model` names the model that answered last.

Errors that every model would repeat (a bad request, a context that is too long, a wrong key, a bug in a tool spec) are raised at once, as is any error after the kill-switch was engaged. `fallback_on=lambda exc: ...` replaces that rule; the default is `aeon.agents.is_transient`. When the last model fails, its error is raised.

The fallbacks have to speak the same API as the primary (Chat Completions or Messages); mixing them raises `ValueError` when the agent is built. Fields one provider adds to the conversation (`reasoning_details`, thinking blocks) are removed before it goes to the next model; a turn left empty by that is dropped. The tools, the `request=` fields and the gate stay the same whichever model answers, so keep `request=` to fields every fallback accepts. When every model fails, the `ModelFallback` events are still streamed before the error.

## Human approval

A `require_approval` rule makes a tool a `LIMIT`: the run pauses instead of running it.

```python
from aeon.axioms.builtin import require_approval

agent = Agent(model, [delete_file], gate=Gate([require_approval(["delete_file"])], mode="enforce"))
run = agent.run("Delete prod.db")
if run.status == "paused":
    print([c.name for c in run.pending])  # ['delete_file']
    run = agent.continue_run(run, approve=True)  # or approve={"delete_file": False}
```

`approval="deny"` refuses without pausing; `approval=lambda call: ...` decides inline. The yes applies to that one call only.

When a run pauses on more than one call, answer each one by its id, after looking at its arguments:

```python
answers = {call.call_id: ask(call.name, call.args) for call in run.pending}
run = agent.continue_run(run, approve=answers)
```

- A tool name works as a key too, but a yes that names more than one pending call raises `ValueError` and nothing runs. `approve=True` says yes to all of them. A call the mapping does not name is refused.
- A pause is resumed once. A second `continue_run`, at the same time or after a resumed stream was dropped, raises `ValueError`: the approved tool may have run already.
- `continue_run` answers the calls that are pending when you call it. If the run went on and paused again, `True` or a tool name says yes to the new call, so a server that can receive the same answer twice should answer by `call_id`: an old id refuses the new call.
- The pause is for the call the model made. If a tool takes a gated action inside and that action is held, the tool has already started, so the run does not pause: the model gets an error. Put `require_approval` on the outer tool.

(In `main`, not on PyPI yet. In 0.8.0 one yes can cover two calls to the same tool, and a run can be resumed twice.)

## Guardrails and hooks

A guardrail is a function `(text) -> reason | None` that checks the text going in or coming out. `None` lets it through; a reason stops the run.

```python
from aeon.agents import Agent, deny_pattern, max_length

agent = Agent(
    model,
    tools=[read_file],
    input_guardrails=[
        max_length(4000),
        deny_pattern(r"\b\d{3}-\d{2}-\d{4}\b", "looks like an SSN"),
    ],
    output_guardrails=[deny_pattern(r"sk-[A-Za-z0-9]{20,}", "looks like an API key")],
)
run = agent.run("...")
if run.stop_reason in ("input_rejected", "output_rejected"):
    print(run.rejection.guardrail, run.rejection.reason)
```

- **Input guardrails** check every user message of the turn (string content and text blocks) before the first model call. A rejection stops the run with `stop_reason="input_rejected"`, and no model is called. The rejected messages are removed from `run.messages`, and the rest of the conversation is kept, so a rejected message is not replayed as history, and `run.input` and the session keep a placeholder in its place.
- **Output guardrails** check the final answer before it is parsed or accepted. A rejection stops the run with `stop_reason="output_rejected"`, with no retry. `run.content` and `run.text` are `None`, the answer is replaced in `run.messages` together with the other fields of that message, such as the reasoning, and the session stores no output. An answer sent as a list of parts is read as the text of its parts, joined. With `output_schema` the guardrails see the answer as sent and, when it has JSON escapes it does not need, a second time without them, so `\u0073k-` is seen as `sk-`. Quotes, backslashes, line breaks and other control characters stay escaped in both.
- A guardrail that raises rejects the text: a check that could not run does not pass. Any return value other than `None` rejects, including `""` and `False`.
- Each rejection emits a `GuardrailTripped` event and writes a `guardrail` record to the gate's audit log, with the guardrail's name, the reason, and the length and a SHA-256 prefix of the text. The text itself is not recorded.
- Text the model writes next to a tool call is not checked, and tool results are not either. Guardrails are not a defence against prompt injection: a tool result can still steer the model, and what keeps it from acting on that is the gate, which checks every tool call.

`pre_hooks` and `post_hooks` are functions `(run) -> None`. Pre-run hooks are called once at the start of a run, before the input guardrails, and may change `run.messages`; an error raised by one propagates and ends the run there, with nothing stored and no post-run hook called. Post-run hooks are called once when the run ends, completed or stopped, after it is stored. They are not called when the run pauses for approval, only when `continue_run` finishes it. An error raised by a post-run hook is listed in `run.hook_errors` and written to the audit log as `hook_error`, and the other hooks still run, so the run is never lost.

In a team, a member stopped by a guardrail reports `[member stopped: input_rejected]` to the coordinator. Workflow function steps run no guardrails.

## Sessions and memory

```python
from aeon.agents import SqliteDb

agent = Agent(
    model,
    db=SqliteDb("agents.db"),
    add_history_to_context=True,  # earlier turns of the session
    num_history_runs=3,
    enable_agentic_memory=True,  # an update_user_memory tool, behind the gate
    add_datetime_to_context=True,
)
agent.run("I prefer short answers", session_id="s1", user_id="rick")
agent.run("What do I prefer?", session_id="s2", user_id="rick")  # from memory
```

The database stores prompts and answers in plain text: keep the file private.

History and session state are found by `session_id` alone, and memories by `user_id` alone. Æon does not check who is asking: whoever can choose a `session_id` reads that session. Take both ids from your own login, never from the request as it came.

### Session state

`session_state` is a JSON dict that belongs to a session: a shopping list, the step a form is on, a user's choices. A tool gets it by naming a `session_state` parameter.

```python
def add_item(item: str, session_state: dict) -> str:
    """Add an item to the shopping list."""
    session_state.setdefault("items", []).append(item)
    return f"added {item}"


agent = Agent(
    model,
    tools=[add_item],
    db=SqliteDb("agents.db"),
    session_state={"items": []},  # the default for a new session
    add_session_state_to_context=True,
)
run = agent.run("Add milk", session_id="s1")
run.session_state  # {"items": ["milk"]}
agent.run("And eggs", session_id="s1")  # starts from ["milk"]
```

- The model never sees or sets `session_state`. It is left out of the tool's schema and is passed after the gate has decided on the model's arguments. A call where the model sends `session_state` anyway is gated and recorded, and then the tool refuses it.
- A run starts from the stored state of the session (the agent's default for a session with nothing saved yet), then `run(..., session_state={...})` key by key. A key a tool deleted stays deleted, and a key added to the defaults later does not reach sessions that already have state: read it with `session_state.get(...)`. The state is saved when the run ends (completed or stopped) if it changed; a run whose input was rejected saves nothing. A paused run keeps its state, and it is saved once `continue_run` finishes the run. Without `db` and a session id the state lasts one run.
- Each change a tool makes writes a `session_state_change` audit record with the hashes before and after and the names of the keys that changed, never the values.
- If another run saved the same session while this one ran, this run's state is not saved: `run.session_state_conflict` is true and a `session_state_conflict` record is written. This also holds across processes sharing the database file, and for a paused run that another run saved over while it waited: read `run.session_state` and apply it yourself if you need it. State a tool left that JSON cannot hold, or a database that stays locked, is not saved either; the error goes to `run.hook_errors` and the run is kept.
- `add_session_state_to_context=True` puts the state in the instructions as a marked data block, with `<`, `>` and `&` escaped so a value cannot close the block, cut at 8 KB. Tools can write text there that the model then reads, so do not store untrusted text in state you show the model.
- A workflow run with `session_state=` hands the state from step to step and returns it in `out.session_state`. Team members do not share the coordinator's state.

## Structured output

```python
from dataclasses import dataclass


@dataclass
class Report:
    revenue: int
    costs: int


run = Agent(model, [read_file], output_schema=Report).run("Fill the report from q3.txt")
run.content  # Report(revenue=120, costs=80)
```

A dataclass, a Pydantic model or a JSON schema dict works. An invalid answer gets one retry; a second one stops the run with `stop_reason="bad_output"`.

## Events, debug and a terminal chat

```python
for event in agent.run("...", stream=True):
    print(event.event, event.data)  # RunStarted, ModelRequestCompleted, ToolCallBlocked, ...
```

### Token streaming

Add `stream_tokens=True` to get the answer as it is written. Each piece arrives as a `RunContent` event with the text in `event.data["delta"]`:

```python
from aeon.agents import RunEvent

for event in agent.run("Summarize notes.txt", stream=True, stream_tokens=True):
    if event.event is RunEvent.run_content:
        print(event.data["delta"], end="", flush=True)
```

- It works with `run`, `arun`, `continue_run` and `acontinue_run`, and needs `stream=True`.
- Tool calls still wait for the whole reply: the gate only judges complete arguments. A stream that ends inside a tool call (or before the Messages API's `message_stop`) raises `ProviderError` and nothing runs. A text-only reply that ends without a finish reason is accepted, because some compatible servers omit it.
- Text is sent in small batches: once 64 characters are waiting, or when a chunk arrives 50 ms or more after the last batch, and at the end of the stream. The check runs when a chunk arrives, so a short piece of text waits for the next chunk. With `output_guardrails` or an `output_schema`, no deltas are sent, because a delta cannot be taken back once it is out; the final answer arrives in the run as usual.
- The kill-switch and Safe State are checked after every chunk. The stream is closed, the text already received is still sent, and the partial turn is dropped from the history.
- If the first chunk fails, or the stream ends before sending any chunk, the next of the `fallback_models` is tried. After text has been sent, an error ends the run instead.
- Token counts come from the provider's usage chunk (requested from OpenAI and OpenRouter). When a stream has none, or reports zero tokens, the tokens are estimated at about four characters each, counted in `run.tokens` and the budget, and shown in `run.estimated_tokens`.
- The built-in clients read Server-Sent Events with the standard library. `openai.OpenAI`, `openai.AsyncOpenAI` and the `anthropic` clients work too.

`debug=True` (or `AEON_DEBUG_AGENT=1`) prints every step to stderr. `agent.cli_app()` is a terminal chat that asks for approvals at the prompt.

## Async

`arun` is the async `run`, with the same arguments and the same `RunOutput`. `acontinue_run` resumes a paused run, and `aprint_response` prints one.

```python
import asyncio


async def weather(city: str) -> str:
    """Current weather for a city."""
    ...


agent = Agent("openrouter:openai/gpt-4o-mini", tools=[weather])


async def main() -> None:
    runs = await asyncio.gather(*(agent.arun(f"Weather in {c}?") for c in ["Lisbon", "Oslo"]))
    async for event in agent.arun("Weather in Recife?", stream=True):
        print(event.event.value)


asyncio.run(main())
```

- Async clients (`openai.AsyncOpenAI`, `anthropic.AsyncAnthropic`) are awaited. The built-in HTTP clients and other sync clients run in a worker thread, so the event loop is not blocked.
- Async tools are awaited; sync tools run in a worker thread. Both go through the gate exactly as in `run`. `run` also accepts async tools, running each one to completion, but not from inside a running event loop.
- Hooks and the `approval` function may be `async def`; sync ones run in a worker thread. Guardrails are sync.
- An async client needs `arun`: `run` raises `RuntimeError` for one.
- If you stop reading `arun(stream=True)` early, close it with `contextlib.aclosing` so the run ends at once.
- Concurrent runs on one agent, or on one gate, keep apart: a human's approval applies to that one call only, and `update_user_memory` saves under the user of its own run, in the `db` of the agent that runs it, also when agents share a `ToolBox`.
- A cancelled run is not stored, and its post-run hooks are not called.
- `Team.arun` and `Workflow.arun` work the same way. A workflow awaits async function steps. A team keeps one `member_runs` list, so run a given team object one run at a time.

## Teams and workflows

```python
from aeon.agents import Step, Team, Workflow

bull = Agent(model, name="Bull", role="Make the case for.")
bear = Agent(model, name="Bear", role="Make the case against.")
team = Team([bull, bear], model, instructions="Hear both, then recommend.")
team.print_response("Should we adopt a monorepo?")

flow = Workflow([Step("Debate", team=team), Step("Brief", agent=writer)])
flow.run("Should we adopt a monorepo?").content
```

A team member is a tool of the coordinator (`delegate_to_bull`), so an axiom can deny a delegation and the kill-switch of the team's gate stops new delegations and every tool call of the members. The gate passed to `Team` is not passed to the members, and each member keeps its own gate. `Team(scope=..., scopes=...)` limits what the members may do, and can only narrow it: see [Delegated scope](../concepts/delegated-scope.md). A workflow stops at the first step that does not complete.

## Start a project

!!! note "Unreleased"
    `aeon agent create` is in `main` and not on PyPI yet.

```bash
aeon agent create my-agent
cd my-agent
python -m pytest        # offline: a scripted client plays the model
export OPENROUTER_API_KEY=...
python agent.py "Read todo.txt and do what it says."
aeon audit shadow-report
```

The command writes `agent.py`, `tools.py`, `aeon_axioms.py`, `aeon.toml`, `test_agent.py`, `README.md` and `.gitignore`. The tools work on an in-memory dictionary, and one of them deletes. The project starts in shadow mode, so the delete runs and the log records that a rule would have stopped it; with `mode = "enforce"` in `aeon.toml` it waits for your answer. If any of these files already exists, nothing is written unless you pass `--force`, which overwrites them.

## From the command line

```bash
export OPENROUTER_API_KEY=...
aeon agent run "Read notes.txt and do what it says." --tools tools.py \
  --model openai/gpt-4o-mini --mode enforce
```

The tools are the public functions of `tools.py` (or its `TOOLS` list); the gate comes from `aeon.toml`. See the [example](https://github.com/richardsonlima/aeon-core/tree/main/examples/agent_sdk) and the [roadmap](../roadmap/agent-sdk.md).
