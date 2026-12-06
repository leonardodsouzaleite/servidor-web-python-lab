"""Small, dependency-free HTTP/1.x request helpers for the lab server.

The implementation intentionally supports Content-Length bodies only. Chunked
transfer encoding is rejected explicitly because it is outside this project's
scope.
"""

from __future__ import annotations

from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from pathlib import Path, PureWindowsPath
import os
import re
import tempfile
from typing import Mapping
from urllib.parse import unquote, urlsplit

HEADER_SEPARATOR = b"\r\n\r\n"
READ_CHUNK_SIZE = 64 * 1024
MAX_HEADER_BYTES = 64 * 1024
# More than enough for the project's 10 MB demonstrations, while avoiding an
# unbounded allocation if a client announces an unreasonable body size.
MAX_REQUEST_BODY_BYTES = 256 * 1024 * 1024


class HTTPRequestError(Exception):
    """An HTTP parsing/validation error that can be returned to the client."""

    def __init__(self, status: int, reason: str, message: str):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class HTTPRequest:
    method: str
    target: str
    version: str
    headers: Mapping[str, str]
    body: bytes


def read_http_request(connection_socket) -> HTTPRequest:
    """Read one complete request, including its Content-Length body.

    recv() returns arbitrary chunks of a TCP byte stream. This function does
    not assume that a call corresponds to a complete header, HTTP request, or
    application-level file.
    """
    received = bytearray()
    while HEADER_SEPARATOR not in received:
        if len(received) >= MAX_HEADER_BYTES:
            raise HTTPRequestError(431, "Request Header Fields Too Large", "Cabeçalho HTTP muito grande.")
        chunk = connection_socket.recv(min(READ_CHUNK_SIZE, MAX_HEADER_BYTES - len(received)))
        if not chunk:
            raise HTTPRequestError(400, "Bad Request", "Conexão encerrada antes do fim dos cabeçalhos HTTP.")
        received.extend(chunk)

    separator_index = received.index(HEADER_SEPARATOR)
    raw_headers = bytes(received[:separator_index])
    body_buffer = bytearray(received[separator_index + len(HEADER_SEPARATOR):])

    try:
        header_text = raw_headers.decode("iso-8859-1")
    except UnicodeDecodeError as exc:  # pragma: no cover - ISO-8859-1 maps all bytes
        raise HTTPRequestError(400, "Bad Request", "Cabeçalho HTTP inválido.") from exc

    lines = header_text.split("\r\n")
    request_line = lines[0].split()
    if len(request_line) != 3:
        raise HTTPRequestError(400, "Bad Request", "Linha de requisição HTTP inválida.")

    method, target, version = request_line
    if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", method):
        raise HTTPRequestError(400, "Bad Request", "Método HTTP inválido.")
    if version not in ("HTTP/1.0", "HTTP/1.1"):
        raise HTTPRequestError(400, "Bad Request", "Versão HTTP não suportada.")
    if (not target.startswith("/") or target.startswith("//")
            or "\r" in target or "\n" in target):
        raise HTTPRequestError(400, "Bad Request", "O servidor aceita apenas alvos HTTP no formato origin-form.")
    try:
        target.encode("ascii")
    except UnicodeEncodeError as exc:
        raise HTTPRequestError(400, "Bad Request", "Use percent-encoding para caracteres não ASCII na URL.") from exc

    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line or line[0] in " \t" or ":" not in line:
            raise HTTPRequestError(400, "Bad Request", "Cabeçalho HTTP malformado.")
        name, value = line.split(":", 1)
        name = name.strip().lower()
        if not name or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-z-]+", name):
            raise HTTPRequestError(400, "Bad Request", "Nome de cabeçalho HTTP inválido.")
        if name in headers:
            # In particular, duplicate Content-Length values are ambiguous.
            raise HTTPRequestError(400, "Bad Request", f"Cabeçalho duplicado: {name}.")
        headers[name] = value.strip()

    transfer_encoding = headers.get("transfer-encoding", "").lower()
    if transfer_encoding and transfer_encoding != "identity":
        raise HTTPRequestError(501, "Not Implemented", "Transfer-Encoding chunked não é suportado nesta versão.")

    raw_length = headers.get("content-length")
    if raw_length is None:
        if method.upper() in {"POST", "PUT", "PATCH"}:
            raise HTTPRequestError(411, "Length Required", "A requisição precisa informar Content-Length.")
        content_length = 0
    else:
        if not raw_length.isdecimal() or len(raw_length) > 20:
            raise HTTPRequestError(400, "Bad Request", "Content-Length inválido.")
        content_length = int(raw_length)
        if content_length > MAX_REQUEST_BODY_BYTES:
            raise HTTPRequestError(413, "Content Too Large", "O corpo da requisição excede o limite configurado.")

    if len(body_buffer) > content_length:
        del body_buffer[content_length:]

    while len(body_buffer) < content_length:
        remaining = content_length - len(body_buffer)
        chunk = connection_socket.recv(min(READ_CHUNK_SIZE, remaining))
        if not chunk:
            raise HTTPRequestError(400, "Bad Request", "Conexão encerrada antes do recebimento completo do corpo HTTP.")
        body_buffer.extend(chunk)

    return HTTPRequest(
        method=method.upper(),
        target=target,
        version=version,
        headers=headers,
        body=bytes(body_buffer),
    )


def parse_multipart_file(body: bytes, content_type: str, field_name: str = "file") -> tuple[str, bytes]:
    """Extract a binary file part from a multipart/form-data request."""
    if not content_type:
        raise HTTPRequestError(400, "Bad Request", "Content-Type ausente no upload.")

    # BytesParser handles MIME boundaries and binary payloads without decoding
    # file contents as text. Only the MIME headers are decoded as ASCII.
    try:
        mime_headers = (
            f"Content-Type: {content_type}\r\n"
            "MIME-Version: 1.0\r\n\r\n"
        ).encode("ascii")
    except UnicodeEncodeError as exc:
        raise HTTPRequestError(400, "Bad Request", "Content-Type inválido.") from exc

    try:
        message = BytesParser(policy=policy.default).parsebytes(mime_headers + body)
    except Exception as exc:
        raise HTTPRequestError(400, "Bad Request", "Corpo multipart inválido.") from exc

    if message.get_content_type().lower() != "multipart/form-data" or not message.is_multipart():
        raise HTTPRequestError(415, "Unsupported Media Type", "O upload precisa usar multipart/form-data.")

    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        if part.get_param("name", header="content-disposition") != field_name:
            continue
        filename = part.get_filename()
        if filename is None:
            raise HTTPRequestError(400, "Bad Request", "O campo 'file' não contém um nome de arquivo.")
        payload = part.get_payload(decode=True)
        if payload is None:
            raise HTTPRequestError(400, "Bad Request", "Não foi possível interpretar os bytes do arquivo.")
        return sanitize_upload_filename(filename), payload

    raise HTTPRequestError(400, "Bad Request", f"Campo de upload '{field_name}' não encontrado.")


def sanitize_upload_filename(filename: str) -> str:
    """Keep only a safe filename, stripping browser/client-supplied paths."""
    if "\x00" in filename:
        raise HTTPRequestError(400, "Bad Request", "Nome de arquivo inválido.")

    # A browser may send C:\\fakepath\\name.txt; handle both path styles even
    # when the server itself is running on POSIX.
    normalized = filename.replace("\\", "/")
    name = normalized.rsplit("/", 1)[-1].strip()
    if name in {"", ".", ".."} or PureWindowsPath(name).name in {"", ".", ".."}:
        raise HTTPRequestError(400, "Bad Request", "Nome de arquivo inválido.")
    if any(ord(character) < 32 for character in name):
        raise HTTPRequestError(400, "Bad Request", "Nome de arquivo contém caracteres de controle.")
    return name


def save_uploaded_file(storage_root: Path | str, request_target: str, filename: str, data: bytes) -> Path:
    """Save an upload inside the requested storage directory without overwrite.

    The temporary file is published only after the complete body was received.
    Creating the final hard link is atomic and fails if the name already exists.
    """
    root = Path(storage_root).resolve()
    root.mkdir(parents=True, exist_ok=True)

    try:
        request_path = urlsplit(request_target).path
        relative_directory = unquote(request_path, errors="strict").lstrip("/")
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPRequestError(400, "Bad Request", "Caminho de destino inválido.") from exc
    if "\x00" in relative_directory:
        raise HTTPRequestError(400, "Bad Request", "Caminho de destino inválido.")

    directory = (root / relative_directory).resolve()
    try:
        directory.relative_to(root)
    except ValueError as exc:
        raise HTTPRequestError(403, "Forbidden", "Acesso fora do diretório de armazenamento recusado.") from exc
    if not directory.exists() or not directory.is_dir():
        raise HTTPRequestError(404, "Not Found", "A pasta de destino não existe.")

    safe_name = sanitize_upload_filename(filename)
    destination = directory / safe_name
    try:
        destination.resolve().relative_to(root)
    except ValueError as exc:
        raise HTTPRequestError(403, "Forbidden", "Destino fora do armazenamento recusado.") from exc

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".upload-", suffix=".part", dir=directory, delete=False
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(data)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())

        try:
            # Same-directory hard link gives an atomic no-overwrite publish.
            os.link(temporary_path, destination)
        except FileExistsError as exc:
            raise HTTPRequestError(409, "Conflict", "Já existe um arquivo com esse nome.") from exc
        return destination
    except HTTPRequestError:
        raise
    except OSError as exc:
        raise HTTPRequestError(500, "Internal Server Error", "Falha ao salvar o arquivo recebido.") from exc
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def upload_redirect_target(request_target: str) -> str:
    """Return a same-origin PRG Location pointing to the directory just used."""
    parsed = urlsplit(request_target)
    path = parsed.path or "/"
    # request-target validation already rejects CR/LF and absolute URLs.
    return path + (f"?{parsed.query}" if parsed.query else "")