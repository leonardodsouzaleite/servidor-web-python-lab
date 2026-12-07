import socket
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode

import WebServerMT


class FileActionHTTPTests(unittest.TestCase):
    def send_action(self, root: Path, endpoint: str, fields: dict[str, str]) -> bytes:
        body = urlencode(fields).encode("utf-8")
        wire = (
            f"POST {endpoint} HTTP/1.1\r\nHost: localhost\r\n"
            "Content-Type: application/x-www-form-urlencoded; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode("ascii") + body
        server, client = socket.socketpair()
        try:
            with patch.object(WebServerMT, "STORAGE_ROOT", root):
                worker = threading.Thread(
                    target=WebServerMT.handle_client,
                    args=(server, ("local", 1)),
                )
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
                self.assertFalse(worker.is_alive())
            return bytes(response)
        finally:
            server.close()
            client.close()

    def test_mkdir_and_duplicate_returns_conflict(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            fields = {"dir": "/", "name": "documentos"}

            response = self.send_action(root, "/__action/mkdir", fields)
            self.assertTrue((root / "documentos").is_dir())
            self.assertIn(b"HTTP/1.1 303 See Other", response)

            response = self.send_action(root, "/__action/mkdir", fields)
            self.assertIn(b"HTTP/1.1 409 Conflict", response)

    def test_delete_file_and_non_empty_directory_recursively(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "arquivo.txt").write_text("conteudo")
            folder = root / "pasta"
            (folder / "subpasta").mkdir(parents=True)
            (folder / "subpasta" / "arquivo.txt").write_text("conteudo")

            response = self.send_action(
                root, "/__action/delete", {"dir": "/", "name": "arquivo.txt"}
            )
            self.assertFalse((root / "arquivo.txt").exists())
            self.assertIn(b"HTTP/1.1 303 See Other", response)

            response = self.send_action(
                root, "/__action/delete", {"dir": "/", "name": "pasta"}
            )
            self.assertFalse(folder.exists())
            self.assertIn(b"HTTP/1.1 303 See Other", response)

    def test_rename_and_existing_destination_returns_conflict(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "antigo.txt").write_text("origem")
            (root / "existente.txt").write_text("destino")

            response = self.send_action(
                root,
                "/__action/rename",
                {"dir": "/", "name": "antigo.txt", "new_name": "novo.txt"},
            )
            self.assertIn(b"HTTP/1.1 303 See Other", response)
            self.assertEqual((root / "novo.txt").read_text(), "origem")
            self.assertFalse((root / "antigo.txt").exists())

            response = self.send_action(
                root,
                "/__action/rename",
                {"dir": "/", "name": "novo.txt", "new_name": "existente.txt"},
            )
            self.assertIn(b"HTTP/1.1 409 Conflict", response)
            self.assertEqual((root / "existente.txt").read_text(), "destino")

    def test_redirect_percent_encodes_unicode_directory(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder_name = "ação e espaço"
            (root / folder_name).mkdir()
            response = self.send_action(
                root,
                "/__action/mkdir",
                {"dir": f"/{folder_name}/", "name": "nova"},
            )

            self.assertIn(b"HTTP/1.1 303 See Other", response)
            self.assertIn(b"Location: /a%C3%A7%C3%A3o%20e%20espa%C3%A7o/", response)
            self.assertEqual(response.split(b"\r\n\r\n", 1)[1], b"")
            self.assertTrue((root / folder_name / "nova").is_dir())

    def test_traversal_and_invalid_item_names_are_rejected(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "storage"
            root.mkdir()
            outside = Path(temporary) / "fora.txt"
            outside.write_text("preservado")

            response = self.send_action(
                root,
                "/__action/delete",
                {"dir": "/../../", "name": "fora.txt"},
            )
            self.assertIn(b"HTTP/1.1 403 Forbidden", response)
            self.assertEqual(outside.read_text(), "preservado")

            response = self.send_action(
                root,
                "/__action/mkdir",
                {"dir": "/", "name": "../fora.txt"},
            )
            self.assertIn(b"HTTP/1.1 400 Bad Request", response)
            self.assertEqual(outside.read_text(), "preservado")

    def test_unknown_action_and_missing_item_return_not_found(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            fields = {"dir": "/", "name": "ausente"}

            response = self.send_action(root, "/__action/unknown", fields)
            self.assertIn(b"HTTP/1.1 404 Not Found", response)

            response = self.send_action(root, "/__action/delete", fields)
            self.assertIn(b"HTTP/1.1 404 Not Found", response)


if __name__ == "__main__":
    unittest.main()
