import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mindsync_asset_matcher as matcher


def image_bytes(*, variant: int = 0, watermark: bool = False) -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (512, 768), (226, 216, 200))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 512, 270), fill=(95 + variant * 20, 72, 58))
    draw.ellipse((145, 180, 367, 410), fill=(238, 190, 162), outline=(75, 48, 38), width=5)
    draw.ellipse((207, 264, 227, 284), fill=(30, 25, 24))
    draw.ellipse((285, 264, 305, 284), fill=(30, 25, 24))
    draw.arc((225, 300, 290, 350), start=10, end=170, fill=(128, 45, 55), width=5)
    draw.rectangle((130, 415, 382, 768), fill=(238 - variant * 15, 238, 242))
    draw.line((60, 650, 450, 580 + variant * 8), fill=(30, 90, 140), width=22)
    if watermark:
        overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
        overlay_draw = ImageDraw.Draw(overlay)
        for y in range(-100, 900, 125):
            overlay_draw.text(
                (15, y),
                "SAMPLE WATERMARK NOT FOR USE" * 2,
                fill=(255, 255, 255, 145),
            )
        overlay = overlay.rotate(24, resample=Image.Resampling.BICUBIC)
        image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=91)
    return output.getvalue()


def write_minimal_xlsx(path: Path, images: list[bytes], *, sheet_name: str = "测试人物（6号）") -> None:
    anchors = []
    drawing_relationships = []
    for index, _ in enumerate(images, start=1):
        anchors.append(
            f"""
            <xdr:twoCellAnchor>
              <xdr:from><xdr:col>1</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{index}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>
              <xdr:to><xdr:col>2</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{index + 1}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>
              <xdr:pic><xdr:blipFill><a:blip r:embed="rId{index}"/></xdr:blipFill></xdr:pic>
              <xdr:clientData/>
            </xdr:twoCellAnchor>
            """
        )
        drawing_relationships.append(
            f'<Relationship Id="rId{index}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/image{index}.jpeg"/>'
        )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{matcher.SHEET_NS}" xmlns:r="{matcher.DOC_REL_NS}"><sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{matcher.REL_NS}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        archive.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{matcher.SHEET_NS}"/>')
        archive.writestr(
            "xl/worksheets/_rels/sheet1.xml.rels",
            f'<Relationships xmlns="{matcher.REL_NS}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/></Relationships>',
        )
        archive.writestr(
            "xl/drawings/drawing1.xml",
            f'<xdr:wsDr xmlns:xdr="{matcher.DRAWING_NS}" xmlns:a="{matcher.PICTURE_NS}" xmlns:r="{matcher.DOC_REL_NS}">{"".join(anchors)}</xdr:wsDr>',
        )
        archive.writestr(
            "xl/drawings/_rels/drawing1.xml.rels",
            f'<Relationships xmlns="{matcher.REL_NS}">{"".join(drawing_relationships)}</Relationships>',
        )
        for index, data in enumerate(images, start=1):
            archive.writestr(f"xl/media/image{index}.jpeg", data)
        archive.writestr("xl/media/unused.jpeg", image_bytes(variant=1))


class AssetMatcherTests(unittest.TestCase):
    def test_sheet_person_query_removes_number_suffix(self):
        self.assertEqual(matcher.person_query_from_sheet_name("黄宥明（6号）"), "黄宥明")
        self.assertEqual(matcher.person_query_from_sheet_name("李诞 ( 6 )"), "李诞")
        self.assertEqual(matcher.person_query_from_sheet_name("朱泳腾"), "朱泳腾")

    def test_xlsx_parser_uses_drawing_relationships_and_ignores_unused_media(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workbook = Path(temp_dir) / "sample.xlsx"
            write_minimal_xlsx(workbook, [image_bytes(watermark=True), image_bytes(variant=1)])
            images = matcher.extract_xlsx_images(workbook)
        self.assertEqual(len(images), 2)
        self.assertEqual([image.cell for image in images], ["B2", "B3"])
        self.assertEqual({image.person_query for image in images}, {"测试人物"})

    def test_watermarked_image_matches_clean_asset_inside_zip(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workbook = root / "sample.xlsx"
            assets = root / "assets"
            assets.mkdir()
            clean = image_bytes()
            write_minimal_xlsx(workbook, [image_bytes(watermark=True)])
            with zipfile.ZipFile(assets / "asset-20260810120000-test--person.zip", "w") as archive:
                archive.writestr("人物/clean.jpeg", clean)
                archive.writestr("人物/other.jpeg", image_bytes(variant=1))

            report = matcher.match_xlsx_to_assets(workbook, asset_root=assets)
            match = report["matches"][0]
            manifest = json.loads(Path(report["manifest_path"]).read_text(encoding="utf-8"))

        self.assertEqual(report["status"], "matched")
        self.assertEqual(match["status"], "matched")
        self.assertGreaterEqual(match["best_score"], matcher.DEFAULT_MATCH_THRESHOLD)
        self.assertEqual(match["candidates"][0]["asset_id"], "asset-20260810120000-test")
        self.assertEqual(manifest["matched_images"], 1)

    def test_close_candidates_are_not_accepted_when_margin_is_insufficient(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workbook = root / "sample.xlsx"
            assets = root / "assets"
            assets.mkdir()
            clean = image_bytes()
            write_minimal_xlsx(workbook, [image_bytes(watermark=True)])
            (assets / "candidate-a.jpg").write_bytes(clean)

            from PIL import Image, ImageDraw

            near = Image.open(io.BytesIO(clean)).convert("RGB")
            ImageDraw.Draw(near).rectangle((4, 4, 12, 12), fill=(255, 0, 0))
            near_bytes = io.BytesIO()
            near.save(near_bytes, format="JPEG", quality=91)
            (assets / "candidate-b.jpg").write_bytes(near_bytes.getvalue())

            report = matcher.match_xlsx_to_assets(
                workbook,
                asset_root=assets,
                threshold=0.5,
                margin=0.25,
            )

        self.assertEqual(report["status"], "no_match")
        self.assertEqual(report["matches"][0]["status"], "unmatched")
        self.assertEqual(len(report["matches"][0]["candidates"]), 2)

    def test_invalid_threshold_is_rejected(self):
        with self.assertRaises(matcher.AssetMatchError) as raised:
            matcher.match_xlsx_to_assets(
                Path("missing.xlsx"), asset_root=Path("."), threshold=0.1
            )
        self.assertEqual(raised.exception.code, "INVALID_THRESHOLD")


if __name__ == "__main__":
    unittest.main()
