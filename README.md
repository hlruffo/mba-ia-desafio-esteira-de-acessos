# Esteira de acessos Nimbus

API FastAPI que interpreta pedidos de admissão e desligamento, valida dados no diretório via MCP e aplica em código a política de acessos. As rotas estão em `app/main.py` e escutam em `http://localhost:8000`.

## Arquitetura

- `app/agente.py` declara um agente Google ADK (`Agent` e `Runner`) para extração estruturada, com `GEMINI_MODEL` configurável. Sem `GOOGLE_API_KEY`, usa o parser determinístico local; em ambos os caminhos o modelo não escolhe acessos.
- `app/mcp_client.py` conecta ao endpoint MCP streamable HTTP (`MCP_URL`), lista as ferramentas com `tools/list` e valida dados com `tools/call`. A API não abre nem consulta `dados/diretorio.json`.
- `app/main.py` contém as quatro rotas do contrato, validação, pendências de RH/gestor, cálculo da política, paralelismo e desligamento. A política é carregada de `dados/politica.json`; `todos`, `por_time` e `por_nivel` são somados em código e `sensiveis` separa recursos sujeitos à aprovação.
- `app/sistemas.py` contém adaptadores assíncronos `httpx` aos quatro sistemas. Cada recurso é consultado antes da escrita, as chamadas são protegidas por locks locais e tentativas repetem falhas transitórias. Chat usa chave `Idempotency-Key` derivada do recurso; nuvem consulta novamente após resposta ambígua antes de tentar qualquer repetição.
- `app/store.py` persiste pedidos, estado de pendências, acessos e trilha em SQLite (`var/esteira.sqlite3` por padrão). Respostas já consumidas retornam `409`.

## Garantias

- **A política decide os acessos:** `_resources` em `app/main.py` combina apenas os três blocos aplicáveis e divide acessos sensíveis conforme `sensiveis`.
- **Aprovação antes de sensíveis:** `_continue` cria primeiro os acessos comuns e mantém a pendência do gestor no SQLite. Uma recusa conclui sem os recursos sensíveis; uma aprovação retoma o provisionamento.
- **Reconciliação/idempotência:** `criar` em `app/sistemas.py` consulta o estado antes de escrever e depois de resposta ambígua. Para nuvem, um `504` seguido de estado presente é sucesso confirmado e não gera segunda atribuição. `remover` repete a reconciliação até não encontrar o recurso.
- **Paralelismo:** `_provision` usa `asyncio.gather` para os recursos do pedido; a junção só retorna depois de todos os resultados.
- **Desligamento:** `_continue` enumera e consulta recursos possíveis de todos os blocos da política, removendo apenas os vinculados ao e-mail consultado pelo MCP.
- **Auditoria:** `sistemas.auditar` registra cada chamada HTTP, enquanto `store.trilhar` registra extração, validações, perguntas/respostas, decisão do gestor e resultado de cada recurso. `GET /pedidos/{id}/trilha` lê a ordem persistida.
- **Diretório:** toda consulta passa por `app/mcp_client.py`; o servidor MCP registra as consultas em `var/diretorio-consultas.log`.

## Como rodar

Requisitos: Python 3.12+ e `uv`.

```sh
uv sync
cp .env.example .env
# Opcional: configure GOOGLE_API_KEY e GEMINI_MODEL em .env para habilitar a extração Gemini.
uv run nimbus-sistemas
uv run nimbus-diretorio
uv run esteira-api
```

A API fica em `http://localhost:8000`. `./scripts/entrypoint.sh` também inicia a API. Os dois serviços simulados devem estar ativos antes de abrir pedidos. Para validar um cenário manualmente:

```sh
curl -sS -X POST http://localhost:8000/pedidos \
  -H 'content-type: application/json' \
  -d '{"texto":"Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'
```

As rotas implementadas são `POST /pedidos`, `POST /pedidos/{id}/respostas`, `GET /pedidos/{id}` e `GET /pedidos/{id}/trilha`. Os estados são `aguardando_resposta`, `concluido` e `falhou`. O exemplo `.env.example` não contém segredo; `.env` está ignorado pelo Git.

## Verificações locais

```sh
uv run pytest
uv run python -m compileall -q app
```

O verificador fornecido pelo repositório pode checar o estado final, por exemplo `uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno`.
