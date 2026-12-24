import { readFileSync } from "node:fs";
import { DatabaseSync, type SQLInputValue } from "node:sqlite";

export function createTestDatabase() {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../../schema.sql", import.meta.url), "utf8"));

  const db = {
    prepare(sql: string) {
      const statement = sqlite.prepare(sql);
      let params: SQLInputValue[] = [];
      return {
        bind(...values: SQLInputValue[]) {
          params = values;
          return this;
        },
        async first() {
          return statement.get(...params) ?? null;
        },
        async all() {
          return { results: statement.all(...params) };
        },
      };
    },
    async batch(statements: Array<{ all(): Promise<{ results: unknown[] }> }>) {
      return Promise.all(statements.map((statement) => statement.all()));
    },
  } as unknown as D1Database;

  return { sqlite, db };
}
