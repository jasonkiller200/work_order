import unittest
from unittest.mock import patch

from app.ai.service import AiController


class AiVllmOnlyTests(unittest.TestCase):
    def test_config_status_only_exposes_vllm(self):
        controller = AiController()
        config = {
            'ai_engine_mode': 'sdk',
            'vllm_base_url': 'http://127.0.0.1:8001/v1',
            'vllm_model': 'test-vllm-model',
            'cli_model': 'old-cli-model',
            'sdk_model': 'old-sdk-model',
            'gemini_api_key': '',
        }

        with patch.object(controller, '_get_db_config_map', return_value=config):
            status = controller.get_config_status()

        self.assertEqual(status['engine_mode'], 'vllm_local')
        self.assertEqual(
            [engine['id'] for engine in status['available_engines']],
            ['vllm_local'],
        )
        self.assertEqual(status['vllm_model'], 'test-vllm-model')
        self.assertNotIn('cli_model', status)
        self.assertNotIn('sdk_model', status)
        self.assertNotIn('has_api_key', status)


if __name__ == '__main__':
    unittest.main()
