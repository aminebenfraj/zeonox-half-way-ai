import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import approval_server as server
from core import runtime_settings
from core.send_delay import get_send_delay_seconds


class BotSettingsTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(runtime_settings, "SETTINGS_PATH", Path(directory) / "settings.json"))
        self.enterContext(patch("core.platform_operations.dotenv_values", return_value={}))
        self.client = server.app.test_client()

    def test_isolated_settings_and_reset_for_all_seven_bots(self):
        slugs = sorted(runtime_settings.BOT_SETTINGS_PLATFORMS)
        defaults = self.client.get("/api/settings").json
        bots_page = self.client.get("/bots").get_data(as_text=True)
        for index, slug in enumerate(slugs):
            with self.subTest(bot=slug):
                self.assertIn(f'"slug": "{slug}"', bots_page)
                self.assertEqual(self.client.get(f"/bots/{slug}/settings").status_code, 200)
                path = f"/api/bots/{slug}/settings"
                settings = {
                    "chameleon_chat": f"Test chat {index}",
                    "chameleon_workspace_tab": f"Test extractor {index}",
                    "fc_contact_policy": "answer",
                    "auto_mode_policy": "direct",
                    "manual_judge_policy": "disabled",
                    "send_delay_mode": "fixed",
                    "send_delay_seconds": index,
                    "send_delay_random_min": 2,
                    "send_delay_random_max": 3,
                }
                self.assertEqual(self.client.post(path, json=settings).json, settings)
                self.assertEqual(self.client.get(path).json, settings)
                label = server.platform_label(slug)
                self.assertEqual(get_send_delay_seconds(label), index)
                self.assertEqual(runtime_settings.get_runtime_settings(label)["fc_contact_policy"], "answer")
                self.assertEqual(server.fresh_platform_config(slug).chameleon_chat, settings["chameleon_chat"])
                self.assertEqual(self.client.post(path, json={"send_delay_mode": "random"}).status_code, 200)
                self.assertIn(get_send_delay_seconds(label), {2, 3})

        self.assertEqual(self.client.get("/api/settings").json, defaults)
        runtime_settings.update_runtime_settings({"send_delay_seconds": 25})
        for index, slug in enumerate(slugs):
            path = f"/api/bots/{slug}/settings"
            self.assertEqual(self.client.get(path).json["send_delay_seconds"], index)
            self.assertEqual(self.client.delete(path).json["send_delay_seconds"], 25)

    def test_invalid_settings_are_rejected_without_writing(self):
        path = "/api/bots/justlo_uk/settings"
        original = self.client.get(path).json
        for changes in (
            {"chameleon_chat": "invalid\nname"},
            {"chameleon_workspace_tab": ""},
            {"auto_mode_policy": []},
            {"send_delay_seconds": 1.5},
            {"send_delay_seconds": 301},
            {"send_delay_random_min": 25},
            {"runtime_visibility": "background"},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.client.post(path, json=changes).status_code, 400)
                self.assertEqual(self.client.get(path).json, original)
        self.assertEqual(self.client.get("/api/bots/missing/settings").status_code, 404)
