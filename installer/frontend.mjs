// Imported from the staged web/ so Vite resolves the checkout's locked packages.
import { build } from "vite";
import { existsSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";

const web = process.cwd();
const modules = resolve(web, "../modules");
const installedEntry = "frontend/installed.js";
// Release manifests point at the installed stub. Keep the built entry out of the build graph: the stub only
// re-exports an already-built URL, so rebuilding from it would silently ship the old frontend.
const sourceEntryCandidates = [
  "frontend/module.tsx",
  "frontend/module.ts",
  "frontend/module.jsx",
  "frontend/module.js",
];
const input = { index: resolve(web, "index.html") };
const manifests = [];
for (const name of readdirSync(modules)) {
  const file = resolve(modules, name, "talyx.module.json");
  if (!existsSync(file)) continue;
  const manifest = JSON.parse(readFileSync(file, "utf8"));
  if (!manifest.entries.frontend) continue;
  let source = manifest.entries.frontend === installedEntry
    ? null
    : resolve(modules, name, manifest.entries.frontend);
  if (!source || !existsSync(source)) {
    source = sourceEntryCandidates.map(entry => resolve(modules, name, entry)).find(existsSync) ?? null;
  }
  if (!source) {
    throw new Error(`Missing frontend source entry for module ${manifest.id} (${name})`);
  }
  input[manifest.id] = source;
  manifests.push({ file, manifest });
}

const result = await build({
  build: {
    // The shell loads module entries by URL. Its stylesheet must include their static CSS too.
    cssCodeSplit: false,
    rollupOptions: {
      input, preserveEntrySignatures: "strict",
      output: { entryFileNames: "entries/[name]-[hash].js" },
    },
  },
});
const entryFiles = new Map();
for (const bundle of Array.isArray(result) ? result : [result]) {
  if (!bundle || !Array.isArray(bundle.output)) continue;
  for (const item of bundle.output) {
    if (item.type === "chunk" && item.isEntry) {
      entryFiles.set(item.name, item.fileName.replace(/\\/g, "/"));
    }
  }
}
for (const { file, manifest } of manifests) {
  const fileName = entryFiles.get(manifest.id);
  if (!fileName) {
    throw new Error(`Missing built frontend entry chunk for module ${manifest.id}`);
  }
  if (!existsSync(resolve(web, "dist", fileName))) {
    throw new Error(`Built frontend entry chunk is missing from web/dist: ${fileName}`);
  }
  const entry = "frontend/installed.js";
  writeFileSync(resolve(modules, manifest.id, entry),
    `export { activate } from "/${fileName}";\n`);
  if (manifest.entries.frontend !== entry) {
    manifest.entries.frontend = entry;
    writeFileSync(file, JSON.stringify(manifest, null, 2) + "\n");
  }
}
