import { createHash } from "node:crypto";
import { mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";

const api = process.env.TRADING_API_ORIGIN?.trim().replace(/\/+$/, "");
if (!api || !/^https:\/\/[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$/.test(api)) {
  throw new Error("Задай TRADING_API_ORIGIN с HTTPS-адресом сервера без пути.");
}

const paths = ["index.html", "styles.css", "mini.css", "mini-boot.js", "app.js", "chart.js", "mini-trading.js"];
const source = Object.fromEntries(await Promise.all(
  paths.map(async (path) => [path, await readFile(join("dist", path), "utf8")]),
));
const digest = createHash("sha256").update(api);
for (const path of paths) digest.update(path).update(source[path]);
const revision = digest.digest("hex").slice(0, 16);
const js = (file) => `/${file}.${revision}.js`;
const css = `/mini.${revision}.css`;
const output = "layero-dist";
await rm(output, { recursive: true, force: true });
await mkdir(output, { recursive: true });

const html = source["index.html"]
  .replace('<html lang="ru">', '<html lang="ru" data-mini data-live-dashboard>')
  .replace('<link rel="stylesheet" href="/styles.css">', [
    `<meta name="terminal-api-origin" content="${api}">`,
    `<link rel="stylesheet" href="${css}">`,
  ].join("\n  "))
  .replace('<script type="module" src="/app.js"></script>', [
    `<link rel="modulepreload" href="${js("chart")}">`,
    `<link rel="modulepreload" href="${js("mini-trading")}">`,
    '<script defer src="https://telegram.org/js/telegram-web-app.js"></script>',
    `<script defer src="${js("mini-boot")}"></script>`,
    `<script type="module" src="${js("app")}"></script>`,
  ].join("\n  "))
  .replace('id="mini-startup" hidden', 'id="mini-startup"')
  .replace('<div class="workspace">', '<div class="workspace" hidden>');
if (!html.includes(`src="${js("app")}"`) || !html.includes("data-mini")) {
  throw new Error("Разметка мини-приложения изменилась. Проверь шаблон сборки.");
}

await Promise.all([
  writeFile(join(output, "index.html"), html),
  writeFile(join(output, css.slice(1)), source["styles.css"] + "\n" + source["mini.css"]),
  ...["app", "chart", "mini-trading", "mini-boot"].map((file) => {
    const content = source[`${file}.js`]
      .replace('"/chart.js"', JSON.stringify(js("chart")))
      .replace('"/mini-trading.js"', JSON.stringify(js("mini-trading")));
    return writeFile(join(output, js(file).slice(1)), content);
  }),
  writeFile(join(output, "_headers"), [
    "/*",
    `  Content-Security-Policy: default-src 'self'; connect-src 'self' ${api}; script-src 'self' https://telegram.org; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors https://web.telegram.org https://*.telegram.org; form-action 'self'`,
    "  Referrer-Policy: no-referrer",
    "  X-Content-Type-Options: nosniff",
    "",
  ].join("\n")),
]);
console.log(`Мини-приложение собрано · ${revision}`);
