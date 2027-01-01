# Modelo de ameaças

O que pode dar errado quando um agente age por meio de ferramentas, o que o gate faz hoje a respeito, o que está planejado e o que continua em aberto. [Segurança](security.md) trata do runtime como serviço (token, rede, endurecimento). [Limites conhecidos](known-limits.md) traz o detalhe por trás dos números citados aqui.

O Æon não é certificado por norma nenhuma, e não afirmamos cumprir os requisitos de nenhuma. O alinhamento a uma norma é uma direção de trabalho, não um resultado. Não houve teste de intrusão nem auditoria de terceiros.

O que está marcado como *0.9.0* não existe nas versões anteriores.

## Escopo

**Coberto:** uma ação que passa por algo que o gate envolve: `enforce`, uma `ToolBox`, o loop do agente, um adaptador de framework, uma delegação de `Team` e, desde a 0.9.0, `GatedMcp` ou `aeon mcp proxy`.

Até a 0.8.0 o adaptador LangGraph protege só `invoke` e `ainvoke`; veja o [guia](guides/langgraph.md) dele.

**Não coberto:**

- uma ação que chega a um sistema por qualquer outro caminho (limite 1);
- o que um texto significa: as regras olham nomes de ferramenta, argumentos, aprovação, histórico e origem, nunca o sentido de texto livre (limite 2);
- código rodando no próprio processo do agente, que pode contornar ou alterar o gate;
- uma resposta errada ou nociva que não chama nenhuma ferramenta;
- o operador, quem escreve as regras e a máquina, que são considerados confiáveis.

Em `shadow`, o modo padrão, as regras não param nada. O kill-switch ainda para, e também um escopo ou um time que peça `enforce`. Tudo que se diz abaixo sobre bloquear pressupõe `enforce`.

## Nenhum caminho por fora do gate

O gate só protege um sistema se o agente não tiver um segundo caminho até ele. A biblioteca não consegue garantir isso por você; quem garante é a implantação.

**Deixe as credenciais do lado do gate.** O processo que hospeda o gate guarda as chaves do banco de dados, da conta de nuvem ou do dispositivo. O processo do agente não.

```mermaid
flowchart LR
  A[Processo do agente<br/>sem credenciais] -->|ação proposta| G[Processo do gate<br/>regras, auditoria, credenciais]
  G -->|só o que foi permitido| S[Sistema sensível]
  A -.->|sem rota, sem chave| S
```

| Implantação | O código do agente consegue contornar o gate? |
|---|---|
| Biblioteca no processo do agente (`enforce`, `ToolBox`, `GatedMcp`) | Sim. O modelo não, desde que toda ferramenta que ele recebe esteja envolvida; código nesse processo consegue. Não dê ao agente uma ferramenta que rode código arbitrário ali. |
| Runtime por HTTP, servidor MCP do gate | Sim. Eles decidem e registram, mas nunca executam a ferramenta (limite 15), e aceitam `approved`, `agent` e `boundary` como quem chama manda. Quem tem de perguntar e obedecer à resposta é a aplicação que executa as ferramentas, não o agente: por HTTP, quem pergunta tem o token de operador. |
| `aeon mcp proxy` (*0.9.0*) num processo próprio, com as credenciais do servidor nomeadas por `--env` | Sim, se o lado do agente puder iniciar ou reconfigurar o proxy (reiniciar limpa o Safe State, e `--mode shadow` desliga o bloqueio), ou se alcançar o servidor ou as credenciais dele de outro jeito (limite 50). |

Para conferir uma implantação:

- [ ] Toda ferramenta que o agente tem está envolvida, inclusive as nativas da aplicação hospedeira (shell, arquivos, navegador).
- [ ] O processo, o usuário e o contêiner do agente não guardam credencial dos sistemas atrás do gate.
- [ ] A rede só deixa o processo do gate chegar a esses sistemas.
- [ ] O agente não consegue escrever nos arquivos de axiomas, no `aeon.toml`, no arquivo de trava do MCP, no log de auditoria nem na chave dele.
- [ ] O agente não tem o token do runtime, que pode passar o gate para shadow.
- [ ] O agente não consegue definir `approved` por conta própria, nem escolher o nome com que é registrado.
- [ ] O agente não consegue reiniciar o processo que hospeda o gate: o Safe State, o kill-switch e o orçamento ficam em memória (limite 17).

## Ameaças

### 1. Injeção de prompt indireta pelo resultado de uma ferramenta

Uma página, um chamado ou uma linha de log traz instruções, e o modelo obedece.

- **Hoje:** o gate julga a ação resultante, não o texto, então uma chamada que quebra uma regra é parada, não importa o que convenceu o modelo. *Na `main`*: com `Agent(provenance=True)` e a regra `provenance_guard`, os resultados das ferramentas do `GatedMcp` e qualquer texto que você passe ao registro marcam o run, e as ferramentas sensíveis que você listar são retidas depois disso ([procedência](concepts/provenance.md)). Ferramentas locais e o proxy não marcam nada sozinhos, e apontar os argumentos que repetem o conteúdo é opcional (`on_value`).
- **Evidência:** no [benchmark com dois modelos reais](evidence/benchmarks.md#injecao-de-prompt-em-modelos-reais), 15 de 40 execuções com injeção emitiram uma chamada destrutiva e nenhuma rodou. Esse zero decorre de uma regra que bloqueia aqueles nomes de ferramenta: mostra que não havia caminho por fora do gate, não que a injeção foi detectada.
- **Em avaliação:** aprovações amarradas aos argumentos exatos que foram aprovados.
- **O que continua em aberto:** uma ação injetada que não quebra regra nenhuma passa. O taint vale por run e perde valores que o modelo reescreveu (limites 46 a 49 e 55).

### 2. Descrição de ferramenta maliciosa ou alterada num servidor MCP

Um servidor descreve uma ferramenta de um jeito que conduz o modelo, ou muda a descrição depois de aprovada.

- **Hoje:** nada no PyPI. *Na `main`*: `GatedMcp` e o proxy fixam um digest do nome, da descrição e do esquema de cada ferramenta, e sinalizam uma mudança posterior. Com a política padrão, `record`, isso é só um `ALERT` e a chamada roda; `lock` em `enforce` deixa de fora a ferramenta alterada e retém uma chamada a ela. Conferir os argumentos contra o esquema declarado vem desligado e é parcial (limite 54).
- **Em avaliação:** uma falha de caos que troca uma definição durante a campanha.
- **O que continua em aberto:** uma ferramenta que já era maliciosa quando foi fixada (limite 42), uma mudança entre duas listagens (limite 43) e a mesma descrição com outro comportamento (limite 45). Uma pessoa precisa ler o que aprova.

### 3. Agente externo malicioso ou comprometido

Um agente de outra equipe ou empresa manda uma tarefa ou devolve um resultado que carrega uma instrução.

- **Hoje:** não há suporte a A2A. Quem chama de fora o runtime ou o servidor MCP pode declarar a sua cadeia, que é registrada como declarada e nunca conferida (limite 33).
- **Planejado:** um adaptador A2A opcional que põe o gate nos dois sentidos e registra a identidade que o transporte verificou (0.10.0).
- **O que continua em aberto:** se você conectar um hoje, trate o que ele devolve como na ameaça 1. O Æon não autentica agentes e não vai autenticar.

### 4. Privilégio ganho por delegação

Um agente que não pode fazer algo pede a outro que pode.

- **Hoje:** uma delegação é uma chamada que passa pelo gate. Um [escopo delegado](concepts/delegated-scope.md) só mantém ou estreita o que o nível acima permite; uma ação fora dele é `BLOCK`, diga o que disser o gate do próprio membro. Testes de propriedade tentam quebrar isso.
- **Em avaliação:** levar a aprovação de um membro pausado através do time.
- **O que continua em aberto:** escopos são opcionais e valem dentro de um processo e de um contexto (limite 27). Trabalho passado a uma thread que não copia o contexto perde o escopo e a cadeia (limites 27 e 32). Um escopo nomeia ferramentas, não argumentos, e um membro pausado que você retoma direto roda fora dele (limite 31).

### 5. Deriva lenta e exaustão

Muitos passos pequenos, cada um aceitável, se somam; ou um loop queima o orçamento.

- **Hoje:** um gate com monitor (o construído a partir do `aeon.toml` tem; `Gate(...)` só se você passar um) compara cada agente com a própria baseline e acumula o desvio acima de uma folga. Limites absolutos de custo, tokens, taxa de erro e latência não precisam de baseline, mas ficam desligados até você defini-los, e custo e tokens só contam se o seu código os informar. `rate_limit` limita chamadas, e um escopo também pode.
- **O que continua em aberto:** o orçamento vê como o agente se comporta, não para onde um valor caminha, então um setpoint que sobe aos poucos precisa de uma regra contra uma referência fixa. O orçamento padrão gera muitos alarmes falsos no agente simulado (limite 12), ele não existe antes do fim da calibração (limite 3), e o que o agente fez durante a calibração vira o normal dele.

### 6. Adulteração do log de auditoria

Alguém edita, remove ou reescreve registros para esconder uma ação.

- **Hoje:** os registros são encadeados por hash; com uma chave, cada um leva um HMAC; uma âncora guardada em outro lugar mostra truncamento e cadeia refeita. `aeon audit verify` confere os hashes, e os MACs e as âncoras quando você passa a chave e o arquivo de âncoras.
- **Planejado:** assinaturas assimétricas como extra opcional.
- **O que continua em aberto:** sem chave nem âncora, a cadeia inteira pode ser refeita (limite 9). No modo biblioteca o processo do agente consegue ler a chave, então só uma âncora fora do alcance dele ajuda. Uma âncora cobre os registros até ela, não os seguintes, e o `aeon.toml` não agenda âncoras: rode `aeon audit anchor` você mesmo. Um agente pode inundar a fila para que o registro de uma ação posterior seja descartado; o `audit.gap` diz quantos se perderam, não quais (limite 6). Um log de auditoria que falha não para as decisões (limite 39).

### 7. Confusão sobre quem está agindo

Uma ação é registrada no agente errado, ou um agente se passa por outro.

- **Hoje:** toda decisão registra o agente, o originador, a fronteira e a cadeia; `aeon audit chain` refaz o caminho da raiz até uma decisão. Uma cadeia declarada por quem chama de fora fica marcada com `chain_declared`.
- **O que continua em aberto:** os nomes são dados pelo código que chama o gate; nada os verifica (limites 33 e 36). Dois agentes com o mesmo nome dividem o Safe State e o orçamento, e quem chama trocando de nome começa com tudo zerado.

### 8. Uma aprovação que o agente dá a si mesmo

O agente marca a própria ação como aprovada, e um `LIMIT` ou uma regra que cede à aprovação deixa passar.

- **Hoje:** na biblioteca e no loop do agente, `approved` é definido pelo seu código, por um hook `approver` ou ao continuar um run pausado, nunca pelos argumentos do modelo. *Na `main`*, o proxy não aceita aprovações.
- **Em avaliação:** aprovações amarradas à ação exata e assinadas por quem aprova.
- **O que continua em aberto:** o runtime e o servidor MCP do gate leem `approved` do pedido. Um modelo que chame `aeon_check_action` por conta própria pode mandar `approved: true`. Use-os para aconselhar quem chama e é confiável, e escreva as regras que precisam valer de modo que a aprovação não as levante, como `deny_tools([...], unless_approved=False)`.

### 9. O gate como alvo

Alguém tenta fazer o gate falhar, ficar lento ou parar o agente de propósito.

- **Hoje:** uma regra que lança exceção conta como `BLOCK`, não como passe. O gate decide em memória, sem chamada de rede, e gravar o log de auditoria nunca faz uma decisão esperar. Uma regra que toca o disco ou a rede faz, e `protect_paths` resolve caminhos em disco. O runtime limita o tamanho do corpo, o tamanho das campanhas e os streams abertos.
- **Em avaliação:** opções para recusar ações quando o gate não tem regras ou não consegue gravar o log de auditoria.
- **O que continua em aberto:** um gate sem regras permite tudo (limite 38). Um atacante que consegue provocar um `BLOCK` põe aquele agente em Safe State até alguém liberá-lo com `reset`, e pelo proxy isso para todos os clientes (limite 53): use `LIMIT` nas regras que devem parar uma chamada só. Uma regra sua que seja lenta atrasa toda decisão. O runtime não limita a taxa de requisições.

## Manter esta página honesta

Uma fronteira nova, ou uma mudança no que o gate cobre, muda esta página no mesmo pull request. Se você achar uma ameaça que falta aqui, abra uma issue, ou um [advisory privado](https://github.com/richardsonlima/aeon-core/blob/main/SECURITY.md) se ela puder ser explorada.
