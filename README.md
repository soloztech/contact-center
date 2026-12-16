# Contact Center para Odoo

Projeto iniciado em 27/10/2026. Reescrita gradual e independente do legado.
Use a branch da sua série, `16.0` ou `18.0`. **Em homologação. Não instale
por cima de uma base com os módulos antigos de mesmo nome.**
O projeto não depende do repositório anterior em tempo de execução.

| Addon | Responsabilidade |
|---|---|
| `contact_center` | Caixas, participação em canais nativos, episódios, permissões, aliases e histórico em Mail. |
| `contact_center_ui` | Painel OWL, filtros, convites, transferências, notas, marcadores e arquivo pessoal. |
| `contact_center_waha` | Conector opcional de texto direto GOWS: entrada, saída, citação, edição e revogação recebidas, recibos e conciliação por ID. |

## Experimentar em uma base isolada

Inclua a raiz no `addons_path` e instale `contact_center_ui`. Sem conector o painel
**simula** respostas. Atribua **Contact Center / Configuration** ao configurador e
**Contact Center / Agent** aos operadores. Em **Configuração de atendimento** crie
uma caixa, atribua usuários da mesma empresa e crie marcadores. No shell da base
de laboratório, com o ID da caixa criada:

```python
box = env["cc.inbox"].sudo().browse(BOX_ID)
box._receive("demo:visitor:1", "Visitante", "Olá!", "fixture-1")
env.cr.commit()
```

A caixa dá leitura e cada operador pode entrar. Convidar mantém os participantes,
transferir substitui apenas quem transfere. Sair não revoga a leitura; remover da
caixa, sim. Resolver encerra o atendimento para todos. Outra demanda no mesmo canal
prefere o último operador elegível sem reservar a conversa. Arquivar e marcar como
lida não alteram o WhatsApp. Links públicos em anexos da conversa são bloqueados.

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

- 204: aceito, repetição ou tipo fora do escopo (inclusive grupos e mídia).
- 403: rota, titular, sessão ou assinatura inválidos. 400, 413 e 415: dados inválidos.
- 409: conflito de identidade; sem fusão automática. 503: colisão de inserção;
  a recuperação depende de nova entrega do provedor. Não há arquivo de contingência.

### Saída e conciliação

**Permitir envio real** autoriza os participantes ativos a enviar a clientes.
Só habilite após conferir a rota. Notas e comentários fora do painel nunca
disparam envio. A tela diferencia simulação, observação e envio ativo.

1. A mensagem é a intenção. A chave do rascunho impede repetir a mesma operação.
   Rollback não dispara envio. Não se reutiliza a chave com outro conteúdo.
2. Após o commit, confira sessão WORKING e titular, gere o ID nativo em
   `GET /api/{session}/new-message-id` e revalide participação, conta, episódio e
   destino. A reserva fica confirmada antes de `POST /api/sendText`.
3. **Pendente** ainda não fez POST e permite retomada validada pelo autor.
   **Envio incerto** já reservou ID: não repetir; **Verificar envio** consulta
   somente o ID e exige correspondência de conversa e direção. Ausência no
   provedor não prova que o cliente não recebeu. Reconfigurar a conexão invalida
   a rota anterior. Evite trocas com envios em andamento.
4. Aceite HTTP não equivale a entrega. Eco, ACK e resposta usam o mesmo ID no
   contexto da conta, conversa e direção; não há correspondência por texto.
   Recibos atrasados não reduzem leitura para entrega. O eco do aparelho não
   é resposta humana atribuída a um operador por suposição.

O contrato de referência é GOWS 2026.11.1, não uma garantia sobre outros motores.
O envio é pós-commit síncrono: o HTTP pode ocupar o worker, mas não mantém a
transação de negócio aberta. Não há reenvio automático nem dependência da OCA.

## Testes

Em base descartável, com agendamentos e comunicações externas isolados:

```sh
odoo-bin -d cc_test -i account,contact_center_ui,contact_center_waha \
  --without-demo=all --max-cron-threads=0 --stop-after-init --test-enable \
  --test-tags /contact_center,/contact_center_waha
```

`account` habilita o teste de separação de faturas, não é uma dependência de
operação. [Testes do núcleo](contact_center/tests/test_inbox.py) e
[exemplos sintéticos WAHA](contact_center_waha/tests/test_waha.py).
O painel filtra as 500 conversas mais recentes e pagina o histórico em blocos
de 50. Não há migração, envio de mídia, retenção automática, processamento de
grupos ou integração comercial nesta versão. A validação com serviço simulado
não substitui homologação do motor, da conta e dos addons do ERP de destino.

Licença: [AGPL-3.0](LICENSE).
