# Alethe v32 Etapa 3: FreeLLMAPI como provedor grátis — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Uma unidade marcada `provider: "freellmapi"` roda de graça na FreeLLMAPI local: a alethe detecta o app, escolhe o modelo grátis mais capaz que comporta o brief, aplica o patch devolvido no worktree, roda o aceite e, se falhar, sobe a unidade para o nível barato pago.

**Architecture:** `freellmapi.py` ganha funções puras de detecção, catálogo e escolha de modelo (lidas do `config.json` e do banco SQLite do app, só leitura) e passa a escolher o modelo sozinho quando `FREELLMAPI_MODEL` não está definido. `orchestrate.py` aceita `provider: "freellmapi"` no plano e o expande para o worker `custom` já existente, com guarda-corpo, aplicação automática do patch e escada para `cheap`.

**Tech Stack:** Python 3.9+, só biblioteca padrão (`sqlite3`, `urllib`); testes `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-02-alethe-v32-design.md` (G5, seção "freellmapi.py ampliado", Esclarecimentos 8 e 10).

**Desvio consciente do desenho (decisão do mestre, corrigível):** em vez de um nível novo `free` escolhido pela rota automática, a FreeLLMAPI entra como `provider: "freellmapi"` explícito, posto pelo mestre só nas unidades mecânicas. Motivo: o usuário quer modelos grátis só em tarefas específicas e bem detalhadas; a escolha automática poderia mandar para lá unidades que não servem. A rota automática (`provider: auto`) nunca escolhe a FreeLLMAPI. Isso evita mexer em `BUILTIN_PROVIDERS`, cota e failover dos provedores pagos.

## Global Constraints

- Python 3.9+ somente com biblioteca padrão; nenhuma dependência nova.
- Nada chumbado: porta vem do `config.json` do app ou de `FREELLMAPI_BASE_URL`; caminhos por SO.
- O banco do app é aberto **somente leitura** (`sqlite3.connect("file:...?mode=ro", uri=True)`); consulta com coluna ou tabela ausente devolve vazio, nunca exceção.
- A chave vem só de `FREELLMAPI_API_KEY`; nunca aparece em log, plano, argumento, `outcome.json` ou mensagem de erro.
- Suíte atual: 290 testes OK (`python -m unittest discover -s tests`); continua verde ao fim de cada tarefa. Nenhum teste chama a FreeLLMAPI real (servidor HTTP falso local + banco SQLite de fixture criado no teste).
- Guarda-corpo (valores exatos): `allowedPaths` com no máximo **3** entradas; brief com no máximo **6.000** tokens estimados (`ceil(len(texto) / 4)`); `acceptance` obrigatório; `mode: "write"` e `isolate: true` obrigatórios; `role`, se presente, em `{"chore", "scout", "executor"}`.
- Escolha de modelo: `context_window >= 2 * (input_tokens + max_output_tokens)`; menor `intelligence_rank` primeiro (posição no ranking do app); exclui `model_id` que contenha `ocr`, `embed`, `tts`, `whisper`, `image` ou `vision` (minúsculas); exclui modelo cujo `tpd_limit` > 0 já foi atingido hoje; `max_output_tokens` padrão **2.048**.

## Review Focus

1. App instalado mas fechado (porta não responde): `detect()` devolve `running: False`, a validação recusa a unidade com mensagem clara e a sugestão de abrir o app (Task 2).
2. Banco do app com esquema diferente (coluna faltando) ou bloqueado: `catalog()` devolve `[]` e a escolha cai para `GET /v1/models?available=true` (Task 1).
3. Resposta do modelo sem bloco ```` ```diff ```` ou com patch que não aplica: a unidade falha como `invalid_output` e sobe para o nível barato pago (Task 2).
4. `FREELLMAPI_API_KEY` ausente: `doctor` mostra `hasKey: false` com o comando PowerShell para gravar a chave; a validação recusa a unidade sem tentar a rede (Task 2).
5. Brief grande demais para qualquer modelo grátis: recusa na validação com o tamanho estimado e o maior contexto disponível (Task 1/2).

---

### Task 1: `freellmapi.py` — detecção, catálogo e escolha automática do modelo

**Files:**
- Modify: `skills/alethe/scripts/freellmapi.py` (funções novas + `main` usa escolha automática quando `FREELLMAPI_MODEL`/`--context-tokens` faltam)
- Test: `tests/test_freellmapi.py` (acrescentar casos; o arquivo já existe)

**Interfaces:**
- Produces:
  - `DEFAULT_MAX_OUTPUT = 2048`; `EXCLUDED_MODEL_WORDS = ("ocr", "embed", "tts", "whisper", "image", "vision")`
  - `config_paths(env: Mapping[str, str], platform: str = sys.platform) -> List[Path]` — `win32`: `%APPDATA%\FreeLLMAPI\config.json`; `darwin`: `~/Library/Application Support/FreeLLMAPI/config.json`; outros: `$XDG_CONFIG_HOME` (ou `~/.config`) `/FreeLLMAPI/config.json`.
  - `db_path_for(config: Path) -> Path` — `config.parent / "freeapi.db"`.
  - `detect(env: Mapping[str, str], paths: Optional[Sequence[Path]] = None, probe: Callable[[str], Optional[int]] = http_status) -> Dict[str, Any]` — devolve `{"installed": bool, "running": bool, "baseUrl": str|None, "hasKey": bool, "dbPath": str|None}`. `FREELLMAPI_BASE_URL` vence; senão o primeiro `config.json` existente com `port` inteiro → `http://127.0.0.1:{port}/v1`. `running` = `probe(baseUrl + "/models")` em `(200, 401)`. `hasKey` = `FREELLMAPI_API_KEY` não vazio. `dbPath` só se o arquivo existir.
  - `http_status(url: str, timeout: float = 3) -> Optional[int]` — GET sem proxy e sem redirecionamento; devolve o código HTTP (inclusive 401) ou `None` em erro de conexão.
  - `catalog(db_path: Path) -> List[Dict[str, Any]]` — linhas da tabela `models` com `enabled = 1`: `{"model": model_id, "platform", "rank": intelligence_rank, "context": context_window, "tpd": tpd_limit}`; erro de abrir/consultar → `[]`.
  - `tokens_today(db_path: Path, today: str) -> Dict[str, int]` — soma `tokens` de `rate_limit_usage` com `kind = 'tokens'` e `created_at` começando por `today` (`"YYYY-MM-DD"`), por `model_id`; erro → `{}`.
  - `choose_model(input_tokens: int, max_output: int, models: Sequence[Mapping[str, Any]], used_today: Mapping[str, int]) -> Optional[Dict[str, Any]]` — aplica as regras de Global Constraints; desempate por menor uso hoje; `None` se nenhum serve.
  - `main()`: `--context-tokens` passa a ser opcional e `--max-output-tokens` ganha padrão `DEFAULT_MAX_OUTPUT`. Sem `FREELLMAPI_MODEL`: `detect()` + `catalog()` + `tokens_today()` + `choose_model()`; usa o `model` e o `context` escolhidos. Sem `FREELLMAPI_BASE_URL`: usa o `baseUrl` detectado. Sem modelo possível: sai com 1 e a mensagem `No FreeLLMAPI model fits this brief` no stderr. O comportamento atual com as três variáveis definidas não muda.
- [ ] **Step 1: Write the failing tests** em `tests/test_freellmapi.py` (crie o banco de fixture com `sqlite3` num diretório temporário, tabelas `models(model_id, platform, intelligence_rank, context_window, tpd_limit, enabled)` e `rate_limit_usage(model_id, kind, tokens, created_at)`):
  - `test_config_paths_per_platform`: `config_paths({"APPDATA": "C:/A"}, "win32")[0] == Path("C:/A/FreeLLMAPI/config.json")`; `darwin` termina em `Library/Application Support/FreeLLMAPI/config.json`; `linux` com `XDG_CONFIG_HOME=/x` dá `Path("/x/FreeLLMAPI/config.json")`.
  - `test_detect_reads_port_and_probes`: `config.json` com `{"port": 31415}`; `probe` falso devolvendo 401 → `{"installed": True, "running": True, "baseUrl": "http://127.0.0.1:31415/v1", "hasKey": False, ...}`; com `FREELLMAPI_API_KEY="k"` → `hasKey: True`; `probe` devolvendo `None` → `running: False`.
  - `test_detect_env_base_url_wins`: `FREELLMAPI_BASE_URL="http://localhost:9/v1"` → `baseUrl` igual, mesmo com `config.json` presente.
  - `test_detect_not_installed`: sem config → `installed: False, running: False, baseUrl: None`.
  - `test_catalog_and_usage_from_fixture_db`: dois modelos habilitados e um desabilitado → `catalog` devolve 2; `tokens_today` soma só `kind='tokens'` do dia.
  - `test_catalog_tolerates_missing_columns`: banco com tabela `models(model_id)` apenas → `[]`; caminho inexistente → `[]`.
  - `test_choose_model_rules`: modelos `a`(rank 17, ctx 100000), `b`(rank 5, ctx 8000), `c`(rank 10, ctx 200000, `model_id` contendo `ocr`), `d`(rank 12, ctx 50000, tpd 1000) com `used_today={"d": 1000}`; `choose_model(3000, 2048, ...)` → `a` (b não comporta 2×5048, c excluído pela palavra, d sem cota do dia); `choose_model(60000, 2048, ...)` → `None`.
  - `test_main_auto_selects_model_and_base_url`: servidor HTTP falso local (thread com `http.server`) que responde 401 em `/v1/models` e uma completion válida em `/v1/chat/completions`, registrando o `model` recebido; `config.json` aponta para a porta dele; banco de fixture com um modelo `glm:free`; `FREELLMAPI_API_KEY` definido e `FREELLMAPI_MODEL`/`FREELLMAPI_BASE_URL` ausentes; roda `main` com `--approved-context --input-tokens 500` e stdin com o brief → sai 0 e o servidor recebeu `model == "glm:free"`. (Injete o caminho do config por `ALETHE_FREELLMAPI_CONFIG`, variável lida por `config_paths` antes das padrão, só para teste e para quem guarda o app fora do lugar padrão.)
- [ ] **Step 2: Run to verify they fail** — `python -m unittest discover -s tests -p "test_freellmapi.py" -v`.
- [ ] **Step 3: Implement** as funções acima em `freellmapi.py` (inclua `ALETHE_FREELLMAPI_CONFIG` como primeiro caminho de `config_paths` quando definido).
- [ ] **Step 4: Run to verify they pass** — mesmo comando → `ok`; suíte inteira → `OK`.
- [ ] **Step 5: Commit** — `git add skills/alethe/scripts/freellmapi.py tests/test_freellmapi.py && git commit -m "Detect the FreeLLMAPI app and choose a fitting free model automatically"`

---

### Task 2: `provider: "freellmapi"` no plano, patch automático e escada para o pago

**Files:**
- Modify: `skills/alethe/schemas/plan.schema.json` (`"freellmapi"` no enum de `provider`), `skills/alethe/scripts/orchestrate.py` (import de `freellmapi` do diretório do script; expansão em `validate_plan`; aplicação do patch em `run_worker` antes do aceite ~4601; escada em `run_worker_with_failover`; bloco `freellmapi` no `doctor_payload`).
- Test: `tests/test_freellmapi.py` ou um novo `tests/test_freellmapi_provider.py`.

**Interfaces:**
- Consumes: `freellmapi.detect`, `freellmapi.catalog`, `freellmapi.tokens_today`, `freellmapi.choose_model`, `freellmapi.DEFAULT_MAX_OUTPUT` (Task 1); `validate_custom`, `run_acceptance`, `run_git`, `routing.pick_provider`, `moved_worker`, `resolve_model_tier` existentes.
- Produces:
  - `FREELLM_ROLES = {"chore", "scout", "executor"}`, `FREELLM_MAX_PATHS = 3`, `FREELLM_MAX_BRIEF_TOKENS = 6000`.
  - `freellm_guard_errors(item: Mapping[str, Any], task_text: str) -> List[str]` — lista de violações do guarda-corpo (textos curtos em inglês, um por regra de Global Constraints); vazia = ok.
  - `expand_freellmapi(item: Dict[str, Any], task_text: str, env: Mapping[str, str]) -> Dict[str, Any]` — chamada por `validate_plan` para `provider == "freellmapi"`, antes de `validate_custom`. Erros do guarda-corpo, app não detectado/fechado, chave ausente ou nenhum modelo cabe → `PlanError` com a causa e a correção (`open the FreeLLMAPI app`, ou o comando `[Environment]::SetEnvironmentVariable('FREELLMAPI_API_KEY','<paste>','User')`). Sucesso → devolve o item transformado em `custom`: `command = sys.executable`, `args = [<caminho absoluto de freellmapi.py>, "--approved-context", "--input-tokens", str(estimativa), "--context-tokens", str(modelo.context), "--max-output-tokens", str(DEFAULT_MAX_OUTPUT)]`, `promptTransport: "stdin"`, `outputFormat: "json"`, `freellmModel: <model id>`, `freeProposal: True`; `trust.workerEnv` da unidade ganha `FREELLMAPI_API_KEY`; o worker recebe `FREELLMAPI_MODEL` e `FREELLMAPI_BASE_URL` do resultado da detecção pelo ambiente do processo do worker (não pelos argumentos). O `task` ganha ao final o texto fixo:

```text
Return only a unified diff that applies with `git apply` from the repository root, inside one ```diff block, changing only the listed paths. No explanations outside the block.
```
  - `extract_patch(text: str) -> Optional[str]` — conteúdo do primeiro bloco ```` ```diff ```` (sem as cercas), com `\n` final; `None` se não houver.
  - Em `run_worker`, para worker com `freeProposal`, depois do processo terminar com sucesso e **antes** do aceite: lê o resultado, `extract_patch`; sem patch → falha `invalid_output`; com patch → grava `proposal.patch` na pasta do worker, `run_git(cwd, ["apply", "--check", proposal])` e depois `run_git(cwd, ["apply", proposal])`; erro → `invalid_output` com a mensagem do git. A checagem de `allowedPaths` existente roda depois, como para qualquer worker.
  - Em `run_worker_with_failover`: worker com `freeProposal` que termina com `failureKind` em `{"invalid_output", "acceptance_failed", "rate_limited", "error", "timed_out"}` sobe **uma vez** para o nível `cheap` pago: alvo = `routing.pick_provider(candidatos builtin disponíveis e não conservados, usage, [lead], policy["providerOrder"])`; o worker novo é o item original (antes da expansão; guarde-o como `freellmOriginal`) com `provider` = alvo, `tier: "cheap"`, modelo/esforço resolvidos por `resolve_model_tier`, a mesma tarefa sem o texto fixo do diff, e com `(outcome.acceptance.tail ou o erro)` acrescentado como `Previous free attempt failed: ...`; o worktree começa limpo (novo). Entrada em `failover`: `{"from": "freellmapi", "to": alvo, "reason": "free attempt failed: <failureKind>", "at": now_iso()}`. Pasta da tentativa guardada como `workers/<id>.attempt-1-freellmapi`.
  - `doctor_payload` ganha `"freellmapi": detect(os.environ)` (sem nenhuma chave) e, quando `installed` e não `hasKey`, um item em `hints` com o comando PowerShell acima.
  - `provider: "auto"` nunca escolhe `freellmapi`.
- [ ] **Step 1: Write the failing tests:**
  - `test_guard_rejects_wide_or_unchecked_units`: sem `acceptance` → erro; 4 `allowedPaths` → erro; `role: "reviewer"` → erro; brief de 24.004 caracteres → erro; item correto → `[]`.
  - `test_expand_requires_running_app_and_key`: `detect` mockado com `running: False` → `PlanError` contendo `open the FreeLLMAPI app`; `hasKey: False` → `PlanError` contendo `SetEnvironmentVariable`; e a chave nunca aparece na mensagem.
  - `test_expand_builds_custom_worker`: `detect`/`catalog`/`tokens_today` mockados com um modelo → item com `provider == "custom"`, `args` contendo `--context-tokens` e o contexto do modelo, `freellmModel` definido, `FREELLMAPI_API_KEY` em `trust.workerEnv`, `task` terminando com o texto fixo do diff.
  - `test_extract_patch`: texto com prosa + bloco diff → só o diff; sem bloco → `None`.
  - `test_free_proposal_patch_is_applied_before_acceptance` (repositório git temporário, `build_invocation` mockado para um script falso que imprime `{"type":"result","result":"```diff\n<patch que cria hello.txt>\n```"}`; `acceptance` confere `hello.txt`) → `succeeded` e `hello.txt` no diff final.
  - `test_bad_patch_escalates_to_cheap_paid_provider`: script falso devolve texto sem diff → primeira tentativa `invalid_output`, segunda roda num provedor builtin falso com `tier == "cheap"`; `failover[0]["from"] == "freellmapi"`; pasta `workers/<id>.attempt-1-freellmapi` existe.
  - `test_doctor_reports_freellmapi_without_secrets`: com `FREELLMAPI_API_KEY="segredo-teste"` no ambiente e `detect` real apontando para config temporário → o JSON do doctor tem `freellmapi.hasKey == True` e não contém `segredo-teste`.
  - `test_auto_never_picks_freellmapi`: `provider: "auto"` com tudo pago bloqueado nunca vira `freellmapi`.
- [ ] **Step 2: Run to verify they fail.**
- [ ] **Step 3: Implement** conforme Interfaces.
- [ ] **Step 4: Run new tests and the whole suite** → `OK`.
- [ ] **Step 5: Commit** — `git add -A skills/alethe tests && git commit -m "Run mechanical units on FreeLLMAPI with automatic patch apply and paid fallback"`

---

### Task 3: Documentação e playbook

**Files:**
- Modify: `skills/alethe/references/freellmapi.md` (trocar porta 3001 pela detecção automática; `provider: "freellmapi"` no plano; guarda-corpo com os números; escolha de modelo; patch automático; escada para `cheap`; comando PowerShell da chave; `ALETHE_FREELLMAPI_CONFIG`), `skills/alethe/SKILL.md` (uma frase em "Orchestrate": unidades mecânicas com aceite podem usar `provider: "freellmapi"` de graça; planejamento, revisão e depuração nunca), `skills/alethe/references/onboarding.md` (passo 9: a FreeLLMAPI é detectada pelo `doctor`; se `hasKey` é falso, passar o comando ao usuário), `CHANGELOG.md` (entrada "32 stage 3").
- [ ] **Step 1: Write the docs** com os nomes exatos das Tasks 1–2.
- [ ] **Step 2: Run** `python -m unittest discover -s tests` → `OK`.
- [ ] **Step 3: Commit** — `git add -A skills/alethe CHANGELOG.md && git commit -m "Document FreeLLMAPI as a free provider for mechanical units"`
