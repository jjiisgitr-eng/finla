# arbdesk

Analisador do mercado de câmbio de moedas do **Path of Exile 2** (Trade API oficial): spread de
duas pernas, ciclos multi-perna, market making, histórico de drift e modo offline por replay.

Python 3.11+, **somente stdlib** (o `rich` é opcional, só para tabelas mais bonitas).

```
$ arbdesk scan --pairs divine/chaos
OPORTUNIDADES (Dawn of the Hunt)
tipo    rota          spread   unidades  custo     receita   net     roi    net/h
------  ------------  -------  --------  --------  --------  ------  -----  -----
spread  divine/chaos  +1.667%  11.00     1981.50   2013.00   +31.50  1.59%  945
```

## O que ele faz

| Comando | Função |
|---|---|
| `scan` | uma passada completa: book dos dois lados, spread executável, plano de requests |
| `watch` | o mesmo em loop, com alerta (console, beep, Telegram, webhook) e cooldown por rota |
| `cycles` | arbitragem multi-perna (3–4 moedas), simulada contra a profundidade real do book |
| `matrix` | matriz de câmbio entre todas as moedas do universo |
| `maker` | preços de compra/venda para postar ordens (market making), com edge e fila |
| `book` | ladder completo de um par + ticket + advice de maker |
| `execute` | ticket de execução do par agora (cópia para clipboard / digitação manual no Windows) |
| `doctor` | diagnostica liga, catálogo, shape do JSON, rate limit e orientação do par |
| `history` | drift de mercado a partir do SQLite local, decay de oportunidade e export CSV |
| `leagues`, `currencies` | catálogo oficial vindo da própria API (nada de id inventado) |
| `replay` | analisa um dump JSON capturado, sem rede |
| `selftest` | valida a matemática e o parser com books sintéticos |

O motor é puro: `OrderBook` → `Fill` → `Opportunity`. Nada de rede no cálculo, então tudo é
testável offline e o mesmo código roda em cima de um replay ou do mercado ao vivo.

## Aviso importante

- Leitura da **API oficial de trade** da GGG, com User-Agent identificável, limites conservadores
  e ajuste automático pelos headers `X-Rate-Limit-*`. Respeite os limites e os Termos de Uso.
- **Não existe endpoint de ordem.** A execução é sempre no cliente do jogo, por ação manual.
  O `execute --type` usa `SendInput` com uma tecla por invocação — o formato que as regras de
  macro da GGG permitem (invocação manual, função única, uma ação). Não há bot, leitura de tela,
  timer ou automação de mercado.
- Preço de book não é lucro garantido: entre o snapshot e a execução o mercado anda. O simulador
  usa profundidade e unidades inteiras, mas não prevê fila, desistência de contraparte nem patch.
- Não é conselho financeiro. Use por sua conta e risco.

## Requisitos e instalação

Requisitos: Python **3.11+** (usa `tomllib`). Sem dependências obrigatórias.

```bash
# direto do checkout (sem instalar nada)
python3 run.py --help

# ou instale o pacote (script `arbdesk` no PATH)
pip install .
pip install ".[rich]"     # opcional: tabelas coloridas
arbdesk --version
```

O projeto fica em `12312/arbdesk/` dentro do repositório; os comandos abaixo assumem esse diretório.

## Demo offline em 60 segundos

O fixture `fixtures/demo_replay.json` é um dump **sintético** (nenhum dado real de mercado) com
6 moedas e 15 pares. As chaves de busca incluem `have`/`want`, então cada par recebe exatamente os
anúncios que pediu.

```bash
python3 run.py --config fixtures/demo.toml scan --replay fixtures/demo_replay.json
python3 run.py --config fixtures/demo.toml cycles --replay fixtures/demo_replay.json --tickets 1
python3 run.py --config fixtures/demo.toml matrix --replay fixtures/demo_replay.json
```

Resultados esperados (e verificados no selftest):

- `scan`: spread `divine/chaos` de **+1.667%**, 11 unidades, custo 1981.50, receita 2013.00,
  **net +31.50**, ROI 1.59%, exit code 0;
- `cycles`: `chaos -> exalted -> divine -> chaos`, **net +30.00** (ganho teórico 4.21%, o
  realizado cai por profundidade e unidades inteiras);
- `matrix`: 6 moedas, 15 pares, todas as células preenchidas.

O fixture é gerado por `scripts/make_demo_fixture.py` (com `--now` para datas reais). Por padrão
os timestamps ficam 30 dias no futuro para o demo não expirar; o parser clampa idade negativa em 0.

## Uso ao vivo

```bash
cp config.example.toml arbdesk.toml
# edite api.user_agent com o SEU contato — a GGG exige UA identificável
python3 run.py doctor --pair divine/chaos      # confirma liga, catálogo, shape e limite
python3 run.py scan --pairs divine/chaos,exalted/chaos --ladder 5 --tickets 2
python3 run.py watch --pairs divine/chaos --interval 45
```

`api.league` vazio faz o app descobrir a liga ativa em `/data/leagues`, ignorando Standard,
Hardcore e variantes SSF/Ruthless. `--league` sobrepõe o config.

### Flags

Globais (`--config`, `--rps`, `--db`, `--user-agent`, `-v/--debug`) vêm **antes** do subcomando.
`--replay`, `--league`, `--capital`, `--min-spread` e `--min-net` são aceitos **nas duas posições**.

```bash
arbdesk --config meu.toml scan --pairs divine/chaos --capital 5000
arbdesk scan --config meu.toml --pairs divine/chaos --capital 5000   # idem (flags repetíveis)
```

## Configuração

TOML com defaults para tudo; `config.example.toml` está comentado campo a campo. Segredos ficam
em variáveis de ambiente, nunca no arquivo versionado:

| Variável | Efeito |
|---|---|
| `ARBDESK_CONFIG` | caminho do TOML quando `--config` não é passado |
| `ARBDESK_TELEGRAM_TOKEN` / `ARBDESK_TELEGRAM_CHAT_ID` | bot do Telegram |
| `ARBDESK_WEBHOOK_URL` | webhook genérico (JSON `POST`) |

Seções: `[api]` (base_url, liga, UA, rate limits, cache/replay), `[trading]` (capital, fricção,
unidades, idade máxima, maker), `[universe]` (moedas, `quote_default`, `max_pairs`),
`[alerts]`, `[storage]` e `[[pairs]]` opcionais. Com `[[pairs]]` presente, o universo é ignorado
no `scan`.

O cliente lê `X-Rate-Limit-*` e **desacelera** até 90% do limite anunciado; nunca acelera acima
do configurado. Em 429 ele respeita `Retry-After`/`Reset` e tenta de novo.

## Formato do replay

Fixture = objeto JSON. Duas formas de entrada são aceitas: o JSON cru da resposta, ou
`{"status": N, "body": <json|string>}`.

```json
{
  "responses": {
    "GET data/leagues": {"result": [{"id": "Dawn of the Hunt", "realm": "poe2"}]},
    "GET data/static": {"result": [{"id": "Currency", "label": "Currency", "entries": []}]},
    "POST exchange/Dawn%20of%20the%20Hunt have=chaos want=divine": {"result": ["id1", "id2"]},
    "GET fetch/id1,id2": {"result": [ /* listings crus */ ]}
  }
}
```

A chave `POST exchange/<liga> have=<paga> want=<recebida>` isola cada par/lado. Sem ela, o
cliente cai nas chaves genéricas antigas (`POST exchange/<liga>`, prefixos) — fixtures antigos
continuam funcionando, mas vários pares no mesmo fixture **precisam** da chave por corpo.

## Alertas

`scan`/`watch` disparam para os canais configurados quando `net >= alerts.min_net_quote` e a rota
não está em cooldown (`alerts.cooldown_s`). O cooldown é persistido no SQLite (tabela `alerts`),
então reiniciar o processo não re-alerta a mesma rota. Sem canal configurado nada é gravado — não
existe “alerta fantasma” suprimir o próximo disparo real.

## Histórico e CSV

Cada rodada grava `runs`, níveis de book e oportunidades no SQLite (`storage.db_path`).
`history` mostra spread mín/mediana/p90/máx, net máximo, hit rate e última vez que o par apareceu;
`--decay` mostra quantas oportunidades sobreviveram ao snapshot seguinte; `--export` grava
`out/levels.csv` e `out/opportunities.csv`. `storage.keep_days` controla a retenção.

## Códigos de saída

| Código | Significado |
|---|---|
| 0 | ok |
| 2 | parcial: algum par falhou / aviso de catálogo, mas houve resultado |
| 3 | config inválida (TOML, par `base/quote`, capital etc.) |
| 4 | rede/API (403, 404, timeout, fixture de replay ausente) |
| 5 | selftest falhou |

## Arquitetura

| Módulo | Responsabilidade |
|---|---|
| `http.py` | cliente do Trade API: token bucket, retry/backoff, 429, replay, dump cru |
| `catalog.py` | ligas e ids de moeda de `/data/leagues` e `/data/static`, cache em disco |
| `listings.py` | normalização dos shapes de listing; orientação e rejeição explícita |
| `book.py` | book de dois lados, níveis agregados, `fill` com VWAP e profundidade |
| `profit.py` | spread, ciclos (enumeração + simulação), maker, ranking — funções puras |
| `scan.py` | orquestração liga → catálogo → buscas → books → snapshot |
| `history.py` | SQLite: runs, níveis, oportunidades, alertas, stats/decay/CSV |
| `alerts.py` | console/beep/Telegram/webhook com cooldown |
| `execute.py` | ticket, clipboard e digitação manual (Windows) |
| `render.py` | tabelas ASCII (ou `rich`) e JSON |
| `cli.py` | argparse, saída, exit codes |
| `selftest.py` | 23 verificações offline de matemática, parser, replay, alertas e config |

## Testes

```bash
python3 run.py selftest --verbose     # 23/23
python3 -m unittest discover -s tests # mesma suíte via unittest (ou pytest -q)
```

## Limitações

- A API só devolve um lado por busca; cada par custa 2 buscas + 2 fetches (mais batches).
- `max_listings_per_side` trunca **antes** do filtro de online/idade (a API ordena por preço).
- Ciclos usam o melhor preço de cada aresta para decidir o que simular; a simulação usa o book
  inteiro, mas não modela fila de execução nem execução parcial entre pernas.
- `execute --type` só existe no Windows; nos outros sistemas use `--clipboard`.
- PoE1 funciona trocando `api.base_url` para `https://www.pathofexile.com/api/trade`; os ids de
  moeda e o parser são os mesmos, mas o catálogo pode variar por liga.

Licença: sem arquivo de licença no repositório; combine com o autor antes de redistribuir.