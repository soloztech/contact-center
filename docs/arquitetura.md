# Contratos entre os módulos da Central de Atendimento

Uma conversa pertence à caixa. Cada mensagem conserva a conexão que a registrou.
Se a saída da caixa mudar, a próxima resposta usa a nova rota. Um recibo tardio
ou uma busca do anexo antigo continua associado à origem.

## Onde implementar

| Responsabilidade | Módulo | Dependências diretas |
| --- | --- | --- |
| Caixas, autorização, histórico, identidades, servidores, rotas, revisão técnica e ações comuns | `contact_center` | `mail` |
| Painel OWL, composição, filtros e detalhes da conversa | `contact_center_ui` | `contact_center`, `rating` |
| Transporte WhatsApp, controlador HTTP, grupos e diferenças entre APIs | `contact_center_whatsapp` | `contact_center`, `web` |
| Registro dos adaptadores, esquema próprio, permissões e configuração específica | `contact_center_whatsapp_waha`, `contact_center_whatsapp_wuzapi`, `contact_center_whatsapp_evolution` | Somente `contact_center_whatsapp` |
| Provisionamento e pareamento delegado | `contact_center_waha_manager` | `contact_center_whatsapp_waha`, `web` |
| Oportunidades, pedidos e faturas | `contact_center_crm`, `contact_center_sale`, `contact_center_account` | `contact_center_ui` e, respectivamente, `crm`, `sale`, `account` |
| Diagnóstico de entrada | `contact_center_debug` | `contact_center` |
| Processamento opcional em segundo plano | `contact_center_queue_job` | `contact_center`, `queue_job` da OCA |

**Regra de decisão.** Se outro canal puder oferecer a mesma operação, defina
a ação, as permissões e a representação comum no núcleo. A tela técnica
nativa acompanha o núcleo. A interação no painel acompanha a UI. Isso vale
mesmo quando apenas um provedor já oferece a capacidade.

Para um comportamento exclusivo do WhatsApp, use a ponte. Se duas APIs
divergirem, isole a diferença nos pacotes internos [waha](../contact_center_whatsapp/waha/),
[wuzapi](../contact_center_whatsapp/wuzapi/) ou [evolution](../contact_center_whatsapp/evolution/).
As ativações declaram os modelos concretos e combinam implementações da ponte.
Podem possuir campos, restrições declarativas, vistas de configuração, ACLs,
dados e testes. Mantenha funções, controladores, clientes HTTP, lógica em XML
e recursos JavaScript fora dessas ativações. A gestão de sessões é opcional
e nunca constitui outro caminho de entrega.

## Comunicação entre módulos

A dependência no manifesto determina o que pode ser importado. A chamada
em tempo de execução segue os métodos do Odoo. Uma extensão pode implementar
um método do núcleo por `_inherit` sem que o núcleo a importe. Se o registro
pertencer a outro adaptador, delegue por `super()` ou deixe o resultado intacto.
Não percorra caixas de outros provedores usando um mapa parcial de endereços.

### Painel e saída

1. O [painel](../contact_center_ui/static/src/inbox.js) consulta o Odoo.
   O núcleo resolve as caixas autorizadas e calcula `_routes()` em lote.
   `_delivery_modes()` separa simulação, observação e envio ativo.
   `_delivery_options()` entrega capacidades, limites e revisão da rota.
   O adaptador fornece `_cc_capabilities()` no servidor. A UI usa a lista
   `capabilities` e os controles da mensagem, sem decidir pelo nome do provedor.
2. O clique chama uma ação pública do núcleo. Para iniciar uma conversa,
   `start_conversation` confere a caixa, obtém `_live_adapter()`, exige
   `start` e delega a `_cc_start`. Um envio comum percorre
   `perform` → `_send_text` → `_cc_send`. A reação passa por `message_action`,
   `_operation_adapter` e `_cc_message_action`.
3. Revalide no servidor empresa, equipe, participação no episódio, destino,
   capacidade e, para ações vinculadas à rota, `route_revision`. A revisão
   detecta uma aba desatualizada. A autorização continua sendo do servidor.
   Uma caixa em observação pode oferecer consultas. Uma conexão desativada
   não pode enviar, cair em simulação ou escolher outra conexão sozinha.
4. Antes do efeito externo, confira a autorização do ator e a reserva de
   envio. Preserve a chave da tentativa e a geração. Após timeout com
   resultado incerto, concilie o identificador antes de qualquer repetição.
   Nunca troque de provedor para repetir automaticamente.

O [contrato de conexão](../contact_center/connection.py) mantém uma única
saída por caixa e por par `(network, account)` no banco. Quando vários
ERPs dividirem o mesmo titular, confira também o mapa `CC_SENDERS`.
O navegador pode informar a revisão esperada, sem escolher o modelo do adaptador. A notificação pelo bus solicita uma nova
leitura autorizada. Ela não amplia o acesso à conversa ou aos anexos.

### Entrada e histórico

O [controlador WhatsApp](../contact_center_whatsapp/controllers.py) resolve
uma chave registrada, valida origem, rota e limites e chama
`cc.adapter._handle_webhook(req)` uma vez. O [núcleo](../contact_center/configuration.py)
confere a conexão em `_ingest`. A ponte implementa
`_receive_webhook(raw, headers, *, trace=None)` e verifica a autenticação
que a API oferece antes de aceitar o evento. O protocolo interpreta
o conteúdo externo. A ponte entrega a mensagem normalizada a `cc.inbox._receive`.

Para correlacionar eventos, confira conexão, conversa, direção, ID externo e autor em grupos.
Um evento repetido não deve duplicar a mensagem. Uma identidade ambígua ou
revogada impede a associação. Um recibo atrasado só altera a mensagem da
origem confirmada. Ao trocar a saída, mantenha os vínculos históricos.

### Exemplo de recuperação de um anexo

A [lista técnica](../contact_center/views/technical.xml) e a
[ação de recuperação](../contact_center/review.py) pertencem ao núcleo.
`_cc_capture_options()` resolve em lote as conexões originais de
`mail.message.cc_connection_id` e usa `_adapters()`. Abrir a lista não dispara downloads.

| Situação | Capacidade | Verificação específica |
| --- | --- | --- |
| Falha temporária | `capture_retry` | `_cc_capture_retries` deve retornar uma referência ainda utilizável para a mensagem. |
| Original ausente em conversa individual | `recover_media` | Verificar prazo do adaptador, retenção e identidade do original. |
| Original ausente em grupo | `recover_group_media` | Confirmar também a política de grupo e o autor. |

`action_cc_retry_capture` verifica o administrador e a caixa, recalcula as
opções e chama `_cc_recover_media(msg, ticket)` no adaptador de origem.
Sem conexão válida, geração compatível ou capacidade, o botão fica oculto
e a chamada direta é recusada. A [busca pontual](../contact_center_whatsapp/recovery.py)
e a [captura após confirmação](../contact_center_whatsapp/waha/media.py)
têm ciclos diferentes. Ambas devem preservar a mensagem, conferir o acesso
antes de anexar e usar o [armazenamento privado](../contact_center/media.py).
Um formato sem prévia pode ser oferecido como download se passar na validação.

### Extensões opcionais

- **Documentos.** Cada integração amplia `_document_types()` com `super()`.
  O [núcleo](../contact_center/documents.py) aplica as permissões do
  documento e da conversa. Uma oportunidade pode ser vinculada diretamente
  sem cadastrar o contato. Para enviar um PDF, `preview_document_pdf` e
  `send_document_pdf` exigem a confirmação da versão e do destino.
  A [ponte](../contact_center_whatsapp/panel.py) verifica a rota e o
  suporte a `file`. O módulo comercial usa o envio comum da Central.
- **Fila.** O núcleo oferece execução direta. O [módulo de fila](../contact_center_queue_job/processing.py)
  consulta as famílias registradas por `_cc_processing_providers()`.
  Se `_cc_enqueue(provider, family, record_id)` retornar verdadeiro, a chamada
  termina ali. Se retornar falso, execute diretamente. Passe IDs e revalide
  ator, geração e tentativa em `_cc_execute`. Hoje a WAHA declara `inbound`,
  `outbound` e `media`. WuzAPI e Evolution seguem diretas.
- **Diagnóstico.** O [monitor](../contact_center_debug/monitor.py) observa
  a mesma entrada no núcleo. Use `trace` e, quando necessário, `_webhook_snapshot`
  para acrescentar dados autorizados. O diagnóstico deve poder ser removido
  sem mudar o processamento, criar outro webhook ou repetir a entrega.

## Como ampliar

**Outro provedor de WhatsApp.** Reutilize `cc.whatsapp.base` e, quando
couber, `cc.whatsapp.adapter`. A [ponte](../contact_center_whatsapp/config.py)
registra os modelos concretos instalados em `_provider_models()` e detecta
chaves conflitantes. Declare apenas capacidades comprovadas e mantenha
a configuração no cadastro comum de servidores e conexões.

**Outro canal.** Estenda o contrato do núcleo com uma chave fixa e um
adaptador do canal. Preserve os registros de `super()` e não tome para si
caixas de outras extensões. Nunca construa o nome de um modelo a partir
de texto recebido. Telegram, Meta, e-mail e WhatsApp oficial são
[reservas de arquitetura](../README.md#canais-planejados). A ativação
oficial do WhatsApp também usará a ponte.

Antes de criar uma camada ou um novo módulo, identifique qual regra ou
dependência precisa desse isolamento. Reutilize o ponto de extensão quando
ele já existir. Consulte os [testes de isolamento](../AGENTS.md#testes-de-isolamento)
e o [quadro de funcionalidades](../README.md#recursos-por-provedor).
