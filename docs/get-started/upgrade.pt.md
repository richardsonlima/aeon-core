# Atualizar da 0.8.0

!!! warning "Ainda não lançado"
    Esta página descreve a `main`, que será a próxima versão. Ela ainda não está no PyPI.

Nenhum nome público foi removido e nenhum parâmetro existente mudou; o que é novo é opcional. As correções de segurança, porém, mudam o que alguns programas fazem. Confira os cinco pontos abaixo, rode os seus testes e comece com o gate em modo shadow se tiver dúvida sobre alguma regra.

## Uma regra com um único nome passa a valer

`deny_tools("delete_file")`, com um texto em vez de uma lista, era lida letra por letra, então a regra não parava `delete_file`. Agora ela significa um nome. Procure essas regras no seu projeto:

```bash
grep -rnE "(deny_tools|allow_tools|require_approval|protect_paths)\( *['\"]|tools=['\"]|args=['\"]" --include='*.py' .
```

Cada resultado é uma regra que não fazia o que diz (`allow_tools` recusava mais do que devia; as outras deixavam ações passar) e que passa a valer depois da atualização. Regras escritas com lista, tupla ou conjunto não mudam.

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

## Depois de atualizar

```bash
aeon version
aeon doctor          # configuração, axiomas, log de auditoria e servidores MCP acessados sem o proxy
aeon audit verify
```

A lista completa de mudanças está no [changelog](../changelog.md).
