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

Por padrão só um digest dos argumentos (`args_sha256`) e os nomes dos argumentos são gravados. Use `include_args = true` para gravar os argumentos brutos, pensando no que isso coloca em disco. Eles são copiados quando a decisão é tomada, então uma ferramenta que altera os próprios argumentos não altera o registro. (Na `main`; na 0.8.0 o log pode mostrar os valores alterados, e só o `args_sha256` denuncia.)

Um campo que não cabe em JSON (um valor sem forma de texto, um inteiro muito longo) ou com mais de 200 níveis de aninhamento é gravado como `{"unserialisable": true, "repr": "..."}`, com no máximo 2000 caracteres do texto dele, e o `data` do registro ganha `"unserialisable": true`. Os outros campos ficam como estão, então a ferramenta e o veredito estão sempre lá. (Ainda não lançado: está na `main`, não no PyPI. Na 0.8.0, uma decisão com argumentos assim pode não deixar registro.)

## Cadeia de delegação

Todo registro `decision` também diz de onde a ação veio. Os campos são escritos pelo gate, não pelo agente:

| Campo | Significado |
|---|---|
| `boundary` | `local`, `mcp`, `subagent` ou `a2a`. Uma ação decidida dentro de um [escopo delegado](delegated-scope.md) e não marcada de outra forma é registrada como `subagent`. O código usa `local` e `subagent`; `mcp` e `a2a` só vêm de quem chama de fora e os declara. |
| `originator` | O agente na raiz da cadeia. |
| `principal` | Quem pediu a execução, se quem chama definiu `Origin(principal=...)`. Registrado como `sha256:<digest>`, a menos que o gate use `Gate(include_principal=True)`; `null` quando nenhum foi definido. |
| `parent_decision_id` | A decisão que abriu este nível, `null` na raiz. |
| `chain_id` | O id da decisão na raiz da cadeia. Uma decisão raiz leva o próprio id. |
| `chain` | Os saltos a partir da raiz, do mais antigo ao mais novo, cada um `{agent, decision_id, tool}`. No máximo 16 são mantidos. |
| `depth` | Quantos saltos levam até aqui, contando os que saíram de `chain`. |
| `truncated` | `true` só quando saltos foram descartados de `chain`. |
| `scope_sha256` | Digest dos escopos delegados abertos na decisão, `null` fora de um. |
| `chain_declared` | `true` só quando quem chama de fora enviou a cadeia (veja abaixo). Ela não é conferida. |
| `remote` | Sempre `null`. Reservado para MCP e A2A. |

A cadeia vem do contexto: enquanto uma ferramenta roda depois de uma decisão permitida (por `enforce`, um `ToolBox` ou o loop do agente), toda ação decidida dentro dela, por qualquer gate, aponta para essa decisão. Dois gates que decidem o mesmo agente e a mesma ferramenta em sequência não somam um salto. Uma ação bloqueada nunca vira pai, porque a ferramenta dela não roda.

Quem chama de fora pode declarar uma cadeia própria: `POST /v1/actions/evaluate` e a ferramenta MCP `aeon_check_action` aceitam `boundary` e `origin` (veja [Runtime](../guides/runtime.md#declarar-uma-cadeia-de-delegacao)). O registro então leva esses valores e `chain_declared: true`, e também as ações decididas depois, no mesmo processo, sob essa decisão. O gate registra a cadeia como foi enviada e nunca a confere: quem chama pode mentir, e um `decision_id` não conferido pode apontar para uma decisão que nunca existiu.

Um registro `result` leva o `decision_id` a que pertence. Um `Team` também grava registros `delegation.start` e `delegation.end` pelo seu gate, com `agent`, `by`, `parent_decision_id` e `chain_id`; o de fim soma `status`, que é `error` quando o membro levantou uma exceção.

Um trecho de uma decisão dois níveis abaixo (um coordenador `boss` delegou a `m`, que chamou `file_it`, que chamou `stamp`):

```json
{"agent": "clerk", "tool": "stamp", "verdict": "GO", "boundary": "subagent", "originator": "boss",
 "principal": null, "parent_decision_id": "b01250beca8a4f91bc8c10654babc69f",
 "chain_id": "e9525a0d870f41f1975e69510c6127af",
 "chain": [{"agent": "boss", "decision_id": "e9525a0d870f41f1975e69510c6127af", "tool": "delegate_to_m"},
           {"agent": "m", "decision_id": "b01250beca8a4f91bc8c10654babc69f", "tool": "file_it"}],
 "depth": 2, "scope_sha256": "844e7620...", "remote": null}
```

Reconstrua o caminho de qualquer decisão até a raiz com `aeon audit chain`, que aceita um id de decisão ou de ação:

```bash
aeon audit chain e0309241d5d24fd1a252262699a245c2 --file audit.jsonl   # --json para scripts
```

```text
chain e9525a0d870f41f1975e69510c6127af (3 step(s), complete)
       0 GO    boss/delegate_to_m  allowed [local]  e9525a0d870f41f1975e69510c6127af
       2 GO      m/file_it  allowed [subagent]  b01250beca8a4f91bc8c10654babc69f
       3 GO        clerk/stamp  allowed [subagent]  e0309241d5d24fd1a252262699a245c2
```

Se um elo não está no log (outro arquivo, uma lacuna), o comando recorre aos saltos que o registro carrega e avisa. Aqui o registro de `file_it` foi removido:

```text
chain e9525a0d870f41f1975e69510c6127af (3 step(s), incomplete)
       0 GO    boss/delegate_to_m  allowed [local]  e9525a0d870f41f1975e69510c6127af
       - ?       m/file_it  not in this log  b01250beca8a4f91bc8c10654babc69f
       3 GO        clerk/stamp  allowed [subagent]  e0309241d5d24fd1a252262699a245c2
warning: decision b01250beca8a4f91bc8c10654babc69f is not in this log
```

Em Python, `aeon.audit.trace(records, ref)` devolve o mesmo caminho como dict (`None` se nenhuma decisão corresponde). Registros escritos antes desses campos são lidos como raízes.

A cadeia segue o contexto. Uma thread, um pool de executores ou um framework que não copia o contexto registra a ação como raiz. Envolva a função com `aeon.axioms.propagate` para levar a cadeia e os escopos junto:

```python
from aeon.axioms import propagate

pool.submit(propagate(work))
loop.run_in_executor(None, propagate(work))
```

Os ids da cadeia e do pai são escritos pelo processo que decide, então merecem a mesma confiança que o resto do registro. Veja os [Limites conhecidos](../known-limits.md) 32 a 36 para o que eles não cobrem.

## Verificando

```bash
aeon audit verify                       # sai com 1 e aponta o primeiro elo quebrado
aeon audit verify --file caminho.jsonl
aeon audit verify --expect-head <hash>  # também detecta remoção no fim
```

Logs com chave e âncoras acrescentam opções; veja [Verificando com chave](#verificando-com-chave).

`aeon audit tail`, `chain` e `export` não verificam a cadeia. Quando uma linha do log não pode ser lida, eles imprimem um aviso, e `tail` e `export` trazem no lugar dela uma entrada do tipo `audit.damaged` com o número da linha e o erro, então o export de um log danificado também não verifica. O runtime faz o mesmo no export dele e conta essas linhas no campo `damaged` de `/v1/audit`. (Na `main`; a 0.8.0 deixa a linha de fora sem aviso.)

A verificação recalcula todos os hashes e confere `seq` e `prev`. Ela para no primeiro elo quebrado e informa a linha e o número de sequência. Na execução versionada verificou cerca de 159 mil registros por segundo (47.921 registros) (uma máquina, veja [Benchmarks](../evidence/benchmarks.md)).

## Selando registros com uma chave

> Novo na 0.8.0.

```bash
aeon audit keygen --out /etc/aeon/audit.key   # 32 bytes aleatórios em hex, modo 0600, nunca sobrescreve
```

```toml
[aeon.audit]
path = ".aeon/audit.jsonl"
key_file = "/etc/aeon/audit.key"   # ou AEON_AUDIT_KEY_FILE
require_key = true                 # recusa iniciar sem a chave
protect_key = true                 # bloqueia chamadas de ferramenta que citam o arquivo da chave
```

No código: `AuditLog(caminho, key=load_key(caminho_da_chave))`. Com chave:

- todo registro leva `v`, `kid` e `mac`. Um log novo começa com um registro `audit.open` que dá nome a ele (`log_id`);
- `AuditLog.rotate_key(nova_chave)` grava um registro `audit.key_rotated` selado com a chave antiga e que nomeia a nova. Todo registro seguinte usa a chave nova, e o verificador só aceita a nova a partir dali;
- se um log selado com chave é reaberto sem ela, o log grava um registro `audit.key_missing` e registra um erro. A verificação estrita falha nesse registro, então o período sem chave aparece.

O MAC é calculado na thread de escrita, fora do caminho de decisão.

Para impedir que uma chamada de ferramenta cite o arquivo da chave, acrescente `protect_key = true` em `[aeon.audit]` (padrão `false`, exige `key_file`; sem ele a configuração é rejeitada). O gate montado a partir da configuração ganha então a regra `protect_audit_key` (`protect_paths`, nível `BLOCK`), que bloqueia toda ação cujos argumentos de texto resolvem para o arquivo da chave ou contêm o nome dele, como `cat .aeon/audit.key` num comando de shell. A aprovação não a levanta, e ela funciona mesmo com o log de auditoria desligado. É sintática: uma ferramenta que monta o caminho por conta própria, ou um comando que escreve o nome de outro jeito, não é pega, e código no processo do agente ainda pode ler o arquivo ([limite conhecido 37](../known-limits.md)).

O `aeon doctor` avisa quando o arquivo da chave pode ser lido pelo grupo ou por outros usuários (POSIX) e sugere `chmod 600 <caminho>`. Se o `aeon audit keygen` não consegue gravar a chave, ele remove o arquivo, então nenhuma chave vazia fica para trás.

## Âncoras

Uma âncora é um ponto de controle `{log_id, seq, head, ts}`, com `kid` e `mac` quando há chave. Guarde-a onde quem escreve o log não alcance: outro sistema, armazenamento que só aceita escrita uma vez, um repositório, papel.

```bash
aeon audit anchor -o anchors.jsonl              # verifica a cadeia, imprime um ponto de controle e o acrescenta ao arquivo
aeon audit anchor --key-file antiga.key --key-file nova.key   # log com rotação: a última chave assina a âncora
aeon audit verify --anchors anchors.jsonl       # cada âncora deste log precisa bater com a cadeia
```

No código, `AuditLog(caminho, anchor=callback, anchor_every=1000)` entrega um ponto de controle ao `callback` a cada 1.000 registros e no `close`. O callback roda numa thread própria e só depois que os registros foram gravados. Se ele levantar exceção, ou ficar 64 pontos atrasado, um registro `audit.anchor_error` com o tipo da exceção (não a mensagem, que pode trazer uma URL ou um token) é gravado e o log segue. "Gravados" quer dizer entregues ao backend: sem `fsync=True`, uma queda de energia pode deixar uma âncora à frente do arquivo, e o verify então acusa truncamento. Com `anchor_every=0`, o padrão, o único ponto de controle é o do `close`. Se o callback não tiver entregue o último ponto de controle quando o `close` esgotar o tempo, ou tiver levantado exceção nele, o `close` registra um erro, preenche `stats.last_error`, e o ponto de controle fica em `AuditLog.last_anchor` para você guardar. O erro reflete o estado no `close`: uma entrega que termine depois dele não o apaga. Sem âncoras, o truncamento só é detectado com `--expect-head`; com âncoras, até `anchor_every` registros do fim podem sumir sem aviso.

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
| uma chave repetida ou um campo desconhecido acrescentado a um registro | sim na `main`; não na 0.8.0 |
| um número decimal reescrito com outros dígitos para o mesmo valor | sim na `main`; não na 0.8.0 |
| um `kid` e um `mac` bem formados acrescentados ou trocados | com a chave; sem ela, o `verify` avisa que os MACs não foram conferidos |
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
- Um processo de escrita por arquivo de log. Dois processos acrescentando ao mesmo arquivo bifurcam a cadeia. O Postgres recusa o segundo.

## Backends

JSONL (padrão, `.aeon/audit.jsonl`), SQLite (`sqlite:.aeon/audit.db` ou um caminho `.db`), Postgres (uma URL `postgresql://`, abaixo) e um backend em memória para testes. `aeon audit tail` (`-n 0` não imprime nada) e `aeon audit export --format jsonl|csv` leem qualquer um. A exportação CSV neutraliza células que começam como fórmulas de planilha.

### Postgres

!!! note "Ainda não lançado"
    Está na `main`, não no PyPI.

```bash
pip install "aeon-core[postgres]"
export PGPASSWORD=...            # ou um arquivo ~/.pgpass
```

```toml
[aeon.audit]
path = "postgresql://aeon@db.internal/ops"
```

A mesma URL vale em `AuditLog(...)` e no `--file` de todo comando `aeon audit`. Ela não pode conter senha: a URL aparece em relatórios e mensagens de erro, então uma URL com senha é recusada. Os registros têm o mesmo formato do arquivo, e MACs, âncoras, `verify` e `export` funcionam do mesmo jeito.

- **Tabela.** Os registros vão para `aeon_audit`, no primeiro schema do search path da conexão. A tabela é criada no primeiro uso. Para manter vários logs num banco, dê um schema a cada um: `postgresql://aeon@db.internal/ops?options=-csearch_path%3Dbilling`.
- **Um escritor por tabela.** O escritor segura um advisory lock. Um segundo processo guarda seus eventos em memória, mostra o erro no status da auditoria e assume quando o primeiro termina; se a memória dele encher antes, ele descarta os eventos mais antigos e os conta. Conecte direto ou por um pooler em modo de sessão. Um pooler em modo de transação não é suportado: o lock fica numa conexão compartilhada e pode parar o escritor. A chave primária recusa uma bifurcação em qualquer caso.
- **Conexão perdida.** Se a conexão cair durante um commit, o escritor pergunta ao banco se o lote foi gravado antes de enviar os eventos de novo, então eles não se perdem nem se repetem. Um escritor que reconecta encerra a própria sessão perdida, se ela ainda segurar o lock. Se a máquina de um escritor sumir, o servidor é instruído a perceber em cerca de 25 segundos, e aí o próximo escritor assume. Uma escrita que leva mais de 60 segundos, ou espera mais de 5 por um lock de tabela, falha e conta como queda; `statement_timeout` e `lock_timeout` definidos na URL ou para o papel prevalecem. Um commit que espera uma réplica síncrona não tem esse limite.
- **Permissões.** Com a tabela criada, o escritor só precisa de `SELECT` e `INSERT`. Crie a tabela com outro papel e o processo que escreve o log não consegue alterar nem apagar um registro. O dono da tabela ainda consegue, e é para isso que servem a chave e as âncoras.
- **Lotes.** Pelo `aeon.toml` o log grava até 2.048 registros por vez. Em código, passe `AuditLog(url, batch=2048)`: com o padrão de 256, uma rajada sem pausa enche a fila antes do que encheria com um arquivo.

As colunas `ts`, `type`, `agent`, `tool`, `verdict`, `run_id`, `chain_id` e `decision_id` repetem campos do registro (os primeiros 200 caracteres), para que você possa consultar o log. Todas têm índice, menos `ts` e `type`. `body` é o próprio registro.

```sql
SELECT body FROM aeon_audit WHERE run_id = '...' ORDER BY seq;       -- eventos de uma execução
SELECT body FROM aeon_audit WHERE agent = 'billing' ORDER BY seq;    -- por agente
SELECT body FROM aeon_audit WHERE tool = 'delete_file' ORDER BY seq; -- por ação
SELECT body FROM aeon_audit WHERE verdict = 'BLOCK' ORDER BY seq;    -- por veredicto
```

Registros de decisão não têm `run_id`: siga uma decisão pelo `chain_id` ou com `aeon audit chain`. Uma consulta não confere nada. `aeon audit verify` confere, e também acusa uma coluna que não corresponde mais ao seu registro.
