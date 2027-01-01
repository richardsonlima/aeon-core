# Construir um agente

O `aeon.agents` constrói e roda agentes de LLM cujas chamadas de ferramenta passam todas pelo gate. Não precisa de SDK de provedor: os clientes usam só a biblioteca padrão. Uma chamada bloqueada volta ao modelo como texto, um `BLOCK` põe o agente em Safe State e para o loop, e toda decisão vai para o log de auditoria.

## O menor agente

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

Ferramentas são funções simples: a assinatura vira o JSON schema e a primeira linha da docstring vira a descrição. `run()` devolve um `RunOutput` com `content`, `status` (`completed`, `paused`, `stopped`), `stop_reason`, `tool_calls` (cada uma com `blocked`), `tokens`, `duration_s` e as `messages` completas.

## Modelos

`model` é `provedor:modelo`. A chave vem do ambiente.

| Provedor | Exemplo | Chave |
|---|---|---|
| OpenRouter | `openrouter:openai/gpt-4o-mini` | `OPENROUTER_API_KEY` |
| OpenAI | `openai:gpt-4o-mini` | `OPENAI_API_KEY` |
| Anthropic | `anthropic:claude-haiku-5.5` | `ANTHROPIC_API_KEY` |
| Groq | `groq:llama-3.1-8b-instant` | `GROQ_API_KEY` |
| Ollama | `ollama:qwen2.5:3b` | nenhuma |
| Qualquer servidor Chat Completions | `resolve_model("compatible:m", base_url=...)` | `OPENAI_API_KEY`, opcional |

Também dá para passar um cliente de SDK oficial: `Agent("gpt-4o-mini", tools, client=openai.OpenAI())`. Os campos de raciocínio que o provedor devolve (`reasoning_details`) voltam sem alteração.

### Modelos de reserva

`fallback_models` lista modelos para tentar, em ordem, quando uma requisição falha com um erro transitório: servidor fora do ar, timeout, HTTP 404 (o modelo saiu ou não tem endpoint para a requisição), 408, 429 ou 5xx.

```python
agent = Agent(
    "openrouter:openai/gpt-4o-mini",
    tools=[read_file],
    fallback_models=["openrouter:qwen/qwen3-32b", "groq:llama-3.1-8b-instant"],
)
```

Quando um modelo de reserva responde, a execução fica nele; a próxima execução começa de novo pelo principal. Cada troca emite um evento `ModelFallback`, entra em `run.fallbacks` (`model`, `provider`, `next`, `next_provider`, `error`, `step`) e grava um registro `model_fallback` no log de auditoria do gate, então uma conversa que foi para outro provedor fica registrada. `run.model` diz qual modelo respondeu por último.

Erros que todo modelo repetiria (requisição inválida, contexto longo demais, chave errada, bug na especificação de uma ferramenta) são levantados na hora, assim como qualquer erro depois que o kill-switch foi acionado. `fallback_on=lambda exc: ...` troca essa regra; o padrão é `aeon.agents.is_transient`. Se o último modelo falhar, o erro dele é levantado.

Os modelos de reserva precisam falar a mesma API do principal (Chat Completions ou Messages); misturar levanta `ValueError` ao construir o agente. Campos que um provedor acrescenta à conversa (`reasoning_details`, blocos de thinking) são removidos antes de ela ir para o próximo modelo; um turno que fique vazio com isso sai da conversa. As ferramentas, os campos de `request=` e o gate são os mesmos, qualquer que seja o modelo que responda, então use em `request=` só campos que todo modelo de reserva aceita. Se todos os modelos falharem, os eventos `ModelFallback` ainda saem no stream antes do erro.

## Aprovação humana

Uma regra `require_approval` transforma a ferramenta num `LIMIT`: a execução pausa em vez de rodá-la.

```python
from aeon.axioms.builtin import require_approval

agent = Agent(model, [delete_file], gate=Gate([require_approval(["delete_file"])], mode="enforce"))
run = agent.run("Delete prod.db")
if run.status == "paused":
    print([c.name for c in run.pending])  # ['delete_file']
    run = agent.continue_run(run, approve=True)  # ou approve={"delete_file": False}
```

`approval="deny"` recusa sem pausar; `approval=lambda call: ...` decide na hora. O sim vale só para aquela chamada.

Quando uma execução pausa em mais de uma chamada, responda cada uma pelo id dela, depois de olhar os argumentos:

```python
answers = {call.call_id: ask(call.name, call.args) for call in run.pending}
run = agent.continue_run(run, approve=answers)
```

- O nome da ferramenta também serve de chave, mas um sim que vale para mais de uma chamada pendente gera `ValueError` e nada roda. `approve=True` diz sim a todas. Uma chamada que o mapa não cita é recusada.
- Uma pausa é retomada uma vez. Um segundo `continue_run`, ao mesmo tempo ou depois de um stream retomado que foi abandonado, gera `ValueError`: a ferramenta aprovada pode já ter rodado.
- `continue_run` responde às chamadas pendentes no momento em que você o chama. Se a execução seguiu e pausou de novo, `True` ou um nome de ferramenta diz sim à chamada nova, então um servidor que pode receber a mesma resposta duas vezes deve responder por `call_id`: um id antigo recusa a chamada nova.
- A pausa é para a chamada que o modelo fez. Se uma ferramenta toma por dentro uma ação controlada e essa ação é retida, a ferramenta já começou, então a execução não pausa: o modelo recebe um erro. Ponha o `require_approval` na ferramenta de fora.

(Na `main`, ainda não no PyPI. Na 0.8.0 um sim pode valer para duas chamadas da mesma ferramenta, e uma execução pode ser retomada duas vezes.)

## Guardrails e hooks

Um guardrail é uma função `(texto) -> motivo | None` que confere o texto que entra ou sai. `None` deixa passar; um motivo para a execução.

```python
from aeon.agents import Agent, deny_pattern, max_length

agent = Agent(
    model,
    tools=[read_file],
    input_guardrails=[
        max_length(4000),
        deny_pattern(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b", "parece um CPF"),
    ],
    output_guardrails=[deny_pattern(r"sk-[A-Za-z0-9]{20,}", "parece uma chave de API")],
)
run = agent.run("...")
if run.stop_reason in ("input_rejected", "output_rejected"):
    print(run.rejection.guardrail, run.rejection.reason)
```

- **Guardrails de entrada** conferem toda mensagem de usuário do turno (conteúdo em texto e blocos de texto) antes da primeira chamada ao modelo. Uma recusa para a execução com `stop_reason="input_rejected"`, sem chamar modelo nenhum. As mensagens recusadas saem de `run.messages`, e o resto da conversa fica, para que uma mensagem recusada não volte como histórico, e `run.input` e a sessão guardam um marcador no lugar dele.
- **Guardrails de saída** conferem a resposta final antes de ela ser interpretada ou aceita. Uma recusa para a execução com `stop_reason="output_rejected"`, sem nova tentativa. `run.content` e `run.text` ficam `None`, a resposta é trocada em `run.messages` junto com os outros campos daquela mensagem, como o raciocínio, e a sessão não guarda saída. Uma resposta enviada como lista de partes é lida como o texto das partes, em sequência. Com `output_schema`, os guardrails veem a resposta como veio e, quando ela tem escapes JSON desnecessários, uma segunda vez sem eles, então `\u0073k-` é visto como `sk-`. Aspas, barras invertidas, quebras de linha e outros caracteres de controle continuam escapados nas duas.
- Um guardrail que levanta erro recusa o texto: uma checagem que não rodou não aprova. Qualquer retorno diferente de `None` recusa, inclusive `""` e `False`.
- Cada recusa emite um evento `GuardrailTripped` e grava um registro `guardrail` no log de auditoria do gate, com o nome do guardrail, o motivo, o tamanho e um prefixo SHA-256 do texto. O texto em si não é gravado.
- O texto que o modelo escreve junto de uma chamada de ferramenta não é conferido, nem os resultados das ferramentas. Guardrails não protegem contra injeção de prompt: um resultado de ferramenta ainda pode desviar o modelo, e o que o impede de agir com base nisso é o gate, que confere toda chamada de ferramenta.

`pre_hooks` e `post_hooks` são funções `(run) -> None`. Os hooks de início rodam uma vez no começo da execução, antes dos guardrails de entrada, e podem mudar `run.messages`; um erro num deles se propaga e encerra a execução ali, sem gravar nada e sem chamar hook de fim. Os hooks de fim rodam uma vez quando a execução termina, concluída ou parada, depois de ela ser gravada. Não rodam quando a execução pausa para aprovação, só quando `continue_run` a termina. Um erro num hook de fim entra em `run.hook_errors` e no log de auditoria como `hook_error`, e os outros hooks ainda rodam, então a execução nunca se perde.

Num time, um membro parado por um guardrail informa `[member stopped: input_rejected]` ao coordenador. Passos de função de um workflow não rodam guardrails.

## Sessões e memória

```python
from aeon.agents import SqliteDb

agent = Agent(
    model,
    db=SqliteDb("agents.db"),
    add_history_to_context=True,  # turnos anteriores da sessão
    num_history_runs=3,
    enable_agentic_memory=True,  # uma ferramenta update_user_memory, atrás do gate
    add_datetime_to_context=True,
)
agent.run("I prefer short answers", session_id="s1", user_id="rick")
agent.run("What do I prefer?", session_id="s2", user_id="rick")  # pela memória
```

O banco guarda prompts e respostas em texto puro: mantenha o arquivo privado.

O histórico e o estado da sessão são encontrados só pelo `session_id`, e as memórias só pelo `user_id`. O Æon não confere quem está pedindo: quem puder escolher um `session_id` lê aquela sessão. Tire os dois ids do seu próprio login, nunca do pedido como ele chegou.

### Estado da sessão

`session_state` é um dict JSON que pertence a uma sessão: uma lista de compras, a etapa em que um formulário está, as escolhas de um usuário. Uma ferramenta recebe esse dict quando declara um parâmetro `session_state`.

```python
def add_item(item: str, session_state: dict) -> str:
    """Add an item to the shopping list."""
    session_state.setdefault("items", []).append(item)
    return f"added {item}"


agent = Agent(
    model,
    tools=[add_item],
    db=SqliteDb("agents.db"),
    session_state={"items": []},  # o padrão de uma sessão nova
    add_session_state_to_context=True,
)
run = agent.run("Add milk", session_id="s1")
run.session_state  # {"items": ["milk"]}
agent.run("And eggs", session_id="s1")  # começa de ["milk"]
```

- O modelo nunca vê nem define `session_state`. Ele fica fora do schema da ferramenta e é passado depois que o gate decidiu sobre os argumentos do modelo. Se o modelo mandar `session_state` mesmo assim, a chamada passa pelo gate e é registrada, e a ferramenta recusa.
- Uma execução começa do estado gravado da sessão (o padrão do agente, numa sessão sem nada gravado), depois de `run(..., session_state={...})`, chave por chave. Uma chave que uma ferramenta apagou continua apagada, e uma chave acrescentada depois aos padrões não chega às sessões que já têm estado: leia com `session_state.get(...)`. O estado é gravado quando a execução termina (concluída ou parada), se mudou; uma execução com a entrada rejeitada não grava nada. Uma execução pausada mantém o estado, e ele é gravado quando `continue_run` termina a execução. Sem `db` e sem id de sessão, o estado dura uma execução.
- Cada mudança que uma ferramenta faz grava um registro de auditoria `session_state_change` com os hashes de antes e depois e os nomes das chaves que mudaram, nunca os valores.
- Se outra execução gravou a mesma sessão enquanto esta rodava, o estado desta não é gravado: `run.session_state_conflict` fica verdadeiro e um registro `session_state_conflict` é gravado. Isso vale também entre processos que usam o mesmo arquivo de banco, e para uma execução pausada que outra execução gravou por cima enquanto esperava: leia `run.session_state` e aplique você mesmo se precisar. Um estado que o JSON não consegue guardar, ou um banco que continua travado, também não é gravado; o erro vai para `run.hook_errors` e a execução é mantida.
- `add_session_state_to_context=True` põe o estado nas instruções como um bloco de dados marcado, com `<`, `>` e `&` escapados para um valor não fechar o bloco, cortado em 8 KB. Ferramentas podem escrever ali texto que o modelo depois lê, então não guarde texto não confiável num estado que você mostra ao modelo.
- Um workflow rodado com `session_state=` passa o estado de etapa em etapa e o devolve em `out.session_state`. Os membros de um time não compartilham o estado do coordenador.

## Saída estruturada

```python
from dataclasses import dataclass


@dataclass
class Report:
    revenue: int
    costs: int


run = Agent(model, [read_file], output_schema=Report).run("Fill the report from q3.txt")
run.content  # Report(revenue=120, costs=80)
```

Serve uma dataclass, um modelo Pydantic ou um dict de JSON schema. Uma resposta inválida ganha uma nova tentativa; a segunda para a execução com `stop_reason="bad_output"`.

## Eventos, debug e chat no terminal

```python
for event in agent.run("...", stream=True):
    print(event.event, event.data)  # RunStarted, ModelRequestCompleted, ToolCallBlocked, ...
```

### Streaming de tokens

Acrescente `stream_tokens=True` para receber a resposta enquanto ela é escrita. Cada pedaço chega num evento `RunContent`, com o texto em `event.data["delta"]`:

```python
from aeon.agents import RunEvent

for event in agent.run("Summarize notes.txt", stream=True, stream_tokens=True):
    if event.event is RunEvent.run_content:
        print(event.data["delta"], end="", flush=True)
```

- Funciona com `run`, `arun`, `continue_run` e `acontinue_run`, e exige `stream=True`.
- As chamadas de ferramenta continuam esperando a resposta inteira: o gate só julga argumentos completos. Um stream que termina no meio de uma chamada de ferramenta (ou antes do `message_stop` da Messages API) levanta `ProviderError`, e nada é executado. Uma resposta só de texto que termina sem motivo de término é aceita, porque alguns servidores compatíveis o omitem.
- O texto sai em lotes pequenos: quando há 64 caracteres esperando, ou quando um pedaço chega 50 ms ou mais depois do último lote, e no fim do stream. A conferência acontece quando um pedaço chega, então um trecho curto de texto espera o próximo pedaço. Com `output_guardrails` ou `output_schema`, nenhum delta é enviado, porque um delta não pode ser desfeito depois de enviado; a resposta final chega no run como sempre.
- O kill-switch e o Safe State são conferidos a cada pedaço. O stream é fechado, o texto já recebido ainda é enviado e o turno parcial sai do histórico.
- Se o primeiro pedaço falhar, ou o stream terminar sem enviar nenhum pedaço, o próximo dos `fallback_models` é tentado. Depois que algum texto já saiu, um erro encerra o run.
- A contagem de tokens vem do pedaço de uso do provedor (pedido à OpenAI e ao OpenRouter). Quando o stream não traz uso, ou informa zero tokens, os tokens são estimados em cerca de quatro caracteres cada, entram em `run.tokens` e no orçamento, e aparecem em `run.estimated_tokens`.
- Os clientes embutidos leem Server-Sent Events com a biblioteca padrão. `openai.OpenAI`, `openai.AsyncOpenAI` e os clientes `anthropic` também funcionam.

`debug=True` (ou `AEON_DEBUG_AGENT=1`) mostra cada etapa no stderr. `agent.cli_app()` é um chat no terminal que pede as aprovações no prompt.

## Async

`arun` é o `run` assíncrono, com os mesmos argumentos e o mesmo `RunOutput`. `acontinue_run` retoma uma execução pausada, e `aprint_response` imprime uma.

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

- Clientes async (`openai.AsyncOpenAI`, `anthropic.AsyncAnthropic`) são aguardados. Os clientes HTTP embutidos e outros clientes síncronos rodam numa thread, então o event loop não trava.
- Ferramentas async são aguardadas; ferramentas síncronas rodam numa thread. As duas passam pelo gate exatamente como no `run`. O `run` também aceita ferramentas async e roda cada uma até o fim, mas não de dentro de um event loop em execução.
- Hooks e a função `approval` podem ser `async def`; os síncronos rodam numa thread de trabalho. Guardrails são síncronos.
- Um cliente assíncrono exige `arun`: `run` levanta `RuntimeError` com ele.
- Se você parar de ler `arun(stream=True)` no meio, feche com `contextlib.aclosing` para a execução terminar na hora.
- Execuções concorrentes no mesmo agente, ou no mesmo gate, não se misturam: a aprovação de uma pessoa vale só para aquela chamada, e `update_user_memory` grava para o usuário da própria execução, no `db` do agente que a executa, também quando agentes compartilham uma `ToolBox`.
- Uma execução cancelada não é gravada, e os hooks de fim dela não rodam.
- `Team.arun` e `Workflow.arun` funcionam do mesmo jeito. Um workflow aguarda passos de função async. Um time guarda uma única lista `member_runs`, então rode um mesmo objeto de time uma execução por vez.

## Times e workflows

```python
from aeon.agents import Step, Team, Workflow

bull = Agent(model, name="Bull", role="Make the case for.")
bear = Agent(model, name="Bear", role="Make the case against.")
team = Team([bull, bear], model, instructions="Hear both, then recommend.")
team.print_response("Should we adopt a monorepo?")

flow = Workflow([Step("Debate", team=team), Step("Brief", agent=writer)])
flow.run("Should we adopt a monorepo?").content
```

Um membro do time é uma ferramenta do coordenador (`delegate_to_bull`), então um axioma pode negar uma delegação e o kill-switch do gate do time para novas delegações e toda chamada de ferramenta dos membros. O gate passado ao `Team` não é repassado aos membros, e cada membro mantém o seu. `Team(scope=..., scopes=...)` limita o que os membros podem fazer, e só pode estreitar: veja [Escopo delegado](../concepts/delegated-scope.md). Um workflow para no primeiro passo que não conclui.

## Começar um projeto

!!! note "Ainda não lançado"
    `aeon agent create` está na `main` e ainda não está no PyPI.

```bash
aeon agent create my-agent
cd my-agent
python -m pytest        # offline: um cliente roteirizado faz o papel do modelo
export OPENROUTER_API_KEY=...
python agent.py "Read todo.txt and do what it says."
aeon audit shadow-report
```

O comando grava `agent.py`, `tools.py`, `aeon_axioms.py`, `aeon.toml`, `test_agent.py`, `README.md` e `.gitignore`. As ferramentas trabalham num dicionário em memória, e uma delas apaga. O projeto começa em modo shadow: a exclusão roda e o log registra que uma regra a teria parado; com `mode = "enforce"` no `aeon.toml` ela espera a sua resposta. Se algum desses arquivos já existir, nada é gravado, a menos que você passe `--force`, que os sobrescreve.

## Pela linha de comando

```bash
export OPENROUTER_API_KEY=...
aeon agent run "Read notes.txt and do what it says." --tools tools.py \
  --model openai/gpt-4o-mini --mode enforce
```

As ferramentas são as funções públicas de `tools.py` (ou a lista `TOOLS` dele); o gate vem do `aeon.toml`. Veja o [exemplo](https://github.com/richardsonlima/aeon-core/tree/main/examples/agent_sdk) e o [roteiro](../roadmap/agent-sdk.md).
