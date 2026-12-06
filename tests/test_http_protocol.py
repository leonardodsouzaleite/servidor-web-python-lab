import socket
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import WebServerMT
from http_protocol import (
    HTTPRequestError,
    parse_multipart_file,
    read_http_request,
    save_uploaded_file,
    sanitize_upload_filename,
)


class ReadHTTPRequestTests(unittest.TestCase):
    def read_from_wire(self, pieces):
        server, client = socket.socketpair()
        try:
            for piece in pieces:
                client.sendall(piece)
            client.shutdown(socket.SHUT_WR)
            return read_http_request(server)
        finally:
            server.close()
            client.close()

    def test_reads_headers_and_body_arriving_in_fragments(self):
        payload = bytes(range(256)) * 400
        headers = (
            b"POST /docs/ HTTP/1.1\r\nHost: localhost\r\n"
            b"Content-Type: application/octet-stream\r\n"
            + f"Content-Length: {len(payload)}\r\n\r\n".encode()
        )
        request = self.read_from_wire([headers[:17], headers[17:], payload[:100], payload[100:65000], payload[65000:]])
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.target, "/docs/")
        self.assertEqual(request.headers["content-length"], str(len(payload)))
        self.assertEqual(request.body, payload)

    def test_get_without_body_is_supported(self):
        request = self.read_from_wire([b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n"])
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.body, b"")

    def test_incomplete_body_is_rejected(self):
        with self.assertRaisesRegex(HTTPRequestError, "recebimento completo"):
            self.read_from_wire([b"POST / HTTP/1.1\r\nContent-Length: 5\r\n\r\nabc"])

    def test_malformed_header_is_rejected(self):
        with self.assertRaises(HTTPRequestError):
            self.read_from_wire([b"GET / HTTP/1.1\r\nInvalidHeader\r\n\r\n"])

    def test_chunked_transfer_is_explicitly_rejected(self):
        with self.assertRaisesRegex(HTTPRequestError, "chunked"):
            self.read_from_wire([b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"])

    def test_unreasonable_content_length_is_rejected(self):
        with self.assertRaises(HTTPRequestError) as context:
            self.read_from_wire([b"POST / HTTP/1.1\r\nContent-Length: 999999999999999999999999\r\n\r\n"])
        self.assertEqual(context.exception.status, 400)

    def test_double_slash_authority_target_is_rejected(self):
        with self.assertRaises(HTTPRequestError):
            self.read_from_wire([b"GET //example.com/ HTTP/1.1\r\nHost: localhost\r\n\r\n"])

    def test_post_without_content_length_returns_411(self):
        with self.assertRaises(HTTPRequestError) as context:
            self.read_from_wire([b"POST / HTTP/1.1\r\nHost: localhost\r\n\r\n"])
        self.assertEqual(context.exception.status, 411)

    def test_body_above_limit_returns_413_before_waiting_for_payload(self):
        from http_protocol import MAX_REQUEST_BODY_BYTES
        with self.assertRaises(HTTPRequestError) as context:
            self.read_from_wire([
                b"POST / HTTP/1.1\r\nContent-Length: "
                + str(MAX_REQUEST_BODY_BYTES + 1).encode()
                + b"\r\n\r\n"
            ])
        self.assertEqual(context.exception.status, 413)


class MultipartTests(unittest.TestCase):
    def test_extracts_binary_file_without_text_decoding(self):
        boundary = "----LabBoundary9f"
        binary = b"\x00\xff\x89PNG\r\n\x1a\n\x00file-bytes\r\n"
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"relatorio-ação.bin\"\r\n".encode("utf-8")
            + b"Content-Type: application/octet-stream\r\n\r\n"
            + binary
            + f"\r\n--{boundary}--\r\n".encode("ascii")
        )
        filename, contents = parse_multipart_file(body, f"multipart/form-data; boundary={boundary}")
        self.assertEqual(filename, "relatorio-ação.bin")
        self.assertEqual(contents, binary)

    def test_missing_file_field_is_rejected(self):
        boundary = "b"
        body = b"--b\r\nContent-Disposition: form-data; name=\"other\"\r\n\r\nx\r\n--b--\r\n"
        with self.assertRaises(HTTPRequestError):
            parse_multipart_file(body, f"multipart/form-data; boundary={boundary}")

    def test_windows_fakepath_is_reduced_to_filename(self):
        self.assertEqual(sanitize_upload_filename(r"C:\\fakepath\\arquivo.txt"), "arquivo.txt")


class SaveUploadTests(unittest.TestCase):
    def test_saves_upload_inside_storage(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "docs").mkdir()
            saved = save_uploaded_file(root, "/docs/", "arquivo.bin", b"\x00\xffdata")
            self.assertEqual(saved.read_bytes(), b"\x00\xffdata")
            self.assertEqual(saved.parent, root / "docs")

    def test_existing_file_is_not_overwritten(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "arquivo.txt").write_text("original")
            with self.assertRaisesRegex(HTTPRequestError, "409|Já existe"):
                save_uploaded_file(root, "/", "arquivo.txt", b"novo")
            self.assertEqual((root / "arquivo.txt").read_text(), "original")

    def test_path_traversal_is_blocked(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "storage"
            root.mkdir()
            with self.assertRaises(HTTPRequestError) as context:
                save_uploaded_file(root, "/../../outside/", "x.txt", b"x")
            self.assertEqual(context.exception.status, 403)

    def test_interrupted_http_upload_returns_400_without_publishing_partial_file(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            server, client = socket.socketpair()
            wire = (
                b"POST / HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: multipart/form-data; boundary=broken\r\n"
                b"Content-Length: 100\r\n\r\nshort-body"
            )
            with patch.object(WebServerMT, "STORAGE_ROOT", root):
                worker = threading.Thread(target=WebServerMT.handle_client, args=(server, ("local", 1)))
                worker.start()
                client.sendall(wire)
                client.shutdown(socket.SHUT_WR)
                response = bytearray()
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response.extend(chunk)
                worker.join(timeout=2)
            client.close()
            self.assertIn(b"HTTP/1.1 400 Bad Request", response)
            self.assertEqual(list(root.iterdir()), [])

    def test_upload_http_handler_returns_303_and_saves_file(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "docs").mkdir()
            boundary = "----TestBoundary"
            payload = b"file\x00payload\xff"
            multipart = (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"demo.bin\"\r\n".encode()
                + b"Content-Type: application/octet-stream\r\n\r\n"
                + payload
                + f"\r\n--{boundary}--\r\n".encode()
            )
            wire = (
                b"POST /docs/ HTTP/1.1\r\nHost: localhost\r\n"
                + f"Content-Type: multipart/form-data; boundary={boundary}\r\n".encode()
                + f"Content-Length: {len(multipart)}\r\n\r\n".encode()
                + multipart
            )
            server, client = socket.socketpair()
            with patch.object(WebServerMT, "STORAGE_ROOT", root):
                worker = threading.Thread(target=WebServerMT.handle_client, args=(server, ("local", 1)))
                worker.start()
                client.sendall(wire)
                response = bytearray()
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response.extend(chunk)
                worker.join(timeout=2)
            client.close()
            self.assertIn(b"HTTP/1.1 303 See Other", response)
            self.assertIn(b"Location: /docs/", response)
            self.assertEqual((root / "docs" / "demo.bin").read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
