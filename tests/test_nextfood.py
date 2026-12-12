"""NEXT FOOD 画像生成（tools/nextfood/build.py）の純粋な部分の試験。画像合成ツールは呼ばない。"""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fcmacc import paths as _paths  # noqa: E402
_paths.RECORDS_DIR = Path(tempfile.mkdtemp(prefix="fcmacc-rec-")) / "records"  # keep test events out of the repo
spec = importlib.util.spec_from_file_location("nextfood_build", ROOT / "tools/nextfood/build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)
TPL = json.loads((ROOT / "tools/nextfood/templates/maizuru.json").read_text())


class TestCoverCut(unittest.TestCase):
    def test_square_cover_is_ok(self):
        self.assertEqual(build.cover_cut({"fit": "cover"}, 1178, 1178), 0.0)
        self.assertEqual(build.cover_cut({"fit": "cover"}, 870, 867), 0.0)  # ±2%以内

    def test_non_square_cover_is_cut(self):
        self.assertAlmostEqual(build.cover_cut({"fit": "cover"}, 1080, 1350), 0.2)
        self.assertAlmostEqual(build.cover_cut({}, 1350, 1080), 0.2)  # 既定は cover

    def test_square_crop_counts_not_source(self):
        self.assertEqual(build.cover_cut({"fit": "cover", "crop": [151, 318, 800, 800]}, 1080, 1350), 0.0)
        self.assertGreater(build.cover_cut({"fit": "cover", "crop": [0, 0, 800, 600]}, 1080, 1350), 0.2)

    def test_contain_never_cuts(self):
        self.assertEqual(build.cover_cut({"fit": "contain", "bg": "#ffffff"}, 1512, 2016), 0.0)


class TestDateLine(unittest.TestCase):
    def test_supported_date(self):
        layers = build.date_layers(TPL, "2026.12.13", "/tmp/base.jpg")
        self.assertEqual(layers[0]["type"], "rect")  # 元の日付行を背景色で消す
        self.assertEqual(len(layers), 1 + len("2026.12.13") + 1)  # 文字ごと＋「♻ 舞鶴公園フリマ」
        xs = [L["x"] for L in layers[1:]]
        self.assertEqual(xs, sorted(xs))
        left, right = xs[0], layers[-1]["x"] + layers[-1]["w"]
        self.assertLess(abs((left + right) / 2 - TPL["size"][0] / 2), 3)  # 中央ぞろえ

    def test_missing_glyph_stops(self):
        with self.assertRaises(SystemExit):
            build.date_layers(TPL, "2027.1.24", "/tmp/base.jpg")  # 4 と 7 は雛形にない


if __name__ == "__main__":
    unittest.main()
