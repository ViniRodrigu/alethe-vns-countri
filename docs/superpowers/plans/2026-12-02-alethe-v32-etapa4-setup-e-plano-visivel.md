# Alethe v32 etapa 4: setup, plano visível, forte só revisa e atritos

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fechar a v32: o nível forte deixa de executar, o mestre ganha `plan-view` para mostrar o plano, `doctor` e o setup enxergam chaves e papéis, os atritos da v31 somem, e a versão sobe para 32.0.0.

**Architecture:** Tudo continua em `skills/alethe/scripts/orchestrate.py` (CLI única), com funções puras novas e testes por tarefa em arquivos próprios. As tarefas 1–5 tocam `orchestrate.py` e rodam em sequência, cada uma a partir do commit da anterior; a tarefa 6 só toca documentação e versão.

**Tech Stack:** Python 3.9 stdlib, unittest, git.

**Spec:** `docs/superpowers/specs/2026-12-02-alethe-v32-design.md` (seção "Setup, plano visível e atritos (etapa 4)" e "Decisão adicional do usuário"); `docs/superpowers/v32-atritos.md`.

## Global Constraints

- Python 3.9 stdlib apenas; testes só com `unittest`; suíte: `python -m unittest discover -s tests` a partir da raiz, sai 0.
- Nada específico da máquina do usuário: nomes de chaves e caminhos genéricos.
- Valor de chave de API nunca aparece em saída, log ou arquivo; só o **nome** da variável.
- Workers não abrem orquestrações; quem delega é o mestre.
- Texto de código e docs em inglês, como o resto do repositório.

## Review Focus

- Plano com `tier: strong` e `role: reviewer` não pode ser rebaixado (teste na Tarefa 1).
- `whenSpare: spend-strong` promove ao forte para gastar cota que venceria; essa promoção continua permitida (decisão do autor do plano: cota que expira não custa nada). Teste na Tarefa 1.
- `plan-view` com provedor sem leitura de cota mostra "unknown", não quebra (teste na Tarefa 2).
- `doctor` com chave definida como string vazia conta como ausente (teste na Tarefa 3).
- `roles --write` num playbooks copy sem linha `roles:` de topo falha com mensagem que diz o que adicionar, sem corromper o arquivo (teste na Tarefa 5).

---

### Task 1: Forte só revisa

**Files:**
- Modify: `skills/alethe/scripts/orchestrate.py` (`validate_plan`, perto de `tier = item.get("tier", "standard")`; parsers de `validate`, `dry-run`, `run`)
- Test: `tests/test_strong_tier.py`

**Interfaces:**
- Produces: `STRONG_ROLES = {"reviewer", "fixer"}`; `validate_plan(..., allow_strong: bool = False)`; flag `--allow-strong` em `validate`, `dry-run` e `run`; worker normalizado ganha `tierNote: Optional[str]`.

Regra: unidade `mode: write` com `tier: strong` roda no forte só se `role in STRONG_ROLES`, ou `allow_strong`, ou o `why` contém a palavra `user` (pedido explícito do usuário). Caso contrário o tier vira `standard` e `tierNote = "strong reserved for review and fixes; ran on standard"`. Unidade `read-only` não é afetada. A promoção de `whenSpare: spend-strong` e as retentativas da escada (já existentes) não passam por essa regra. `tierNote` aparece no dry-run e entra na mesma lista de notas que `routingNote` no relatório (ver `notes = [note for note in (worker["modelNote"], worker["routingNote"]) if note]`).

- [ ] Testes: `test_strong_write_without_review_role_runs_on_standard` (tier vira standard, tierNote exato acima); `test_reviewer_and_fixer_keep_strong`; `test_allow_strong_flag_keeps_strong` (via `dry-run --allow-strong`); `test_why_citing_user_keeps_strong`; `test_read_only_strong_untouched`; `test_spend_strong_promotion_still_applies` (reaproveitar o fixture de `whenSpare` dos testes existentes).
- [ ] Rodar `python -m unittest discover -s tests -p "test_strong_tier.py"`: falha.
- [ ] Implementar; rodar a suíte inteira: sai 0.
- [ ] Commit: `Reserve the strong tier for review and fixes`.

### Task 2: `plan-view`

**Files:**
- Modify: `skills/alethe/scripts/orchestrate.py` (função nova + parser + despacho em `main`)
- Test: `tests/test_plan_view.py`

**Interfaces:**
- Consumes: o payload do `dry-run` (campos `playbook`, `strategy`, `workers[].id/provider/model/effort/tier/why/routingNote/tierNote`) e o payload de `usage`.
- Produces: `render_plan_view(preview: Dict[str, Any], usage: Dict[str, Any], master: Optional[str]) -> str`; comando `orchestrate.py plan-view <plan> [--policy P] [--strategy S] [--allow-strong] [--master TEXT]`.

Saída Markdown, nesta ordem:
1. `**Playbook:** <playbook or "none"> · **Strategy:** <strategy>`
2. Tabela `| Unit | AI | Model | Effort | Why |`; a coluna Why junta `why` e as notas (`routingNote`, `tierNote`) com ` — `; modelo ou esforço ausente vira `default`.
3. `**Quota:**` e uma linha por provedor presente no usage: `Codex 5h 12% · week 86% (resets Thu 08:28)`; janela sem leitura vira `unknown`; o reset mostrado é o da janela mais cheia, no fuso local, formato `%a %H:%M`.
4. `**Master keeps:** <master>` só quando `--master` é passado.

- [ ] Testes: `test_table_lists_each_unit` (2 unidades, colunas certas, nota de rota anexada ao Why); `test_quota_line_format` (usage fixo com 5h 12% e week 86% → linha exata acima com o reset formatado a partir de um `resetsAt` fixo; fixar `TZ` não é portátil no Windows, então comparar contra o `strftime` calculado no próprio teste); `test_unknown_window` (provedor sem janelas → `unknown`); `test_cli_prints_markdown` (via o helper `call` do `test_failover.Base`, com `ALETHE_NO_REFRESH=1`).
- [ ] Rodar o arquivo: falha. Implementar. Suíte inteira: 0.
- [ ] Commit: `Add plan-view to show the plan as Markdown`.

### Task 3: `doctor` com chaves por nome, escopo do projeto e saída UTF-8

**Files:**
- Modify: `skills/alethe/scripts/orchestrate.py` (`doctor_payload`, parser `doctor`, início de `main`)
- Test: `tests/test_doctor_v32.py`

**Interfaces:**
- Produces: `KNOWN_KEY_ENV = {"ANTHROPIC_API_KEY": "claude", "OPENAI_API_KEY": "codex", "GEMINI_API_KEY": "agy", "GOOGLE_API_KEY": "agy", "OPENROUTER_API_KEY": None, "FREELLMAPI_API_KEY": "freellmapi"}`; `api_key_inventory(env: Mapping[str, str], available: Iterable[str]) -> Dict[str, Any]` retornando `{"present": [nomes], "notes": [str]}`; `doctor_payload(policy_path, cwd: Optional[Path] = None)` ganha a chave `"apiKeys"`; flag `doctor --cwd PATH` (padrão: raiz git do diretório atual, ou o próprio diretório fora de git).

Regras: chave presente (valor não vazio após `strip`) entra em `present`. Se a família dela (`KNOWN_KEY_ENV`) não está entre os provedores disponíveis e não é `freellmapi`, a nota é `"<NAME> found; no worker uses it yet"`. `OPENROUTER_API_KEY` sempre gera essa nota. O valor nunca é lido além do teste de vazio. Os campos de `doctor` que hoje usam a pasta de scripts como escopo de projeto passam a usar `--cwd`. No início de `main`, `sys.stdout.reconfigure(encoding="utf-8")` e o mesmo para `stderr`, protegidos por `hasattr` (atrito 8).

- [ ] Testes: `test_inventory_lists_names_only` (env com `OPENAI_API_KEY=sk-x` → `present == ["OPENAI_API_KEY"]` e `sk-x` ausente do `json.dumps` do payload); `test_key_without_cli_goes_to_notes` (`ANTHROPIC_API_KEY` com só codex disponível → nota exata); `test_blank_key_is_absent`; `test_openrouter_always_noted`; `test_doctor_cwd_scope` (doctor com `--cwd` num repo temporário reporta esse caminho); `test_main_reconfigures_stdout_utf8` (subprocess com `PYTHONIOENCODING=cp1252` rodando `doctor --no-refresh` sai 0 e decodifica como UTF-8).
- [ ] Rodar o arquivo: falha. Implementar. Suíte inteira: 0.
- [ ] Commit: `Show API keys by name and scope doctor to the project`.

### Task 4: Atritos de CLI e ambiente

**Files:**
- Modify: `skills/alethe/scripts/orchestrate.py` (`run_git`, `worker_environment`, parsers `wait` e `new`, contrato do worker)
- Test: `tests/test_frictions.py`

Itens (números de `v32-atritos.md`):
1. `run_git`: mensagem passa a ser `git <args> failed (exit N): <stderr or "no output">`; quando o código não é 0 e o stderr vem vazio, tenta de novo uma vez antes de falhar.
2. `worker_environment`: define `PYTHONUTF8=1` e `PYTHONIOENCODING=utf-8` quando ausentes; o contrato do worker (texto que o runner acrescenta ao brief) ganha uma linha: "On Windows read text files as UTF-8 (`Get-Content -Encoding UTF8` or Python with `encoding='utf-8'`)."
4. `wait --timeout`: o help diz `seconds to wait, 0-540`; valor acima de 540 deixa de ser erro e espera em laços de até 540 s até o total pedido.
5. `wait --run-dir PATH` é sinônimo do posicional `folder` (os dois juntos → erro claro).
6. `new --title TEXT` é sinônimo do posicional `title` (um dos dois é obrigatório).
3. Fica como documentação na Tarefa 6 (o aceite do runner é a verificação; o sandbox do worker pode não ter o interpretador).

- [ ] Testes: `test_run_git_retries_once_on_empty_stderr` (mock de `internal_git`: primeira chamada rc 128 sem stderr, segunda rc 0 → sucesso; duas falhas → mensagem com `exit 128` e `no output`); `test_worker_environment_sets_utf8`; `test_worker_contract_mentions_utf8`; `test_wait_accepts_run_dir_and_long_timeout` (laço com `MAX_WAIT_SECONDS` mockado para 1); `test_new_accepts_title_flag`.
- [ ] Rodar o arquivo: falha. Implementar. Suíte inteira: 0.
- [ ] Commit: `Smooth CLI frictions found building v32`.

### Task 5: `roles` e `planEnds` no setup

**Files:**
- Modify: `skills/alethe/scripts/orchestrate.py` (funções novas perto de `profile_payload`; parser + despacho)
- Test: `tests/test_roles_setup.py`

**Interfaces:**
- Consumes: `routing.lead_family(env, policy, available)` (etapa 1); `user_playbooks_path`, `init_playbooks`, `read_playbooks`, `atomic_write_text` (existentes, usados por `profile_payload`).
- Produces: `ROLE_NAMES = ("planner", "reviewer", "builder", "scout", "chore")`; `auto_roles(lead: Optional[str], available: Sequence[str], provider_order: Sequence[str]) -> Dict[str, List[str]]`; `roles_payload(policy_path: Path, write: bool, plan_ends: Mapping[str, str]) -> Dict[str, Any]`; comando `orchestrate.py roles [--write] [--plan-ends provider=YYYY-MM-DD ...] [--policy P]`.

`auto_roles`: cada papel recebe os provedores disponíveis na ordem `provider_order`, com a família do mestre movida para o início (esclarecimento 2 do desenho). Sem mestre, só a ordem. Provedor indisponível não entra. Sem `--write`, o comando só mostra `{"lead", "roles", "planEnds"}`. Com `--write`, substitui a linha de topo `roles: ...` do playbooks copy do usuário (criado a partir do bundled se faltar, como em `profile_payload`) por um mapa em estilo flow (`roles: {planner: [claude, codex], ...}`), e a linha `  planEnds: ...` sob `quota:` pelo mapa recebido (datas validadas com `date.fromisoformat`; provedor fora de `BUILTIN_PROVIDERS` → erro). Escrita atômica; arquivo sem a linha → `PlanError` dizendo o que adicionar e arquivo intacto.

- [ ] Testes: `test_auto_roles_puts_lead_first` (lead `claude`, disponíveis `codex, claude`, ordem `codex, claude, agy` → cada papel `["claude", "codex"]`); `test_auto_roles_without_lead_uses_order`; `test_roles_write_updates_copy_and_reloads` (depois de escrever, `playbook_settings(policy)["roles"]` bate e `quota.planEnds` tem a data); `test_plan_ends_rejects_bad_date_and_provider`; `test_missing_roles_line_fails_without_changes`.
- [ ] Rodar o arquivo: falha. Implementar. Suíte inteira: 0.
- [ ] Commit: `Write auto roles and plan end dates to the user's playbooks`.

### Task 6: Docs e versão 32.0.0

**Files:**
- Modify: `skills/alethe/SKILL.md` (`metadata.version: "32"`; passos de "Orchestrate"), `.claude-plugin/plugin.json` (`"version": "32.0.0"`), `skills/alethe/references/onboarding.md`, `skills/alethe/references/operations.md`, `skills/alethe/references/routing.md`, `CHANGELOG.md`, `docs/superpowers/v32-atritos.md`
- Test: suíte existente (testes de versão/manifesto, se houver, devem continuar verdes).

Conteúdo:
- `SKILL.md`: passo explícito "When superpowers is present, plan with `brainstorming` → `writing-plans`, then turn each plan task into one unit (tier, acceptance, allowedPaths)"; "Show `plan-view` before the first dispatch and again when the plan changes"; "The strong tier reviews and fixes; execution runs on standard or cheap (`--allow-strong` only when the user asks)".
- `onboarding.md`: o passo de inventário cita `doctor` → `apiKeys`; novo passo pergunta o dia de renovação de cada assinatura e grava com `roles --write --plan-ends`; o passo de papéis usa `roles --write`.
- `operations.md`: `plan-view`, `wait --run-dir`, `new --title`, timeout de `wait` acima de 540 em laços; nota do atrito 3 (o aceite do runner é a verificação; o sandbox do worker pode não ter o interpretador).
- `routing.md`: regra do forte e `tierNote`.
- `CHANGELOG.md`: entrada `## 32.0.0` acima de `## 32 stage 3`, resumindo as quatro etapas em poucas linhas.
- `v32-atritos.md`: coluna nova "Status" com a tarefa que resolveu cada atrito.

- [ ] Editar; rodar a suíte inteira: 0.
- [ ] Commit: `Release 32.0.0 docs and version`.
