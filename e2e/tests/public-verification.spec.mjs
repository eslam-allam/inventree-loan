import { expect, test } from "@playwright/test";

test("public request verification flow handles resend, invalid code and success", async ({
    page
}) => {
    const calls = { submit: 0, verify: [], resend: 0 };

    await page.route("**/plugin/loan/api/**", async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        const pathname = url.pathname;

        if (pathname === "/plugin/loan/api/public/catalog/") {
            await route.fulfill({
                status: 200,
                contentType: "application/json",
                body: JSON.stringify({
                    results: [
                        {
                            pk: 1,
                            name: "E2E Part",
                            ipn: "E2E-1",
                            description: "Demo part",
                            category: "Demo",
                            available: 5,
                            trackable: false,
                            is_template: false,
                            variant_count: 0
                        }
                    ],
                    total: 1,
                    limit: 25,
                    offset: 0
                })
            });
            return;
        }

        if (
            pathname === "/plugin/loan/api/public/requests/" &&
            request.method() === "POST"
        ) {
            calls.submit += 1;
            await route.fulfill({
                status: 202,
                contentType: "application/json",
                body: JSON.stringify({
                    verification_required: true,
                    verification_id: "11111111-1111-1111-1111-111111111111",
                    email: "public@example.test",
                    detail: "We emailed a verification code to public@example.test.",
                    expires_in_seconds: 600,
                    resend_after_seconds: 0
                })
            });
            return;
        }

        if (pathname.endsWith("/verify/resend/")) {
            calls.resend += 1;
            await route.fulfill({
                status: 200,
                contentType: "application/json",
                body: JSON.stringify({
                    verification_required: true,
                    verification_id: "11111111-1111-1111-1111-111111111111",
                    email: "public@example.test",
                    detail: "We emailed a new verification code to public@example.test.",
                    expires_in_seconds: 600,
                    resend_after_seconds: 30
                })
            });
            return;
        }

        if (pathname.endsWith("/verify/")) {
            const body = request.postDataJSON();
            calls.verify.push(body);
            if (body.code !== "123456") {
                await route.fulfill({
                    status: 400,
                    contentType: "application/json",
                    body: JSON.stringify({
                        detail: "That verification code is incorrect."
                    })
                });
                return;
            }
            await route.fulfill({
                status: 201,
                contentType: "application/json",
                body: JSON.stringify({
                    reference: "REQ-2026-0001",
                    track_url: "/plugin/loan/track/test-token/",
                    receipt_url: "/plugin/loan/track/test-token/receipt/"
                })
            });
            return;
        }

        await route.fulfill({
            status: 404,
            contentType: "application/json",
            body: JSON.stringify({ detail: "Not mocked" })
        });
    });

    await page.goto("/public-form.html");

    await page.locator('[data-part-action="1"] [data-add-part="1"]').click();
    await page.locator("#requester_name").fill("Public Requester");
    await page.locator("#requester_email").fill("public@example.test");
    await page.locator("#purpose").fill("UI verification test");
    await page.locator("[data-request-submit]").click();

    const panel = page.locator("[data-verification-panel]");
    await expect(panel).toBeVisible();
    await expect(page.locator("[data-verification-message]")).toContainText(
        "We emailed a verification code"
    );
    await expect(page.locator("[data-request-submit]")).toBeDisabled();
    await expect(page.locator("#verification_code")).toBeFocused();
    expect(calls.submit).toBe(1);

    await page.locator("[data-verification-resend]").click();
    await expect(page.locator("[data-verification-message]")).toContainText(
        "new verification code"
    );
    expect(calls.resend).toBe(1);

    await page.locator("#verification_code").fill("000000");
    await page.locator("[data-verification-submit]").click();
    await expect(page.locator("[data-verification-error]")).toContainText(
        "incorrect"
    );

    await page.locator("#verification_code").fill("123456");
    await page.locator("[data-verification-submit]").click();
    await expect(page.locator("[data-request-success]")).toContainText(
        "REQ-2026-0001"
    );
    await expect(page.locator("[data-request-success]")).toContainText(
        "Track this request"
    );
    await expect(panel).toBeHidden();
    await expect(page.locator("[data-request-submit]")).toHaveText(
        "Request sent"
    );
    expect(calls.verify).toHaveLength(2);
    expect(calls.verify[1]).toEqual({
        verification_id: "11111111-1111-1111-1111-111111111111",
        code: "123456"
    });
});
