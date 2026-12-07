# Contrato HTTP de upload (Pessoa 2)

Este documento registra o contrato implementado no servidor para que a interface (Pessoa 1) e as operações de arquivos (Pessoa 3) integrem suas partes sem divergência.

## Upload pelo formulário HTML

- Método: \`POST\`
- Destino: URL do diretório que está aberto no gerenciador, por exemplo \`/\` ou \`/documentos/\`.
- Cabeçalho: \`Content-Type: multipart/form-data; boundary=...\` (gerado automaticamente pelo navegador).
- Tamanho: o navegador deve enviar \`Content-Length\`.
- Campo de arquivo: **\`file\`** (o atributo \`name\` do input deve ser \`file\`).
- Corpo: bytes multipart recebidos integralmente antes de interpretar ou salvar o arquivo.
- Armazenamento: diretório equivalente dentro de \`storage/\`; o cliente não pode escolher um caminho no sistema operacional.
- Sucesso: \`303 See Other\`, com \`Location\` apontando para o mesmo diretório, seguindo o padrão Post/Redirect/Get.
- Conflito: \`409 Conflict\` quando já existe um arquivo com o mesmo nome; o arquivo existente não é sobrescrito.

Exemplo mínimo de formulário:

\`\`\`html
<form method="POST" action="/documentos/" enctype="multipart/form-data">
  <input type="file" name="file" required>
  <button type="submit">Enviar arquivo</button>
</form>
\`\`\`

O \`action\` deve ser a URL do diretório atual. O navegador deve gerar o \`boundary\`; não se deve escrever manualmente o cabeçalho \`Content-Type\` no HTML ou JavaScript.

## Recebimento do corpo HTTP

\`read_http_request()\` lê os cabeçalhos até \`\\r\\n\\r\\n\` e depois recebe exatamente o número de bytes indicado por \`Content-Length\`, em blocos de até 64 KiB. Uma chamada \`recv()\` nunca é tratada como uma requisição completa. Se a conexão for encerrada antes do tamanho anunciado, o pedido é rejeitado e nenhum arquivo é publicado.

O limite máximo de corpo está configurado em 256 MiB (\`MAX_REQUEST_BODY_BYTES\`). O escopo do projeto não implementa \`Transfer-Encoding: chunked\`; esse caso recebe \`501 Not Implemented\`.

## Respostas de erro relevantes

| Status | Situação |
|---|---|
| \`400 Bad Request\` | Cabeçalhos/corpo incompletos ou multipart inválido |
| \`403 Forbidden\` | Tentativa de gravar fora de \`storage/\` |
| \`404 Not Found\` | Diretório de destino inexistente |
| \`409 Conflict\` | Nome de arquivo já existente |
| \`411 Length Required\` | POST sem \`Content-Length\` |
| \`413 Content Too Large\` | Corpo acima do limite configurado |
| \`415 Unsupported Media Type\` | POST de upload que não usa \`multipart/form-data\` |
| \`431 Request Header Fields Too Large\` | Cabeçalho acima do limite |
| \`501 Not Implemented\` | Uso de \`Transfer-Encoding: chunked\` |

## Listagem e ações de arquivos

O gerenciador exibe o conteúdo de \`storage/\`, não os arquivos do computador do navegador nem os arquivos-fonte do servidor. \`GET /\` abre a raiz do armazenamento; diretórios podem ser abertos pelos links da lista e arquivos podem ser baixados/abertos pelo navegador. A interface inclui breadcrumbs, retorno à pasta anterior, busca, filtros de tipo/pasta/data, criação de pasta e upload.

O parser entrega o corpo completo de \`POST\` \`application/x-www-form-urlencoded\`. As rotas abaixo estão integradas ao despacho de \`WebServerMT.handle_client()\` e respondem com \`303 See Other\` ao concluir:

| Rota | Campos do formulário | Comportamento |
|---|---|---|
| \`/__action/mkdir\` | \`path\`, \`name\` | Cria uma pasta dentro do caminho indicado |
| \`/__action/rename\` | \`path\`, \`new_name\` | Renomeia o item indicado sem sobrescrever outro |
| \`/__action/delete\` | \`path\` | Exclui um arquivo ou uma pasta vazia |

\`path\` é relativo a \`storage/\` (use \`.\` para a raiz). Caminhos fora do armazenamento são recusados; pastas não vazias não são excluídas recursivamente. Erros de validação, conflito e acesso são retornados como respostas HTTP apropriadas.
