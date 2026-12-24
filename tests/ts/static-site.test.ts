import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

function frontendFile(name: string): string {
  return readFileSync(resolve("src/frontend", name), "utf8");
}

describe("static site", () => {
  it("publishes crawler resources and keeps the not-found page out of the index", () => {
    const robots = frontendFile("robots.txt");
    expect(robots).toMatch(/^Disallow: \/api\/\r?$/m);
    expect(robots).toContain("Sitemap: https://freecreds.pages.dev/sitemap.xml");
    expect(frontendFile("sitemap.xml")).toContain("<loc>https://freecreds.pages.dev/</loc>");
    expect(frontendFile("404.html")).toContain('<meta name="robots" content="noindex">');
  });

  it("serves a strict CSP and HSTS that the pages comply with", () => {
    const headers = frontendFile("_headers");
    const policy = headers.match(/Content-Security-Policy: (.+)/)![1].trim();
    const directives = new Map(policy.split("; ").map((directive) => {
      const [name, ...sources] = directive.split(" ");
      return [name, sources] as const;
    }));
    expect(policy).not.toContain("'unsafe-inline'");
    expect(directives.get("default-src")).toEqual(["'self'"]);
    expect(directives.get("style-src")).toEqual(["'self'"]);
    expect(directives.get("script-src")).toEqual(["'self'", "https://static.cloudflareinsights.com"]);
    expect(directives.get("base-uri")).toEqual(["'none'"]);
    expect(directives.get("frame-ancestors")).toEqual(["'none'"]);
    expect(Number(headers.match(/Strict-Transport-Security: max-age=(\d+)/)?.[1]))
      .toBeGreaterThanOrEqual(31536000);

    for (const page of ["index.html", "404.html"]) {
      const html = frontendFile(page);
      expect(html).not.toMatch(/<style\b|\s(?:style|on\w+)=/i);
      for (const [, attributes] of html.matchAll(/<script\b([^>]*)>/gi)) {
        expect(attributes).toMatch(/\ssrc=|type="application\/ld\+json"/);
      }
    }
  });

  it("references only local assets that exist and valid structured data", () => {
    const html = frontendFile("index.html");
    const assets = [
      ...html.matchAll(/<(?:script|img|link)\b[^>]*\s(?:src|href)="(?!https:)\/?([^"]+)"/g),
      ...frontendFile("styles.css").matchAll(/url\("\/([^"]+)"\)/g),
    ];
    expect(assets.length).toBeGreaterThan(0);
    for (const [, asset] of assets) {
      expect(existsSync(resolve("src/frontend", asset)), asset).toBe(true);
    }
    const jsonLd = html.match(/<script type="application\/ld\+json">([\s\S]*?)<\/script>/)![1];
    expect(JSON.parse(jsonLd)["@type"]).toBe("WebApplication");
  });
});
