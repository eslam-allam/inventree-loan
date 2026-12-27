import { defineConfig } from "@playwright/test";

export default defineConfig({
    testDir: "./tests",
    timeout: 30_000,
    expect: { timeout: 7_000 },
    fullyParallel: false,
    reporter: "list",
    use: {
        baseURL: "http://127.0.0.1:4173",
        headless: true,
        viewport: { width: 1280, height: 900 }
    },
    webServer: {
        command: "node server.mjs",
        url: "http://127.0.0.1:4173/",
        reuseExistingServer: false,
        timeout: 30_000
    }
});
