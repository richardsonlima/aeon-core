# Atualizar da 0.8.0

!!! warning "Ainda não lançado"
    Esta página descreve a `main`, que será a próxima versão. Ela ainda não está no PyPI.

Nenhum nome público foi removido e nenhum parâmetro existente mudou; o que é novo é opcional. As correções de segurança, porém, mudam o que alguns programas fazem. Confira os pontos abaixo, rode os seus testes e comece com o gate em modo shadow se tiver dúvida sobre alguma regra.

## Uma regra com um único nome passa a valer

`deny_tools("delete_file")`, com um texto em vez de uma lista, era lida letra por letra, então a regra não parava `delete_file`. Agora ela significa um nome. Procure essas regras no seu projeto:

```bash
grep -rnE "(deny_tools|allow_tools|require_approval|protect_paths)\( *['\"]|tools=['\"]|args=['\"]" --include='*.py' .
```

Cada resultado é uma regra que não fazia o que diz (`allow_tools` recusava mais do que devia; as outras deixavam ações passar) e que passa a valer depois da atualização. Regras escritas com lista, tupla ou conjunto não mudam.

## Duas regras com o mesmo nome valem as duas

Na 0.8.0, a última de duas regras com o mesmo nome substituía a anterior, e as regras embutidas têm o nome do tipo: de duas `deny_tools(...)`, ou duas `deny_arg_pattern(...)`, só a última funcionava. Agora as duas valem, então chamadas que a primeira deveria ter parado são paradas. `aeon axioms list` mostra as regras de um projeto; um nome que termina em `_2` é uma delas. Dê um `name=` a cada regra para manter estáveis os nomes no seu log. Num log ou arquivo de ruído de antes da atualização, `deny_tools` era a última das duas; agora é a primeira.

Se o seu código chama `gate.axioms.add(...)` para trocar uma regra embutida sem `name=`, use `gate.axioms.replace(...)`: com `add`, a antiga agora continua lá. Com um nome escolhido por você, `add` continua trocando a regra, e agora registra um aviso.

Depois de um `importlib.reload` de um módulo cuja função com `@axiom` você editou, a regra antiga pode continuar ao lado da nova. Reinicie o processo para tirá-la. Os arquivos de axiomas listados no `aeon.toml` não são afetados.

## Aprovações e gates no SDK de agentes

- `continue_run(run, {"tool": True})` gera `ValueError` quando mais de uma chamada pendente usa essa ferramenta. Responda cada uma pelo `call_id`, ou todas com `approve=True`.
- Uma pausa só pode ser retomada uma vez. Um segundo `continue_run`, ou um depois de um stream retomado que foi abandonado, gera `ValueError`. Se a execução pausou de novo nesse meio tempo, `approve=True` ou um nome de ferramenta responde à pausa nova, então um serviço que repete requisições deve responder por `call_id`.
- Uma ação controlada dentro de uma ferramenta que pede aprovação não pausa mais a execução. Ponha o `require_approval` na ferramenta que o modelo chama.
- `Agent(model, toolbox, gate=g)` gera `ValueError` quando a `ToolBox` tem outro gate. Passe o gate para a `ToolBox`.
- Agentes com `enable_agentic_memory` que compartilhavam uma `ToolBox` gravavam toda memória no `db` do último agente criado. Agora cada um usa o seu `db`. As memórias que já estão no banco errado ficam lá: mova-as se precisar delas.
- Um guardrail de saída pode ser chamado duas vezes para uma resposta quando você usa `output_schema`: uma com o texto como veio e outra sem os escapes JSON desnecessários. Um guardrail que conta as próprias chamadas vê as duas.

## Regras sobre argumentos enxergam mais

`deny_arg_pattern` e `protect_paths` procuram textos em qualquer profundidade de listas e mapeamentos, e as regras veem pelo nome os `**kwargs` de uma função envolvida com `enforce`. Chamadas que uma regra dessas devia ter parado agora são paradas. Rode antes em shadow e leia o `aeon audit shadow-report`.

Com `guard_tools`, um valor enviado sob um alias do esquema da ferramenta também aparece sob o nome do próprio parâmetro, então uma regra sobre esse nome passa a valer para ele.

## Ferramentas de `guard_tools` passam pelo gate em todos os caminhos

Na 0.8.0 só `invoke` e `ainvoke` eram conferidos. Agora `run`, `arun` e chamadas diretas também são decididos pelo gate. Um objeto de ferramenta que não é do LangChain volta como um proxy, e o que o proxy não consegue controlar (`batch`, `stream`, `func`, `bind`, `with_retry`, `pipe`) gera `AttributeError`. Use `invoke` ou `ainvoke`, ou monte o grafo com `ToolNode`, que já funcionava. Veja [Envolver um agente LangGraph](../guides/langgraph.md).

## `aeon audit verify` recusa mais edições

Um registro com chave repetida, campo desconhecido, `kid` ou `mac` malformado, ou número decimal escrito com outros dígitos agora quebra a cadeia. O log nunca grava um registro assim, então um log que ninguém editou dá o mesmo resultado de antes, seja qual for a versão que o gravou. Uma exceção conhecida falha nas duas versões: um log gravado com `include_args = true` cujos argumentos tinham um dicionário com chaves inteiras.

O formato do log não mudou. A nova versão continua um log da 0.8.0, e a 0.8.0 consegue verificá-lo se você voltar.

## O seu próprio destino ou leitor de auditoria

- Um campo que não cabe em JSON agora vira `{"unserialisable": true, "repr": "..."}` no lugar dele, com `"unserialisable": true` no registro. Antes, essa forma trocava o registro inteiro, ou não havia registro.
- Com `include_args=True`, o seu destino recebe os argumentos como o log os grava: uma tupla como lista, outros objetos como o texto deles. Oculte dados pelo nome do argumento, não pelo tipo.
- O export de um log com linha danificada traz uma entrada `audit.damaged` no lugar dela.
- `aeon audit tail` e os outros comandos que imprimem um log mostram caracteres de controle e de direção de texto como `<U+XXXX>`. A saída de `--json` é a mesma.

## Funções envolvidas com `enforce`

- Uma função comum com um parâmetro chamado `self` ou `cls` agora o mostra às regras. Só o receptor de um método fica oculto.
- Um objeto com `__call__` assíncrono é aguardado dentro da decisão, então os erros e as ações aninhadas dele são registrados.

## Orçamentos e campanhas são conferidos antes de rodar

- `Budget` levanta `ValueError` para NaN, para um valor que não é número e para `window` ou `repeat_lookback` que não seja inteiro. Infinito continua desligando um limiar.
- Uma campanha ou falha com um valor do tipo errado levanta `ValueError`. `safe_state = "no"` contava como verdadeiro: escreva `false`.
- Por HTTP e em `aeon_run_campaign`, uma campanha cujos atrasos injetados possam somar mais de 600 segundos é recusada. `aeon chaos run` não tem esse limite.
- `POST /v1/actions/result` recusa latência ou custo infinitos e mais de 10^12 tokens.

## O `aeon.toml` recusa mais erros

Estes não tinham efeito, ou tinham o efeito errado, sem aviso. Agora são um `ConfigError` que diz o nome do arquivo, então rode `aeon axioms list` uma vez antes de reiniciar um serviço:

- Uma chave desconhecida em `[aeon.audit]` ou `[aeon.chaos]`, como `protectkey = true`.
- Um ajuste de `[aeon]` ao lado dessa tabela, e não dentro dela: `mode = "enforce"` acima de `[aeon]` deixava o gate em modo shadow.
- Texto onde se espera `true` ou `false`. `include_args = "false"` contava como verdadeiro.

## Depois de atualizar

```bash
aeon version
aeon doctor          # configuração, axiomas, log de auditoria e servidores MCP acessados sem o proxy
aeon audit verify
```

A lista completa de mudanças está no [changelog](../changelog.md).
