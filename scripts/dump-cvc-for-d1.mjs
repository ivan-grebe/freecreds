#!/usr/bin/env node
import { createWriteStream, existsSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import {
  byteLength,
  clean,
  closeStream,
  prepareOutputDir,
  resolveDumpPaths,
  runSqlite,
  writeLine,
} from "./d1-dump-helpers.mjs";

const [inputArg = "data/assist.db", outputArg = "d1_cvc_import", termsArg = "", baselineArg = ""] =
  process.argv.slice(2);
const { inputPath, outputDir, manifestPath } = resolveDumpPaths(inputArg, outputArg);
const baselinePath = baselineArg ? resolve(baselineArg) : "";
if (baselinePath && !existsSync(baselinePath)) {
  console.error(`Baseline SQLite database not found: ${baselinePath}`);
  process.exit(1);
}

const termCodes = termsArg
  .split(",")
  .map((term) => term.trim().toUpperCase())
  .filter(Boolean);

if (!termCodes.length || termCodes.some((term) => !/^(SP|SU|FA|WI)\d{2}$/.test(term))) {
  console.error("Expected comma-separated term codes, for example: FA26,WI27,SP27");
  process.exit(1);
}

function sqlString(value) {
  return `'${value.replace(/'/g, "''")}'`;
}

function fullExportScript() {
  const termList = termCodes.map(sqlString).join(",");
  return `
.headers off
.mode list
SELECT 'INSERT INTO terms (code, label, season, year, start_date, end_date) VALUES ('
       || quote(${clean("code")}) || ', '
       || quote(${clean("label")}) || ', '
       || quote(${clean("season")}) || ', '
       || year || ', '
       || quote(${clean("start_date")}) || ', '
       || quote(${clean("end_date")}) || ') '
       || 'ON CONFLICT(code) DO UPDATE SET '
       || 'label=excluded.label, '
       || 'season=excluded.season, '
       || 'year=excluded.year, '
       || 'start_date=COALESCE(excluded.start_date, terms.start_date), '
       || 'end_date=COALESCE(excluded.end_date, terms.end_date);'
FROM terms
WHERE code IN (${termList})
ORDER BY code;
SELECT 'INSERT INTO class_offerings '
       || '(institution_id, course_id, prefix, number, term_id, modality, source, source_ref, fetched_at) VALUES ('
       || co.institution_id || ', NULL, '
       || quote(${clean("co.prefix")}) || ', '
       || quote(${clean("co.number")}) || ', '
       || '(SELECT id FROM terms WHERE code = ' || quote(${clean("t.code")}) || '), '
       || quote(${clean("co.modality")}) || ', '
       || quote(${clean("co.source")}) || ', '
       || quote(${clean("co.source_ref")}) || ', '
       || quote(${clean("co.fetched_at")}) || ') '
       || 'ON CONFLICT(institution_id, prefix, number, term_id, source_ref) DO UPDATE SET '
       || 'course_id = NULL, '
       || 'modality = excluded.modality, '
       || 'fetched_at = excluded.fetched_at;'
FROM class_offerings co
JOIN terms t ON t.id = co.term_id
WHERE co.source = 'cvc'
  AND t.code IN (${termList})
ORDER BY t.code, co.institution_id, co.prefix, co.number, co.source_ref;
`;
}

function diffExportScript() {
  const termList = termCodes.map(sqlString).join(",");
  return `
.headers off
.mode list
ATTACH DATABASE ${sqlString(baselinePath)} AS base;

SELECT 'INSERT INTO terms (code, label, season, year, start_date, end_date) VALUES ('
       || quote(${clean("t.code")}) || ', '
       || quote(${clean("t.label")}) || ', '
       || quote(${clean("t.season")}) || ', '
       || t.year || ', '
       || quote(${clean("t.start_date")}) || ', '
       || quote(${clean("t.end_date")}) || ') '
       || 'ON CONFLICT(code) DO UPDATE SET '
       || 'label=excluded.label, '
       || 'season=excluded.season, '
       || 'year=excluded.year, '
       || 'start_date=COALESCE(excluded.start_date, terms.start_date), '
       || 'end_date=COALESCE(excluded.end_date, terms.end_date);'
FROM main.terms t
LEFT JOIN base.terms bt ON bt.code = t.code
WHERE t.code IN (${termList})
  AND (bt.code IS NULL OR bt.label IS NOT t.label OR bt.season IS NOT t.season OR bt.year IS NOT t.year)
ORDER BY t.code;

SELECT 'DELETE FROM class_offerings WHERE '
       || 'institution_id = ' || bo.institution_id
       || ' AND prefix = ' || quote(${clean("bo.prefix")})
       || ' AND number = ' || quote(${clean("bo.number")})
       || ' AND term_id = (SELECT id FROM terms WHERE code = ' || quote(${clean("bt.code")}) || ')'
       || ' AND source_ref ' || CASE WHEN bo.source_ref IS NULL THEN 'IS NULL' ELSE '= ' || quote(${clean("bo.source_ref")}) END
       || ';'
FROM base.class_offerings bo
JOIN base.terms bt ON bt.id = bo.term_id
LEFT JOIN main.terms mt ON mt.code = bt.code
LEFT JOIN main.class_offerings mo
  ON mo.institution_id = bo.institution_id
 AND mo.prefix = bo.prefix
 AND mo.number = bo.number
 AND mo.term_id = mt.id
 AND mo.source_ref IS bo.source_ref
 AND mo.source = 'cvc'
WHERE bo.source = 'cvc'
  AND bt.code IN (${termList})
  AND mo.id IS NULL
ORDER BY bt.code, bo.institution_id, bo.prefix, bo.number, bo.source_ref;

SELECT 'INSERT INTO class_offerings '
       || '(institution_id, course_id, prefix, number, term_id, modality, source, source_ref, fetched_at) VALUES ('
       || co.institution_id || ', NULL, '
       || quote(${clean("co.prefix")}) || ', '
       || quote(${clean("co.number")}) || ', '
       || '(SELECT id FROM terms WHERE code = ' || quote(${clean("t.code")}) || '), '
       || quote(${clean("co.modality")}) || ', '
       || quote(${clean("co.source")}) || ', '
       || quote(${clean("co.source_ref")}) || ', '
       || quote(${clean("co.fetched_at")}) || ') '
       || 'ON CONFLICT(institution_id, prefix, number, term_id, source_ref) DO UPDATE SET '
       || 'course_id = NULL, '
       || 'modality = excluded.modality, '
       || 'fetched_at = excluded.fetched_at;'
FROM main.class_offerings co
JOIN main.terms t ON t.id = co.term_id
LEFT JOIN base.terms bt ON bt.code = t.code
LEFT JOIN base.class_offerings bo
  ON bo.institution_id = co.institution_id
 AND bo.prefix = co.prefix
 AND bo.number = co.number
 AND bo.term_id = bt.id
 AND bo.source_ref IS co.source_ref
 AND bo.source = 'cvc'
WHERE co.source = 'cvc'
  AND t.code IN (${termList})
  AND (bo.id IS NULL OR bo.modality IS NOT co.modality)
ORDER BY t.code, co.institution_id, co.prefix, co.number, co.source_ref;
`;
}

async function main() {
  prepareOutputDir(outputDir);

  const filename = "part-001.sql";
  const output = createWriteStream(join(outputDir, filename), { encoding: "utf8" });
  let bytes = 0;
  let statements = 0;
  let termInserts = 0;
  let offeringDeletes = 0;
  let offeringInserts = 0;

  async function emit(line) {
    await writeLine(output, line);
    bytes += byteLength(line);
  }

  const isDiff = Boolean(baselinePath);
  await emit("-- Generated by scripts/dump-cvc-for-d1.mjs");
  await emit(
    isDiff
      ? "-- CVC diff D1 refresh: only changed terms and offerings."
      : "-- CVC-only D1 refresh: terms + class_offerings for selected terms.",
  );

  if (!isDiff) {
    await emit(
      `DELETE FROM class_offerings
WHERE source = 'cvc'
  AND term_id IN (SELECT id FROM terms WHERE code IN (${termCodes.map(sqlString).join(",")}));`,
    );
    offeringDeletes += 1;
    statements += 1;
  }

  const script = isDiff ? diffExportScript() : fullExportScript();
  const { lines, exitOnFailure } = runSqlite(inputPath, script);
  for await (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    await emit(trimmed);
    statements += 1;
    if (trimmed.startsWith("INSERT INTO terms ")) termInserts += 1;
    else if (trimmed.startsWith("DELETE FROM class_offerings ")) offeringDeletes += 1;
    else if (trimmed.startsWith("INSERT INTO class_offerings ")) offeringInserts += 1;
  }

  await closeStream(output);
  await exitOnFailure();

  writeFileSync(
    manifestPath,
    JSON.stringify({
      input: inputPath,
      baseline: baselinePath || null,
      terms: termCodes,
      mode: isDiff ? "cvc-diff" : "cvc-only",
      parts: statements > 0 ? [{ filename, inserts: statements, bytes }] : [],
      term_inserts: termInserts,
      class_offering_deletes: offeringDeletes,
      class_offering_inserts: offeringInserts,
    }, null, 2),
    "utf8",
  );

  console.log(
    `Wrote CVC ${isDiff ? "diff" : "full"} import for ${termCodes.join(", ")}: `
    + `${termInserts} terms, ${offeringDeletes} deletes, ${offeringInserts} upserts.`,
  );
}

await main();
