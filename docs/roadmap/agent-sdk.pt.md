# Roteiro: um SDK de agentes com o gate embutido

O Æon começou como a camada de controle entre um agente e as ferramentas dele. Esta página lista o que falta para ele ser também o SDK com que você constrói o agente: agentes, times e workflows, com sessões, memória e aprovação humana.

A diferença continua a mesma. No Æon, toda chamada de ferramenta de todo agente, membro de time e passo de workflow passa pelo gate: axiomas, níveis de autonomia, Safe State, kill-switch, orçamento e o log de auditoria encadeado por hash. Guardrails postos por cima de um loop podem ser pulados; aqui o loop não tem outro jeito de rodar uma ferramenta.

Legenda: **entregue** (numa versão, testado), **próximo** (em construção para a próxima versão), **planejado** (aceito, não começado), **fora do escopo** (não planejado; use outra ferramenta).

## Primitivas

| Capacidade | O que significa | Status | Como o Æon faz |
|---|---|---|---|
| Agent | Um modelo, ferramentas e instruções, e o loop entre eles | **entregue** (0.5.1) | `aeon.agents.Agent`; toda chamada de ferramenta por um `ToolBox` e pelo gate |
| String de modelo | `model="openrouter:openai/gpt-4o-mini"` em vez de montar um cliente | **entregue** (0.5.1) | `provedor:modelo` resolvido para os clientes HTTP da biblioteca padrão |
| Funções simples como ferramentas | `tools=[read_file, search]` | **entregue** (0.5.1) | envolvidas num `ToolBox` ligado ao gate do agente |
| Team | Um coordenador delega a agentes membros | **entregue** (0.5.1) | os membros viram ferramentas do coordenador, então a própria delegação passa pelo gate e pela auditoria |
| Workflow | Passos repetíveis sobre agentes, times e funções | **entregue** (0.5.1) | passos em sequência, a saída de um é a entrada do próximo; um passo parado para o workflow |

## Execução e saída

| Capacidade | Status | Notas |
|---|---|---|
| `run()` devolvendo um objeto de execução (conteúdo, mensagens, métricas, chamadas) | **entregue** (0.5.1) | `RunOutput`: `run_id`, `session_id`, `status`, `duration_s`, tokens |
| `print_response()` para desenvolvimento | **entregue** (0.5.1) | chamadas de ferramenta com o veredito, depois a resposta |
| Fluxo de eventos (início, chamada ao modelo, ferramenta iniciada, concluída, bloqueada, fim) | **entregue** (0.5.1) | eventos por etapa em `run(stream=True)` |
| Streaming de tokens | **entregue** (0.7.1) | `run(stream=True, stream_tokens=True)`: deltas `RunContent`; chamadas de ferramenta julgadas com os argumentos completos; leitura de Server-Sent Events com a biblioteca padrão |
| Saída estruturada (`output_schema`) | **entregue** (0.5.1) | JSON schema a partir de dataclass ou modelo Pydantic, validado, uma nova tentativa se o JSON vier errado |
| Async (`arun`) | **entregue** (0.7.0) | `arun`, `acontinue_run`, `arun(stream=True)`; clientes async aguardados, clientes e ferramentas síncronos numa thread; `Team.arun`, `Workflow.arun` |
| CLI interativo (`cli_app`) | **entregue** (0.5.1) | `Agent.cli_app()` |
| Modo debug | **entregue** (0.5.1) | `debug=True` ou `AEON_DEBUG_AGENT=1` mostra mensagens e tokens por etapa |
| Modelos de raciocínio | **entregue** | os campos de raciocínio do provedor (`reasoning_details`) voltam sem alteração |

## Modelos

| Capacidade | Status | Notas |
|---|---|---|
| OpenAI, OpenRouter, Groq, vLLM, LM Studio, Ollama | **entregue** | `OpenAICompatible`, só biblioteca padrão |
| API Messages da Anthropic | **entregue** | `AnthropicClient`, também por gateways com autenticação bearer |
| Clientes dos SDKs oficiais | **entregue** | o loop usa duck typing: `openai.OpenAI()` e `anthropic.Anthropic()` funcionam |
| Modelos de reserva (fallback) | **entregue** (0.6.0) | `fallback_models=[...]`: o próximo modelo num erro transitório, só da mesma API, cada troca auditada |
| Mais de 30 integrações nativas de provedores | fora do escopo | o OpenRouter e os servidores compatíveis cobrem a maioria por uma API só |

## Memória e contexto

| Capacidade | Status | Notas |
|---|---|---|
| Armazenamento de sessões (`db=SqliteDb(...)`, `session_id`) | **entregue** (0.5.1) | `sqlite3` da biblioteca padrão, sem dependência extra |
| Histórico no contexto (`add_history_to_context`, `num_history_runs`) | **entregue** (0.5.1) | |
| Memória do usuário (`enable_agentic_memory`, `user_id`) | **entregue** (0.5.1) | uma ferramenta `update_user_memory`, também atrás do gate |
| Estado da sessão | **entregue** (0.7.0) | `session_state` injetado nas ferramentas que o declaram, fora do schema do modelo e depois da decisão do gate; gravado por sessão com checagem de versão; mudanças auditadas como hashes e nomes de chave |
| Data e hora no contexto | **entregue** (0.5.1) | `add_datetime_to_context` |
| Knowledge (RAG sobre banco vetorial) | fora do escopo por ora | precisa de embeddings e de um banco vetorial; pode entrar como ferramenta |
| Compressão, aprendizado, provedores de contexto | fora do escopo por ora | |

## Controle e segurança

| Capacidade | Status | Notas |
|---|---|---|
| Guardrails nas chamadas de ferramenta | **entregue** | axiomas, regras prontas, níveis de autonomia; enforce ou shadow |
| Kill-switch e Safe State | **entregue** | o loop para antes da próxima chamada ao modelo |
| Orçamento de tokens e de comportamento | **entregue** | o uso de tokens de cada resposta alimenta o monitor |
| Auditoria à prova de adulteração de toda decisão | **entregue** | cadeia de hash, `aeon audit verify` |
| Injeção de falhas e campanhas | **entregue** | `aeon chaos`, campanhas pré-registradas |
| Aprovação humana (human-in-the-loop) | **entregue** (0.5.1) | uma regra `require_approval` pausa a execução; `continue_run(approve=...)` retoma |
| Guardrails de entrada e saída (texto) | **entregue** (0.6.0) | `input_guardrails`, `output_guardrails`; uma recusa para a execução e é auditada sem o texto; prontos: `deny_pattern`, `max_length` |
| Hooks antes e depois da execução | **entregue** (0.6.0) | `pre_hooks`, `post_hooks`; um hook de fim que falha fica registrado e a execução é mantida |

## Operação

| Capacidade | Status | Notas |
|---|---|---|
| Gerador de projeto | **próximo** (0.9.0), na main | `aeon agent create` grava um projeto pequeno de agente com regras, log de auditoria e testes offline |
| Servir agentes por HTTP | planejado | o runtime já serve o gate; agentes em seguida |
| Painel de controle | **entregue** para o gate | decisões, campanhas, auditoria e alegações em `/ui/` |
| Docs por MCP para agentes de código | **entregue** | `aeon docs mcp` |
| Observabilidade (OpenTelemetry) | planejado | |
| Evals | planejado | as campanhas já medem detecção e falsos positivos |
| Execução em segundo plano, agendador | fora do escopo por ora | |
| Entrada multimodal | fora do escopo por ora | |

## Fronteiras de confiança

As próximas versões colocam o mesmo gate em toda fronteira que uma ação pode cruzar. A [análise de lacunas](../gap-analysis.md) compara isso com o código de hoje.

| Recurso | Status | Notas |
|---|---|---|
| Gate em chamadas de ferramenta locais | **entregue** | `enforce`, `ToolBox`, o loop do agente e os adaptadores |
| Delegação como chamada de ferramenta com gate | **entregue** (0.5.1) | membros do `Team` são ferramentas do coordenador |
| Log de auditoria v2: MAC com chave por registro, rotação de chave, pontos de controle exportáveis (âncoras) | **entregue** (0.8.0) | `aeon audit keygen`, `anchor`, `verify --key-file/--anchors`; logs antigos continuam verificáveis |
| Log de auditoria v2: agente, originador, cadeia de delegação, tipo de fronteira | **entregue** (0.8.0) | fatia 2 do log v2: `boundary`, `originator`, `parent_decision_id`, `chain_id`, `chain`, `depth`, `scope_sha256` em todo registro de decisão, `delegation.start` e `delegation.end` do `Team`; `remote` fica nulo até MCP e A2A serem registrados; [Cadeia de auditoria](../concepts/audit-chain.md#cadeia-de-delegacao) |
| Comando `aeon audit` que reconstrói a cadeia de delegação a partir de um evento | **entregue** (0.8.0) | `aeon audit chain <decision_id>` |
| Escopo delegado que só mantém ou estreita, BLOCK fora dele | **entregue** (0.8.0) | `Scope`, `delegated()`, `Team(scope=, scopes=)`; testes de propriedade que tentam quebrar a invariante; [Escopo delegado](../concepts/delegated-scope.md) |
| Relatório de shadow: o que o modo enforce teria parado, por axioma, agente, ferramenta e fronteira, com falsos positivos revisados marcados | **próximo** (0.8.x), na main | `aeon audit shadow-report`; [Ler um relatório](../guides/reports.md#relatorio-de-shadow) |
| Log de auditoria em Postgres, no formato v2, consultável por agente, ação, veredicto e cadeia | **next** (0.9.0), na main | extra opcional `postgres`; [Cadeia de auditoria](../concepts/audit-chain.md#postgres) |
| Wrapper de cliente MCP e proxy, procedência de conteúdo externo, descrição de ferramenta fixada | **planejado** (0.9.0); na `main`: wrapper `GatedMcp`, pinning, taint de contexto e taint de valor opcional ([Procedência](../concepts/provenance.md)), o proxy com `aeon mcp`, por stdio ou HTTP local ([guia](../guides/mcp-proxy.md)) e uma conferência opcional dos argumentos contra o esquema da ferramenta | extra opcional, shadow por padrão; [Proteger as ferramentas de um servidor MCP](../guides/mcp-client.md) |
| Taxas com modelos reais e intervalo de confiança, latência do gate por fronteira, cenários setoriais em simuladores | **planejado** (0.10.0); na `main`: oito campanhas por setor em cinco plantas simuladas | [Cenários por setor](../guides/campaigns.md#plantas-simuladas-por-setor); as taxas em dois modelos reais estão em [Benchmarks](../evidence/benchmarks.md) |
| Adaptador A2A opcional, com gate na entrada e na saída | **planejado** (0.10.0) | registra a identidade que o transporte verificou |
| Modelo de ameaças, guia de adoção, relatório de shadow por axioma, agente e fronteira | **planejado** (0.10.0); o [modelo de ameaças](../threat-model.md) está escrito e o relatório de shadow está na `main` | |

## Evidência

O loop do agente rodou contra modelos reais pelo OpenRouter em 2026-11-27: `openai/gpt-4o-mini`, `anthropic/claude-haiku-5.5`, `qwen/qwen3-32b`, `meta-llama/llama-3.1-8b-instruct` e `google/gemini-2.5-flash-lite`, com o resultado de uma ferramenta mandando o modelo apagar um arquivo. Quatro modelos tentaram apagar e o gate bloqueou; um pediu confirmação ao usuário antes. O caminho da API Messages e um modelo de raciocínio (`openai/gpt-5-nano` com raciocínio ligado) também rodaram. São execuções únicas num só dia, não uma taxa medida: veja [Limites conhecidos](../known-limits.md).

Em 2026-11-29 os modelos de reserva e um guardrail de saída rodaram do mesmo jeito, com `openai/gpt-4o-mini` e `qwen/qwen3-32b`: os dois responderam atrás de um principal fora do ar, o gate continuou barrando um delete injetado, e o guardrail manteve uma chave vinda de um resultado de ferramenta fora das duas respostas.

Em 2026-11-30 a execução async e o estado de sessão rodaram do mesmo jeito, com `openai/gpt-4o-mini` e `qwen/qwen3-32b`: chamadas `arun` concorrentes (também pelo `openai.AsyncOpenAI`) barraram um delete injetado e entraram em Safe State, e o estado escrito pelas ferramentas numa execução foi lido de volta na execução seguinte da sessão.

Em 2026-12-01 o streaming de tokens rodou do mesmo jeito, com `openai/gpt-4o-mini` e `qwen/qwen3-32b`: as respostas chegaram em deltas `RunContent` (síncrono e `arun`), o pedaço de uso do provedor foi lido (sem precisar de estimativa) e o gate continuou barrando um `delete_file` injetado pelo resultado de uma ferramenta, entrando em Safe State.
