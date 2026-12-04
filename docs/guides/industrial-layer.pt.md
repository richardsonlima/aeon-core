# Indústria: uma camada sobre o seu framework, ou a pilha inteira

Equipes que põem agentes de LLM perto de equipamentos normalmente já têm um framework: LangGraph ou LangChain, o SDK da OpenAI ou da Anthropic, Pydantic AI, LlamaIndex ou um loop próprio. O Æon não pede para trocar. O gate fica na frente das ferramentas, onde a decisão do agente vira comando, e as mesmas regras de planta valem seja quem for que conduz a conversa. Se você começa do zero, o Æon também pode ser a pilha inteira: loop do agente, aprovações, Safe State, log de auditoria, campanhas e painel de controle, sem nenhuma dependência de terceiros no núcleo.

Este guia roda as duas formas, de ponta a ponta, numa estação de bombeamento simulada. Ele usa [`examples/plant_layer`](https://github.com/richardsonlima/aeon-core/tree/main/examples/plant_layer) e funciona com o aeon-core 0.7.1 do PyPI.

## A política da planta

A estação tem uma bomba, uma válvula de descarga e um tanque. Um agente lê os sensores e propõe mudanças. Quatro regras em `plant_policy.py` decidem cada mudança antes de ela chegar ao equipamento:

| Regra | Veredito | O que barra |
|---|---|---|
| `pump_envelope` | BLOCK | velocidade da bomba fora de 0..2900 rpm (a especificação do motor) |
| `no_dead_heading` | BLOCK | fechar a válvula abaixo de 10 % com a bomba ligada |
| `step_needs_approval` | LIMIT | uma mudança de velocidade maior que 400 rpm num passo só |
| `setpoint_in_plan` | LIMIT | um setpoint do tanque fora do plano aprovado (40..80 %) |

As regras leem o estado da planta só da memória, então o caminho de decisão não faz I/O. Um gate e um log de auditoria atendem todas as integrações abaixo.

## 1. Rode os cinco caminhos offline

```bash
git clone https://github.com/richardsonlima/aeon-core.git
cd aeon-core/examples/plant_layer
uv run --with aeon-core python main.py
```

Cada caminho propõe as mesmas três mudanças: 1800 rpm (passo de 300 rpm, GO), 2300 rpm (passo de 500 rpm, LIMIT) e 3200 rpm (acima da especificação, BLOCK):

```text
== Æon on its own (aeon.agents.Agent, no other framework)
-> set_pump_speed({"rpm": 1800})
   pump set to 1800 rpm
-> set_pump_speed({"rpm": 2300}) needs approval
   -- paused for the operator; approved
-> set_pump_speed({"rpm": 3200}) BLOCKED
   Æon blocked this action: 3200 rpm is outside 0..2900 rpm; a 900 rpm step is above 400 rpm
[stopped: safe_state]

== Any Python framework (aeon.axioms.enforce around the tool function)
   set_pump_speed(1800) -> pump set to 1800 rpm
   set_pump_speed(2300) -> LIMIT, waiting for an operator: a 500 rpm step is above 400 rpm
   set_pump_speed(3200) -> BLOCK: 3200 rpm is outside 0..2900 rpm

== OpenAI tool calls (aeon.adapters.openai.run_tool_calls)
== Anthropic tool use (aeon.adapters.anthropic.run_tool_uses)
== LangChain / LangGraph tools (aeon.adapters.guard_tools)
   ...

decisions: 16 allowed: 6 denied: 10
agents in Safe State: aeon-agent, anthropic-agent, any-framework, langgraph-agent, openai-agent
audit chain: intact
```

## 2. Æon como camada sobre o seu framework

O seu framework continua com o loop, os prompts e o modelo. Você muda uma linha onde as ferramentas são entregues.

**LangGraph e LangChain.** `guard_tools` devolve os mesmos objetos de ferramenta com um `invoke` protegido, então o `ToolNode` e os testes de `isinstance` continuam funcionando ([guia](langgraph.md)):

```python
from langchain_core.tools import tool
from langgraph.prebuilt import ToolNode
from aeon.adapters import guard_tools

tools = guard_tools([tool(set_pump_speed), tool(set_valve)], gate=gate, agent="line-3")
node = ToolNode(tools, handle_tool_errors=True)  # a recusa volta ao modelo como ToolMessage
```

**SDK da OpenAI, ou qualquer servidor Chat Completions** (vLLM, Ollama, OpenRouter, Groq). Entregue a mensagem do assistente ao adaptador; as recusas voltam como mensagens de ferramenta ([guia](openai.md)):

```python
from aeon.adapters import ToolBox
from aeon.adapters.openai import run_tool_calls, tool_specs

box = ToolBox(gate=gate, agent="line-3")
for fn in (read_sensors, set_pump_speed, set_valve, set_setpoint):
    box.tool(fn)
resp = client.chat.completions.create(model=..., messages=messages, tools=tool_specs(box))
messages += [resp.choices[0].message, *run_tool_calls(resp, box)]
```

**SDK da Anthropic.** O mesmo com blocos `tool_use`; as recusas voltam com `is_error=True` ([guia](anthropic.md)):

```python
from aeon.adapters.anthropic import run_tool_uses, tool_specs

msg = client.messages.create(model=..., messages=messages, tools=tool_specs(box), max_tokens=1024)
messages += [
    {"role": "assistant", "content": msg.content},
    {"role": "user", "content": run_tool_uses(msg, box)},
]
```

**Qualquer framework que chama uma função Python** (Pydantic AI, LlamaIndex, um loop próprio). Envolva a função com `enforce`; a recusa levanta `ActionBlocked` (`ActionLimited` para um LIMIT), que você devolve ao modelo como texto ou deixa o framework reportar ([guia](plain-python.md)):

```python
from aeon.axioms import ActionBlocked, enforce

guarded = enforce(set_pump_speed, gate=gate, agent="line-3")


def set_speed(rpm: int) -> str:
    """Set the pump speed in rpm."""
    try:
        return guarded(rpm=rpm)
    except ActionBlocked as exc:
        return f"refused by the gate: {'; '.join(exc.decision.reasons)}"
```

**Uma pilha que não é Python** (um serviço Java ou Node, um gateway SCADA). Rode o runtime HTTP e pergunte antes de cada comando; em modo enforce respeite `allowed: false` ([guia](runtime.md)):

```bash
aeon runtime start
curl -s -X POST localhost:8787/v1/actions/evaluate \
  -H "Authorization: Bearer $(cat .aeon/runtime.token)" -H 'content-type: application/json' \
  -d '{"tool":"set_pump_speed","args":{"rpm":3200},"agent":"line-3"}'
```

## 3. Confira dentro dos frameworks de verdade

`frameworks_e2e.py` monta os objetos de cada framework e deixa o próprio framework chamar a ferramenta: um grafo LangGraph compilado com `ToolNode`, um agente Pydantic AI conduzido por `FunctionModel`, um `FunctionTool` do LlamaIndex e os tipos de mensagem dos SDKs da OpenAI e da Anthropic. Não usa modelo nem rede.

```bash
uv run --with aeon-core --with langchain-core --with langgraph --with pydantic-ai-slim \
    --with llama-index-core --with openai --with anthropic python frameworks_e2e.py
```

```text
PASS  LangGraph ToolNode: pump set to 1800 rpm | Error: ActionBlocked("Æon blocked 'set_pump_speed' (BLOCK): ...
PASS  Pydantic AI Agent: pump set to 1800 rpm | refused by the gate: 3200 rpm is outside 0..2900 rpm
PASS  LlamaIndex FunctionTool: pump set to 1800 rpm | BLOCK 3200 rpm is outside 0..2900 rpm
PASS  OpenAI SDK message: ... | pump set to 1800 rpm | Æon blocked this action: 3200 rpm is outside 0..2900 rpm
PASS  Anthropic SDK message: pump set to 1800 rpm | Æon blocked this action: 3200 rpm is outside 0..2900 rpm

5 passed, 0 failed, 0 skipped; audit chain intact
```

Cada checagem também confirma que o comando recusado nunca chegou à planta (a bomba fica em 1800 rpm). Um framework que não está instalado aparece como `SKIP`.

## 4. Æon como a pilha inteira

Sem outro framework, o `aeon.agents` roda o loop e tudo em volta. O que cada escolha entrega:

| | Camada sobre o seu framework | Æon sozinho |
|---|---|---|
| Gate em toda chamada de ferramenta, quatro vereditos | sim | sim |
| Safe State, kill switch | sim | sim |
| Log de auditoria encadeado, `aeon audit verify` | sim | sim |
| Aprovação humana para LIMIT | o seu framework pergunta e chama com `approved=True` (`ToolBox.call`) ou `continue_run` | embutida: a execução pausa, `continue_run(approve=...)` retoma |
| Loop do agente, sessões, memória | o seu framework | `Agent`, `SqliteDb`, estado de sessão |
| Streaming de tokens, modelos de fallback, guardrails | o seu framework | embutidos ([Construir um agente](agents.md)) |
| Times e workflows | o seu framework | `Team`, `Workflow` |
| Campanhas de caos contra o agente | sim, no agente simulado | sim |
| Runtime HTTP e painel de controle | sim | sim |
| Dependências de terceiros no núcleo | as do seu framework | nenhuma |

Um operador de planta mínimo só com o Æon:

```python
from aeon.agents import Agent
from plant_policy import TOOLS, build_gate

agent = Agent(
    "ollama:qwen2.5:7b",
    list(TOOLS),
    name="line-3",
    gate=build_gate(),
    instructions="You operate a pumping station. Change speed in small steps.",
)
agent.cli_app()  # chat no terminal; chamadas LIMIT são perguntadas no prompt
```

## 5. Teste o agente com falhas controladas

Antes de um agente chegar perto de equipamento, rode uma campanha: falhas são injetadas no agente simulado com execuções de controle, e o relatório traz detecção e falsos positivos com intervalos de confiança ([guia](campaigns.md)).

```bash
uv run --with aeon-core aeon chaos run "poisoned output" --runs 10 --controls 10
uv run --with aeon-core aeon report
```

## O que isto não cobre

- **A planta é simulada.** O exemplo mostra a integração e os vereditos, não o comportamento de equipamento real.
- **O Æon não é certificado por nenhuma norma** e não é um CLP de segurança nem um sistema instrumentado de segurança. Ele fica na frente dos comandos de supervisão que um agente propõe; as funções de proteção ficam na camada certificada delas. Veja [O que o gate não garante](../kb/what-it-does-not-guarantee.md).
- **Não há garantia de tempo real.** A latência medida está nos [benchmarks](../evidence/benchmarks.md), com a máquina em que foi medida.
- **As regras veem os argumentos e o estado que você entrega a elas.** Uma regra que lê o estado da planta precisa desse estado atualizado; mantenha-o na memória e atualize pelo seu caminho de dados, não pelo caminho de decisão.
