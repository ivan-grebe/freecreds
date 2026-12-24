import { allRows, placeholders } from "./d1";

interface RefreshVersionRow extends Record<string, unknown> {
  kind: string;
  finished_at: string;
}

const VERSION_TTL_MS = 60_000;

// Holds resolved values, not promises: Workers cannot await I/O started by another request.
const versionCache = new WeakMap<D1Database, Map<string, { version: string; expiresAt: number }>>();

export async function latestIngestVersion(
  db: D1Database,
  kinds: readonly string[],
): Promise<string> {
  if (!kinds.length) return "unversioned";

  let versions = versionCache.get(db);
  if (!versions) {
    versions = new Map();
    versionCache.set(db, versions);
  }
  const key = kinds.join(",");
  const cached = versions.get(key);
  if (cached && cached.expiresAt > Date.now()) return cached.version;

  const rows = await allRows<RefreshVersionRow>(
    db.prepare(`
      SELECT kind, MAX(finished_at) AS finished_at
      FROM ingest_jobs
      WHERE status = 'completed'
        AND finished_at IS NOT NULL
        AND kind IN (${placeholders(kinds.length)})
      GROUP BY kind
    `).bind(...kinds),
  );
  const byKind = new Map(rows.map((row) => [row.kind, row.finished_at]));
  const version = kinds.map((kind) => `${kind}:${byKind.get(kind) || "never"}`).join("|");
  versions.set(key, { version, expiresAt: Date.now() + VERSION_TTL_MS });
  return version;
}
