// Package only the fictional demo and the assets needed to display it.
import { mkdirSync, readFileSync, readdirSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const root = "dist-demo";
const allowed = /^(?:index\.html|favicon\.(?:svg|ico)|assets\/(?:(?:index|dummy)-[\w-]+\.js|index-[\w-]+\.css|(?:schibsted-grotesk|jetbrains-mono)-[\w-]+\.woff2?))$/;
const files = readdirSync(root, { recursive: true });
for (const file of files) {
  if (file === "assets") continue;
  if (!allowed.test(file)) throw new Error("Unexpected file in the demo build");
  if (file.endsWith(".js")) {
    const code = readFileSync(join(root, file), "utf8");
    if (/\/api\/(snapshot|runs|transcript)|\/(Users|home|private|tmp)\/|sourceMappingURL=|opencode|anomalyco|publicReplay|d432a06|0811b42/i.test(code)) {
      throw new Error("Unexpected live API, local path, source map, or real project reference in demo");
    }
  }
}
if (!files.some((file) => file.endsWith(".js") && readFileSync(join(root, file), "utf8").includes("Paperkite"))) throw new Error("Missing fictional harness");

const dir = join(root, "demo");
mkdirSync(dir);
for (const name of ["index.html", "favicon.svg", "favicon.ico", "assets"]) {
  renameSync(join(root, name), join(dir, name));
}
writeFileSync(join(root, "index.html"), `<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="0;url=./demo/">
<title>HOpt</title></head><body><a href="./demo/">Open the Paperkite demo</a></body></html>
`);
