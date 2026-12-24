#!/usr/bin/env node
// Emits a static asset to avoid a D1 DISTINCT scan of articulations on every page load.

import { spawn } from "node:child_process";
import { existsSync, mkdirSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";

const [inputArg = "data/assist.db", outputArg = "src/web/universities.json"] =
  process.argv.slice(2);
const inputPath = resolve(inputArg);
const outputPath = resolve(outputArg);

if (!existsSync(inputPath)) {
  console.error(`SQLite database not found: ${inputPath}`);
  process.exit(1);
}

const query = `
SELECT code, name, category FROM institutions
WHERE category IN ('CSU','UC','AICCU')
  AND id IN (SELECT DISTINCT university_id FROM articulations)
ORDER BY category, name;
`;

function runSqlite() {
  return new Promise((resolveProc, rejectProc) => {
    const proc = spawn("sqlite3", ["-json", inputPath, query], {
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    proc.stdout.on("data", (d) => { stdout += d.toString("utf8"); });
    proc.stderr.on("data", (d) => { stderr += d.toString("utf8"); });
    proc.on("error", rejectProc);
    proc.on("close", (code) => {
      if (code !== 0) {
        rejectProc(new Error(`sqlite3 exited ${code}: ${stderr}`));
        return;
      }
      resolveProc(stdout);
    });
  });
}

const stdout = await runSqlite();
const rows = stdout.trim() ? JSON.parse(stdout) : [];
const universities = rows.map((row) => ({
  code: (row.code ?? "").trim(),
  name: row.name,
  category: row.category,
}));

mkdirSync(dirname(outputPath), { recursive: true });
writeFileSync(outputPath, JSON.stringify({ universities }, null, 2) + "\n");
console.log(`Wrote ${universities.length} universities to ${outputPath}`);
