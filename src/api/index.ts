import { handleCourses } from "./courses";
import { handleReverse } from "./reverse";
import { error, type Env } from "./shared/http";
import { handleStatus } from "./status";
import { handleTerms } from "./terms";

type ApiHandler = (
  request: Request,
  env: Env,
  ctx: ExecutionContext,
) => Promise<Response>;

const ROUTES: Record<string, ApiHandler> = {
  "/api/courses": handleCourses,
  "/api/reverse": handleReverse,
  "/api/status": handleStatus,
  "/api/terms": handleTerms,
};

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    const pathname = new URL(request.url).pathname;
    const handler = ROUTES[pathname];
    if (!handler) {
      if (pathname === "/api" || pathname.startsWith("/api/")) {
        return error(404, "Not found");
      }
      return env.ASSETS ? env.ASSETS.fetch(request) : error(404, "Not found");
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response(null, { status: 405, headers: { allow: "GET, HEAD" } });
    }
    const response = await handler(request, env, ctx);
    if (request.method === "HEAD") {
      return new Response(null, {
        status: response.status,
        statusText: response.statusText,
        headers: response.headers,
      });
    }
    return response;
  },
} satisfies ExportedHandler<Env>;
