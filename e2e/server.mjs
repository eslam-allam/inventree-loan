import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const e2eDir = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(e2eDir, "..");
const distDir = path.join(e2eDir, "dist");
const contentTypes = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8"
};

function sendFile(response, filePath) {
    if (!fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) {
        response.writeHead(404, { "Content-Type": "text/plain" });
        response.end("Not found");
        return;
    }
    const ext = path.extname(filePath);
    response.writeHead(200, {
        "Content-Type": contentTypes[ext] || "application/octet-stream",
        "Cache-Control": "no-store"
    });
    fs.createReadStream(filePath).pipe(response);
}

const server = http.createServer((request, response) => {
    const url = new URL(request.url, "http://127.0.0.1:4173");
    const pathname = url.pathname;

    if (pathname === "/assets/admin-harness.js") {
        sendFile(response, path.join(distDir, "admin-harness.js"));
        return;
    }
    if (pathname === "/assets/admin-harness.css") {
        sendFile(response, path.join(distDir, "admin-harness.css"));
        return;
    }
    if (pathname.startsWith("/assets/chunks/")) {
        const name = path.basename(pathname);
        sendFile(response, path.join(distDir, "chunks", name));
        return;
    }
    if (pathname.startsWith("/assets/assets/")) {
        const name = path.basename(pathname);
        sendFile(response, path.join(distDir, "assets", name));
        return;
    }
    if (pathname === "/assets/loan.js") {
        sendFile(
            response,
            path.join(rootDir, "inventree_loan", "static", "loan.js")
        );
        return;
    }
    if (pathname === "/public-form.html") {
        sendFile(response, path.join(e2eDir, "fixtures", "public-form.html"));
        return;
    }

    sendFile(response, path.join(e2eDir, "harness", "index.html"));
});

server.listen(4173, "127.0.0.1", () => {
    console.log("E2E harness listening at http://127.0.0.1:4173");
});
