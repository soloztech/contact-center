Diagnóstico de webhooks
=======================

**Odoo 16.0** · Alpha · AGPL-3.0

Verifique a chegada de eventos durante a implantação e identifique por que uma mensagem não apareceu no painel.

* Acompanhe o processamento de eventos por conexão.
* Diferencie falhas de entrada e eventos descartados.
* Limite a coleta ao tempo necessário para investigar.

`Demonstração do painel com dados fictícios no Odoo 18 (MP4) <https://raw.githubusercontent.com/soloztech/contact-center/16.0/docs/atendimento.mp4>`_

Instalação
----------

Instale ``contact_center_debug`` apenas em uma base isolada de desenvolvimento ou homologação. A única dependência direta é o núcleo ``contact_center``. O monitor pode ser instalado antes dos conectores. O atendimento funciona com o diagnóstico desinstalado.

Configuração
------------

Conceda **Central de Atendimento / Diagnóstico de webhooks** ao administrador do Odoo que tenha permissão para configurar o conector e seja atendente da caixa na empresa autorizada. Em **Configuração → Conexões**, abra a conexão e escolha o nível de diagnóstico.

* **Desativado** é o padrão de uma nova conexão. Não remove registros anteriores.
* **Erros** registra metadados de falhas e reversões.
* **Básico** registra metadados das tentativas, resultado HTTP, duração e referências locais disponíveis.
* **Completo** acrescenta identificação, prévia e arquivo JSON higienizado em gzip para eventos permitidos. O arquivo pode conter texto, dados pessoais e mídia embutida. Não compartilhe capturas reais.

A captura detalhada exige suporte do conector. Sem esse suporte, o monitor registra apenas metadados da entrega. A mudança de nível não habilita envio, não altera a rota e não troca a sessão.

Uso
---

Em **Técnico → Webhooks · Diagnóstico**, filtre por provedor, caixa, sessão ou ID. Compare o evento comum com o **Evento no provedor** e confira as abas **Normalização** e **Webhook**. Os atalhos em **Registros da Central** incluem entradas, mídia e recibos. Desative a captura quando concluir a análise.

O monitor observa uma entrega HTTP por vez nos conectores que utilizam a entrada comum. Não busca mídia externa, não reenvia mensagens e não recupera eventos anteriores. A gravação ocorre em transação separada após confirmação ou reversão. A captura é de melhor esforço. Rejeições 403 e falhas anteriores à identificação da conexão ficam fora do monitor.

Uma entrega com vários itens gera apenas metadados para evitar misturar conversas e grupos na mesma captura. Também ficam sem arquivo as falhas, as entradas agendadas, o conteúdo temporário reconhecido, os grupos fora do escopo e as caixas com expiração ativa. Os campos de autenticação são filtrados. A prévia tem limite de 32.000 caracteres e novas gravações de arquivos são suspensas quando a tabela atinge 10 GiB.

A limpeza diária remove diagnósticos com mais de 30 dias a partir da gravação local. Se o cron estiver desligado, programe a execução diária de ``env["cc.debug.event"].sudo()._purge()`` com confirmação da transação. A limpeza dos diagnósticos preserva o histórico do atendimento.

`Guia de uso <https://github.com/soloztech/contact-center/blob/16.0/docs/guia.md>`_ · `Recursos por provedor <https://github.com/soloztech/contact-center/tree/16.0#recursos-por-provedor>`_

Relatar problemas
-----------------

Use o `GitHub Issues <https://github.com/soloztech/contact-center/issues>`_ com dados fictícios e passos para reproduzir o problema.

Créditos
--------

Colaboradores da Central de Atendimento.
