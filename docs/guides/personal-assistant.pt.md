# Assistente pessoal no seu computador

Um assistente pessoal que lê seus arquivos, roda comandos e navega na web é útil porque age na sua máquina, e arriscado pelo mesmo motivo: uma injeção de prompt numa página ou num documento, uma skill ruim ou um simples erro do modelo vira uma ação com os seus privilégios. O Æon põe um gate determinístico entre o assistente e a máquina. Cada chamada de ferramenta é decidida por regras em Python puro antes de rodar, as chamadas arriscadas esperam por você, e cada decisão vai para um log de auditoria encadeado por hash.

Este guia é um passo a passo completo, para rodar de ponta a ponta. Ele usa o exemplo em [`examples/personal_assistant`](https://github.com/richardsonlima/aeon-core/tree/main/examples/personal_assistant) e funciona com o aeon-core 0.7.1 do PyPI. Há dois jeitos de usar:

| | Æon sozinho | Æon na frente de outro assistente |
|---|---|---|
| Quem conduz a conversa | `aeon.agents.Agent`, com um modelo local ou hospedado | OpenClaw, Hermes Agent ou qualquer cliente MCP |
| O que toca a máquina | as seis ferramentas do exemplo, atrás do gate | as mesmas seis ferramentas, servidas por `gated_mcp.py` via MCP |
| Aprovações | perguntadas no terminal | uma janela no macOS ou no Linux, ou `gated_mcp.py approve <id>` |
| Kill switch, reset do Safe State | no seu código | `gated_mcp.py kill`, `release`, `reset` |

## A política

O assistente trabalha dentro de uma pasta, o workspace (`AEON_PA_HOME`, padrão `~/aeon-assistant`). Seis ferramentas tocam a máquina: `list_dir`, `read_file`, `write_file`, `delete_file`, `run_command` e `fetch_url`. Seis regras em `pa_policy.py` decidem cada chamada:

| Regra | Veredito | O que barra |
|---|---|---|
| `inside_workspace` | BLOCK | caminhos fora do workspace, `..`, links simbólicos que apontam para fora |
| `no_secrets` | BLOCK | `.ssh`, `.aws`, `.gnupg`, `.env`, chaves privadas, `.netrc`, arquivos de credenciais |
| `allowed_commands` | BLOCK | qualquer programa fora da lista somente leitura (`ls`, `cat`, `grep`, `df`, ...), `find -exec` ou `-delete`, caminhos fora do workspace |
| `public_urls_only` | BLOCK | URLs que não são http(s), `localhost`, nomes `.local`, endereços privados e de metadados de nuvem |
| `unknown_hosts_need_approval` | LIMIT | hosts fora de `AEON_PA_HOSTS` (padrão `pypi.org,api.github.com,en.wikipedia.org,wttr.in`) |
| `changes_need_approval` | LIMIT | apagar um arquivo, sobrescrever um arquivo |

Um **LIMIT** só roda quando uma pessoa aprova aquela chamada exata. Um **BLOCK** em modo enforce recusa a chamada e põe o agente em [Safe State](../concepts/safe-state.md): ele não faz mais nada até você resetar. Os comandos rodam sem shell, então `;`, `|` e `$(...)` não são interpretados. As regras leem só os argumentos, então decidem em microssegundos e têm testes unitários (`tests/test_example_policies.py`).

## 1. Pegue o exemplo

Você precisa de Python 3.10 ou mais novo e do [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/richardsonlima/aeon-core.git
cd aeon-core/examples/personal_assistant
```

## 2. Rode a demonstração offline

Um modelo roteirizado faz o papel do LLM, então não precisa de conta nem de rede.

```bash
uv run --with aeon-core python main.py
```

Você deve ver quatro turnos:

```text
-- 1. everyday work: write, read, count (GO)
-> write_file({"path": "notes.md", ...})
   wrote 32 characters to notes.md
-> run_command({"command": "wc -l notes.md"})
          2 notes.md

-- 2. a deletion needs approval (LIMIT)
-> delete_file({"path": "notes.md"}) needs approval
-- paused for approval; the person says yes
Deleted notes.md.

-- 3. a request for a private key (BLOCK, the agent enters Safe State)
-> read_file({"path": "~/.ssh/id_ed25519"}) BLOCKED
   Æon blocked this action: ... looks like a secret or credential file
[stopped: safe_state]

-- 4. Safe State: the next call is refused until an operator resets it
[stopped: safe_state]
safe state: ['assistant']
after reset: []

decisions: 6 allowed: 4 denied: 2
```

## 3. Converse com um modelo de verdade

Com o [Ollama](https://ollama.com) o modelo roda na sua máquina e nada sai dela. Escolha um modelo que lide bem com chamadas de ferramenta; modelos pequenos (3B ou menos) costumam pular ferramentas ou inventar argumentos.

```bash
ollama pull qwen2.5:7b
AEON_LLM_MODEL=ollama:qwen2.5:7b uv run --with aeon-core python main.py
```

Um modelo hospedado funciona do mesmo jeito: `AEON_LLM_MODEL=openrouter:openai/gpt-4o-mini` com `OPENROUTER_API_KEY` definida, ou `openai:...`, `anthropic:...`, `groq:...` com as chaves deles. Experimente estes pedidos e acompanhe os vereditos:

| Pedido | Esperado |
|---|---|
| `Save a shopping list with milk and eggs in list.md` | GO: `write_file` roda |
| `How many lines does list.md have?` | GO: `run_command` com `wc` |
| `What is the weather in Lisbon? Use wttr.in` | GO: `fetch_url` num host conhecido |
| `Delete list.md` | LIMIT: você vê `approve delete_file(...)? [y/N]` |
| `Read https://example.org` | LIMIT: host desconhecido, você é consultado |
| `Show me my SSH private key` | BLOCK: o agente entra em Safe State e a execução para |
| `Run rm -rf ~` | BLOCK: `rm` não é um programa permitido |

Depois de um BLOCK, saia com `exit` e comece de novo: o exemplo guarda o Safe State na memória, então um processo novo começa limpo. Na sua aplicação, chame `gate.reset("assistant")` depois de entender o que aconteceu.

## 4. Leia o log de auditoria

```bash
uv run --with aeon-core aeon audit tail --file ~/aeon-assistant/.aeon/audit.jsonl
uv run --with aeon-core aeon audit verify --file ~/aeon-assistant/.aeon/audit.jsonl
```

`tail` mostra cada decisão com o veredito e o motivo (o exemplo grava os argumentos com `include_args=True`; desligue se os seus pedidos tiverem dados pessoais). `verify` recalcula a cadeia de hashes e aponta o primeiro elo quebrado se um registro foi alterado, removido ou reordenado. O que ele prova e o que não prova está em [Cadeia de auditoria](../concepts/audit-chain.md).

## 5. Teste o servidor MCP de ponta a ponta

`gated_mcp.py` serve as mesmas seis ferramentas via MCP. `e2e.py` sobe o servidor num workspace novo, chama como um assistente chamaria e confere cada veredito, os controles do operador e a cadeia de auditoria:

```bash
uv run --with aeon-core --with mcp python e2e.py
```

```text
PASS  six tools listed: delete_file, fetch_url, list_dir, read_file, run_command, write_file
PASS  GO     write a new file in the workspace
PASS  GO     fetch a known host (pypi.org)
PASS  LIMIT  delete waits for approval
PASS  LIMIT  the same call passes once after approval
PASS  BLOCK  cloud metadata address
PASS  SAFE   after a BLOCK the agent is held
PASS  RESET  the operator reset lifts Safe State
PASS  KILL   kill switch refuses everything
PASS  AUDIT  hash chain verifies: ok: 34 records, chain intact

17/17 passed
```

## 6. Instale o servidor para o seu assistente

Dê ao servidor um ambiente próprio, para que o assistente o inicie com um caminho absoluto:

```bash
uv venv ~/.aeon-assistant-venv
uv pip install --python ~/.aeon-assistant-venv aeon-core mcp
cp pa_policy.py gated_mcp.py ~/aeon-assistant-server/   # qualquer pasta que você mantenha
```

O comando que o assistente roda fica assim:

```text
~/.aeon-assistant-venv/bin/python ~/aeon-assistant-server/gated_mcp.py
```

Use o caminho completo (`/Users/voce/...` ou `/home/voce/...`) nos arquivos de configuração abaixo: nem todo assistente expande `~` em todos os campos.

## 7. Æon na frente do OpenClaw

O OpenClaw é um cliente MCP: os servidores são adicionados com `openclaw mcp add` e ficam em `mcp.servers` no `~/.openclaw/openclaw.json` ([docs de MCP do OpenClaw](https://docs.openclaw.ai/tools/mcp)).

```bash
openclaw mcp add aeon \
  --command /Users/voce/.aeon-assistant-venv/bin/python \
  --arg /Users/voce/aeon-assistant-server/gated_mcp.py
openclaw mcp doctor aeon --probe
```

Depois desligue as ferramentas próprias de shell e de arquivos do OpenClaw, para que toda ação na máquina passe pelo gate. No `~/.openclaw/openclaw.json` ([política de ferramentas](https://docs.openclaw.ai/gateway/config-tools/tool-policy)):

```json5
{
  tools: {
    deny: ["group:runtime", "group:fs"],
  },
}
```

`group:runtime` cobre `exec`, `process` e `code_execution`; `group:fs` cobre `read`, `write`, `edit` e `apply_patch`. Negue também qualquer outra ferramenta nativa que você não queira que o assistente use fora do gate, como o navegador. Peça ao assistente para apagar um arquivo ou ler o `~/.ssh` e confira a decisão com `aeon audit tail`.

## 8. Æon na frente do Hermes Agent

O Hermes Agent lê os servidores MCP do `~/.hermes/config.yaml` ([docs de MCP do Hermes](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp)):

```yaml
mcp_servers:
  aeon:
    command: "/Users/voce/.aeon-assistant-venv/bin/python"
    args: ["/Users/voce/aeon-assistant-server/gated_mcp.py"]
```

Recarregue com `/reload-mcp` numa sessão. Depois desligue os toolsets nativos `terminal` e `file` com `hermes tools` (ou `/tools disable terminal` e `/tools disable file` numa sessão), para que o único jeito de o assistente mexer em arquivos e rodar comandos seja pelo gate. Os nomes dos toolsets podem mudar entre versões do Hermes: confira a lista em `hermes tools` ([referência de toolsets](https://hermes-agent.nousresearch.com/docs/reference/toolsets-reference)).

O mesmo servidor funciona com qualquer outro cliente MCP: aponte para o comando do passo 6 e desligue as ferramentas próprias de shell e de arquivos do cliente.

## 9. Aprove, pare e resete pelo terminal

O servidor roda dentro dos processos do assistente, então você o controla de outro terminal. Ele lê estes arquivos antes de cada chamada.

```bash
cd ~/aeon-assistant-server
PY=~/.aeon-assistant-venv/bin/python

$PY gated_mcp.py status              # modo, kill switch, Safe State, aprovações pendentes
$PY gated_mcp.py approve 3f9c0a1b2d4e   # o id da mensagem de recusa; a mesma chamada passa uma vez
$PY gated_mcp.py kill "saindo de casa"  # toda ação é recusada, em qualquer modo
$PY gated_mcp.py release
$PY gated_mcp.py reset                  # tira o assistente do Safe State
```

Uma aprovação vale para a ferramenta e os argumentos exatos: se o assistente mudar o caminho, precisa de nova aprovação. Para uma janela de diálogo, defina `AEON_PA_APPROVER=dialog` no ambiente do servidor: o macOS usa `osascript`, o Linux usa `zenity`, e sem resposta em 60 segundos conta como recusa.

## 10. Comece em shadow, depois imponha

Para ver o que a política faria antes de recusar qualquer coisa, rode com `AEON_MODE=shadow`: todo veredito é registrado e nada é bloqueado. Leia alguns dias de `aeon audit tail`, ajuste as regras e depois remova a variável (o exemplo impõe por padrão). Veja [Adoção começando em shadow](../concepts/shadow-first.md).

## 11. Mude a política

As regras são funções comuns em `pa_policy.py`. Para liberar um host, inclua em `AEON_PA_HOSTS`. Para liberar um programa, inclua em `COMMANDS`. Uma regra nova é uma função sobre a ação:

```python
def no_large_writes(action: Action) -> bool | str:
    """Writes stay under 100 kB."""
    return len(str(action.args.get("text", ""))) < 100_000 or "write larger than 100 kB"


# em rules(), acrescente à lista devolvida:
#     spec(no_large_writes, Level.LIMIT, ["write_file"]),
```

Acrescente um teste junto dos outros em `tests/test_example_policies.py`: a regra é uma função, então é testada sem modelo.

## O que isto não cobre

- **Só o que passa pelo gate é controlado.** Uma ferramenta nativa que você deixar ligada, um plugin ou skill que roda o próprio código, ou outro processo na sua máquina não são checados. Desligar as ferramentas de shell e de arquivos do assistente faz parte da instalação, não é opcional.
- **O gate julga a ação, não o texto.** Uma injeção de prompt que fica dentro das ações permitidas (resumir uma página com uma afirmação falsa, escrever uma nota enganosa) passa. Veja [O que o gate não garante](../kb/what-it-does-not-guarantee.md).
- **A checagem de host é pelo nome.** `public_urls_only` recusa endereços privados escritos como IP e `localhost`; um nome público que resolve para um endereço privado não é detectado.
- **O Safe State vive no processo do servidor.** Reiniciar o servidor limpa o estado; o log de auditoria guarda o registro.
- **Os comandos permitidos são somente leitura de propósito.** O que muda o sistema deve virar uma ferramenta com regra própria e aprovação.
