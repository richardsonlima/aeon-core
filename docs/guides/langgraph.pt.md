# Proteger um agente LangGraph

`guard_tools` envolve objetos de ferramenta (qualquer coisa com `name` e `invoke` ou `ainvoke`) para que toda chamada passe pelo gate. O Æon não importa nada de `langchain`.

```python
from langchain_core.tools import tool
from langgraph.prebuilt import ToolNode, create_react_agent

from aeon.adapters import guard_tools


@tool
def read_file(path: str) -> str:
    """Lê um arquivo de texto."""
    ...


@tool
def delete_file(path: str) -> str:
    """Apaga um arquivo."""
    ...


tools = guard_tools([read_file, delete_file], gate=gate, agent="my-agent")
agent = create_react_agent(model, tools)
# ou: ToolNode(tools, handle_tool_errors=True)
```

- Uma chamada negada levanta `ActionBlocked` e o corpo da ferramenta nunca roda.
- Ferramentas do LangChain (`BaseTool`) voltam como cópias com `invoke`, `ainvoke`, `run`, `arun` e a função protegidos, então continuam sendo instâncias de `BaseTool` e o `ToolNode` segue funcionando. `batch` e `stream` passam por eles.
- Até a 0.8.0 só `invoke` e `ainvoke` são protegidos: `run`, uma chamada direta e o `func` da ferramenta passam por fora do gate. O resto está na `main`, ainda fora do PyPI. O `ToolNode` usa `invoke`, então é protegido em todas as versões.
- Em qualquer outro objeto de ferramenta, `batch`, `stream`, `func` e os métodos que constroem outro executável (`bind`, `with_retry`, `pipe`) lançam `AttributeError`, porque rodariam o original sem o gate.
- Com `handle_tool_errors=True`, o nó transforma `ActionBlocked` numa mensagem de ferramenta que o modelo lê. Sem isso a exceção sobe para fora do grafo.
- Quando o `args_schema` da ferramenta dá um alias a um parâmetro, a ferramenta também aceita o valor sob o alias, e um modelo pode enviá-lo assim. As regras veem o valor sob o alias e sob o nome do próprio parâmetro; se uma chamada traz os dois, o nome leva o valor que a ferramenta vai usar. Até a 0.8.0 só o alias aparece, então uma regra sobre `path` não vê um valor enviado como `p`.
- Callables comuns são envolvidos com `enforce` e mantêm o próprio nome.

Executável com um modelo falso roteirizado: `python examples/langgraph_agent/main.py`.

A suíte de testes exercita este adaptador com dublês de teste que têm o mesmo formato de `name` e `invoke`, e com ferramentas de `langchain_core` quando esse pacote está instalado. O CI também roda um grafo compilado com um `ToolNode`, com mensagens de modelo roteirizadas.
