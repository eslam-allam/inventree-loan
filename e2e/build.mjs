import { build } from "esbuild";
import { fileURLToPath } from "node:url";
import path from "node:path";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

await build({
    absWorkingDir: root,
    entryPoints: ["e2e/harness/admin-harness.js"],
    outdir: "e2e/dist",
    bundle: true,
    splitting: true,
    format: "esm",
    target: "es2022",
    entryNames: "admin-harness",
    chunkNames: "chunks/[name]-[hash]",
    assetNames: "assets/[name]-[hash]",
    loader: { ".css": "css" },
    logLevel: "info"
});
