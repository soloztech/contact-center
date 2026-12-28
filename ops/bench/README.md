# Ensaios isolados do Contact Center

Use uma instalação descartável por série, sem saída de rede, sem cron, sem
credenciais reais e com banco e filestore vazios para cada ensaio. Estes
roteiros fazem commits. Ao encerrar, remova bancos, volumes, perfis de
navegador, certificados e logs. Nunca execute os roteiros nas bases de uso.

Instale núcleo, interface, WAHA, gestor, CRM, Vendas e Faturamento com as
dependências. Use processamento direto. Para medir sem diagnóstico, deixe
`contact_center_debug` desinstalado. A comparação separada de perfis em
`erp.py` exige também OCA e executor.

## Busca em escala

Use `panel_scale.py` no shell das bases isoladas `cc_scale_small` e
`cc_scale_large`. O roteiro gera 10 mil e 100 mil canais, respectivamente.
Execute o mesmo roteiro nas condições em comparação, sobre a mesma base
por série e tamanho. Compare o hash de cada resposta antes de comparar
tempos. Teste lista, busca ampla, busca específica e busca sem resultados.
A base menor inclui leitor restrito e quatro leitores simultâneos.

## Não lidas e concorrência

Em shell isolado com os módulos já instalados e nenhuma caixa, use
`cc_test_unread` e execute `unread.py`. Há uma
gravação concorrente de nota e mensagem, quatro leitores, duas empresas e
10.001 conversas. Cada leitor confronta as páginas e o contador com os
IDs esperados. A consulta a `pg_stat_database` mede a variação de arquivos
temporários nessa base. Ao fim, uma revogação concorrente
deve impedir a mudança de prioridade. Em ambos os conflitos forçados o
PostgreSQL pode registrar erro de serialização. Confira os marcadores
`CC_RACE`, `CC_SCOPE`, `CC_TIMES`, `CC_REVOCATION_OK`
e `CC_UNREAD_OK` e descarte a base.

## T14 · recibos diretos

Em `cc_bench_ack`, use `ack.py` no shell sem HTTP com o gerador montado
em `/cc/ops/bench`. Confira `CC_ACK_OK`. São 100 recibos de
avanço e a repetição dos mesmos IDs por condição após cinco aquecimentos,
sem diagnóstico. Se estiver instalado, o ensaio mede também os modos
Erros e Completo. As medidas de tempo incluem as operações
após o commit. O contador SQL só cobre o cursor principal.

## T14 · carga concorrente e exibição

1. Monte a árvore da série em `/cc` para leitura. No host, use uma pasta
   temporária com o clone em `16` ou `18`. Configure o Odoo com filtro exato
   para `cc_bench_erp`, HTTP em 8164, WebSocket em 8165, dois workers,
   `--proxy-mode` e zero threads de cron. Compartilhe rede local, filestore
   e banco entre o servidor e o processo de carga. Para medir CPU, mantenha
   as cotas dos dois processos separadas.
2. Use um certificado temporário válido para `proxy` e `lab.invalid`.
   Coloque chave e certificado em `/tmp/lab/server.key` e `/tmp/lab/server.pem`.
   No host, salve o IP do proxy em `ipproxy` e o SHA-256 da chave pública
   em DER SPKI, codificado em base64, em `pin`. Use um navegador temporário
   sem acesso a outros sites.
3. Em ambos os processos, mapeie `lab.invalid` para loopback, defina
   `REQUESTS_CA_BUNDLE=/tmp/lab/server.pem`, `CC_PROXY=https://proxy`
   e as variáveis da rota fictícia. O sufixo é `AB31` repetido oito vezes.
   Use os prefixos `CC_WAHA_URL_` com `https://lab.invalid:9443`,
   `CC_WAHA_HMAC_` e `CC_WAHA_API_KEY_` com valores gerados só para o teste.
4. No proxy TLS de laboratório, use 8032 para a série 16 e 8132 para a 18.
   Preserve Host e o protocolo. Encaminhe `/websocket` com Upgrade para
   a porta 8165 e o restante para 8164. Restrinja o webhook a POSTs do
   gerador, com cinco simultâneos e 32/s por série, burst 124 e delay 2.
5. Compartilhe uma senha efêmera `CC_OBSERVER` só entre o gerador e
   o observador. Inicie `odoo shell --no-http` para o banco com a entrada
   de `traffic.py` e a saída no host em `traffic16.out` ou `traffic18.out`.
   Quando aparecer `CC_READY`, leia o número da ação. Exemplo para o 16,
   na pasta temporária com Playwright e Chromium instalados.

```sh
action=$(awk '/^CC_READY /{print $2}' traffic16.out)
python3 16/ops/bench/screen.py 16 "$action" >screen16.out
grep '^CC_FINISHED' traffic16.out
python3 16/ops/bench/stats.py 16
```

O observador cria `16/ready.flag` ou `18/ready.flag` no clone. Remova o
arquivo após o término. Uma nova rodada requer uma base nova. O P95 usa
as amostras individuais. A ordem dos tempos comerciais é cliente, cotação,
fatura e ciclo completo. A coluna de sobreposição conta os ciclos iniciados
até a última resposta do lote. Compare também as janelas individuais.
Para separar o efeito de partidas simultâneas, repita o gerador em outra
base vazia com `CC_PHASE=offset`. Apenas nos lotes de 4/s, o primeiro
webhook parte 125 ms depois do primeiro ciclo comercial.
Use `CC_PHASE=varied` para testar deslocamentos de 0, 50, 100, 150 e
200 ms nas cinco janelas com 4 eventos/s, com oito textos por janela.
Mantenha uma série ativa por vez e os demais ensaios parados.
Para comparar código sob a mesma carga, use `CC_PHASE=mixed` com o mesmo
gerador em cada execução. O diagnóstico fica em Erros. São quatro janelas
de 40 ciclos a 0, 4, 4 e 0 eventos/s, com deslocamentos de 0 e 125 ms nas
janelas com eventos. O pico agenda mais 400 em cinco segundos. Ao todo são
394 recibos, 32 textos, seis PDFs, 24 reações e 24 votos. Confira cada
estado, os bytes, os votos e as reações gravadas, além de `missing []`
para os textos na tela. Os tempos a partir do agendamento incluem a espera
antes do POST. Compare também as operações comerciais por janela.

Para uma comparação mais longa sem diagnóstico, ainda só na bancada vazia,
use `CC_PHASE=production`. O roteiro bloqueia a execução se encontrar o
modelo de diagnóstico. São cinco janelas de referência e cinco a 4 eventos/s,
com deslocamentos de 0 a 200 ms. Incluindo o pico, são 600 eventos com
475 recibos, 56 textos, nove PDFs, 30 reações e 30 votos.

Para a prova de um minuto em base nova, defina `CC_PHASE=minute` tanto
no gerador quanto no observador. Depois de 40 ciclos de referência, o
gerador agenda 4.800 eventos em 60 segundos e executa 240 ciclos comerciais
em sequência, com inícios agendados a cada 250 ms.
Se a aplicação estiver ocupada, a execução dos ciclos continua durante a
drenagem. As cinco conexões podem se ocupar antes dos 60 segundos. Conte o
tempo até a última resposta e desconte os 60 segundos para medir a espera
restante. A taxa agendada é uma demanda sintética, sem garantia de vazão.
A medição da tela usa o relógio da mesma máquina até a primeira presença
do texto no painel aberto, com geometria de layout. Não mede pintura física.

## T25 · interrupção e reconciliação

Em `B-late` um item antes ausente volta à origem. Verifique a rejeição
da prévia desatualizada, 121 itens únicos e nenhum novo download de PDF.
A partir da 0.26, confira também os dois registros `CC_OUTAGE` de voz e
vídeo. Cada um deve recuperar os bytes privados aos 86.399 s simulados.
Os arquivos sintéticos estão em `contact_center_whatsapp_waha/tests/fixtures`.

Execute `outage.py` via shell do Odoo em `cc_bench_outage` sem servidor
HTTP. O emissor, as respostas do provedor e os intervalos são simulados.
O roteiro usa transações reais para testar reversão, reenvio, recuperação
assistida, falhas de captura e expiração.

No cenário B, confira as diferenças por ID. Uma mídia direta recebida
é recuperada com o GET individual e armazenada como PDF privado. Verifique
`verified_pdfs=1`, `missing_after` com apenas B1 e zero duplicatas. A ausência
de B1 no provedor é proposital. A prova exige os bytes esperados após o
commit, inclusive depois de repetir o evento. No caso separado de HTTP 503
ao consultar o detalhe, dois administradores simulados com a mesma conta
disputam a única tentativa manual. É esperado um conflito de serialização
seguido de recusa na nova transação. Conferir `manual_retry=1`,
`verified_retry_pdf=1` e uma única leitura de bytes.

Para testar também uma parada breve, depois de T14 execute `cut.py` no
shell sem HTTP do gerador, com `CC_PHASE=before`. Pare somente o servidor
HTTP da bancada, mantendo o proxy ligado. Rode com `CC_PHASE=down`.
Reinicie o servidor, aguarde o login e rode com `CC_PHASE=up`. Preserve
`/tmp/lab` entre as etapas. O reenvio reutiliza os mesmos bytes.

## T20 · retenção e restauração

Execute `retention.py` em shell sem HTTP. O ensaio usa alvos fixos da
massa e verifica a seleção antes de remover conteúdo.

1. Rode `CC_PHASE=seed` em `cc_bench_retention`. Restaure um dump e
   o filestore da base em `cc_bench_retention_before`, em isolamento.
2. Rode `CC_PHASE=expire` na base inicial. O roteiro executa a rotina nativa
   com 30 dias para grupos e 365 dias depois de encerrar as diretas. Restaure o novo dump e
   o filestore em `cc_bench_retention_after`.
3. Rode `CC_PHASE=reapply` na cópia anterior e `CC_PHASE=verify` na
   posterior. Verifique `CC_T20 OK` nas quatro etapas.

Preserve o UUID do banco e a mesma `data_dir` nas três bases da série.
A rotina grava o [diário de retenção](../retention.md) fora do filestore.
O ensaio simula uma falha de disco, verifica o rollback, compara os itens
apagados com uma seleção independente e repete a aplicação. Confira também
a preservação do documento original e a ausência de conteúdo na busca.

## T14 · custo comercial isolado

Para o perfil `CC_PHASE=impact`, use o proxy e gerador da seção anterior,
sem observador ou navegador. Use o mesmo código do gerador nas duas bases,
um servidor ativo por vez. Mantenha a porta, o DB filter exato de cada
base, `--log-handler=werkzeug:INFO` e o mesmo número de workers em cada
comparação. O sinalizador `CC_OBSERVER` deve ser efêmero. Não instale o
diagnóstico ou o executor de fila. Nunca use uma base já em atendimento.

1. Em `cc_bench_origin`, instale somente CRM, Vendas e Faturamento com
   suas dependências nativas. Rode `traffic.py` para obter quatro janelas
   de 25 ciclos após aquecimento. Pare esse servidor.
2. Em `cc_bench_erp`, use os sete módulos indicados no início deste guia.
   O mesmo gerador acrescenta histórico sintético e prepara tráfego misto.
   O ensaio intercala oito pares de 25 ciclos sem e com quatro eventos por
   segundo e duas janelas de controle com recibos já consolidados (taxa
   identificada por −4 no log). Por fim agenda 400 eventos em cinco segundos.
3. Guarde `http.log` do servidor e `traffic.log` do gerador em uma pasta
   privada por execução. Execute `python3 impact.py pasta_origem pasta_com_modulo`.
   Compare P95 por operação e pelo ciclo completo, quantidade de SQL e tempo
   de SQL. O tempo restante do servidor inclui Python, ORM e demais custos
   fora do SQL. A reamostragem conserva os pares de janelas. Com oito pares
   o intervalo é exploratório. Verifique o primeiro bloco separadamente.
4. Se for medir CPU dos contêineres, registre carimbo Unix e `usage_usec`
   e `throttled_usec` do `cpu.stat` dos cgroups de aplicação, PostgreSQL
   e gerador, separadamente. Amostre a cada 150 ms, use o campo `epoch` e
   compare deltas de 0,2 a 10,2 segundos da janela. Para os testes de falha
   HTTP, mantenha o servidor do segundo perfil e siga `cut.py`.

O controle por recibos consolidados mede o caminho de deduplicação.
A mistura inclui alterações efetivas, textos, captura de arquivos, votos
e reações. Os ciclos começam 350 ms após o início, espaçados em 400 ms.
O primeiro POST deve preceder a primeira operação, e a última operação
deve terminar antes do horário do último evento normal. Cada etapa
interrompe o teste em caso de falha. Descarte os bancos e logs após a
conferência dos agregados.

## WhatsApp

Execute via shell Odoo sem HTTP e sem cron, com os dois novos conectores,
sem diagnóstico, em bases descartáveis sem acesso externo e sem dados reais.
Os scripts simulam o transporte e usam asserções Python. Execute sem `-O`.

* `whatsapp_ingest.py` mede entrada, ecos, repetições e recibos em uma base
  `cc_test_*` e desfaz a transação. O tempo não inclui commit.
* `whatsapp_reactions.py` exige `cc_bench_whatsapp` sem caixas. Confere em
  outro cursor a reserva antes da chamada, inclusive após timeout.
* `whatsapp_sales.py` exige `cc_test_trade` com Vendas. Mede criação de
  orçamentos em paralelo com entrada sustentada e em rajada, incluindo commit.

Os dois últimos gravam dados. Descarte banco e filestore após o ensaio.
