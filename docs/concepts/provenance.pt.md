# Procedência

!!! warning "Ainda não lançado"
    Ainda não lançado: está na `main`, não no PyPI.

O gate não controla o que o modelo lê. Uma ferramenta de um servidor MCP de terceiros pode devolver um texto que manda o modelo fazer algo que o usuário nunca pediu. A procedência deixa isso visível para o gate: depois que conteúdo não confiável entrou num run, toda ação seguinte desse run é decidida sabendo disso.

Há duas visões disso. O taint de contexto marca o run: depois de um resultado não confiável, `send_email` é marcado venham ou não os argumentos dele desse resultado. O taint de valor, desligado por padrão, marca os argumentos que repetem um pedaço desse conteúdo. Os dois são determinísticos: o mesmo run dá as mesmas marcas.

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

`provenance_guard(sensitive=(), *, on_context=ALERT, on_sensitive=LIMIT, on_value=None, same_origin_ok=True)`:

| Situação | Achado |
|---|---|
| Nenhum registro no contexto, ou nada não confiável nele | nenhum |
| Uma ferramenta de `sensitive`, depois de conteúdo não confiável | `on_sensitive` (`LIMIT`: a chamada espera uma pessoa) |
| A mesma chamada, aprovada por uma pessoa | `on_context` (uma aprovação nunca responde a `on_sensitive=BLOCK`) |
| Qualquer outra ação depois de conteúdo não confiável | `on_context` (`ALERT`: registrado, não para) |
| Uma ferramenta não sensível do servidor MCP que produziu todo o conteúdo não confiável | nenhum, com `same_origin_ok` |

O achado cita as fontes (`mcp:<servidor>/<ferramenta>`), nunca o conteúdo nem os valores dos argumentos. Sem lista de ferramentas sensíveis, a regra só alerta. `LIMIT` não leva o agente ao Safe State; passe `on_sensitive=Level.BLOCK` para a reação mais forte.

Um registro compartilhado (`provenance=ledger`) nunca zera: um agente que atende vários usuários com um só registro leva o taint de uma conversa para a próxima. Um agente chamado de dentro da ferramenta de outro agente (um membro de time) roda no contexto de quem chamou, então usa o registro dele quando não tem um próprio.

## Qual argumento veio do conteúdo

Só com o taint de contexto, toda chamada sensível depois de um resultado não confiável espera uma pessoa. `on_value` compara os argumentos com o conteúdo, então dá para reter só as chamadas que levam algo dele:

```python
gate.axioms.add(
    provenance_guard(
        ["send_email", "http_post"],
        on_sensitive="ALERT",  # depois de conteúdo não confiável: registrado
        on_value="LIMIT",  # um argumento repete esse conteúdo: espera uma pessoa
    )
)
```

Numa chamada que casa vale o maior dos dois níveis, então `on_value` sozinho nunca afrouxa a regra; baixar `on_sensitive`, como acima, afrouxa. É uma troca: um valor que o modelo reescreveu passa a ser alertado, não retido. Mantenha `on_sensitive="LIMIT"` quando uma chamada perdida custa mais que uma aprovação a mais.

O achado cita os argumentos e as fontes, nunca os valores: `arguments that repeat it: to (from mcp:tickets/get_ticket)`. Os achados em ferramentas não sensíveis também citam, e continuam em `on_context`.

O que conta como repetir o conteúdo:

- o valor inteiro, ou uma de suas linhas, quando aparece lá como linha, valor entre aspas ou palavra (8 letras ou mais, 4 dígitos ou mais, 7 caracteres ou mais quando misturado);
- um pedaço distintivo dentro de um valor maior: um e-mail, uma URL ou o host dela, um caminho, um identificador como `INV-2026-310`, uma palavra com hífen, um número de 5 dígitos ou mais.

Maiúsculas, formas de compatibilidade (letras de largura cheia), caracteres invisíveis, escapes JSON e entidades HTML no conteúdo são ignorados. Uma palavra comum dentro de uma frase não conta.

As instruções do agente e as mensagens do usuário no run são gravadas como texto confiável (`Ledger.add_trusted`), então um endereço que o usuário digitou não é marcado nem quando o ticket o repete. Um prompt escrito por um modelo não é confiável: a tarefa que um time passa a um membro, um run iniciado dentro da ferramenta de outro agente e todo passo de workflow depois do primeiro. Um turno anterior carregado da sessão também não.

Um argumento de texto longo, como o corpo de um resumo, costuma repetir o conteúdo, porque é essa a função dele. Para decidir por um argumento só, escreva a regra você mesmo:

```python
from aeon.axioms import axiom
from aeon.provenance import current_ledger


@axiom(on_violation="LIMIT", tools=["send_email"], gate=gate)
def recipient_not_from_content(action):
    ledger = current_ledger()
    if ledger is None or action.approved:
        return True
    return "to" not in ledger.match(action.args).args
```

## O que o registro guarda

Para cada conteúdo: a fonte, a origem (o servidor), um hash SHA-256, o tamanho e a decisão que o produziu. Nunca guarda o texto. Para comparar valores, guarda também um hash de cada pedaço, com uma chave aleatória que nunca é gravada em lugar nenhum e some com o registro; dois registros dão hashes diferentes para o mesmo texto. Cabem no máximo 256 entradas; depois disso ele conta o que descartou, e um registro que descartou entradas continua marcando toda ação, inclusive as da mesma origem. A comparação cobre no máximo 65.536 pedaços distintos; depois disso, todo argumento que ele não consegue liberar é marcado.

## O que isso não faz

Veja os limites conhecidos 46 a 49 e 55. O taint vale por run: turnos anteriores da sessão, o resultado de um membro de time entregue ao coordenador e o conteúdo que o host põe no prompt não são rastreados. O taint de contexto não diz qual argumento veio do conteúdo, então espere alertas em ações que não tinham nada a ver com ele. Um run sem taint não quer dizer que nada não confiável chegou ao modelo: só contam as fontes que gravam no registro. O taint de valor compara texto: um valor que o modelo parafraseou, codificou, traduziu ou montou a partir de partes não é marcado, então um argumento sem marca não prova que ele é do usuário.
