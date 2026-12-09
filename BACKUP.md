# FRIDAY — backups e recuperação

## SQLite

O job `python backup.py` cria uma cópia consistente do banco usando a API `sqlite3.Connection.backup()`. Os arquivos ficam em `$DATA_DIR/backups` (ou em `./backups` quando não há diretório persistente configurado). A retenção padrão mantém os sete backups mais recentes.

Para restaurar um backup SQLite:

1. Pare a aplicação.
2. Faça uma cópia do banco atual, se existir.
3. Copie o arquivo de backup escolhido para o caminho configurado como `DB_PATH` (normalmente `$DATA_DIR/friday.db`).
4. Reinicie a aplicação e valide login, histórico, memória e tarefas.

Se houver simultaneamente `./friday.db` e `$DATA_DIR/friday.db`, a aplicação e o backup recusam escolher automaticamente. Identifique qual banco contém os dados atuais e defina `FRIDAY_DB_PATH` com esse caminho antes de atualizar.

## PostgreSQL

Quando `DATABASE_URL` aponta para PostgreSQL, o script usa `pg_dump` em formato custom (`.dump`). O cliente PostgreSQL precisa estar instalado; o Dockerfile instala `postgresql-client`, e os runtimes nativos do Render já incluem esse utilitário. A senha é passada ao processo pelo ambiente `PGPASSWORD`, não pela linha de comando.

Para restaurar um dump PostgreSQL, faça primeiro um backup do banco atual e execute a restauração em uma janela de manutenção:

```bash
pg_restore --clean --if-exists --no-owner --no-privileges --dbname="$DATABASE_URL" friday_YYYYMMDD_HHMMSS.dump
```

**Atenção:** `pg_restore --clean` substitui objetos existentes no banco de destino. Confirme o banco e preserve um backup antes de executar. O script de backup não faz restaurações automaticamente.
