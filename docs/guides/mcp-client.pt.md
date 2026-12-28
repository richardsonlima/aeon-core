# Proteger as ferramentas de um servidor MCP

!!! warning "Ainda não lançado"
    Ainda não lançado: está na `main`, não no PyPI.

`aeon.mcp.GatedMcp` coloca o gate na frente das ferramentas de um servidor MCP de terceiros e fixa (pin) o que cada ferramenta diz sobre si mesma (nome, descrição, anotações e schemas). Usa só a biblioteca padrão: não importa o pacote `mcp`, então funciona com qualquer sessão de cliente que tenha duas corrotinas, `list_tools()` e `call_tool(name, arguments)`. O `mcp.Client` da v2 (campos em snake_case) e o `ClientSession` da v1 (campos em camelCase) servem.

## O que faz

- Cada ferramenta do servidor vira uma função chamada `<servidor>__<ferramenta>`. Uma chamada é decidida pelo gate como uma `Action` com `boundary="mcp"` antes de a ferramenta do servidor rodar. Um `BLOCK`, ou um `LIMIT` que ninguém aprovou, em modo enforce, significa que o servidor nunca é chamado.
- O modelo vê a descrição completa do servidor e o `inputSchema` dele, não uma assinatura derivada do Python.
- A descrição e os schemas de cada ferramenta recebem um hash e são comparados com o que você aprovou antes. Uma mudança fica no log de auditoria (`mcp.pin_drift`) e, com o axioma de `axioms()`, vira um achado na chamada.

## Uso

```python
import asyncio
from aeon.axioms import Gate
from aeon.mcp import GatedMcp, PinStore

pins = PinStore.load("aeon-mcp.lock.json")  # arquivo ausente = repositório vazio
gate = Gate(mode="shadow")  # shadow primeiro, como no resto


async def main(session) -> None:  # qualquer sessão com list_tools / call_tool
    mcp = GatedMcp(
        session,
        server="files",  # [A-Za-z0-9_.-], sem "__", sem terminar em "_"
        gate=gate,
        pins=pins,
        pin_policy="record",  # ou "lock"
        allow={"read_file", "list_dir"},  # opcional; deny={...} vence allow
    )
    for spec in mcp.axioms():  # sem isto a deriva é registrada, mas nenhum veredito vem
        gate.axioms.add(spec)
    for change in await mcp.refresh():  # lista, calcula o hash, compara, emite eventos
        print(change.kind, change.tool, change.changed)
    pins.save()  # guarda o que foi registrado

    # ferramentas para Agent(...), ou um ToolBox para os adaptadores OpenAI e Anthropic
    agent_tools = mcp.tools()
    box = mcp.toolbox()
```

`tools()` e `toolbox()` devolvem funções que funcionam no caminho síncrono (`agent.run`, `box.call`) e no assíncrono (`agent.arun`, `box.acall`). O caminho síncrono roda a chamada ao servidor no event loop onde `refresh()` rodou por último, se esse loop ainda estiver rodando em outra thread, e senão num loop numa thread própria. Uma sessão fica presa ao loop que a abriu, então abra a sessão e chame `refresh()` no loop que você vai usar. `close()` para a thread; não fecha a sua sessão. O wrapper não põe tempo limite na chamada ao servidor: um servidor que nunca responde deixa quem chamou esperando, então dê à sessão um tempo limite de leitura.

As funções decidem sozinhas, então uma chamada feita por um `Agent` ou um `ToolBox` é decidida duas vezes: pelo gate de quem chama e pelo do wrapper (podem ser o mesmo gate). As duas decisões levam `boundary="mcp"`, e a aprovação humana da chamada de fora vale para a de dentro só quando a ação de fora é da mesma ferramenta, na fronteira `mcp`, com os mesmos argumentos, seja qual for o nome de agente de cada uma. A decisão de dentro leva o `agent` dado ao `GatedMcp` (`"default"` se nenhum), e o Safe State é guardado por nome de agente, então passe ali o nome do seu agente. Espere dois registros de decisão por chamada no log de auditoria.

Uma função entregue antes de um `refresh()` que tirou a ferramenta dela (removida pelo servidor ou rejeitada pelas checagens abaixo) nunca chega ao servidor: o gate marca a chamada (em `drift_level` com `lock`, `ALERT` com `record`) e o próprio wrapper devolve um texto de erro, mesmo sem o axioma. O texto de um resultado do servidor é cortado em 200 000 caracteres, com uma nota dizendo o tamanho original.

## Políticas de pin

| Política | Primeira vez que a ferramenta aparece | O hash difere do pin |
|---|---|---|
| `record` (padrão) | Fixada e registrada (`mcp.pin`). Confiança no primeiro uso. | `mcp.pin_drift` e um achado `ALERT` em cada chamada. A ferramenta continua disponível. |
| `lock` | Não é fixada (`mcp.unpinned`). Achado em `unpinned_level` (padrão `LIMIT`). | `mcp.pin_drift` e um achado em `drift_level` (padrão `LIMIT`). |

`record` detecta a mudança e nunca impede a chamada: o modelo lê a descrição nova e a chamada segue com um `ALERT`. No modo `lock`, com o gate em `enforce`, uma ferramenta sem pin ou que mudou também sai de `tools()` e `toolbox()`. Em shadow ela fica e o gate só registra o achado. `LIMIT` põe a chamada no caminho de aprovação e não leva o agente ao Safe State; passe `drift_level=Level.BLOCK` se quiser a reação mais forte.

Um pin é o par `desc_sha256` (nome, título, descrição, anotações) e `schema_sha256` (schema de entrada e de saída), cada um o SHA-256 de um JSON canônico. A ordem das chaves, a ordem das ferramentas numa listagem e `1` contra `1.0` não mudam o hash; qualquer outra mudança no texto muda, inclusive um espaço a mais ou uma letra parecida. Os campos `_meta`, `icons` e de cache não são lidos. As anotações ficam registradas no pin e nunca afrouxam uma decisão.

## O arquivo de lock

`PinStore` guarda um arquivo JSON (`aeon-mcp.lock.json` por convenção) com, para cada servidor e ferramenta, os dois hashes e a definição aprovada inteira. Ele é escrito num arquivo temporário e movido para o lugar. Uma entrada cujos hashes não batem com a definição guardada conta como sem pin e aparece em `store.invalid`, e `record` não a fixa de novo: ela fica sem pin (`mcp.unpinned` com `reason: invalid_pin`) até você aprovar; um arquivo que não é JSON válido levanta `ValueError` e nunca é lido como uma aprovação vazia.

Para aceitar uma mudança, veja `pins.diff()`, depois `pins.approve("files", ["read_file"])` e `pins.save()`. A aprovação vale na chamada seguinte, sem nova listagem.

Cada entrada também diz se uma pessoa a revisou: `reviewed` é falso para um pin feito na primeira vez que a ferramenta foi vista, com `record`, e verdadeiro depois de `approve` ou `review`. `pins.unreviewed()` lista os pins que ninguém revisou, e `pins.review("files", ["read_file"])` os marca como revisados sem mudar a definição. A marca é informação para o operador, não uma checagem: quem pode escrever o arquivo de lock também pode mudá-la (limite conhecido 44).

## Conferir os argumentos

`mcp.axioms(schema_level=Level.LIMIT)` acrescenta uma segunda regra, `mcp-schema:<servidor>`, que confere os argumentos de cada chamada contra o esquema de entrada que o servidor declarou para a ferramenta, antes de a chamada chegar ao servidor. Argumentos que quebram o esquema (tipo errado, propriedade obrigatória faltando, valor fora da faixa ou fora do `enum`, propriedade que o esquema proíbe) recebem `schema_level`; uma propriedade que o esquema não declara nem proíbe recebe `extra_level` (`ALERT` por padrão, `None` para deixar passar). O motivo diz o caminho e o que era esperado, nunca o valor. Fica desligada por padrão.

A conferência cobre `type`, `enum`, `const`, `properties`, `required`, `additionalProperties`, `items`, as palavras de tamanho e de faixa, `uniqueItems`, `allOf`, `anyOf`, `oneOf` e `$ref` local. Ela nunca roda expressão regular: `pattern`, `format`, `not`, `if` e as demais palavras não são conferidas, e um evento `mcp.schema_partial` as lista por ferramenta. Um esquema que ela não consegue conferir (`$ref` cíclico, aninhado demais, acima do orçamento de trabalho, por exemplo um `enum` com dezenas de milhares de valores) faz a regra levantar exceção, e o gate transforma isso em `BLOCK`. A mesma conferência funciona em qualquer ferramenta com `aeon.axioms.builtin.schema_check({"ferramenta": esquema})`.

Ela confere a chamada contra o que o próprio servidor declarou. Isso pega uma chamada malformada antes de ela rodar; não diz se uma chamada bem formada é uma boa ideia (limite conhecido 54).

`GatedMcp(..., check_output=True)` também compara o conteúdo estruturado de um resultado com o esquema de saída da ferramenta, com o mesmo conferidor, e escreve um evento `mcp.output_mismatch` (caminhos e o que era esperado, nunca valores; um nome de propriedade que o esquema não declara aparece como `*`, porque essas chaves costumam ser dados) quando ele não cabe. A conferência nunca levanta exceção: se falhar, o evento diz `unchecked`. A chamada já rodou e o resultado ainda chega a quem chamou: é um registro para o log de auditoria, não um veredito. Resultados marcados como erro, sem conteúdo estruturado ou de ferramentas sem esquema de saída não são conferidos.

## Eventos

`GatedMcp` escreve estes no log de auditoria por `Gate.emit`: `mcp.pin`, `mcp.unpinned` (ferramenta vista sem fixação em `lock`), `mcp.pin_drift`, `mcp.tool_rejected`, `mcp.refresh`, `mcp.output_mismatch` (com `check_output`) e `mcp.schema_partial` (palavras do esquema de entrada de uma ferramenta que a conferência de argumentos não confere). Eles levam o rótulo do servidor, nomes de ferramentas, hashes e contagens. O texto vindo do servidor perde os caracteres de controle e é cortado num tamanho fixo, e os valores dos argumentos nunca são escritos.

## Limites do que aceita

Uma ferramenta é pulada, com um evento `mcp.tool_rejected`, quando o nome não é `[A-Za-z0-9_.-]{1,64}`, quando dois nomes ficam iguais após a normalização Unicode (os dois são pulados), quando a descrição passa de 16 384 caracteres, quando a definição tem mais de 32 níveis de aninhamento ou passa de 256 KiB, ou quando tem valores que não são JSON. No máximo 512 ferramentas de um servidor são expostas, em ordem de nome. O nome qualificado não é conferido contra as regras de nome de ferramenta de cada provedor: alguns aceitam no máximo 64 caracteres de `[A-Za-z0-9_-]`, então use rótulos de servidor curtos e sem ponto quando os nomes das ferramentas do servidor forem longos ou tiverem ponto.

## O que isto não faz

Veja os limites conhecidos 40 a 45: um wrapper na biblioteca pode ser contornado por código que chama o servidor direto, não enxerga as ferramentas do próprio host, uma ferramenta que já estava alterada quando foi vista pela primeira vez é fixada como está, uma troca entre duas listagens só é vista na listagem seguinte, quem pode escrever o arquivo de lock pode aprovar qualquer coisa, e uma ferramenta que mantém a descrição mas muda o comportamento não é detectada. Com `trust="untrusted"` (o padrão), os resultados do servidor são gravados no registro de procedência do run quando há um ativo: veja [Procedência](../concepts/provenance.md).
