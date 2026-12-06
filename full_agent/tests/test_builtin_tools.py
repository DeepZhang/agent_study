import json
import os
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from full_agent.core.models import ExecutionContext
from full_agent.tool_system.builtin.fetch import FETCH_SPEC, FetchTool
from full_agent.tool_system.builtin.http_client import HttpResponse
from full_agent.tool_system.builtin.web_search import WEB_SEARCH_SPEC, WebSearchTool
from full_agent.tool_system.errors import ToolFailure
from full_agent.tool_system.executor import ToolExecutor
from full_agent.tool_system.factory import create_executor, create_readonly_executor, create_tool_registry
from full_agent.tool_system.models import ToolCall
from full_agent.tool_system.policy import ToolPolicy


CONTEXT = ExecutionContext("test-user", "test-session", "test-run")


class FakeHttp:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class LocalToolsTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.registry = create_tool_registry(self.root)
        self.executor = create_executor(
            self.registry, allowed_permissions=frozenset({"read_only", "write", "destructive"})
        )

    def call(self, name, **arguments):
        return self.executor.execute(ToolCall("test-call", name, json.dumps(arguments)), CONTEXT)

    def test_file_roundtrip_and_utf8_paging(self):
        result = self.call("write", path="notes/hello.txt", content="中文abcdef")
        self.assertTrue(result.success)
        self.assertEqual(result.data["bytes_written"], 12)
        first = self.call("read", path="notes/hello.txt", max_bytes=4)
        self.assertEqual(first.data["content"], "中")
        self.assertEqual(first.data["next_offset"], 3)
        self.assertTrue(first.data["truncated"])
        rest = self.call("read", path="notes/hello.txt", offset=first.data["next_offset"])
        self.assertEqual(rest.data["content"], "文abcdef")
        self.assertFalse(rest.data["truncated"])

    def test_write_requires_explicit_overwrite_and_cleans_temporary_files(self):
        self.call("write", path="note.txt", content="original")
        (self.root / "note.txt").chmod(0o640)
        denied = self.call("write", path="note.txt", content="changed")
        self.assertEqual(denied.error_code, "FILE_EXISTS")
        self.assertEqual((self.root / "note.txt").read_text(), "original")
        self.assertTrue(self.call("write", path="note.txt", content="changed", overwrite=True).success)
        self.assertEqual((self.root / "note.txt").read_text(), "changed")
        self.assertEqual((self.root / "note.txt").stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.root.glob(".agent-write-*")), [])

    def test_file_path_boundaries_and_protected_configuration(self):
        with TemporaryDirectory() as other:
            for path in ("../outside.txt", str(Path(other) / "outside.txt"),
                         "config.json", ".env", ".env.local", ".git/HEAD"):
                with self.subTest(path=path):
                    self.assertEqual(self.call("read", path=path).error_code, "PATH_NOT_ALLOWED")
                    self.assertEqual(self.call("write", path=path, content="blocked").error_code,
                                     "PATH_NOT_ALLOWED")
            (self.root / "shortcut").symlink_to(other, target_is_directory=True)
            self.assertEqual(self.call("write", path="shortcut/file.txt", content="blocked").error_code,
                             "PATH_NOT_ALLOWED")
            self.assertFalse((Path(other) / "file.txt").exists())

    def test_read_rejects_binary_directory_and_missing_file(self):
        (self.root / "binary").write_bytes(b"\xff\x00")
        for path, code in (("binary", "INVALID_ENCODING"), (".", "NOT_A_FILE"),
                           ("missing", "FILE_NOT_FOUND")):
            with self.subTest(path=path):
                self.assertEqual(self.call("read", path=path).error_code, code)
        os.mkfifo(self.root / "fifo")
        self.assertEqual(self.call("read", path="fifo").error_code, "NOT_A_FILE")

    def test_readonly_executor_blocks_side_effects(self):
        readonly = create_readonly_executor(self.registry)
        self.assertEqual({spec.name for spec in readonly.list_specs()},
                         {"calculate", "read", "fetch", "web_search"})
        for name, arguments in (("write", {"path": "blocked.txt", "content": "blocked"}),
                                ("shell", {"command": "touch blocked.txt"})):
            result = readonly.execute(ToolCall("denied", name, json.dumps(arguments)), CONTEXT)
            self.assertEqual(result.error_code, "PERMISSION_DENIED")
            self.assertFalse((self.root / "blocked.txt").exists())

    def test_permission_factory_rejects_unknown_category(self):
        with self.assertRaises(ValueError):
            create_executor(self.registry, allowed_permissions=frozenset({"everything"}))

    def test_shell_cwd_pipes_stderr_and_nonzero_exit(self):
        (self.root / "subdir").mkdir()
        result = self.call("shell", command="printf hello | tr a-z A-Z > result.txt; printf problem >&2; exit 7",
                           cwd="subdir")
        self.assertTrue(result.success)
        self.assertEqual(result.data["exit_code"], 7)
        self.assertEqual(result.data["stderr"], "problem")
        self.assertEqual((self.root / "subdir/result.txt").read_text(), "HELLO")
        self.assertEqual(self.call("shell", command="pwd", cwd="..").error_code, "PATH_NOT_ALLOWED")

    def test_shell_does_not_inherit_credentials(self):
        with patch.dict(os.environ, {"AGENT_STUDY_TEST_SECRET": "private-value"}):
            result = self.call("shell", command='printf "%s" "${AGENT_STUDY_TEST_SECRET-unset}"')
        self.assertEqual(result.data["stdout"], "unset")

    def test_shell_output_is_bounded_and_both_pipes_are_drained(self):
        code = "import sys; sys.stdout.write('x'*100000); sys.stderr.write('y'*100000)"
        command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
        result = self.call("shell", command=command)
        self.assertTrue(result.success)
        self.assertEqual(result.data["exit_code"], 0)
        for name in ("stdout", "stderr"):
            self.assertEqual(len(result.data[name]), 4096)
            self.assertTrue(result.data[name + "_truncated"])

    def test_shell_timeout_stops_child_process_group(self):
        with patch("full_agent.tool_system.builtin.shell.os.killpg", wraps=os.killpg) as kill_group:
            result = self.call("shell", command="sleep 20 & wait", timeout_seconds=0.1)
        self.assertEqual(result.error_code, "SHELL_TIMEOUT")
        self.assertFalse(result.retryable)
        kill_group.assert_called_once()


class NetworkToolsTest(unittest.TestCase):
    def executor(self, spec, handler):
        executor = ToolExecutor(policy=ToolPolicy(allowed_tools=frozenset({spec.name})))
        executor.register(spec, handler)
        return executor

    def fetch(self, response):
        http = FakeHttp(response)
        executor = self.executor(FETCH_SPEC, FetchTool(http).fetch)
        result = executor.execute(ToolCall("fetch-call", "fetch", '{"url":"https://example.com"}'), CONTEXT)
        return result, http

    def test_fetch_extracts_html_and_keeps_final_url(self):
        response = HttpResponse("https://example.com/final", 200, {"content-type": "text/html; charset=utf-8"},
                                b"<title>Example</title><script>secret()</script><h1>Hello</h1><p>world</p>", False)
        result, _ = self.fetch(response)
        self.assertTrue(result.success)
        self.assertEqual(result.data["title"], "Example")
        self.assertEqual(result.data["content"], "Hello world")
        self.assertEqual(result.data["url"], response.url)

    def test_fetch_rejects_binary_and_bad_status_without_returning_error_body(self):
        for status, headers, code in ((200, {"content-type": "image/png"}, "UNSUPPORTED_CONTENT_TYPE"),
                                      (401, {"content-type": "text/plain"}, "HTTP_STATUS_ERROR")):
            result, _ = self.fetch(HttpResponse("https://example.com", status, headers, b"private-error", False))
            self.assertEqual(result.error_code, code)
            self.assertNotIn("private-error", result.error)

    def test_fetch_respects_charset_and_bounds_text(self):
        result, _ = self.fetch(HttpResponse("https://example.com", 200, {"content-type": "text/plain; charset=iso-8859-1"},
                                           b"caf\xe9" * 5000, False))
        self.assertTrue(result.success)
        self.assertTrue(result.data["content"].startswith("café"))
        self.assertLessEqual(len(result.data["content"].encode("utf-8")), 8192)
        self.assertTrue(result.data["truncated"])

    def search(self, response, key="test-search-key"):
        http = FakeHttp(response)
        executor = self.executor(WEB_SEARCH_SPEC, WebSearchTool(key, http).search)
        result = executor.execute(ToolCall("search-call", "web_search", '{"query":"Agent","max_results":1}'), CONTEXT)
        return result, http

    def test_search_without_configuration_does_not_send_request(self):
        result, http = self.search(None, key="")
        self.assertEqual(result.error_code, "TOOL_NOT_CONFIGURED")
        self.assertEqual(http.calls, [])

    def test_search_maps_provider_results_and_injects_credentials(self):
        body = json.dumps({"results": [{"title": "Guide", "url": "https://example.com/guide", "content": "Agent guide"}]}).encode()
        result, http = self.search(HttpResponse("https://api.tavily.com/search", 200, {}, body, False))
        self.assertTrue(result.success)
        self.assertEqual(result.data["results"][0], {"title": "Guide", "url": "https://example.com/guide", "snippet": "Agent guide"})
        arguments, options = http.calls[0]
        self.assertEqual(arguments, ("POST", "https://api.tavily.com/search"))
        self.assertEqual(options["headers"]["Authorization"], "Bearer test-search-key")
        self.assertNotIn("test-search-key", json.dumps(result.data))
        self.assertEqual(json.loads(options["body"])["max_results"], 1)

    def test_search_handles_auth_rate_limit_and_malformed_results(self):
        for status, body, code, retryable in (
            (401, b"test-search-key", "SEARCH_AUTH_ERROR", False),
            (429, b"rate limit", "SEARCH_HTTP_ERROR", True),
            (200, b'{"results":{}}', "SEARCH_RESPONSE_ERROR", False),
            (200, b'{"results":[{"title":"x","url":"file:///etc/passwd","content":"x"}]}', "SEARCH_RESPONSE_ERROR", False),
        ):
            with self.subTest(status=status, code=code):
                result, _ = self.search(HttpResponse("https://api.tavily.com/search", status, {}, body, False))
                self.assertEqual(result.error_code, code)
                self.assertEqual(result.retryable, retryable)
                self.assertNotIn("test-search-key", result.error)

    def test_network_failure_is_returned_as_tool_result(self):
        result, _ = self.fetch(ToolFailure("HTTP_TIMEOUT", "请求超时", retryable=True))
        self.assertEqual(result.error_code, "HTTP_TIMEOUT")
        self.assertTrue(result.retryable)


if __name__ == "__main__":
    unittest.main()
