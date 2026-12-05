import type { Scoreboard } from "./types";

const PATHNAME = "bracket/scoreboard.json";

export async function readScoreboard(): Promise<Scoreboard | null> {
  const token = (process.env.BLOB_READ_WRITE_TOKEN ?? "").trim();
  const access = process.env.BLOB_ACCESS === "public" ? "public" : "private";
  const direct = (process.env.BLOB_SCOREBOARD_URL ?? "").trim();

  if (token) {
    const storeId = token.split("_")[3] ?? "";
    if (storeId) {
      const url = new URL(
        `https://${storeId}.${access}.blob.vercel-storage.com/${PATHNAME}`,
      );
      if (access === "private") url.searchParams.set("cache", "0");
      const fromStore = await fetchJson(url.toString(), {
        authorization: `Bearer ${token}`,
      });
      if (fromStore) return fromStore;
    }
  }

  if (direct) return fetchJson(direct);
  return null;
}

async function fetchJson(url: string, headers?: HeadersInit): Promise<Scoreboard | null> {
  try {
    const response = await fetch(url, {
      headers,
      cache: "no-store",
      signal: AbortSignal.timeout(4000),
    });
    if (!response.ok) return null;
    const body: unknown = await response.json();
    if (!isScoreboard(body)) return null;
    return body;
  } catch {
    return null;
  }
}

function isScoreboard(value: unknown): value is Scoreboard {
  if (!value || typeof value !== "object") return false;
  return Array.isArray((value as Scoreboard).profiles);
}
