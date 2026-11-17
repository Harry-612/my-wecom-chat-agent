from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.model_gateway import TokenHubClient, TokenHubError, load_tokenhub_config


class _Response:
    def __init__(self, payload: dict):
        self._payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._payload


class ModelGatewayTests(unittest.TestCase):
    def test_loads_key_from_env_file_without_export_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tokenhub.env"
            path.write_text(
                "TOKENHUB_API_KEY='test-secret'\n"
                "TOKENHUB_BASE_URL='https://example.test/v1'\n"
                "TOKENHUB_MODEL='glm-5.3-flashx'\n"
                "TOKENHUB_VISION_MODEL='hy-vision-2.0-instruct'\n",
                encoding="utf-8",
            )
            config = load_tokenhub_config(environ={"TOKENHUB_ENV_FILE": str(path)})
            self.assertEqual(config.api_key, "test-secret")
            self.assertEqual(config.base_url, "https://example.test/v1")
            self.assertEqual(config.vision_model, "hy-vision-2.0-instruct")
            self.assertNotIn("test-secret", repr(config))

    def test_connectivity_returns_only_model_status(self):
        config = load_tokenhub_config(
            environ={
                "TOKENHUB_API_KEY": "test-secret",
                "TOKENHUB_BASE_URL": "https://example.test/v1",
            }
        )
        client = TokenHubClient(config)
        with patch("agent.model_gateway.urlopen", return_value=_Response({"data": [{"id": "glm-5.3-flashx"}]})):
            result = client.connectivity()
        self.assertTrue(result["reachable"])
        self.assertTrue(result["models"]["glm-5.3-flashx"])
        self.assertFalse(result["models"]["hy-vision-2.0-instruct"])
        self.assertNotIn("test-secret", json.dumps(result))

    def test_disabled_gateway_does_not_run_inference(self):
        config = load_tokenhub_config(
            credentials={"model_gateway": {"enabled": False}},
            environ={"TOKENHUB_API_KEY": "test-secret"},
        )
        with self.assertRaises(TokenHubError):
            TokenHubClient(config).chat([{"role": "user", "content": "test"}])


if __name__ == "__main__":
    unittest.main()

