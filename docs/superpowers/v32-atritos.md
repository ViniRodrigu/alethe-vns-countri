# Atritos encontrados usando a alethe (v31) para construir a v32

Registrados em 2026-12-02 durante a etapa 1. Todos genéricos (qualquer usuário, qualquer projeto).

| # | Atrito | Efeito | Proposta | Etapa | Status |
|---|---|---|---|---|---|
| 1 | No Windows, `run --detach` falha às vezes em `git rev-parse --show-toplevel` com stderr vazio (~0,2 s); 2 de 5 ondas. `run` em primeiro plano nunca falhou. | Unidade perdida sem retry; diagnóstico difícil | `run_git` incluir o código de saída na mensagem; tentar de novo uma vez quando stderr vier vazio; no Windows, lançar o processo destacado com `CREATE_NEW_PROCESS_GROUP \| DETACHED_PROCESS` e sem console herdado | 4 | Tarefa 4: mensagem com código e uma repetição; processo destacado no Windows não entrou |
| 2 | Workers Codex leem os planos com `Get-Content` sem `-Encoding UTF8`: texto em português chega como "famÃ­lia" | Brief degradado em qualquer idioma com acentos | O contrato do worker diz como ler UTF-8 no Windows; a alethe define `PYTHONUTF8=1` e `LC_ALL`/`chcp 65001` no ambiente do worker | 4 | Tarefa 4: `PYTHONUTF8` e `PYTHONIOENCODING` e a linha no contrato; `chcp` não entrou |
| 3 | O sandbox do Codex não executa `python` ("Python 3 unavailable") | O worker não roda os próprios testes; só o aceite do runner verifica | `doctor` testar se o worker consegue rodar o comando de aceite; documentar a liberação no sandbox ou marcar o aceite como única verificação | 4 | Tarefa 6: documentado em `operations.md` (o aceite é a verificação); o teste do sandbox no `doctor` não entrou |
| 4 | `wait --timeout` aceita no máximo 540 s, mas o `--help` não diz | Esperas falham com erro | Mostrar o limite no `--help` ou aceitar valores maiores em laço | 4 | Tarefa 4: laço até o total pedido |
| 5 | `wait` não aceita `--run-dir` (só posicional), embora `run` imprima `runDir` | Erro na primeira tentativa | Aceitar `--run-dir` como sinônimo | 4 | Tarefa 4: `--run-dir` aceito |
| 6 | `new --title` não existe e o erro não sugere a forma certa | Atrito na criação | Aceitar `--title` ou sugerir a sintaxe | 4 | Tarefa 4: `--title` aceito |
| 7 | O mestre pôs uma unidade de execução no nível forte (gpt-6-astra high) | Gasto desnecessário | Regra "forte só revisa" (decisão do usuário, no desenho) | 4 | Tarefa 1: forte só para revisor, corretor ou pedido do usuário |
| 8 | Saída do `doctor` com acentos quebrados (cp1252) | Leitura ruim | `sys.stdout.reconfigure(encoding="utf-8")` | 4 | Tarefa 3: stdout e stderr em UTF-8 |
