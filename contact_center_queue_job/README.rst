Processamento em segundo plano
==============================

**Odoo 16.0** · Alpha · AGPL-3.0

Escolha quais operações podem aguardar na fila do Odoo e quais devem ser processadas imediatamente.

* Configure um perfil de processamento por provedor.
* Selecione o modo síncrono, equilibrado, assíncrono ou personalizado.
* Acompanhe a execução pelo painel de tarefas da OCA.

`Demonstração do painel com dados fictícios no Odoo 18 (MP4) <https://raw.githubusercontent.com/soloztech/contact-center/16.0/docs/atendimento.mp4>`_

Instalação
----------

Instale ``contact_center_queue_job`` pela lista de aplicativos do Odoo 16.0.

Dependências diretas do módulo

* ``contact_center``
* ``queue_job``

Configuração
------------

Disponibilize ``queue_job`` da OCA na mesma série do Odoo. Configure o executor e o canal ``root.contact_center`` antes de usar tarefas em segundo plano.

Uso
---

Comece no modo síncrono. Ative a fila somente nas operações suportadas pelo conector e confira o tempo de espera antes de ampliar o uso.

`Guia de uso <https://github.com/soloztech/contact-center/blob/16.0/docs/guia.md>`_ · `Recursos por provedor <https://github.com/soloztech/contact-center/tree/16.0#recursos-por-provedor>`_

Relatar problemas
-----------------

Use o `GitHub Issues <https://github.com/soloztech/contact-center/issues>`_ com dados fictícios e passos para reproduzir o problema.

Créditos
--------

Colaboradores da Central de Atendimento.
