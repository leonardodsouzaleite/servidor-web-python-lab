import socket
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from unittest.mock import patch

import WebServerMT
from http_protocol import HTTPRequestError


class DirectoryListingTests(unittest.TestCase):
    def test_lists_storage_contents_and_applies_type_filter(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "relatorios").mkdir()
            (root / "anotacoes.txt").write_text("texto")
            (root / "imagem.png").write_bytes(b"png")
            (root / ".oculto").write_text("nao mostrar")

            body, content_type = WebServerMT.file_management("/?type=.txt", root)
            page = body.decode("utf-8")

            self.assertEqual(content_type, "text/html; charset=utf-8")
            self.assertIn("anotacoes.txt", page)
            self.assertNotIn("imagem.png", page)
            self.assertNotIn(".oculto", page)
            self.assertIn('option value=".txt" selected', page)
            self.assertIn('option value="relatorios"', page)
            self.assertIn('data-url="/anotacoes.txt"', page)
            self.assertIn('id="selected-open"', page)

    def test_lists_nested_directory_with_encoded_names_and_parent_link(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            nested = root / "relatorios e acao"
            nested.mkdir()
            (nested / "resumo.txt").write_text("conteudo")

            body, _ = WebServerMT.file_management("/relatorios%20e%20acao/", root)
            page = body.decode("utf-8")

            self.assertIn("resumo.txt", page)
            self.assertIn("Voltar (..)", page)
            self.assertIn("relatorios e acao", page)

    def test_server_source_files_are_not_exposed(self):
        with TemporaryDirectory() as temp:
            with self.assertRaises(FileNotFoundError):
                WebServerMT.file_management("/WebServerMT.py", temp)
            with self.assertRaises(HTTPRequestError) as context:
                WebServerMT.file_management("/%2e%2e/WebServerMT.py", temp)
            self.assertEqual(context.exception.status, 403)


class FileActionTests(unittest.TestCase):
    def post_action(self, target: str, fields: dict[str, str]) -> bytes:
        body = urlencode(fields).encode("utf-8")
        request = (
            f"POST {target} HTTP/1.1\r\nHost: localhost\r\n"
            "Content-Type: application/x-www-form-urlencoded\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode("ascii") + body
        server, client = socket.socketpair()
        worker = threading.Thread(target=WebServerMT.handle_client, args=(server, ("local", 1)))
        with patch.object(WebServerMT, "STORAGE_ROOT", self.root):
            worker.start()
            client.sendall(request)
            client.shutdown(socket.SHUT_WR)
            response = bytearray()
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                response.extend(chunk)
            worker.join(timeout=2)
        client.close()
        self.assertFalse(worker.is_alive())
        return bytes(response)

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_mkdir_rename_and_delete_actions_return_to_directory(self):
        response = self.post_action(
            "/__action/mkdir",
            {"path": ".", "name": "Nova pasta"},
        )
        self.assertIn(b"HTTP/1.1 303 See Other", response)
        self.assertIn(b"Location: /", response)
        self.assertTrue((self.root / "Nova pasta").is_dir())

        (self.root / "antigo.txt").write_text("arquivo")
        response = self.post_action(
            "/__action/rename",
            {"path": "antigo.txt", "new_name": "novo arquivo.txt"},
        )
        self.assertIn(b"HTTP/1.1 303 See Other", response)
        self.assertTrue((self.root / "novo arquivo.txt").is_file())
        self.assertFalse((self.root / "antigo.txt").exists())

        response = self.post_action(
            "/__action/delete",
            {"path": "novo arquivo.txt"},
        )
        self.assertIn(b"HTTP/1.1 303 See Other", response)
        self.assertIn(b"Location: /", response)
        self.assertFalse((self.root / "novo arquivo.txt").exists())

    def test_non_empty_folder_cannot_be_deleted(self):
        folder = self.root / "nao-vazia"
        folder.mkdir()
        (folder / "arquivo.txt").write_text("conteudo")

        response = self.post_action(
            "/__action/delete",
            {"path": "nao-vazia"},
        )

        self.assertIn(b"HTTP/1.1 409 Conflict", response)
        self.assertTrue((folder / "arquivo.txt").exists())

    def test_action_rejects_storage_traversal(self):
        response = self.post_action(
            "/__action/delete",
            {"path": "../fora.txt"},
        )

        self.assertIn(b"HTTP/1.1 403 Forbidden", response)

    def test_action_conflict_does_not_overwrite_existing_file(self):
        (self.root / "origem.txt").write_text("original")
        (self.root / "destino.txt").write_text("preservar")

        response = self.post_action(
            "/__action/rename",
            {"path": "origem.txt", "new_name": "destino.txt"},
        )

        self.assertIn(b"HTTP/1.1 409 Conflict", response)
        self.assertEqual((self.root / "destino.txt").read_text(), "preservar")
        self.assertTrue((self.root / "origem.txt").exists())


if __name__ == "__main__":
    unittest.main()
