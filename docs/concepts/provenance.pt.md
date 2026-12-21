# Procedência

!!! warning "Ainda não lançado"
    Ainda não lançado: está na `main`, não no PyPI.

O gate não controla o que o modelo lê. Uma ferramenta de um servidor MCP de terceiros pode devolver um texto que manda o modelo fazer algo que o usuário nunca pediu. A procedência deixa isso visível para o gate: depois que conteúdo não confiável entrou num run, toda ação seguinte desse run é decidida sabendo disso.

Isso é taint de contexto. Ele marca o run, não um argumento: depois de um resultado não confiável, `send_email` é marcado venham ou não os argumentos dele desse resultado. A aproximação é por excesso, de propósito, e é determinística e testável.

## Como ligar

```python
from aeon.agents import Agent
from aeon.axioms import Gate
from aeon.axioms.builtin import provenance_guard
from aeon.mcp import GatedMcp

gate = Gate(mode="enforce")
gate.axioms.add(provenance_guard(["send_email", "http_post"]))  # as ferramentas sensíveis

tickets = GatedMcp(session, server="tickets", gate=gate)  # trust="untrusted" por padrão
await tickets.refresh()

agent = Agent(
    "openrouter:openai/gpt-4o-mini",
    tools=[*tickets.tools(), send_email],
    gate=gate,
    provenance=True,  # um registro por run
)
run = agent.run("Resuma o ticket 7")
run.provenance.taint().sources  # ('mcp:tickets/get_ticket',)
```

- `Agent(provenance=True)` abre um `Ledger` novo a cada run; `provenance=ledger` usa o mesmo registro em todos os runs. As chamadas de ferramenta são decididas com o registro no contexto, em `run` e `arun`. `run.provenance` é o registro do run.
- `GatedMcp(trust="untrusted")`, o padrão, grava no registro todo resultado do servidor, inclusive os de erro e o texto de um erro levantado. `trust="trusted"` não grava nada.
- Fora de um agente, `with aeon.provenance.tracking() as ledger:` faz o mesmo para qualquer código, e `ledger.add_untrusted(texto, source="...")` grava conteúdo de qualquer origem.

## A regra

`provenance_guard(sensitive=(), *, on_context=ALERT, on_sensitive=LIMIT, same_origin_ok=True)`:

| Situação | Achado |
|---|---|
| Nenhum registro no contexto, ou nada não confiável nele | nenhum |
| Uma ferramenta de `sensitive`, depois de conteúdo não confiável | `on_sensitive` (`LIMIT`: a chamada espera uma pessoa) |
| A mesma chamada, aprovada por uma pessoa | `on_context` (uma aprovação nunca responde a `on_sensitive=BLOCK`) |
| Qualquer outra ação depois de conteúdo não confiável | `on_context` (`ALERT`: registrado, não para) |
| Uma ferramenta não sensível do servidor MCP que produziu todo o conteúdo não confiável | nenhum, com `same_origin_ok` |

O achado cita as fontes (`mcp:<servidor>/<ferramenta>`), nunca o conteúdo nem os valores dos argumentos. Sem lista de ferramentas sensíveis, a regra só alerta. `LIMIT` não leva o agente ao Safe State; passe `on_sensitive=Level.BLOCK` para a reação mais forte.

Um registro compartilhado (`provenance=ledger`) nunca zera: um agente que atende vários usuários com um só registro leva o taint de uma conversa para a próxima. Um agente chamado de dentro da ferramenta de outro agente (um membro de time) roda no contexto de quem chamou, então usa o registro dele quando não tem um próprio.

## O que o registro guarda

Para cada conteúdo: a fonte, a origem (o servidor), um hash SHA-256, o tamanho e a decisão que o produziu. Nunca guarda o texto. Cabem no máximo 256 entradas; depois disso ele conta o que descartou, e um registro que descartou entradas continua marcando toda ação, inclusive as da mesma origem.

## O que isso não faz

Veja os limites conhecidos 46 a 49. O taint vale por run: turnos anteriores da sessão, o resultado de um membro de time entregue ao coordenador e o conteúdo que o host põe no prompt não são rastreados. Ele não diz qual argumento veio do conteúdo, então espere alertas em ações que não tinham nada a ver com ele. Um run sem taint não quer dizer que nada não confiável chegou ao modelo: só contam as fontes que gravam no registro. O taint de valor, que compara os argumentos com o conteúdo, vem numa versão futura.
