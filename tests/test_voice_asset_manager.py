import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from fastapi.testclient import TestClient

from voice_asset_manager import app as manager


class VoiceSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.catalog_path = root / "catalog.json"
        self.catalog = {
            "languages": ["en", "nl"],
            "systems": [
                {"name": "First", "short_name": "first", "voices": {
                    "en": "Bella", "nl": "custom:Clone"}, "categories": []},
                {"name": "Second", "short_name": "second", "voices": {
                    "en": "Bella"}, "categories": []},
            ],
            "custom_voices": [{"name": "Clone", "language": "nl",
                               "file": "reference.wav",
                               "settings": {"temperature": 0.6}}],
        }
        self.catalog_path.write_text(json.dumps(self.catalog))
        (root / "reference.wav").touch()
        for attr, value in (("DATA_ROOT", root), ("MP3_ROOT", root / "MP3"),
                            ("CATALOG_PATH", self.catalog_path)):
            self.enterContext(patch.object(manager, attr, value))
        self.client = TestClient(manager.app)

    def test_settings_are_validated_persisted_and_reset_per_system_and_language(self):
        path = "/api/systems/First/voice-settings/en"
        response = self.client.put(path, json={"settings": {
            "speed": "1.25", "temperature": "0.8", "seed": "42"}})
        self.assertEqual(response.status_code, 200)
        saved = self.client.get("/api/catalog").json()["systems"]
        self.assertEqual(saved[0]["voice_settings"]["en"],
                         {"speed": 1.25, "temperature": 0.8, "seed": 42})
        self.assertNotIn("voice_settings", saved[1])
        self.assertEqual(self.client.put(path, json={"settings": {"speed": 3}}).status_code, 422)
        self.assertEqual(self.client.put(
            "/api/systems/First/voice-settings/de", json={"settings": {}}).status_code, 422)
        self.assertEqual(self.client.put(path, json={"settings": {}}).status_code, 200)
        self.assertEqual(self.client.get("/api/catalog").json()["systems"][0]["voice_settings"], {})

    def test_generation_uses_builtin_settings_and_preserves_cloned_voice_settings(self):
        system = self.catalog["systems"][0]
        system["voice_settings"] = {
            "en": {"temperature": 0.8, "seed": 42, "speed": 1.25},
            "nl": {"temperature": 1.9},
        }
        model = SimpleNamespace(generate=Mock(return_value=np.ones(4)), sample_rate=10)
        stretch = Mock(side_effect=lambda audio, rate: audio)
        librosa = SimpleNamespace(effects=SimpleNamespace(time_stretch=stretch))
        asset = {"name": "Asset", "short_name": "asset",
                 "texts": {"en": "Hello. [[nl]] Hallo."}}
        with patch.object(manager, "get_model", return_value=model), \
             patch("soundfile.write"), patch.dict("sys.modules", {"librosa": librosa}):
            manager.generate_one(system, {"name": "Category"}, asset, "en")
        first, second = model.generate.call_args_list
        self.assertEqual(first.kwargs, {"normalize": True, "voice": "Bella",
                                       "temperature": 0.8, "advanced": {"seed": 42}})
        self.assertEqual(second.kwargs["temperature"], 0.6)
        self.assertEqual(second.kwargs["reference"], str(Path(self.tmp.name) / "reference.wav"))
        self.assertFalse(second.kwargs["normalize"])
        stretch.assert_called_once()
        self.assertEqual(stretch.call_args.kwargs["rate"], 1.25)


if __name__ == "__main__":
    unittest.main()
