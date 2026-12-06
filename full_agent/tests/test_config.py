import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from full_agent.config import load_config, load_tool_config


class ToolConfigTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "settings.json"

    def write_config(self, **extra):
        data = {"model": "test-model", "base_url": "https://example.com/v1", "key": "test-model-key", **extra}
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def test_existing_model_configuration_remains_compatible(self):
        self.write_config()
        self.assertEqual(load_config(self.path).model, "test-model")
        settings = load_tool_config(self.path)
        self.assertEqual(settings.workspace, self.root)
        self.assertEqual(settings.web_search_api_key, "")

    def test_tool_configuration_is_loaded_relative_to_config_without_modification(self):
        self.write_config(tools={"workspace": "notes", "web_search": {"provider": "tavily", "api_key": "test-search-key"}})
        before = self.path.read_bytes()
        settings = load_tool_config(self.path)
        self.assertEqual(settings.workspace, self.root / "notes")
        self.assertEqual(settings.web_search_api_key, "test-search-key")
        self.assertNotIn("test-search-key", repr(settings))
        self.assertNotIn("test-model-key", repr(load_config(self.path)))
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_tool_configuration_is_rejected_without_echoing_values(self):
        for tools in ([], {"workspace": ""}, {"web_search": []},
                      {"web_search": {"provider": "unsupported"}},
                      {"web_search": {"api_key": "secret\r\nHeader: x"}}):
            with self.subTest(tools=tools):
                self.write_config(tools=tools)
                with self.assertRaises(ValueError) as raised:
                    load_tool_config(self.path)
                self.assertNotIn("secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
