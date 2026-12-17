// Install the existing .github/ui-preview Playwright dependencies, then run
// BASE_URL=http://127.0.0.1:8080 node --test frontend/tests/relogin.test.cjs
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { createRequire } = require("node:module");
const { resolve } = require("node:path");
const { chromium } = createRequire(resolve(__dirname, "../../.github/ui-preview/package.json"))("playwright");

test("same-tab logout, account switch and guest entry", async (t) => {
  const baseURL = process.env.BASE_URL || "http://127.0.0.1:3000";
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ baseURL });
  page.setDefaultTimeout(15000);
  // Exercise the real UI and storage without creating users or projects.
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (["/api/auth/login", "/api/auth/guest", "/api/auth/register", "/api/auth/upgrade"].includes(path)) {
      const guest = path.endsWith("/guest");
      const username = guest ? "guest_test" : req.postDataJSON().username;
      if (username === "invalid") {
        return route.fulfill({ status: 401, json: { detail: "登录失败" } });
      }
      return route.fulfill({ json: { username, access_token: username, refresh_token: "refresh-" + username,
        role: guest ? "guest" : "user", is_guest: guest } });
    }
    const username = req.headers().authorization?.slice(7);
    if (path === "/api/auth/me") {
      const guest = username === "guest_test";
      return route.fulfill({ json: { username, role: guest ? "guest" : "user", is_guest: guest } });
    }
    return route.fulfill({ json: { projects: [], tasks: [], total: 0 } });
  });

  const button = (name) => page.getByRole("button", { name, exact: true }).first();
  async function checkDashboard(name) {
    await page.waitForURL("**/dashboard/analysis");
    await page.locator(".user-dropdown > button").getByText(name, { exact: true }).waitFor();
    await page.waitForLoadState("networkidle");
    assert.equal(new URL(page.url()).pathname, "/dashboard/analysis");
    assert.equal(await page.locator(".user-dropdown > button").innerText(), name);
  }
  async function submitLogin(name) {
    await button("Login").click();
    await page.getByPlaceholder("请输入您的用户名或邮箱地址").fill(name);
    await page.getByPlaceholder("请输入您的密码").fill("test-only");
    await page.locator('form button[type="submit"]').click();
  }
  async function register(name) {
    await page.getByPlaceholder("字母、数字、下划线").fill(name);
    await page.getByPlaceholder("至少 6 位").fill("test-only");
    await page.getByPlaceholder("再次输入密码").fill("test-only");
    await page.locator('form button[type="submit"]').click();
    await checkDashboard(name);
  }
  async function logout() {
    await page.locator(".user-dropdown > button").click();
    await button("退出登录").click();
    await page.waitForURL(new URL("/", baseURL).href);
  }

  await page.goto("/");
  await submitLogin("account_A");
  await checkDashboard("account_A");
  await logout();
  await submitLogin("account_B");
  await checkDashboard("account_B");
  await page.reload();
  await checkDashboard("account_B");
  await logout();
  await submitLogin("invalid");
  await page.getByText("登录失败", { exact: true }).waitFor();
  for (let i = 0; i < 2; i++) {
    await page.goto("/dashboard/analysis");
    await button("Login").waitFor();
  }
  await button("Get Started").click();
  await checkDashboard("guest_test");
  await button("注册以解锁更多").click();
  await register("upgraded");
  await logout();
  await button("Login").click();
  await button("注册").click();
  await register("new_account");
});
