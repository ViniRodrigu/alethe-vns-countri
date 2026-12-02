# Alethe v32 Etapa 1: cota viva e rota por família e folga — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A alethe relê sozinha a cota velha de cada IA e escolhe a IA de uma unidade pela família do mestre enquanto houver folga, senão pela maior folga, com teto mensal em dólar para provedores cobrados por API.

**Architecture:** Dois módulos novos de funções puras (`quota.py`, `routing.py`) ao lado de `orchestrate.py`, que os importa e injeta os efeitos (sondas, disco, ambiente). `choose_provider` e `failover_target` passam a delegar a escolha para `routing.pick_provider`; a releitura acontece antes de validar/rodar uma onda e no `doctor`.

**Tech Stack:** Python 3.9+, só biblioteca padrão; testes `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-02-alethe-v32-design.md` (seções G1, G2, G7, "routing.py", "quota.py" e Esclarecimentos 1–4 e 7).

Fora desta etapa: `reviewer_for` e `auto_roles` (precisam do rank de modelos e do setup; vão para a etapa 4), `planEnds` (etapa 4).

## Global Constraints

- Python 3.9+ somente com biblioteca padrão; nenhuma dependência nova.
- Windows é alvo de primeira classe; caminhos com `pathlib`, nada chumbado da máquina.
- A suíte atual (239 testes, `python -m unittest discover -s tests` a partir de `D:\alethe`) continua verde ao fim de cada tarefa.
- Módulos novos em `skills/alethe/scripts/`; importados por `orchestrate.py` com `sys.path.insert(0, str(Path(__file__).resolve().parent))` uma vez no topo (antes dos imports novos), porque o script roda como arquivo e é carregado por `importlib` nos testes.
- Nenhuma chave de API em log, plano, argumento ou arquivo.
- Testes de um arquivo: `python -m unittest discover -s tests -p "test_quota.py" -v` (troque o nome).
- Constantes do spec: releitura quando a leitura tem mais de **15** min; empate de folga quando a diferença é **< 5** pontos; trava de sonda expira em **300** s; nome da trava `alethe-usage.<provider>.probe.lock` na pasta da policy.

## Review Focus

1. `alethe-usage.json` ausente ou corrompido: a releitura não derruba o comando; provedores ficam "desconhecidos" e a rota segue (teste na Task 1).
2. Uma sonda trava ou lança exceção: as outras sondas rodam e o resultado registra `error: <msg>` só para aquela (Task 1).
3. Provedor com leitura de cota mas não instalado (ou conservado) nunca é escolhido (Task 2).
4. Duas execuções em paralelo não disparam duas sondas do Claude: a segunda vê a trava e pula (Task 1).
5. Unidade com provedor explícito e com folga não é movida pela regra da família; unidade `auto` com `model`/`effort` continua dando o mesmo erro da v31 (Task 3).

---

### Task 1: `quota.py` — folga e releitura de leituras velhas

**Files:**
- Create: `skills/alethe/scripts/quota.py`
- Test: `tests/test_quota.py`

**Interfaces:**
- Consumes: o formato de `usage_payload(...)["providers"][<p>]` de `orchestrate.py` (campos `windows`, `missing`, `stale`, `blocked`, `ageMinutes`; cada janela tem `usedPercent`, `reset`, `blocked`). Janelas principais: `("5h", "week", "month")`.
- Produces:
  - `MAIN_WINDOWS: Tuple[str, ...] = ("5h", "week", "month")`
  - `headroom(reading: Optional[dict], threshold: float) -> Optional[float]` — `None` se `reading` é falsy, `missing` ou `stale`; senão `threshold - max(usedPercent das janelas principais presentes)` (janela com `reset` conta 0). Sem janela principal → `None`.
  - `stale_providers(readings: dict, installed: Sequence[str], max_age_min: float = 15) -> List[str]` — instalados cuja leitura falta, está `missing`, ou tem `ageMinutes is None or ageMinutes > max_age_min`; ordem de `installed`.
  - `refresh_stale(readings: dict, installed: Sequence[str], probes: Mapping[str, Callable[[], Any]], lock_dir: Path, max_age_min: float = 15, lock_ttl_s: float = 300, now: Optional[float] = None) -> Dict[str, str]` — para cada provedor de `stale_providers` que tem sonda: tenta criar a trava `lock_dir / f"alethe-usage.{p}.probe.lock"` com `os.open(..., O_CREAT|O_EXCL|O_WRONLY)`; se existe e é mais nova que `lock_ttl_s` (mtime vs `now or time.time()`) → `"skipped-locked"`; se é mais velha, apaga e tenta de novo. Com a trava: chama a sonda; sucesso → `"refreshed"`; exceção → `f"error: {exc}"`; sempre remove a trava no `finally`. Provedor velho sem sonda → `"no-probe"`.

- [ ] **Step 1: Write the failing tests** em `tests/test_quota.py` (carregue o módulo com `importlib.util.spec_from_file_location` como `tests/test_failover.py` faz com o script):

```python
def reading(used5=None, week=None, stale=False, missing=False, reset5=False, age=1.0):
    windows = {}
    if used5 is not None: windows["5h"] = {"usedPercent": 0 if reset5 else used5, "reset": reset5, "blocked": False}
    if week is not None: windows["week"] = {"usedPercent": week, "reset": False, "blocked": False}
    return {"windows": windows, "missing": missing or not windows, "stale": stale, "blocked": False, "ageMinutes": age}

def test_headroom_uses_worst_main_window(self):
    self.assertEqual(quota.headroom(reading(10, 32), 80), 48)
def test_headroom_negative_past_threshold(self):
    self.assertEqual(quota.headroom(reading(0, 86), 80), -6)
def test_headroom_unknown_when_stale_missing_or_none(self):
    self.assertIsNone(quota.headroom(reading(10, 10, stale=True), 80))
    self.assertIsNone(quota.headroom(reading(missing=True), 80))
    self.assertIsNone(quota.headroom(None, 80))
def test_headroom_reset_window_counts_zero(self):
    self.assertEqual(quota.headroom(reading(90, 20, reset5=True), 80), 60)
def test_stale_providers_by_age_and_absence(self):
    readings = {"codex": reading(1, 1, age=20), "claude": reading(1, 1, age=3)}
    self.assertEqual(quota.stale_providers(readings, ["codex", "claude", "agy"]), ["codex", "agy"])
def test_refresh_calls_only_stale_probes_and_reports(self):
    calls = []
    probes = {"codex": lambda: calls.append("codex"), "claude": lambda: calls.append("claude")}
    readings = {"codex": reading(1, 1, age=20), "claude": reading(1, 1, age=3)}
    result = quota.refresh_stale(readings, ["codex", "claude", "agy"], probes, Path(tmp))
    self.assertEqual(calls, ["codex"])
    self.assertEqual(result, {"codex": "refreshed", "agy": "no-probe"})
def test_refresh_isolates_probe_errors(self):
    def boom(): raise RuntimeError("timeout")
    result = quota.refresh_stale({}, ["claude", "codex"], {"claude": boom, "codex": lambda: None}, Path(tmp))
    self.assertEqual(result, {"claude": "error: timeout", "codex": "refreshed"})
def test_refresh_skips_fresh_lock_and_breaks_old_lock(self):
    lock = Path(tmp) / "alethe-usage.claude.probe.lock"; lock.write_text("x")
    self.assertEqual(quota.refresh_stale({}, ["claude"], {"claude": lambda: None}, Path(tmp)), {"claude": "skipped-locked"})
    old = time.time() - 301; os.utime(lock, (old, old))
    self.assertEqual(quota.refresh_stale({}, ["claude"], {"claude": lambda: None}, Path(tmp)), {"claude": "refreshed"})
    self.assertFalse(lock.exists())
```

(`tmp` = `tempfile.mkdtemp()` no `setUp`; os nomes acima são os nomes dos testes, dentro de uma `unittest.TestCase`.)

- [ ] **Step 2: Run to verify they fail** — `python -m unittest discover -s tests -p "test_quota.py" -v` → erro de import/`AttributeError`.
- [ ] **Step 3: Implement** `MAIN_WINDOWS`, `headroom`, `stale_providers`, `refresh_stale` em `skills/alethe/scripts/quota.py` com as assinaturas acima.
- [ ] **Step 4: Run to verify they pass** — mesmo comando → todos `ok`.
- [ ] **Step 5: Commit** — `git add skills/alethe/scripts/quota.py tests/test_quota.py && git commit -m "Add quota module: headroom and stale-reading refresh"`

---

### Task 2: `routing.py` — família do mestre e escolha por folga

**Files:**
- Create: `skills/alethe/scripts/routing.py`
- Test: `tests/test_routing.py`

**Interfaces:**
- Consumes: `quota.headroom` (Task 1); o dicionário `usage` completo de `usage_payload` (`criticalThreshold`, `stopAt`, `providers`).
- Produces:
  - `TIE_POINTS: float = 5.0`
  - `lead_family(env: Mapping[str, str], policy: Mapping[str, Any], available: Sequence[str]) -> Optional[str]` — ordem: `policy.get("leadProvider")` se em `available`; `env.get("CLAUDECODE") == "1"` ou alguma chave começando por `"CLAUDE_CODE_"` → `"claude"`; chave começando por `"CODEX_"` → `"codex"`; chave começando por `"ANTIGRAVITY_"` ou `"AGY_"` → `"agy"`; cada um só se estiver em `available`; senão o primeiro de `policy.get("providerOrder", [])` que está em `available`; senão `None`.
  - `pick_provider(candidates: Sequence[str], usage: Mapping[str, Any], first_choice: Sequence[str], tie_order: Sequence[str]) -> Tuple[Optional[str], str, Optional[float]]` — devolve `(provider, reason, headroom)`. `candidates` já vem filtrado (instalado, modo, conservação, limites) pelo chamador. Algoritmo:
    1. `h[p] = quota.headroom(usage["providers"].get(p), usage["criticalThreshold"])`; remove `p` cuja leitura tem `blocked: True`.
    2. Primeiro `p` de `first_choice` (na ordem) em candidatos com `h[p] > 0` → reason `f"{p} first choice with {h:g} pts of headroom"`.
    3. Senão, entre `h > 0`: maior `h`; empate (`max - h < TIE_POINTS`) resolvido pela posição em `[*first_choice, *tie_order]` (quem não aparece vai por último, ordem de `candidates`) → reason `f"{p} has the most headroom ({h:g} pts)"`, prefixado por `f"{f} past {threshold:g}%; "` quando `first_choice` tem um candidato `f` com folga ≤ 0.
    4. Senão, primeiro desconhecido (`h is None`) na ordem de desempate → reason `f"{p} quota unknown; no provider has fresh headroom"`.
    5. Senão, maior `h` (o menos negativo) → reason `f"{p} past {threshold:g}% but least used ({h:g} pts)"`.
    6. Nenhum candidato restante → `(None, f"all candidates at or past {stop:g}%", None)`.

- [ ] **Step 1: Write the failing tests** em `tests/test_routing.py`:

```python
def usage(**providers):  # providers: name -> (used_week, stale, blocked)
    out = {}
    for name, (week, stale, blocked) in providers.items():
        out[name] = {"windows": {"week": {"usedPercent": week, "reset": False, "blocked": blocked}},
                     "missing": False, "stale": stale, "blocked": blocked, "ageMinutes": 1}
    return {"criticalThreshold": 80, "stopAt": 95, "providers": out}

def test_lead_family_with_headroom_wins(self):
    u = usage(claude=(32, False, False), codex=(10, False, False))
    p, reason, h = routing.pick_provider(["codex", "claude"], u, ["claude"], ["codex", "claude"])
    self.assertEqual((p, h), ("claude", 48)); self.assertIn("first choice", reason)
def test_lead_past_threshold_goes_to_most_headroom(self):
    u = usage(claude=(82, False, False), codex=(40, False, False), agy=(70, False, False))
    p, reason, h = routing.pick_provider(["codex", "agy", "claude"], u, ["claude"], ["codex", "agy", "claude"])
    self.assertEqual((p, h), ("codex", 40)); self.assertIn("claude past 80%", reason)
def test_tie_within_five_points_prefers_tie_order(self):
    u = usage(codex=(30, False, False), agy=(27, False, False))
    p, _, _ = routing.pick_provider(["agy", "codex"], u, [], ["codex", "agy"])
    self.assertEqual(p, "codex")
def test_unknown_beats_negative_when_no_one_has_room(self):
    u = usage(claude=(85, False, False), codex=(10, True, False))
    self.assertEqual(routing.pick_provider(["claude", "codex"], u, ["claude"], [])[0], "codex")
def test_least_negative_when_all_known_past_threshold(self):
    u = usage(claude=(90, False, False), codex=(84, False, False))
    p, reason, h = routing.pick_provider(["claude", "codex"], u, ["claude"], [])
    self.assertEqual((p, h), ("codex", -4)); self.assertIn("least used", reason)
def test_all_blocked_returns_none(self):
    u = usage(claude=(96, False, True), codex=(97, False, True))
    self.assertEqual(routing.pick_provider(["claude", "codex"], u, ["claude"], [])[0], None)
def test_uninstalled_provider_with_reading_is_never_picked(self):
    u = usage(agy=(1, False, False), codex=(60, False, False))
    self.assertEqual(routing.pick_provider(["codex"], u, ["agy"], ["agy"])[0], "codex")
def test_lead_family_detection(self):
    avail = ["codex", "claude", "agy"]
    self.assertEqual(routing.lead_family({"CLAUDECODE": "1"}, {}, avail), "claude")
    self.assertEqual(routing.lead_family({"CODEX_THREAD_ID": "x"}, {}, avail), "codex")
    self.assertEqual(routing.lead_family({"CLAUDECODE": "1"}, {"leadProvider": "agy"}, avail), "agy")
    self.assertEqual(routing.lead_family({}, {"providerOrder": ["kimi", "codex"]}, avail), "codex")
    self.assertIsNone(routing.lead_family({"CLAUDECODE": "1"}, {}, ["codex"]))
    self.assertEqual(routing.lead_family({"CLAUDECODE": "1"}, {"providerOrder": ["codex"]}, ["codex"]), "codex")
```

- [ ] **Step 2: Run to verify they fail** — `python -m unittest discover -s tests -p "test_routing.py" -v` → import error.
- [ ] **Step 3: Implement** `TIE_POINTS`, `lead_family`, `pick_provider` em `skills/alethe/scripts/routing.py` (importa `quota` do mesmo diretório).
- [ ] **Step 4: Run to verify they pass** — mesmo comando → `ok`.
- [ ] **Step 5: Commit** — `git add skills/alethe/scripts/routing.py tests/test_routing.py && git commit -m "Add routing module: lead family first, then most headroom"`

---

### Task 3: Ligar rota e releitura no `orchestrate.py`

**Files:**
- Modify: `skills/alethe/scripts/orchestrate.py` — topo (imports), `validate_policy`/`DEFAULT_POLICY` (campo opcional `leadProvider`), `choose_provider` (~2087), chamada em `validate_plan` (~2603), `failover_target` (~5843), comandos `dry-run`/`validate`/`run`/`detach_run` (~5925, ~5995), parser e ramo do `doctor` (~7264, ~7457).
- Test: `tests/test_failover.py` (acrescentar casos) e `tests/test_orchestrate.py` se o `doctor` já é testado lá.

**Interfaces:**
- Consumes: `quota.refresh_stale`, `quota.headroom` (Task 1); `routing.lead_family`, `routing.pick_provider` (Task 2).
- Produces:
  - `refresh_usage(policy_path: Path, max_age_min: float = 15) -> Dict[str, str]` em `orchestrate.py`: monta `probes = {"codex": lambda: save_usage(policy_path, codex_quota()), "claude": lambda: probe_claude_quota(policy_path), "agy": lambda: probe_agy_quota(policy_path)}` só para provedores em `available_builtin_providers()`, lê `usage_payload(policy_path, refresh=False)["providers"]` e chama `quota.refresh_stale(..., lock_dir=policy_path.parent)`. Qualquer `OSError`/`PlanError`/`ValueError` na leitura do arquivo → trata `readings` como `{}`. Desligável com a variável `ALETHE_NO_REFRESH=1` (usada pelos testes existentes para não chamar CLIs reais).
  - `choose_provider(requested, worker, policy, usage: Optional[dict] = None, lead: Optional[str] = None) -> str` — com `usage is None` mantém exatamente o comportamento da v31. Com `usage` e `requested == "auto"`: candidatos como hoje; `first_choice = worker["roleProviders"] or ([lead] if lead else [])`; `tie_order = policy["providerOrder"]`; usa `routing.pick_provider`; guarda o `reason` em `worker["routingReason"]`; `None` → `PlanError` com o reason.
  - `validate_plan` calcula uma vez `usage = usage_payload(policy_path, refresh=False)` (quando `policy_path` existe; erro → `None`) e `lead = routing.lead_family(os.environ, policy, available_builtin_providers())` e passa para `choose_provider`; o `routingNote` de uma unidade `auto` passa a ser o `routingReason` quando presente.
  - `failover_target` mantém assinatura e filtros da v31; a ordenação final passa a ser `routing.pick_provider(filtrados, usage, worker.get("roleProviders") or [lead], policy["providerOrder"])`, com `lead` calculado ali. Retorno: o provedor quando `headroom > 0`; quando `blocked` é `True`, também quando `headroom is None` ou `<= 0`; senão `None` (mesma semântica da v31).
  - `dry-run`, `validate`, `run` e `detach_run` chamam `refresh_usage(policy_path)` antes de `validate_plan`. `doctor` chama antes de montar o relatório, a não ser com a flag nova `--no-refresh`, e inclui `"refresh": <dict de refresh_usage>` no JSON.

- [ ] **Step 1: Write the failing tests** em `tests/test_failover.py` (reaproveite as fixtures de policy/usage do arquivo; `mock.patch.object(runner, "available_builtin_providers", return_value=[...])`):
  - `test_auto_unit_goes_to_lead_family_with_headroom`: usage claude 32%, codex 10%; `lead="claude"`; `choose_provider("auto", worker, policy, usage, "claude") == "claude"` e `worker["routingReason"]` contém `"first choice"`.
  - `test_auto_unit_moves_when_lead_past_threshold`: claude 82%, codex 40% → `"codex"`.
  - `test_explicit_roles_beat_lead_family`: `worker["roleProviders"] = ["codex"]`, claude 10%, codex 50% → `"codex"`.
  - `test_choose_provider_without_usage_keeps_v31_order`: `choose_provider("auto", worker, policy)` devolve `policy["providerOrder"][0]` disponível.
  - `test_auto_with_model_still_errors`: `worker["model"]="x"` → `PlanError` (mesma mensagem da v31).
  - `test_explicit_provider_with_room_is_not_moved`: plano com `provider: "codex"` e codex 50% → `apply_quota_failover` não muda o provedor.
  - `test_failover_prefers_most_headroom_over_order`: `providerOrder=["agy","claude"]`, codex atual bloqueado, agy 75%, claude 20% → `failover_target(...) == "claude"`.
  - `test_refresh_usage_survives_corrupt_usage_file`: escreve `"{"` em `alethe-usage.json`; `refresh_usage(policy_path)` com sondas mockadas não lança e devolve dict.
  - `test_doctor_no_refresh_flag`: `main(["doctor", "--no-refresh", "--policy", p])` com `refresh_usage` mockado → mock não chamado; sem a flag → chamado uma vez.
- [ ] **Step 2: Run to verify they fail** — `python -m unittest discover -s tests -p "test_failover.py" -v` → os novos falham.
- [ ] **Step 3: Implement** as mudanças da seção Interfaces em `orchestrate.py`; defina `ALETHE_NO_REFRESH=1` no `setUp`/topo dos arquivos de teste existentes que rodam `dry-run`/`run`/`doctor` via subprocess ou `main`, se a suíte passar a chamar CLIs reais.
- [ ] **Step 4: Run the new tests and then the whole suite** — `python -m unittest discover -s tests -p "test_failover.py" -v` → `ok`; depois `python -m unittest discover -s tests` → `OK` (239 + novos, `skipped` igual ou menor).
- [ ] **Step 5: Commit** — `git add -A skills/alethe/scripts tests && git commit -m "Route units by lead family then headroom and refresh stale quota before each wave"`

---

### Task 4: Teto mensal em dólar para provedores cobrados por API

**Files:**
- Modify: `skills/alethe/scripts/quota.py` (funções novas), `skills/alethe/scripts/orchestrate.py` (gravação do livro-caixa onde o `outcome.json` final de um worker é escrito; validação do playbook para `budget.monthlyUsd`; filtro de candidatos em `choose_provider`/`failover_target`), `skills/alethe/playbooks.yaml` (comentário de exemplo em `budget`), `skills/alethe/references/playbooks.md` (uma linha documentando `budget.monthlyUsd`).
- Test: `tests/test_quota.py`, `tests/test_failover.py`.

**Interfaces:**
- Consumes: `quota.py` (Task 1); `choose_provider`/`failover_target` com `usage` (Task 3); `alethe-prices.json` (`billing: {<provider>: "subscription"|"api"}`) via a função de leitura de preços já existente.
- Produces:
  - Livro-caixa `alethe-spend.jsonl` na pasta da policy, uma linha JSON por worker concluído com custo: `{"provider": str, "at": iso8601, "usd": float}`; só grava quando `costUsd` não é `None`.
  - `quota.monthly_spend(lines: Iterable[str], month: str) -> Dict[str, float]` — `month` no formato `"YYYY-MM"`; soma `usd` por provedor das linhas cujo `at` começa com `month`; linha inválida é ignorada.
  - `quota.monthly_blocked(spend: Mapping[str, float], caps: Mapping[str, float], billing: Mapping[str, str]) -> List[str]` — provedores com `billing == "api"`, teto definido e `spend >= cap`, em ordem alfabética.
  - Playbook: `budget.monthlyUsd: {<provider>: number > 0}` opcional; validação recusa valor não numérico ou ≤ 0 com `PlanError`.
  - `choose_provider`/`failover_target` removem dos candidatos os provedores de `monthly_blocked`; se a unidade pede explicitamente um provedor bloqueado e `providerSwitch` é `automatic`, ela é movida como uma unidade em cota crítica (reason `f"{p} reached its monthly cap of ${cap:g}"`).
- [ ] **Step 1: Write the failing tests:**
  - `test_monthly_spend_sums_current_month_only`: linhas de `2026-12` (1.5 + 2.0 codex) e `2026-11` (9 codex) e uma linha `"lixo"` → `{"codex": 3.5}`.
  - `test_monthly_blocked_only_api_billing`: spend `{"codex": 10, "claude": 50}`, caps `{"codex": 10, "claude": 20}`, billing `{"codex": "api", "claude": "subscription"}` → `["codex"]`.
  - `test_playbook_rejects_bad_monthly_cap`: playbook com `budget: {monthlyUsd: {codex: 0}}` → `PlanError`.
  - `test_auto_skips_provider_over_monthly_cap` (em `test_failover.py`): codex com folga mas bloqueado pelo teto → unidade `auto` vai para o próximo.
  - `test_worker_cost_appends_ledger_line`: worker falso concluído com `costUsd` 0.25 → `alethe-spend.jsonl` ganha uma linha com `"usd": 0.25`.
- [ ] **Step 2: Run to verify they fail** — `python -m unittest discover -s tests -p "test_quota.py" -v` e `-p "test_failover.py"`.
- [ ] **Step 3: Implement** conforme Interfaces.
- [ ] **Step 4: Run new tests and whole suite** — ambos os comandos acima → `ok`; `python -m unittest discover -s tests` → `OK`.
- [ ] **Step 5: Commit** — `git add -A skills/alethe tests && git commit -m "Add monthly USD cap for API-billed providers"`

---

### Task 5: Documentação e versão da etapa

**Files:**
- Modify: `skills/alethe/references/routing.md` (seção nova "Família do mestre e folga": as regras 1–6 de `pick_provider`, `leadProvider`, precedência de `roles`), `skills/alethe/references/operations.md` (releitura automática a cada onda, `ALETHE_NO_REFRESH`, `doctor --no-refresh`), `CHANGELOG.md` (entrada "v32 etapa 1").
- Test: `tests/test_check_playbooks.py` continua verde (`python tools/check_playbooks.py` se o teste o invoca).

- [ ] **Step 1: Write the docs** com os nomes exatos das Tasks 1–4.
- [ ] **Step 2: Run** `python -m unittest discover -s tests` → `OK`.
- [ ] **Step 3: Commit** — `git add -A skills/alethe/references CHANGELOG.md && git commit -m "Document lead-family routing, live quota refresh and monthly caps"`
