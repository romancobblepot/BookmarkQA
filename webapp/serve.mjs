// A tiny file server for trying the web app on this Mac: `npm start`, then open http://localhost:3000 (11.164 decisions 3 and 9).
// It listens on 127.0.0.1 only, serves only index.html and the .js and .css files that sit directly in this folder (no sub-folders, so not the
// tests), and sends /callback (Cognito's return address) the same page as /.
import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = dirname(fileURLToPath(import.meta.url));
const PORT = Number(process.env.PORT || 3000);
const TYPES = { ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".png": "image/png" };
const HEADERS = { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY" };

createServer(async (request, response) => {
  let path;
  try {
    path = new URL(request.url, "http://localhost").pathname;
  } catch {
    response.writeHead(400, HEADERS).end("bad request");
    return;
  }
  if (path === "/favicon.ico") { response.writeHead(204, HEADERS).end(); return; }  // no icon: stop the browser asking again with an error
  const name = path === "/" || path === "/callback" ? "index.html" : path === "/privacy" ? "privacy.html" : path.slice(1);  // /privacy like the public site (it drops ".html")
  const extension = /\.[a-z]+$/.exec(name)?.[0];
  if (request.method !== "GET" || !/^(guide\/)?[A-Za-z0-9_-]+\.[a-z]+$/.test(name) || !TYPES[extension] || name === "serve.mjs") {
    response.writeHead(404, HEADERS).end("not found");
    return;
  }
  let content;
  try {
    content = await readFile(join(ROOT, name));  // read first: the status line must not be sent before we know the file exists
  } catch {
    response.writeHead(404, HEADERS).end("not found");
    return;
  }
  response.writeHead(200, { ...HEADERS, "Content-Type": TYPES[extension] }).end(content);
}).listen(PORT, "127.0.0.1", () => console.log(`http://localhost:${PORT}  (Ctrl+C to stop)`));
