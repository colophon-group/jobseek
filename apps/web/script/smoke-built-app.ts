import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { chromium, type Browser } from "playwright";
import { logExternalError } from "../src/lib/safe-external-error";
import { inspectVisibleExploreHtml } from "./visible-explore-html";

const port = Number(process.env.SMOKE_PORT ?? "3100");
const baseUrl = `http://127.0.0.1:${port}`;
const routes = ["/en", "/en/explore", "/en/companies/request"];
const localizedExploreRoutes = [
  ["/en/explore", "Explore Jobs"],
  ["/de/explore", "Jobs entdecken"],
  ["/fr/explore", "Explorer les emplois"],
  ["/it/explore", "Esplora lavori"],
  // Filter-bearing documents are rewritten to the same cached shell. The
  // browser hydrates the real URL and fetches filtered data afterwards, but
  // raw HTML must remain meaningful rather than collapsing to loading copy.
  ["/de/explore?q=python", "Jobs entdecken"],
] as const;
const navigationActionRoutes = [
  ["/en/explore", 0],
  ["/de/explore?q=python", 1],
  ["/en/progress", 0],
] as const;
const exploreFilterParams = [
  "q",
  "loc",
  "occ",
  "sen",
  "tech",
  "wm",
  "etype",
  "sal",
  "salcur",
  "exp",
  "lang",
] as const;
const discoveryNotFoundRoutes = [
  "/api",
  "/api-docs",
  "/api-reference",
  "/developer",
  "/developers",
  "/mcp.json",
  "/openapi.yaml",
] as const;
const discoveryRedirectRoutes = [
  ["/llms.txt", "/.well-known/llms.txt"],
  ["/openapi.json", "/api/openapi.json"],
] as const;
const missingResourceRoutes = [
  ["/en/blog/definitely-not-a-real-post", "Article not found"],
  ["/de/blog/definitely-not-a-real-post", "Artikel nicht gefunden"],
  ["/fr/blog/definitely-not-a-real-post", "Article introuvable"],
  ["/it/blog/definitely-not-a-real-post", "Articolo non trovato"],
  ["/en/company/definitely-not-a-real-company", "Company not found"],
  ["/de/company/definitely-not-a-real-company", "Unternehmen nicht gefunden"],
  ["/en/not-a-real-user/not-a-real-watchlist", "Watchlist not found"],
  ["/fr/not-a-real-user/not-a-real-watchlist", "Liste de surveillance introuvable"],
  ["/en/alice/private.list", "Watchlist not found"],
] as const;

function delay(ms: number) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function hasServerTypesenseConfiguration() {
  return [
    process.env.TYPESENSE_HOST,
    process.env.TYPESENSE_PORT,
    process.env.TYPESENSE_PROTOCOL,
    process.env.TYPESENSE_SEARCH_KEY,
  ].every((value) => Boolean(value?.trim()));
}

async function waitForServer(timeoutMs = 45_000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    try {
      const response = await fetch(baseUrl, { redirect: "manual" });
      if (response.status < 500) return;
    } catch {
      // Server not listening yet.
    }
    await delay(500);
  }
  throw new Error(`Timed out waiting for ${baseUrl}`);
}

function startServer() {
  // Standalone deployments receive these values from the container runtime.
  // Load the local Next override for smoke so dynamic 200 fixtures use
  // their real read paths without printing or copying any secret values.
  const localEnv = path.join(process.cwd(), ".env.local");
  if (fs.existsSync(localEnv)) {
    process.loadEnvFile(localEnv);
  }
  const standaloneServer = path.join(
    process.cwd(),
    ".next",
    "standalone",
    "apps",
    "web",
    "server.js",
  );
  const pnpmCli = process.env.npm_execpath;
  const useStandalone = fs.existsSync(standaloneServer);
  if (useStandalone) {
    // Next's standalone output intentionally excludes public/static assets.
    // Mirror apps/web/Dockerfile so browser smoke loads and hydrates the same
    // client chunks as the production image instead of exercising a silent
    // JavaScript-disabled page whose /_next/static requests all return 404.
    const standaloneApp = path.dirname(standaloneServer);
    const assetCopies = [
      [path.join(process.cwd(), ".next", "static"), path.join(standaloneApp, ".next", "static")],
      [path.join(process.cwd(), "public"), path.join(standaloneApp, "public")],
    ] as const;
    for (const [source, destination] of assetCopies) {
      if (fs.existsSync(source)) {
        fs.cpSync(source, destination, { recursive: true, force: true });
      }
    }
  }
  const command = useStandalone ? process.execPath : pnpmCli ? process.execPath : "pnpm";
  const args = useStandalone
    ? [standaloneServer]
    : pnpmCli
      ? [pnpmCli, "exec", "next", "start", "-p", String(port)]
      : ["exec", "next", "start", "-p", String(port)];
  const child = spawn(command, args, {
    cwd: process.cwd(),
    env: { ...process.env, PORT: String(port) },
    stdio: ["ignore", "pipe", "pipe"],
  });

  child.stdout.on("data", (data) => process.stdout.write(data));
  child.stderr.on("data", (data) => process.stderr.write(data));
  return child;
}

async function smoke(browser: Browser, route: string) {
  const page = await browser.newPage();
  const response = await page.goto(`${baseUrl}${route}`, { waitUntil: "domcontentloaded" });
  if (!response || response.status() >= 400) {
    throw new Error(`${route} returned HTTP ${response?.status() ?? "no response"}`);
  }
  await page.locator("body").waitFor({ state: "attached" });
  const bodyText = ((await page.locator("body").textContent()) ?? "").trim();
  if (bodyText.length < 20) {
    throw new Error(`${route} rendered suspiciously little text`);
  }
  console.log(`smoke ok ${route}`);
  await page.close();
}

async function smokeExploreRawHtml(route: string, heading: string) {
  const response = await fetch(`${baseUrl}${route}`, {
    headers: { accept: "text/html" },
  });
  if (response.status !== 200) {
    throw new Error(`${route} raw HTML returned HTTP ${response.status}`);
  }
  const visibleHtml = inspectVisibleExploreHtml(await response.text());
  if (
    !visibleHtml.resultTextContent.includes(heading) ||
    visibleHtml.resultHostCount === 0 ||
    visibleHtml.companyResultCount === 0
  ) {
    throw new Error(
      `${route} raw HTML did not contain its localized heading and meaningful initial company results`,
    );
  }
  if (
    !hasServerTypesenseConfiguration() &&
    (visibleHtml.repositoryFallbackCount === 0 || visibleHtml.postingResultCount > 0)
  ) {
    throw new Error(
      `${route} secretless raw HTML did not expose the profile-only degraded fallback`,
    );
  }
  console.log(`smoke ok ${route} raw localized results`);
}

async function smokeExploreBeforeHydration(browser: Browser) {
  for (const [route, cookie, shouldMask] of [
    ["/en/explore", false, false],
    ["/en/explore?q=python", false, true],
    ["/en/explore", true, true],
  ] as const) {
    const context = await browser.newContext();
    try {
      if (cookie) {
        await context.addCookies([{
          name: "JSEEK_JOB_LANGUAGES",
          value: JSON.stringify(["*"]),
          url: baseUrl,
        }]);
      }
      // Keep React from hydrating so this asserts the actual first-paint
      // contract of the cached document, including its parser-time guard.
      await context.route("**/_next/static/**/*.js", (request) => request.abort());
      const page = await context.newPage();
      const response = await page.goto(`${baseUrl}${route}`, { waitUntil: "domcontentloaded" });
      if (response?.status() !== 200) {
        throw new Error(`${route} returned HTTP ${response?.status() ?? "no response"}`);
      }
      const state = await page.evaluate(() => {
        const host = document.querySelector<HTMLElement>("[data-explore-result-host]");
        const skeleton = document.querySelector<HTMLElement>("[data-explore-pending-skeleton]");
        return {
          pending: document.documentElement.hasAttribute("data-explore-pending"),
          resultVisible: host ? getComputedStyle(host).display !== "none" : false,
          skeletonVisible: skeleton ? getComputedStyle(skeleton).display !== "none" : false,
        };
      });
      if (
        state.pending !== shouldMask ||
        state.resultVisible === shouldMask ||
        state.skeletonVisible !== shouldMask
      ) {
        throw new Error(`${route} first-paint guard failed: ${JSON.stringify(state)}`);
      }
      console.log(`smoke ok ${route}${cookie ? " with language cookie" : ""} first paint`);
    } finally {
      await context.close();
    }
  }
}

async function smokeCompanyRouteUpgrade() {
  if (!hasServerTypesenseConfiguration()) return;
  // Neither fixture is the registry's single build-time seed. Checking two
  // locales also exercises the parent params while the company leaf upgrades.
  for (const route of ["/en/company/aircall", "/fr/company/hellofresh"]) {
    let cached = false;
    for (let attempt = 0; attempt < 10; attempt += 1) {
      const response = await fetch(`${baseUrl}${route}`, {
        headers: { accept: "text/html" },
      });
      const html = await response.text();
      if (response.status !== 200 || !html.includes("<h1")) {
        throw new Error(`${route} failed to render a company document`);
      }
      cached = response.headers.get("x-nextjs-cache") === "HIT" &&
        !response.headers.has("x-nextjs-postponed") &&
        /s-maxage=\d+/.test(response.headers.get("cache-control") ?? "");
      if (cached) break;
      await delay(500);
    }
    if (!cached) throw new Error(`${route} kept resuming after repeated visits`);
    console.log(`smoke ok ${route} upgraded to complete cached HTML`);
  }
}

async function smokeNavigationServerActions(
  browser: Browser,
  route: string,
  expectedActions: number,
  blockBrowserSearch = false,
) {
  const page = await browser.newPage();
  if (blockBrowserSearch) {
    // Reproduce #10820's filtered initialization failure without depending on
    // a particular client network, DNS resolver, or scoped-key cache entry.
    // The page must try the real same-origin recovery action exactly once.
    await page.route("**/api/typesense-key", (route) => route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({ error: "Browser search unavailable" }),
    }));
  }
  const navigationActions: string[] = [];
  page.on("request", (request) => {
    if (request.method() !== "POST") return;
    if (!request.headers()["next-action"]) return;
    navigationActions.push(request.url());
  });

  try {
    const response = await page.goto(`${baseUrl}${route}`, {
      waitUntil: "networkidle",
    });
    if (!response || response.status() >= 400) {
      throw new Error(`${route} returned HTTP ${response?.status() ?? "no response"}`);
    }
    // Mount effects are the regression surface. Give deferred hydration work
    // one extra turn after networkidle before asserting the whole-page count.
    await page.waitForTimeout(500);
    if (new URL(route, baseUrl).pathname.endsWith("/explore")) {
      const exploreState = await page.evaluate(() => {
        const resultHost = document.querySelector<HTMLElement>(
          "[data-explore-result-host]",
        );
        return {
          pending: document.documentElement.hasAttribute("data-explore-pending"),
          visibleResultHost: resultHost ? getComputedStyle(resultHost).display !== "none" : false,
          companies: resultHost?.querySelectorAll("[data-search-result-company]").length ?? 0,
          searchUnavailable:
            resultHost?.querySelector("[data-search-unavailable]") !== null,
          unhiddenHeadings: Array.from(document.querySelectorAll("h1")).filter(
            (heading) => heading.getClientRects().length > 0,
          ).length,
        };
      });
      const routeParams = new URL(route, baseUrl).searchParams;
      const filteredServiceUnavailable =
        !hasServerTypesenseConfiguration() &&
        exploreFilterParams.some((param) => routeParams.has(param)) &&
        exploreState.searchUnavailable;
      if (
        exploreState.pending ||
        !exploreState.visibleResultHost ||
        (exploreState.companies === 0 && !filteredServiceUnavailable) ||
        exploreState.unhiddenHeadings !== 1
      ) {
        console.error("smoke explore hydration state", exploreState);
        throw new Error(
          `${route} did not show one accessible hydrated result tree`,
        );
      }
    }
    if (navigationActions.length !== expectedActions) {
      throw new Error(
        `${route} emitted ${navigationActions.length} navigation-time Next Server Action POST(s), expected ${expectedActions}`,
      );
    }
  } finally {
    await page.close();
  }
  console.log(`smoke ok ${route} ${expectedActions} navigation Server Action POST(s)`);
}

async function smokeSpaExploreNavigation(browser: Browser) {
  const page = await browser.newPage();
  const navigationActions: string[] = [];
  let captureNavigation = false;
  page.on("request", (request) => {
    if (!captureNavigation || request.method() !== "POST") return;
    if (!request.headers()["next-action"]) return;
    navigationActions.push(request.url());
  });

  try {
    const source = await page.goto(`${baseUrl}/en/progress?q=python`, {
      waitUntil: "networkidle",
    });
    if (!source || source.status() >= 400) {
      throw new Error(
        `/en/progress?q=python returned HTTP ${source?.status() ?? "no response"}`,
      );
    }

    // This is a real cross-route Next Link transition from a deterministic,
    // service-independent app route. Its first Explore render can still
    // observe the source route's ?q=python until HistoryUpdater commits the
    // target /explore URL, which previously caused a duplicate search action.
    const exploreLink = page.locator('a[aria-label="Explore"]').first();
    await exploreLink.waitFor({ state: "visible" });
    captureNavigation = true;
    await Promise.all([
      page.waitForURL(`${baseUrl}/en/explore`),
      exploreLink.click(),
    ]);
    await page.waitForLoadState("networkidle");
    await page.waitForTimeout(500);

    const interactiveCompanies = await page.locator(
      "[data-explore-result-host] [data-search-result-company]",
    ).count();
    if (interactiveCompanies === 0 || navigationActions.length !== 0) {
      throw new Error(
        `SPA navigation to /en/explore rendered ${interactiveCompanies} companies and emitted ${navigationActions.length} Next Server Action POST(s)`,
      );
    }
  } finally {
    await page.close();
  }

  console.log("smoke ok query-bearing progress page -> unfiltered Explore SPA navigation 0 Server Actions");
}

async function smokeDiscoveryRoute(route: string, expectedStatus: number) {
  const response = await fetch(`${baseUrl}${route}`, { redirect: "manual" });
  if (response.status !== expectedStatus) {
    throw new Error(`${route} returned HTTP ${response.status}, expected ${expectedStatus}`);
  }
  console.log(`smoke ok ${route} ${expectedStatus}`);
}

async function smokeNarrowLayout(browser: Browser) {
  const page = await browser.newPage({
    viewport: { width: 320, height: 568 },
    reducedMotion: "reduce",
  });
  let check = "reset password control";
  try {
    await page.goto(`${baseUrl}/en/forgot-password`);
    await page.locator("[data-service-shutdown-notice]").waitFor({ state: "visible" });
    // Playwright checks whether the real form control can receive a pointer
    // without dismissing the notice or submitting a password-reset request.
    await page.getByRole("button", { name: "Send reset link" }).click({ trial: true });

    check = "Italian progress page reflow";
    await page.goto(`${baseUrl}/it/progress`);
    await page.getByRole("heading", { level: 1 }).waitFor({ state: "visible" });
    await page.getByRole("textbox", { name: /azienda/i }).waitFor({ state: "visible" });
    const fitsViewport = await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    );
    if (!fitsViewport) throw new Error("The Italian progress page overflows at 320px");

    check = "hidden back-to-top control";
    const backToTop = page.locator('button[aria-label="Torna su"]:visible');
    const initiallyInert = await backToTop.evaluate((button) => button.closest("[inert]") !== null);
    if (!initiallyInert) throw new Error("Hidden back-to-top control is focusable");

    check = "back-to-top keyboard focus";
    await page.evaluate(() => window.scrollTo({ top: document.body.scrollHeight }));
    await page.getByRole("button", { name: "Torna su" }).waitFor({ state: "visible" });
    await backToTop.press("Enter");
    await page.waitForFunction(
      () => window.scrollY === 0 && document.activeElement?.id === "main-content",
      undefined,
      { timeout: 5_000 },
    );
  } catch (error) {
    console.error(`320px browser smoke failed at ${check}`);
    throw error;
  } finally {
    await page.close();
  }
  console.log("smoke ok 320px authentication and progress page layout");
}

async function smokeDiscoveryRedirect(route: string, location: string) {
  const response = await fetch(`${baseUrl}${route}`, { redirect: "manual" });
  if (response.status !== 308) {
    throw new Error(`${route} returned HTTP ${response.status}, expected 308`);
  }
  const actualLocation = response.headers.get("location");
  if (actualLocation !== location) {
    throw new Error(`${route} redirected to ${actualLocation}, expected ${location}`);
  }
  console.log(`smoke ok ${route} 308 ${location}`);
}

async function smokeReservedApplicationRoute() {
  const route = "/en/my-jobs/stats";
  const response = await fetch(`${baseUrl}${route}`, {
    headers: {
      accept: "text/html",
      // The stats server component intentionally waits for this browser-owned
      // value before rendering data. Supply it so the production-start smoke
      // can distinguish the real route from the generic watchlist catch-all.
      cookie: "JSEEK_VIEWER_TIME_ZONE=UTC",
    },
  });
  const html = await response.text();
  if (
    response.status !== 200 ||
    !html.includes(">Application Stats</h1>") ||
    html.includes(">Watchlist not found</h1>")
  ) {
    throw new Error(
      `${route} did not render the application stats page with HTTP 200`,
    );
  }
  console.log(`smoke ok ${route} reserved application route 200`);
}

async function smokeMissingResource(
  browser: Browser,
  route: string,
  heading: string,
) {
  const page = await browser.newPage();
  try {
    const response = await page.goto(`${baseUrl}${route}`, {
      waitUntil: "networkidle",
    });
    if (response?.status() !== 404) {
      throw new Error(
        `${route} returned HTTP ${response?.status() ?? "no response"}, expected 404`,
      );
    }
    const headings = page.locator("h1");
    const renderedHeading = (await headings.textContent())?.trim();
    const robots = await page.locator('meta[name="robots"]').getAttribute("content");
    if (
      renderedHeading !== heading ||
      !robots?.includes("noindex") ||
      await headings.count() !== 1 ||
      await page.locator("main").count() !== 1
    ) {
      throw new Error(`${route} did not render its noindex localized recovery UI`);
    }
  } finally {
    await page.close();
  }

  const headResponse = await fetch(`${baseUrl}${route}`, {
    method: "HEAD",
    redirect: "manual",
  });
  if (headResponse.status !== 404) {
    throw new Error(`${route} HEAD returned HTTP ${headResponse.status}, expected 404`);
  }
  console.log(`smoke ok ${route} GET/HEAD 404`);
}

async function smokeIndexingPolicy() {
  const noindexPaths = ["explore", "sign-in", "sign-up", "forgot-password", "check-email", "reset-password", "verify-email", "my-jobs", "my-jobs/stats", "settings", "progress", "watchlists", "checkout"];
  for (const locale of ["en", "de", "fr", "it"]) {
    for (const path of noindexPaths) {
      const response = await fetch(`${baseUrl}/${locale}/${path}`);
      const html = await response.text();
      if (!/<meta name="robots" content="[^"]*noindex/.test(html)) {
        throw new Error(`/${locale}/${path} did not deliver noindex metadata`);
      }
    }
    const home = await (await fetch(`${baseUrl}/${locale}`)).text();
    if (home.includes("Job Seek | Job Seek")) throw new Error("Homepage repeats branding");
    if (/<meta name="robots" content="[^"]*noindex/.test(home)) throw new Error("Homepage must remain indexable");
  }
  const sitemap = await (await fetch(`${baseUrl}/sitemap.xml`)).text();
  if (sitemap.includes("/explore</loc>")) throw new Error("Explore remains in sitemap");
  console.log("smoke ok indexing policy in all locales");
}

async function main() {
  const server = startServer();
  let browser: Browser | undefined;
  try {
    await waitForServer();
    await smokeIndexingPolicy();
    await smokeCompanyRouteUpgrade();
    browser = await chromium.launch();
    for (const route of discoveryNotFoundRoutes) {
      await smokeDiscoveryRoute(route, 404);
    }
    for (const [route, location] of discoveryRedirectRoutes) {
      await smokeDiscoveryRedirect(route, location);
    }
    await smokeReservedApplicationRoute();
    for (const [route, heading] of missingResourceRoutes) {
      await smokeMissingResource(browser, route, heading);
    }
    for (const [route, heading] of localizedExploreRoutes) {
      await smokeExploreRawHtml(route, heading);
    }
    await smokeExploreBeforeHydration(browser);
    for (const [route, expectedActions] of navigationActionRoutes) {
      // Secretless/direct-disabled builds also exercise the one bounded
      // page-data recovery after parsing a semantic query.
      const recoveryActions = route.includes("?q=") && (
        !hasServerTypesenseConfiguration() ||
        process.env.NEXT_PUBLIC_TYPESENSE_DIRECT !== "1"
      ) ? 1 : 0;
      await smokeNavigationServerActions(browser, route, expectedActions + recoveryActions);
    }
    await smokeNavigationServerActions(
      browser, "/en/explore?loc=india&salcur=EUR", 1, true,
    );
    await smokeSpaExploreNavigation(browser);
    await smokeNarrowLayout(browser);
    for (const route of routes) {
      await smoke(browser, route);
    }
  } finally {
    await browser?.close();
    server.kill("SIGTERM");
  }
}

main().catch((error: unknown) => {
  logExternalError("error", { service: "external_http", operation: "smoke_built_app" }, error);
  process.exit(1);
});
