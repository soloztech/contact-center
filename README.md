# Central de Atendimento para Odoo

**Atenda pelo WhatsApp e consulte cotações, pedidos e faturas na mesma tela.**
Cada equipe vê as caixas autorizadas, acompanha o histórico e pode transferir uma conversa sem pedir que o cliente repita o que já informou.

**Disponível hoje** · WhatsApp com WAHA, WuzAPI ou Evolution API. [WhatsApp oficial, Telegram, Instagram Direct, Messenger e e-mail estão em planejamento.](#canais-planejados)

**Odoo 18.0** · [16.0](https://github.com/soloztech/contact-center/tree/16.0) / [18.0](https://github.com/soloztech/contact-center/tree/18.0) · Alpha · [AGPL-3.0](LICENSE)

[Ver vídeo em MP4 · 40 s](https://raw.githubusercontent.com/soloztech/contact-center/18.0/docs/atendimento.mp4) · [Ver imagem](docs/atendimento.jpg) · [Comparar provedores](#recursos-por-provedor) · [Módulos e dependências](#módulos-e-dependências) · [Guia de configuração](docs/guia.md)

[![Atendimento no Odoo 18. A atendente localiza a cliente, consulta a cotação, responde e registra uma nota interna.](docs/atendimento.gif)](https://raw.githubusercontent.com/soloztech/contact-center/18.0/docs/atendimento.mp4)

*Demonstração no Odoo 18 em modo de treino. Todos os dados são fictícios. A gravação mostra a interface com as integrações comerciais instaladas.*

## O que sua equipe pode fazer

- **Organizar a fila.** Filtre por atendente, caixa ou marcador. Salve as buscas frequentes e acompanhe as conversas sem resposta.
- **Atender em conjunto.** Convide colegas, transfira o atendimento e registre notas que só a equipe pode ler.
- **Ganhar tempo nas respostas.** Use atalhos, cole imagens e retome um rascunho depois de consultar outra conversa.
- **Consultar o ERP.** Vincule uma oportunidade, abra um pedido ou confira uma fatura. O Odoo verifica as permissões de cada documento.

## Como começar

1. Escolha a branch da sua versão do Odoo, inclua a raiz do repositório em `addons_path` e atualize a lista de aplicativos.
2. Instale **Central de Atendimento – Caixa de entrada** (`contact_center_ui`). Defina os perfis **Configuração** e **Atendente**, crie uma caixa e inclua a equipe.
3. [Experimente o painel em uma base isolada](docs/guia.md#experimentar-em-uma-base-isolada). Uma caixa nova sem conexão permite simular respostas.
4. Para atender pelo WhatsApp, instale o módulo do provedor. Em **Configuração → Servidores**, crie o servidor e a conexão. Confira o titular e o recebimento antes de habilitar a saída.

## Módulos

| Módulo | Para que serve |
|:---|:---|
| [`contact_center`](contact_center/README.rst) | Organize o trabalho por caixa e preserve o histórico de cada cliente, mesmo quando a equipe muda. |
| [`contact_center_ui`](contact_center_ui/README.rst) | Reúna as conversas em uma tela e consulte os dados do cliente sem interromper a resposta. |
| [`contact_center_whatsapp`](contact_center_whatsapp/README.rst) | Use a mesma caixa de entrada com diferentes serviços de WhatsApp. A equipe mantém o histórico ao trocar a rota de saída. |
| [`contact_center_whatsapp_waha`](contact_center_whatsapp_waha/README.rst) | Atenda pelo WhatsApp com mensagens de voz, listas de opções, enquetes e convites de calendário. |
| [`contact_center_whatsapp_wuzapi`](contact_center_whatsapp_wuzapi/README.rst) | Conecte uma instância WuzAPI e atenda clientes e grupos pelo painel do Odoo. |
| [`contact_center_whatsapp_evolution`](contact_center_whatsapp_evolution/README.rst) | Atenda pelo Odoo com uma instância Evolution API baseada em Baileys. |
| [`contact_center_waha_manager`](contact_center_waha_manager/README.rst) | Permita que o responsável por uma conta conecte seu aparelho sem receber as credenciais do servidor. |
| [`contact_center_crm`](contact_center_crm/README.rst) | Ligue cada conversa à oportunidade certa e dê ao vendedor o contexto da negociação. |
| [`contact_center_sale`](contact_center_sale/README.rst) | Consulte cotações e pedidos durante a conversa e compartilhe a proposta certa com o cliente. |
| [`contact_center_account`](contact_center_account/README.rst) | Consulte faturas do cliente e compartilhe documentos de cobrança com confirmação de destino. |
| [`contact_center_queue_job`](contact_center_queue_job/README.rst) | Escolha quais operações podem aguardar na fila do Odoo e quais devem ser processadas imediatamente. |
| [`contact_center_debug`](contact_center_debug/README.rst) | Investigue webhooks por caixa, conexão e provedor em um ambiente de testes. |

## Módulos e dependências

Cada recuo indica uma dependência direta. Por exemplo, `contact_center_sale` depende de `contact_center_ui` e de `sale`. Os nomes entre parênteses indicam dependências adicionais do Odoo ou da OCA. Os quatro módulos marcados como **planejado** ainda não podem ser instalados.

```text
contact_center (mail)
├── contact_center_ui (rating)
│   ├── contact_center_crm (crm)
│   ├── contact_center_sale (sale)
│   └── contact_center_account (account)
├── contact_center_whatsapp (web)
│   ├── contact_center_whatsapp_waha
│   │   └── contact_center_waha_manager (web)
│   ├── contact_center_whatsapp_wuzapi
│   ├── contact_center_whatsapp_evolution
│   └── contact_center_whatsapp_official   [planejado]
├── contact_center_email                   [planejado]
├── contact_center_telegram                [planejado]
├── contact_center_meta                    [planejado]
├── contact_center_debug
└── contact_center_queue_job (queue_job da OCA)
```

- **Núcleo e painel.** O núcleo controla caixas, acessos, histórico e rotas. O painel reúne as conversas. Cada integração comercial acrescenta os documentos do aplicativo correspondente e respeita as permissões do Odoo.
- **WhatsApp.** A ponte compartilha as regras de envio, mídia e recibos. Instale a ativação de cada provedor que utilizar. A gestão de sessões é opcional e específica da WAHA.
- **Diagnóstico.** Depende apenas do núcleo. No ambiente de testes, habilite a captura por conexão e filtre os eventos por provedor. O conector decide quais detalhes adicionais podem ser exibidos.
- **Fila de tarefas.** A integração com `queue_job` da OCA permite processar operações em segundo plano, independentemente do provedor.

### Canais planejados

| Canal | Como se encaixa na Central |
|:---|:---|
| [WhatsApp oficial](contact_center_whatsapp_official/README.rst) | Usará a mesma ponte dos outros provedores de WhatsApp, com uma única saída ativa por caixa e número. |
| [Telegram](contact_center_telegram/README.rst) | Conectará um bot diretamente ao núcleo e usará as filas e permissões da Central. |
| [Instagram Direct e Messenger](contact_center_meta/README.rst) | Compartilharão a integração com a Meta, mantendo os contatos de cada canal separados. |
| [E-mail](contact_center_email/README.rst) | Usará os servidores de e-mail e os aliases do Odoo para receber e responder pela Central. O núcleo já utiliza `mail` para o histórico. |

## Recursos por provedor

**✓** disponível no módulo · **✓¹** exige configuração adicional · **—** indisponível no painel nesta versão.

A tabela descreve o que a Central implementa com WAHA/GOWS, WuzAPI e Evolution API/Baileys.
O que aparece para cada pessoa depende da conexão, das permissões e do tipo de conversa.
As linhas de envio descrevem ações iniciadas no Odoo.

| Recurso | WAHA | WuzAPI | Evolution API |
|:---|:---:|:---:|:---:|
| Iniciar conversa e enviar texto | ✓ | ✓ | ✓ |
| Responder com citação de texto | ✓ | ✓ | ✓ |
| Encaminhar por cópia | ✓ | ✓ | ✓ |
| Enviar imagens, vídeos e documentos | ✓ | ✓ | ✓ |
| Enviar arquivo de áudio | ✓ | ✓ sem legenda | ✓ |
| Enviar mensagem de voz | ✓ | — | ✓ sem citação |
| Enviar GIF, figurinha ou vídeo circular | ✓ | — | — |
| Receber atualizações de entrega | ✓ | ✓ | ✓ |
| Reagir em conversa individual | ✓¹ | ✓ | ✓ |
| Editar ou solicitar exclusão de mensagem enviada | ✓¹ | — | — |
| Receber mensagens de grupos autorizados | ✓ | ✓ | ✓ |
| Consultar participantes de grupos | ✓ | ✓ | ✓ |
| Mencionar participantes | ✓¹ | ✓ | ✓ |
| Consultar foto de perfil | ✓¹ | ✓¹ | ✓¹ |
| Criar grupos e gerenciar participantes no WhatsApp | ✓¹ | — | — |
| Criar enquete de escolha única | ✓¹ | ✓ em grupos | ✓ |
| Criar enquete de múltipla escolha | ✓¹ | — | ✓ |
| Votar e acompanhar resultados pelo painel | ✓¹ | — | — |
| Enviar lista interativa ou convite de calendário | ✓¹ | — | — |
| Enviar localização ou cartão de contato | ✓¹ | — | — |
| Ver a prévia de um link HTTPS no editor | ✓ | ✓ | ✓ |
| Enviar link com prévia | ✓¹ | ✓ nativa | ✓ nativa |
| Personalizar o cartão de um link | ✓¹ | — | — |
| Consultar presença e sinalizar digitação | ✓¹ | — | — |
| Consultar etiquetas do WhatsApp | ✓¹ | — | — |
| Conferir e recuperar histórico individual recente | ✓ | ✓ | ✓ |
| Recuperar um anexo recebido em conversa individual | ✓ | Até 24 h | Até 24 h |
| Recuperar um anexo recebido em grupo | ✓ | — | — |
| Parear pelo Odoo | ✓ com gestor | — | — |

¹ Habilite os recursos opcionais na conexão ou no processo Odoo. O envio de listas, convites e cartões WAHA requer mensagem anterior. WuzAPI e Evolution podem gerar a própria prévia. Confira os votos desses dois provedores no WhatsApp.

A leitura automática de um único link HTTPS pode consultar o site enquanto você digita, antes do envio. Evite links de uso único. O parâmetro `mail.link_preview_throttle` em `0` desativa a consulta pelo Odoo.

A recuperação depende do histórico e dos arquivos ainda disponíveis no serviço. Uma mensagem presente pode estar sem o anexo. Confira o resultado antes de repetir uma operação.

## Suporte e contribuição

Consulte o [guia de configuração e uso](docs/guia.md) e a [política de retenção](ops/retention.md).
Ao [relatar um problema](https://github.com/soloztech/contact-center/issues), informe a série do Odoo, os módulos instalados e os passos para reproduzir com dados fictícios. Omita telefones, credenciais e conteúdo de conversas.

Desenvolvido pelos colaboradores do projeto Central de Atendimento. A instalação de um módulo de WhatsApp requer acesso ao serviço correspondente.
