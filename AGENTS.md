# Contact Center — projeto novo

Leia o [README](README.md) antes de implementar um fluxo. O legado está em
`../contact-center-old/`; preserve seus arquivos, alterações locais e worktrees.

- Odoo 16, UI própria e processamento síncrono do webhook são decisões do operador.
- Construir fluxos completos e pequenos, com comprovação funcional na homologação.
- Reutilizar os modelos nativos do Odoo e portar código do legado somente quando o
  fluxo exigir, incluindo seus testes de comportamento e avisos de licença.
- O código novo deve funcionar sem importar ou carregar arquivos da pasta antiga.
- A entrada aplica o evento na requisição HTTP, sem inbox intermediária ou fila de
  recebimento. Preservar autenticação, transação, deduplicação e isolamento.
- Todas as funcionalidades anteriores são o objetivo final; uma entrega parcial não
  pode ser apresentada como substituição completa do produto anterior.

Para homologação ou implantação, ler as regras do [Odoo 16](../../AGENTS.md) e da
[operação](../../../AGENTS.md). Este projeto novo não autoriza produção ou restauração.
