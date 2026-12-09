# alethe v39: delegação em dois níveis e `review-then-audit` — plano de implementação

> **Para workers agênticos:** sub-skill obrigatória: superpowers:subagent-driven-development (recomendada) ou superpowers:executing-plans, tarefa por tarefa. Os passos usam checkbox (`- [ ]`). Neste projeto as tarefas são unidades de workers da alethe (Antigravity/Codex); o mestre planeja, confere e integra.

**Objetivo:** permitir que uma unidade `strategy: delegate` peça, por meio de um sub-mestre, uma sub-onda da própria alethe com escopo e orçamento impostos pelo runner. O relatório passa a mostrar a árvore de filhos. O papel `review-then-audit` vira receita de playbook com `executedBy`/`auditedBy`.

**Arquitetura:** caminho (b) do desenho, igual nos três provedores com resume.
- No primeiro turno, o sub-mestre escreve `.alethe/subplan.json` no próprio worktree e termina com `STATUS: DELEGATE`.
- O `run_worker` da onda mãe valida o subplano e roda a sub-onda chamando `run_batch` em modo aninhado. Os filhos ficam em `<worker_dir>/children/`, e cada chamada é descontada do `BudgetTracker` da unidade.
- Os patches dos filhos aceitos são aplicados no worktree do sub-mestre, e a sessão dele é retomada (resume) para a auditoria, reaproveitando a maquinaria do turno de finalize da v38.
- Por fim, o runner roda o aceite da unidade e a classifica como `succeeded`, `partial` ou `failed`.

**Stack:** Python 3 stdlib (`skills/alethe/scripts/orchestrate.py`), `unittest`, CLIs falsas em `tests/`.

**Spec:** `docs/superpowers/specs/2026-12-09-alethe-delegacao-dois-niveis-design.md`

## Restrições globais

- Só biblioteca padrão de Python. Windows e POSIX. Nada fixo da máquina.
- Suíte completa verde antes de cada commit: `python -m unittest discover -s tests`, rodada na raiz do repositório.
- Commits com o trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Dois níveis no máximo: um filho nunca delega (`strategy: delegate` proibido no subplano).
- O `tier: strong` fica só no sub-mestre: filhos com `tier: strong` são recusados.
- Reserva da auditoria: 1 chamada e 15% de `maxReportedTokens` e de `maxWallSeconds` do `budget` da unidade.
- Um `DELEGATE` por unidade. Um segundo `DELEGATE` no turno de auditoria vira parte `BLOCKED` com o motivo `pediu outra sub-onda`.
- Subplano recusado volta ao sub-mestre uma vez. Na segunda recusa, a unidade fica `failed`.
- O bloqueio de `run` dentro de um worker (`ALETHE_ORCHESTRATE_WORKER`) continua valendo. Não existe `--parent` público nem um comando novo de CLI para a sub-onda.
- `spareLead` e o roteamento de cota valem para os filhos: o Claude é o último recurso.
- O `reviewDiff` continua sendo onda do mestre. O runner nunca dispara a revisão sozinho.
- A versão é o inteiro de `metadata.version` no `SKILL.md` + `.0.0`, ou seja, `39` → `39.0.0`.

## Pontos de atenção na revisão

Casos que a spec implica e que nenhum teste de tarefa cobriria sem esta lista:

1. **Sub-mestre sem `sessionId`, ou provedor sem resume** (`PROVIDER_CAPABILITIES[p]["resume"]` falso): a unidade não pode ficar presa. O esperado é `failed`, com o motivo `delegate needs resume`, já no `validate` quando o provedor é conhecido. O teste fica na Tarefa 1 e na Tarefa 5.
2. **STOP pedido durante a sub-onda** (arquivo `STOP_FILE` na run mãe): os filhos param, a auditoria não roda e a unidade fica `failed` com `stopped on request`. Teste na Tarefa 6.
3. **Subplano com JSON inválido ou caminho de `cwd` próprio:** o subplano é recusado (conta como a primeira recusa) e o `cwd` dos filhos é sempre forçado para o worktree do sub-mestre. Teste na Tarefa 2.
4. **Conflito ao aplicar o patch de um filho** (`git apply --3way` falha): o patch fica em `children/<id>/diff.patch`, o conflito entra no resumo da auditoria e a unidade não quebra. Teste na Tarefa 6.
5. **Sub-mestre que escreve código no primeiro turno** além do subplano: as mudanças continuam no worktree e passam pelo `pathGuard` da unidade. O relatório avisa quando os tokens do sub-mestre passam da soma dos filhos. Teste na Tarefa 7.

---

### Tarefa 1: plano aceita `strategy: delegate` e `budget` por unidade

**Arquivos:**
- Modificar: `skills/alethe/scripts/orchestrate.py`, em `validate_plan` (~2958), na lista de campos do worker (~3045) e no dicionário do worker (~3229).
- Modificar: `skills/alethe/schemas/plan.schema.json` (propriedades do worker).
- Teste: `tests/test_delegate_plan_v39.py`

**Interfaces:**
- Produz: o worker validado ganha `"strategy": Optional[str]` (`"delegate"` ou `None`) e `"budget": Dict[str, Any]`, normalizado por `validate_budget(raw, f"worker {id}.budget")`, que já existe.
- Produz: a constante `DELEGATE_STRATEGY = "delegate"`.

- [ ] **Passo 1: testes que falham.** Em `test_delegate_plan_v39.py`, chamar `validate_plan` com um plano mínimo (siga o padrão de `tests/test_finalize_v38.py`) e testar:
  - `test_delegate_requires_isolate_write_budget`: omitir `isolate: true`, `mode: write` ou `budget`, um de cada vez, levanta `PlanError`. As mensagens contêm `"delegate"` e o nome do campo.
  - `test_delegate_valid`: `{"strategy":"delegate","isolate":true,"mode":"write","budget":{"maxCalls":12,"maxReportedTokens":2000000,"maxWallSeconds":5400},"tier":"strong", ...}` valida, com `worker["strategy"] == "delegate"` e `worker["budget"]["maxCalls"] == 12`.
  - `test_delegate_budget_needs_calls`: um `budget` sem `maxCalls` levanta `PlanError` (sem esse campo não há como reservar a chamada da auditoria).
  - `test_unknown_worker_strategy`: `"strategy": "other"` levanta `PlanError`.
  - `test_delegate_needs_resume`: um provedor sem resume em `PROVIDER_CAPABILITIES`, como `custom`, levanta `PlanError` com `"delegate needs resume"`.
  - `test_delegate_rejects_resume_field`: `strategy: delegate` junto com `resume` levanta `PlanError`. O resume da unidade é interno ao runner.
- [ ] **Passo 2:** `python -m unittest tests.test_delegate_plan_v39 -v` → falha.
- [ ] **Passo 3: implementar.** Validar os dois campos no laço de workers de `validate_plan` e acrescentar `strategy` e `budget` (objeto com as propriedades de `BUDGET_FIELDS`) ao schema do worker.
- [ ] **Passo 4:** o teste e a suíte completa passam.
- [ ] **Passo 5: commit** com `feat(plan): strategy delegate and per-unit budget`.

### Tarefa 2: validar o subplano e dividir o orçamento

**Arquivos:**
- Modificar: `skills/alethe/scripts/orchestrate.py`, com funções novas perto de `validate_plan`.
- Teste: `tests/test_subplan_v39.py`

**Interfaces:**
- Consome: o worker da Tarefa 1 (`strategy`, `budget`, `allowedPaths`) e `validate_plan`.
- Produz:
  - `SUBPLAN_FILE = ".alethe/subplan.json"`
  - `AUDIT_RESERVE_FRACTION = 0.15`
  - `split_delegate_budget(budget: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]` devolve `(children_budget, audit_reserve)`. A reserva é `maxCalls: 1` e `ceil(0.15 * x)` para `maxReportedTokens` e `maxWallSeconds`, quando presentes. Os filhos recebem o resto, e os outros campos passam inteiros.
  - `validate_subplan(raw: Any, parent: Dict[str, Any], available: Dict[str, Any], policy: Dict[str, Any], policy_path: Path, base_cwd: Path) -> Dict[str, Any]` devolve o plano validado ou levanta `PlanError` com uma mensagem legível para o sub-mestre.

- [ ] **Passo 1: testes que falham.**
  - `test_split_budget`: `{"maxCalls":12,"maxReportedTokens":2000000,"maxWallSeconds":5400}` → filhos `{"maxCalls":11,"maxReportedTokens":1700000,"maxWallSeconds":4590}` e reserva `{"maxCalls":1,"maxReportedTokens":300000,"maxWallSeconds":810}`.
  - `test_split_budget_one_call`: `maxCalls: 1` levanta `PlanError`, com a mensagem `no calls left for children`.
  - `test_subplan_rejects` (com `subTest`), um caso para cada:
    - filho com `allowedPaths` fora dos da mãe (`["src/"]` quando a mãe tem `["app/Billing/"]`);
    - filho com `strategy: delegate`;
    - filho com `tier: strong`;
    - filho sem `isolate: true`;
    - subplano com `budget.maxCalls` maior que `available["maxCalls"]`;
    - `raw` que não é dicionário.
  - `test_subplan_forces_cwd`: um filho com `cwd: "C:/outro"`, ou um plano com `cwd` próprio, sai validado com `cwd == str(base_cwd)`.
  - `test_subplan_paths_inside`: um filho com `allowedPaths: ["app/Billing/Invoice.php"]` passa quando a mãe tem `["app/Billing/"]`. Usar `matches_any`/`path_pattern`, que já existem, para a regra "dentro de".
  - `test_subplan_inherits_budget`: sem `budget` no subplano, o plano validado recebe `available`.
- [ ] **Passo 2:** o teste falha.
- [ ] **Passo 3: implementar.** `validate_subplan` sobrescreve `cwd` e `budget` antes de chamar `validate_plan` e depois confere as regras da mãe sobre os workers já normalizados.
- [ ] **Passo 4:** o teste e a suíte passam.
- [ ] **Passo 5: commit** com `feat(delegate): subplan validation and audit reserve`.

### Tarefa 3: extrair o turno de resume do finalize

Refatoração sem mudança de comportamento, para que finalize e auditoria usem o mesmo caminho.

**Arquivos:**
- Modificar: `skills/alethe/scripts/orchestrate.py`, no bloco de finalize em `run_worker` (~5721-5810).
- Teste: `tests/test_finalize_v38.py` (já existe; deve continuar verde) e `tests/test_resume_turn_v39.py`.

**Interfaces:**
- Produz `resume_session_turn(worker: Dict[str, Any], session_id: str, prompt: str, worker_dir: Path, run_dir: Path, cwd: Path, tag: str, tracker: BudgetTracker, policy: Dict[str, Any]) -> Dict[str, Any]`, que devolve:
  ```
  {"status": "ok"|"skipped"|"failed", "reason": Optional[str],
   "text": str, "sessionId": Optional[str], "metrics": Dict[str, Any],
   "changed": List[str]}
  ```
- Os arquivos do turno usam `tag` como prefixo: `{tag}-prompt.txt`, `{tag}-stdout.log`, `{tag}-stderr.log`. O finalize passa `tag="finalize"`, preservando os nomes da v38.
- `tracker.admit` e `tracker.charge` acontecem dentro da função.

- [ ] **Passo 1: teste que falha.** `test_resume_turn_v39.py::test_resume_turn_writes_tagged_files` roda `resume_session_turn` com a CLI falsa em modo de resume (um modo novo em `tests/fake_cli.py`, `resume-ok`, que imprime `STATUS: DONE` e `SUMMARY: audited`). Ele confere:
  - `audit-prompt.txt` existe;
  - `result["text"]` contém `SUMMARY: audited`;
  - `tracker.calls` subiu 1.
- [ ] **Passo 2:** o teste falha.
- [ ] **Passo 3: implementar.** Mover o corpo do `else:` do finalize para a função e fazer o finalize chamá-la.
- [ ] **Passo 4:** `test_resume_turn_v39`, `test_finalize_v38` e a suíte completa passam.
- [ ] **Passo 5: commit** com `refactor: resume_session_turn shared by finalize`.

### Tarefa 4: `run_batch` aninhado com orçamento da mãe

**Arquivos:**
- Modificar: `skills/alethe/scripts/orchestrate.py`, em `run_batch` (~7713), `BudgetTracker` (~4975) e `orchestration_usage` (~5932).
- Teste: `tests/test_nested_batch_v39.py`

**Interfaces:**
- Produz a dataclass `NestedRun(parent_tracker: BudgetTracker, parent_worker_id: str, parent_run_dir: Path, stop_file: Path)`.
- `run_batch(..., nested: Optional[NestedRun] = None) -> int`. Quando `nested` está presente:
  - não chama `set_current`, não grava journal/orquestração e não lê o orçamento da orquestração (`outer`);
  - não pula a checagem `WORKER_ENV_FLAG` (o runner da mãe não é worker);
  - cada `charge` do tracker filho também chama `nested.parent_tracker.charge(nested.parent_worker_id, metrics)`;
  - um `STOP_FILE` em `nested.stop_file` (o da run mãe) para os filhos como o STOP local;
  - o `run_dir` exigido é `<parent worker_dir>/children`;
  - devolve o mesmo código de saída de hoje.
- `BudgetTracker.__init__(..., forward: Optional[Callable[[str, Dict[str, Any]], None]] = None)`: `charge` chama `forward` quando presente.
- `orchestration_usage(folder)` soma também `workers/*/children/state.json`, para o custo dos filhos entrar no orçamento da orquestração.

- [ ] **Passo 1: testes que falham.**
  - `test_nested_charges_parent`: um tracker mãe com `maxCalls: 5` e um subplano de 2 filhos com a CLI falsa `claude`. Depois do `run_batch(..., nested=...)`, `parent_tracker.calls == 2`, e `current_folder()` não mudou.
  - `test_nested_respects_parent_stop`: com o `STOP_FILE` da mãe criado antes, os filhos não rodam e o código de saída indica parada.
  - `test_orchestration_usage_counts_children`: uma pasta de orquestração com uma run que tem `workers/u/children/state.json` com 2 chamadas → `orchestration_usage` conta essas 2.
- [ ] **Passo 2:** os testes falham.
- [ ] **Passo 3: implementar.**
- [ ] **Passo 4:** os testes e a suíte passam.
- [ ] **Passo 5: commit** com `feat(delegate): nested run_batch charged to the parent unit`.

### Tarefa 5: brief do sub-mestre, `STATUS: DELEGATE` e recusa do subplano

**Arquivos:**
- Modificar: `skills/alethe/scripts/orchestrate.py`, em `WORKER_STATUSES`, `parse_handoff` (~4831), na montagem do brief (onde entra o `FORMATTER_SCOPE_NOTE`) e em `run_worker`.
- Modificar: `tests/fake_cli.py`, com os modos `delegate-ok`, `delegate-bad-scope` e `delegate-twice`.
- Teste: `tests/test_delegate_flow_v39.py`

**Interfaces:**
- `WORKER_STATUSES` inclui `"DELEGATE"`.
- `parse_handoff` devolve também `"blockedParts": List[Dict[str, str]]`, a partir de linhas `BLOCKED: <part-id>: <motivo>` (várias linhas permitidas). Os campos atuais não mudam.
- `DELEGATE_BRIEF` é uma constante de texto acrescentada ao brief só quando `worker["strategy"] == "delegate"`. Ela diz:
  - o papel: planejar, delegar, auditar e fazer só correções de poucas linhas, sem implementar partes;
  - como pedir a sub-onda: escrever o `SUBPLAN_FILE` e terminar com `STATUS: DELEGATE`;
  - o orçamento dos filhos, que é o `children_budget` da Tarefa 2, já sem a reserva;
  - os `allowedPaths` herdados;
  - a regra de dois níveis;
  - o handoff final: `STATUS`, um `SUMMARY` e linhas `BLOCKED: <id>: <motivo>`.

  O esqueleto do subplano vem de `scaffold_plan("parallel", 2, "<worktree>", worker["provider"])`, com os `allowedPaths` da mãe e sem `cwd`.
- `extract_subplan(worktree: Path) -> Tuple[Optional[Any], Optional[str]]` lê o `SUBPLAN_FILE`, apaga o arquivo e devolve `(raw, erro_de_json)`. Roda antes de `capture_diff` e do `pathGuard`.
- `run_worker`, para uma unidade `delegate` cujo primeiro turno terminou com `workerStatus == "DELEGATE"`:
  1. chama `extract_subplan` e depois `validate_subplan`;
  2. se a validação falhar, chama `resume_session_turn(..., tag="subplan-retry")` com o erro;
  3. se falhar de novo, ou se o arquivo não existir duas vezes, termina com `status="failed"` e `kind="subplan_rejected"`;
  4. se der certo, segue para a Tarefa 6, que chama `run_delegate_subwave`. Até a Tarefa 6 existir, um stub levanta `NotImplementedError`, e o teste do caminho feliz entra só na Tarefa 6.

- [ ] **Passo 1: testes que falham.**
  - `test_parse_blocked_parts`: o texto `"STATUS: DONE\nSUMMARY: ok\nBLOCKED: p3-tests: aceite falhou\n"` resulta em `blockedParts == [{"id":"p3-tests","reason":"aceite falhou"}]`.
  - `test_delegate_brief_present`: o prompt gravado de uma unidade `delegate` contém `STATUS: DELEGATE`, `.alethe/subplan.json` e o `maxCalls` dos filhos (11 para um budget de 12). Uma unidade comum não contém `STATUS: DELEGATE`.
  - `test_subplan_removed_from_diff`: no modo `delegate-ok`, `diff.patch` não menciona `subplan.json`.
  - `test_subplan_rejected_twice_fails`: no modo `delegate-bad-scope` (escreve o subplano fora do escopo nas duas vezes), a unidade termina `failed`, com `failureKind == "subplan_rejected"`, e existe `subplan-retry-prompt.txt` com o texto do erro.
  - `test_delegate_needs_session`: no modo `delegate-ok` sem `session_id` na saída, a unidade fica `failed` com `delegate needs resume`.
- [ ] **Passo 2:** os testes falham.
- [ ] **Passo 3: implementar.**
- [ ] **Passo 4:** os testes e a suíte passam.
- [ ] **Passo 5: commit** com `feat(delegate): sub-master brief, DELEGATE status, subplan retry`.

### Tarefa 6: sub-onda, integração dos filhos, auditoria e `partial`

**Arquivos:**
- Modificar: `skills/alethe/scripts/orchestrate.py`, em `run_worker` e na função nova `run_delegate_subwave`.
- Modificar: `tests/fake_cli.py`. O modo `delegate-ok` passa a responder ao resume de auditoria com `STATUS: DONE`. Novos modos: `delegate-blocked` (auditoria com `BLOCKED: p2: aceite falhou`) e `child-write`, um filho que escreve um arquivo dentro do escopo.
- Teste: `tests/test_delegate_flow_v39.py` (continuação).

**Interfaces:**
- Consome: `split_delegate_budget`, `validate_subplan`, `run_batch(nested=NestedRun(...))`, `resume_session_turn` e `parse_handoff()["blockedParts"]`.
- Produz `run_delegate_subwave(worker: Dict[str, Any], subplan: Dict[str, Any], worktree: Path, worker_dir: Path, run_dir: Path, tracker: BudgetTracker, policy_path: Path) -> Dict[str, Any]`, que devolve:
  ```
  {"children": [{"id","provider","model","status","acceptance": "passed"|"failed"|None,
                 "files": List[str], "conflict": Optional[str], "summary": Optional[str]}],
   "stopped": bool}
  ```
  Ela grava `children/` (run aninhada) e aplica o `diff.patch` de cada filho com `status == succeeded` e aceite aprovado, com `git apply --3way` no `worktree`. Uma falha vai para `conflict`.
- `AUDIT_PROMPT_HEADER` é a constante do turno de auditoria. O prompt é esse cabeçalho mais uma linha por filho: `<id> <status> aceite=<...> arquivos=<...> conflito=<...> SUMMARY: <...>`. O turno usa `tag="audit"`.
- A classificação final da unidade `delegate` acontece depois do aceite da unidade, rodado no worktree consolidado:
  - `succeeded` quando o aceite passou e não há `blockedParts` nem filho falho;
  - `partial` (worker status novo) quando o aceite passou e há partes `BLOCKED` ou filhos falhos;
  - `failed` quando o aceite falhou.

  Um `STATUS: DELEGATE` na auditoria acrescenta `{"id":"audit","reason":"pediu outra sub-onda"}` às partes bloqueadas. O outcome do worker ganha `"children"` (a lista acima), `"blockedParts"` e `"delegate": {"subMasterMetrics": ..., "childrenBudget": ..., "auditReserve": ...}`.
- O status do batch (~7851) trata `partial` como não-sucesso para o `done`, mas como sucesso parcial para o `partial`.

- [ ] **Passo 1: testes que falham.**
  - `test_delegate_happy_path`: modo `delegate-ok` com dois filhos `child-write`. Resultado: unidade `succeeded`, os dois arquivos dos filhos estão no `diff.patch` da unidade, existe `workers/<u>/children/state.json` e `audit-prompt.txt` lista os dois ids.
  - `test_delegate_partial`: modo `delegate-blocked` → unidade `partial`, com `blockedParts[0]["id"] == "p2"`.
  - `test_second_delegate_blocks`: no modo `delegate-twice` (a auditoria devolve `STATUS: DELEGATE`), a unidade fica `partial` ou `failed` conforme o aceite. As partes bloqueadas incluem `pediu outra sub-onda`, e nenhuma segunda pasta `children` é criada.
  - `test_audit_reserve_respected`: `budget.maxCalls: 3` com um subplano de 2 filhos que pedem retry. Os filhos usam no máximo 2 chamadas, a auditoria roda, e `tracker.calls <= 3`.
  - `test_budget_exhausted_children`: um subplano que pede mais chamadas do que o disponível é recusado (Tarefa 2), passando pelo caminho de retry.
  - `test_child_conflict_reported`: dois filhos que escrevem a mesma linha do mesmo arquivo. O segundo patch registra `conflict`, que aparece no `audit-prompt.txt`.
  - `test_stop_during_subwave`: com o STOP criado na run mãe depois do primeiro turno, a unidade fica `failed` com `stopped on request`, e a auditoria não roda.
- [ ] **Passo 2:** os testes falham.
- [ ] **Passo 3: implementar.**
- [ ] **Passo 4:** os testes e a suíte passam.
- [ ] **Passo 5: commit** com `feat(delegate): sub-wave, child integration, audit turn, partial status`.

### Tarefa 7: árvore no relatório, hook de cota e `executedBy`/`auditedBy`

**Arquivos:**
- Modificar: `skills/alethe/scripts/orchestrate.py`, em `collect_run` (~8296), `build_report` (~8469), `status_text` (~8669), `render_brief` (~8969), `render_markdown`, no relatório HTML (rótulo de estado) e no validador de plano (campo `auditOf`).
- Modificar: `skills/alethe/schemas/plan.schema.json` (`auditOf`).
- Teste: `tests/test_delegate_report_v39.py`

**Interfaces:**
- `collect_run` lê `workers/<id>/children/` com `collect_run` recursivo, um nível só, e põe a lista em `worker["children"]`.
- `render_brief` acrescenta uma linha por filho sob a unidade:
  - prefixo `  ├ ` para os filhos e `  └ ` para o último;
  - colunas como no exemplo da spec: id, `provedor/modelo`, estado, aceite e tokens;
  - a linha da unidade mostra `(sub-mestre <tokens>)`.
- `concerns(worker)` inclui `sub-master spent more than its children` quando os tokens do sub-mestre passam da soma dos filhos.
- O worker do plano aceita `auditOf: "<worker-id>"`, uma string, opcional, sem relação com `strategy`. `build_report` resolve o vínculo entre as runs da mesma orquestração: o worker auditado ganha `"auditedBy": "<run>/<id>"` e o auditor ganha `"executedBy": "<run>/<id>"`. O brief mostra `auditado por <id>` ao lado da unidade.
- Os totais por provedor (`value_totals`, `report_budget`) somam os filhos, para o custo não ficar escondido.

- [ ] **Passo 1: testes que falham.**
  - `test_brief_tree`: monta uma run falsa com a unidade `u-big` (status `partial`) e três filhos em `children/`. Confere que `render_brief` tem as linhas `├ p1-model`, `├ p2-service` e `└ p3-tests`, e que a linha da unidade tem `sub-mestre`.
  - `test_report_children_json`: `build_report(...)["runs"][0]["workers"][0]["children"]` tem 3 itens com `provider`, `model`, `status` e `acceptance`.
  - `test_totals_include_children`: os tokens totais por provedor incluem os dos filhos.
  - `test_submaster_warning`: com o sub-mestre em 900k tokens e os filhos somando 500k, o aviso aparece em `concerns`.
  - `test_audit_link`: uma orquestração com duas runs, a segunda com `auditOf: "u1"`. O resultado tem `auditedBy` em `u1` e `executedBy` no auditor.
- [ ] **Passo 2:** os testes falham.
- [ ] **Passo 3: implementar.**
- [ ] **Passo 4:** os testes e a suíte passam.
- [ ] **Passo 5: commit** com `feat(report): delegate tree, children totals, executedBy/auditedBy`.

### Tarefa 8: playbook `review-then-audit`, documentação e release 39

**Arquivos:**
- Modificar: `skills/alethe/playbooks.yaml`, com o papel `review-then-audit` em duas fases. O executor usa o tier `cheap` ou `standard` com `mode: write`. O auditor usa o tier `strong`, de outra família quando houver, com `mode: read-only`, `reviewDiff` e `auditOf`.
- Modificar: `skills/alethe/references/playbooks.md`, `operations.md` (seção "Delegação em dois níveis": campos, ciclo, reserva, `partial`, árvore) e `briefs.md` (handoff `BLOCKED:`).
- Modificar: `skills/alethe/SKILL.md`, com uma linha sobre `strategy: delegate` e `metadata.version: "39"`.
- Release: `README.md` e `README.pt-BR.md` (badge `skill-v39`, `39.0.0`), `.agents/plugins/marketplace.json`, `.claude-plugin/plugin.json`, `.codex-plugin/plugin.json` (`"39.0.0"`) e `CHANGELOG.md` (`## 39`).
- Teste: `tests/test_check_playbooks.py` (já existe; deve validar o papel novo).

- [ ] **Passo 1:** acrescentar o papel e rodar `python -m unittest tests.test_check_playbooks -v`. Esperado: passa, e o papel aparece no carregador de playbooks.
- [ ] **Passo 2:** escrever a documentação e mudar a versão nos sete arquivos. Conferir com `git grep -n "38.0.0\|skill-v38"`: só pode sobrar o histórico do CHANGELOG.
- [ ] **Passo 3:** suíte completa verde.
- [ ] **Passo 4: commit** com `Release 39.0.0`.
- [ ] **Passo 5:** branch, ff na `main` e `git push origin main`. O push leva também o commit do desenho `7a7936c`. Depois, `claude plugin marketplace update alethe-vns-countri` e `claude plugin update alethe-orchestrate@alethe-vns-countri`.
