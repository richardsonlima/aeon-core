# Cadeia de auditoria

O log de auditoria é somente de acréscimo e encadeado por hash, para você saber depois se um registro foi alterado, removido ou reordenado.

## Formato do registro

Cada registro é um objeto JSON:

```json
{"seq": 6, "ts": "2026-11-27T13:41:14.962Z", "type": "decision", "data": {"...": "..."}, "prev": "<hash do registro 5>", "hash": "<sha256>"}
```

`hash` é o sha256 do JSON canônico (chaves ordenadas, sem espaços) de `seq`, `ts`, `type`, `data` e `prev`. `prev` é o hash do registro anterior, e `0` repetido 64 vezes para o primeiro. Os tipos incluem `decision`, `result`, `mode`, `kill_switch`, `safe_state`, `audit.gap` e `audit.backend_error`.

Um log com chave (veja abaixo) grava registros da versão 2. Eles acrescentam três campos que ficam fora do hash, então a fórmula do hash e a cadeia não mudam:

```json
{"seq": 6, "...": "...", "hash": "<sha256>", "v": 2, "kid": "3f9c0a7d1e2b4c58", "mac": "<hmac-sha256>"}
```

`mac` é um HMAC-SHA256, com a chave de auditoria, de um rótulo fixo, do `kid` e do `hash`. Como o `hash` cobre o `prev`, o MAC de um registro também cobre todos os anteriores. Um log sem chave e sem âncora grava os mesmos registros de antes, sem `v`. Um log que já tem registros da versão 2 continua na versão 2 quando é reaberto sem a chave.

Por padrão só um digest dos argumentos (`args_sha256`) e os nomes dos argumentos são gravados. Use `include_args = true` para gravar os argumentos brutos, pensando no que isso coloca em disco.

## Verificando

```bash
aeon audit verify                       # sai com 1 e aponta o primeiro elo quebrado
aeon audit verify --file caminho.jsonl
aeon audit verify --expect-head <hash>  # também detecta remoção no fim
```

Logs com chave e âncoras acrescentam opções; veja [Verificando com chave](#verificando-com-chave).

A verificação recalcula todos os hashes e confere `seq` e `prev`. Ela para no primeiro elo quebrado e informa a linha e o número de sequência. Na execução versionada verificou cerca de 159 mil registros por segundo (47.921 registros) (uma máquina, veja [Benchmarks](../evidence/benchmarks.md)).

## Selando registros com uma chave

> Ainda não lançado: está na `main`, não no PyPI.

```bash
aeon audit keygen --out /etc/aeon/audit.key   # 32 bytes aleatórios em hex, modo 0600, nunca sobrescreve
```

```toml
[aeon.audit]
path = ".aeon/audit.jsonl"
key_file = "/etc/aeon/audit.key"   # ou AEON_AUDIT_KEY_FILE
require_key = true                 # recusa iniciar sem a chave
```

No código: `AuditLog(caminho, key=load_key(caminho_da_chave))`. Com chave:

- todo registro leva `v`, `kid` e `mac`. Um log novo começa com um registro `audit.open` que dá nome a ele (`log_id`);
- `AuditLog.rotate_key(nova_chave)` grava um registro `audit.key_rotated` selado com a chave antiga e que nomeia a nova. Todo registro seguinte usa a chave nova, e o verificador só aceita a nova a partir dali;
- se um log selado com chave é reaberto sem ela, o log grava um registro `audit.key_missing` e registra um erro. A verificação estrita falha nesse registro, então o período sem chave aparece.

O MAC é calculado na thread de escrita, fora do caminho de decisão.

## Âncoras

Uma âncora é um ponto de controle `{log_id, seq, head, ts}`, com `kid` e `mac` quando há chave. Guarde-a onde quem escreve o log não alcance: outro sistema, armazenamento que só aceita escrita uma vez, um repositório, papel.

```bash
aeon audit anchor -o anchors.jsonl              # verifica a cadeia, imprime um ponto de controle e o acrescenta ao arquivo
aeon audit anchor --key-file antiga.key --key-file nova.key   # log com rotação: a última chave assina a âncora
aeon audit verify --anchors anchors.jsonl       # cada âncora deste log precisa bater com a cadeia
```

No código, `AuditLog(caminho, anchor=callback, anchor_every=1000)` entrega um ponto de controle ao `callback` a cada 1.000 registros e no `close`. O callback roda numa thread própria e só depois que os registros foram gravados. Se ele levantar exceção, ou ficar 64 pontos atrasado, um registro `audit.anchor_error` com o tipo da exceção (não a mensagem, que pode trazer uma URL ou um token) é gravado e o log segue. "Gravados" quer dizer entregues ao backend: sem `fsync=True`, uma queda de energia pode deixar uma âncora à frente do arquivo, e o verify então acusa truncamento. Com `anchor_every=0`, o padrão, o único ponto de controle é o do `close`. Sem âncoras, o truncamento só é detectado com `--expect-head`; com âncoras, até `anchor_every` registros do fim podem sumir sem aviso.

## Verificando com chave

```bash
aeon audit verify --key-file /etc/aeon/audit.key            # padrão: [aeon.audit] key_file
aeon audit verify --key-file antiga.key --key-file nova.key # chaves de antes e depois de uma rotação
aeon audit verify --key-file k --unkeyed-prefix 1200        # a chave foi ligada no seq 1200
aeon audit verify --require-mac                             # para CI: falha se os MACs não puderem ser conferidos
```

Com chave, todo registro precisa ter um MAC válido da chave ativa. Registros antes de `--unkeyed-prefix SEQ` podem não ter, e o registro em `SEQ` precisa ter, então um log cortado de volta à parte sem chave falha. Um registro da versão 1 depois de um da versão 2 falha, com ou sem chave. Sem chave, a cadeia continua sendo conferida, e o relatório diz quantos MACs não foram conferidos. O `aeon doctor` informa se há chave configurada e se ela carrega.

O verificador da 0.7 continua lendo logs da versão 2 (ele ignora os campos novos), e este lê logs da versão 1.

## O que detecta e o que não detecta

| Alteração | Detectada |
|---|---|
| um registro editado | sim, hash não confere |
| um registro removido do meio | sim, lacuna na sequência |
| registros reordenados | sim |
| uma linha corrompida | sim |
| registros removidos do **fim** | com uma âncora que os cubra, ou com `--expect-head` e um hash de cabeça guardado em outro lugar |
| a cadeia inteira reconstruída por quem tem acesso de escrita ao arquivo | com a chave (MAC não confere ou chave desconhecida), ou com uma âncora (cabeça não confere) |
| MACs removidos, ou registros rebaixados para a versão 1 | sim com a chave; um rebaixamento depois de um registro da versão 2 também sem ela |
| a cadeia inteira reconstruída por quem tem a chave | só com uma âncora fora do alcance dessa pessoa |

A chave protege contra quem tem o arquivo mas não a chave: o disco, um coletor de logs, um backup. No modo biblioteca o agente e o gate dividem o processo, então código rodando nesse processo consegue ler a chave. Para manter a chave longe do agente, rode o gate num processo próprio (o runtime) e entregue a chave só a ele. Detalhes em [Limites conhecidos](../known-limits.md).

## Escrita fora do caminho de decisão

`emit` coloca o evento numa fila limitada (10.000 por padrão) e retorna. Uma thread de escrita sela e grava em lotes. Consequências:

- Se a fila encher, o evento é descartado, contado, e um registro `audit.gap` é escrito depois. No teste de rajada versionado (50.000 eventos sem pausa) 2.081 foram descartados. A 1.000 eventos/s nenhum foi.
- Se o armazenamento falhar, os registros esperam em memória (limitada), a thread tenta de novo com espera crescente e, quando o armazenamento volta, ela escreve primeiro um registro `audit.backend_error`, então a queda fica na cadeia.
- Acréscimos JSONL são tudo ou nada: se uma escrita ou fsync falhar, o lote parcial é truncado. Uma quebra de linha final ausente é reparada quando o arquivo é reaberto, e arquivos novos são criados com modo `0600`.
- Um processo de escrita por arquivo de log. Dois processos acrescentando ao mesmo arquivo bifurcam a cadeia.

## Backends

JSONL (padrão, `.aeon/audit.jsonl`), SQLite (`sqlite:.aeon/audit.db` ou um caminho `.db`) e um backend em memória para testes. `aeon audit tail` (`-n 0` não imprime nada) e `aeon audit export --format jsonl|csv` leem qualquer um. A exportação CSV neutraliza células que começam como fórmulas de planilha. Não há backend Postgres.
