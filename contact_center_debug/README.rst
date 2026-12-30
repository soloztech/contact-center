Diagnóstico de webhooks WAHA
============================

**Odoo 16.0** · Alpha · AGPL-3.0

Verifique a chegada de eventos durante a implantação e identifique por que uma mensagem não apareceu no painel.

* Acompanhe o processamento de eventos por conexão.
* Diferencie falhas de entrada e eventos descartados.
* Limite a coleta ao tempo necessário para investigar.

`Demonstração do painel com dados fictícios no Odoo 18 (MP4) <https://raw.githubusercontent.com/soloztech/contact-center/16.0/docs/atendimento.mp4>`_

Instalação
----------

Instale ``contact_center_debug`` pela lista de aplicativos do Odoo 16.0.

Dependências diretas do módulo

* ``contact_center_whatsapp_waha``

Configuração
------------

Use em uma base de desenvolvimento isolada. Restrinja o acesso técnico e escolha o nível de registro na conexão. A captura começa desligada.

Uso
---

Reproduza o caso com dados fictícios e confira os eventos registrados. Desative a captura ao concluir a análise. Este módulo é opcional.

`Guia de uso <https://github.com/soloztech/contact-center/blob/16.0/docs/guia.md>`_ · `Recursos por provedor <https://github.com/soloztech/contact-center/tree/16.0#recursos-por-provedor>`_

Relatar problemas
-----------------

Use o `GitHub Issues <https://github.com/soloztech/contact-center/issues>`_ com dados fictícios e passos para reproduzir o problema.

Créditos
--------

Colaboradores da Central de Atendimento.
