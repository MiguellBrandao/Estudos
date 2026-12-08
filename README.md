# Estudos UAb

Sincroniza os cursos da PlataformAbERTA (elearning.uab.pt) e põe-nos à disposição do Claude através de um conector MCP remoto.

- **Sincronização**: usa a API da app Moodle, a mesma da app oficial do telemóvel, e não depende do aspeto visual de cada curso. Extrai tópicos, livros (capítulo a capítulo), páginas, rótulos, links, fóruns com todas as respostas, PDFs, Word e PowerPoint, e faz OCR em português dos PDFs digitalizados. Guarda os prazos de trabalhos e testes e regista o que foi adicionado, alterado ou removido.
- **Quando corre**: no primeiro arranque e depois todos os dias às `SYNC_HOUR` (06h, hora de Lisboa). Também pode ser lançada a pedido pela ferramenta `sincronizar_agora`.
- **Ferramentas MCP**: `estado`, `listar_cursos`, `ver_curso`, `ler`, `pesquisar`, `prazos`, `novidades`, `sincronizar_agora`, `cursos_inscritos` e `gerir_cursos`.

## Variáveis de ambiente

| Variável | Para quê |
|---|---|
| `DATABASE_URL` | Postgres |
| `MOODLE_TOKEN` | Token inicial da app Moodle (ver "Renovar o acesso") |
| `COURSE_IDS` | Ids dos cursos a sincronizar no primeiro arranque, separados por vírgulas. Depois são geridos com `gerir_cursos` |
| `ACCESS_PASSWORD` | Palavra-passe da página de login (OAuth) que aparece quando se liga o conector |
| `ADMIN_SECRET` | Protege `/admin/token` e `/admin/sync` |
| `PUBLIC_HOST` | `estudos.irrivio.com` |
| `SYNC_HOUR` | Hora da sincronização diária (por defeito 6) |

## Ligar ao Claude

Em claude.ai → **Definições → Conectores → Adicionar conector personalizado**, cola `https://estudos.irrivio.com/mcp` e carrega em **Ligar**. Abre-se a página de login do servidor: escreve a `ACCESS_PASSWORD` e autoriza. O conector fica disponível na web, na app de computador e no telemóvel.

O acesso é feito por OAuth 2.1, com registo dinâmico de clientes e PKCE. Os tokens de acesso duram 1 hora e renovam-se sozinhos durante até 90 dias sem uso. No Postgres só ficam guardados os hashes. Depois de 8 tentativas falhadas, a página de login bloqueia esse IP durante 15 minutos. Para cortar todos os acessos, muda a `ACCESS_PASSWORD` e corre `DELETE FROM oauth_tokens;`.

## Renovar o acesso (quando o token expirar)

`estado` e `novidades` avisam quando o acesso expirou.

1. No Chrome, entra em https://elearning.uab.pt com a conta da estudante (com o Authenticator).
2. Abre as DevTools (⌥⌘I), separador **Network**, e visita
   `https://elearning.uab.pt/admin/tool/mobile/launch.php?service=moodle_mobile_app&passport=123&urlscheme=moodlemobile`
3. Na lista de pedidos aparece um pedido falhado para `moodlemobile://token=...`. Copia esse URL completo.
4. Envia-o para o servidor:

   ```bash
   curl -X POST https://estudos.irrivio.com/admin/token \
     -H "Authorization: Bearer $ADMIN_SECRET" -H "Content-Type: application/json" \
     -d '{"url": "moodlemobile://token=..."}'
   ```

   O servidor valida o token, guarda-o e lança logo uma sincronização.

Para forçar uma sincronização: `curl -X POST -H "Authorization: Bearer $ADMIN_SECRET" https://estudos.irrivio.com/admin/sync`.

## Desenvolvimento local

```bash
docker run -d --name estudos-pg -e POSTGRES_PASSWORD=dev -e POSTGRES_DB=estudos -p 55432:5432 postgres:17-alpine
DATABASE_URL=postgresql://postgres:dev@localhost:55432/estudos ACCESS_PASSWORD=dev ADMIN_SECRET=dev \
  MOODLE_TOKEN=... COURSE_IDS=25269 PUBLIC_HOST=localhost uv run python -m estudos.server
```

O OCR precisa de `tesseract` (com `por`) e de `pdftoppm`, que já estão incluídos na imagem Docker.
