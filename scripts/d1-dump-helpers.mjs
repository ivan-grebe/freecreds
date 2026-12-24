import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, rmSync } from "node:fs";
import { join, resolve } from "node:path";
import { createInterface } from "node:readline";

export function resolveDumpPaths(inputArg, outputArg) {
  const inputPath = resolve(inputArg);
  const outputDir = resolve(outputArg.replace(/\.sql$/i, ""));
  if (!existsSync(inputPath)) {
    console.error(`SQLite database not found: ${inputPath}`);
    process.exit(1);
  }
  return { inputPath, outputDir, manifestPath: join(outputDir, "manifest.json") };
}

// Removes only generated files, since the output directory is caller-supplied.
export function prepareOutputDir(outputDir) {
  mkdirSync(outputDir, { recursive: true });
  for (const name of readdirSync(outputDir)) {
    if (name === "manifest.json" || /^part-\d+\.sql$/.test(name)) {
      rmSync(join(outputDir, name));
    }
  }
}

export function clean(column) {
  return `replace(replace(replace(${column}, char(9), ' '), char(10), ' '), char(13), ' ')`;
}

export function byteLength(line) {
  return Buffer.byteLength(`${line}\n`, "utf8");
}

export function writeLine(stream, line) {
  return new Promise((resolveWrite) => {
    if (stream.write(`${line}\n`)) {
      resolveWrite();
    } else {
      stream.once("drain", resolveWrite);
    }
  });
}

export function closeStream(stream) {
  return new Promise((resolveFinish) => stream.end(resolveFinish));
}

// Iterate `lines` without awaiting anything first: readline drops lines emitted before iteration.
export function runSqlite(inputPath, script) {
  const sqlite = spawn("sqlite3", [inputPath], {
    stdio: ["pipe", "pipe", "pipe"],
    shell: process.platform === "win32",
  });
  sqlite.on("error", (err) => {
    console.error("Failed to run sqlite3. Install the SQLite CLI, then rerun this script.");
    console.error(err.message);
    process.exit(1);
  });

  let stderr = "";
  sqlite.stderr.setEncoding("utf8");
  sqlite.stderr.on("data", (chunk) => {
    stderr += chunk;
  });
  const closed = new Promise((resolveClose) => {
    sqlite.once("close", resolveClose);
  });
  sqlite.stdin.end(script);

  return {
    lines: createInterface({ input: sqlite.stdout, crlfDelay: Infinity }),
    async exitOnFailure() {
      const exitCode = await closed;
      if (exitCode !== 0) {
        console.error(stderr || "sqlite3 export failed");
        process.exit(typeof exitCode === "number" ? exitCode : 1);
      }
    },
  };
}
