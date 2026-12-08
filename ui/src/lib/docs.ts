const DEFAULT_DOCS_URL = "https://lumewarp.github.io/lumewarp/";
const DEFAULT_REPO_URL = "https://github.com/lumewarp/lumewarp";

export function docsBase(): string {
  const raw = typeof __DOCS_URL__ === "string" && __DOCS_URL__ ? __DOCS_URL__ : DEFAULT_DOCS_URL;
  return raw.replace(/\/+$/, "");
}

export function docsUrl(path: string): string {
  const clean = path.replace(/^\/+/, "");
  return `${docsBase()}/${clean}`;
}

export function releaseUrl(version: string): string {
  const base = (typeof __REPO_URL__ === "string" && __REPO_URL__ ? __REPO_URL__ : DEFAULT_REPO_URL).replace(/\/+$/, "");
  return `${base}/releases/tag/v${version}`;
}
