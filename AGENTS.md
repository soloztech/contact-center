# Orientação para agentes de desenvolvimento

Consulte o [guia de uso](docs/guia.md) e o [quadro de recursos](README.md#recursos-por-provedor).
Trabalhe na série do Odoo selecionada. Verifique a alteração em ambas as séries quando for compartilhada.

## Antes de alterar um módulo

Leia os [contratos entre módulos](docs/arquitetura.md). Identifique a ação
pública, quem autoriza, quem executa e qual teste comprova o comportamento
quando a integração está ausente. Se a alteração cruzar uma dessas fronteiras,
registre a razão e o teste correspondente na revisão.

- **Núcleo e UI.** Telas técnicas, ações e regras reutilizáveis ficam em
  `contact_center`. O painel OWL em `contact_center_ui` consulta o núcleo.
  Habilite controles por capacidade da conexão e estado da mensagem. Recuse
  também o RPC sem permissão ou suporte. Não importe a ponte nem modelos
  concretos de um provedor nesses módulos.
- **WhatsApp.** Centralize o comportamento em `contact_center_whatsapp`.
  Isole apenas o protocolo de cada API nos pacotes internos da ponte.
  As três ativações dependem exclusivamente dela. Não adicione funções,
  lambdas, controladores, clientes, assets nem regras de negócio às ativações.
  Se uma limitação técnica exigir desvio, descreva o impedimento e discuta
  a alternativa antes de alterar essa fronteira.
- **Rota.** Para uma saída nova, use a rota ativa da caixa. Para recibos e
  recuperação, preserve a conexão original. Proíba substituição silenciosa,
  inclusive após troca de geração. Um provedor instalado não concede
  capacidade às caixas de outro.
- **Extensões.** CRM, Vendas e Faturamento registram recursos comerciais
  sem escolher o transporte. Fila e diagnóstico são opcionais. Nenhum fluxo
  normal pode depender da presença deles.
- Prefira os modelos, permissões, transações e componentes OWL da série instalada.
- Revalide participação, empresa, destino, geração e capacidade no servidor.
  Uma resposta da rede pode chegar depois da revogação ou troca da rota.
  Preserve a identidade original e concilie efeitos incertos antes de repetir qualquer ação.
- Faça leituras em lote nas listas. Para mudanças em consultas, meça custo e latência
  com as mesmas permissões e volume. Uma chamada opcional deve permanecer sob demanda.
- Use bases descartáveis, sem tráfego externo, credenciais, identificadores ou conteúdo reais.
  Prefira respostas simuladas. Não altere sessões, callbacks, produção ou dados do operador.
- Confira manifestos, licenças, testes, guias e a matriz do README ao mudar uma capacidade.
  Registre o que foi validado e o que ficou fora dos testes.

## Mapa de manutenção

| Alteração | Onde começar | Regressão importante |
|---|---|---|
| Fixação e indicadores pessoais | [panel.py](contact_center/panel.py) e [inbox.py](contact_center/inbox.py) | [Paginação e privacidade](contact_center/tests/test_personal.py) e [regras de acesso](contact_center/tests/test_panel_perf.py) |
| Histórico e favoritos | [history_search.py](contact_center/history_search.py) e [history_search.js](contact_center_ui/static/src/history_search.js) | [Leitura e revogação](contact_center/tests/test_favorites.py) e [concorrência na interface](contact_center_ui/static/tests/history_search_tests.js) |
| Retomada e avisos | [drafts.py](contact_center/drafts.py), [followup.py](contact_center/followup.py) e [updates.js](contact_center_ui/static/src/updates.js) | [Alertas pessoais](contact_center/tests/test_followup.py) e [atualizações e atalhos](contact_center_ui/static/tests/updates_tests.js) |
| Busca e filtros pessoais | [panel.py](contact_center/panel.py), [saved_filter.py](contact_center/saved_filter.py) e [filters.js](contact_center_ui/static/src/filters.js) | [Isolamento e perda de acesso](contact_center/tests/test_saved_filter.py), [ampliação e retorno](contact_center_ui/static/tests/filters_tests.js) |
| Colagem e prévia | [image_paste.js](contact_center_ui/static/src/image_paste.js), [media.js](contact_center_ui/static/src/media.js) | [Colagem, troca e cancelamento](contact_center_ui/static/tests/image_paste_tests.js) e [envio com legenda e citação](contact_center_whatsapp_waha/tests/test_media.py) |
| Respostas rápidas | [quick_reply.py](contact_center/quick_reply.py), [quick_replies.js](contact_center_ui/static/src/quick_replies.js) | [Escopo, participação e arquivamento](contact_center/tests/test_quick_reply.py) |
| Arquivos e contexto | [gallery.py](contact_center/gallery.py), [files.js](contact_center_ui/static/src/files.js), [files.xml](contact_center_ui/static/src/files.xml) | [Cursor, fuso, revogação, empresa e leitura](contact_center/tests/test_gallery.py) |
| Texto e mídia privada | [media.py](contact_center/media.py) e [controllers.py](contact_center/controllers.py) | [Anexo não confere autorização ao canal](contact_center_whatsapp_waha/tests/test_media.py) |
| Entrada WhatsApp | [Controlador](contact_center_whatsapp/controllers.py) e [entrada no núcleo](contact_center/configuration.py) | [Eventos duplicados, origem e credencial](ops/tests/cc_test_adapters/tests/test_hooks.py) |
| Recuperar um anexo | [Ação e permissões](contact_center/review.py) e [lista técnica](contact_center/views/technical.xml) | [Conector fictício](ops/tests/cc_test_connector/tests/test_connector.py), [WuzAPI e Evolution](ops/tests/cc_test_adapters/tests/test_recovery.py) e [WAHA](contact_center_whatsapp_waha/tests/test_recovery.py) |
| Evento WAHA | [gows.py](contact_center_whatsapp/waha/gows.py) normaliza, [events.py](contact_center_whatsapp/waha/events.py) aplica | [Autoria, ordem e endereço](contact_center_whatsapp_waha/tests/test_waha.py) |
| Alterar mensagem na WAHA | [actions.py](contact_center_whatsapp/waha/actions.py) e [reactions.py](contact_center_whatsapp/waha/reactions.py) | [Reserva e autorização](contact_center_whatsapp_waha/tests/test_actions.py) e [reações antes do original](contact_center_whatsapp_waha/tests/test_reactions.py) |
| Grupo na WAHA | [receipts.py](contact_center_whatsapp/waha/receipts.py) para o passado e [participants.py](contact_center_whatsapp/waha/participants.py) para a lista atual | [Recibo individual](contact_center_whatsapp_waha/tests/test_groups.py) e [consulta pontual](contact_center_whatsapp_waha/tests/test_participants.py) |

Na operação normal, a caixa restringe a leitura e o episódio restringe a resposta.
O bus avisa sobre mudanças. O servidor autoriza a leitura. A lista de arquivos não consulta o provedor. O ACK
direto positivo de uma saída já aceita só atualiza a mensagem quando não há
delta pendente para conciliar. Outras transições podem afetar a fila e
precisam da resolução completa. O recibo de grupo não promove o estado coletivo.

## Testes de isolamento

Escolha os cenários afetados e rode nas duas séries quando o contrato for comum.
Use bases novas e distintas, sem saída externa. Inclua a raiz do repositório
e `ops/tests` no `addons_path` junto aos caminhos nativos da série.
Os módulos `cc_test_connector` e `cc_test_adapters` são exclusivos de bancada.

```sh
# Painel com conector fictício e sem a ponte WhatsApp
odoo-bin -d cc_test_core -i contact_center_ui,cc_test_connector \
  --without-demo=all --max-cron-threads=0 --stop-after-init --test-enable \
  --test-tags /contact_center,/contact_center_ui,/cc_test_connector

# Painel, ponte e as três ativações juntas
odoo-bin -d cc_test_mixed -i contact_center_ui,cc_test_adapters \
  --without-demo=all --max-cron-threads=0 --stop-after-init --test-enable \
  --test-tags /contact_center,/contact_center_ui,/contact_center_whatsapp,/contact_center_whatsapp_waha,/contact_center_whatsapp_wuzapi,/contact_center_whatsapp_evolution,/cc_test_adapters
```

- [Conector fictício](ops/tests/cc_test_connector/tests/test_connector.py).
  Verifique a recusa sem capacidade, com acesso revogado e com geração antiga.
  Prove que a recusa ocorre antes da chamada externa.
- [Fronteira das ativações](ops/tests/cc_test_adapters/tests/test_boundary.py).
  `TestBridgeBoundary` verifica dependências, assets, funções e importações.
  Revise também as vistas e ações XML. Uma tela comum dentro de uma ativação
  pode passar no teste estático e desaparecer quando ela for removida.
- [Coexistência](ops/tests/cc_test_adapters/tests/test_adapters.py) e
  [troca de rota](ops/tests/cc_test_adapters/tests/test_bridge.py).
  Confira uma única caixa externa visível, provedores mistos, aba antiga,
  recibo tardio e repetição da operação. Para mudanças no registro de módulos,
  instale também em ordem inversa e remova uma ativação em cópia isolada.
  Confirme que o restante funciona e mantém dados e acessos.
- Ao mover campos, ações, menus ou vistas entre módulos, ensaie a atualização
  e a reversão em cópia. Compare IDs, referências externas, permissões,
  vínculos e quantidade de menus. Uma instalação nova não cobre essa troca.

## Ensaios complementares

Com a extensão instalada, inclua a tag `/contact_center_queue_job`. Para
medir a lista, use [panel.py](ops/bench/panel.py) somente numa base vazia
e descartável de nome `cc_bench_*` com os addons do roteiro abaixo. O script
confirma os dados sintéticos no banco para que quatro leitores possam
conferir as mesmas conversas. Descarte a base depois da medição.

```sh
odoo-bin shell -d cc_bench_panel --no-http --max-cron-threads=0 < ops/bench/panel.py
```

Para testar apenas a ativação WAHA com o painel e o módulo financeiro, use outra base isolada.

```sh
odoo-bin -d cc_test -i account,contact_center_ui,contact_center_whatsapp_waha \
  --without-demo=all --max-cron-threads=0 --stop-after-init --test-enable \
  --test-tags /contact_center,/contact_center_ui,/contact_center_whatsapp_waha
```

Para incluir a gestão opcional, adicione `contact_center_waha_manager` à lista
de instalação e `/contact_center_waha_manager` às tags. Para incluir o diagnóstico, acrescente
`contact_center_debug` e `/contact_center_debug`, respectivamente. Os testes usam respostas
simuladas e dispensam uma conta WhatsApp.

O diagnóstico depende somente de `contact_center`. Após validar a origem e a
rota, o controlador do conector chama `cc.adapter._handle_webhook(req)` uma
única vez. Implemente `_receive_webhook(raw, headers, *, trace=None)` na
integração e valide a autenticação exigida pelo protocolo antes de processar
os dados. Sem detalhamento,
a captura guarda apenas metadados. O método opcional `_webhook_snapshot` só
deve acrescentar informações autorizadas, sem repetir o processamento.
Para testar, instale o diagnóstico sozinho em uma base vazia. Depois acrescente
as ativações e use as tags `/contact_center_debug,/contact_center_whatsapp`.

Com os testes do Odoo habilitados em uma base de desenvolvimento, abra
`/web/tests?filter=Contact%20Center%20clipboard` no 16 ou
`/web/tests/legacy?filter=Contact%20Center%20clipboard` no 18 para testar
a colagem no QUnit. O teste de transporte pode ser selecionado com
`--test-tags /contact_center_whatsapp_waha:TestMediaFlow.test_png_caption_limit_and_quoted_delivery`.

Para conferir a busca ampliada e o retorno no QUnit, use o filtro
`Contact%20Center%20filters` no mesmo executor. Os testes de persistência
estão em `/contact_center:TestSavedFilter`.

Para testar a navegação nos dois sentidos e o envio simulado, instale as
três pontes e inclua a seleção `/contact_center:TestCommercialDocuments`
e `/contact_center_whatsapp_waha:TestDocumentSend`. O filtro QUnit é
`Contact%20Center%20documents`. O núcleo funciona sem aplicativos comerciais. [Testes do núcleo](contact_center/tests/test_inbox.py) e
[exemplos sintéticos WAHA](contact_center_whatsapp_waha/tests/test_waha.py).
O histórico abre em blocos de 50. A atualização em segundo plano revalida
também o histórico aberto, sem pular para o fim durante a leitura.
O painel não cria cobranças. A validação com serviço simulado
não substitui homologação do motor, da conta e dos addons do ERP de destino.

Licença: [AGPL-3.0](LICENSE).
