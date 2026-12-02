# Alethe v32: cota viva, rota por família e folga, passagem de bastão e FreeLLMAPI

Data: 2026-12-02. Fork: `ViniRodrigu/alethe-vns-countri` (base: v31, commit `a346a0c`).

## Intenção

A alethe é a skill de orquestração que reparte o trabalho de uma sessão mestre entre várias IAs
para que o usuário **nunca fique sem token** e gaste o mínimo. Na instalação ela varre o PC, monta
playbooks e três perfis (economia, base, agressivo). Em toda tarefa, o mestre planeja com o
superpowers, a alethe mostra quem faz cada unidade e acompanha a cota de todas as IAs, trocando de IA
antes de esgotar. Tudo precisa ser genérico: nada fixo de uma máquina, projeto ou usuário.

A v31 já faz grande parte disso. A v32 fecha as lacunas encontradas no diagnóstico de 2026-12-02:

1. A cota só é relida sozinha para o Codex; Claude e Antigravity ficam horas ou dias velhos (o
   `doctor` mostrou leituras de 12 h e 4 dias).
2. O failover segue uma ordem fixa (`roleProviders` + `providerOrder`), não a IA com mais folga.
3. Quando uma IA esgota no meio de uma unidade isolada (worktree), o parcial fica guardado em
   `attempt-N-*` e a próxima IA recomeça do zero (só unidades não isoladas recebem "continue do
   diff", `orchestrate.py` ~4251).
4. O mapa `roles` vem vazio; nada garante "o mais forte é mestre e revisor".
5. O setup não detecta chaves de API nem a FreeLLMAPI; a FreeLLMAPI não é provedor, exige
   `FREELLMAPI_MODEL` fixo e a doc cita a porta 3001 (o app desktop usa a porta do seu
   `config.json`, por exemplo 31415).
6. Atritos: acentos quebrados na saída JSON no Windows (cp1252); `doctor` usa a pasta de onde é
   chamado como escopo do modo.

## Metas

- **G1 Cota viva:** antes de montar o plano de uma tarefa e antes de cada onda, reler a cota de toda
  IA cuja leitura tenha mais de 15 min, sem pedir nada ao usuário.
- **G2 Rota por família e folga:** uma unidade vai primeiro para a família do mestre no nível que
  precisa, enquanto essa família estiver abaixo do `criticalThreshold` do perfil ativo; acima disso,
  para a IA com **mais folga** no mesmo nível. Empate de folga: família do mestre, depois
  `providerOrder`.
- **G3 Passagem de bastão:** IA que para no limite no meio de uma unidade (isolada ou não) entrega o
  parcial à próxima, que continua. Se o resultado continuado falhar no aceite, a unidade recomeça
  limpa uma única vez.
- **G4 Revisor forte e diverso:** papel `reviewer` = modelo mais forte entre as IAs com folga,
  preferindo família diferente da que construiu.
- **G5 FreeLLMAPI como provedor do nível `free`:** detectada pelo app, modelo escolhido por
  inteligência + contexto + cota do dia, com guarda-corpo para tarefas estreitas.
- **G6 Setup completo:** detecta CLIs, chaves de API (por nome de variável, nunca o valor), a
  FreeLLMAPI, preenche `roles` automaticamente e mostra o plano com a cota de cada IA.
- **G7 "Mensal":** usar `quota.planEnds` (renovação da assinatura) para gastar forte quando sobra
  cota perto da renovação, e um teto em dólar por mês para provedores cobrados por API.

## Não metas

- Reescrever o `orchestrate.py` ou mudar a interface de linha de comando existente.
- Instalar, iniciar ou reconfigurar a FreeLLMAPI ou qualquer roteador.
- Ler segredos de outros programas (o cofre criptografado da FreeLLMAPI fica intocado).
- Mandar para a FreeLLMAPI planejamento, revisão, depuração ou integração entre arquivos.
- Novas dependências: continua Python 3.9+ só com biblioteca padrão.

## Anti-metas (falha mesmo funcionando)

- Gastar mais token do mestre do que a v31 para tomar a mesma decisão.
- A sonda de cota do Claude virar um gasto perceptível (mais de uma chamada Haiku mínima a cada
  15 min de uso ativo).
- Uma unidade continuada aceita sem passar no comando de aceite.
- Qualquer chave de API aparecer em plano, log, handoff, argumento de comando ou arquivo da alethe.
- Qualquer coisa chumbada da máquina do autor (caminhos, portas, nomes de projeto).

## Restrições

- Instalação sempre pelo marketplace do fork; versão do plugin sobe para 32.0.0.
- Windows é alvo de primeira classe (Git Bash e PowerShell; comando de aceite passa por `cmd`).
- Suíte atual: 239 testes `unittest` passando (`python -m unittest discover -s tests`); a v32 não
  pode quebrar nenhum e cada módulo novo traz testes próprios com CLIs falsas (padrão `tests/fake_*`).
- O modo automático do Claude Code pode bloquear escrita de permissões para outras IAs: nesses
  casos a alethe imprime o comando para o usuário rodar.

## Abordagens consideradas

| Abordagem | Troca | Decisão |
| --- | --- | --- |
| A. Tudo dentro do `orchestrate.py` (7.638 linhas) | Fiel ao estilo do upstream; difícil de revisar e de distribuir entre IAs (todas no mesmo arquivo) | Descartada |
| **B. Módulos novos ao lado do `orchestrate.py`, entregues em etapas** | Testável por módulo e paralelizável entre IAs; afasta um pouco do formato do upstream (há precedente: `freellmapi.py`, `hook.py`, `diagram.py`) | **Escolhida pelo usuário** |
| C. Reescrita | Custo e risco altos sem ganho para o usuário | Descartada |

## Decisões do usuário (como foram tomadas)

- Passagem de bastão: **continuar do parcial**; recomeçar só se o continuado falhar no aceite.
- Chave da FreeLLMAPI: **variável de ambiente `FREELLMAPI_API_KEY`**; o setup passa o comando
  PowerShell para gravá-la. Do banco do app só se leem cota e modelos (não secretos).
- Rota: **mesma família primeiro enquanto houver folga**; sem folga, a IA com mais folga.
- Revisor/hierarquia: mestre = sessão onde o usuário conversa; planeja com superpowers
  (`brainstorming` → `writing-plans`); revisor = mais forte com folga, de preferência outra família.
- Construção: **abordagem B, em quatro etapas** (abaixo).

## Desenho

### Módulos

Todos em `skills/alethe/scripts/`, importados pelo `orchestrate.py` via `sys.path` do próprio
diretório (como `freellmapi.py` já é invocado). Cada um exporta funções puras testáveis; efeitos
colaterais (subprocess, rede, disco) ficam em funções finas injetáveis nos testes.

#### `quota.py` (etapa 1)

- `refresh_stale(policy_path, max_age_min=15, now=None) -> dict`: para cada provedor instalado cuja
  leitura tenha `ageMinutes > max_age_min` (ou ausente), chama a sonda dele e grava com
  `save_usage`. Sondas:
  - Codex: `codex_quota()` existente (arquivos de sessão).
  - Claude: `probe_claude_quota()` existente (uma chamada Haiku mínima). Limitada a uma por
    `max_age_min`, registrada em `alethe-usage.json` (`lastProbeAt`) para não repetir em paralelo.
  - Antigravity: `probe_agy_quota()` existente.
  - FreeLLMAPI: `freellm_quota()` novo, leitura **somente leitura** do banco do app (ver abaixo).
  - Falha de uma sonda não derruba as outras; o provedor fica `stale` com `probeError`.
- `headroom(reading, threshold) -> float`: folga em pontos percentuais = `threshold - max(used%
  das janelas principais)`; janelas resetadas contam 0%. Provedor sem leitura: `None` (desconhecido).
- `monthly(provider, prices, usage)`: para provedores `billing: api`, soma o custo estimado do mês a
  partir dos relatórios de runs; compara com `budget.monthlyUsd.<provider>` (novo, opcional).
- `MAIN_QUOTA_WINDOWS` passa a aceitar `month` quando um provedor o expõe (FreeLLMAPI tem cota
  mensal por chave/modelo).
- Chamado por: `plan`/`validate`/`run` (antes de rotear) e pelo início de cada onda em `run`.
  O `doctor` ganha `--refresh` (padrão ligado; `--no-refresh` para diagnóstico rápido).

#### `routing.py` (etapa 1)

- `lead_family()`: família do mestre. Detecta pelo ambiente da sessão (`CLAUDECODE`/`CLAUDE_CODE_*`
  → claude, `CODEX_*` → codex, variáveis do Antigravity → agy), com override
  `policy.leadProvider`. Sem detecção: primeiro de `providerOrder`.
- `pick_provider(unit, usage, policy, settings) -> (provider, reason)`, usado quando
  `provider: auto` e também por `failover_target`:
  1. Candidatos: instalados, logados, capazes do modo (read-only/write), não em
     `conserveProviders`, sem limite recente da ferramenta exigida, e com o nível pedido definido
     em `tiers`. Nível `free` só admite `freellmapi` (ver etapa 3).
  2. Se a família do mestre é candidata e tem `headroom > 0`: escolhe ela.
  3. Senão: maior `headroom`; empate (diferença < 5 pontos) → família do mestre, depois ordem em
     `roles[<papel>]`, depois `providerOrder`.
  4. Todos sem folga mas algum desconhecido: desconhecido (mesma regra da v31 para não parar).
  5. Todos bloqueados (`stopAt`): aplica `quota.onBothCritical` (padrão `ask`).
  - `reason` é texto curto em português/inglês conforme a língua das regras ("família do mestre
    com folga 48 pts", "Claude 82% > 80%; Codex com mais folga").
- `failover_target` da v31 passa a delegar para `pick_provider` excluindo os já tentados.
- `reviewer_for(builder_provider, usage, settings)`: nível `strong`, prefere família diferente da
  construtora com folga; senão a mais forte com folga.
- `auto_roles(inventory)`: gera `roles` para o setup a partir do que foi detectado: `planner` e
  `reviewer` = provedores com nível `strong` (assinatura primeiro), `builder` = todos com `standard`,
  `scout` = `cheap` + `free`, `chore` = `free` + `cheap`. O usuário pode editar.

#### `handoff.py` (etapa 2)

- `capture(worker_dir, checkout) -> dict`: ao detectar `rate_limited` (ou `quota_low` no meio),
  grava `handoff.json` com: `git diff` (binário excluído, limitado a 200 KB; acima disso, só
  `--stat` + lista de arquivos), arquivos tocados, última mensagem do worker (até 4 KB), passos já
  marcados como feitos se o worker reportou, e o brief original.
- Unidade isolada: o worktree da tentativa anterior é **reaproveitado** pela próxima IA (em vez de
  um novo vazio): o `attempt-N-*` guarda só logs; o checkout continua com as edições.
- `continuation_brief(task, handoff) -> str`: brief original + bloco "Trabalho anterior (de
  <provider>, parou no limite de uso)": resumo, diff/stat, e "Leia `git status` e `git diff`,
  continue do ponto em que parou, não refaça o que já está correto".
- Depois da tentativa continuada: roda o aceite. Falhou → `git reset --hard` + `git clean -fd` no
  worktree (só no worktree isolado da unidade, nunca no checkout do usuário) e um recomeço limpo na
  mesma IA nova, com a saída do aceite no brief. Falhou de novo → escada normal da v31.
- Unidade não isolada: mantém o comportamento da v31 (continuar do diff) mais o mesmo
  `handoff.json` para o relatório.
- Relatório (`report`) mostra a cadeia: "codex (parou 62%) → claude/sonnet (continuou, aceite ok)".

#### `freellmapi.py` ampliado (etapa 3)

- `detect() -> dict`: procura o `config.json` do app desktop em locais padrão por SO
  (`%APPDATA%\FreeLLMAPI\config.json`; `~/Library/Application Support/FreeLLMAPI/config.json`;
  `~/.config/FreeLLMAPI/config.json`), lê `port`; ou usa `FREELLMAPI_BASE_URL` se definido (vence).
  Testa `GET /v1/models` (401 = no ar e pede chave; 200 = no ar). Informa `installed`, `running`,
  `baseUrl`, `hasKey` (só se `FREELLMAPI_API_KEY` existe, nunca o valor).
- `catalog(db_path) -> list`: leitura **somente leitura** (`mode=ro`) da tabela `models` do banco do
  app quando acessível: `model_id`, `platform`, `intelligence_rank`, `context_window`,
  `rpd_limit`, `tpd_limit`, `enabled`, `supports_tools`. Sem banco (instância remota), cai para
  `GET /v1/models?available=true` com a chave.
- `freellm_quota(db_path)`: uso do dia/mês por modelo (`rate_limit_usage`,
  `model_monthly_usage`, `provider_quota_state`) → janelas `day`/`month` agregadas.
  Esquema do banco é do app e pode mudar: toda consulta é defensiva (coluna ausente → ignora e
  marca `catalogPartial`).
- `choose_model(input_tokens, output_cap, catalog, usage)`: modelos habilitados cujo
  `context_window >= 2 × (input_tokens + output_cap)` e com cota diária restante; ordena por
  `intelligence_rank` (melhor primeiro) e depois menor uso do dia. `FREELLMAPI_MODEL`, se
  definido, vence.
- Provedor novo `freellmapi` em `BUILTIN_PROVIDERS` com capacidades `{readOnly: false, write:
  proposal-only}`: continua o fluxo de proposta da v31 (devolve proposta, a alethe aplica no
  worktree e roda o aceite).
- **Guarda-corpo** (validação do plano; violação = unidade recusada para `free` e roteada para
  `cheap`): papel em `{chore, scout}` ou `kind: mechanical`; `acceptance` obrigatório;
  `allowedPaths` com no máximo 3 arquivos; brief com no máximo 6.000 tokens estimados (≈ 4
  caracteres/token) e uma lista explícita de mudanças; sem pedido de decisão/desenho.
- Escada: proposta falhou no aceite ou veio inválida → mesma unidade sobe para `cheap` pago (via
  `pick_provider`) com o mesmo brief + saída do aceite.
- Docs: `references/freellmapi.md` troca a porta 3001 pela detecção e explica o comando
  PowerShell para gravar a chave:
  `[Environment]::SetEnvironmentVariable('FREELLMAPI_API_KEY','<cole aqui>','User')`.

#### Setup, plano visível e atritos (etapa 4)

- Inventário (`onboarding.md` + `doctor`): além das CLIs, lista variáveis de ambiente conhecidas
  por **nome** (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`/`GOOGLE_API_KEY`,
  `OPENROUTER_API_KEY`, `FREELLMAPI_API_KEY`) e a FreeLLMAPI via `detect()`. Chave presente sem
  CLI correspondente vai para as notas ("chave X encontrada; nenhum worker a usa ainda"), não para
  `providers` (a v32 não cria adaptador de API direto).
- Setup grava `roles` com `auto_roles()` no playbook do usuário e o nível `free` em `tiers` quando a
  FreeLLMAPI está no ar com chave.
- Comando novo `orchestrate.py plan-view --plan <arquivo>` (ou bloco no `dry-run`): imprime em
  Markdown o playbook, a tabela unidade | IA | modelo | esforço | motivo, e uma linha de cota por IA
  ("Codex 5h 12% · semana 86% (renova qui 08:28)"). O mestre cola isso no início da tarefa e de novo
  quando o plano muda (failover, retry).
- `SKILL.md`: passo explícito "com superpowers presente, planeje com `brainstorming` →
  `writing-plans`; converta cada tarefa do plano numa unidade (nível, aceite, caminhos)".
- Atritos: `sys.stdout.reconfigure(encoding="utf-8")` (e `ensure_ascii=False` já usado) no início
  do `main`; `doctor` usa como escopo a pasta do projeto (`--cwd`, padrão a raiz git do diretório
  atual) e não a pasta de scripts.
- `quota.planEnds` (já aceito no YAML) passa a ser perguntado no setup por assinatura (dia de
  renovação) e usado por `whenSpare: spend-strong`.

### Etapas e aceite

| Etapa | Entrega | Aceite |
| --- | --- | --- |
| 1 | `quota.py`, `routing.py`, ligação em plan/run/doctor | testes novos de rota (família com folga, família acima do limite → maior folga, empate, desconhecido, tudo bloqueado), de `refresh_stale` com sondas falsas; suíte inteira verde |
| 2 | `handoff.py` e reaproveitamento do worktree | teste com CLI falsa que edita 1 arquivo e sai com "usage limit"; a segunda CLI vê o diff e completa; aceite verde; caso de aceite vermelho → recomeço limpo |
| 3 | FreeLLMAPI como provedor `free` | testes com servidor HTTP falso local e banco SQLite fixture; guarda-corpo recusa unidade larga; escada para `cheap` |
| 4 | Setup, `plan-view`, SKILL.md, atritos | `doctor` mostra FreeLLMAPI e chaves por nome; `plan-view` gera a tabela; saída com acentos correta no Windows |

Cada etapa: branch própria a partir da anterior, PR no fork, CHANGELOG, versão 32.0.0 na última
(32.0.0-pre.N nas intermediárias, se o marketplace aceitar; senão só a última sobe versão).

## Esclarecimentos da revisão (decisões do autor do desenho, corrigíveis)

1. **Força entre famílias:** o nível (`free` < `cheap` < `standard` < `strong`) é a régua comum: a
   tabela `tiers` diz qual modelo cada família usa em cada nível. Para escolher o "mais forte" entre
   duas famílias no mesmo nível (revisor, `auto_roles`), usa-se o rank relativo `low/mid/high` do
   comando `models` (`prices.json`/`alethe-prices.json`); empate → `providerOrder`.
2. **Precedência:** `roles[<papel>]` escrito pelo usuário vence a regra da família (configuração
   explícita do usuário vence o automático). A regra "família do mestre primeiro" vale para unidades
   `provider: auto` cujo papel não tem lista própria em `roles`. O `auto_roles` do setup gera listas
   que já começam pela família do mestre, então o efeito padrão é o mesmo. `passive.prefer` passa a
   ser só desempate depois da folga. Consequência aceita: com o Claude como mestre abaixo do limite,
   o volume barato vai para o Haiku até o Claude chegar ao `criticalThreshold`.
3. **Folga negativa:** provedores acima do `criticalThreshold` têm folga negativa e ainda podem
   ser escolhidos (menos negativa primeiro) quando ninguém tem folga positiva. Provedor com alguma
   janela principal `>= stopAt` sai da lista. "Tudo bloqueado" = todos os candidatos `>= stopAt`
   (e nenhum desconhecido) → `quota.onBothCritical`.
4. **Sonda do Claude:** trava por arquivo (`alethe-usage.probe.lock`, criação exclusiva com
   `os.open(O_CREAT|O_EXCL)`, expira em 5 min) mais `lastProbeAt` gravado com escrita atômica já
   existente; processos paralelos que não pegam a trava usam a leitura atual. Erro de sonda →
   provedor `stale` com `probeError`, e a rota segue (desconhecido).
5. **Worktree na passagem de bastão:** as tentativas são **sequenciais** no mesmo worktree da
   unidade. O diff final e a aplicação de volta são calculados contra o commit base original da
   unidade (o mesmo que a v31 usa para criar o worktree). O recomeço limpo faz `reset --hard` para
   esse commit base e `clean -fd` só dentro do worktree isolado.
6. **Gatilho:** a passagem de bastão dispara só em `rate_limited` e `quota_low`. Timeout, crash e
   outras falhas seguem a escada da v31 (retry com a saída da verificação, depois outro provedor).
   O teste usa CLI falsa, mas a detecção real já é a regex `rate_limited` da v31 (429, "usage
   limit", "quota", "hit your limit") mais o `rate_limit_event` do Claude.
7. **Teto mensal em dólar:** entra na etapa 1 (`quota.py`). Provedor com `billing: api` e teto
   `budget.monthlyUsd.<provider>` atingido é tratado como bloqueado na rota. Custo vem dos
   relatórios de run × `alethe-prices.json`. Sem `billing` salvo, o provedor é tratado como
   assinatura (sem teto em dólar).
8. **Fluxo de proposta:** já existe na v31 (`freellmapi.py` como adaptador `custom` que devolve
   proposta no formato de resultado de CLI custom; `references/freellmapi.md`). A etapa 3 o promove a
   provedor nomeado sem mudar o formato. "Sem pedido de decisão/desenho" é checado pelo papel/`kind`
   da unidade, não por análise do texto.
9. **Repositório:** `D:\alethe` é um clone do fork com `origin` apontando para ele; branch de
   trabalho `v32-design`.
10. **Nível `free`:** a etapa 3 já acrescenta `tiers.free.freellmapi` ao `playbooks.yaml` padrão
    (modelo vazio = escolha automática); a etapa 4 só o preenche no setup do usuário.

## Decisão adicional do usuário (2026-12-02, durante a etapa 1)

**Nível forte não executa; revisa.** Uma unidade de escrita só roda no nível `strong` quando é
revisão (`role: reviewer`), correção depois de falhar no aceite (`role: fixer` ou uma retentativa
da escada), ou quando o usuário pede explicitamente (`tier: strong` com `why` citando o pedido do
usuário, ou `--allow-strong`). Nos outros casos, `validate`/`dry-run` rebaixam a unidade para
`standard` e registram em `routingNote` "strong reserved for review and fixes; ran on standard".
Workers continuam proibidos de abrir orquestrações (trava contra cascata de custo): quem delega é
o mestre. Entra na etapa 4 (validação + SKILL.md), com teste.

## Deixado para quem construir

- Nomes internos de funções auxiliares e a divisão fina entre `quota.py` e `routing.py`.
- Formato exato do `handoff.json` além dos campos listados.
- Como detectar a família do mestre em ambientes além dos três citados (cair no `providerOrder`).
- Texto das mensagens e traduções.
