# Contact Center

Projeto novo para Odoo 16, iniciado em 27/10/2026. O objetivo é reconstruir os fluxos
gradualmente, preservando a UI própria e as funcionalidades de negócio anteriores.

O recebimento será síncrono:

```text
webhook → autenticar e validar → interpretar → aplicar no Odoo → responder HTTP
```

Mensagens, conversas e contatos usam os modelos nativos do Odoo, com as extensões
necessárias ao atendimento. A UI própria integra esses fluxos; a troca pelo Discuss
nativo não faz parte deste projeto. A entrada aplica a ação na própria requisição,
sem inbox intermediária, job de recebimento ou arquivo substituto de webhooks.
Autorização, isolamento, transação e deduplicação continuam necessários.

## Construção

Cada entrega deve fechar um fluxo funcional e verificável. Reaproveitar componentes da
UI, interpretação dos provedores e regras de negócio conforme forem necessários a esse
fluxo. Portar os testes de comportamento correspondentes junto com o código.

O [legado](../contact-center-old/) preserva seu histórico e alterações locais. Ele é
fonte de consulta e de código, sem dependência em tempo de execução do projeto novo.
As funcionalidades anteriores continuam como destino; sua implementação será gradual.

## Estado

Apenas o repositório inicial foi criado. Ainda não há addon instalável, integração com
provedor ou aplicação homologada. O repositório
[soloztech/contact-center](https://github.com/soloztech/contact-center) é privado, com
branch principal `16.0`. O legado foi preservado em
[soloztech/contact-center-old](https://github.com/soloztech/contact-center-old), também
privado. Os ambientes Odoo existentes não foram alterados.

No fluxo síncrono, a recuperação de uma requisição que falhou depende de uma nova
entrega do evento; validar o comportamento real de cada provedor antes da publicação.

Licença: [AGPL-3.0](LICENSE), preservando a licença do código que será reaproveitado.
