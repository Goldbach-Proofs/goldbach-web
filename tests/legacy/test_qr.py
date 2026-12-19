"""Run with python -B -m unittest tests.legacy.test_qr."""

import base64
import json
import re
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from deploy import qr


from tests import DEPLOY

# The invite URLs the site serves, with the size each one encodes to and the style it uses.
PAYLOADS = {
    "https://c.weixin.com/g/v88SZjDnSRSmGzZp": (37, "wechat"),
    "https://qm.qq.com/q/eAQDwyyGmQ": (33, "qq"),
    ("https://www.feishu.cn/share/base/form/shrcnkmRyY5uniJ1D4VF3YU5wmc"
     "?share_link_type=qrcode&ccm_open_type=form_qrcode"): (57, "plain"),
}


class QrTestCase(unittest.TestCase):
    def test_sizes_and_finder_patterns(self):
        for text, (size, _) in PAYLOADS.items():
            modules = qr.encode(text)
            self.assertEqual(len(modules), size, text)
            self.assertTrue(all(len(row) == size for row in modules))
            for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
                self.assertTrue(all(modules[top][left + i] for i in range(7)))
                self.assertTrue(all(modules[top + 6][left + i] for i in range(7)))
                self.assertTrue(all(modules[top + i][left] for i in range(7)))
                self.assertTrue(all(modules[top + i][left + 6] for i in range(7)))
                self.assertFalse(modules[top + 1][left + 1])
                self.assertTrue(modules[top + 3][left + 3])

    def test_svg_is_well_formed(self):
        namespace = "{http://www.w3.org/2000/svg}"
        for text in PAYLOADS:
            for style in qr.STYLES:
                document = qr.svg(text, style=style, label="test")
                root = ET.fromstring(document)
                self.assertTrue(root.tag.endswith("svg"))
                self.assertEqual(root.get("role"), "img")
                self.assertTrue(root.findall(f"{namespace}path"))
                has_badge = bool(qr.STYLES[style]["badge"])
                self.assertEqual(bool(root.findall(f"{namespace}svg")), has_badge)
                self.assertEqual(bool(root.findall(f"{namespace}defs")), "gradient" in qr.STYLES[style])

    def test_matrix_payload_unpacks_to_the_same_matrix(self):
        for text, (size, _) in PAYLOADS.items():
            packed, packed_size = qr.matrix_payload(text)
            self.assertEqual(packed_size, size)
            bits = "".join(format(byte, "08b") for byte in base64.b64decode(packed))
            modules = qr.encode(text)
            for row in range(size):
                for column in range(size):
                    index = row * size + column
                    self.assertEqual(bits[index] == "1", modules[row][column], (text, row, column))

    def test_discussion_js_mirrors_the_style_table(self):
        script = (DEPLOY / "discussion.js").read_text(encoding="utf-8")
        block = script.split("/* qr-styles-begin */", 1)[1].split("/* qr-styles-end */", 1)[0]
        for name, expected in (("QR_BADGES", qr._BADGES), ("QR_STYLES", qr.STYLES)):
            match = re.search(rf"const {name} = (\{{.*\}});", block)
            self.assertIsNotNone(match, name)
            self.assertEqual(json.loads(match.group(1)), json.loads(json.dumps(expected)), name)

    def test_payload_that_does_not_fit(self):
        with self.assertRaises(ValueError):
            qr.encode("x" * 200)

    def test_decodes_with_zbar(self):
        if not shutil.which("zbarimg") or not shutil.which("rsvg-convert"):
            self.skipTest("zbarimg and rsvg-convert are required for the round trip")
        with tempfile.TemporaryDirectory() as folder:
            for text, (_, style) in PAYLOADS.items():
                for pixels in (144, 228):
                    svg = Path(folder) / "code.svg"
                    png = Path(folder) / "code.png"
                    svg.write_text(qr.svg(text, style=style), encoding="utf-8")
                    subprocess.run(["rsvg-convert", "-w", str(pixels), "-h", str(pixels), "-o", str(png), str(svg)],
                                   check=True, timeout=30)
                    decoded = subprocess.run(["zbarimg", "--quiet", "--raw", str(png)],
                                             capture_output=True, text=True, check=True, timeout=30).stdout.strip()
                    self.assertEqual(decoded, text, (style, pixels))


if __name__ == "__main__":
    unittest.main()
