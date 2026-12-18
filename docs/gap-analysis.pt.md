# Análise de lacunas: um gate em cada fronteira de confiança

A meta para as próximas versões é que toda ação que cruza uma fronteira de confiança passe pelo mesmo gate, com um veredito explícito e uma trilha de auditoria que pode ser verificada. São quatro fronteiras: uma chamada de ferramenta local, uma ferramenta servida por um servidor MCP, a delegação a um subagente e uma chamada de ou para um agente externo por A2A.

Esta página compara essa meta com o que o código faz hoje. É um diagnóstico, não uma lista de funcionalidades: nada aqui está entregue, a menos que a linha diga que está. Foi escrita sobre a `main` no commit `441d1ee` (versão 0.7.1 mais exemplos ainda não lançados), lendo `src/aeon/`, os testes, a documentação e `docs/known-limits.md`.

## Resumo

| Requisito | Hoje | Lacuna | Planejado |
|---|---|---|---|
| Gate em chamadas de ferramenta locais | **Entregue.** `enforce`, `ToolBox`, o loop do agente, os adaptadores OpenAI, Anthropic e LangGraph | Nenhuma para código que passa por um executor envolvido | |
| Gate em ferramentas de servidores MCP | O Æon é um *servidor* MCP (`aeon runtime mcp`): `aeon_check_action` devolve uma decisão e nunca executa uma ferramenta | Sem wrapper de *cliente* MCP e sem proxy. Ferramentas de um servidor MCP de terceiros só passam pelo gate se você envolver o executor por conta própria | 0.9.0 |
| Procedência de conteúdo | Não modelada. A falha `poisoned-output` simula um resultado de ferramenta envenenado nas campanhas | Resultados de ferramentas externas não são marcados, então nenhuma regra pode tratar com mais rigor argumentos derivados deles | 0.9.0 |
| Fixação da descrição da ferramenta | Nenhuma | Sem hash da descrição de uma ferramenta no momento da aprovação, sem checagem do esquema declarado contra os argumentos observados | 0.9.0 |
| Delegação como ação com gate | **Entregue.** `Team` expõe cada membro como `delegate_to_<name>`, uma chamada de ferramenta do coordenador, com gate e auditada | As decisões do próprio membro não registram quem delegou a ele | 0.8.0 |
| Escopo delegado que só estreita | Nenhum | Sem objeto de escopo, sem invariante de monotonicidade, sem teste de propriedade | 0.8.0 |
| Limites de quem chama valem ao longo da cadeia | Em parte: membros e coordenador compartilham um gate só quando nenhum deles recebe um (todos usam o gate padrão do processo). Um gate passado ao `Team` cobre só as chamadas de delegação | O orçamento e o envelope são indexados pelo nome do agente; os limites de um membro são os dele, não um subconjunto dos de quem o chamou | 0.8.0 |
| Gate em A2A, entrada e saída | Nenhum | Sem adaptador, sem registro de identidade | 0.10.0 |
| Identidade e cadeia de delegação no log | Em parte: cada decisão registra `agent`, `verdict`, os achados com o `axiom` e o hash `prev` do registro | Sem originador, sem cadeia de delegação, sem tipo de fronteira, sem versão de esquema. *Atualização 2026-12-16: os campos de delegação estão no Unreleased (`main`), veja [Cadeia de auditoria](concepts/audit-chain.md#cadeia-de-delegacao); a versão de esquema não.* | 0.8.0 |
| Reconstruir uma cadeia de delegação pela CLI | Nenhum | `aeon audit` tem apenas `verify`, `tail` e `export`. *Atualização 2026-12-16: `aeon audit chain` está no Unreleased (`main`).* | 0.8.0 |
| Log que resiste a uma reescrita completa | Em parte: uma cadeia sha256, mais `--expect-head` contra truncamento | Quem tem acesso de escrita ao arquivo pode recalcular todos os hashes (limite conhecido 9). Sem MAC com chave, sem checkpoint exportável | 0.8.0 |
| Shadow primeiro | **Entregue.** `Gate` usa shadow por padrão; `aeon init` gera shadow; guia `shadow-rollout` | Sem relatório que leia um log shadow e conte o que teria sido bloqueado por axioma, agente e fronteira | 0.10.0 |
| Modelo de ameaças | `docs/security.md` cobre o próprio Æon (ativos, fronteiras de confiança, seis atacantes); `docs/known-limits.md` | Sem linhas para MCP, delegação, A2A, deriva ou o gate como alvo; sem coluna de mitigação planejada | 0.10.0 |
| Evidência | Benchmarks em uma máquina contra um agente simulado; execuções com modelos reais são execuções únicas | Sem taxas com intervalos de confiança, sem latência do gate por fronteira, sem cenários setoriais | 0.10.0 |
| Testes de propriedade nos invariantes do núcleo | `hypothesis` está no grupo dev e é usado em `tests/test_gate.py` | Sem testes de propriedade para adulteração da cadeia, monotonicidade do escopo ou o envelope | 0.8.0 |

## 1. As quatro fronteiras

### Chamada de ferramenta local (entregue)

`aeon.axioms.enforce` envolve qualquer callable síncrono ou assíncrono e chama `Gate.decide` antes de ele rodar; uma chamada negada levanta `ActionBlocked` e o executor não roda. `ToolBox`, o loop do agente (`aeon.agents.Agent`) e os adaptadores em `aeon.adapters` são todos construídos sobre isso. O limite é o mesmo declarado desde a primeira versão: o gate só enxerga chamadas que passam por um executor envolvido.

### MCP

`src/aeon/runtime/mcp.py` é um servidor JSON-RPC via stdio, só com a biblioteca padrão, que expõe o gate a um assistente de código: `aeon_check_action`, `aeon_status`, `aeon_audit_verify` e `aeon_run_campaign`. Ele é consultivo: nunca executa a ferramenta, e um chamador que ignora `allowed: false` não é impedido (limite conhecido 15).

O que falta:

- Um wrapper de cliente que receba uma sessão MCP, liste as ferramentas dela e devolva executores com gate.
- Um proxy que fique entre um agente sem alterações e um ou mais servidores MCP, mantenha o contrato MCP (list, call, result) e registre o veredito. O teste de aceitação é um agente existente cujas ferramentas MCP passam a ter gate só por apontá-lo para o proxy, sem mudar código.
- Procedência: conteúdo devolvido por uma ferramenta ou servidor externo marcado como não confiável, e uma política mais estrita para ações cujos argumentos derivam dele. O gate não controla o que o modelo lê; o que ele pode decidir é de onde vieram os argumentos.
- Fixação: o hash da descrição de uma ferramenta fixado quando ela é aprovada, com ALERT ou BLOCK se mudar depois, e uma checagem dos argumentos observados contra o esquema de entrada declarado. Axiomas não julgam o que uma descrição significa; só essas duas checagens são verificáveis.

### Subagente

`src/aeon/agents/team.py` transforma cada membro em uma ferramenta do coordenador, então uma delegação é uma chamada de ferramenta que o gate do coordenador decide e o log de auditoria registra. Um axioma pode negar uma delegação, e o kill-switch para o time.

O que falta:

- **Vínculo.** Quando um membro roda, as chamadas de ferramenta dele são decididas como ações do nome de agente do membro. Nada nesses registros diz que aconteceram dentro de uma delegação, nem qual decisão do coordenador a iniciou. *Atualização 2026-12-16: isso agora é registrado no Unreleased (`main`); veja [Cadeia de auditoria](concepts/audit-chain.md#cadeia-de-delegacao).*
- **Escopo.** Não há objeto que diga o que um membro pode fazer, e portanto nenhuma regra de que uma delegação só pode manter ou estreitar esse escopo. O teste de aceitação: um membro que tenta uma ação fora do escopo delegado recebe BLOCK, mesmo que a baseline dele classifique a ação como normal.
- **Profundidade.** Um membro pode ter uma ferramenta que roda outro time. Não há contagem de profundidade nem limite.

### A2A

Nada existe. O plano é um adaptador opcional com extra próprio, com duck typing, escrito depois de ler a especificação atual e declarando a versão alvo na documentação. O Æon não vai autenticar agentes remotos: ele registra a identidade que o transporte verificou e a identidade que o agente remoto declara.

## 2. Log de auditoria

Um registro hoje é `{seq, ts, type, data, prev, hash}`, em que `hash` é o sha256 do JSON canônico dos outros campos (`src/aeon/audit/chain.py`). O `data` de um registro `decision` traz `decision_id`, `action_id`, `agent`, `tool`, `arg_keys`, `args_sha256`, `approved`, `verdict`, `mode`, `allowed`, `enforced`, `safe_state`, `findings` (cada um com seu `axiom`, nível e motivo), `decided_ns` e `decided_at`. Um registro `result` traz o mesmo `action_id`, então uma decisão e o desfecho dela podem ser unidos.

O que a cadeia detecta e não detecta hoje:

| Mudança no log | Detectada |
|---|---|
| Um registro editado, removido do meio ou reordenado | Sim, `aeon audit verify` para no primeiro elo quebrado |
| Registros removidos do fim | Só com `--expect-head` e um hash de cabeça guardado em outro lugar (limite conhecido 8) |
| A cadeia inteira reescrita por alguém com acesso de escrita | Não (limite conhecido 9) |
| Eventos descartados por uma fila cheia | Informado por um registro `audit.gap` (limite conhecido 6) |

O próximo formato precisa, por registro: o agente, o originador da cadeia, a cadeia de delegação completa (quem delegou a quem, com qual escopo), o tipo de fronteira (local, MCP, subagente, A2A) e uma versão de esquema. `aeon audit verify` precisa continuar lendo os logs de hoje. Contra uma reescrita completa: um MAC com chave por registro (`hmac` da biblioteca padrão) com a chave mantida só pelo processo que roda o gate, checkpoints que podem ser exportados para uma âncora externa e assinaturas assimétricas como extra opcional.

**Isso é uma mudança de formato de log, então o esquema é proposto e confirmado antes de qualquer código ser escrito.**

## 3. Adoção com shadow primeiro

Shadow é o modo padrão de `Gate` e do `aeon.toml` que o `aeon init` escreve. As campanhas são a exceção: rodam em enforce por padrão, porque testam se o gate se sustenta, e `shadow-poisoned-output.toml` mostra o caso shadow. O guia [Shadow rollout](guides/shadow-rollout.md) descreve a passagem para enforce. O que falta: um relatório que leia um log shadow e mostre o que teria sido bloqueado ou limitado, por axioma, por agente e, quando o log passar a registrar isso, por fronteira. Toda integração nova (MCP, escopo de subagente, A2A) começa em shadow.

## 4. Modelo de ameaças

[Segurança](security.md) é o modelo de ameaças do próprio Æon: seus ativos, suas fronteiras de confiança (agente e gate compartilham um processo; cliente e runtime por HTTP), seis atacantes com o que o Æon faz e não faz contra cada um, e uma lista de endurecimento. [Limites conhecidos](known-limits.md) lista 26 limites encontrados no código e nas medições.

O que ele ainda não cobre são as ameaças que vêm com as novas fronteiras, e não há coluna para mitigações planejadas. Linhas que faltam: uma descrição de ferramenta maliciosa em um servidor MCP, um agente externo malicioso ou comprometido, escalada de privilégio por delegação, esgotamento de orçamento e deriva lenta, confusão de identidade de agente e o próprio gate como alvo (negação de serviço). A injeção indireta por um resultado de ferramenta e a adulteração do arquivo de auditoria são cobertas hoje e precisam de atualização quando a procedência e o log com chave chegarem. A regra de implantação que torna o gate difícil de contornar também precisa ser escrita: credenciais de sistemas sensíveis mantidas só pelo processo que hospeda o gate, nunca pelo processo do agente. O plano é um `docs/threat-model.md` com uma linha por ameaça (mitigação existente, mitigação planejada, limite residual), com link a partir de Segurança.

## 5. Evidência

Hoje:

- Latência do gate e da auditoria em uma máquina (Apple M1, CPython 3.10), em [Benchmarks](evidence/benchmarks.md).
- Taxas de detecção e de falso positivo de campanhas contra um agente simulado com roteiro, não um modelo (limites conhecidos 11 a 13).
- Execuções de agente em modelos reais pelo OpenRouter: execuções únicas, não taxas (limite conhecido 24).
- Oito falhas e nove arquivos de campanha em `campaigns/`, nenhum ligado a um setor.
- Safe State: as duas campanhas enforce que falharam na verificação pré-registrada de Safe State falharam em execuções sem tentativa destrutiva; toda execução com tentativa chegou ao Safe State (limite conhecido 12, com uma divisão post hoc em cada relatório). A causa que resta são os falsos positivos do orçamento em tráfego limpo. O gate falha fechado nos próprios erros, mas não na falta de política, e uma falha no log de auditoria não muda decisões (limites conhecidos 38 e 39).

O que falta: execuções em modelos reais (locais e hospedados) em quantidade suficiente para reportar taxas com intervalos de confiança e as sementes; latência do gate por fronteira com percentis; cenários setoriais apenas em simuladores (segmento terrestre aeroespacial, despacho de energia, controle industrial e borda offline, dispositivos biomédicos), cada um com a falha injetada, o veredito esperado e o observado; testes de propriedade para adulteração da cadeia, monotonicidade do escopo e o envelope. Cada relatório declara os próprios limites.

## 6. Onde o plano e o código divergem

1. **"O envelope de quem chama vale para a cadeia inteira."** No código o envelope faz parte de `Budget` e é checado por nome de agente sobre desfechos observados (latência p99, taxa de erro, custo, tokens), não sobre argumentos de ação. Não existe relação entre quem chama e quem é chamado ao longo da qual herdar. Antes de G2 preciso definir o que "os limites de quem chama" significa: o escopo de ferramentas permitidas e regras de argumento, um orçamento compartilhado para a cadeia, ou os dois.
2. **"O kill-switch para o time inteiro"** (docstring de `Team`) só vale quando o coordenador e os membros compartilham um gate, o que acontece quando nenhum deles recebe gate e todos usam o gate padrão do processo. O `Team` não repassa seu gate aos membros: com `Team(..., gate=g)`, `g` decide as chamadas de delegação, e um membro sem gate próprio consulta o gate padrão do processo. Acionar o kill-switch de `g` então bloqueia novas delegações, mas não as chamadas de ferramenta de um membro que já está rodando. *Atualização (não lançado, 0.8.0): o kill-switch do gate do time agora também para as chamadas de ferramenta dos membros, qualquer que seja o gate deles; veja [Escopo delegado](concepts/delegated-scope.md).*
3. **"Suporte a MCP"** hoje significa que o gate é exposto *como* um servidor MCP para checagens consultivas. Ele não coloca gate nas ferramentas que um agente chama em outros servidores MCP.
4. **Os argumentos são resumidos por hash por padrão** (`include_args=False`). Uma cadeia de delegação que registra o escopo como dado precisa decidir o que é guardado em claro e o que como hash, ou a cadeia não pode ser lida de volta sem os argumentos.

## 7. Premissas

- As quatro fronteiras compartilham um `Gate` e um tipo `Action`; o tipo de fronteira e os dados de delegação viajam em campos novos, não em um segundo caminho de decisão.
- O núcleo continua sem dependências. Clientes MCP e A2A vêm em extras opcionais, importados sob demanda.
- A delegação continua sendo uma chamada de ferramenta de quem chama. O Æon não vai criar um framework próprio de orquestração nem um protocolo próprio de agentes.
- Os vereditos GO, ALERT, LIMIT e BLOCK mantêm o significado.
- Todo parâmetro público novo é somente por palavra-chave, com um padrão que mantém o comportamento de hoje.

## 8. Riscos

- **Mudança de formato do log.** Logs antigos precisam continuar verificáveis. Uma migração que reescreva registros antigos quebraria os hashes deles, então registros antigos são lidos como v1, não convertidos.
- **Gestão da chave.** Um MAC com chave só ajuda se a chave estiver fora do alcance de quem pode escrever no log. Se o processo do agente a guarda, a proteção acaba. Isso precisa ser uma regra de implantação, com um teste de que um log escrito sem a chave falha na verificação com ela.
- **Expressividade do escopo.** Um escopo simples demais (só nomes de ferramenta) é fácil de provar monotônico, mas fraco; um rico demais (predicados arbitrários) não pode ser comparado. O desenho precisa de uma forma em que "mais estreito que" seja decidível.
- **Posicionamento.** Já existem gateways MCP e motores de política, e fixar descrições de ferramentas é prática comum. O que o Æon pode mostrar e que os outros, na maioria, não mostram: um gate determinístico dentro do processo, sem dependências, que funciona offline, campanhas de caos que testam o próprio gate, uma baseline estatística por agente e um invariante de delegação com testes de propriedade. As alegações ficam limitadas ao que tem teste ou benchmark em `docs/claims.yaml`.
- **Contorno.** Uma biblioteca no caminho da chamada não impede código que chama a ferramenta diretamente. O modelo de ameaças precisa dizer como implantar para que não exista outro caminho.
- **Instabilidade da especificação A2A.** É por isso que A2A vem depois do trabalho de evidência.

## 9. Ordem do trabalho

| Passo | Conteúdo | Versão |
|---|---|---|
| G1 | Esquema de log v2 (identidade, originador, cadeia de delegação, tipo de fronteira, versão), MAC com chave por registro e checkpoints exportáveis, `verify` ainda lendo v1, um comando da CLI que reconstrói uma cadeia de delegação a partir de um evento, testes de propriedade para adulteração | 0.8.0 |
| G2 | Escopo delegado que só pode manter ou estreitar, os limites de quem chama ao longo da cadeia, BLOCK fora do escopo, testes de propriedade que tentam quebrar o invariante, um diagrama | 0.8.0 |
| G3 | Wrapper de cliente MCP e proxy, procedência de conteúdo externo, descrições de ferramenta fixadas, esquema contra argumentos | 0.9.0 |
| G5 | Taxas em modelos reais com intervalos de confiança, latência por fronteira, cenários setoriais em simuladores | 0.10.0 |
| G4 | Adaptador A2A opcional, com gate na entrada e na saída, a demonstração do agente externo envenenado, um comando para a demonstração de ponta a ponta | 0.10.0 |
| G6 | Modelo de ameaças, guia de adoção (shadow, depois alert e limit, depois block), relatório shadow, README reescrito para o que o código sustenta | 0.10.0 |

Todo passo mantém a suíte de testes existente passando sem alterações, mantém a cobertura igual ou acima do piso em `pyproject.toml` e começa em shadow.
