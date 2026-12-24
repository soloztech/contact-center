# Reaplicação da retenção após restauração

Disponível desde a 0.24.0. A rotina de expiração de uma caixa ativa grava
as decisões em `data_dir/cc-retention/<escopo>`, fora do PostgreSQL e do
filestore. Cada escopo deriva do UUID e do nome da base. Um servidor que
atende mais de um processo precisa usar o mesmo diretório persistente.
Restrinja o acesso ao usuário do serviço. Proteja o diário em cópia
independente e atualizada, com verificação de integridade e inventário de
arquivos. Restaurar uma versão antiga do diário junto com o banco pode
fazer conteúdo excluído voltar a aparecer.

Cada lote contém até 100 identificadores locais, resumos de identidade e
a indicação de expiração de mídia ou da mensagem inteira. Textos, arquivos,
nomes, telefones e identificadores remotos ficam de fora. A prévia e as
caixas sem expiração ativa não geram lotes. Guarde as decisões enquanto
existirem cópias restauráveis com aqueles dados.

## Ordem de recuperação

1. Suspenda webhooks, acesso ao painel, filas, cron e saídas de rede.
   Restaure o banco com UUID preservado e o filestore em ambiente isolado.
   Carregue a revisão compatível e confira as permissões da pasta do diário.
   Se houver vários ambientes, use o diário da base original.
2. Confira o inventário do diário mais recente contra a cópia independente.
   O processo detecta lote danificado ou de outra base e arquivo pendente.
   A exclusão de um arquivo inteiro exige essa conferência externa.
3. No shell Odoo como superusuário com `--no-http --max-cron-threads=0`,
   execute o trecho a seguir. Se a cópia tiver outro nome, informe
   `source_db="nome_original"` no método. Mantenha o UUID do banco original.

   ```python
   boxes = env["cc.inbox"]
   result = boxes._reapply_retention()
   print(result)
   ```

4. Confira `applied` e `missing`. O primeiro conta operações aplicadas.
   Uma mensagem pode ter perdido a mídia antes do texto. O segundo conta
   referências ausentes da cópia. Se uma mensagem nasceu depois do backup,
   o diário não recria sua identidade nem bloqueia sozinho uma importação
   futura. Mantenha a origem desligada até conciliar essas lacunas.
   Se precisar desfazer a execução antes de confirmar, use `env.cr.rollback()`.
   O método não confirma a transação, não altera a política da caixa e não
   recalcula a idade das mensagens.
5. Repita o comando e confira que `applied` voltou a zero. Confirme com
   `env.cr.commit()` após a conferência. Reconcilie as políticas e os
   marcadores atuais antes de reativar a rotina. Execute a coleta de arquivos
   sem referências pelo mecanismo nativo do Odoo. Valide a busca, o
   histórico, os documentos originais e os direitos de leitura antes de
   liberar acessos.

## Interrupções

A rotina sincroniza o arquivo privado `.pending` antes de confirmar
o lote no banco e o publica como `.json` depois da confirmação. Falha de
escrita antes do commit cancela o lote. Se o processo parar entre as etapas,
a reaplicação recusa o diário pendente. Interrompa a recuperação e confira
na base de origem, ou em um ponto de recuperação que cubra a transação,
as identidades e os campos `cc_expired` e `cc_media_expired`. Só um lote
com confirmação comprovada pode ser publicado. Preserve os arquivos e
escalone para o responsável da base em caso de dúvida.

Ausência de diário, divergência de identidade, vínculo inseguro ou
operação ainda pendente interrompem a reaplicação. Investigue a origem
antes de repetir. A primeira ativação da retenção em uma instalação
anterior exige conciliar eventuais exclusões anteriores à 0.24.0.
O diário não protege contra perda de todo o volume ou adulteração por um
administrador da máquina.

A prova T20 em [bancada](bench/README.md) exige a mesma `data_dir` na base
inicial e nas duas cópias da série. A verificação usa uma seleção
independente de IDs fictícios para conferir o resultado do diário real.
