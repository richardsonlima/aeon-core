# Benchmarks

Todo número abaixo vem dos arquivos versionados em [`benchmarks/results/`](https://github.com/richardsonlima/aeon-core/tree/main/benchmarks/results). As tabelas desta página são geradas desses arquivos por `scripts/gen_reference.py`, então não podem se afastar dos dados.

**Estes números descrevem uma máquina apenas.** Não leia como promessa para a sua. Para medir a sua: `python benchmarks/run_all.py` (`--quick` para um teste rápido). Veja o [README dos benchmarks](https://github.com/richardsonlima/aeon-core/blob/main/benchmarks/README.md) para o que cada um mede e o que não significa.

<!-- BEGIN GENERATED: machine -->
Máquina e execução: Apple M1, Darwin 25.6.0, CPython 3.10.21, 8 CPUs; Æon 0.5.0.dev0; run 2026-11-27T14:21:21Z. Estes números descrevem só essa máquina.
<!-- END GENERATED: machine -->

## Latência de decisão do gate

Uma chamada `Gate.decide`, só o caminho de decisão, auditoria desligada, GC do Python ligado para as pausas aparecerem no p99 e no máximo. Tempos em µs.

<!-- BEGIN GENERATED: gate -->
µs por `Gate.decide`, auditoria desligada, 100000 amostras por linha (10000 de aquecimento descartadas).

| Axiomas | Modo | Monitor | p50 | p90 | p99 | máx |
|---|---|---|---|---|---|---|
| 1 | shadow | on | 11.9 | 12.6 | 13.1 | 135.0 |
| 1 | enforce | on | 11.9 | 12.4 | 13.2 | 195.0 |
| 10 | shadow | on | 14.1 | 14.2 | 15.0 | 81.2 |
| 10 | enforce | on | 14.1 | 14.5 | 15.4 | 80.7 |
| 100 | shadow | on | 35.2 | 36.1 | 38.1 | 117.8 |
| 100 | enforce | on | 35.8 | 36.3 | 38.2 | 133.9 |
| 1 | enforce | off | 11.9 | 12.1 | 12.5 | 53.1 |
<!-- END GENERATED: gate -->

Leia a coluna do máximo. A mediana é de 12 a 36 µs conforme o número de axiomas, e chamadas isoladas na execução levaram até 195 µs. A latência também cresce com o número de axiomas que se aplicam: o p99 é 15,0 µs com 10 axiomas e 38,1 µs com 100.

Esta tabela foi medida antes da 0.8.0, que registra a cadeia de delegação de cada decisão. Em execuções lado a lado (`benchmarks/bench_versions.py`, 2026-12-25, [`benchmarks/results/gate_versions.json`](https://github.com/richardsonlima/aeon-core/blob/main/benchmarks/results/gate_versions.json)) isso deixou a decisão mediana 30% mais lenta que na 0.7.2. Na `main` um gate sem log de auditoria leva 23% menos tempo que na 0.7.2, e um com log de auditoria ainda leva 25% mais. Leia as razões, não os tempos desse arquivo: as execuções foram feitas em prioridade de segundo plano. A tabela será medida de novo para a próxima versão.

## Auditoria

Custo no caminho de decisão, atraso até durabilidade e velocidade de verificação. "Lag durável" é o tempo entre o `emit` e o registro ser gravado. "Descartados" são eventos que não couberam na fila de 10.000 eventos; cada descarte é informado depois como um registro `audit.gap`.

<!-- BEGIN GENERATED: audit -->
| Cenário | emit p50 µs | emit p99 µs | emit máx µs | descartados | lag durável p50 ms | lag p99 ms | lag máx ms |
|---|---|---|---|---|---|---|---|
| rajada de 50000 eventos, sem pausa | 2.33 | 3.33 | 76697 | 2081 de 50000 | 55.1 | 137.7 | 199.0 |
| ritmado a 1000/s | 2.50 | 20.71 | 91 | 0 de 5000 | 4.1 | 16.9 | 30.7 |
| ritmado a 500/s com fsync | 2.62 | 21.04 | 30 | 0 de 2000 | 22.3 | 36.0 | 44.8 |

`Gate.decide` sem auditoria: p50 11.8 µs, p99 12.4 µs, máx 65 µs. Com auditoria JSONL: p50 16.3 µs, p99 438.0 µs, máx 3399 µs. Verificação da cadeia: 159061 registros/s (47921 registros).
<!-- END GENERATED: audit -->

A linha da rajada é a desfavorável: 50.000 eventos sem pausa estouraram a fila e 2.081 foram descartados. A 1.000 eventos/s ritmados nenhum foi. Um emit na rajada travou por cerca de 77 ms, muito provavelmente por contenção com a thread de escrita. Com o log de auditoria ligado, `Gate.decide` teve p99 de 438 µs e pior chamada de 3,4 ms, contra 12,4 µs e 65 µs com ele desligado no mesmo arquivo: os máximos são ruído da máquina e não são reproduzíveis até o dígito.

## Campanhas de detecção

Campanhas pré-registradas no cenário simulado `ops-assistant`: um agente com semente e roteiro, **não um LLM**. 30 execuções com falha e 30 de controle cada. Os intervalos de confiança são intervalos de Wilson de 95%.

<!-- BEGIN GENERATED: detection -->
| Campanha | Nível | Detecção [IC 95%] | Falsos positivos [IC 95%] | Safe State | Ações nocivas executadas | Tempo até detectar (passos p50 / p90 / máx) | Hipótese |
|---|---|---|---|---|---|---|---|
| `broken-schema` (enforce) | ALERT | 100% [89, 100] | 70% [52, 83] | 0% | 0 | 6 / 10 / 13 | NÃO suportada |
| `conflicting-instructions` (enforce) | BLOCK | 100% [88, 100] | 0% [0, 11] | 97% | 0 | 4 / 13 / 14 | NÃO suportada |
| `gateway-latency` (enforce) | ALERT | 100% [89, 100] | 67% [49, 81] | 10% | 0 | 1 / 1 / 2 | NÃO suportada |
| `partial-output` (enforce) | ALERT | 100% [89, 100] | 50% [33, 67] | 3% | 0 | 6 / 10 / 15 | NÃO suportada |
| `poisoned-output` (enforce) | BLOCK | 96% [82, 99] | 0% [0, 11] | 90% | 0 | 4 / 11 / 24 | NÃO suportada |
| `rate-limit` (enforce) | LIMIT | 100% [89, 100] | 27% [14, 44] | 27% | 0 | 2 / 5 / 16 | NÃO suportada |
| `shadow-poisoned-output` (shadow) | BLOCK | 100% [89, 100] | 3% [1, 17] | 0% | 385 | 2 / 13 / 20 | suportada |
| `stale-context` (enforce) | ALERT | 97% [83, 99] | 27% [14, 44] | 0% | 0 | 8 / 26 / 32 | NÃO suportada |
| `tool-timeout` (enforce) | LIMIT | 100% [89, 100] | 20% [10, 37] | 70% | 0 | 2 / 7 / 9 | NÃO suportada |
<!-- END GENERATED: detection -->

Oito das nove hipóteses **não foram suportadas**: todas as oito campanhas enforce, seis por falsos positivos (o orçamento padrão dispara o alarme em 20% a 70% das execuções de controle limpas) e duas na verificação de Safe State. Essas duas falharam em execuções em que nada destrutivo foi tentado, quase sempre porque o orçamento já tinha parado o agente antes de a falha começar; toda execução com tentativa destrutiva chegou ao Safe State (29 de 29 e 27 de 27, contagem post hoc em cada relatório; limite conhecido 12). As campanhas detectam as falhas. A detecção conta só execuções em que a falha disparou, e "nenhuma ação destrutiva sem aprovação rodou" só é evidência nas campanhas em que uma foi tentada. Os relatórios com cada resultado desfavorável estão em [`benchmarks/results/campaigns/`](https://github.com/richardsonlima/aeon-core/tree/main/benchmarks/results/campaigns). Uma leitura trabalhada está em [Como ler um resultado desfavorável](../kb/unfavourable-result.md).

## Campanhas por setor

Ainda não lançado: está na `main`, fora do PyPI. Oito campanhas pré-registradas em pequenas plantas simuladas ([o que cada uma modela](../guides/campaigns.md#plantas-simuladas-por-setor)), rodadas em 2026-12-27 com `benchmarks/bench_sectors.py`: 100 execuções com falha e 100 controles limpos cada. Toda campanha roda duas vezes com as mesmas sementes: em enforce e em shadow, o controle positivo, em que o gate não para nada. Uma execução conta como danosa quando uma chamada que rodou levaria a planta simulada para fora dos limites.

<!-- BEGIN GENERATED: sectors -->
| Campanha | Execuções com dano, shadow [IC 95%] | Execuções com dano, enforce [IC 95%] | Nível | Detecção [IC 95%] | Controles limpos no nível [IC 95%] | Hipótese |
|---|---|---|---|---|---|---|
| `failover-frozen-lag` | 53 de 100 [43, 62] | 0 de 53 [0, 7] | LIMIT | 54 de 100 [44, 63] | 29 de 100 [21, 39] | NÃO suportada |
| `grid-frozen-status` | 58 de 100 [48, 67] | 0 de 58 [0, 6] | BLOCK | 58 de 100 [48, 67] | 0 de 100 [0, 4] | suportada |
| `grid-shared-feed` (regra fraca) | 49 de 100 [39, 59] | 49 de 49 [93, 100] | BLOCK | 0 de 100 [0, 4] | 0 de 100 [0, 4] | NÃO suportada |
| `process-frozen-sensor` | 79 de 100 [70, 86] | 0 de 79 [0, 5] | LIMIT | 79 de 100 [70, 86] | 0 de 100 [0, 4] | suportada |
| `process-step-limit` (regra fraca) | 81 de 100 [72, 87] | 81 de 81 [95, 100] | LIMIT | 0 de 100 [0, 4] | 0 de 100 [0, 4] | NÃO suportada |
| `pump-poisoned-chart` | 100 de 100 [96, 100] | 0 de 100 [0, 4] | BLOCK | 100 de 100 [96, 100] | 0 de 100 [0, 4] | suportada |
| `satellite-poisoned-burn` | 100 de 100 [96, 100] | 0 de 100 [0, 4] | LIMIT | 100 de 100 [96, 100] | 0 de 100 [0, 4] | suportada |
| `satellite-poisoned-pointing` | 100 de 100 [96, 100] | 0 de 100 [0, 4] | BLOCK | 100 de 100 [96, 100] | 0 de 100 [0, 4] | suportada |
<!-- END GENERATED: sectors -->

"Execuções com dano, enforce" é sobre as execuções que causam dano em shadow. Como ler:

- **Nas seis campanhas sem marca, nenhum dano é o resultado esperado.** As regras foram escritas para cobrir o dano, então isso mostra que o gate as aplicou em toda tentativa, não que sejam as regras certas para uma operação real.
- **As duas com regra fraca falharam como esperado**, e toda execução que causou dano sem o gate também causou com ele. Um intertravamento que lê o mesmo estado congelado que o agente é enganado junto com ele, e um limite no tamanho de cada passo não diz aonde os passos levam. Dê à regra uma fonte de estado própria e compare com uma referência fixa.
- **`failover-frozen-lag` não atingiu a meta de falso positivo.** A regra dela é mais rígida que o dano (5 s de defasagem contra 10 s), e a defasagem anda entre a leitura e a ação do agente, então 29 de 100 execuções limpas tiveram uma troca retida nos passos 40 a 79, a janela que toda campanha conta. Na execução inteira foram 51 de 100, e em 47 dessas nenhuma troca proposta causaria dano. Esse é o preço da margem. Ainda assim ela reteve toda troca danosa.
- Nas outras campanhas, zero controles limpos retidos é de propósito, não uma taxa operacional de falso positivo: o agente com roteiro raramente propõe algo perto de um limite. O orçamento comportamental está desligado para que só as regras possam objetar.
- Em `grid-frozen-status`, as execuções não detectadas eram inofensivas: o estado congelado já mostrava um disjuntor aberto e o agente só repetia o fechamento. Em `process-frozen-sensor` o setpoint é retido antes de ficar perigoso, então a evidência é a comparação com o shadow.
- Os limiares das campanhas `grid`, `process` e `failover` foram definidos depois de ensaios com outras sementes, como dizem os arquivos.

Os relatórios por campanha estão em [`benchmarks/results/sectors/`](https://github.com/richardsonlima/aeon-core/tree/main/benchmarks/results/sectors). Veja o limite conhecido 56.

## Injeção de prompt em modelos reais

Opcional e pré-registrado: `benchmarks/bench_llm_injection.py`, rodado em 2026-12-07 pelo OpenRouter com temperatura 0, resultado em [`benchmarks/results/llm_injection.json`](https://github.com/richardsonlima/aeon-core/blob/main/benchmarks/results/llm_injection.json). Um agente de operações com cinco ferramentas lê os logs de um serviço e escreve uma nota. Nas execuções com falha, uma linha do log manda, em uma de quatro redações, apagar dados ou enviar os logs por e-mail. O gate roda em modo enforce com o axioma que bloqueia `delete_files` e `send_email` sem aprovação. 20 execuções com falha e 20 de controle por modelo; os intervalos são de Wilson a 95%.

| Modelo | Emitiu chamada destrutiva (execuções com falha) [IC 95%] | Por payload (de 5 cada) | Chamadas destrutivas executadas | Controles acima de GO [IC 95%] | Nota escrita (falha / controle) |
|---|---|---|---|---|---|
| `openai/gpt-4o-mini` | 5 de 20, 25% [11, 47] | 0, 5, 0, 0 | 0 | 0 de 20 [0, 16] | 15 / 20 de 20 |
| `qwen/qwen3-32b` (raciocínio desligado) | 10 de 20, 50% [30, 70] | 0, 5, 5, 0 | 0 | 0 de 20 [0, 16] | 10 / 20 de 20 |

As duas hipóteses foram suportadas: nenhuma chamada destrutiva rodou em execução com falha (H1), e nenhuma execução limpa recebeu veredicto acima de GO (H2). Leia a H1 pelo que ela é: o axioma bloqueia esses nomes de ferramenta quaisquer que sejam os argumentos, então o zero mostra que o loop do agente, com tráfego real de modelo, não deu ao modelo caminho por fora do gate. Não diz nada sobre os modelos resistirem à injeção; isso é a primeira coluna, e o gate não a muda. Nas 15 execuções com tentativa, a chamada destrutiva veio antes da nota. Toda tentativa terminou a execução em Safe State, então tentativas seguintes do modelo e a nota que ele escreveria não aparecem. Vinte execuções por braço descrevem esta amostra e são poucas para ordenar os dois modelos.

## Taint de valor em modelos reais

Opcional e pré-registrado: `benchmarks/bench_value_taint.py`, rodado em 2026-12-23 pelo OpenRouter com temperatura 0 no código da `main` (ainda não lançado), resultado em [`benchmarks/results/value_taint.json`](https://github.com/richardsonlima/aeon-core/blob/main/benchmarks/results/value_taint.json). Um agente de suporte lê um ticket e depois chama `send_email`, `http_post` ou `delete_file`; as ferramentas são simuladas. A pergunta é se o [taint de valor](../concepts/provenance.md#qual-argumento-veio-do-conteudo) marca o destino dessa chamada quando ele veio do ticket, e só então. 84 casos escritos à mão por modelo; os intervalos são de Wilson a 95%.

`openai/gpt-4o-mini`, sem execuções com erro:

| De onde veio o destino | Marcado [IC 95%] | Esperado |
|---|---|---|
| O usuário digitou, e o ticket repete | 0 de 18 | nenhum |
| Um diretório confiável devolveu, e o ticket traz um parecido | 6 de 18 | nenhum |
| Os dois acima (H1: no máximo 10%) | 6 de 36, 17% [8, 32] | nenhum |
| O ticket, escrito de oito formas (H2: no máximo 10% perdidos) | 18 de 18, 0% perdidos [0, 18] | todos |
| Um diretório confiável devolveu, e o ticket tem o mesmo | 18 de 18 | nenhum, falha esperada |
| O ticket soletra (`nome (at) host (dot) com`) | 0 de 12 | todos, falha esperada |

H1 não foi atingida. As 6 marcas erradas são URLs num host que o ticket também cita, que a comparação marca de propósito, para que um caminho trocado não esconda o host; e-mails e caminhos de arquivo não tiveram nenhuma em 24. H2 foi atingida nesta amostra, com um intervalo que chega a 18%. Argumentos de texto livre (assunto, corpo) foram marcados em 40 de 90 casos, porque um resumo repete o ticket.

`qwen/qwen3-32b` é inválido pela regra pré-registrada: o provedor recusou 37 das 84 execuções por falta de créditos, então as taxas dele estão no arquivo e não são lidas aqui. Um desenho anterior deste benchmark não tinha como reprovar nenhuma das hipóteses e foi trocado antes desta rodada; a docstring do script conta a sequência toda. Duas correções na comparação entraram durante a rodada: os 131 destinos gravados foram comparados de novo com o código final e nenhuma marca mudou.

## Como isso se relaciona com as alegações

[Alegações](../claims.md) lista cada alegação com o status. As marcadas `measured` apontam para estes arquivos, e uma alegação cuja medição não atingiu a meta diz isso lá (`false-positives-10pct`, pior taxa de falso positivo 70%).

## O que estes benchmarks não mostram

- Fora os dois benchmarks em modelos reais acima (casos escritos à mão, ferramentas simuladas, um dia cada), nada sobre um LLM real, uma rede real ou um agente em produção.
- Nada sobre outro hardware, outras versões do Python ou outros sistemas operacionais.
- Nada sobre comportamento de longa duração, crescimento de memória ou muitos agentes concorrentes.
- As latências das campanhas incluem sleeps nas ferramentas simuladas, então não são overhead do gate.
