# Escopo delegado

Um escopo delegado limita o que um agente pode fazer enquanto trabalha para outro, e só pode manter ou estreitar o que quem delegou pode. Um membro de um `Team` não recebe mais alcance do que o time tem, qualquer que seja o gate que use e o que um humano aprovou para a delegação.

## A regra

Um `Scope` é um valor imutável com nomes exatos de ferramenta (sem curingas):

| Campo | Significado |
|---|---|
| `tools` | As ferramentas permitidas. `None` quer dizer que este nível não tem lista de permitidas. |
| `deny` | Ferramentas nunca permitidas. Negar sempre vence. |
| `max_depth` | O nível de delegação mais fundo permitido. `None` é sem limite; `0` não permite delegar. |
| `max_calls` | O máximo de decisões que o gate pode tomar dentro do escopo, contando as bloqueadas. `None` é sem limite. |
| `mode` | O modo menos estrito dentro do escopo: `enforce` faz todo gate do contexto impor. |

As ferramentas que um escopo permite são `tools - deny`. `a.narrow(b)` intersecta as listas de permitidas, une as de negadas, fica com os menores limites e o modo mais estrito, então o resultado está dentro dos dois. `a.is_within(b)` diz se tudo o que `a` permite `b` também permite. `a.to_dict()` é uma forma canônica (nomes ordenados) que dois escopos iguais compartilham.

## Como é checado

```mermaid
flowchart LR
    T["Team(scope=..., scopes=...)"] -->|"delegate_to_m (gate do time)"| D["delegated(scope, agent='m')"]
    D --> S[("pilha de escopos<br/>numa ContextVar")]
    M["chamada de ferramenta do membro"] --> G["Gate.decide do membro"]
    S --> G
    G -->|"todo nível precisa permitir"| V{"veredicto"}
    V -->|"algum nível proíbe"| B["BLOCK: scope, scope-depth, scope-calls"]
    V -->|"todos permitem"| R["as outras regras do gate decidem"]
```

`delegated(scope, agent=..., gate=None)` empilha um nível numa pilha guardada numa `ContextVar`. Todo `Gate.decide` nesse contexto, seja qual for o gate, checa **todos** os níveis da pilha, dentro do mesmo tratamento de erro que bloqueia em caso de falha. Uma ação só é permitida quando todos os níveis a permitem, então um nível pode acrescentar restrições e nada abaixo dele pode tirar uma. Os achados usam os nomes de axioma `scope` (ferramenta fora do escopo), `scope-depth` (mais níveis que `max_depth`) e `scope-calls` (mais decisões que `max_calls`).

Os achados de escopo ignoram `approved`: aprovar uma delegação libera um `LIMIT` só naquela delegação, e as ações do próprio membro nascem sem aprovação, então nada que um humano aprovou para o coordenador chega ao membro.

O modo efetivo é o mais estrito entre o do gate e os dos níveis abertos, e o kill-switch de qualquer gate da pilha barra a ação. O kill-switch de outro gate barra a chamada mas não põe o agente em Safe State, então soltá-lo deixa o agente rodar de novo sem `reset`. Assim um time em `shadow` ainda pode ter o membro sob `enforce`: o modo do escopo, ou o do gate que delegou, vale para o gate do próprio membro.

## Com um time

```python
from aeon.agents import Agent, Team
from aeon.axioms import Gate, Scope

team = Team(
    [researcher, writer],
    model,
    gate=Gate(mode="shadow"),
    scope=Scope(deny=frozenset({"wire_transfer"})),  # teto de todos os membros
    scopes={"researcher": Scope(tools=frozenset({"search"}), max_calls=20)},
)
```

- `scope` é um teto para os membros, não para o coordenador, então as ferramentas `delegate_to_*` continuam chamáveis. O escopo de um membro é `scope.narrow(scopes[nome])`.
- `scopes` é indexado pelo nome do membro. Um nome que não é de membro levanta `ValueError`.
- `max_calls` no escopo de um time conta por membro durante a vida do objeto `Team`, somando as delegações: `Team(scope=Scope(max_calls=5))` permite cinco decisões por membro no total, não cinco por delegação. Crie um novo `Team` para um novo orçamento.
- Com qualquer um dos dois, o modo do gate do time também é o modo menos estrito para os membros.
- Sem nenhum dos dois, o comportamento é o de antes, exceto que o kill-switch do gate do time agora barra as chamadas de ferramenta de um membro, qualquer que seja o gate dele.
- Um bloco fora de um time funciona igual: `with delegated(Scope(...), agent="x", gate=my_gate): ...`. Abra em uma função comum ou numa corrotina, nunca em volta de um `yield`; dentro de um gerador levanta `RuntimeError`.

## Retomar um membro pausado

Um membro que pausa para aprovação é retomado pela execução do coordenador, fora do escopo dele: o nível se fecha quando a execução do membro termina. Se você o retoma por conta própria com `member.continue_run(...)`, abra o mesmo escopo em volta da chamada:

```python
with delegated(scope, agent=member.name, gate=team_gate):
    member.continue_run(paused_run)
```

Sem o bloco, a chamada retomada é limitada só pelo gate do próprio membro. O escopo ignora aprovação, então uma chamada aprovada fora do escopo continua bloqueada.

## No log de auditoria

Uma delegação aparece no log. As decisões de um membro dentro de um escopo são registradas com `boundary: "subagent"` e um digest `scope_sha256` dos escopos abertos, e um `Team` grava registros `delegation.start` e `delegation.end` em volta de cada execução de membro. Cada decisão nomeia o pai, então `aeon audit chain` reconstrói o caminho da chamada de um membro até a decisão do coordenador. Veja [Cadeia de delegação](audit-chain.md#cadeia-de-delegacao).

## Limites

O escopo vive no processo e no contexto que o abriu. Os [limites conhecidos](../known-limits.md) listam o que ele não cobre: chamadas que atravessam HTTP ou MCP, threads que uma ferramenta cria, um gate em `SHADOW` que só registra, o Safe State que um BLOCK causa e como um passo de `Workflow` o enxerga.
