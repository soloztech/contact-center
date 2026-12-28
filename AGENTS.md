# Contact Center

Leia o [README](README.md) antes de implementar um fluxo.

- Use os modelos nativos da série Odoo deste repositório e a interface própria.
- Mantenha o núcleo independente dos provedores. Cada conector define suas
  capacidades e revalida acesso, identidade e destino no servidor.
- Processe a entrada na requisição HTTP por padrão. Preserve autenticação,
  isolamento, transação e deduplicação. A fila é opcional.
- Trabalhe em incrementos pequenos, com os testes de comportamento e os
  avisos de licença aplicáveis. Informe o escopo comprovado e as pendências.
- Execute testes em bases descartáveis sem credenciais ou envios reais.

Para homologação ou implantação, consulte as regras do [Odoo](../../AGENTS.md)
e da [operação](../../../AGENTS.md). Este projeto não autoriza produção ou restauração.
