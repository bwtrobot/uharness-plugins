"""验证 uharness-plugins v1 兼容索引隔离、v2 参考包与独立引擎无脚本 wheel 契约。"""

from __future__ import annotations

import json
from pathlib import Path
import unittest
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]


class V2ProviderRepositoryTest(unittest.TestCase):
    def test_v1_index_only_contains_v1_plugins(self) -> None:
        v1 = json.loads((REPO_ROOT / "index.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(int(v1["indexVersion"]), 10)
        for entry in v1["extensions"]:
            ext_id = entry["manifest"]["extensionId"]
            ver = entry["manifest"]["version"]
            zip_path = REPO_ROOT / "dist" / f"{ext_id}-{ver}.zip"
            self.assertTrue(zip_path.is_file(), f"缺少 v1 制品：{zip_path.name}")
            with zipfile.ZipFile(zip_path, "r") as zf:
                for name in zf.namelist():
                    self.assertFalse(name.endswith(".py"), f"v1 制品含禁止脚本：{name}")
                    if name in {"decision-plugin.json", "laya-plugin.json", "speech-plugin.json"}:
                        desc = json.loads(zf.read(name).decode("utf-8"))
                        self.assertIn(desc.get("schemaVersion", "1"), {1, "1"}, f"v1 兼容索引泄露了 v2 包：{ext_id}")

    def test_v2_index_contains_reference_and_independent_engines_without_loose_scripts(self) -> None:
        v2 = json.loads((REPO_ROOT / "index-v2.json").read_text(encoding="utf-8"))
        self.assertEqual(v2.get("capabilitySchemaVersion"), 2)
        by_id = {e["manifest"]["extensionId"]: e for e in v2["extensions"]}
        required_v2 = {
            "laya-multilingual",
            "laya-0.5-plus",
            "audio8-asr",
            "audio8-tts",
            "alt-decision-rule-v2",
            "alt-asr-dsp-v2",
            "alt-tts-synth-v2",
        }
        self.assertTrue(required_v2 <= set(by_id), f"缺少必需 v2 条目：{required_v2 - set(by_id)}")
        for ext_id in required_v2:
            entry = by_id[ext_id]
            ver = entry["manifest"]["version"]
            zip_path = REPO_ROOT / "dist" / f"{ext_id}-{ver}.zip"
            self.assertTrue(zip_path.is_file(), f"缺少 v2 制品：{zip_path.name}")
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
                self.assertFalse(any(n.endswith(".py") for n in names), f"v2 制品含松散脚本：{ext_id}")
                self.assertTrue(any(n.startswith("wheels/") and n.endswith(".whl") for n in names), f"v2 制品缺少独立 wheel：{ext_id}")
                desc_name = next(n for n in names if n in {"decision-plugin.json", "speech-plugin.json"})
                desc = json.loads(zf.read(desc_name).decode("utf-8"))
                self.assertEqual(desc.get("schemaVersion"), 2)
                self.assertTrue(desc.get("providerEntry"))
                if ext_id == "audio8-tts" or ext_id == "alt-tts-synth-v2":
                    self.assertEqual([a["actionId"] for a in desc.get("actions", [])], ["read_aloud"])


if __name__ == "__main__":
    unittest.main()
