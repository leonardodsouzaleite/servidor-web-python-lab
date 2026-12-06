import logging
import mimetypes
import socket
import threading
from pathlib import Path
from urllib.parse import unquote, urlsplit

from http_protocol import HTTPRequestError, parse_multipart_file, read_http_request, save_uploaded_file, upload_redirect_target


DEFAULT_PORT = 6789
PROJECT_ROOT = Path(__file__).resolve().parent
DOCUMENT_ROOT = PROJECT_ROOT
STORAGE_ROOT = PROJECT_ROOT / "storage"
LOGGER = logging.getLogger(__name__)


''' Cria e prepara o server para as conexões multithreads '''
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


''' Busca e lê o arquivo da conexão, também exibe erros caso o arquivo não exista '''
def file_management(request_target: str, document_root: Path | str = DOCUMENT_ROOT) -> tuple[bytes, str]:
    root = Path(document_root).resolve()
    relative_path = unquote(urlsplit(request_target).path).lstrip("/")
    requested_file = (root / relative_path).resolve()
    try:
        requested_file.relative_to(root)
    except ValueError as error:
        raise FileNotFoundError(request_target) from error
    if not requested_file.is_file():
        raise FileNotFoundError(request_target)
    content = requested_file.read_bytes()
    content_type = mimetypes.guess_type(requested_file.name)[0]
    return content, content_type or "application/octet-stream"


''' Responde em arquivo HTTP com headers '''
def send_response(connection_socket: socket.socket, status: int, reason: str, body: bytes,
                  content_type: str = "text/html; charset=utf-8",
                  extra_headers: tuple[bytes, ...] = ()) -> None:
    headers = [
        f"HTTP/1.1 {status} {reason}".encode("ascii"),
        f"Content-Type: {content_type}".encode("ascii"),
        f"Content-Length: {len(body)}".encode("ascii"),
        b"Connection: close",
        *extra_headers,
    ]
    connection_socket.sendall(b"\r\n".join(headers) + b"\r\n\r\n" + body)


def _error_body(status: int, reason: str, message: str) -> bytes:
    safe_message = (message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    return (
        f"<!doctype html><html lang='pt-BR'><meta charset='utf-8'>"
        f"<title>{status} {reason}</title><body><h1>{status} {reason}</h1>"
        f"<p>{safe_message}</p></body></html>"
    ).encode("utf-8")


def _send_http_error(connection_socket: socket.socket, error: HTTPRequestError) -> None:
    send_response(connection_socket, error.status, error.reason, _error_body(error.status, error.reason, error.message))


def handle_upload(connection_socket: socket.socket, request) -> None:
    """Handle one browser multipart upload and apply Post/Redirect/Get."""
    content_type = request.headers.get("content-type", "")
    filename, file_bytes = parse_multipart_file(request.body, content_type, field_name="file")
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


''' Faz o atendimento, recebendo e interpretando a requisição '''
def handle_client(connection_socket: socket.socket, address: tuple[str, int]):
    try:
        request = read_http_request(connection_socket)

        if request.method == "GET":
            try:
                body, content_type = file_management(request.target)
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
            # A Pessoa 3 conecta aqui as ações application/x-www-form-urlencoded
            # (/__action/mkdir, /__action/delete e /__action/rename).
            if content_type.startswith("application/x-www-form-urlencoded"):
                send_response(connection_socket, 501, "Not Implemented", _error_body(501, "Not Implemented", "Rota de ação ainda não integrada."))
                return
            send_response(connection_socket, 415, "Unsupported Media Type", _error_body(415, "Unsupported Media Type", "Tipo de conteúdo POST não suportado."))
            return

        send_response(
            connection_socket, 405, "Method Not Allowed",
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


''' Diferentemente do WebServer.py, atende cada conexão em uma thread própria. '''
def accept_connection(server_socket: socket.socket):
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
