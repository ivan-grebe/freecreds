import type { CourseRow, InstitutionRow } from "./shared/api-types";
import { allRows } from "./shared/d1";
import { latestIngestVersion } from "./shared/ingest-version";
import {
  cachedResponse,
  error,
  type Env,
  json,
  requireStringParam,
  UNIVERSITY_PARAM,
} from "./shared/http";

const COURSE_LIST_CACHE_SECONDS = 60 * 60 * 24;

export async function handleCourses(
  request: Request,
  env: Env,
  ctx: ExecutionContext,
): Promise<Response> {
  const url = new URL(request.url);
  const university = requireStringParam(url, "university", UNIVERSITY_PARAM);
  if (university instanceof Response) {
    return university;
  }
  const version = await latestIngestVersion(env.DB, ["assist"]);

  return cachedResponse(
    `courses/${encodeURIComponent(version)}/${encodeURIComponent(university)}`,
    (promise) => ctx.waitUntil(promise),
    COURSE_LIST_CACHE_SECONDS,
    () => buildCourseResponse(env, university),
  );
}

export async function buildCourseResponse(env: Env, university: string): Promise<Response> {
  const uni = await env.DB.prepare(
    "SELECT id, code, name FROM institutions WHERE code = ? COLLATE NOCASE",
  ).bind(university).first<InstitutionRow>();
  if (!uni) {
    return error(404, `Unknown university code ${JSON.stringify(university)}`);
  }

  const courses = await allRows<CourseRow>(
    env.DB.prepare(`
      WITH latest_year AS (
        SELECT MAX(academic_year_id) AS id
        FROM articulations
        WHERE university_id = ?
      )
      SELECT DISTINCT c.prefix, c.number, c.title, c.min_units, c.max_units
      FROM courses c
      WHERE c.institution_id = ?
        AND c.is_terminated = 0
        AND EXISTS (
          SELECT 1 FROM articulations a
          WHERE a.receiving_course_id = c.id
            AND a.university_id = c.institution_id
            AND a.academic_year_id = (SELECT id FROM latest_year)
        )
      ORDER BY c.prefix, c.number
    `).bind(uni.id, uni.id),
  );

  return json({
    university: { code: uni.code.trim(), name: uni.name },
    courses,
  });
}
