import fs from "node:fs/promises";
import path from "node:path";

import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const inputPath = path.resolve(
  process.argv[2] || "/Users/jgpy/Downloads/Quark_Download/口播测试样本.xlsx",
);
const outputDir = path.resolve(
  process.argv[3] || "work/mindsync-canvas/xlsx-inspect/output",
);

await fs.mkdir(outputDir, { recursive: true });
const input = await FileBlob.load(inputPath);
const workbook = await SpreadsheetFile.importXlsx(input);

const summary = await workbook.inspect({
  kind: "workbook,sheet,table,drawing",
  include: "id,name,type,range,values,formulas",
  maxChars: 20000,
  tableMaxRows: 15,
  tableMaxCols: 15,
  tableMaxCellChars: 120,
});
await fs.writeFile(path.join(outputDir, "summary.ndjson"), summary.ndjson, "utf8");

const sheets = workbook.worksheets.items;
const report = [];
for (let index = 0; index < sheets.length; index += 1) {
  const sheet = sheets[index];
  const usedRange = sheet.getUsedRange();
  const details = await workbook.inspect({
    kind: "region,drawing,computedStyle",
    sheetId: sheet.name,
    range: usedRange?.address ?? undefined,
    maxChars: 20000,
    tableMaxRows: 30,
    tableMaxCols: 20,
    tableMaxCellChars: 160,
  });
  await fs.writeFile(
    path.join(outputDir, `sheet-${index + 1}.ndjson`),
    details.ndjson,
    "utf8",
  );

  const preview = await workbook.render({
    sheetName: sheet.name,
    autoCrop: "all",
    scale: 0.5,
    format: "png",
  });
  const previewPath = path.join(outputDir, `sheet-${index + 1}.png`);
  await fs.writeFile(previewPath, new Uint8Array(await preview.arrayBuffer()));
  report.push({
    index,
    name: sheet.name,
    usedRange: usedRange?.address ?? null,
    images: sheet.images.items.length,
    previewPath,
  });
}

await fs.writeFile(
  path.join(outputDir, "report.json"),
  `${JSON.stringify(report, null, 2)}\n`,
  "utf8",
);
console.log(JSON.stringify(report, null, 2));
