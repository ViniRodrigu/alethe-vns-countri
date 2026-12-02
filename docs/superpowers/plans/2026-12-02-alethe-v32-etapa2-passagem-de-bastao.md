# Alethe v32 Etapa 2: passagem de bastão — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Quando uma IA para no limite de uso no meio de uma unidade de escrita, a próxima IA continua do trabalho parcial (no mesmo worktree isolado); se a continuação falhar no aceite, a unidade recomeça limpa uma única vez.

**Architecture:** Módulo novo de funções puras `handoff.py` (monta o pacote do trabalho anterior e os briefs de continuação e de recomeço). `run_worker_with_failover` em `orchestrate.py` passa a reaproveitar o worktree da tentativa anterior, gravar o `handoff` e controlar o recomeço limpo; `run_worker` aceita `reuseWorktree`.

**Tech Stack:** Python 3.9+, só biblioteca padrão; testes `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-02-alethe-v32-design.md` (G3, seção "handoff.py", Esclarecimentos 5 e 6).

Fora desta etapa: a linha da cadeia no texto do `report` (as tentativas ficam registradas em `outcome["failover"]` com as marcas novas; o texto do relatório entra na etapa 4).

## Global Constraints

- Python 3.9+ somente com biblioteca padrão; nenhuma dependência nova.
- Windows é alvo de primeira classe; caminhos com `pathlib`.
- Suíte atual: 279 testes OK (`python -m unittest discover -s tests` a partir da raiz); continua verde ao fim de cada tarefa. Testes que rodam `run` usam `ALETHE_NO_REFRESH=1` e CLIs falsas (padrão `FAKE` + `mock.patch.object(runner, "build_invocation", ...)` em `tests/test_failover.py`).
- Gatilho da passagem de bastão: só `failureKind == "rate_limited"` em unidade `mode: "write"`. `quota_low` (pulada antes de começar), timeout, crash e outras falhas seguem a escada da v31 sem handoff.
- O reset do recomeço limpo acontece **só** dentro do worktree isolado da unidade (`worker["isolate"]` verdadeiro), nunca no checkout do usuário.
- Constantes: `MAX_DIFF_BYTES = 200_000`; `MAX_MESSAGE_CHARS = 4_000`; um único recomeço limpo por unidade.

## Review Focus

1. A primeira IA criou arquivos novos (não rastreados): a segunda IA os vê no worktree e o diff final os inclui (Task 2).
2. Diff anterior maior que 200 KB: o brief leva só `--stat` e a lista de arquivos, com aviso de truncamento, e não estoura o tamanho do prompt (Task 1).
3. Unidade não isolada que para no limite: mantém o comportamento v31 (continua no checkout) e agora recebe o mesmo bloco de handoff; nada de reset (Task 2).
4. A continuação falha no aceite e o recomeço também falha: a unidade termina falhada com as duas tentativas guardadas em `workers/<id>.attempt-*`, sem terceiro recomeço (Task 2).
5. `result.md` da tentativa anterior ausente ou vazio: o handoff sai com `lastMessage` vazio e não quebra (Task 1).

---

### Task 1: `handoff.py` — pacote do trabalho anterior e briefs

**Files:**
- Create: `skills/alethe/scripts/handoff.py`
- Test: `tests/test_handoff.py`

**Interfaces:**
- Produces:
  - `MAX_DIFF_BYTES: int = 200_000`, `MAX_MESSAGE_CHARS: int = 4_000`
  - `build_handoff(provider: str, reason: str, diff_text: Optional[str], status_text: str, last_message: Optional[str]) -> Dict[str, Any]` — devolve `{"from": provider, "reason": reason, "touched": [...], "diff": str|None, "diffTruncated": bool, "lastMessage": str}`. `touched`: caminhos das linhas de `status_text` (formato `git status --short`: tira os 3 primeiros caracteres; para renomeação `a -> b`, usa `b`), na ordem, sem repetição. `diff` = `diff_text` quando `len(diff_text.encode("utf-8")) <= MAX_DIFF_BYTES`, senão `None` com `diffTruncated: True`; `diff_text` `None`/vazio → `diff: None`, `diffTruncated: False`. `lastMessage` = últimos `MAX_MESSAGE_CHARS` caracteres de `last_message` (ou `""`).
  - `continuation_brief(task: str, handoff: Mapping[str, Any]) -> str` — `task` + texto fixo abaixo, com `{from}`, `{reason}`, a lista de arquivos (uma por linha, `- caminho`), o diff dentro de um bloco ```` ```diff ```` (ou, se `diffTruncated`, a linha `The previous diff is larger than 200 KB; read it with git diff.`), e a última mensagem dentro de um bloco ```` ``` ```` quando não vazia.
  - `restart_brief(task: str, acceptance_tail: str) -> str` — `task` + texto fixo abaixo com a saída do aceite num bloco ```` ``` ````.

Texto fixo (exato, em inglês como os outros contratos de worker):

```text
## Previous attempt ({from}: {reason})

Another AI started this unit and stopped at its usage limit. Its partial work is already in this checkout.
Read `git status` and `git diff` first. Continue from where it stopped; keep what is already correct and do not redo it.

Files it touched:
```

```text
## Clean restart

A continued attempt failed its acceptance check, so this checkout was reset to the unit's starting commit. Start the unit over from the task above. Acceptance output:
```

- [ ] **Step 1: Write the failing tests** em `tests/test_handoff.py` (carregue com `importlib.util.spec_from_file_location`, como `tests/test_quota.py`):

```python
def test_touched_paths_from_short_status(self):
    h = handoff.build_handoff("codex", "codex stopped on its usage limit", "diff --git a/x b/x\n", " M src/a.py\n?? src/new.py\nR  old.py -> new_name.py\n M src/a.py\n", "done half")
    self.assertEqual(h["touched"], ["src/a.py", "src/new.py", "new_name.py"])
    self.assertEqual((h["from"], h["diffTruncated"], h["lastMessage"]), ("codex", False, "done half"))
def test_large_diff_is_dropped_and_flagged(self):
    h = handoff.build_handoff("codex", "r", "x" * (handoff.MAX_DIFF_BYTES + 1), "", None)
    self.assertIsNone(h["diff"]); self.assertTrue(h["diffTruncated"]); self.assertEqual(h["lastMessage"], "")
def test_last_message_keeps_the_tail(self):
    h = handoff.build_handoff("codex", "r", None, "", "a" * 10 + "b" * handoff.MAX_MESSAGE_CHARS)
    self.assertEqual(h["lastMessage"], "b" * handoff.MAX_MESSAGE_CHARS); self.assertIsNone(h["diff"])
def test_continuation_brief_carries_task_files_diff_and_instruction(self):
    h = handoff.build_handoff("codex", "codex stopped on its usage limit", "diff --git a/x b/x", "?? a.txt\n", "half")
    text = handoff.continuation_brief("Do the thing.", h)
    self.assertTrue(text.startswith("Do the thing."))
    for part in ("## Previous attempt (codex: codex stopped on its usage limit)", "- a.txt", "```diff\ndiff --git a/x b/x", "do not redo it", "half"):
        self.assertIn(part, text)
def test_continuation_brief_with_truncated_diff(self):
    h = handoff.build_handoff("codex", "r", "x" * (handoff.MAX_DIFF_BYTES + 1), "", "")
    text = handoff.continuation_brief("T", h)
    self.assertIn("larger than 200 KB", text); self.assertNotIn("```diff", text)
def test_restart_brief(self):
    text = handoff.restart_brief("T", "FAILED (failures=1)")
    self.assertTrue(text.startswith("T")); self.assertIn("## Clean restart", text); self.assertIn("FAILED (failures=1)", text)
```

- [ ] **Step 2: Run to verify they fail** — `python -m unittest discover -s tests -p "test_handoff.py" -v` → import error.
- [ ] **Step 3: Implement** as constantes e as três funções em `skills/alethe/scripts/handoff.py`.
- [ ] **Step 4: Run to verify they pass** — mesmo comando → `ok`.
- [ ] **Step 5: Commit** — `git add skills/alethe/scripts/handoff.py tests/test_handoff.py && git commit -m "Add handoff module: previous-attempt package and continuation briefs"`

---

### Task 2: Continuar no mesmo worktree e recomeço limpo

**Files:**
- Modify: `skills/alethe/scripts/orchestrate.py` — import de `handoff` junto de `quota`/`routing` (~linha 28); `run_worker` (~4449, linha que chama `prepare_worktree`); `run_worker_with_failover` (~4283–4334).
- Test: `tests/test_failover.py` (classe `QuotaFailoverTest`, mesmo padrão de `test_a_unit_that_hits_its_usage_limit_mid_run_finishes_on_the_next_provider`).

**Interfaces:**
- Consumes: `handoff.build_handoff`, `handoff.continuation_brief`, `handoff.restart_brief` (Task 1); `failover_target`, `moved_worker`, `capture_diff`, `run_git`, `tail_text` existentes.
- Produces:
  - `run_worker`: quando `worker.get("reuseWorktree")` existe e é diretório, usa-o como `cwd` (e `outcome["worktree"]`) em vez de chamar `prepare_worktree`.
  - `run_worker_with_failover`, depois de renomear a pasta da tentativa para `keep` (como hoje), quando `outcome["failureKind"] == "rate_limited"` e `worker["mode"] == "write"`:
    1. Lê `keep / "diff.patch"` (texto UTF-8, `errors="replace"`; ausente → `None`), `keep / "status.txt"` (ausente → `""`) e `keep / "result.md"` (ausente → `None`).
    2. `package = handoff.build_handoff(worker["provider"], reason, diff, status, result)` e grava em `run_dir / "workers" / f"{worker['id']}.handoff-{attempt}.json"`.
    3. Se `worker["isolate"]` e `outcome.get("worktree")` é um diretório: o próximo worker recebe `reuseWorktree = outcome["worktree"]`.
    4. A tarefa do próximo worker vira `handoff.continuation_brief(original_task, package)`, onde `original_task` é `worker.get("originalTask") or worker["task"]` da primeira tentativa (guarde `originalTask` no worker). Substitui o texto fixo da v31 para não isolados.
    5. Marca o próximo worker com `continued = True`, e a última entrada de `failover` (criada por `moved_worker`) ganha `"continued": True` e `"handoff": "<caminho do json>"`.
  - Recomeço limpo, no mesmo laço: se a tentativa que acabou de rodar tem `continued` verdadeiro, `worker["isolate"]` verdadeiro, `outcome["failureKind"] == "acceptance_failed"` e a unidade ainda não recomeçou (`restarted` falso):
    1. Renomeia a pasta da tentativa para `run_dir / "workers" / f"{id}.attempt-{n}-{provider}-continued"`.
    2. No worktree reaproveitado: `run_git(wt, ["reset", "--hard", "HEAD"])` e `run_git(wt, ["clean", "-fd"])` (o worktree foi criado destacado no commit base e workers não commitam, então `HEAD` é o commit base da unidade).
    3. Roda de novo no **mesmo** provedor com `task = handoff.restart_brief(original_task, (outcome.get("acceptance") or {}).get("tail", ""))`, `continued = False`, `restarted = True`, `reuseWorktree` mantido; acrescenta em `failover` `{"from": p, "to": p, "reason": "continued attempt failed acceptance; clean restart", "restarted": True, "at": now_iso()}`.
    4. Nunca mais de um recomeço; se falhar, a escada da v31 segue (sem novo handoff).
  - Falha ao ler arquivos do handoff ou ao resetar (`OSError`/`PlanError`): registra `outcome["handoffError"]` e cai no comportamento da v31 (recomeço do zero em worktree novo), sem derrubar a onda.
- [ ] **Step 1: Write the failing tests** em `tests/test_failover.py`, com uma CLI falsa própria (script Python escrito no `setUp`/teste) que recebe `provider` e o caminho do `result.md`, lê o prompt do stdin e se comporta pelo provedor:
  - `test_isolated_unit_continues_in_the_same_worktree_after_usage_limit`: plano com um worker `write`, `isolate: true`, `provider: "codex"`, `acceptance` que confere a existência de `a.txt` e `b.txt` (ex.: `python -c "import pathlib,sys; sys.exit(0 if pathlib.Path('a.txt').exists() and pathlib.Path('b.txt').exists() else 1)"`). Fake "codex": escreve `a.txt`, imprime `You've hit your usage limit.` no stderr e sai com 1. Fake "claude": falha se `a.txt` não existir no cwd; senão escreve `b.txt`, grava `prompt.txt` com o stdin recebido e sai com sucesso. Afirma: status `succeeded`, provedor final `claude`; o `diff.patch` final contém `a.txt` e `b.txt`; o prompt do claude contém `## Previous attempt (codex:` e `- a.txt`; existe `workers/unit.handoff-1.json` com `"touched"` contendo `a.txt`; `outcome["failover"][0]["continued"] is True`.
  - `test_continued_attempt_that_fails_acceptance_restarts_clean_once`: mesmo plano; fake "claude" na primeira chamada (prompt contém `## Previous attempt`) escreve `bad.txt` e sai com sucesso (aceite falha porque exige `b.txt`); na segunda (prompt contém `## Clean restart`) confere que `a.txt` e `bad.txt` **não** existem, escreve `a.txt` e `b.txt` e sai com sucesso. Afirma: status `succeeded`; existe a pasta `workers/unit.attempt-2-claude-continued`; a última entrada de `failover` tem `"restarted": True`.
  - `test_restart_happens_only_once`: fake "claude" sempre escreve só `bad.txt` → status final `failed` com `failureKind == "acceptance_failed"`, exatamente uma entrada `restarted` em `failover`.
  - `test_non_isolated_unit_gets_handoff_without_reset`: worker `write` sem `isolate` num repositório temporário; fake "codex" escreve `a.txt` e para no limite; fake "claude" confere `a.txt` e o prompt com `## Previous attempt`; afirma sucesso e que nenhum `reset` apagou `a.txt`.
  - `test_quota_low_skip_builds_no_handoff`: provedor em `stopAt` antes de começar (padrão do teste existente de `quota_low`) → nenhum arquivo `*.handoff-*.json`.
- [ ] **Step 2: Run to verify they fail** — `python -m unittest discover -s tests -p "test_failover.py" -v` → os novos falham.
- [ ] **Step 3: Implement** conforme Interfaces.
- [ ] **Step 4: Run new tests and the whole suite** — o comando acima → `ok`; `python -m unittest discover -s tests` → `OK`.
- [ ] **Step 5: Commit** — `git add -A skills/alethe/scripts tests && git commit -m "Continue a unit from the partial work when its provider hits the usage limit"`

---

### Task 3: Documentação da etapa

**Files:**
- Modify: `skills/alethe/references/operations.md` (seção "Handoff when a provider runs out mid-unit": gatilho, reaproveitamento do worktree, `workers/<id>.handoff-N.json`, recomeço limpo único, pastas `.attempt-N-<provider>[-continued]`), `skills/alethe/SKILL.md` (na seção "Watch the quota", trocar a frase "A unit that hits its usage limit mid-run is run again on the next provider" por uma que diga que o próximo provedor continua do trabalho parcial e recomeça limpo uma vez se o aceite falhar), `CHANGELOG.md` (entrada "32 stage 2" no estilo da "32 stage 1").
- [ ] **Step 1: Write the docs** com os nomes exatos das Tasks 1–2 (até ~30 linhas por arquivo).
- [ ] **Step 2: Run** `python -m unittest discover -s tests` → `OK`.
- [ ] **Step 3: Commit** — `git add -A skills/alethe CHANGELOG.md && git commit -m "Document mid-unit handoff between providers"`
