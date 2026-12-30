# Central de Atendimento para Odoo · 0.37.0 Alpha

**Em homologação.** Use a árvore da sua série Odoo, `16.0` ou `18.0`.
Instale em uma base limpa, com apenas uma cópia de cada módulo no caminho de
addons. Comece pelo [painel em uma base isolada](#experimentar-em-uma-base-isolada).
**Uma caixa real envia mensagens reais**, inclusive durante a homologação.

## Módulos

O núcleo e a interface funcionam sem conector ou aplicativos comerciais.
Para usar WhatsApp, instale a extensão do provedor escolhido. Cada extensão
depende exclusivamente de `contact_center_whatsapp`. É possível instalar uma,
duas ou as três na mesma base.

| Addon | Responsabilidade |
|---|---|
| `contact_center` | Caixas, participação em canais nativos, episódios, permissões, aliases e histórico em Mail. |
| `contact_center_ui` | Painel OWL, filtros, convites, transferências, notas, marcadores e arquivo pessoal. |
| `contact_center_whatsapp` | Ponte operacional, protocolos e ação OWL de gestão de grupos. Depende do núcleo e de `web`. |
| `contact_center_whatsapp_waha` | Registro opcional da WAHA com GOWS, campos, permissões e formulários. |
| `contact_center_whatsapp_wuzapi` | Registro opcional da WuzAPI, permissões e formulário. |
| `contact_center_whatsapp_evolution` | Registro opcional da Evolution, permissões e formulário. |
| `contact_center_waha_manager` | Extensão opcional: provisionamento de sessão, pareamento delegado e verificação do titular. |
| `contact_center_debug` | Monitor opcional de webhooks para desenvolvimento. Requer o conector WAHA, não o gestor. Desativado por conexão inicialmente. |
| `contact_center_queue_job` | Perfis opcionais por provedor e execução via OCA. |
| `contact_center_crm` | Oportunidades e suas conversas. Depende de `crm` e da interface. |
| `contact_center_sale` | Cotações, pedidos e PDF. Depende de `sale` e da interface. |
| `contact_center_account` | Faturas de cliente, PDF e boleto já emitido quando compatível. Depende de `account` e da interface. |

Em manutenção, confira as operações pendentes ou incertas, proteja o banco,
o filestore e o código e teste a restauração. Atualize os módulos instalados
em conjunto com HTTP e cron desligados. Verifique permissões, caixas, rotas,
mensagens e anexos privados antes de reabrir. Recarregue as abas. Antes de
reverter uma base que voltou a receber eventos, concilie as novas entradas.

## Ponte WhatsApp

A ponte usa o registro de modelos da própria base. Ao instalá-la sozinha, nenhum
provedor é habilitado. A implementação fica em `contact_center_whatsapp`. Os
três addons de ativação declaram os modelos concretos, o esquema opcional e
a configuração. Preservar essa propriedade evita mover tabelas, campos, ACLs
e identificadores XML entre módulos durante uma atualização.

* [Configuração](contact_center_whatsapp/config.py) define `cc.whatsapp.base`.
  Uma conexão gera uma única rota. A mudança de geração invalida a autorização
  pendente e o aviso da caixa. Uma reserva já realizada continua inconclusa
  até a conciliação.
* [Entrada](contact_center_whatsapp/controllers.py) atende apenas os modelos
  WhatsApp instalados na base. Os protocolos validam a origem e autenticam os
  eventos conforme a API. Os caminhos de webhook existentes são preservados.
* [Painel](contact_center_whatsapp/panel.py) usa a seleção de rotas do núcleo,
  resolve endereços em lote e separa o histórico por conexão de origem.
  [Envio](contact_center_whatsapp/delivery.py) valida a intenção, compara a chave
  de repetição e grava mensagem, citação, menções e mídia antes do despacho.
* Os pacotes internos [waha](contact_center_whatsapp/waha),
  [wuzapi](contact_center_whatsapp/wuzapi) e [evolution](contact_center_whatsapp/evolution)
  tratam os contratos distintos de autenticação, eventos, IDs, recuperação e
  confirmação. WuzAPI e Evolution compartilham o adaptador de instâncias
  `cc.whatsapp.adapter`. A sessão GOWS usa o titular em JID e a fila opcional.
  As classes de comportamento não registram modelos por conta própria.
* Os [testes de fronteira](ops/tests/cc_test_adapters/tests/test_boundary.py)
  verificam as dependências e as declarações. Os [testes de troca](ops/tests/cc_test_adapters/tests/test_bridge.py)
  cobrem exclusividade, revogação, tentativas reservadas e histórico.

Ao atualizar uma instalação com WAHA, inclua explicitamente a ponte no
mesmo comando de manutenção (`-i contact_center_whatsapp` se ausente).
Atualize o núcleo, a ponte e todos os módulos instalados da Central com
`-u`. Recarregue o cliente web e confira a tela de grupos e os webhooks.
Mantenha os provedores configurados. Desinstalar apaga os dados próprios da
extensão removida, inclusive dados de suporte do protocolo.

## Conexão de origem e capacidades

A mensagem usa `mail.message.cc_connection_id` para indicar a conexão de origem.
`cc.connection` guarda caixa, provedor, rede, titular normalizado e autorização de saída.
A conexão técnica aponta para esse registro por `connection_id`. Os dados da sessão ficam no modelo
concreto e as credenciais são lidas do ambiente. A saída é única por caixa e por par
rede e titular dentro da base. Uma caixa sem conexão pode simular. Uma caixa com
histórico de conexão e sem saída selecionada fica em observação.

Ao trocar o provedor, desative a saída em uso antes de habilitar a nova.
Mantenha a extensão instalada para preservar os dados próprios da conexão,
incluindo votos, menções e reações. Concilie operações de resultado incerto
na origem antes de iniciar outro envio.

O núcleo resolve os modelos por `cc.connection._provider_models()`.
Para WhatsApp a ponte registra as classes concretas de `cc.whatsapp.base`
e rejeita chaves em conflito. Cada classe informa sua chave e capacidades
e segue o contrato comum de início e envio. Pode reduzir `_cc_max_send` em bytes. Deve validar a
operação, o destino, a autoria e a geração no servidor. Ao enriquecer o painel,
trate apenas as caixas do próprio provedor e as mensagens da conexão correta.

A cada criação ou reconfiguração de rota, o adaptador gera um novo valor opaco
em `generation`. As caixas com envio ativo expõem esse valor como `route_revision`.
Guarde a revisão ao preparar texto, mídia, interativo ou ação. Envie a mesma
revisão na confirmação. Para encaminhar, inclua também `source_revision` da
origem no destino. Uma revisão ausente ou antiga impede o agendamento. Reabra
a Central após a atualização e confira o destino ao retomar um rascunho antigo.
A revisão não concede acesso. A reserva revalida a participação e a geração.

Na WuzAPI e na Evolution, uma exclusão ou um recibo
antecipado pode chegar por outro endereço confirmado. A pendência local é
conciliada ao receber a mensagem ou confirmar o vínculo. Se duas transações
terminarem sem enxergar uma à outra, uma ação agendada a cada minuto confere
até 100 pares de conversa e conexão por execução. Mantenha o agendador ativo.
A conciliação é local, sem chamadas ao provedor. A pendência é temporária
(24 h). Sem confirmação de identidade, o conteúdo pode continuar visível.

A capacidade `communication` anuncia operações remotas por caixa. O adaptador
fornece as opções e o token, e implementa `_cc_communication` para verificar
cada recurso e seu escopo. Os participantes de grupo podem ser reconhecidos
entre adaptadores por `cc.group._participant_guests`, usando apenas endereços
confirmados para o mesmo grupo e caixa. Conflitos impedem a associação.

O exemplo em `ops/tests/cc_test_connector` é exclusivo de bases descartáveis.
Inclua `ops/tests` no caminho de addons somente na bancada.

### Uma rota emissora por conta

Se várias bases atendem as mesmas contas, configure o mesmo mapa `CC_SENDERS`
em todos os processos Odoo antes de habilitar o envio. Cada entrada associa
uma rede e o titular normalizado ao banco, provedor e ID de `cc.connection`.

```json
{"whatsapp:pn:9990001":"demo_db:waha:42"}
```

Nesse exemplo, só a conexão 42 do provedor `waha` na base `demo_db` pode
enviar por essa conta. Com o mapa definido, uma conta ausente, uma entrada
divergente ou um mapa inválido bloqueia a saída. Sem o mapa, o controle
é apenas local. Não replique credenciais para cópias de banco. Ao mudar a
rota, suspenda o envio e confira as pendências. Atualize todos os processos
antes de habilitar a nova saída. Essa alteração não dispara reenvios.

## Configuração dos provedores

**Configuração → Servidores** reúne os provedores instalados. Selecione o
provedor e a empresa ao cadastrar uma origem HTTPS. Clique em **Nova conexão**
no servidor desejado. Em **Configuração → Conexões**, escolha a caixa e a sessão
para consultar ou editar. As duas listas filtram os registros por empresa e perfil.
A WAHA exige Configuração da Central. WuzAPI e Evolution continuam exigindo
Administração / Definições. O acesso a uma caixa continua separado.

O núcleo mantém um único cadastro de servidores (`cc.server`) e um registro
de rotas (`cc.connection`). Cada adaptador estende a ficha comum (`cc.adapter`)
com seus controles, mantendo a linha usada pelos bloqueios de entrega. A lista
lê o estado dos adaptadores por provedor sem consultar a rede. Instalar uma
extensão não habilita envio nem troca o titular de uma rota.

## WuzAPI e Evolution

Instale `contact_center_whatsapp_wuzapi`, `contact_center_whatsapp_evolution` ou
ambos. O Odoo inclui `contact_center_whatsapp`, a ponte comum para
conversas individuais e grupos. Cada extensão funciona sem WAHA e sem a outra.
Os adaptadores usam o painel existente e a origem genérica de cada mensagem.
O envio de um documento comercial continua dependendo da ponte correspondente
e do acesso ao registro original. Uma cópia recebida por eco com o mesmo conteúdo
de um PDF comercial privado fica indisponível como anexo comum.

1. Em **Configuração → Servidores**, cadastre a empresa e a origem HTTPS
   sem caminho, parâmetros ou credenciais. Na linha do servidor, clique em **Nova conexão**. Informe a caixa, nome e ID da instância e o
   telefone do titular com DDI, somente dígitos. Use uma instância dedicada.
   Salve com recepção e envio desligados. A identidade da conexão é imutável.
2. Para cada processo Odoo, configure as variáveis `CC_<PROVEDOR>_<CAMPO>_<ROTA>`.
   Use `WUZAPI` ou `EVOLUTION` e a referência da rota em maiúsculas.
   Defina `URL` igual à origem, `API_KEY` com a credencial restrita à instância,
   `SOURCE` com o IP de origem efetivo e `SECRET` com um segredo exclusivo do webhook.
   Mantenha os segredos fora do banco e dos logs. Confirme a identidade com
   **Conferir titular**. O cadastro não cria sessões nem configura callbacks.
3. Use o caminho exibido na ficha. Exija TLS, um proxy confiável com controle de
   origem, POST JSON sem parâmetros e limite de 8 MiB para o **corpo inteiro**,
   incluindo base64. WuzAPI usa JSON com `x-hmac-signature` em hexadecimal sobre
   os bytes originais. Evolution com Baileys usa uma URL única por instância
   e o cabeçalho fixo `X-CC-Webhook-Token`. Esse token autentica o portador e
   não assina o corpo. Não aproveite as credenciais que acompanham o evento.
4. Comece habilitando somente a recepção. Confira a conta, os eventos e as
   permissões em ambiente isolado. Para mais de uma base, configure em todos os
   processos o [mapa compartilhado `CC_SENDERS`](#uma-rota-emissora-por-conta). Escolha uma
   única saída antes de permitir envios reais. O limite local de upload não
   garante aceitação pela API. Homologue os tamanhos de mídia ponta a ponta.

Os dois conectores suportam texto, citações de texto, imagem, vídeo, áudio,
documentos, recibos e eventos recebidos de edição e exclusão. Entre esses
dois conectores, apenas a Evolution envia notas de voz. Confira o serviço
de conversão antes de ativar esse recurso.

A WuzAPI recebe um ID reservado. A Evolution devolve o ID após o pedido.
Se faltar a confirmação, confira o histórico na origem antes de qualquer nova
tentativa. Não concilie por horário ou texto. Recibos e exclusões antecipados
são temporários e dependem da rotina de expurgo. Para ensaiar os três
conectores juntos, use `ops/tests/cc_test_adapters` em bases descartáveis.

### Grupos, interações e recuperação

WuzAPI e Evolution aplicam as políticas de grupo da caixa e a autorização de
resposta de cada grupo. Consulte participantes sob demanda e mencione apenas
identidades verificadas. Para permitir fotos sob demanda defina
`CC_<PROVEDOR>_PHOTOS_<ROTA>=1` por processo. Por padrão ficam desligadas.

As reações em conversas individuais preservam o estado incerto após timeout.
O encaminhamento exige origem e destino no mesmo provedor e exclui documentos
comerciais privados. A Evolution permite criar enquetes de escolha única ou
múltipla. Na WuzAPI a criação exige grupo e escolha única. Consulte os votos
no WhatsApp. A interface não estima totais.

Para verificar lacunas abra **Configuração → Conexões**, selecione a conexão
e escolha **Conferir histórico** na conexão. Exige administrador com acesso à
caixa e conversa individual existente. O provedor precisa ter o histórico.
Prévia e aplicação conferem a mesma janela de até uma hora nas últimas 24 h,
com até 100 itens. Cada aplicação recupera textos faltantes e até um arquivo
recebido com tamanho e SHA-256 válidos. Repita a prévia para os demais.
Uma janela incompleta ou alterada exige nova conferência. A operação não
reenvia mensagens nem recupera conteúdo revogado ou expirado.

## Detalhes da conversa

As divisórias podem ser ajustadas no desktop. O painel de detalhes reúne o
contato, o contexto de origem e, conforme as extensões e permissões, CRM,
Vendas e Faturamento. O vínculo com uma oportunidade pertence à conversa.
Os documentos comerciais continuam associados ao contato.

### Consulta de histórico pelo CRM

Para consultar sem atender, conceda **Central de Atendimento / Consulta pelo CRM** a um
usuário interno com acesso ao lead. Na configuração de cada caixa, o administrador
deve incluí-lo em **Consulta de conversas pelo CRM**. Essa autorização não inclui o
usuário na equipe de atendimento nem altera sua carteira comercial.

Abra o lead ou a oportunidade e use **Consultar histórico**. A cada página o
servidor confere o perfil, a empresa atual, o acesso ao lead, o vínculo direto
e a autorização na caixa ativa. A janela exibe textos de entrada e saída.
Não inclui grupos, notas internas, rascunhos, mensagens apagadas ou expiradas,
downloads ou envio. As permissões de atendente, se concedidas separadamente,
continuam válidas.

### Leads automáticos por caixa

Em **Configuração → Caixas**, um administrador pode preencher **Criar leads como**
com um atendente autorizado a criar leads na empresa. Vazio por padrão, esse
campo desativa a regra. Ela só atua ao abrir um atendimento por mensagem direta
ao vivo desde a ativação, em conexão com envio habilitado e selecionada nesta base.
Grupos, ecos, histórico e simulação ficam de fora. Um vínculo existente, mesmo
fora da carteira do executor, impede a criação.

O título do lead usa apenas uma referência numérica, sem identificar a caixa
ou copiar dados da mensagem. O primeiro atendente com permissão que entrar
pessoalmente pode assumir o lead sem vendedor durante aquele atendimento.
Convites e transferências não alteram o vendedor. Desativar a caixa ou a regra,
trocar o executor ou encerrar o atendimento invalida a atribuição pendente.
Se uma regra do CRM recusar a criação, a conversa continua disponível. Use
**Detalhes → CRM da conversa** para criar ou vincular manualmente.

## Interrupção da captura de mídia

Em modo direto, o módulo WAHA grava uma referência privada na transação
de admissão da mensagem. Ao concluir a captura, remove a referência.
Uma queda antes do download não dispara uma segunda transferência.
Se a captura permanecer pendente por mais de cinco minutos, o painel
indica arquivo indisponível. O responsável pode verificar a ação em
**Técnico → WhatsApp → Envios e mídias a verificar**.

**Recuperar mídia** permite uma tentativa manual por até 24 horas da
admissão direta, enquanto a identidade, a rota e os acessos continuam
válidos. Uma tentativa consumida não é renovada. O arquivo ainda precisa
existir na origem. A rotina de limpeza do Odoo remove referências vencidas.
A janela de recuperação é conferida mesmo antes da limpeza. Uma expiração
confirmada pelo provedor ou o fim da janela local pode encerrar a captura.

## Busca do painel

Na busca por texto, o painel encontra as conversas autorizadas antes de
ordenar e contar participantes e marcadores. Totais e filtros usam o mesmo
escopo da lista. A busca também reconhece a prévia de conteúdo expirado
quando o corpo é nulo. Não recupera texto removido.

O diagnóstico é opcional. Os [ensaios de desempenho](ops/bench/README.md)
incluem instalação sem o módulo.

## Recibos e recuperação

Um recibo direto de uma saída já aceita reaproveita a consulta restrita à
caixa e ao endereço. Mantém as regras de retenção e o aviso de mudança
de estado. No Odoo 18 a consulta da conexão usa `search_fetch`.

Em **Diagnóstico**, filtre a caixa e o HTTP 400. A referência `retry-`
identifica tentativas com os mesmos bytes autenticados na mesma conexão
e com a mesma chave. Uma nova serialização pode gerar outra referência.
A rejeição só guarda metadados e uma causa limitada. O modo **Erros**
mantém falhas e reversões e dispensa a leitura da mensagem nos sucessos.

Em **Conferir intervalo**, verifique a prévia antes de recuperar. A comparação
considera os vínculos atuais entre endereços e conversas. Se o conteúdo
divergir para a mesma conversa, direção e ID, a importação para.
Quando um segundo já contém 100 itens, a leitura pode estar incompleta.
Confira a origem antes de concluir a recuperação.

## WAHA · listas, links e documentos recebidos

- Em **Mais opções de envio**, uma lista oferece um menu de escolha individual.
  A resposta entra na conversa. Na WAHA, as enquetes contam votos por opção.
  Listas, convites e links passam a aparecer a partir da confirmação e do ID
  real do envio, inclusive se o recibo chegou antes. A conciliação local não
  repete o envio nem importa conteúdo temporário do aparelho.
- Em uma conversa ativa com interativos, cole um endereço HTTPS isolado ou
  acompanhado de texto. A prévia simples usa o domínio e um ícone local.
  Remova com **×** para enviar só o texto. Para título e imagem próprios,
  use **Link com prévia personalizada**. Não há consulta à página colada.
- Documentos recebidos sem visualizador podem ser baixados como anexos
  privados após conferência de tamanho e SHA-256. XML reconhecível conserva a
  extensão. Outros formatos elegíveis usam `.bin`. Executáveis conhecidos,
  assinaturas inválidas e arquivos acima do limite continuam bloqueados.
  O recurso não permite encaminhar arquivos genéricos nem habilita envio
  desses formatos. Não abra documentos de origem desconhecida.
- Atualize a política da ponte junto dos módulos. A consulta individual de
  documento próprio exige sessão habilitada para envio, destino direto e
  conferência dos metadados antes e depois. O assistente de histórico
  continua limitado a entradas elegíveis.

## Recuperação de mídia e diagnóstico de recibos

O [assistente](#conferir-intervalo-e-recuperar-mensagens) recupera textos e
pode solicitar a captura de uma mídia direta recebida por confirmação.
O diagnóstico de recibos lê somente os campos necessários da mensagem e
o nome do canal. Mantém a proteção dos itens expirados e as notificações
nativas de mudança de estado. Para comparar o custo, siga o
[roteiro de bancada](ops/bench/README.md).

Em instalações com a ponte de homologação, a consulta individual exige
que a conversa e o ID da mensagem coincidam. A consulta de um intervalo
não baixa os arquivos.

## Organização do atendimento e recuperação

Em uma conversa, use **Ações** no celular para expandir o cabeçalho.
**Movimentações** reúne as entradas, saídas, convites, transferências,
resoluções, reaberturas, retornos de clientes e mudanças de prioridade.
A equipe autorizada da caixa consulta a lista sob demanda, em páginas de
50 registros. As ações pessoais e o conteúdo das mensagens ficam fora dessa lista.

Quem participa do atendimento pode usar dois controles.

- **Prioridade** vale para a equipe até a resolução. Escolha Normal,
  Alta ou Urgente. Uma transferência mantém essa escolha. Ao resolver,
  a próxima interação volta ao normal.
- **Adiar** retira a conversa da sua lista principal até o horário escolhido,
  uma nova demanda do cliente ou uma nova atribuição. Para antecipar a volta,
  abra **Adiadas → Adiamento → Voltar à lista agora**. Sair, transferir,
  arquivar ou resolver encerra o adiamento. **Lembrar** continua sendo um
  aviso independente. O painel consulta o relógio do servidor ao listar e
  agenda o próximo retorno, sem consulta periódica ou mensagem externa.

A expiração ativa grava um [diário privado de decisões](ops/retention.md)
no diretório persistente de dados. Proteja esse diário fora da cópia do
banco. Antes de reabrir uma restauração antiga, reaplique as decisões
em isolamento. A política continua sendo definida por caixa.

Os cenários de concorrência e recuperação estão no [roteiro de bancada](ops/bench/README.md).

## Grupos no Atendimento

As [permissões individuais](#grupos-por-caixa) ficam em `cc.group` no núcleo,
com chave por caixa e endereço de conversa. A interface usa `cc.inbox` para
consultar e alterar a configuração. O conector fornece o diretório sob demanda,
valida o destino e mantém as referências técnicas dos autores e recibos.
Veja [Recebimento de grupos e retenção por caixa](#recebimento-de-grupos-e-retenção-por-caixa).

## Conversas por atendente

Na barra lateral, escolha **Minhas** ou selecione uma pessoa em **Atendente**.
No celular, abra **Filtros** e depois toque em **Ver lista**. Selecione **Todas**
para sair dessa visão. As demais condições da busca continuam valendo.

Uma conversa compartilhada aparece para cada participante atual. Quem saiu
ou apenas atendeu anteriormente fica de fora. As arquivadas e resolvidas
continuam em suas próprias visões. O filtro preserva as permissões, a leitura,
os lembretes e as fixações de quem está consultando.

**Meus filtros** salva o atendente com os demais critérios. Se a pessoa
deixar a equipe da caixa escolhida, a opção salva fica indisponível.

## Organização pessoal e navegação

- **Fixar para mim** põe a conversa antes das demais no filtro atual. Dentro
  de cada conjunto vale a atividade mais recente. A ordem é pessoal.
- Em **⋯ → Favoritar mensagem**, guarde uma referência privada. Na lupa da
  mesma conversa, abra **Favoritos** para localizar o trecho ou tirar a estrela.
  O acesso é conferido novamente e só aparecem mensagens disponíveis.
- Combine **Rascunhos** e **Lembretes** com os filtros pessoais. O texto do
  rascunho fica fora da lista e da pesquisa.
- Abra o sino para receber convites, transferências e retornos preferenciais.
  Ajuste o som e os avisos visuais por conta e navegador. O som começa desligado.
  Só a aba em foco anuncia novidades. Ao trocar de conta, recarregue as abas.
- Use **Alt+B** para buscar na lista, **Alt+H** para o histórico,
  **Alt+M** para escrever e **Alt+L** para o sino. No celular, toque em
  **Ações** para expandir o cabeçalho.

## Continuidade do atendimento

A lupa pesquisa o histórico da conversa e abre o contexto de cada resultado.
Na nota interna, escolha um colega da caixa para mencioná-lo. Use **Lembrar**
para programar um aviso pessoal. A próxima entrada do cliente, a saída de quem
agendou ou a resolução encerram o lembrete. Em **Resolvidas**, use **Reabrir**
para criar outro atendimento no mesmo histórico.

Aguarde **Texto salvo** antes de sair. A restauração traz o texto e o tipo de
composição. Confira citações, menções e anexos antes de publicar. Se outra aba
salvou uma versão diferente, preserve seu texto antes de carregar o salvo.

## Documentos e conversas

As mensagens com anexos de origem (`cc_media_state=linked`, sem tipo de mídia)
mantêm os arquivos nos documentos originais. O painel mostra apenas os
anexos privados que o atendente pode ler. O download exige acesso à conversa,
ao documento e ao campo de origem. Esses anexos não são encaminhados nem
excluídos pela política de mídia da caixa.

Instale explicitamente as integrações dos aplicativos desejados. Cada uma
estende `cc.inbox._document_types()` e acrescenta uma ação no formulário.
Nenhuma requer o conector. O núcleo valida o vínculo, a empresa, as regras
de acesso e a versão. A caixa determina a rota e o envio pelo conector.
O transporte usa a tentativa e a reserva da mensagem já existente.

Em uma conversa individual vinculada, abra **Gerenciar contato** para
consultar os documentos da pessoa e de sua entidade comercial na empresa
atual. A consulta preserva o rascunho. No formulário do contato, oportunidade,
cotação, pedido ou fatura, use **Ações → Central de Atendimento · Conversas**.
Só aparecem conversas individuais autorizadas e vinculadas ao contato
ou, no caso da empresa, a uma de suas pessoas.

Para **Preparar PDF**, participe da conversa do titular exato, com permissão
de escrita no documento e de envio pela caixa. Confira documento, valor,
telefone com DDI e caixa antes de confirmar. A confirmação registra a
tentativa. Confira o resultado na conversa, inclusive se houver queda de rede.
Alterações de titular, versão, acesso ou rota podem impedir a entrega.
Cotações vencidas, pedidos cancelados e faturas não publicadas ou com pagamento
total ou parcial ficam bloqueados. **Boleto Pix** usa o PDF privado já
emitido pelo financeiro quando há campos compatíveis. O painel não emite
cobranças. A versão privada exige acesso à conversa, ao documento e, para o
boleto, ao arquivo original. Não permite encaminhamento pelo painel.

Antes de instalar aplicativos de negócio em uma base existente, registre os
grupos de usuários e do modelo de novos usuários. Confira os acessos depois
da instalação. Versões do Odoo podem propagar os novos grupos do modelo a
usuários internos já existentes. O acesso à Central de Atendimento por si só não
deve conceder permissões comerciais.

Em **Técnico → WhatsApp → Envios e mídias a verificar**, administradores
com acesso à caixa podem filtrar pendências, incertezas e falhas de captura.
A idade em minutos é calculada a partir do cadastro local ao atualizar a lista.
Confirme o identificador remoto antes de decidir sobre um envio incerto.
Conflitos de serialização na reserva ou na gravação do resultado admitem até
três tentativas locais por etapa. As chamadas ao provedor ficam fora do laço.

Em uma falha transitória ou interrupção da captura direta, **Recuperar mídia** admite uma
tentativa manual por até 24 horas. Apenas um administrador que atende a
caixa pode solicitar a leitura. O arquivo pode já ter expirado no provedor.
A operação não reenvia a mensagem.

A listagem reutiliza as agregações de membros e etiquetas na consulta.
O painel confere o acesso às últimas mensagens, inclusive no foco fora da
página. No 16, a busca em grandes conjuntos autoriza os IDs em lote antes
de carregar os campos de prévia. Teste com um operador de acesso limitado
e confira a busca após remover o acesso a uma caixa.

Para medir o painel com volumes sintéticos, consulte os ensaios de
[escala](ops/bench/panel_scale.py) e [amostragem](ops/bench/sample.py).
Use apenas bancos isolados e descartáveis, sem conexões externas.

O [ensaio de carga comercial](ops/bench/erp.py) exige base descartável
`cc_bench_erp*`, rede interna, transporte simulado, proxy de laboratório e
executor OCA. Veja os pré-requisitos no arquivo. O ensaio grava documentos
e mensagens fictícias. Nunca o execute em ambiente de uso humano.

Para medir o tempo até a tela em processamento direto, simular uma
interrupção ou testar a retenção em cópias, siga o [roteiro dos ensaios
isolados](ops/bench/README.md).

## Processamento opcional

O núcleo e a WAHA funcionam diretamente. Instalar só a `queue_job` da OCA
mantém esse comportamento. Para usar filas, disponibilize a [OCA/queue](https://github.com/OCA/queue)
da mesma série, instale `contact_center_queue_job` e valide o executor antes
de ativar um perfil com fila. O canal é `root.contact_center`. Na bancada
usamos dois workers, `--load=base,web,queue_job` e a variável
`ODOO_QUEUE_JOB_CHANNELS=root:2,root.contact_center:1`.

Administradores escolhem o provedor em **Configurações → Processamento**.
A política vale para as caixas de todas as empresas daquele provedor.

| Perfil | Entrada validada | Saídas de mensagens e ações | Captura de mídia |
|---|---|---|---|
| Síncrono (inicial) | Direta | Após o commit | Após o commit |
| Equilibrado | Direta | Fila | Fila prioritária |
| Assíncrono | Fila | Fila | Fila prioritária |
| Personalizado | Selecionável | Selecionável | Selecionável |

A WAHA oferece os três recursos acima. As ações incluem votos, alterações
de mensagens e administração de grupos. As consultas interativas, a presença,
a leitura explícita e os marcadores continuam na chamada da tela. A escolha
de um perfil não inicia sincronizações. Uma operação agendada mantém sua rota.
Cada nova captura usa a política vigente quando a mensagem local é criada.

A assinatura, a sessão e os limites são verificados no recebimento. O job
leva IDs internos e a categoria. A referência privada do conector guarda os
dados normalizados necessários, sem salvar o webhook bruto. A execução confere
caixa, geração e autor. Os dados temporários são removidos ao concluir e
expiram em 24 horas. Mantenha o autovacuum do Odoo ativo para removê-los.
Em ambientes que usam somente a manutenção externa de `contact_center_debug`,
a rotina de limpeza também remove essas referências expiradas.

Monitore falhas e pendências no painel da OCA. Confira o estado da própria
mensagem mesmo quando o job terminou. Uma tentativa incerta requer conciliação
pelo ID. Trocar de perfil não a repete. Antes de remover a extensão, resolva
os trabalhos em aberto. Revise as permissões e a capacidade do canal antes
de usar contas reais.

## Navegação e permissões

O seletor do Odoo mostra um aplicativo **Central de Atendimento**. O núcleo fornece
a raiz, sem ação fixa. Cada addon acrescenta somente os menus que oferece:

- **Atendimento** abre a caixa do operador e é a entrada padrão com a interface instalada.
- **Parear WhatsApp** vem do gestor opcional. O acesso ao menu não delega
  pareamento: a conexão ainda precisa estar autorizada para o operador.
- **Central de Atendimento / Configuração** administra caixas, marcadores e
  conflitos de endereço. Com a WAHA instalada, o mesmo perfil administra
  **Conexões** e **Servidores** da WAHA. Ao retirar o perfil, o acesso administrativo
  à WAHA também termina. Confira se outro perfil ainda o concede por herança.
  O provisionamento e a delegação de pareamento continuam independentes.
- **Técnico** exige Administração / Definições (`base.group_system`). O modo
  desenvolvedor sozinho não é uma permissão. O monitor de webhooks e suas
  consultas filtradas exigem também o módulo e os direitos de diagnóstico.

**Registros da Central** e **WhatsApp** dão acesso a consultas técnicas dos
dados já existentes; as restrições de empresa e caixa continuam valendo.
**Mensagens do Odoo** reutiliza as telas nativas e as permissões próprias
delas. São dados do Odoo, não somente conversas da Central. O addon de
interface inclui a dependência nativa `rating` para o atalho Avaliações;
o núcleo continua dependendo apenas de Mail. Nenhum pedido de avaliação
é enviado por esta configuração.

### Recebimento de grupos e retenção por caixa

Abra **Central de Atendimento → Configuração → Caixas** e escolha **Recebimento de grupos**.
O padrão de novas caixas é **Apenas selecionados**.
As escolhas dos grupos ficam salvas na caixa.

| Opção | Mensagens recebidas pela equipe |
|---|---|
| Nenhum | Nenhuma de grupos. Preserva o histórico em leitura. |
| Todos | Todos os grupos, inclusive aqueles com bloqueio salvo. |
| Apenas selecionados | Só os marcados explicitamente para receber ou responder. |
| Todos, exceto selecionados | Todos, salvo os marcados **Bloquear grupo** no Atendimento. |

Para mudar a política geral, tenha acesso à configuração da caixa.
Em caixas com diretório, é preciso também ser atendente da equipe ativa
na empresa atual e ter **Gerenciar grupos** ou, na WAHA, **Configuração**.
Abra o [Atendimento](#grupos-por-caixa) para as escolhas individuais.
Em **Todos**, os bloqueios ficam suspensos. Ao
voltar a **Todos, exceto selecionados**, eles voltam a valer. Desativar
um grupo em **Apenas selecionados** também o deixa bloqueado no modo
com exceções. A troca de política não concede permissão de resposta.

Em modos automáticos, o primeiro evento válido registra o grupo localmente,
sem consultar o provedor. O nome inicial usa o identificador do grupo, pois
o nome presente na mensagem é do participante. Para autorizar respostas,
escolha **Receber e responder** no Atendimento e confirme. Um grupo automático não
entra na seleção manual por ter histórico. **Nenhum** invalida operações
pendentes ainda sem reserva. Grupos reativados recebem eventos a partir
do novo horário de corte. Conversas diretas continuam funcionando.

Mensagens temporárias e de visualização única identificadas no evento continuam
fora do fluxo. O webhook não informa todos os atributos da listagem de grupos.
A política controla o ERP. O provedor pode ter recebido ou armazenado o arquivo
antes de enviar o evento.

Configure os quatro prazos em dias inteiros. O padrão é zero, sem prazo
próprio. As caixas começam com a expiração desligada.

| Conteúdo | Início da contagem |
|---|---|
| Mensagens diretas | Encerramento de cada atendimento |
| Mensagens de grupos | Data de cada mensagem |
| Mídias diretas | Data da mensagem, mesmo durante o atendimento |
| Mídias de grupos | Data da mensagem |

Se a mídia vencer primeiro, a legenda fica disponível. Uma mensagem vencida
perde também sua cópia de mídia, mesmo se o prazo próprio da mídia for
maior ou zero. Para preservar toda uma conversa, selecione o marcador de
proteção e aplique esse marcador à conversa. Notas internas, pendências,
originais comerciais e referências compartilhadas ficam protegidos.

Salve e use **Simular retenção**. A prévia exige participação na equipe
da caixa ativa e permissões de configuração e de agente na empresa atual.
A simulação aceita outros prazos sem gravar. Para confirmar **Ativar
expiração automática**, os valores devem coincidir com os salvos. A
exclusão é permanente, inclusive para itens antigos. **Pausar expiração**
mantém os prazos. Editar prazos ou o marcador pela configuração pausa
a limpeza até nova confirmação.

A prévia separa mensagens de itens em que só a mídia expira. A estimativa
de espaço soma os arquivos privados exclusivos no filestore uma vez.
O coletor do Odoo libera os bytes quando já não existem referências.
A limpeza usa o agendamento diário do Odoo, em transações de até 100 itens,
e mantém as chaves de deduplicação. Em instalações sem cron, executar
`env["cc.inbox"].sudo()._cron_retention()` em manutenção isolada e manter
a coleta do filestore. O diagnóstico opcional restringe novas capturas
a metadados durante a vigência da política. O prazo dos diagnósticos
anteriores continua separado.

A política é local. Não apaga conteúdo no provedor, nos aparelhos ou em
backups antigos. Antes de reabrir um backup, mantenha a base isolada,
restabeleça as políticas e reaplique as supressões. Mantenha o registro
dessas supressões fora do backup que estiver restaurando.

## Experimentar em uma base isolada

Inclua a raiz no `addons_path` e instale `contact_center_ui`. Sem conector o painel
**simula** respostas. Atribua **Central de Atendimento / Configuração** ao configurador e
**Central de Atendimento / Atendente** aos operadores. Em **Central de Atendimento → Configuração** crie
uma caixa, atribua usuários da mesma empresa e crie marcadores. No shell da base
de laboratório, com o ID da caixa criada:

```python
box = env["cc.inbox"].sudo().browse(BOX_ID)
box._receive("demo:visitor:1", "Visitante", "Olá!", "fixture-1")
env.cr.commit()
```

As conversas de atendimento usam os canais nativos com visibilidade desativada
no Discuss. Abra **Central de Atendimento** para atendê-las. O campo nativo `active`
controla a listagem padrão, não as permissões, a resolução ou o arquivo pessoal.

A caixa dá leitura e cada operador pode entrar. Convidar mantém os participantes,
transferir substitui apenas quem transfere. Sair não revoga a leitura; remover da
caixa, sim. Resolver encerra o atendimento para todos. Outra demanda no mesmo canal
prefere o último operador elegível sem reservar a conversa. Arquivar e marcar como
lida não alteram o WhatsApp. Links públicos em anexos da conversa são bloqueados.

## Buscar e organizar o atendimento

Aplique filtros em todas as conversas autorizadas da empresa atual. O painel
mostra 50 por página. Primeiro vêm as fixadas, depois as urgentes, as de
prioridade alta e as normais. Dentro de cada conjunto, valem a data da
última mensagem e o ID. **Por caixa** agrupa os resultados da mesma página. A paginação não
congela uma cópia: novas mensagens podem mudar a posição das conversas.

- A busca ignora maiúsculas e acentos. Procura no nome da conversa, no
  contato e empresa que você pode ver e na prévia da última mensagem (até
  130 caracteres), não no histórico inteiro. Não há consulta ao provedor.
- **Todas** exclui suas arquivadas e adiadas. **Minhas** exige participação ativa.
  **Na fila** mostra abertas sem participante elegível. **Resolvidas** não
  têm atendimento aberto. **Arquivadas** é uma escolha pessoal.
- **Não lidas** conta conversas para você, não mensagens. **Sem resposta**
  indica uma pendência da equipe. Uma nota pode ficar não lida sem responder
  ao cliente. A leitura aqui não envia recibo pelo WhatsApp.
- Cada contador aplica os outros filtros antes da paginação. Basta um dos
  marcadores escolhidos. As datas incluem os dias de início e fim no fuso do
  operador. Uma conversa aberta pode permanecer fora da página sem alterar
  as contagens. O acesso e a participação voltam a ser verificados.

### Ferramentas WhatsApp

- A seleção de arquivos aceita um lote. O envio é sequencial, com uma mensagem
  por item. A legenda e a citação acompanham o primeiro. Uma interrupção mantém
  o arquivo atual e os seguintes no rascunho com a chave da tentativa.
- Em conexões GOWS, configure cada recurso por rota no processo Odoo. Use
  o mesmo sufixo de 32 caracteres em maiúsculas da chave da conexão.
  Para ativar uma opção booleana, atribua `1`. As opções começam desligadas.

| Variável | Recurso |
|---|---|
| `CC_WAHA_MENTIONS_<ROTA>` | Botão @ com participantes verificados. Até 32 menções por texto em grupo autorizado. |
| `CC_WAHA_PHOTOS_<ROTA>` | Foto do contato, do grupo ou de um participante sob demanda. |
| `CC_WAHA_GROUP_ADMIN_<ROTA>` | Criar grupo com um contato, editar nome e descrição e gerenciar participantes. Exige gestor e confirmação. Nos existentes, também exige modo de resposta e administrador no provedor. |
| `CC_WAHA_INTERACTIVE_<ROTA>` | Enquete, voto, localização, contato, lista, convite e link com miniatura local. |
| `CC_WAHA_ACTIONS_<ROTA>` | Reação, edição e pedido de exclusão. |

Para `CC_WAHA_COMMUNICATION_<ROTA>`, combine valores separados por vírgula.
`presence` consulta a disponibilidade individual. `signal` sinaliza digitação,
gravação e pausa por iniciativa do operador. `seen` solicita leitura de uma
mensagem recebida identificada. Marcar como lida no Odoo continua local.
`labels` permite consultar e importar etiquetas compatíveis. `labels_add`
permite adicionar uma etiqueta com confirmação quando `labels` também está
ativo. A API substitui o conjunto. Existe conferência antes e depois da
operação, mas uma edição simultânea no celular pode conflitar.

Listas, convites e links precisam de uma mensagem anterior na conversa.
O aceite remoto e a entrada no histórico são independentes. A confirmação
da entrega depende dos eventos da sessão. Para votos, confira `poll.vote`
e `poll.vote.failed`. A ativação local não muda inscrições existentes.
Para convites, confira `event.response` e `event.response.failed`. O resumo
mostra respostas e acompanhantes, sem listar votantes. Uma falha preserva a
última resposta conhecida e sinaliza a falta de confirmação. Votos e respostas
que chegam antes do original podem aguardar até 24 horas. A aplicação exige
a conversa e o autor corretos. Em grupos, cada participante responde por si.
A edição ou revogação do original invalida o resumo.

Na ponte de desenvolvimento, instale `ops/relay_policy.py` ao lado do
relay. Mantenha as credenciais fora do código. As permissões por sessão ficam
em `features` e incluem `media_extra`, `participants`, `mentions`, `photos`,
`group_admin`, `actions`, `interactive`, `presence`, `signal`, `seen`, `labels`
e `labels_add`. Teste a política com
`python3 -B -m unittest discover -s ops -p test_relay_policy.py`.

### Ampliar a busca e salvar filtros

Ao digitar, confira os critérios ao lado de **Meus filtros**. Se a conversa
que você procura não aparecer, use **Buscar na lista principal** para retirar
os filtros e consultar todas as caixas autorizadas da empresa atual. Para
pesquisar nas outras visões, use **Buscar nas arquivadas** ou
**Buscar nas adiadas**. Cada opção
aparece quando muda o alcance da busca.

**Voltar aos filtros** reaplica os critérios anteriores com o texto atual.
Apagar o texto durante a busca ampliada também restaura os filtros. Mudar
um critério manualmente ou aplicar um filtro salvo inicia uma nova seleção.
**Limpar** retira os filtros e o texto. Nenhuma dessas ações abre uma
conversa ou envia uma resposta.

1. Escolha, por exemplo, **Minhas**, uma caixa e **Sem resposta**.
2. Abra **Meus filtros**, dê um nome à combinação e use **Salvar**.
3. Na próxima vez, abra **Meus filtros** e selecione o nome. A seleção
   usa as conversas atuais. Para remover o atalho, use a lixeira e confirme.
   Isso não exclui as conversas.

O filtro é pessoal e vale na empresa em que foi criado. Ele guarda visão,
caixa, marcadores, tipo, período, leitura e pendência. As datas são fixas.
O texto da busca, os resultados e os rascunhos ficam fora do cadastro.
Um nome já usado não sobrescreve o filtro anterior. Se uma caixa ou um
marcador deixar de estar disponível, o filtro fica indisponível até a
referência voltar a ser válida. Ainda é possível excluí-lo.

A lista de filtros é carregada apenas ao abrir **Meus filtros**. A busca
continua usando a página autorizada do painel, sem contagens para cada
filtro salvo.

## Ações da conversa e das mensagens

O botão **+** na lista inicia uma conversa. Em **⋯** ao lado da busca estão
**Atualizar** e **Sobre o aplicativo**. Confira a caixa, o serviço e o destino
junto ao contato antes de enviar. No grupo, **Enviar ao grupo** fala com todos.
A área de nota interna tem fundo distinto e usa **Anotar**. **Simular envio**
não contata o provedor.

Passe o ponteiro ou use Tab para encontrar **⋯** ao lado de uma mensagem.
Em telas de toque o botão fica visível. As ações dependem da mensagem e do
acesso atual. **Responder** cita a mensagem. **Copiar** copia o texto e
**Baixar** baixa o arquivo privado. Os controles próprios do player variam
conforme o navegador. Um horário curto com o estado substitui a data repetida.
Falhas e envios sem confirmação continuam explícitos.

**Encaminhar** cria uma cópia independente para outra conversa aberta em que
o operador participa e tem permissão para enviar. Confira o destino e a caixa
antes de confirmar. Não é um encaminhamento nativo do provedor: não envia a
autoria ou a citação original nem vincula o arquivo ao canal de origem. Uma
revogação posterior não desfaz o envio já confirmado. Sem notas internas,
anexos indisponíveis ou arquivos acima do limite normal de envio.
Usa as mesmas verificações, reserva e conciliação do envio comum.

Imagens são reduzidas pelo Odoo e carregadas quando entram na tela. Para PDFs
de até 1 MiB, a prévia usa a primeira página com o PDF.js incluído no Odoo.
Para documentos maiores ou quando a miniatura falhar, use o cartão do arquivo.
Clique para abrir a foto ou o PDF. As prévias usam a mesma autorização da
mensagem, sem URL pública, serviço externo ou nova cópia no filestore.

### Colar uma imagem

Entre na conversa de uma caixa com envio habilitado e coloque o cursor no
campo de resposta. Cole uma imagem com **Ctrl+V**, **⌘V** ou o comando
**Colar** de um navegador que forneça o arquivo. Para uma captura de tela,
não é necessário salvar um arquivo antes. Quando o navegador entrega só um
link, ele continua sendo texto. O painel não baixa a imagem pelo link.

- Uma imagem PNG ou JPEG de até 37 MiB e 20 milhões de pixels por vez.
  A captura recebe o nome `imagem-colada.png` ou `imagem-colada.jpg`.
  Ao usar **Anexar** a prévia mantém o nome escolhido.
- Confira a miniatura ou toque para ampliar. A legenda usa o rascunho
  existente e mantém a citação. Acima de 1.024 caracteres, reduza o
  texto e cole novamente. A colagem não corta a legenda.
- Se já houver arquivo, confira a nova prévia e escolha **Substituir**
  ou **Manter atual**. Esc preserva o anexo anterior. **Remover** retira o
  arquivo do rascunho e mantém o texto.
- A prévia local não cria anexos no servidor. Somente **Enviar** inicia o
  upload, com as validações da conversa e do arquivo. Nota interna, Treino,
  voz e caixas de observação não aceitam colagem de imagem.

### Respostas rápidas

Em **Configuração → Respostas rápidas**, escolha uma caixa ativa da sua equipe,
um atalho sem a barra, o título e o texto. Para cadastrar ou arquivar, o operador
precisa dos perfis **Configuração** e **Atendente** na empresa atual. Cada caixa
tem seu próprio catálogo. O atalho aceita de 1 a 40 letras, números, hífens
ou sublinhados e é salvo em minúsculas. Para reutilizar um atalho arquivado,
filtre por **Arquivadas**, reative e edite a resposta. Para outra caixa, crie
um registro separado.

Entre na conversa e digite `/` no início ou depois de um espaço. Acrescente
letras para filtrar pelo início do atalho. O botão de raio também permite
pesquisar sem mudar o rascunho. A lista mostra até oito opções com prévia.
Use ↑ ou ↓ e Enter, ou toque na opção. Esc fecha a lista. O texto entra no
cursor, no lugar do atalho. Revise e use a ação de envio ou **Anotar**.
Nenhuma macro, substituição de variáveis, consulta ao provedor ou envio
ocorre na seleção. O limite da mensagem ou legenda continua valendo.

O catálogo começa vazio.
Não importa textos globais de Mail. A leitura das respostas segue a caixa
e a empresa atual. O painel confere também a participação ao buscar e ao
inserir. Uma prévia pode ter mudado ou ter sido arquivada nesse intervalo.

### Reações, edição e exclusão

No menu **⋯** da mensagem, **Reagir** oferece 12 emojis. Escolher outro
substitui a reação da conta. **Remover reação** retira a da conta, não a de
outro participante. Toque nos emojis sob a mensagem para ver os autores.
**Esta conta** é o número conectado, não uma identificação do operador.
Uma reação assinada pode chegar antes do alvo; não abre atendimento nem
conta como resposta. A remoção prevalece em empate de horário. Não se exibe
reação sobre mensagem revogada. Não há recuperação por consulta de textos.

**Editar** altera texto sem mídia por até 15 minutos. **Apagar para todos**
pede a revogação após confirmação por até 48 horas. São limites locais desde
a criação; o provedor pode recusar antes. Ambos exigem uma saída do próprio
operador pelo painel no atendimento atual. Notas, respostas simuladas e
envios incertos não admitem essas ações. Reagir requer participação ativa
e envio autorizado, inclusive a política de resposta do grupo.

Para habilitar a **saída** das três operações por rota, valide primeiro o motor
GOWS, o recebimento assinado dos eventos de mensagem e as permissões do proxy e da
credencial. Libere somente `PUT /api/reaction` e `PUT` e `DELETE` em
`/api/{session}/chats/{chatId}/messages/{messageId}` da conta correspondente.
Defina `CC_WAHA_ACTIONS_<ROTA>=1` no processo Odoo (mesmo sufixo em
maiúsculas do HMAC). Ausente ou diferente de 1 não permite essas saídas;
isso não desliga a recepção nem altera o envio comum.

A confirmação grava uma intenção privada com chave por tentativa e resumos
do conteúdo, sem copiar o texto. A reserva após commit revalida destino,
autor e geração da conexão. O painel só altera o histórico pelo evento assinado.
O aceite HTTP não comprova alteração no aparelho. Se a confirmação não chegar,
o estado passa a incerto na próxima leitura após dois minutos. Enquanto aguarda,
o servidor impede nova tentativa da mesma família (reação ou alteração do
conteúdo) nesse intervalo, inclusive por outro atendente. Confira no
aparelho antes de iniciar outra ação. Não existe repetição automática nem
limpeza automática dos recibos e das marcas de remoção.

### Arquivos da conversa

Clique em **Arquivos** para consultar a conversa sem carregar o histórico inteiro.
As páginas têm até 24 mídias disponíveis, em ordem da mais recente para a mais
antiga. Filtre por tipo e por datas inclusivas no seu fuso horário. **Prévia**
abre o arquivo sob demanda. **Ir à mensagem** situa o envio entre até dez mensagens
anteriores e dez posteriores. **Voltar aos arquivos** mantém o recorte.
A consulta não marca a conversa como lida nem substitui o rascunho.

A lista usa o mesmo anexo privado da mensagem. Não há cópia, importação,
sincronização de agenda, busca na API externa ou prazo adicional de retenção.
Os testes de referência estão em [test_gallery.py](contact_center/tests/test_gallery.py).

## Gerenciar contato

Em uma conversa individual, **Gerenciar contato** mostra o vínculo atual.
Para alterar, entre no atendimento aberto. Busque por nome, empresa ou telefone.
A conexão WAHA pode sugerir contatos pelo telefone já confirmado do interlocutor,
sem consulta ao provedor. Um LID não é um telefone e nenhuma coincidência vincula
automaticamente. O operador ainda pode continuar atendendo sem cadastro.

- Número pessoal: selecione a pessoa. A empresa, quando houver, vem do cadastro.
- Número geral: selecione diretamente a empresa, sem criar um contato fictício.
- Com acesso de criação e escrita em Contatos, **Criar pessoa** ou **Criar empresa**
  abre o formulário do Odoo. Salvar o cadastro e confirmar o vínculo são decisões
  separadas. Desfazer um vínculo não remove o cadastro.

### Pessoa e empresa no mesmo assistente

Ao escolher ou cadastrar uma pessoa sem empresa, pesquise a empresa dela
ou use **Criar empresa**. Ao começar pela empresa, selecione uma pessoa
já vinculada, procure uma pessoa sem empresa ou use **Criar pessoa**.
O segundo cadastro é opcional. Para completar o vínculo depois, abra
**Gerenciar contato** na mesma conversa e escolha **Vincular empresa** ou
**Vincular pessoa**. Não é necessário cadastrar novamente.

Com os dois selecionados, confirme de quem é o número: **da pessoa** ou
**geral da empresa**. A confirmação de uma nova relação grava a empresa
no cadastro da pessoa (`parent_id`) e o titular escolhido na conversa, na mesma
transação. Isso requer escrita em Contatos. O Odoo pode sincronizar endereço e
dados comerciais. Voltar antes de confirmar não cria a relação proposta, mas
não desfaz alterações já salvas no formulário nativo.

O atalho não transfere pessoas entre empresas. Para evitar alterações contábeis
retroativas, um novo vínculo de empresa para uma pessoa com lançamentos
exige revisão no cadastro. Ainda é possível vincular apenas a conversa.
Uma relação que já existe não exige alterar o cadastro.

Cada conversa tem no máximo um vínculo comercial, independente do autor, do
endereço de transporte, da equipe e de outras caixas. O contato não se torna
membro do canal; as mensagens anteriores preservam a autoria original. Grupos
não têm vínculo de cliente. Cadastros inativos ou indisponíveis para o operador
não fornecem contexto; o acesso ao cadastro precisa ser revisto antes da troca.

Para extensões, `cc.inbox._commercial_context(channel_id)` retorna o contato
exato e a entidade comercial nativa como recordsets do operador, ou conjuntos
vazios quando não há vínculo utilizável. Chame no contexto do usuário e empresa
da caixa. Isso **não** concede acesso a faturas, vendas ou CRM, não confirma o
destinatário e não exporta contexto para IA. A extensão deve validar as próprias
permissões e o destino no momento da ação.

## Identidade, histórico e revisão

Telefone e LID são chaves diferentes. Somente uma associação confiável no mesmo
papel, caixa e conta pode ligá-las. Se um par chegar por edição ou exclusão,
também vale como prova. Ao aprender um endereço, a mesma transação reavalia
as atualizações antecipadas dos endereços envolvidos, não o histórico inteiro.
Um eco com ID reservado mas destinatário ainda desconhecido aguarda prova;
o ID sozinho não autoriza atribuir a mensagem ao atendente. Não há fusão de
canais nem redirecionamento automático de uma intenção a outro endereço.

Em conflito, a rota responde 409 e registra os identificadores em disputa sem
o conteúdo da mensagem. A saída é bloqueada, inclusive para reservas pendentes.
Quem ainda tem acesso pode ler e registrar notas. Em **Central de Atendimento → Configuração → Conflitos de endereço**, o usuário com **Configuração** e **Atendente**
da caixa pode conferir os vínculos e confirmar a manutenção dos destinos separados.
A decisão registra data e revisor, não reaplica eventos nem dispara um envio.
Quando os vínculos anteriores não forem confiáveis, mantenha o bloqueio; ainda
não há rotina de transferência de histórico ou de correção cadastral automática.

O método interno `_receive` admite `origin="live"` (padrão),
`origin="recovery"` para lacuna e `origin="import"` para histórico silencioso.
Não aceite a origem do cliente HTTP. Uma importação não abre atendimento,
não muda a prévia e não notifica. O horário de uma nota não resolve uma pergunta
atrasada. Falha posterior ao aceite pode devolver a pendência; confirmação de
um episódio antigo não encerra o novo. Citação sem alvo seguro não exibe corpo
fornecido pelo remetente. Edições empatadas mantêm o estado conhecido e uma
revogação tem precedência.

## WAHA · comece pela observação

Instale `contact_center_whatsapp_waha` para usar uma sessão pré-configurada. O grupo
**Central de Atendimento / Configuração** administra conexões. A leitura de
conversas exige participação como atendente na caixa. Cadastre o servidor (origem HTTPS), a caixa, sessão e JID PN
esperado do titular. Salve com os dois controles desativados. Uma conexão por
caixa; várias caixas e servidores são possíveis. Não compartilhe a sessão entre
caixas ou bancos. Use uma sessão dedicada de teste.

A ficha informa o caminho do webhook e os **nomes** de variáveis de ambiente
exclusivas da rota no processo Odoo. Nunca coloque os valores no repositório.
Após definir ou trocar as variáveis, reinicie os processos que as consomem.

- `CC_WAHA_HMAC_<ROTA>`: segredo forte e exclusivo, também no webhook WAHA.
- `CC_WAHA_URL_<ROTA>`: para saída, a origem HTTPS exata cadastrada, sem barra final.
- `CC_WAHA_API_KEY_<ROTA>`: para saída, credencial de leitura e envio restrita à
  sessão. O cliente recusa redirecionamentos e exige certificado válido.

Configure os [eventos WAHA](https://waha.devlike.pro/docs/how-to/events/)
`message.any`, `message.ack`, `message.edited`, `message.revoked`,
`message.reaction` e `message.ack.group`. Para enquetes e convites,
inclua também `poll.vote`, `poll.vote.failed`, `event.response` e
`event.response.failed`. Preserve os demais consumidores ao configurar o
provedor. Fixe o banco no proxy e no Odoo. Limite o corpo a 1 MiB, preserve
o JSON bruto assinado com HMAC SHA-512 e restrinja a origem de rede.
Proteja os logs HTTP. Nunca registre corpos, segredos ou cabeçalhos.
**Receber eventos** deixa a caixa em observação, com notas internas e sem envio.
A rota HTTP valida assinatura, sessão e titular. O fluxo normal grava diretamente no Odoo, sem gravar o JSON nem exigir
fila. Somente atualizações sem mensagem usam um registro mínimo temporariamente;
uma revogação anterior ao original mantém a marca de exclusão. Não há prazo automático.
Não ligar a uma conta operacional sem validar o tratamento de dados e retenção.

- 204: aceito, repetição ou tipo fora do escopo (inclusive grupos não autorizados).
- 403: rota, titular, sessão ou assinatura inválidos. 400, 413 e 415: dados inválidos.
- 409: conflito de identidade; sem fusão automática. 503: colisão de inserção;
  a recuperação depende de nova entrega do provedor. Não há arquivo de contingência.

### Grupos por caixa

Em **Central de Atendimento → Atendimento**, abra o grupo e use **⋮** no cabeçalho.
Confira o nome e a caixa em **Informações do grupo**, escolha a permissão
e confirme. Ler a configuração ou bloquear um grupo já cadastrado funciona
localmente. O histórico permanece. Para grupos sem conversa, abra **Grupos**
na barra lateral e selecione a caixa. A busca e os filtros se aplicam à página
atual, com até 100 grupos. Autorizados inclui as permissões explícitas.
Grupos automáticos sem decisão individual aparecem em Não configurados.

O atendente deve participar da caixa ativa na empresa atual. Na WAHA,
**Configuração** também permite gerenciar grupos nessa caixa. Para delegar
apenas a gestão de grupos, use **Central de Atendimento / Gerenciar grupos**. O conector verifica titular e destino
ao habilitar grupos novos. Listar não importa participantes nem histórico.
A configuração técnica da conexão mantém as ações específicas do provedor.

| Modo | Funcionamento |
|---|---|
| Bloquear grupo | Mantém o histórico e bloqueia respostas. Só o modo Todos permite a entrada nesse caso. |
| Só receber | Registra novas mensagens, inclusive saídas feitas por outro dispositivo. Permite notas internas, não respostas pelo painel. |
| Receber e responder | Além de receber, permite respostas reais ao grupo se a conexão permitir envio e o operador participar do atendimento. |

A primeira mensagem aceita abre a conversa. Cada caixa tem seu próprio histórico.
Só quem escreve é identificado: telefone e LID comprovados no evento vinculam
o participante a um convidado do grupo, não a um cliente ou membro do canal.
A autoria distingue IDs repetidos no mesmo grupo. Uma citação ambígua não é enviada.
Não se interpreta a leitura de uma pessoa como leitura coletiva. A recuperação de
intervalo continua exclusiva de conversas diretas.

### Recibos e participantes do WhatsApp

Nos grupos autorizados, o evento assinado `message.ack.group` permite mostrar
nas saídas as **quantidades mínimas conhecidas** por etapa. Leitura também conta
como entrega. Reprodução aparece em áudio e voz. O primeiro recibo não marca a
mensagem inteira como lida. Contabilizamos separadamente as identidades PN e
LID e usamos o maior dos dois totais, não a soma: sem prova de vínculo,
as duas formas podem representar a mesma pessoa. Uma prova posterior pode
unificar estados. Não se infere o público anterior pelos integrantes atuais.

A evidência individual fica em tabela privada por grupo e referência da saída,
com identificadores derivados por mensagem e sem o nome do leitor. Isso não
anonimiza o dado. Não há expurgo automático, inclusive para recibos antes do eco.
O resumo não cria convidados nem abre atendimentos.

**Participantes do WhatsApp** é uma consulta pontual da equipe da caixa, não um
convite a atendentes. Requer acesso de leitura à rota
`GET /api/{session}/groups/{id}/participants/v2` e verificação do titular.
Nomes já observados no grupo ou identificadores mascarados e papéis são
reutilizados por 15 minutos. Falhas suspendem a consulta por um minuto.
O prazo indica validade, não expurgo: a projeção é substituída na próxima
consulta e invalidada por alteração de política. Buscar na lista é local.
Não há importação de agenda, remoção nem inclusão de integrantes.

### Mídia no painel

- A captura admite até 127 MiB por arquivo. O evento assinado deve identificar
  o arquivo da sessão e trazer o SHA-256. A mensagem e a legenda continuam
  acessíveis quando o tamanho, o tipo ou a disponibilidade impedem a captura.
  Mídia temporária ou de visualização única identificada fica fora do histórico.
- O botão **Anexar** admite até 37 MiB por arquivo. Tipos aceitos incluem
  JPEG, PNG, PDF, OGG, MP3, M4A, MP4, GIF, figurinha WebP de até 512 × 512 e
  500 KiB, TXT, CSV, Office, OpenDocument, ZIP, RAR e 7z. Documentos de escritório
  e compactados são baixados sem descompactação no servidor. A verificação
  de formato não substitui antivírus. Uma nota de vídeo usa um MP4.
- A legenda aceita até 1.024 caracteres, exceto em voz, nota de vídeo e
  figurinha. **Gravar voz** requer HTTPS e permissão do microfone. Pare e ouça
  antes de enviar. O gravador para após dois minutos.
- **Armazenamento:** anexo privado do canal, não do usuário ou da fatura.
  A abertura revalida o acesso à caixa. A revogação remove o anexo da mensagem,
  sem apagar originais comerciais. O filestore nativo pode compartilhar os
  bytes idênticos na mesma base. Não há expurgo automático de conversas.
- **Transporte GOWS:** habilite GET de `/api/files/<sessão>/<ID>.<ext>` e
  POST de `/api/sendImage`, `/api/sendFile`, `/api/sendVoice`, `/api/sendVideo`
  e `/api/sendSticker` na origem
  já autorizada. Nunca se usa o host da URL recebida. Configure o proxy para
  multipart de 38 MiB apenas em `/contact-center/media/send` e JSON de até
  50 MiB na saída. Os tetos de arquivo deixam margem para Base64 e metadados
  nas chamadas JSON e no gRPC de 128 MiB. Cada provedor e tipo de mídia pode
  impor limites menores. Confira também memória, timeouts e espaço livre.
  O motor deve preservar o ID reservado e aceitar a conversão de voz quando
  necessária. Confira esses pontos no motor de destino antes do uso real.
- **Ciclo:** uma tentativa de captura após confirmar a mensagem, sem manter o
  bloqueio da conversa durante o HTTP. No modo direto, o worker
  ainda atende a requisição durante a captura. Em falha, o histórico indica a
  indisponibilidade. Uma captura interrompida aparece como indisponível
  na próxima leitura após cinco minutos. A conferência de textos não recupera
  anexos, nem tenta baixar arquivos antigos.

### Conferir intervalo e recuperar mensagens

Em **Central de Atendimento → Configuração → Conexões**, abra a conexão e clique em
**Conferir intervalo**. O operador precisa de **Configuração** e acesso
à caixa ativa da empresa atual. A conexão deve estar habilitada e ter
credencial de leitura da sessão. A permissão de envio é independente.

1. Selecione um intervalo passado de até uma hora. O padrão é de 30 minutos.
   **Conferir** consulta o histórico sem baixar arquivos ou gravar mensagens.
   Se a consulta atingir 100 registros brutos, reduza o intervalo. Os limites
   incluem as duas extremidades e permitem sobreposição.
2. Confira as diferenças. **Só na WAHA** indica candidatos à recuperação.
   **Só no Odoo** conta textos locais ausentes do histórico retornado.
   Diferenças de relógio ou de retenção também podem explicar ausências.
3. **Recuperar mensagens** consulta o intervalo novamente. Mudança de rota,
   resultado ou seleção de mídia exige outra prévia. A ação aplica textos
   e confirmações e solicita até uma captura de mídia direta recebida em
   falta. Confira o resultado na conversa. Se houver outros arquivos, faça
   nova conferência. Conflitos de endereço vão para revisão. Perguntas sem
   resposta podem voltar à fila. Nenhuma mensagem é enviada ao cliente.
4. O download de mídia exige tamanho e resumo SHA-256 válidos. A captura
   verifica a identidade do operador, a sessão, o remetente, a data, o ID
   e os bytes. Reutiliza o mecanismo privado de captura após a confirmação
   do banco ou pela fila configurada. Falha na captura fica visível na
   mensagem. A presença do registro não garante que o arquivo está disponível.
   Erros transitórios na consulta individual ou no download podem habilitar
   uma tentativa manual do administrador em até 24 horas. O acesso original
   precisa continuar válido. A mídia no provedor pode expirar antes.

Somente conversas diretas. Ficam de fora arquivos enviados, mensagens
temporárias e de visualização única. A captura respeita o prazo ativo de
mídia direta mesmo em conversa com marcador de proteção. Preserva revogações
e exclusões locais. A recuperação depende do histórico disponível no GOWS.
Um texto ausente das duas origens não pode ser reconstruído. Não há cron
adicional, leitura marcada no provedor ou reenvio automático.

### Gestão opcional

Instalar o gestor, por si só, **não cria nem conecta sessões**. As ações de
**Central de Atendimento / Provisionamento da WAHA** usam segredos externos adicionais:

- `CC_WAHA_ADMIN_KEY_<ROTA>`: consulta e criação de sessão.
- `CC_WAHA_CONTROL_KEY_<ROTA>`: controle restrito da sessão, consulta e QR.
- `CC_WAHA_CALLBACK_ORIGIN`: origem HTTPS do Odoo receptor, sem caminho.

Crie a conexão desativada e salve-a antes de definir as variáveis. No formulário,
**Provisionar** cria a sessão parada com o marcador de rota, assinatura HMAC
e os seis eventos de mensagem. Com `CC_WAHA_INTERACTIVE_<ROTA>=1`, inclui
também os quatro eventos de enquetes e convites. Se a resposta falhar, o
gestor confere o estado por GET. Para reconhecer a sessão, verifica o
nome, o marcador e o webhook esperados. **Iniciar para
parear** inicia uma sessão gerida parada. Não há exclusão ou desconexão
automática. Mudanças de configuração remota exigem revisão.

Em **Autorizar pareamento** selecione operadores internos da caixa. **Parear
WhatsApp → Verificar → Exibir QR Code** só funciona para sessões autorizadas
em espera. O QR não é anexo: a tela descarta a imagem ao sair, ao perder acesso
na próxima consulta ou após 20 segundos. Ocultar a imagem não invalida uma
cópia já obtida nem substitui a expiração no provedor. **Conferir e habilitar
recepção** exige o titular esperado e inicia somente observação. Use credenciais
com o mínimo de permissões no servidor ou proxy.

### Autor técnico de outro dispositivo

Na ficha da conexão WAHA, **Autor técnico** é opcional. Para um número
individual, selecione um atendente ativo da caixa. Se a linha for compartilhada
e não houver um nome apropriado, deixe em branco. Isso não distribui
conversas nem concede acesso à caixa.

Para uma saída nova marcada pelo GOWS como `app`, com o remetente compatível
com a conta conectada, o painel mostra **Outro dispositivo** e o nome configurado
na data da mensagem. O nome é uma atribuição técnica, não identificação do ser
humano: inclusive outra integração vinculada ao mesmo número pode produzir esse
sinal. Sem vínculo válido, a mensagem permanece no histórico sem nome. Uma saída
da API sem intenção local ou de origem desconhecida não recebe esse atendente.

O autor fica gravado no campo nativo da mensagem como o parceiro do usuário.
Não é criada uma pessoa técnica. A indicação não altera o remetente de um
envio do painel, não inclui participantes e não define o último atendente
para retorno. Mudar o campo não renomeia mensagens anteriores; mensagens
recuperadas anteriores ao vínculo atual não são atribuídas retroativamente.

### Iniciar conversa pelo painel

**Nova conversa** aparece para atendentes com acesso a uma caixa que permite
envio real. Escolha a caixa, informe o número completo com DDI e DDD e clique
em **Conferir e abrir**. A consulta é pontual: valida a sessão, o titular e
o telefone no provedor. Não adicione nem remova dígitos por tentativa.
Se o provedor devolver apenas um LID sem comprovar o número ou informar
outro telefone, a ação não prossegue. Um conflito entre vínculos existentes
é encaminhado à revisão.

O atendente entra na conversa existente ou inicia uma nova ocorrência na
mesma caixa. Abrir não grava um texto fictício, não cria um cliente no ERP
e não envia nada. Revise a identificação e a caixa antes de usar **Enviar**. Para responder a uma conversa em curso, basta entrar nela;
não há nova consulta de número a cada resposta.

### Saída e conciliação

**Permitir envio real** autoriza os participantes ativos a enviar a clientes.
Só habilite após conferir a rota. Notas e comentários fora do painel nunca
disparam envio. A tela diferencia simulação, observação e envio ativo.

1. A mensagem é a intenção. A chave do rascunho impede repetir a mesma operação.
   Rollback não dispara envio. Não se reutiliza a chave com outro conteúdo.
2. Após o commit, confira sessão WORKING e titular, gere o ID nativo em
   `GET /api/{session}/new-message-id` e revalide participação, conta, episódio e
   destino. A reserva fica confirmada antes do POST de texto ou mídia.
3. **Pendente** ainda não fez POST e permite retomada validada pelo autor quando não há agendamento ativo.
   **Envio incerto** já reservou ID: não repetir; **Verificar envio** consulta
   somente o ID e exige correspondência de conversa e direção. Ausência no
   provedor não prova que o cliente não recebeu. O autor que continua autorizado
   na caixa pode consultar um envio incerto mesmo após resolver, sem reabrir. Reconfigurar a conexão invalida
   a rota anterior. Evite trocas com envios em andamento.
4. Aceite HTTP não equivale a entrega. Eco, ACK e resposta usam o mesmo ID no
   contexto da conta, conversa e direção; não há correspondência por texto.
   Recibos atrasados não reduzem leitura para entrega. O eco do aparelho não
   é resposta humana atribuída a um operador por suposição.

O contrato de referência é GOWS 2026.11.1, não uma garantia sobre outros motores.
No modo direto a saída ocorre após o commit. A transação de negócio já foi encerrada quando o worker inicia a chamada HTTP. Não há reenvio automático nem dependência da OCA.

### Diagnóstico opcional em desenvolvimento

Instale `contact_center_debug` apenas em ambiente de desenvolvimento. Os módulos
de atendimento não dependem dele. Conceda **Central de Atendimento / Diagnóstico de webhooks**
somente ao administrador de sistema que também configure a WAHA e seja agente
das caixas autorizadas. Em **Central de Atendimento → Configuração → Conexões**,
escolha um nível por conexão. Veja **Central de Atendimento → Técnico → Webhooks · Diagnóstico**.

| Nível | O que fica no Odoo |
|---|---|
| Desativado | Nada novo. Não apaga as capturas anteriores. |
| Erros | Metadados de falhas ou tentativas revertidas. |
| Básico | Metadados das tentativas, resultado, duração e referências internas quando disponíveis. |
| Completo | Também identificação do interlocutor, JSON permitido e dados normalizados antes do processamento. |

A captura é do webhook de entrada, não de todo o tráfego HTTP. A duração mede
o processamento do controlador, sem o custo de persistir o diagnóstico. Uma
repetição cria outro diagnóstico, não outra mensagem. Uma atualização de estado
não significa que uma pessoa leu a mensagem. O diagnóstico é de melhor esforço,
não serve de fila, backup ou mecanismo de reenvio. A gravação ocorre em cursor
separado após commit ou rollback da requisição. Não cobre falhas antes do
controlador, queda do processo, indisponibilidade do banco ou rejeições 403.

Em modo completo, baixe o JSON higienizado em gzip na aba **Webhook**. O arquivo
inclui binários presentes no próprio evento; a prévia é limitada a 32.000
caracteres. Não há download de mídia externa nem aumento do limite de entrada
de 1 MiB. Não são coletados cabeçalhos HTTP, URL da rota ou segredos de
configuração. Campos técnicos sensíveis são filtrados. **Texto e binários podem
conter dados pessoais ou segredos enviados pelo próprio usuário.** Não publique
a captura. Grupos não autorizados, conteúdo efêmero identificado e eventos de
sessão ficam sem arquivo. Um bloqueio de tamanho da tabela a partir de 10 GiB
suspende novos arquivos completos, não os metadados nem a recepção.

Os dados ficam na própria tabela, sem anexos no filestore. A ação agendada
do módulo remove diariamente os diagnósticos com mais de **30 dias** desde o
registro local, em todos os níveis. Se o executor de cron estiver desligado,
execute exclusivamente `env["cc.debug.event"].sudo()._purge()` e confirme a
transação em manutenção diária. Não confundir essa rotina com retenção de
mensagens ou documentos. Cópias descarregadas e backups têm ciclo próprio.

### Atualização do painel

Uma nova entrada direta com nome pode completar um rótulo provisório, sem
atribuir parceiro, trocar autor ou baixar a agenda. A verificação de uma saída
já entregue, lida ou reproduzida apenas atualiza a visão local do remetente
autorizado. O painel volta a consultar o Odoo quando recupera foco ou conexão e
faz uma conferência local pontual após envio ainda não confirmado. Não há
consulta periódica à WAHA.

### Integridade e permissões

O núcleo vincula os visitantes da Central à caixa. O conector WAHA faz o
mesmo com autores de grupos. Visitantes externos à Central seguem as
regras nativas do Mail.

- Em eventos de texto da WAHA, conteúdo identificado como temporário ou de
  visualização única não entra no histórico. Uma resposta ainda não reservada
  que perdeu a citação falha sem POST. Uma tentativa incerta não é reenviada.
- A consulta de grupos e a verificação de telefone revalidam a participação da
  caixa após a consulta externa. No gestor, a configuração da sessão deve
  indicar assinatura HMAC. A presença da configuração não comprova o segredo;
  a assinatura continua sendo verificada em cada webhook.
- Uma nova mensagem invalida a confirmação de resolução anterior. Rascunhos
  não são descartados por um erro de validação recuperável. Uma perda de
  acesso continua invalidando o painel e os dados em memória.

### Atualização de recibos pelo bus

Em um recibo positivo de saída direta já aceita e sem pendências, o bus emite
apenas `cc.receipt` sem dados. O painel consulta os estados das saídas
carregadas ainda elegíveis, em blocos de até 500 IDs, sob as permissões atuais.
Sem mensagens elegíveis não há consulta. O aviso geral `cc.refresh` prevalece
se houver texto, mudança do atendimento, filtro, reconexão ou alteração de
acesso. Se o alvo sumir ou mudar de escopo, o painel descarta o resultado
parcial e revalida a conversa. Falhas de permissão limpam o painel.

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
| Evento novo | [gows.py](contact_center_whatsapp/waha/gows.py) normaliza, [events.py](contact_center_whatsapp/waha/events.py) aplica | [Autoria, ordem e endereço](contact_center_whatsapp_waha/tests/test_waha.py) |
| Alterar mensagem | [actions.py](contact_center_whatsapp/waha/actions.py) e [reactions.py](contact_center_whatsapp/waha/reactions.py) | [Reserva e autorização](contact_center_whatsapp_waha/tests/test_actions.py) e [reações antes do original](contact_center_whatsapp_waha/tests/test_reactions.py) |
| Grupo | [receipts.py](contact_center_whatsapp/waha/receipts.py) para o passado; [participants.py](contact_center_whatsapp/waha/participants.py) para a lista atual | [Recibo individual](contact_center_whatsapp_waha/tests/test_groups.py) e [consulta pontual](contact_center_whatsapp_waha/tests/test_participants.py) |

A caixa determina quem lê; o episódio determina quem pode responder. O bus
avisa, mas não autoriza. A lista de arquivos não consulta o provedor. O ACK
direto positivo de uma saída já aceita só atualiza a mensagem quando não há
delta pendente para conciliar. Outras transições podem afetar a fila e
precisam da resolução completa. O recibo de grupo não promove o estado coletivo.

## Testes

Com a extensão instalada, inclua a tag `/contact_center_queue_job`. Para
medir a lista, use [panel.py](ops/bench/panel.py) somente numa base vazia
e descartável de nome `cc_bench_*` com os addons do roteiro abaixo. O script
confirma os dados sintéticos no banco para que quatro leitores possam
conferir as mesmas conversas. Descarte a base depois da medição.

```sh
odoo-bin shell -d cc_bench_panel --no-http --max-cron-threads=0 < ops/bench/panel.py
```

Em base descartável, com agendamentos e comunicações externas isolados:

```sh
odoo-bin -d cc_test -i account,contact_center_ui,contact_center_whatsapp_waha \
  --without-demo=all --max-cron-threads=0 --stop-after-init --test-enable \
  --test-tags /contact_center,/contact_center_ui,/contact_center_whatsapp_waha
```

Para incluir a gestão opcional, adicione `contact_center_waha_manager` à lista
de instalação e `/contact_center_waha_manager` às tags. Para incluir o diagnóstico, acrescente
`contact_center_debug` e `/contact_center_debug`, respectivamente. Os testes usam respostas
simuladas; não exigem uma conta WhatsApp.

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
