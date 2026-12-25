# Pôr o gate na frente de um servidor MCP (proxy)

!!! warning "Ainda não lançado"
    Ainda não lançado: está na `main`, não no PyPI.

`aeon mcp proxy` fica entre um cliente MCP (uma IDE, um assistente de desktop, um agente) e um servidor MCP. O cliente inicia o proxy no lugar do servidor; o proxy inicia o servidor, lista as ferramentas dele pelo [`GatedMcp`](mcp-client.md) e as serve com os nomes originais. Toda `tools/call` é decidida pelo gate antes de chegar ao servidor. Nada muda no agente nem no servidor.

```bash
pip install 'aeon-core[mcp]'
```

O extra instala o pacote `mcp` (versão 2.3 ou mais nova, abaixo da 3), que o proxy usa para falar com o servidor. O gate e a frente do proxy usam só a biblioteca padrão.

## Uso

Na configuração do cliente, troque o comando do servidor pelo proxy e ponha o comando do servidor depois de `--`:

```json
{
  "mcpServers": {
    "files": {
      "command": "aeon",
      "args": ["mcp", "proxy", "--server", "files", "--lock", "/home/eu/aeon-mcp.lock.json",
               "--", "npx", "-y", "@modelcontextprotocol/server-filesystem", "/home/eu/notas"]
    }
  }
}
```

O gate vem do `aeon.toml` (descoberto a partir do diretório de trabalho, ou `aeon --config CAMINHO mcp proxy ...`), com modo, axiomas e log de auditoria. `--mode shadow|enforce` troca o modo. Shadow primeiro, como em todo o resto: em shadow o proxy registra o que teria recusado e deixa toda chamada passar.

| Opção | Significado |
|---|---|
| `--server NOME` | Um rótulo para o servidor, usado nos pins, eventos e ações (`[A-Za-z0-9_.-]`, sem `__`). |
| `--lock ARQUIVO` | O arquivo de lock (padrão `aeon-mcp.lock.json`). |
| `--policy record\|lock` | `record` (padrão) fixa as ferramentas na primeira vez que as vê e grava o lock depois de cada listagem; uma mudança posterior é só um `ALERT`. `lock` serve só ferramentas fixadas e sem mudança no modo enforce: use-o para manter uma ferramenta alterada longe do cliente. |
| `--allow FERRAMENTA`, `--deny FERRAMENTA` | Expõe só essas ferramentas, ou nunca essas (pode repetir). |
| `--env NOME` | Passa essa variável de ambiente ao servidor (pode repetir). |
| `--listen [HOST:]PORTA`, `--listen-token VARIAVEL` | Atende clientes por HTTP na interface de loopback, no lugar do stdio: veja [Clientes por HTTP](#clientes-por-http). |
| `--timeout SEGUNDOS` | Limite para iniciar o servidor e para cada chamada de ferramenta (padrão 30). Uma chamada que passa dele é cancelada e informada como falha. |

## O que o cliente vê

- `tools/list`: as ferramentas do servidor, com os nomes, descrições e esquemas do próprio servidor. Com `--policy lock` no modo enforce, uma ferramenta sem pin, ou cuja descrição ou esquema mudou, não aparece.
- `tools/call`: o gate decide antes. Um `BLOCK` ou um `LIMIT` volta como resultado com `isError: true` e o motivo do gate, e o servidor não é chamado. O proxy não tem a quem pedir aprovação, então no modo enforce um `LIMIT` recusa a chamada. Fora isso, o resultado do servidor passa como veio (texto, conteúdo estruturado e outros tipos), cortado para texto acima de 4 MiB.
- Quando o servidor avisa que a lista de ferramentas mudou, o proxy lista de novo (no máximo uma vez por segundo), compara os pins e avisa o cliente com `notifications/tools/list_changed`.

`--check-args limit` (ou `alert`, `block`) também confere os argumentos de cada chamada contra o esquema de entrada da ferramenta antes de ela chegar ao servidor: veja [Conferir os argumentos](mcp-client.md#conferir-os-argumentos). Fica desligado por padrão. Com `limit`, uma chamada malformada é recusada e o proxy continua servindo. `--check-output` registra resultados cujo conteúdo estruturado não cabe no esquema de saída da ferramenta; o resultado ainda vai para o cliente.

O proxy usa um só nome de agente para todas as chamadas. Um `BLOCK` põe esse agente em Safe State, então depois dele toda chamada pelo proxy é recusada até o proxy ser iniciado de novo. Prefira `LIMIT` para regras que devem parar uma chamada, e não o servidor inteiro. Se o processo do servidor termina, toda chamada seguinte diz isso (`the upstream MCP server is gone`) até o proxy ser iniciado de novo.

## Como o servidor é iniciado

- O servidor é iniciado pelo programa e pelos argumentos depois de `--`, sem shell: nada de `~`, `$VAR`, curingas, pipes ou `;` é expandido.
- Ele recebe só algumas variáveis de ambiente seguras (`PATH`, `HOME`, `LANG`, o diretório temporário e, no Windows, as do sistema) mais as nomeadas com `--env`. Deixe as credenciais do servidor no ambiente do proxy e nomeie-as, para que a configuração do cliente não as guarde.
- O comando do servidor vem só da linha de comando, que está na configuração do cliente. Ele nunca é lido do `aeon.toml`.

## Um servidor por HTTP

Para um servidor acessado pelo transporte HTTP do MCP (streamable HTTP), passe `--url` no lugar de um comando:

```bash
export FILES_MCP_AUTH="Bearer ..."   # no ambiente do proxy, não na configuração do cliente
aeon mcp proxy --server files --url https://mcp.example.com/mcp \
  --header Authorization=FILES_MCP_AUTH
```

- A URL tem que ser `https`, ou `http` para exatamente `localhost`, `127.0.0.1` ou `::1`, e não pode levar usuário nem senha. `localhost` vale pelo nome, então mantenha-o apontando para a interface de loopback.
- `--header NOME=VARIAVEL` envia o cabeçalho `NOME` com o valor da variável de ambiente `VARIAVEL`. O valor nunca aparece na linha de comando, nos logs nem no log de auditoria.
- Um erro ao chegar ao servidor é informado só pelo tipo, porque o texto pode conter a URL.

## Clientes por HTTP

Por padrão o cliente inicia o proxy e fala com ele por stdio. Com `--listen` o proxy roda sozinho e os clientes chegam a ele por URL, então vários podem usar o mesmo gate, o mesmo servidor e o mesmo log de auditoria:

```bash
export AEON_PROXY_TOKEN="$(openssl rand -hex 32)"
aeon mcp proxy --server files --listen 8790 --listen-token AEON_PROXY_TOKEN \
  -- npx -y @modelcontextprotocol/server-filesystem /home/eu/notas
```

A configuração do cliente passa a apontar para `http://127.0.0.1:8790/mcp` e a enviar o cabeçalho `Authorization: Bearer <token>`.

- Ele escuta só em `127.0.0.1` (padrão; `localhost` é o mesmo) ou `::1`, porque não há TLS. Qualquer outro endereço é um erro. Dê aos clientes o endereço que o proxy mostra, não `localhost`: um cliente pode tentar `::1` primeiro e enviar o token a quem estiver escutando ali.
- O token é obrigatório. `--listen-token` recebe o nome de uma variável de ambiente, nunca o token, que precisa ter pelo menos 16 caracteres ASCII visíveis. Ele não vai para os logs, nem para o log de auditoria, nem para o servidor.
- Uma requisição é recusada antes de chegar ao gate quando o token falta ou está errado (401), ou quando o `Host` ou o `Origin` não é o endereço do próprio proxy (403), que é o que uma página web num navegador enviaria.
- Cada `POST` leva uma mensagem JSON-RPC de no máximo 4 MiB e recebe uma resposta JSON. Não há sessão nem fluxo de eventos: `GET` e `DELETE` respondem 405, e o cliente não é avisado quando a lista de ferramentas muda, então ele vê a mudança na próxima vez que listar as ferramentas. No máximo 32 requisições são atendidas ao mesmo tempo, e uma requisição que não chega inteira em 15 segundos é derrubada.
- A frente fala as versões do protocolo MCP até a `2025-06-18`. Um cliente mais novo volta para o `initialize` se aceitar essas versões.
- Todos os clientes têm o mesmo token e contam como o mesmo agente. Um `BLOCK` causado por um cliente põe esse agente em Safe State para todos.
- As chamadas são decididas ao mesmo tempo, em threads. O gate e as regras prontas contam com isso; um axioma seu que guarda estado (um contador, por exemplo) precisa de um lock.
- O proxy roda até receber `Ctrl+C` ou `SIGTERM`. Então ele espera até 10 segundos pelas chamadas em andamento, para o servidor e fecha o log de auditoria.

## Quem o servidor diz que é

Ao iniciar, o proxy grava no log de auditoria um evento `mcp.upstream`: o transporte, o nome do programa e o número de argumentos (stdio) ou o `esquema://host:porta` da URL (HTTP), e o nome, a versão e a versão de protocolo que o servidor declarou. A declaração do servidor é registrada como veio e não é verificada. Argumentos, caminhos, query strings e cabeçalhos nunca são gravados.

## Revisar e aprovar ferramentas

```bash
aeon mcp list    --server files -- npx -y @modelcontextprotocol/server-filesystem /home/eu/notas
aeon mcp diff    --server files -- npx -y ...   # sai com 1 quando uma ferramenta difere do pin
aeon mcp approve --server files -- npx -y ...   # mostra cada mudança e pergunta
aeon mcp status                                  # os pins do arquivo de lock, sem iniciar servidor
```

`list` e `diff` iniciam o servidor, listam e comparam com o arquivo de lock sem fixar nada. `diff` mostra todos os campos que um pin cobre (título, descrição, anotações, esquemas de entrada e de saída): inteiros para uma ferramenta nova, e o valor fixado e o atual de cada campo alterado. Caracteres invisíveis, de controle e de direção de texto aparecem como `<U+XXXX>`, para que um texto escondido do leitor fique visível. `approve` faz o mesmo, inclui as ferramentas que o `record` fixou na primeira vez que as viu e que ninguém revisou ainda (mostradas inteiras), pergunta uma vez e fixa ou marca como revisado o que você aceitar; ele só roda num terminal, nunca a partir de um pipe ou script. `--tool NOME` limita a algumas ferramentas. `approve --json` lista em `pinned` as ferramentas que fixou e em `reviewed` as que só marcou como revisadas. `status` marca os pins que ninguém revisou. Um arquivo de lock escrito antes dessa marca existir carrega todos os pins como não revisados, inclusive os que uma pessoa aprovou: rode `approve` uma vez para marcá-los de novo.

## Achar servidores que pulam o proxy

`aeon doctor` lê as configurações de cliente MCP do projeto (`.mcp.json`, `.cursor/mcp.json` e `.vscode/mcp.json`) e avisa sobre cada servidor que não é iniciado pelo `aeon mcp proxy`. Acrescente outro arquivo com `--mcp-config ARQUIVO`; arquivos fora do projeto nunca são procurados. Ele mostra só os nomes dos servidores, nunca comandos, argumentos, URLs ou variáveis. Um proxy que a configuração inicia em modo shadow é apontado, mas o modo definido no `aeon.toml` (shadow por padrão) não é lido aqui. Um servidor numa URL de loopback aparece como não conferido, porque a URL não diz se há um proxy ali. A checagem lê configuração, não processos em execução: um resultado limpo não significa que todo servidor está atrás do gate.

## O que isso não faz

Veja os limites conhecidos 50 a 53: o cliente, ou qualquer outra coisa na máquina, ainda pode iniciar o servidor direto; há um servidor por proxy, e a frente HTTP dele é só para a máquina local; a procedência não é rastreada no proxy; e um `BLOCK` para o proxy inteiro. Os limites do [`GatedMcp`](mcp-client.md) (40 a 45) também valem.
