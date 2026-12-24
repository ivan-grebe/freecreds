import { json } from "./shared/http";
import { upcomingTerms } from "./shared/terms";

export async function handleTerms(): Promise<Response> {
  return json(
    { terms: upcomingTerms(new Date(), 4) },
    { headers: { "cache-control": "public, max-age=3600" } },
  );
}
