import { expect, test } from "@playwright/test";

test("owner approval deep link focuses and highlights the owner panel", async ({ page }) => {
    await page.goto("/web/plugin/loan/requests/13?action=owner");

    const approveButton = page.getByRole("button", { name: "Approve my items" });
    await expect(approveButton).toBeVisible();
    await expect(approveButton).toBeFocused();
    await expect(page).toHaveURL(/\/web\/plugin\/loan\/requests\/13$/);

    const panel = page.locator(".mantine-Paper-root", {
        has: page.getByRole("heading", { name: "Owner approval" })
    });
    await expect(panel).toHaveCSS("outline-style", "solid");
    await expect(panel).toHaveCSS("outline-width", "2px");
});

test("facilities deep link focuses and highlights the maintenance panel", async ({ page }) => {
    await page.goto("/web/plugin/loan/requests/14?action=facilities");

    const approveButton = page.getByRole("button", { name: "Approve dispatch" });
    await expect(approveButton).toBeVisible();
    await expect(approveButton).toBeFocused();
    await expect(page).toHaveURL(/\/web\/plugin\/loan\/requests\/14$/);

    const panel = page.locator(".mantine-Paper-root", {
        has: page.getByRole("heading", { name: "External maintenance" })
    });
    await expect(panel).toHaveCSS("outline-style", "solid");
    await expect(panel).toHaveCSS("outline-width", "2px");
});

test("Needs my approval filter shows the count and filters the request list", async ({
    page
}) => {
    await page.goto("/web/plugin/loan/management");

    const needsButton = page.getByRole("button", { name: "Needs my approval (1)" });
    await expect(needsButton).toBeVisible();
    await expect(page.getByRole("button", { name: "REQ-2026-0013" })).toBeVisible();
    await expect(page.getByRole("button", { name: "REQ-2026-0099" })).toBeVisible();

    await needsButton.click();
    await expect(page.getByRole("button", { name: "REQ-2026-0013" })).toBeVisible();
    await expect(page.getByRole("button", { name: "REQ-2026-0099" })).toHaveCount(0);
    await expect
        .poll(async () =>
            page.evaluate(() =>
                window.__apiCalls.some(
                    (call) =>
                        call.method === "GET" &&
                        call.url.includes("/plugin/loan/api/requests/") &&
                        call.url.includes("approval=needs_me")
                )
            )
        )
        .toBe(true);
});
