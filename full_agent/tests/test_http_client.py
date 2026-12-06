from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import unittest
from unittest.mock import patch

from full_agent.tool_system.builtin.http_client import HttpClient
from full_agent.tool_system.errors import ToolFailure


def address(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 80))


class TestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/text")
            self.end_headers()
            return
        if self.path == "/private":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1/private")
            self.end_headers()
            return
        if self.path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
            return
        data = ("本地 HTTP 测试" if self.path == "/text" else "x" * 10000).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.send_response(307)
        self.send_header("Location", "https://other.example/search")
        self.end_headers()

    def log_message(self, *args):
        pass


class HttpClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        cls.worker = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.worker.join()

    def setUp(self):
        self.client = HttpClient()
        self.connect_calls = []

    def local_connect(self, target, timeout=None, **kwargs):
        self.connect_calls.append(target)
        connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        connection.settimeout(timeout)
        connection.connect(self.server.server_address)
        return connection

    def resolve(self, host, port, **kwargs):
        return [address("127.0.0.1" if host == "127.0.0.1" else "93.184.216.34")]

    def request(self, method, path, **kwargs):
        # 仅测试用：将已经通过地址校验的公网 IP 连接转到测试 HTTP 服务。
        with patch("full_agent.tool_system.builtin.http_client.socket.getaddrinfo", side_effect=self.resolve), \
             patch("full_agent.tool_system.builtin.http_client.socket.create_connection", side_effect=self.local_connect):
            return self.client.request(method, "http://public.example" + path, **kwargs)

    def test_reads_body_and_connects_to_the_checked_ip(self):
        response = self.request("GET", "/text")
        self.assertEqual(response.body.decode("utf-8"), "本地 HTTP 测试")
        self.assertFalse(response.truncated)
        self.assertEqual(self.connect_calls, [("93.184.216.34", 80)])

    def test_response_size_is_bounded(self):
        response = self.request("GET", "/large", max_bytes=100)
        self.assertEqual(response.body, b"x" * 100)
        self.assertTrue(response.truncated)

    def test_redirects_are_resolved_and_revalidated(self):
        response = self.request("GET", "/redirect")
        self.assertEqual(response.url, "http://public.example/text")
        self.assertEqual(len(self.connect_calls), 2)
        self.connect_calls.clear()
        with self.assertRaises(ToolFailure) as raised:
            self.request("GET", "/private")
        self.assertEqual(raised.exception.code, "URL_NOT_ALLOWED")
        self.assertEqual(len(self.connect_calls), 1)

    def test_authenticated_post_does_not_follow_redirect(self):
        with self.assertRaises(ToolFailure) as raised:
            self.request("POST", "/search", body=b"{}", headers={"Authorization": "Bearer test-only"})
        self.assertEqual(raised.exception.code, "HTTP_REDIRECT_DENIED")
        self.assertEqual(len(self.connect_calls), 1)

    def test_redirect_loop_is_bounded(self):
        with self.assertRaises(ToolFailure) as raised:
            self.request("GET", "/loop")
        self.assertEqual(raised.exception.code, "TOO_MANY_REDIRECTS")
        self.assertEqual(len(self.connect_calls), 6)

    def test_non_public_and_mixed_dns_answers_are_rejected(self):
        answers = [
            [address("127.0.0.1")], [address("10.0.0.1")], [address("169.254.169.254")],
            [address("::1")], [address("::ffff:127.0.0.1")],
            [address("224.0.0.1")], [address("ff02::1")],
            [address("93.184.216.34"), address("192.168.1.1")],
        ]
        for answer in answers:
            with self.subTest(answer=answer), patch("full_agent.tool_system.builtin.http_client.socket.getaddrinfo", return_value=answer):
                with self.assertRaises(ToolFailure) as raised:
                    self.client.request("GET", "http://example.com")
                self.assertEqual(raised.exception.code, "URL_NOT_ALLOWED")

    def test_invalid_url_is_rejected_before_dns(self):
        with patch("full_agent.tool_system.builtin.http_client.socket.getaddrinfo") as dns:
            for url in ("file:///etc/passwd", "http://user:pass@example.com", "http://example.com:0", "http://example.com/\r\nHeader:x"):
                with self.subTest(url=url), self.assertRaises(ToolFailure) as raised:
                    self.client.request("GET", url)
                self.assertEqual(raised.exception.code, "INVALID_URL")
            dns.assert_not_called()

    def test_network_timeout_becomes_a_structured_failure(self):
        with patch("full_agent.tool_system.builtin.http_client.socket.getaddrinfo", return_value=[address("93.184.216.34")]), \
             patch("full_agent.tool_system.builtin.http_client.socket.create_connection", side_effect=TimeoutError):
            with self.assertRaises(ToolFailure) as raised:
                self.client.request("GET", "http://example.com")
        self.assertEqual(raised.exception.code, "HTTP_TIMEOUT")
        self.assertTrue(raised.exception.retryable)


if __name__ == "__main__":
    unittest.main()
