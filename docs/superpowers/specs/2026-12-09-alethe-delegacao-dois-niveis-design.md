# alethe: delegação em dois níveis (sub-mestre) e `review-then-audit`

Data: 2026-12-09. Origem: `alethe-melhorias.md` (CP3 da Rostelume, partes 2 e 3). Estado: desenho aprovado pelo usuário em 2026-12-09.

## Intenção

Hoje cada worker da alethe é uma CLI que executa sozinha uma unidade, e o mestre recebe N resultados crus para integrar e revisar. Em unidades grandes e divisíveis, isso gasta o contexto e a atenção do mestre, que é a parte mais cara da orquestração.

A proposta põe um nível no meio. Um **sub-mestre**, no modelo mais forte com folga, recebe a unidade, quebra em partes, manda as partes para workers baratos, audita e corrige o que voltou, e entrega ao mestre **um** resultado consolidado e verificado. O ganho esperado:

- o mestre lê menos;
- a revisão externa (D13) recebe menos achados;
- o modelo forte é usado só onde rende, para planejar, auditar e corrigir.

## Objetivos

- Uma unidade `strategy: delegate` pode pedir uma sub-onda da própria alethe: entrega um subplano, e o runner da onda mãe o valida, roda e impõe o escopo e o orçamento.
- O contrato com o mestre não muda: `allowedPaths` e comando de aceite da unidade mãe valem sobre o resultado consolidado, e a revisão `reviewDiff` de outra família continua sendo a onda do mestre depois da unidade.
- O orçamento herdado é imposto, não só pedido. A unidade recebe `budget` (chamadas, tokens, tempo), e a soma dos filhos mais o sub-mestre não passa dele.
- O relatório mostra a árvore unidade → sub-mestre → filhos, com provedor, modelo, tokens, resultado e aceite de cada nó, para o mestre auditar sem ler transcrições.
- O papel `review-then-audit` (parte 3) usa o mesmo mecanismo em versão de um nível: um executor barato faz e um auditor forte confere, sem subplano.

## Fora do escopo

- Subagentes nativos das CLIs (Task do Claude Code e equivalentes) como mecanismo principal. Continuam permitidos só onde a CLI reporta os tokens deles; caso contrário, o brief do sub-mestre pede para não usá-los.
- Mais de dois níveis: um filho não delega de novo.
- Escolha automática de quando delegar. Quem marca `strategy: delegate` é o mestre, ou o playbook quando a unidade é grande e divisível.

## Anti-objetivos

O que tornaria isto um fracasso mesmo funcionando:

- **Custo escondido:** filhos gastando a cota do Claude, ou de quem estiver sem folga, sem aparecer no hook de cota e no relatório.
- **Dois "DONE" sem verificação:** o aceite de um filho ou da unidade aceito pela palavra do worker.
- **Escopo afrouxado:** um filho escrevendo fora dos `allowedPaths` da unidade mãe.
- **O nível forte implementando partes inteiras,** contra a regra do usuário de que o forte só revisa e corrige.

## Restrições

- Só biblioteca padrão de Python, Windows e POSIX, nada fixo da máquina (como o resto da alethe).
- Roteamento de cota e preço igual ao de hoje, com `spareLead`: o Claude é o último recurso também para os filhos.
- No Windows, o comando de aceite passa por `cmd`. A sub-onda roda em primeiro plano dentro do processo do sub-mestre.
- A versão continua sendo o inteiro do `SKILL.md` + `.0.0`.

## Abordagens consideradas

- **A. Subagentes nativos da CLI.** É simples, mas opaco: o runner não vê nem limita as chamadas internas, a árvore de custos fica aproximada e os subagentes ficam na família do sub-mestre. Rejeitada como mecanismo principal.
- **B. Sub-ondas da alethe (escolhida pelo usuário).** O sub-mestre entrega um subplano, e o runner liga a onda filha à unidade, impõe escopo e orçamento e registra a árvore real. Os filhos podem ser de qualquer provedor. Custa mais trabalho no runner e mais tempo de relógio por unidade.
- **C. O mestre faz as duas camadas,** sem sub-mestre: é o que existe hoje e não reduz o contexto do mestre.

## Decisões do usuário

1. **Abordagem B.**
2. **Filho que falha** depois da escada de retry e troca de provedor: o sub-mestre devolve a unidade como `BLOCKED` naquela parte e entrega o resto pronto. Ele não implementa a parte sozinho. Pode fazer só correções pequenas, de umas poucas linhas, ao auditar.
3. **O forte só revisa e corrige** (regra geral do usuário): o sub-mestre planeja o subplano, audita e corrige, mas não executa as partes.

## Como funciona

### Plano do mestre

Uma unidade ganha `strategy: delegate` e um `budget` próprio:

```json
{
  "id": "u-big",
  "strategy": "delegate",
  "tier": "strong",
  "mode": "write",
  "isolate": true,
  "allowedPaths": ["app/Billing/", "tests/Billing/"],
  "acceptance": {"command": "php", "args": ["artisan", "test", "--filter=Billing"]},
  "budget": {"maxCalls": 12, "maxReportedTokens": 2000000, "maxWallSeconds": 5400},
  "task": "..."
}
```

- O sub-mestre é escolhido pelo roteamento atual no nível `strong`, como "o mais forte com folga". O `validate` exige `isolate: true`, `mode: write` e `budget` numa unidade `delegate`.

### Brief do sub-mestre

O runner acrescenta ao brief:

- o papel: planejar, delegar, auditar e corrigir pouco; não implementar partes;
- como pedir a sub-onda: escrever o subplano em `.alethe/subplan.json` no próprio worktree, no formato de plano da alethe (o brief traz um esqueleto gerado pelo `scaffold`), e encerrar o turno com `STATUS: DELEGATE`;
- o orçamento disponível para os filhos (já sem a reserva da auditoria), os `allowedPaths` herdados e a regra de dois níveis;
- o formato do handoff final: `STATUS`, `SUMMARY` por parte e as partes `BLOCKED` com motivo.

### Provedores do sub-mestre

Decisão do usuário: o Antigravity e o Codex se comportam igual como sub-mestre. O Claude também pode ser sub-mestre, mas como último recurso, pelo `spareLead`. O mecanismo é o mesmo nos três, porque o sub-mestre só precisa rodar `python orchestrate.py ...`. O que muda é a permissão:

- **Antigravity:** nada a mais; o sub-mestre só escreve um arquivo no próprio worktree.
- **Codex:** a sandbox `workspace-write` bloqueia escrita fora do worktree e, por padrão, a rede. A sub-onda precisa criar worktrees e pastas de run fora do worktree e chamar outras CLIs. Duas saídas, a escolher na implementação:
  - **(a)** o runner sobe a sandbox do sub-mestre Codex só o necessário: `--add-dir` para a pasta da run e a raiz de worktrees, e rede ligada;
  - **(b)** a sub-onda não roda dentro da sandbox. O sub-mestre escreve o subplano e para com `STATUS: DELEGATE`, o runner da mãe roda a sub-onda e depois retoma a sessão do sub-mestre (resume) para a auditoria.

  A (b) serve para qualquer provedor com resume e não afrouxa a sandbox. É a minha preferência e vira o caminho padrão nos três provedores; a (a) fica de fora.
- **Claude:** o mesmo caminho (b).

Com (b), o sub-mestre tem dois turnos ou mais:

1. planejar e entregar o subplano;
2. auditar e corrigir com o resultado dos filhos, recebido no resume.

O runner valida o subplano no lugar do sub-mestre, e o escopo e o orçamento são impostos sem depender da sandbox de ninguém. Não existe `--parent` público, nem comando de sub-onda no `allowCommands`. O bloqueio de `run` dentro de um worker (`ALETHE_ORCHESTRATE_WORKER`) continua valendo.

### Sub-onda

O ciclo é um só: um `DELEGATE` por unidade. Um segundo `DELEGATE` no turno de auditoria é tratado como `BLOCKED`, com o motivo "pediu outra sub-onda".

Quando o turno do sub-mestre termina com `STATUS: DELEGATE`, o runner da onda mãe:

1. lê `.alethe/subplan.json` do worktree do sub-mestre e o retira de lá, para que ele não entre no `diff.patch` nem no `pathGuard`;
2. valida o subplano com `validate_plan` e recusa filhos:
   - com `allowedPaths` fora dos da mãe;
   - com `strategy: delegate` ou `tier: strong` (o forte fica só no sub-mestre);
   - com orçamento acima do disponível;
   - sem `isolate: true`.

   Um subplano recusado volta ao sub-mestre no resume com o erro, uma vez; na segunda recusa, a unidade fica `failed`.
3. cria os worktrees dos filhos a partir do worktree do sub-mestre, e não da `main` do projeto;
4. roda a sub-onda com a mesma maquinaria de hoje: roteamento, `spareLead`, aceite e escada de retry por filho;
5. aplica no worktree do sub-mestre o patch dos filhos que passaram no próprio aceite, e registra os conflitos;
6. grava a onda filha dentro da pasta do worker mãe (`<run>/workers/<unidade>/children/`), para o relatório montar a árvore;
7. retoma a sessão do sub-mestre (resume) com um resumo por filho: estado, aceite, arquivos, conflitos e o `SUMMARY` de cada um. Esse é o turno de auditoria e consolidação.

Hoje `validate_plan` proíbe `resume` com `isolate`. Uma unidade `delegate` é a exceção, controlada pelo runner: o resume acontece no mesmo worktree.

### Orçamento

- O `budget` da unidade cobre o sub-mestre e os filhos.
- O runner reserva para o turno de auditoria uma chamada e 15% dos tokens e do tempo. Os filhos só enxergam o orçamento menos essa reserva, então a auditoria sempre consegue rodar.
- Cada chamada de filho é descontada do `BudgetTracker` da unidade no próprio processo do runner. Como a sub-onda roda dentro do runner da mãe, não há disputa entre processos.

### Fim da unidade

Quando o sub-mestre termina, o runner da onda mãe:

1. roda o aceite da unidade no worktree consolidado;
2. classifica a unidade:
   - `success` se o aceite passou e nenhuma parte voltou `BLOCKED`;
   - `partial` (estado novo) se o aceite passou mas há partes `BLOCKED`;
   - `failed` se o aceite falhou.

A revisão independente de outra família (D13) continua como hoje: depois da unidade, o mestre roda uma onda `read-only` com `reviewDiff` sobre o resultado e, se preciso, usa `fix`. O runner não dispara a revisão sozinho.

### Árvore no relatório

`report --format brief` ganha uma linha por filho, indentada sob a unidade:

```
u-big  agy/claude-opus-5-5-high  partial  aceite ok  1.2M tok  (sub-mestre 0.3M)
  ├ p1-model   agy/gemini-4-hydrogen-medium  success  aceite ok  0.4M
  ├ p2-service codex/gpt-5.5-medium          success  aceite ok  0.3M
  └ p3-tests   agy/gemini-4-hydrogen-low     blocked  aceite falhou (2 tentativas)  0.2M
```

- O JSON do relatório ganha `children` por worker. O hook de cota soma os filhos por provedor, para o custo não ficar escondido.

### `review-then-audit` (parte 3)

É um papel de playbook com duas fases sobre a mesma unidade:

- **executor:** nível `cheap` ou `standard`, produz o parecer ou o diff;
- **auditor:** nível `strong`, de preferência de outra família, lê só o parecer e os trechos apontados, decide e devolve com `fix` quando precisa.

Implementado com o que já existe: duas ondas (executor `write`, depois auditor `read-only` com `reviewDiff`) e `fix` quando o auditor reprova. É receita de playbook, sem máquina de estados nova no runner; o que muda no código é só registrar `executedBy` e `auditedBy` no relatório, ligando o auditor à unidade que ele revisou. O sub-mestre da delegação em dois níveis é esse mesmo auditor, com a diferença de que ele também planeja o subplano.

## Decisões minhas depois da revisão do construtor

- Só o caminho (b): sem `--parent` público.
- `reviewDiff` continua como onda do mestre, não automática.
- `review-then-audit` é receita de playbook mais `executedBy`/`auditedBy` no relatório.
- Reserva de uma chamada e 15% para a auditoria.
- Subplano em `.alethe/subplan.json`, um `DELEGATE` por unidade, uma nova chance se for recusado.

## Riscos e mitigação

- **Custo escondido:** o orçamento é imposto pelo runner, os filhos aparecem na árvore e no hook de cota, e o `spareLead` vale para os filhos.
- **"DONE" em cascata:** cada filho é aceito pelo próprio comando de aceite; a unidade é aceita pelo próprio aceite e depois pela onda de revisão `reviewDiff` do mestre.
- **Sub-mestre que implementa em vez de delegar:** o brief proíbe, e o relatório mostra os tokens do sub-mestre separados dos filhos. Se o sub-mestre gastar mais que os filhos somados, aparece um aviso.
- **Conflitos entre filhos:** os filhos recebem `allowedPaths` disjuntos sugeridos pelo `scaffold`, e o sub-mestre resolve o que sobrar.
- **Tempo de relógio:** a sub-onda é paralela até o limite da estratégia, e o `maxWallSeconds` da mãe corta.

## Deixado ao construtor

- O nome do estado `partial` no JSON e os ajustes no `report` HTML.
- Se o `scaffold` ganha um modo `delegate` que gera o esqueleto do subplano a partir da unidade mãe.
- Testes com CLIs falsas, no padrão de `tests/fake_cli.py`: subplano com escopo violado (recusa e uma nova chance), segundo `DELEGATE`, reserva da auditoria respeitada, orçamento estourado, filho `BLOCKED` virando `partial` e a árvore no relatório.
