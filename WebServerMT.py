import errno
import html
import logging
import mimetypes
import os
import re
import socket
import threading
from datetime import date, datetime
from pathlib import Path, PurePosixPath
import shutil
import socket
import threading
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from http_protocol import (
    HTTPRequestError,
    parse_multipart_file,
    read_http_request,
    sanitize_upload_filename,
    save_uploaded_file,
    upload_redirect_target,
)


DEFAULT_PORT = 6789
PROJECT_ROOT = Path(__file__).resolve().parent
STORAGE_ROOT = PROJECT_ROOT / "storage"
DOCUMENT_ROOT = STORAGE_ROOT
LOGGER = logging.getLogger(__name__)
_STORAGE_LOCK = threading.Lock()
_FILE_ACTION_LOCK = threading.Lock()


def prepare_server(host: str = "", port: int = DEFAULT_PORT, backlog: int = 5) -> socket.socket:
    STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server_socket.bind((host, port))
        server_socket.listen(backlog)
    except OSError:
        server_socket.close()
        raise
    return server_socket


def _error_body(status: int, reason: str, message: str) -> bytes:
    safe_message = html.escape(message)
    return (
        f"<!doctype html><html lang='pt-BR'><meta charset='utf-8'>"
        f"<title>{status} {reason}</title><body><h1>{status} {reason}</h1>"
        f"<p>{safe_message}</p><p><a href='/'>Voltar ao gerenciador</a></p></body></html>"
    ).encode("utf-8")


def send_response(
    connection_socket: socket.socket,
    status: int,
    reason: str,
    body: bytes,
    content_type: str = "text/html; charset=utf-8",
    extra_headers: tuple[bytes, ...] = (),
) -> None:
    headers = [
        f"HTTP/1.1 {status} {reason}".encode("ascii"),
        f"Content-Type: {content_type}".encode("ascii"),
        f"Content-Length: {len(body)}".encode("ascii"),
        b"Connection: close",
        *extra_headers,
    ]
    connection_socket.sendall(b"\r\n".join(headers) + b"\r\n\r\n" + body)


def _request_values(query: str) -> dict[str, str]:
    try:
        parsed = parse_qs(query, keep_blank_values=True, max_num_fields=32, encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, ValueError) as error:
        raise HTTPRequestError(400, "Bad Request", "Filtros inválidos.") from error

    values: dict[str, str] = {}
    for key in ("q", "type", "folder", "after", "before"):
        field_values = parsed.get(key, [""])
        if len(field_values) != 1:
            raise HTTPRequestError(400, "Bad Request", f"O filtro '{key}' foi enviado mais de uma vez.")
        values[key] = field_values[0]
    return values


def _storage_path(storage_root: Path, relative_path: str) -> Path:
    if "\x00" in relative_path or "\\" in relative_path:
        raise HTTPRequestError(400, "Bad Request", "Caminho inválido.")

    relative = PurePosixPath(relative_path or ".")
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPRequestError(403, "Forbidden", "Acesso fora do armazenamento recusado.")

    root = storage_root.resolve()
    candidate = root.joinpath(*relative.parts).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise HTTPRequestError(403, "Forbidden", "Acesso fora do armazenamento recusado.") from error

    current = root
    for part in relative.parts:
        if part == ".":
            continue
        current = current / part
        if current.is_symlink():
            raise HTTPRequestError(403, "Forbidden", "Links simbólicos não são permitidos.")
    if any(part.startswith(".") for part in relative.parts if part != "."):
        raise HTTPRequestError(404, "Not Found", "O recurso solicitado não existe.")
    return candidate


def _directory_url(relative_path: str) -> str:
    if relative_path in {"", "."}:
        return "/"
    parts = PurePosixPath(relative_path).parts
    return "/" + "/".join(quote(part, safe="") for part in parts) + "/"


def _file_url(relative_path: str) -> str:
    parts = PurePosixPath(relative_path).parts
    return "/" + "/".join(quote(part, safe="") for part in parts)


def _storage_directories(storage_root: Path) -> list[str]:
    directories = ["."]

    def raise_walk_error(error: OSError) -> None:
        raise error

    for directory, subdirectories, _ in os.walk(storage_root, onerror=raise_walk_error, followlinks=False):
        current = Path(directory)
        subdirectories[:] = sorted(
            name for name in subdirectories
            if not name.startswith(".") and not (current / name).is_symlink()
        )
        for name in subdirectories:
            relative = (current / name).relative_to(storage_root).as_posix()
            directories.append(relative)
    return directories


def _render_directory_page(storage_root: Path, directory: Path, relative_directory: str, query: str) -> bytes:
    values = _request_values(query)
    selected_folder = values["folder"] if relative_directory in {"", "."} else relative_directory
    if selected_folder:
        directory = _storage_path(storage_root, selected_folder)
        relative_directory = selected_folder
    if not directory.is_dir():
        raise FileNotFoundError(relative_directory)

    after: date | None = None
    before: date | None = None
    try:
        if values["after"]:
            after = date.fromisoformat(values["after"])
        if values["before"]:
            before = date.fromisoformat(values["before"])
    except ValueError as error:
        raise HTTPRequestError(400, "Bad Request", "Informe uma data válida.") from error
    if after and before and after > before:
        raise HTTPRequestError(400, "Bad Request", "A data inicial deve ser anterior à data final.")

    entries = []
    for entry in directory.iterdir():
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        try:
            entry.resolve().relative_to(storage_root.resolve())
        except ValueError:
            continue
        is_directory = entry.is_dir()
        if not is_directory and not entry.is_file():
            continue
        modified = datetime.fromtimestamp(entry.stat().st_mtime)
        extension = entry.suffix.lower()
        entries.append((entry, is_directory, modified, extension))

    directories = sorted(
        (item for item in entries if item[1]),
        key=lambda item: item[0].name.casefold(),
    )
    files = sorted(
        (item for item in entries if not item[1]),
        key=lambda item: item[0].name.casefold(),
    )

    extensions = sorted({item[3] for item in files if item[3]})
    type_options = ['<option value="">Todos os tipos</option>', '<option value="folders">Pastas</option>']
    type_options.extend(
        f'<option value="{html.escape(extension, quote=True)}"'
        f'{" selected" if values["type"] == extension else ""}>'
        f'{html.escape(extension.lstrip(".").upper())}</option>'
        for extension in extensions
    )
    if values["type"] and values["type"] != "folders" and not re.fullmatch(r"\.[A-Za-z0-9_-]{1,20}", values["type"]):
        raise HTTPRequestError(400, "Bad Request", "O filtro por tipo não é válido para esta pasta.")
    if values["type"] and values["type"] not in {"folders", *extensions}:
        extension = values["type"]
        type_options.append(
            f'<option value="{html.escape(extension, quote=True)}" selected>'
            f'{html.escape(extension.lstrip(".").upper())}</option>'
        )

    folder_options = []
    all_directories = _storage_directories(storage_root.resolve())
    for folder in all_directories:
        label = "Meu Drive" if folder == "." else folder
        selected = " selected" if folder == relative_directory else ""
        folder_options.append(
            f'<option value="{html.escape(folder, quote=True)}"{selected}>'
            f'{html.escape(label)}</option>'
        )

    visible_items = directories + files
    filtered_items = []
    for entry, is_directory, modified, extension in visible_items:
        if values["q"] and values["q"].casefold() not in entry.name.casefold():
            continue
        if values["type"] == "folders" and not is_directory:
            continue
        if values["type"] and values["type"] != "folders" and (is_directory or extension != values["type"]):
            continue
        if after and modified.date() < after:
            continue
        if before and modified.date() > before:
            continue
        filtered_items.append((entry, is_directory, modified))

    breadcrumbs = ['<a href="/">Meu Drive</a>']
    accumulated: list[str] = []
    for part in PurePosixPath(relative_directory).parts:
        if part == ".":
            continue
        accumulated.append(part)
        label = html.escape(part)
        url = _directory_url("/".join(accumulated))
        breadcrumbs.append(f'<a href="{url}">{label}</a>')
    if relative_directory in {"", "."}:
        parent_link = ""
    else:
        parent_path = PurePosixPath(relative_directory).parent.as_posix()
        parent_link = f'<a class="back-link" href="{_directory_url(parent_path)}">Voltar (..)</a>'

    item_markup = []
    for entry, is_directory, modified in filtered_items:
        relative = entry.relative_to(storage_root.resolve()).as_posix()
        safe_name = html.escape(entry.name)
        safe_path = html.escape(relative, quote=True)
        item_url = _directory_url(relative) if is_directory else _file_url(relative)
        kind = "Pasta" if is_directory else (entry.suffix.lstrip(".").upper() or "Arquivo")
        modified_text = modified.strftime("%d/%m/%Y %H:%M")
        if is_directory:
            size_text = "—"
        else:
            size_text = f'{entry.stat().st_size:,}'.replace(",", ".") + " bytes"
        item_markup.append(
            f'<li class="file-row" data-path="{safe_path}" data-url="{html.escape(item_url, quote=True)}">'
            f'<input class="select-item" type="checkbox" aria-label="Selecionar {safe_name}">'
            f'<span class="file-kind">{html.escape(kind)}</span>'
            f'<a class="file-name" href="{item_url}">{safe_name}</a>'
            f'<time datetime="{modified.isoformat(timespec="seconds")}">{modified_text}</time>'
            f'<span class="file-size">{size_text}</span></li>'
        )
    if not item_markup:
        item_markup.append('<li class="empty-state">Nenhum item encontrado nesta pasta.</li>')

    template = (PROJECT_ROOT / "home.html").read_text(encoding="utf-8")
    replacements = {
        "__BREADCRUMBS__": " / ".join(breadcrumbs),
        "__PARENT_LINK__": parent_link,
        "__CURRENT_PATH__": html.escape(relative_directory or ".", quote=True),
        "__CURRENT_URL__": _directory_url(relative_directory),
        "__FOLDER_OPTIONS__": "\n".join(folder_options),
        "__TYPE_OPTIONS__": "\n".join(type_options),
        "__QUERY__": html.escape(values["q"], quote=True),
        "__AFTER__": html.escape(values["after"], quote=True),
        "__BEFORE__": html.escape(values["before"], quote=True),
        "__ITEMS__": "\n".join(item_markup),
        "__ITEM_COUNT__": str(len(filtered_items)),
    }
    for marker, replacement in replacements.items():
        template = template.replace(marker, replacement)
    return template.encode("utf-8")


def file_management(request_target: str, document_root: Path | str = DOCUMENT_ROOT) -> tuple[bytes, str]:
    root = Path(document_root).resolve()
    parsed_target = urlsplit(request_target)
    if parsed_target.path == "/__static/style.css":
        stylesheet = (PROJECT_ROOT / "style.css").read_bytes()
        return stylesheet, "text/css; charset=utf-8"

    try:
        relative_path = unquote(parsed_target.path, errors="strict").lstrip("/")
    except (UnicodeDecodeError, ValueError) as error:
        raise HTTPRequestError(400, "Bad Request", "Caminho inválido.") from error

    requested_path = _storage_path(root, relative_path)
    if not requested_path.exists():
        raise FileNotFoundError(request_target)
    if requested_path.is_dir():
        page = _render_directory_page(root, requested_path, relative_path or ".", parsed_target.query)
        return page, "text/html; charset=utf-8"
    if not requested_path.is_file():
        raise FileNotFoundError(request_target)
    content = requested_path.read_bytes()
    content_type = mimetypes.guess_type(requested_path.name)[0]
    return content, content_type or "application/octet-stream"


def _form_value(fields: dict[str, list[str]], name: str) -> str:
    values = fields.get(name, [])
    if len(values) != 1:
        raise HTTPRequestError(400, "Bad Request", f"O campo '{name}' é obrigatório e deve aparecer uma vez.")
    return values[0]


def _parse_action_body(body: bytes) -> dict[str, list[str]]:
    if len(body) > 65536:
        raise HTTPRequestError(413, "Content Too Large", "O formulário de ação é muito grande.")
    try:
        text = body.decode("utf-8")
        return parse_qs(text, keep_blank_values=True, max_num_fields=16, encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, ValueError) as error:
        raise HTTPRequestError(400, "Bad Request", "Os campos do formulário são inválidos.") from error


def _validate_name(name: str) -> str:
    if (
        not name.strip()
        or name in {".", ".."}
        or name.startswith(".")
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or any(ord(character) < 32 for character in name)
    ):
        raise HTTPRequestError(400, "Bad Request", "Informe um nome simples e válido.")
    return name


def _handle_file_action(request) -> str:
    action = urlsplit(request.target).path
    fields = _parse_action_body(request.body)
    relative_path = _form_value(fields, "path")
    target = _storage_path(STORAGE_ROOT, relative_path)
    if not target.exists():
        raise HTTPRequestError(404, "Not Found", "A pasta ou o arquivo selecionado não existe.")

    if action == "/__action/mkdir":
        if not target.is_dir():
            raise HTTPRequestError(400, "Bad Request", "A pasta de destino não é válida.")
        name = _validate_name(_form_value(fields, "name"))
        destination = target / name
        try:
            destination.mkdir()
        except FileExistsError as error:
            raise HTTPRequestError(409, "Conflict", "Já existe um item com esse nome.") from error
        return relative_path

    if target == STORAGE_ROOT.resolve():
        raise HTTPRequestError(400, "Bad Request", "Não é permitido alterar a pasta raiz.")

    parent = target.parent
    if action == "/__action/delete":
        try:
            if target.is_dir():
                target.rmdir()
            else:
                target.unlink()
        except OSError as error:
            if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                raise HTTPRequestError(409, "Conflict", "A pasta precisa estar vazia antes de ser excluída.") from error
            raise
        return parent.relative_to(STORAGE_ROOT.resolve()).as_posix() or "."

    if action == "/__action/rename":
        name = _validate_name(_form_value(fields, "new_name"))
        destination = parent / name
        if destination.exists() or destination.is_symlink():
            raise HTTPRequestError(409, "Conflict", "Já existe um item com esse nome.")
        target.rename(destination)
        return parent.relative_to(STORAGE_ROOT.resolve()).as_posix() or "."

    raise HTTPRequestError(404, "Not Found", "Ação não encontrada.")


def _send_http_error(connection_socket: socket.socket, error: HTTPRequestError) -> None:
    send_response(
        connection_socket,
        error.status,
        error.reason,
        _error_body(error.status, error.reason, error.message),
    )


def handle_upload(connection_socket: socket.socket, request) -> None:
    content_type = request.headers.get("content-type", "")
    filename, file_bytes = parse_multipart_file(request.body, content_type, field_name="file")
    with _STORAGE_LOCK, _FILE_ACTION_LOCK:
        saved_path = save_uploaded_file(STORAGE_ROOT, request.target, filename, file_bytes)
    location = upload_redirect_target(request.target)
    send_response(
        connection_socket,
        303,
        "See Other",
        b"",
        extra_headers=(f"Location: {location}".encode("ascii"),),
    )
    LOGGER.info("Upload recebido: %s (%d bytes)", saved_path.name, len(file_bytes))


def _action_error(status: int, reason: str, message: str) -> HTTPRequestError:
    return HTTPRequestError(status, reason, message)


def _validate_action_name(value: str) -> str:
    if "/" in value or "\\" in value:
        raise _action_error(400, "Bad Request", "Nome de arquivo inválido.")
    return sanitize_upload_filename(value)


def _resolve_inside_storage(path: Path, root: Path) -> Path:
    try:
        resolved_path = path.resolve()
        resolved_path.relative_to(root)
        return resolved_path
    except (ValueError, RuntimeError) as error:
        raise _action_error(403, "Forbidden", "Acesso fora do diretório de armazenamento recusado.") from error


def _resolve_action_directory(root: Path, directory: str) -> Path:
    if not directory.startswith("/") or directory.startswith("//") or "\\" in directory:
        raise _action_error(400, "Bad Request", "O diretório informado é inválido.")
    if "\x00" in directory:
        raise _action_error(400, "Bad Request", "O diretório informado é inválido.")

    try:
        parsed_directory = urlsplit(directory)
        if parsed_directory.netloc or parsed_directory.query or parsed_directory.fragment:
            raise _action_error(400, "Bad Request", "O diretório informado é inválido.")
        relative_directory = parsed_directory.path.lstrip("/")
        resolved_directory = _resolve_inside_storage(root / relative_directory, root)
    except ValueError as error:
        raise _action_error(403, "Forbidden", "Acesso fora do diretório de armazenamento recusado.") from error

    if not resolved_directory.exists() or not resolved_directory.is_dir():
        raise _action_error(404, "Not Found", "A pasta informada não existe.")
    return resolved_directory


def handle_file_action(connection_socket: socket.socket, request) -> None:
    """Run one urlencoded file action and return a same-origin PRG response."""
    action_path = urlsplit(request.target).path
    actions = {
        "/__action/mkdir": "mkdir",
        "/__action/delete": "delete",
        "/__action/rename": "rename",
    }
    action = actions.get(action_path)
    if action is None:
        send_response(connection_socket, 404, "Not Found", _error_body(404, "Not Found", "A rota de ação não existe."))
        return

    try:
        form = parse_qs(request.body.decode("utf-8"), keep_blank_values=True)
    except (UnicodeDecodeError, ValueError) as error:
        raise _action_error(400, "Bad Request", "Corpo de formulário inválido.") from error

    def field(name: str, default: str | None = None) -> str:
        values = form.get(name)
        if not values:
            if default is not None:
                return default
            raise _action_error(400, "Bad Request", f"Campo obrigatório ausente: {name}.")
        if len(values) != 1:
            raise _action_error(400, "Bad Request", f"Campo duplicado: {name}.")
        return values[0]

    directory = field("dir", "/")
    root = STORAGE_ROOT.resolve()
    with _FILE_ACTION_LOCK:
        parent = _resolve_action_directory(root, directory)
        name = _validate_action_name(field("name"))
        target = parent / name

        resolved_target = _resolve_inside_storage(target, root)

        try:
            if action == "mkdir":
                target.mkdir(parents=False, exist_ok=False)
            elif action == "delete":
                if not target.exists() and not target.is_symlink():
                    raise _action_error(404, "Not Found", "O item a excluir não existe.")
                if resolved_target == root:
                    raise _action_error(403, "Forbidden", "A raiz do armazenamento não pode ser removida.")
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            else:
                new_name = _validate_action_name(field("new_name"))
                new_target = parent / new_name
                _resolve_inside_storage(new_target, root)
                if not target.exists() and not target.is_symlink():
                    raise _action_error(404, "Not Found", "O item a renomear não existe.")
                if resolved_target == root:
                    raise _action_error(403, "Forbidden", "A raiz do armazenamento não pode ser renomeada.")
                if new_target.exists() or new_target.is_symlink():
                    raise _action_error(409, "Conflict", "Já existe um item com o novo nome.")
                target.rename(new_target)
        except FileExistsError as error:
            raise _action_error(409, "Conflict", "Já existe um item com esse nome.") from error
        except (FileNotFoundError, NotADirectoryError) as error:
            raise _action_error(404, "Not Found", "O item ou diretório informado não existe.") from error
        except PermissionError as error:
            raise _action_error(403, "Forbidden", "A operação não é permitida.") from error
        except OSError as error:
            LOGGER.exception("Falha na ação de arquivo %s", action)
            raise _action_error(500, "Internal Server Error", "Falha ao executar a operação de arquivo.") from error

    location = quote(directory, safe="/")
    send_response(
        connection_socket,
        303,
        "See Other",
        b"",
        extra_headers=(f"Location: {location}".encode("ascii"),),
    )


''' Faz o atendimento, recebendo e interpretando a requisição '''
def handle_client(connection_socket: socket.socket, address: tuple[str, int]):
    try:
        request = read_http_request(connection_socket)

        if request.method == "GET":
            try:
                body, content_type = file_management(request.target, STORAGE_ROOT)
            except HTTPRequestError as error:
                _send_http_error(connection_socket, error)
                return
            except FileNotFoundError:
                send_response(connection_socket, 404, "Not Found", _error_body(404, "Not Found", "O recurso solicitado não existe."))
                return
            except PermissionError:
                send_response(connection_socket, 403, "Forbidden", _error_body(403, "Forbidden", "Acesso negado."))
                return
            except OSError:
                LOGGER.exception("Erro ao ler o recurso solicitado por %s", address)
                send_response(connection_socket, 500, "Internal Server Error", _error_body(500, "Internal Server Error", "Falha ao ler o recurso."))
                return
            send_response(connection_socket, 200, "OK", body, content_type)
            LOGGER.info("Requisição GET atendida para %s", address)
            return

        if request.method == "POST":
            content_type = request.headers.get("content-type", "").lower()
            if content_type.startswith("multipart/form-data"):
                try:
                    handle_upload(connection_socket, request)
                except HTTPRequestError as error:
                    _send_http_error(connection_socket, error)
                return
            if content_type.startswith("application/x-www-form-urlencoded"):
                try:
                    fields = parse_qs(request.body.decode("utf-8"), keep_blank_values=True)
                    if "path" in fields:
                        if urlsplit(request.target).path not in {
                            "/__action/mkdir",
                            "/__action/delete",
                            "/__action/rename",
                        }:
                            send_response(
                                connection_socket,
                                404,
                                "Not Found",
                                _error_body(404, "Not Found", "Ação não encontrada."),
                            )
                            return
                        with _STORAGE_LOCK:
                            redirect_path = _handle_file_action(request)
                        send_response(
                            connection_socket,
                            303,
                            "See Other",
                            b"",
                            extra_headers=(f"Location: {_directory_url(redirect_path)}".encode("ascii"),),
                        )
                    else:
                        handle_file_action(connection_socket, request)
                    return
                except UnicodeDecodeError:
                    _send_http_error(
                        connection_socket,
                        HTTPRequestError(400, "Bad Request", "Corpo de formulário inválido."),
                    )
                except HTTPRequestError as error:
                    _send_http_error(connection_socket, error)
                except PermissionError:
                    _send_http_error(connection_socket, HTTPRequestError(403, "Forbidden", "Acesso negado."))
                except OSError:
                    LOGGER.exception("Erro ao executar uma ação de arquivo solicitada por %s", address)
                    _send_http_error(
                        connection_socket,
                        HTTPRequestError(500, "Internal Server Error", "Não foi possível concluir a ação."),
                    )
            send_response(connection_socket, 415, "Unsupported Media Type", _error_body(415, "Unsupported Media Type", "Tipo de conteúdo POST não suportado."))
            return

        send_response(
            connection_socket,
            405,
            "Method Not Allowed",
            _error_body(405, "Method Not Allowed", "Método HTTP não permitido."),
            extra_headers=(b"Allow: GET, POST",),
        )

    except HTTPRequestError as error:
        try:
            _send_http_error(connection_socket, error)
        except OSError:
            LOGGER.exception("Não foi possível enviar resposta de erro para %s", address)
    except OSError:
        LOGGER.exception("Erro de comunicação com o cliente %s", address)
    finally:
        connection_socket.close()


def accept_connection(server_socket: socket.socket) -> None:
    while True:
        connection_socket, address = server_socket.accept()
        LOGGER.info("Conexão recebida de %s", address)
        client_thread = threading.Thread(
            target=handle_client,
            args=(connection_socket, address),
            name=f"cliente-{address[0]}:{address[1]}",
            daemon=True,
        )
        client_thread.start()
