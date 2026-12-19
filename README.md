# Contact Center para Odoo · 0.8.1 Alpha

Projeto iniciado em 27/10/2026. Reescrita gradual e independente do legado.
Use a branch da sua série, `16.0` ou `18.0`. **Em homologação. Não instale
por cima de uma base com os módulos antigos de mesmo nome.**
O projeto não depende do repositório anterior em tempo de execução.

**Alpha:** contrato e recursos em desenvolvimento. O prefixo do manifesto identifica o
Odoo: `16.0.0.8.1` ou `18.0.0.8.1` para o mesmo produto `0.8.1`. A indicação de
maturidade não desativa os envios de uma caixa real.

### Transição da numeração anterior

A numeração 1.x desta reescrita foi usada em desenvolvimento, não representa
uma versão estável. As instalações já atualizadas com núcleo 1.7.0, conector
1.7.0 e demais módulos instalados da mesma entrega (gestor 1.6.0) podem fazer
a transição com atualização explícita (`-u`) dos módulos instalados em conjunto.
O número é menor: não dependa da detecção automática de atualização nem altere
o banco manualmente. Verifique em uma cópia as versões, o histórico e os anexos.

Se estiver em uma revisão anterior da **reescrita**, complete antes as migrações
da última árvore com numeração antiga da sua série ([16](https://github.com/soloztech/contact-center/commit/abae558caf2392d19b209015fa6ad6f3a9bb7d1b),
[18](https://github.com/soloztech/contact-center/commit/17fb140a8639c5adb29c1e90bed67636f5beef97)). Os scripts foram renumerados para que não se
repitam na futura 1.0. Não há conversão automática do legado.

| Addon | Responsabilidade |
|---|---|
| `contact_center` | Caixas, participação em canais nativos, episódios, permissões, aliases e histórico em Mail. |
| `contact_center_ui` | Painel OWL, filtros, convites, transferências, notas, marcadores e arquivo pessoal. |
| `contact_center_waha` | Conector opcional de texto e mídia em conversas diretas e grupos autorizados GOWS: entrada, saída, citação, edição e revogação recebidas, recibos e conciliação por ID. |
| `contact_center_waha_manager` | Extensão opcional: provisionamento de sessão, pareamento delegado e verificação do titular. |
| `contact_center_debug` | Monitor opcional de webhooks para desenvolvimento. Requer o conector WAHA, não o gestor. Desativado por conexão inicialmente. |

## Navegação e permissões

O seletor do Odoo mostra um aplicativo **Contact Center**. O núcleo fornece
a raiz, sem ação fixa. Cada addon acrescenta somente os menus que oferece:

- **Atendimento** abre a caixa do operador e é a entrada padrão com a interface instalada.
- **Parear WhatsApp** vem do gestor opcional. O acesso ao menu não delega
  pareamento: a conexão ainda precisa estar autorizada para o operador.
- **Configuração** reúne caixas, marcadores e conflitos de endereço; com o
  perfil do conector também há **Conexões** e **Servidores**. O provedor é
  definido uma vez no servidor. A conexão herda o provedor, sem duplicá-lo.
  Hoje apenas WAHA está disponível. Pareamento e grupos continuam no conector.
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

**Atualização:** atualizar juntos os módulos instalados da
família, inclusive o gestor e o diagnóstico se presentes. Não instalar
os opcionais só para obter os menus. Os IDs de atendimento, configuração,
pareamento e webhooks existentes são preservados.

### Simular retenção

Em **Configuração → Caixas**, abra a caixa e clique em **Simular retenção**.
É necessário ter configuração e acesso de agente na caixa ativa da empresa atual.
O histórico dos grupos é avaliado por data da mensagem (7, 30 ou 90 dias);
nas diretas vale o encerramento do atendimento a que a mensagem pertence
(12 ou 24 meses). Um marcador opcional preserva a conversa inteira no cenário.
Notas internas, revogações, envios a conferir e datas sem comprovação ficam de fora.
Quando disponível ao usuário técnico, a contagem de edições sem mensagem original
aparece separadamente.

A soma lógica considera anexos privados do canal ligados apenas àquela mensagem.
A estimativa do filestore conta cada arquivo uma vez entre as duas classes, se
todos os registros de anexo com o mesmo caminho estiverem no conjunto. Não prevê
o espaço recuperável na base, em backups ou armazenamento externo. A simulação
não grava prazos, não altera o histórico e não executa exclusões.

## Experimentar em uma base isolada

Inclua a raiz no `addons_path` e instale `contact_center_ui`. Sem conector o painel
**simula** respostas. Atribua **Contact Center / Configuration** ao configurador e
**Contact Center / Agent** aos operadores. Em **Contact Center → Configuração** crie
uma caixa, atribua usuários da mesma empresa e crie marcadores. No shell da base
de laboratório, com o ID da caixa criada:

```python
box = env["cc.inbox"].sudo().browse(BOX_ID)
box._receive("demo:visitor:1", "Visitante", "Olá!", "fixture-1")
env.cr.commit()
```

As conversas de atendimento usam os canais nativos com visibilidade desativada
no Discuss. Abra **Contact Center** para atendê-las. O campo nativo `active`
controla a listagem padrão, não as permissões, a resolução ou o arquivo pessoal.
Ao atualizar uma instalação desta reescrita, atualize também `contact_center`
com `-u` para ocultar os canais já existentes sem apagar as mensagens.

A caixa dá leitura e cada operador pode entrar. Convidar mantém os participantes,
transferir substitui apenas quem transfere. Sair não revoga a leitura; remover da
caixa, sim. Resolver encerra o atendimento para todos. Outra demanda no mesmo canal
prefere o último operador elegível sem reservar a conversa. Arquivar e marcar como
lida não alteram o WhatsApp. Links públicos em anexos da conversa são bloqueados.

## Buscar e organizar o atendimento

Aplique filtros em todas as conversas autorizadas da empresa atual. O painel
mostra 50 por página, por último movimento e ID, com as conversas vazias no
fim. **Por caixa** agrupa os resultados da mesma página. A paginação não
congela uma cópia: novas mensagens podem mudar a posição das conversas.

- A busca ignora maiúsculas e acentos. Procura no nome da conversa, no
  contato e empresa que você pode ver e na prévia da última mensagem (até
  130 caracteres), não no histórico inteiro. Não há consulta ao provedor.
- **Todas** exclui suas arquivadas. **Minhas** exige participação ativa.
  **Na fila** mostra abertas sem participante elegível. **Resolvidas** não
  têm atendimento aberto. **Arquivadas** é uma escolha pessoal.
- **Não lidas** conta conversas para você, não mensagens. **Sem resposta**
  indica uma pendência da equipe. Uma nota pode ficar não lida sem responder
  ao cliente. A leitura aqui não envia recibo pelo WhatsApp.
- Cada contador aplica os outros filtros antes da paginação. Basta um dos
  marcadores escolhidos. As datas incluem os dias de início e fim no fuso do
  operador. Uma conversa aberta pode permanecer fora da página sem alterar
  as contagens. O acesso e a participação voltam a ser verificados.
- Ao atualizar, recarregue o navegador. Chamadas antigas sem filtros mantêm a
  janela de até 500 itens; a interface nova envia filtros mesmo quando vazios.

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
vídeos, anexos indisponíveis ou arquivos acima do limite normal de envio.
Usa as mesmas verificações, reserva e conciliação do envio comum.

Imagens são reduzidas pelo Odoo e carregadas quando entram na tela. Para PDFs
de até 1 MiB, a prévia usa a primeira página com o PDF.js incluído no Odoo.
Para documentos maiores ou quando a miniatura falhar, use o cartão do arquivo.
Clique para abrir a foto ou o PDF. As prévias usam a mesma autorização da
mensagem, sem URL pública, serviço externo ou nova cópia no filestore.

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
Quem ainda tem acesso pode ler e registrar notas. Em **Contact Center → Configuração → Conflitos de endereço**, o usuário com **Configuration** e **Agent**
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

Instale `contact_center_waha` para usar uma sessão pré-configurada. O grupo
**Contact Center / WAHA configuration** administra conexões, não concede leitura
das conversas. Cadastre o servidor (origem HTTPS), a caixa, sessão e JID PN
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

Configure [eventos WAHA](https://waha.devlike.pro/docs/how-to/events/) apenas para
`message.any`, `message.ack`, `message.edited` e `message.revoked`. Fixe o banco
no proxy e no Odoo, limite o corpo a 1 MiB, preserve o JSON bruto assinado com
HMAC SHA-512 e restrinja a origem de rede. Proteja os logs HTTP (não registrar
corpos, segredos ou cabeçalhos). **Receber eventos** deixa a caixa em observação:
só notas internas, ainda sem envio. A rota HTTP valida assinatura, sessão e
titular. O fluxo normal grava diretamente no Odoo, sem gravar o JSON nem exigir
fila. Somente atualizações sem mensagem usam um registro mínimo temporariamente;
uma revogação anterior ao original mantém a marca de exclusão. Não há prazo automático.
Não ligar a uma conta operacional sem validar o tratamento de dados e retenção.

- 204: aceito, repetição ou tipo fora do escopo (inclusive grupos não autorizados).
- 403: rota, titular, sessão ou assinatura inválidos. 400, 413 e 415: dados inválidos.
- 409: conflito de identidade; sem fusão automática. 503: colisão de inserção;
  a recuperação depende de nova entrega do provedor. Não há arquivo de contingência.

### Grupos por caixa

Em **Contact Center → Configuração → Conexões**, abra a conexão e clique
em **Grupos do WhatsApp**. É preciso administrar WAHA e ser atendente ativo
da caixa na empresa atual. **Configurados** usa apenas o Odoo.
**Buscar na WAHA** verifica o titular e consulta uma página de até 100 grupos
sem os participantes. A lista é validada ao confirmar a inclusão ou reativação.
A busca não importa grupos, membros nem histórico.

| Modo | Funcionamento |
|---|---|
| Desativado (padrão) | Ignora eventos novos, bloqueia respostas e mantém o histórico anterior. |
| Só receber | Registra novas mensagens, inclusive saídas feitas por outro dispositivo. Permite notas internas, não respostas pelo painel. |
| Receber e responder | Além de receber, permite respostas reais ao grupo se a conexão permitir envio e o operador participar do atendimento. |

A primeira mensagem aceita abre a conversa. Cada caixa tem seu próprio histórico.
Só quem escreve é identificado: telefone e LID comprovados no evento vinculam
o participante a um convidado do grupo, não a um cliente ou membro do canal.
A autoria distingue IDs repetidos no mesmo grupo. Uma citação ambígua não é enviada.
Não se interpreta a leitura de uma pessoa como leitura coletiva. A recuperação de
intervalo continua exclusiva de conversas diretas.

Para atualizar a partir da versão anterior desta reescrita, atualize juntos
`contact_center,contact_center_ui,contact_center_waha` com `-u`, quando instalados.
A migração troca a chave de deduplicação sem reclassificar o histórico.
O vínculo opcional de contato não preenche conversas anteriores.

A operação anterior
de vincular apenas a conversa continua válida; nenhum cadastro é alterado
durante a atualização.

### Mídia no painel

- **Recepção:** foto JPEG/PNG, documento PDF, voz, áudio e vídeo MP4 de até
  8 MiB. O evento assinado precisa identificar o arquivo da sessão e conter o
  SHA-256 original. A legenda é opcional. Mídia temporária ou de visualização
  única identificada não entra no histórico.
- **Envio:** entre na conversa de uma conexão com envio habilitado, escolha
  **Anexar** (JPEG, PNG, PDF, áudio OGG, MP3 ou M4A) ou **Gravar voz** (HTTPS,
  navegador compatível e permissão de microfone). Um arquivo por mensagem,
  até 5 MiB. Legenda opcional de até 1.024 caracteres, exceto em voz.
  Pare e ouça a gravação antes de enviar; limite de 2 minutos. Não há envio de
  vídeo, upload em nota interna ou envio real pelo simulador.
- **Armazenamento:** anexo privado do canal, não do usuário ou da fatura.
  A abertura revalida o acesso à caixa. A revogação remove o anexo da mensagem,
  sem apagar originais comerciais. O filestore nativo pode compartilhar os
  bytes idênticos na mesma base. Não há expurgo automático de conversas.
- **Transporte GOWS:** habilite GET de `/api/files/<sessão>/<ID>.<ext>` e
  POST de `/api/sendImage`, `/api/sendFile` e `/api/sendVoice` na origem
  já autorizada. Nunca se usa o host da URL recebida. Configure o proxy para
  multipart de 5 MiB mais cabeçalhos na entrada e JSON de até 7 MiB na saída.
  O motor deve preservar o ID reservado e aceitar a conversão de voz quando
  necessária. Confira esses pontos no motor de destino antes do uso real.
- **Ciclo:** uma tentativa de captura após confirmar a mensagem, sem manter o
  bloqueio da conversa durante o HTTP. Sem fila ou coleta periódica: o worker
  ainda atende a requisição durante a captura. Em falha, o histórico indica a
  indisponibilidade. Uma interrupção sem finalização aparece como expiração
  na próxima leitura após três minutos. A conferência de textos não recupera
  anexos, nem tenta baixar arquivos antigos.

### Conferir intervalo e recuperar textos

Em uma base de homologação com a revisão anterior desta reescrita, atualize os
addons com `-u contact_center,contact_center_waha` antes de abrir o assistente.

Em **Contact Center → Configuração → Conexões**, abra a conexão e clique em
**Conferir intervalo**. Requer **WAHA configuration** e operador ativo na caixa
da empresa atual. A conexão precisa receber eventos, com origem HTTPS e credencial
de leitura da sessão configuradas; não precisa de permissão de envio ou do gestor.

1. Selecione um intervalo passado (padrão: últimos 30 minutos; máximo: uma hora).
   **Conferir** lê o histórico da conta sem baixar mídia e compara os textos
   diretos pelo canal da caixa, direção e ID nativo. Não grava mensagens.
2. **Só na WAHA** sinaliza candidatos, não prova perda. **Só no Odoo** pode ser
   diferença de horário ou retenção do provedor. Nenhum item local é apagado.
   Se o retorno atingir 100 registros brutos, divida o intervalo. Horários nos
   limites são inclusivos; uma sobreposição é segura.
3. **Recuperar textos** consulta o mesmo recorte outra vez. Mudança de rota ou
   resultado exige nova conferência. Eventos válidos usam o mesmo processamento
   da entrada, incluindo vínculos, proteção de destino e recibos. Apenas perguntas
   sem resposta podem voltar à fila. Mesmo com sobreposição, não há reenvio.
   Um erro não tratado reverte a janela. Conflitos de endereço ficam em revisão;
   tombstones ou ecos sem prova podem ficar retidos.

O assistente é manual: não cria cron, não envia mensagens, não marca leituras
no provedor nem guarda o conteúdo do intervalo para a segunda etapa. Cada etapa
consulta a sessão antes e depois de um único GET de histórico. Não inclui grupos,
arquivos, mensagens temporárias ou de visualização única e não reconstitui uma
sequência perdida de edições, revogações ou confirmações. Depende do histórico
disponível no GOWS. Uma consulta após indisponibilidade não prova que o provedor reteve todos os fatos.

### Gestão opcional

Instalar o gestor, por si só, **não cria nem conecta sessões**. As ações de
**Contact Center / WAHA provisioning** usam segredos externos adicionais:

- `CC_WAHA_ADMIN_KEY_<ROTA>`: consulta e criação de sessão.
- `CC_WAHA_CONTROL_KEY_<ROTA>`: controle restrito da sessão, consulta e QR.
- `CC_WAHA_CALLBACK_ORIGIN`: origem HTTPS do Odoo receptor, sem caminho.

Crie a conexão desativada e salve-a antes de definir as variáveis. No formulário,
**Provisionar** cria a sessão parada com o marcador de rota, os quatro eventos
e HMAC. Se a resposta falhar, o gestor confere o estado por GET. Não adota uma
sessão de mesmo nome sem o marcador e o webhook esperados. **Iniciar para
parear** inicia uma sessão gerida parada. Não há exclusão ou desconexão
automática. Mudanças de configuração remota exigem revisão.

Em **Autorizar pareamento** selecione operadores internos da caixa. **Parear
WhatsApp → Verificar → Exibir QR Code** só funciona para sessões autorizadas
em espera. O QR não é anexo: a tela descarta a imagem ao sair, ao perder acesso
na próxima consulta ou após 20 segundos. Ocultar a imagem não invalida uma
cópia já obtida nem substitui a expiração no provedor. **Conferir e habilitar
recepção** exige o titular esperado e inicia somente observação. Use credenciais
com o mínimo de permissões no servidor ou proxy.

### Uma rota emissora por conta

O banco impõe uma única saída por titular normalizado, permitindo espelhos de
leitura. **Se mais de uma instalação usa as mesmas contas**, configure em todos
os processos o mesmo mapa externo `CC_WAHA_SENDERS` antes de habilitar saídas:

```json
{"pn:9990001":"demo_db:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
```

À direita ficam o nome do banco, dois pontos e o identificador da rota do
webhook. Use rotas distintas e não replique as credenciais para clones. Com o
mapa definido, conta ausente, mapa inválido ou rota diferente não autoriza
envio. Sem a variável o controle é apenas local. O mapa não faz descoberta
entre servidores: a operação deve manter a configuração coerente, desativar a
rota antiga, conferir as pendências, atualizar os processos e só então habilitar
a nova. Mudanças não disparam reenvio.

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

Ao atualizar a partir da revisão anterior desta reescrita, atualize
`contact_center`, `contact_center_waha` e `contact_center_ui` juntos,
em especial para criar os novos campos em Mail e na conexão.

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
3. **Pendente** ainda não fez POST e permite retomada validada pelo autor.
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
O envio é pós-commit síncrono: o HTTP pode ocupar o worker, mas não mantém a
transação de negócio aberta. Não há reenvio automático nem dependência da OCA.

### Diagnóstico opcional em desenvolvimento

Instale `contact_center_debug` apenas em ambiente de desenvolvimento. Os módulos
de atendimento não dependem dele. Conceda **Contact Center / Webhook Debug**
somente ao administrador de sistema que também configure a WAHA e seja agente
das caixas autorizadas. Em **Contact Center → Configuração → Conexões**,
escolha um nível por conexão. Veja **Contact Center → Técnico → Webhooks · Diagnóstico**.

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
consulta periódica à WAHA. Atualize juntos a interface e o conector.

### Atualização de integridade

Atualize o núcleo, a interface e os conectores instalados juntos. O núcleo
vincula os visitantes da Central à caixa, inclusive em bases anteriores.
O conector WAHA faz o mesmo com autores de grupos. Teste em cópia antes
de atualizar bases com muitos registros. Visitantes externos à Central continuam
sujeitos às regras nativas do Mail.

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

## Testes

Em base descartável, com agendamentos e comunicações externas isolados:

```sh
odoo-bin -d cc_test -i account,contact_center_ui,contact_center_waha \
  --without-demo=all --max-cron-threads=0 --stop-after-init --test-enable \
  --test-tags /contact_center,/contact_center_ui,/contact_center_waha
```

Para incluir a gestão opcional, adicione `contact_center_waha_manager` à lista
de instalação e `/contact_center_waha_manager` às tags. Para incluir o diagnóstico, acrescente
`contact_center_debug` e `/contact_center_debug`, respectivamente. Os testes usam respostas
simuladas; não exigem uma conta WhatsApp.

`account` habilita o teste de separação de faturas, não é uma dependência de
operação. [Testes do núcleo](contact_center/tests/test_inbox.py) e
[exemplos sintéticos WAHA](contact_center_waha/tests/test_waha.py).
O histórico abre em blocos de 50. A atualização em segundo plano revalida
também o histórico aberto, sem pular para o fim durante a leitura. Não há migração do legado, retenção automática do histórico, recibos
individuais em grupos ou integração comercial nesta versão. A validação com serviço simulado
não substitui homologação do motor, da conta e dos addons do ERP de destino.

Licença: [AGPL-3.0](LICENSE).
