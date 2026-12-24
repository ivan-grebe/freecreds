import { existsSync, readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

function frontendFile(name: string): string {
  return readFileSync(resolve("src/frontend", name), "utf8");
}

describe("static site invariants", () => {
  it("enforces a strict no-inline CSP that all HTML pages comply with", () => {
    const headers = frontendFile("_headers");
    const policy = headers.match(/Content-Security-Policy: (.+)/)![1].trim();
    expect(policy).not.toContain("'unsafe-inline'");

    for (const page of ["index.html", "404.html"]) {
      const html = frontendFile(page);
      expect(html).not.toMatch(/<style\b|\s(?:style|on\w+)=/i);
      for (const [, attributes] of html.matchAll(/<script\b([^>]*)>/gi)) {
        expect(attributes).toMatch(/\ssrc=|type="application\/ld\+json"/);
      }
    }
  });

  it("references only existing local assets and valid structured data", () => {
    const indexHtml = frontendFile("index.html");
    const cssFiles = readdirSync(resolve("src/frontend/styles"))
      .filter((name) => name.endsWith(".css"))
      .map((name) => frontendFile(`styles/${name}`));

    const assets = [
      ...indexHtml.matchAll(/<(?:script|img|link)\b[^>]*\s(?:src|href)="(?!https:)\/?([^"]+)"/g),
      ...frontendFile("404.html").matchAll(/<(?:script|img|link)\b[^>]*\s(?:src|href)="(?!https:)\/?([^"]+)"/g),
      ...cssFiles.flatMap((css) => [...css.matchAll(/url\("\/([^"]+)"\)/g)]),
    ];
    expect(assets.length).toBeGreaterThan(0);
    for (const [, asset] of assets) {
      expect(existsSync(resolve("src/frontend", asset)), asset).toBe(true);
    }

    const jsonLd = indexHtml.match(/<script type="application\/ld\+json">([\s\S]*?)<\/script>/)![1];
    expect(JSON.parse(jsonLd)["@type"]).toBe("WebApplication");
  });
});
