// Monta a versão para o Firefox (computador e Android) em extension/dist/firefox.
// O código é o mesmo do Chrome; muda só o manifesto:
// - fundo como script de evento (o Firefox não roda o service worker do MV3);
// - id da extensão e versão mínima (128: primeira com content script no mundo da página);
// - CSP sem `upgrade-insecure-requests`, que no Firefox viria por padrão e trocaria
//   o http da ponte na rede local (192.168.x) por https;
// - opções numa aba (no Android não há janela de opções embutida).
//
// Uso: node build-firefox.mjs   (depois, opcional: npx web-ext lint -s dist/firefox)
import { cpSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const out = join(here, "dist", "firefox");
const FILES = ["background.js", "config.js", "hook.js", "relay.js", "options.html", "options.js", "icons"];

rmSync(out, { recursive: true, force: true });
mkdirSync(out, { recursive: true });
for (const file of FILES) cpSync(join(here, file), join(out, file), { recursive: true });

const manifest = JSON.parse(readFileSync(join(here, "manifest.json"), "utf8"));
delete manifest.minimum_chrome_version;
manifest.background = { scripts: ["background.js"], type: "module" };
delete manifest.options_page;
manifest.options_ui = { page: "options.html", open_in_tab: true };
manifest.content_security_policy = { extension_pages: "script-src 'self'" };
manifest.browser_specific_settings = {
  gecko: {
    id: "coletor@milheirinho.com",
    strict_min_version: "128.0",
    // O conteúdo da busca no site da companhia vai para a ponte (do próprio dono).
    data_collection_permissions: { required: ["websiteContent"] },
  },
  gecko_android: { strict_min_version: "128.0" },
};
writeFileSync(join(out, "manifest.json"), JSON.stringify(manifest, null, 2) + "\n");
console.log(`Firefox ${manifest.version}: ${out}`);
