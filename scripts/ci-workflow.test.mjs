import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import test from "node:test";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";

const workflow = readFileSync(".github/workflows/ci.yml", "utf8");
const webBuildEnvAction = readFileSync(
  ".github/actions/setup-web-build-env/action.yml",
  "utf8",
);
const codeqlWorkflow = readFileSync(".github/workflows/codeql.yml", "utf8");
const dependabotConfig = readFileSync(".github/dependabot.yml", "utf8");
const uploadCompanyImagesWorkflow = readFileSync(
  ".github/workflows/upload-company-images.yml",
  "utf8",
);
const maybeAutoMergeWorkflow = readFileSync(
  ".github/workflows/maybe-auto-merge.yml",
  "utf8",
);
const maybeAutoMergeScript = readFileSync(
  ".github/scripts/maybe-auto-merge-pr.sh",
  "utf8",
);
const dispatchCompanyProductionSyncScript = readFileSync(
  ".github/scripts/dispatch-company-production-sync.sh",
  "utf8",
);
const ensureCompanyOgPrewarmScript = readFileSync(
  ".github/scripts/ensure-company-og-prewarm.sh",
  "utf8",
);
const classifyPrPathsScript = readFileSync(
  ".github/scripts/classify-pr-paths.sh",
  "utf8",
);
const dispatchPrChecksScript = readFileSync(
  ".github/scripts/dispatch-pr-checks.sh",
  "utf8",
);
const crawlerDeployGateWorkflow = readFileSync(
  ".github/workflows/crawler-deploy-gate.yml",
  "utf8",
);
const crawlerDeployGateScript = readFileSync(
  ".github/scripts/check-crawler-deploy-gate.sh",
  "utf8",
);
const reconcileCrawlerDeployGateScript = readFileSync(
  ".github/scripts/reconcile-crawler-deploy-gate.sh",
  "utf8",
);
const labelPrScript = readFileSync(".github/scripts/label-pr.sh", "utf8");
const labelPrCsvDiffHelper = ".github/scripts/label_pr_csv_diff.py";
const publishMcpServerWorkflow = readFileSync(
  ".github/workflows/publish-mcp-server.yml",
  "utf8",
);
const deployCodexRunnerWorkflow = readFileSync(
  ".github/workflows/deploy-codex-runner.yml",
  "utf8",
);
const deployCrawlerWorkflow = readFileSync(
  ".github/workflows/deploy-crawler-browser.yml",
  "utf8",
);
const resolveCrawlerDeployRevisionsScript = readFileSync(
  ".github/scripts/resolve-crawler-deploy-revisions.sh",
  "utf8",
);
const crawlerRuntimeContractsWorkflow = readFileSync(
  ".github/workflows/crawler-runtime-contracts.yml",
  "utf8",
);
const crawlerBoards = readFileSync("apps/crawler/data/boards.csv", "utf8");
const crawlerDockerfile = readFileSync("apps/crawler/Dockerfile", "utf8");
const crawlerUvLock = readFileSync("apps/crawler/uv.lock", "utf8");
const crawlerPyproject = readFileSync("apps/crawler/pyproject.toml", "utf8");
const crawlerDeployScript = readFileSync("apps/crawler/deploy.sh", "utf8");
const crawlerMaintenanceScript = readFileSync(
  "scripts/jobseek-maintenance.py",
  "utf8",
);
const deployDataBackupsWorkflow = readFileSync(
  ".github/workflows/deploy-data-backups.yml",
  "utf8",
);
const deployTypesenseHostWorkflow = readFileSync(
  ".github/workflows/deploy-typesense-host.yml",
  "utf8",
);
const deployCodexRunnerHostScript = readFileSync(
  "scripts/deploy-codex-runner-host.sh",
  "utf8",
);
const crawlerScheduledMaintenanceWorkflow = readFileSync(
  ".github/workflows/crawler-scheduled-maintenance.yml",
  "utf8",
);
const syncDataWorkflow = readFileSync(
  ".github/workflows/sync-data.yml",
  "utf8",
);
const crawlerCsvSyncHostScript = readFileSync(
  "scripts/crawler-csv-sync-host.sh",
  "utf8",
);
const refreshCurrencyRatesWorkflow = readFileSync(
  ".github/workflows/refresh-currency-rates.yml",
  "utf8",
);
const crawlerHostHygieneScript = readFileSync(
  "scripts/crawler-host-hygiene.py",
  "utf8",
);
const mainStrictGateRuleset = JSON.parse(
  readFileSync(".github/rulesets/main-strict-gate.json", "utf8"),
);

function parseCsvRecord(record) {
  const fields = [];
  let field = "";
  let quoted = false;
  for (let index = 0; index < record.length; index += 1) {
    const character = record[index];
    if (character === '"') {
      if (quoted && record[index + 1] === '"') {
        field += '"';
        index += 1;
      } else {
        quoted = !quoted;
      }
    } else if (character === "," && !quoted) {
      fields.push(field);
      field = "";
    } else {
      field += character;
    }
  }
  assert.equal(quoted, false, "CSV record has an unterminated quoted field");
  fields.push(field);
  return fields;
}

function parseCsvRecords(contents) {
  const records = contents.trimEnd().split("\n").map(parseCsvRecord);
  const header = records.shift();
  return records.map((fields) => {
    assert.equal(fields.length, header.length);
    return Object.fromEntries(header.map((name, index) => [name, fields[index]]));
  });
}

function runDispatchPrChecks({
  state = "OPEN",
  isDraft = false,
  branch = "add-company/example",
  owner = "colophon-group",
  requestedBranch = branch,
} = {}) {
  const dir = mkdtempSync(join(tmpdir(), "dispatch-pr-checks-"));
  const log = join(dir, "gh.log");
  const gh = join(dir, "gh");
  writeFileSync(
    gh,
    `#!/usr/bin/env bash
set -euo pipefail
if [[ "$1 $2" == "pr view" ]]; then
  printf '%s' "$MOCK_PR_JSON"
  exit 0
fi
printf '%s\\n' "$*" >> "$MOCK_GH_LOG"
`,
  );
  chmodSync(gh, 0o755);
  const env = {
    ...process.env,
    PATH: `${dir}:${process.env.PATH}`,
    GH_TOKEN: "test-token",
    REPO: "colophon-group/jobseek",
    PR: "123",
    MOCK_GH_LOG: log,
    MOCK_PR_JSON: JSON.stringify({
      state,
      isDraft,
      headRefName: branch,
      headRepositoryOwner: { login: owner },
    }),
  };
  if (requestedBranch !== null) env.BRANCH = requestedBranch;
  const result = spawnSync("bash", [".github/scripts/dispatch-pr-checks.sh"], {
    cwd: process.cwd(),
    env,
    encoding: "utf8",
  });
  let calls = "";
  try {
    calls = readFileSync(log, "utf8");
  } catch {
    // A correctly skipped PR does not call `gh workflow run`.
  }
  rmSync(dir, { recursive: true, force: true });
  return { ...result, calls };
}

function runCrawlerDeployGate({
  draft = false,
  files = [],
  holds = [],
  fileApiStatus = 0,
} = {}) {
  const dir = mkdtempSync(join(tmpdir(), "crawler-deploy-gate-"));
  const log = join(dir, "gh.log");
  const gh = join(dir, "gh");
  writeFileSync(
    gh,
    `#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$MOCK_GH_LOG"
if [[ "$1" == "api" ]]; then
  if (( MOCK_FILE_API_STATUS != 0 )); then
    exit "$MOCK_FILE_API_STATUS"
  fi
  printf '%s\\n' "$MOCK_FILES"
  exit 0
fi
if [[ "$1 $2" == "issue list" ]]; then
  printf '%s' "$MOCK_HOLDS"
  exit 0
fi
exit 1
`,
  );
  chmodSync(gh, 0o755);
  const result = spawnSync("bash", [".github/scripts/check-crawler-deploy-gate.sh"], {
    cwd: process.cwd(),
    env: {
      ...process.env,
      PATH: `${dir}:${process.env.PATH}`,
      GH_TOKEN: "test-token",
      REPO: "colophon-group/jobseek",
      PR: "123",
      DRAFT: String(draft),
      MOCK_GH_LOG: log,
      MOCK_FILES: files.join("\n"),
      MOCK_HOLDS: JSON.stringify(holds),
      MOCK_FILE_API_STATUS: String(fileApiStatus),
    },
    encoding: "utf8",
  });
  let calls = "";
  try {
    calls = readFileSync(log, "utf8");
  } catch {
    // Draft checks deliberately make no API calls.
  }
  rmSync(dir, { recursive: true, force: true });
  return { ...result, calls };
}

function runCrawlerDeployReconciler({
  isDraft = false,
  files = ["apps/crawler/src/core/monitor.py"],
  holds = [],
  prs = null,
  statuses = [],
  finalPrOverride = null,
  lateHolds = null,
  pageSize = 25,
  failedListReads = 0,
  incompleteList = false,
} = {}) {
  const dir = mkdtempSync(join(tmpdir(), "crawler-deploy-reconcile-"));
  const log = join(dir, "gh.log");
  const gh = join(dir, "gh");
  writeFileSync(
    gh,
    `#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$MOCK_GH_LOG"
if [[ "$1 $2" == "api graphql" ]]; then
  reads=0
  if [[ -f "$MOCK_LIST_READ_COUNT" ]]; then
    reads=$(cat "$MOCK_LIST_READ_COUNT")
  fi
  reads=$((reads + 1))
  printf '%s' "$reads" > "$MOCK_LIST_READ_COUNT"
  if (( reads <= MOCK_FAILED_LIST_READS )); then
    printf '{"data":'
    printf 'GitHub gateway timeout (HTTP 504)\\n' >&2
    exit 1
  fi
  jq -c --argjson statuses "$MOCK_STATUSES" --argjson size "$MOCK_PAGE_SIZE" \
    --argjson incomplete "$MOCK_INCOMPLETE_LIST" '
    . as $prs |
    ([$statuses[] | select(.context == "Crawler Deploy Gate") | .state | ascii_upcase] | first) as $gate |
    [range(0; ([($prs | length), 1] | max); $size) as $start |
      {data: {repository: {pullRequests: {
        pageInfo: {hasNextPage: ($incomplete or ($start + $size < ($prs | length))),
                   endCursor: ("page-" + ($start | tostring))},
        nodes: ($prs[$start:$start + $size] | map({
          number, isDraft, headRefOid,
          headRepository: {nameWithOwner: (.listedStatusRepo // "colophon-group/jobseek")},
          headRef: {target: {
            oid: (.listedStatusHead // .headRefOid),
            status: {context: {state: (.listedGateState // $gate)}}
          }}
        }))
      }}}}]
  ' <<<"$MOCK_PRS"
  exit 0
fi
if [[ "$1 $2" == "pr view" ]]; then
  views=0
  if [[ -f "$MOCK_PR_VIEW_COUNT" ]]; then
    views=$(cat "$MOCK_PR_VIEW_COUNT")
  fi
  views=$((views + 1))
  printf '%s' "$views" > "$MOCK_PR_VIEW_COUNT"
  if (( views > 1 )) && [[ -n "$MOCK_FINAL_PR_JSON" ]]; then
    printf '%s' "$MOCK_FINAL_PR_JSON"
    exit 0
  fi
  jq -c --argjson number "$3" '
    .[] | select(.number == $number) |
    {state: (.state // "OPEN"), isDraft, headRefOid}
  ' <<<"$MOCK_PRS"
  exit 0
fi
if [[ "$1" == "api" && "$*" == *"/statuses/"* ]]; then
  exit 0
fi
if [[ "$1" == "api" && "$*" == *"/commits/"* && "$*" == *"/status"* ]]; then
  printf '{"statuses":%s}\n' "$MOCK_STATUSES"
  exit 0
fi
if [[ "$1" == "api" ]]; then
  printf '%s\\n' "$MOCK_FILES"
  exit 0
fi
if [[ "$1 $2" == "issue list" ]]; then
  reads=0
  if [[ -f "$MOCK_HOLD_READ_COUNT" ]]; then
    reads=$(cat "$MOCK_HOLD_READ_COUNT")
  fi
  reads=$((reads + 1))
  printf '%s' "$reads" > "$MOCK_HOLD_READ_COUNT"
  if (( reads > 2 )) && [[ -n "$MOCK_LATE_HOLDS" ]]; then
    printf '%s' "$MOCK_LATE_HOLDS"
    exit 0
  fi
  printf '%s' "$MOCK_HOLDS"
  exit 0
fi
exit 1
`,
  );
  chmodSync(gh, 0o755);
  const mockPrs = prs ?? [
    {
      number: 123,
      isDraft,
      headRefOid: "a".repeat(40),
    },
  ];
  const result = spawnSync(
    "bash",
    [".github/scripts/reconcile-crawler-deploy-gate.sh"],
    {
      cwd: process.cwd(),
      env: {
        ...process.env,
        PATH: `${dir}:${process.env.PATH}`,
        GH_TOKEN: "test-token",
        REPO: "colophon-group/jobseek",
        TARGET_URL: "https://example.test/run/1",
        MOCK_GH_LOG: log,
        MOCK_PAGE_SIZE: String(pageSize),
        MOCK_LIST_READ_COUNT: join(dir, "list-reads"),
        MOCK_FAILED_LIST_READS: String(failedListReads),
        MOCK_INCOMPLETE_LIST: String(incompleteList),
        MOCK_PR_VIEW_COUNT: join(dir, "pr-views"),
        MOCK_FINAL_PR_JSON: finalPrOverride ? JSON.stringify(finalPrOverride) : "",
        MOCK_HOLD_READ_COUNT: join(dir, "hold-reads"),
        MOCK_LATE_HOLDS: lateHolds ? JSON.stringify(lateHolds) : "",
        MOCK_PRS: JSON.stringify(mockPrs),
        MOCK_FILES: files.join("\n"),
        MOCK_HOLDS: JSON.stringify(holds),
        MOCK_STATUSES: JSON.stringify(statuses),
      },
      encoding: "utf8",
    },
  );
  let calls = "";
  try {
    calls = readFileSync(log, "utf8");
  } catch {
    // A malformed PR response can fail before a status API call.
  }
  rmSync(dir, { recursive: true, force: true });
  return { ...result, calls };
}

function runDispatchCompanyProductionSync({
  defaultBranch = "main",
  includeDefaultBranch = true,
  targetRevision = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
} = {}) {
  const dir = mkdtempSync(join(tmpdir(), "dispatch-company-sync-"));
  const log = join(dir, "gh.log");
  const gh = join(dir, "gh");
  writeFileSync(
    gh,
    `#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$MOCK_GH_LOG"
if [[ "$1" == "api" ]]; then
  printf '%s\\n' "$MOCK_TARGET_REVISION"
fi
`,
  );
  chmodSync(gh, 0o755);
  const env = {
    ...process.env,
    PATH: `${dir}:${process.env.PATH}`,
    GH_TOKEN: "test-token",
    REPO: "colophon-group/jobseek",
    PR: "123",
    MOCK_GH_LOG: log,
    MOCK_TARGET_REVISION: targetRevision,
  };
  if (includeDefaultBranch) env.DEFAULT_BRANCH = defaultBranch;
  const result = spawnSync(
    "bash",
    [".github/scripts/dispatch-company-production-sync.sh"],
    {
      cwd: process.cwd(),
      env,
      encoding: "utf8",
    },
  );
  const calls = readFileSync(log, "utf8");
  rmSync(dir, { recursive: true, force: true });
  return { ...result, calls };
}

function runEnsureCompanyOgPrewarm({
  defaultBranch = "main",
  includeDefaultBranch = true,
  targetRevision = "cccccccccccccccccccccccccccccccccccccccc",
  prewarmWatchStatus = 0,
  prewarmStatuses = null,
  prewarmListFailures = 0,
} = {}) {
  const dir = mkdtempSync(join(tmpdir(), "ensure-company-og-"));
  const log = join(dir, "gh.log");
  const gh = join(dir, "gh");
  const openssl = join(dir, "openssl");
  writeFileSync(
    gh,
    `#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$MOCK_GH_LOG"
if [[ "$1 $2" == "run list" ]]; then
  count=0
  if [[ -f "$MOCK_GH_LOG.list-count" ]]; then read -r count < "$MOCK_GH_LOG.list-count"; fi
  count=$((count + 1))
  printf '%s\\n' "$count" > "$MOCK_GH_LOG.list-count"
  if [[ "$count" -le "$MOCK_PREWARM_LIST_FAILURES" ]]; then exit 1; fi
  printf '4242\\n'
elif [[ "$1" == "api" ]]; then
  count=0
  if [[ -f "$MOCK_GH_LOG.status-count" ]]; then read -r count < "$MOCK_GH_LOG.status-count"; fi
  count=$((count + 1))
  printf '%s\\n' "$count" > "$MOCK_GH_LOG.status-count"
  outcome=$(printf '%s' "$MOCK_PREWARM_STATUSES" | cut -d, -f "$count")
  case "$outcome" in
    api-error) exit 1 ;;
    queued|in_progress) printf '%s\\t\\n' "$outcome" ;;
    *) printf 'completed\\t%s\\n' "$outcome" ;;
  esac
fi
`,
  );
  chmodSync(gh, 0o755);
  writeFileSync(
    openssl,
    "#!/usr/bin/env bash\nprintf '%s\\n' bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n",
  );
  chmodSync(openssl, 0o755);
  writeFileSync(join(dir, "sleep"), "#!/usr/bin/env bash\nexit 0\n");
  chmodSync(join(dir, "sleep"), 0o755);
  const env = {
    ...process.env,
    PATH: `${dir}:${process.env.PATH}`,
    GH_TOKEN: "test-token",
    REPO: "colophon-group/jobseek",
    TARGET_REVISION: targetRevision,
    MOCK_GH_LOG: log,
    MOCK_PREWARM_STATUSES: (
      prewarmStatuses ?? [prewarmWatchStatus === 0 ? "success" : "failure"]
    ).join(","),
    MOCK_PREWARM_LIST_FAILURES: String(prewarmListFailures),
  };
  if (includeDefaultBranch) env.DEFAULT_BRANCH = defaultBranch;
  const result = spawnSync(
    "bash",
    [".github/scripts/ensure-company-og-prewarm.sh"],
    { cwd: process.cwd(), env, encoding: "utf8", timeout: 10_000 },
  );
  const calls = readFileSync(log, "utf8");
  rmSync(dir, { recursive: true, force: true });
  return { ...result, calls };
}

function runClassifyPrPaths({
  files = [],
  baseRef = "main",
  fileApiStatus = 0,
} = {}) {
  const dir = mkdtempSync(join(tmpdir(), "classify-pr-paths-"));
  const output = join(dir, "github-output");
  const gh = join(dir, "gh");
  writeFileSync(
    gh,
    `#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == *"/files"* ]]; then
  if (( MOCK_FILE_API_STATUS != 0 )); then
    exit "$MOCK_FILE_API_STATUS"
  fi
  jq -r "$5" <<<"$MOCK_FILES_JSON"
else
  printf '%s\\n' "$MOCK_BASE_REF"
fi
`,
  );
  chmodSync(gh, 0o755);
  const result = spawnSync("bash", [".github/scripts/classify-pr-paths.sh"], {
    cwd: process.cwd(),
    env: {
      ...process.env,
      PATH: `${dir}:${process.env.PATH}`,
      GH_TOKEN: "test-token",
      REPO: "colophon-group/jobseek",
      PR: "123",
      GITHUB_OUTPUT: output,
      MOCK_FILES_JSON: JSON.stringify(
        files.map((file) =>
          typeof file === "string" ? { filename: file } : file,
        ),
      ),
      MOCK_FILE_API_STATUS: String(fileApiStatus),
      MOCK_BASE_REF: baseRef,
    },
    encoding: "utf8",
  });
  let outputs = "";
  try {
    outputs = readFileSync(output, "utf8");
  } catch {
    // Failed classifications may stop before writing outputs.
  }
  rmSync(dir, { recursive: true, force: true });
  return { ...result, outputs };
}

function runCompanyPrLabeler(diff, options = {}) {
  const dir = mkdtempSync(join(tmpdir(), "label-company-pr-"));
  const output = join(dir, "github-output");
  const log = join(dir, "gh.log");
  const gh = join(dir, "gh");
  writeFileSync(
    gh,
    `#!/usr/bin/env bash
set -euo pipefail
if [[ "$1 $2" == "pr view" && "$*" == *"headRefName"* ]]; then
  printf '%s\n' "$MOCK_BRANCH"
elif [[ "$1 $2" == "pr view" && "$*" == *"labels"* ]]; then
  printf '%s\n' 'review-code'
elif [[ "$1 $2" == "pr diff" && "$*" == *"--name-only"* ]]; then
  printf '%s\n' "$MOCK_FILES"
elif [[ "$1 $2" == "pr diff" ]]; then
  printf '%s' "$MOCK_DIFF"
elif [[ "$1" == "api" && "$*" == *"/comments"* ]]; then
  printf '%s\n' "$MOCK_STATS"
elif [[ "$1" == "api" && "$*" == *"/contents/"* ]]; then
  if [[ "$*" == *"companies.csv"* ]]; then
    printf '%s' "$MOCK_COMPANIES"
  else
    printf '%s' "$MOCK_BOARDS"
  fi
elif [[ "$1 $2" == "label create" ]]; then
  exit 0
elif [[ "$1 $2" == "pr edit" ]]; then
  printf '%s\n' "$*" >> "$MOCK_GH_LOG"
else
  printf 'unexpected gh call: %s\n' "$*" >&2
  exit 2
fi
`,
  );
  chmodSync(gh, 0o755);
  const result = spawnSync("bash", [".github/scripts/label-pr.sh"], {
    cwd: process.cwd(),
    env: {
      ...process.env,
      PATH: `${dir}:${process.env.PATH}`,
      GH_TOKEN: "test-token",
      REPO: "colophon-group/jobseek",
      PR: "123",
      GITHUB_OUTPUT: output,
      MOCK_DIFF: diff,
      MOCK_GH_LOG: log,
      MOCK_BRANCH: options.branch ?? "add-company/example",
      MOCK_COMPANIES: options.companies ?? "slug,name,website,logo_url,icon_url\nexample,Example,https://example.com,https://cdn.example/logo,https://cdn.example/icon\nnew-company,New Company,https://new.example,https://cdn.example/logo,https://cdn.example/icon\n",
      MOCK_BOARDS: options.boards ?? "company_slug,board_slug,board_url,monitor_type\nexample,careers,https://example.com/jobs,greenhouse\nnew-company,careers,https://new.example/jobs,comeet\n",
      MOCK_FILES: (options.files ?? [
        "apps/crawler/tests/lightpanda/fixtures/census.json",
        "apps/crawler/data/boards.csv",
        "apps/crawler/data/companies.csv",
        "apps/crawler/data/company_descriptions.csv",
      ]).join("\n"),
      MOCK_STATS: options.stats ?? '<!-- crawl-stats {"jobs": 10, "monitor_time": 1.0} -->',
    },
    encoding: "utf8",
  });
  let outputs = "";
  let calls = "";
  try {
    outputs = readFileSync(output, "utf8");
  } catch {
    // A failed classifier may stop before publishing outputs.
  }
  try {
    calls = readFileSync(log, "utf8");
  } catch {
    // No label mutations means the mock call log is absent.
  }
  rmSync(dir, { recursive: true, force: true });
  return { ...result, outputs, calls };
}

function setupUvBlocks(workflowSource) {
  return [
    ...workflowSource.matchAll(
      /- uses: astral-sh\/setup-uv@[^\n]+[\s\S]*?(?=\n      - |\n  [a-zA-Z0-9_-]+:|\n$)/g,
    ),
  ].map((match) => match[0]);
}

function jobBlock(jobId) {
  const match = workflow.match(
    new RegExp(`\\n  ${jobId}:\\n[\\s\\S]*?(?=\\n  [a-zA-Z0-9_-]+:\\n|\\n$)`),
  );
  assert.ok(match, `missing workflow job ${jobId}`);
  return match[0];
}

function workflowJobBlock(workflowSource, jobId) {
  const match = workflowSource.match(
    new RegExp(`\\n  ${jobId}:\\n[\\s\\S]*?(?=\\n  [a-zA-Z0-9_-]+:\\n|\\n$)`),
  );
  assert.ok(match, `missing workflow job ${jobId}`);
  return match[0];
}

function durationSeconds(value) {
  const match = value.match(/^(\d+)([smh])$/);
  assert.ok(match, `unsupported duration ${value}`);
  const unitSeconds = { s: 1, m: 60, h: 3600 };
  return Number(match[1]) * unitSeconds[match[2]];
}

test("CI change detection uses the pinned paths-filter action", () => {
  assert.match(
    workflow,
    /uses: dorny\/paths-filter@ceb8a2b8f2d89434be7ff52d3de7ec3738c5cc9d # v4\.0\.3/,
  );
  assert.match(workflow, /predicate-quantifier: every/);
  assert.match(workflow, /code:\n(?:              - .+\n)+/);
  assert.match(workflow, /crawler_code:\n(?:              - .+\n)+/);
  assert.match(workflow, /boards_csv:\n              - 'apps\/crawler\/data\/boards\.csv'/);
});

test("CI change detection preserves the existing non-code exclusions", () => {
  for (const pattern of [
    "'!**/*.md'",
    "'!docs/**'",
    "'!.github/dependabot.yml'",
    "'!.github/dependabot.yaml'",
    "'!.github/ISSUE_TEMPLATE/**'",
    "'!.github/DISCUSSION_TEMPLATE/**'",
    "'!apps/crawler/data/**'",
    "'!apps/crawler/traces/**'",
    "'!apps/crawler/tests/lightpanda/fixtures/census.json'",
    "'!apps/crawler/VERSION'",
  ]) {
    assert.ok(workflow.includes(pattern), `missing filter pattern ${pattern}`);
  }
});

test("every CI run validates the registry CSVs with both validators", () => {
  const dataValidationJob = jobBlock("data-validation");
  // No selector: a pull request that changes only registry data must run it too.
  assert.doesNotMatch(dataValidationJob, /\n    (?:if|needs):/);
  assert.match(dataValidationJob, /\n      - run: python scripts\/validate_data_csv\.py\n/);
  assert.match(
    dataValidationJob,
    /\n        run: uv run --frozen pytest -q tests\/test_inspect\.py::test_real_csvs_validate\n/,
  );
  assert.match(jobBlock("required-ci"), /\n          requireSuccess\("data-validation"\);\n/);
});

test("CI no longer shells out to custom diff classification", () => {
  assert.equal(workflow.includes("scripts/ci-classify-changes.mjs"), false);
  assert.equal(workflow.includes("gh api --paginate"), false);
  assert.equal(workflow.includes("git diff --name-only"), false);
  assert.equal(workflow.includes("git diff-tree"), false);
});

test("manual CI dispatch can classify a PR without full code checks", () => {
  const changesJob = jobBlock("changes");
  assert.match(workflow, /workflow_dispatch:\n    inputs:\n      pr:/);
  assert.match(changesJob, /id: manual-default/);
  assert.match(changesJob, /id: manual-pr/);
  assert.match(changesJob, /\.github\/scripts\/classify-pr-paths\.sh/);
  assert.match(
    classifyPrPathsScript,
    /gh api --paginate "repos\/\$REPO\/pulls\/\$PR\/files" --jq '\.\[\] \| \.filename, \(\.previous_filename \/\/ empty\)'/,
  );
  assert.match(classifyPrPathsScript, /emit "code" "\$code"/);
  assert.match(classifyPrPathsScript, /emit "crawler_code" "\$crawler_code"/);
  assert.match(classifyPrPathsScript, /emit "feed_reader" "\$feed_reader"/);
  assert.match(classifyPrPathsScript, /emit "boards_csv" "\$boards_csv"/);
  assert.match(classifyPrPathsScript, /emit "codeql" "\$code"/);
});

test("feed reader changes select the bounded PostgreSQL 16 proof", () => {
  const selected = runClassifyPrPaths({
    files: ["deploy/networking/justup-feed-readonly-role.py"],
  });
  const unrelated = runClassifyPrPaths({
    files: ["apps/crawler/src/core/monitor.py"],
  });
  assert.equal(selected.status, 0, selected.stderr);
  assert.equal(unrelated.status, 0, unrelated.stderr);
  assert.match(selected.outputs, /^feed_reader=true$/m);
  assert.match(unrelated.outputs, /^feed_reader=false$/m);
  const job = jobBlock("test-feed-reader-pg16");
  assert.match(job, /needs\.changes\.outputs\.feed_reader == 'true'/);
  assert.match(job, /postgresql-16/);
  assert.match(job, /test_justup_feed_role_postgres\.py/);
  assert.match(jobBlock("required-ci"), /requireSuccess\("test-feed-reader-pg16", feedReader\)/);
});

test("manual PR classification exports the validated PR base context", () => {
  const result = runClassifyPrPaths({
    files: ["apps/crawler/src/core/monitor.py", "apps/crawler/data/boards.csv"],
    baseRef: "main",
  });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.outputs, /^code=true$/m);
  assert.match(result.outputs, /^crawler_code=true$/m);
  assert.match(result.outputs, /^boards_csv=true$/m);
  assert.match(result.outputs, /^is_pr=true$/m);
  assert.match(result.outputs, /^base_ref=main$/m);
});

test("company census fixture remains on the data-only CI path", () => {
  const result = runClassifyPrPaths({
    files: [
      "apps/crawler/data/boards.csv",
      "apps/crawler/tests/lightpanda/fixtures/census.json",
    ],
    baseRef: "main",
  });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.outputs, /^code=false$/m);
  assert.match(result.outputs, /^crawler_code=false$/m);
  assert.match(result.outputs, /^boards_csv=true$/m);
  assert.match(result.outputs, /^codeql=false$/m);
});

test("manual PR classification fails closed on files API failure or empty results", () => {
  const failed = runClassifyPrPaths({ fileApiStatus: 22 });
  assert.notEqual(failed.status, 0);
  assert.match(failed.stderr, /Failed to list changed files for PR #123/);
  assert.equal(failed.outputs, "");

  const empty = runClassifyPrPaths({ files: [] });
  assert.notEqual(empty.status, 0);
  assert.match(empty.stderr, /PR #123 has no changed files/);
  assert.equal(empty.outputs, "");
});

test("runtime contract module and v1 retain full code and crawler CI", () => {
  for (const file of [
    "apps/crawler/contracts/go.mod",
    "apps/crawler/contracts/go.sum",
    "apps/crawler/contracts/v1/runtime.proto",
  ]) {
    const result = runClassifyPrPaths({ files: [file], baseRef: "main" });
    assert.equal(result.status, 0, `${file}: ${result.stderr}`);
    assert.match(result.outputs, /^code=true$/m, file);
    assert.match(result.outputs, /^crawler_code=true$/m, file);
    assert.match(result.outputs, /^codeql=true$/m, file);
  }
  assert.match(
    workflow,
    /crawler_code:\n\s+- 'apps\/crawler\/\*\*'/,
  );
  assert.doesNotMatch(
    workflow,
    /crawler_code:[\s\S]*?!apps\/crawler\/contracts\/v1\/\*\*/,
  );
});

test("runtime taxonomies and contract derivation require crawler version gates", () => {
  for (const file of [
    "apps/crawler/data/industries.csv",
    "apps/crawler/data/occupations.csv",
    "apps/crawler/data/seniority.csv",
    "apps/crawler/data/technologies.csv",
    "scripts/derive-crawler-runtime-contract.mjs",
    "scripts/verify-crawler-release-bridge.py",
  ]) {
    const result = runClassifyPrPaths({ files: [file], baseRef: "main" });
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.outputs, /^code=true$/m, file);
    assert.match(result.outputs, /^crawler_code=true$/m, file);
  }
  assert.match(
    workflow,
    /crawler_runtime_boundary:\n\s+- '\{apps\/crawler\/data\/\{industries,occupations,seniority,technologies\}\.csv,scripts\/\{derive-crawler-runtime-contract\.mjs,verify-crawler-release-bridge\.py\}\}'/,
  );
  assert.match(workflow, /id: filter-combined[\s\S]*CRAWLER_RUNTIME_BOUNDARY/);
});

test("CSV sync host script changes select the installed image but no version bump", () => {
  const result = runClassifyPrPaths({
    files: ["scripts/crawler-csv-sync-host.sh"],
    baseRef: "main",
  });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.outputs, /^code=true$/m);
  assert.match(result.outputs, /^crawler_code=false$/m);
  assert.match(result.outputs, /^crawler_image=true$/m);
  assert.match(
    workflow,
    /crawler_host_scripts:\n\s+- 'scripts\/crawler-csv-sync-host\.sh'/,
  );
  const crawlerImageJob = jobBlock("crawler-image");
  assert.match(
    crawlerImageJob,
    /name: Prove board-disable check callers against the installed image\n[\s\S]*?JOBSEEK_TEST_CRAWLER_IMAGE: jobseek-crawler-slim-ci:pr\n[\s\S]*?JOBSEEK_TEST_POSTGRES_CONTAINER: \$\{\{ job\.services\.postgres\.id \}\}\n\s+run: python3 apps\/crawler\/scripts\/verify-board-disable-check-image\.py/,
  );
});

test("CI combines path filters into the code, crawler and image selectors", () => {
  const step = jobBlock("changes").match(
    /id: filter-combined\n[\s\S]*?\n        run: \|\n((?: {10}.*(?:\n|$)|\n)+)/,
  );
  assert.ok(step, "missing filter-combined script");
  const script = step[1].replace(/^ {10}/gm, "");
  const select = (inputs) => {
    const dir = mkdtempSync(join(tmpdir(), "filter-combined-"));
    const output = join(dir, "github-output");
    const result = spawnSync("bash", ["-c", script], {
      env: {
        PATH: process.env.PATH,
        GITHUB_OUTPUT: output,
        CODE: "false",
        CRAWLER_CODE: "false",
        CRAWLER_RUNTIME_BOUNDARY: "false",
        CRAWLER_HOST_SCRIPTS: "false",
        ...inputs,
      },
      encoding: "utf8",
    });
    assert.equal(result.status, 0, result.stderr);
    const outputs = readFileSync(output, "utf8").trim().split("\n");
    rmSync(dir, { recursive: true, force: true });
    return outputs;
  };

  assert.deepEqual(select({}), [
    "code=false",
    "crawler_code=false",
    "crawler_image=false",
  ]);
  assert.deepEqual(select({ CODE: "true", CRAWLER_HOST_SCRIPTS: "true" }), [
    "code=true",
    "crawler_code=false",
    "crawler_image=true",
  ]);
  for (const input of ["CRAWLER_CODE", "CRAWLER_RUNTIME_BOUNDARY"]) {
    assert.deepEqual(select({ CODE: "true", [input]: "true" }), [
      "code=true",
      "crawler_code=true",
      "crawler_image=true",
    ]);
  }
});

test("PR-context CI gates distinguish pull requests from dispatched PRs", () => {
  const changesJob = jobBlock("changes");
  const crawlerImageJob = jobBlock("crawler-image");
  const versionJob = jobBlock("version-check");
  const probeJob = jobBlock("probe-new-boards");
  const requiredCiJob = jobBlock("required-ci");

  assert.match(changesJob, /echo "is_pr=false"/);
  assert.match(changesJob, /id: manual-pr[\s\S]*classify-pr-paths\.sh/);
  assert.match(changesJob, /id: pull-request[\s\S]*echo "is_pr=true"/);
  assert.match(changesJob, /echo "base_ref=\$BASE_REF"/);
  assert.match(
    crawlerImageJob,
    /if: github\.event_name == 'pull_request' && needs\.changes\.outputs\.is_pr == 'true' && needs\.changes\.outputs\.crawler_image == 'true'/,
  );
  assert.match(crawlerImageJob, /docker\/setup-buildx-action@f87e5991a6d7451dcb8d9637bfbc97413f497069/);
  assert.match(crawlerImageJob, /docker\/build-push-action@c3c9e263c25d99ce0380d002d59b67737d91b0dc/);
  assert.match(crawlerImageJob, /context: apps\/crawler/);
  assert.match(crawlerImageJob, /name: Build offline crawler tools image[\s\S]*target: tools/);
  assert.match(crawlerImageJob, /platforms: linux\/amd64/);
  assert.match(crawlerImageJob, /name: Test installed sync data-root contract/);
  assert.match(crawlerImageJob, /target=\/app\/data,readonly/);
  assert.match(crawlerImageJob, /--workdir \/tmp/);
  assert.match(crawlerImageJob, /sync\._load_companies/);
  assert.match(crawlerImageJob, /sync\._load_boards/);
  assert.match(crawlerImageJob, /sync\._load_occupation_domains/);
  assert.match(crawlerImageJob, /sync\._load_occupations/);
  assert.match(crawlerImageJob, /sync\._load_seniority/);
  assert.match(crawlerImageJob, /sync\._load_industries/);
  assert.match(crawlerImageJob, /sync\._load_company_descriptions/);
  assert.match(crawlerImageJob, /sync\._load_technologies/);
  assert.match(crawlerImageJob, /occupation_resolve\.match_occupation/);
  assert.match(crawlerImageJob, /seniority_resolve\._load_seniority_slugs/);
  assert.match(crawlerImageJob, /technology_resolve\.match_technologies/);
  assert.match(crawlerImageJob, /company\.match_industry/);
  assert.doesNotMatch(crawlerImageJob, /mv \/app\/data/);
  assert.match(crawlerImageJob, /--entrypoint \/app\/\.venv\/bin\/crawler/);
  assert.match(
    crawlerImageJob,
    /installed crawler sync requires \/app\/data to be a separate read-only mount/,
  );
  assert.doesNotMatch(crawlerImageJob, /target: full/);
  assert.match(crawlerImageJob, /push: false/);
  assert.match(versionJob, /if: needs\.changes\.outputs\.is_pr == 'true'/);
  assert.match(versionJob, /gh api "repos\/\$GITHUB_REPOSITORY\/pulls\/\$PR_NUMBER"/);
  assert.match(versionJob, /scripts\/check-crawler-version\.mjs/);
  assert.match(versionJob, /\.user\.login/);
  assert.match(probeJob, /if: needs\.changes\.outputs\.is_pr == 'true'/);
  assert.match(probeJob, /BASE_REF: \$\{\{ needs\.changes\.outputs\.base_ref \}\}/);
  assert.match(requiredCiJob, /const isPr = needs\.changes\?\.outputs\?\.is_pr === "true"/);
  assert.match(
    requiredCiJob,
    /requireSuccess\("crawler-image", eventName === "pull_request" && isPr && crawlerImage\)/,
  );
  assert.match(requiredCiJob, /requireSuccess\("version-check", isPr && crawlerCode\)/);
  assert.match(requiredCiJob, /requireSuccess\("probe-new-boards", isPr && boardsCsv\)/);
  assert.doesNotMatch(versionJob, /github\.event_name == 'pull_request'/);
  assert.doesNotMatch(probeJob, /github\.event_name == 'pull_request'/);
});

test("Go Lightpanda B0 supervisor quality gate is protected", () => {
  const goSupervisorJob = jobBlock("test-go-b0-supervisor");
  const requiredCiJob = jobBlock("required-ci");

  assert.match(
    goSupervisorJob,
    /go test \.\/\.\.\.[\s\S]*go test -race \.\/\.\.\.[\s\S]*go vet \.\/\.\.\.[\s\S]*go mod tidy -diff[\s\S]*gofmt -l/,
  );
  assert.match(requiredCiJob, /needs:[\s\S]*- test-go-b0-supervisor/);
  assert.match(
    requiredCiJob,
    /requireSuccess\("test-go-b0-supervisor", crawlerCode\)/,
  );
});

test("native ordinary queue lane compares migrations with the base branch on every PR run", () => {
  const ordinaryJob = jobBlock("test-go-ordinary");
  const step = ordinaryJob.slice(ordinaryJob.indexOf("Verify deployed migrations are unchanged"));
  assert.match(step, /if: matrix\.lane == 'queue' && needs\.changes\.outputs\.is_pr == 'true'\n/);
  assert.match(step, /BASE_REF: \$\{\{ needs\.changes\.outputs\.base_ref \}\}/);
  assert.match(step, /JOBSEEK_BASE_LOCAL_MIGRATIONS="\$base" go test .*TestLocalMigrationChainKeepsBaseRevisions/);
  assert.doesNotMatch(step.slice(0, step.indexOf("- name:", 10)), /github\.event\.pull_request/);
});

test("Native B0 executor requires real PostgreSQL and Linux contracts", () => {
  const executorJob = jobBlock("test-go-b0-executor");
  const requiredCiJob = jobBlock("required-ci");
  assert.match(executorJob, /postgres:17-alpine@sha256:[0-9a-f]{64}/);
  assert.match(executorJob, /JOBSEEK_B0_EXECUTOR_TEST_DATABASE_URL:.*jobseek_b0_executor_test/);
  assert.match(executorJob, /redis:8-alpine@sha256:[0-9a-f]{64}/);
  assert.match(executorJob, /6384:6379/);
  assert.match(executorJob, /JOBSEEK_B0_EXECUTOR_TEST_REDIS_URL: redis:\/\/127\.0\.0\.1:6384\/15/);
  assert.match(executorJob, /go test -race -tags integration -run '\^TestPrivateRedisAuthorityExpiryAndConservation\$'/);
  assert.match(executorJob, /JOBSEEK_B0_EXECUTOR_TEST_REDIS_URL="\$JOBSEEK_B0_EXECUTOR_TEST_REDIS_URL"/);
  assert.match(executorJob, /go run \. --migrate-local/);
  assert.match(executorJob, /go test -race \.\/\.\.\./);
  assert.match(executorJob, /go test -c -tags integration/);
  assert.match(executorJob, /TestInstalledNativeExecutorStartupBudgetHealthAndRecovery/);
  assert.match(executorJob, /install -d -m 0700 -o 10001 -g 10001 \/run\/jobseek-lightpanda-executor/);
  assert.match(requiredCiJob, /needs:[\s\S]*- test-go-b0-executor/);
  assert.match(requiredCiJob, /requireSuccess\("test-go-b0-executor", crawlerCode\)/);
  assert.match(crawlerDockerfile, /COPY --from=go-b0-executor-build .*\/usr\/local\/bin\/go-lightpanda-b0-executor/);
});

test("crawler image job validates native execution and offline package separately", () => {
  const imageJob = jobBlock("crawler-image");
  assert.match(imageJob, /Verify exact PR merge provenance/);
  assert.match(imageJob, /Guard exact offline image build context/);
  assert.match(imageJob, /Build offline crawler tools image/);
  assert.match(imageJob, /target: tools/);
  assert.match(imageJob, /JOBSEEK_ORDINARY_QUEUE_REQUIRE_POSTGRES: "1"/);
  assert.match(imageJob, /JOBSEEK_ORDINARY_QUEUE_REQUIRE_REDIS: "1"/);
  assert.match(imageJob, /Prove installed native ordinary executable/);
  assert.match(imageJob, /verify-build-info-release\.py/);
  assert.doesNotMatch(imageJob, /target: full|target: slim|crawler-sampler-container-smoke/);
  assert.match(crawlerDockerfile, /AS tools/);
  assert.match(crawlerDockerfile, /offline-tools="v1"/);
  assert.doesNotMatch(crawlerDockerfile, /AS slim|AS full|AS benchmark-browser|playwright install|with-xvfb/);
});

test("workflow-security runs repository script tests", () => {
  assert.match(workflow, /name: Test observability rollback retention/);
  assert.match(
    workflow,
    /python3 deploy\/observability\/test_prune_rollbacks\.py/,
  );
  assert.match(workflow, /node --test/);
  assert.match(workflow, /scripts\/ci-workflow\.test\.mjs/);
  assert.match(workflow, /scripts\/crawler-version\.test\.mjs/);
  assert.match(workflow, /scripts\/crawler-host-hygiene\.test\.mjs/);
  assert.match(workflow, /scripts\/docs-index\.test\.mjs/);
  assert.match(workflow, /scripts\/dealroom-company-requests\.test\.mjs/);
});

test("crawler deploys derive immutable versions for unchanged releases", () => {
  assert.match(deployCrawlerWorkflow, /'!apps\/crawler\/ws-package\/\*\*'/);
  assert.match(
    deployCrawlerWorkflow,
    /'!apps\/crawler\/tests\/lightpanda\/fixtures\/census\.json'/,
  );
  assert.match(deployCrawlerWorkflow, /^  workflow_dispatch:\s*$/m);
  assert.match(
    deployCrawlerWorkflow,
    /'\.github\/workflows\/deploy-crawler-browser\.yml'/,
  );
  assert.match(
    deployCrawlerWorkflow,
    /'\.github\/scripts\/resolve-crawler-deploy-revisions\.sh'/,
  );
  assert.match(deployCrawlerWorkflow, /fetch-depth: 0/);
  assert.match(
    deployCrawlerWorkflow,
    /BASE_SHA: \$\{\{ needs\.preflight\.outputs\.previous_revision \}\}[\s\S]*MANUAL_REDEPLOY: \$\{\{ needs\.preflight\.outputs\.manual_redeploy \}\}[\s\S]*case "\$MANUAL_REDEPLOY"[\s\S]*true\) redeploy_args\+=\(--manual-redeploy\)[\s\S]*scripts\/derive-crawler-build-version\.mjs[\s\S]*--base "\$BASE_SHA"[\s\S]*--write-version apps\/crawler\/VERSION[\s\S]*--github-output "\$GITHUB_OUTPUT"[\s\S]*"\$\{redeploy_args\[@\]\}"/,
  );
  assert.match(
    deployCrawlerWorkflow,
    /jobseek-crawler:\$\{\{ steps\.version\.outputs\.image_tag \}\}/,
  );
  assert.match(
    deployCrawlerWorkflow,
    /CRAWLER_IMAGE_TAG: \$\{\{ needs\.build\.outputs\.image_tag \}\}/,
  );
  assert.doesNotMatch(
    deployCrawlerWorkflow,
    /steps\.version\.outputs\.version/,
  );
});

test("crawler manual deploys attest exact main and derive a rollback parent", () => {
  assert.match(
    deployCrawlerWorkflow,
    /preflight:[\s\S]*persist-credentials: false[\s\S]*EVENT_BEFORE: \$\{\{ github\.event\.before \}\}[\s\S]*EVENT_NAME: \$\{\{ github\.event_name \}\}[\s\S]*resolve-crawler-deploy-revisions\.sh/,
  );
  assert.match(
    resolveCrawlerDeployRevisionsScript,
    /test "\$GITHUB_REF" = "refs\/heads\/\$DEFAULT_BRANCH"[\s\S]*git fetch --no-tags origin[\s\S]*test "\$\(git rev-parse --verify "origin\/\$\{DEFAULT_BRANCH\}\^\{commit\}"\)" = "\$GITHUB_SHA"/,
  );
  assert.match(
    resolveCrawlerDeployRevisionsScript,
    /workflow_dispatch\)[\s\S]*git rev-parse --verify "\$\{GITHUB_SHA\}\^"/,
  );
  assert.match(
    resolveCrawlerDeployRevisionsScript,
    /git merge-base --is-ancestor "\$previous_revision" "\$GITHUB_SHA"[\s\S]*previous_revision=%s/,
  );

  const dir = mkdtempSync(join(tmpdir(), "crawler-deploy-revisions-"));
  const source = join(dir, "source");
  const checkout = join(dir, "checkout");
  const output = join(dir, "github-output");
  const script = join(
    process.cwd(),
    ".github/scripts/resolve-crawler-deploy-revisions.sh",
  );
  const git = (cwd, args) => {
    const result = spawnSync("git", args, { cwd, encoding: "utf8" });
    assert.equal(result.status, 0, `${args.join(" ")}\n${result.stderr}`);
    return result.stdout.trim();
  };
  const resolve = ({
    eventName,
    eventBefore = "",
    ref = "refs/heads/main",
    sha,
  }) => {
    writeFileSync(output, "");
    return spawnSync("bash", [script], {
      cwd: checkout,
      encoding: "utf8",
      env: {
        ...process.env,
        DEFAULT_BRANCH: "main",
        EVENT_BEFORE: eventBefore,
        EVENT_NAME: eventName,
        GITHUB_OUTPUT: output,
        GITHUB_REF: ref,
        GITHUB_SHA: sha,
      },
    });
  };

  try {
    mkdirSync(source, { recursive: true });
    git(source, ["init", "--initial-branch", "main"]);
    git(source, ["config", "user.email", "ci@example.invalid"]);
    git(source, ["config", "user.name", "CI Test"]);
    writeFileSync(join(source, "release.txt"), "one\n");
    git(source, ["add", "."]);
    git(source, ["commit", "-m", "initial"]);
    const before = git(source, ["rev-parse", "HEAD"]);
    writeFileSync(join(source, "release.txt"), "two\n");
    git(source, ["add", "."]);
    git(source, ["commit", "-m", "release"]);
    const target = git(source, ["rev-parse", "HEAD"]);
    git(dir, ["clone", `file://${source}`, checkout]);

    let result = resolve({
      eventName: "push",
      eventBefore: before,
      sha: target,
    });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(
      readFileSync(output, "utf8"),
      `previous_revision=${before}\nmanual_redeploy=false\n`,
    );

    result = resolve({ eventName: "workflow_dispatch", sha: target });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(
      readFileSync(output, "utf8"),
      `previous_revision=${before}\nmanual_redeploy=true\n`,
    );

    result = resolve({
      eventName: "workflow_dispatch",
      ref: "refs/heads/not-main",
      sha: target,
    });
    assert.notEqual(result.status, 0);

    result = resolve({
      eventName: "push",
      eventBefore: "0000000000000000000000000000000000000000",
      sha: target,
    });
    assert.notEqual(result.status, 0);

    writeFileSync(join(source, "release.txt"), "three\n");
    git(source, ["add", "."]);
    git(source, ["commit", "-m", "main advanced"]);
    result = resolve({ eventName: "workflow_dispatch", sha: target });
    assert.notEqual(result.status, 0);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("crawler deployment includes active runtime v1", () => {
  assert.match(
    deployCrawlerWorkflow,
    /- 'apps\/crawler\/\*\*'/,
  );
  assert.doesNotMatch(
    deployCrawlerWorkflow,
    /!apps\/crawler\/contracts\/v1\/\*\*/,
  );
  assert.doesNotMatch(
    deployCrawlerWorkflow,
    /!apps\/crawler\/contracts\/v2\/\*\*/,
  );
  assert.doesNotMatch(deployCrawlerWorkflow, /#8046/);
});

test("runtime contract module manifests trigger all contract consumers", () => {
  for (const file of ["go.mod", "go.sum"]) {
    const escaped = file.replace(".", "\\.");
    assert.match(
      crawlerRuntimeContractsWorkflow,
      new RegExp(`apps/crawler/contracts/${escaped}`),
    );
    assert.match(
      deployCrawlerWorkflow,
      /- 'apps\/crawler\/\*\*'/,
      file,
    );
  }
});

test("runtime v1 is present in both crawler packaging boundaries", () => {
  assert.match(crawlerDockerfile, /^COPY src\/ src\/$/m);
  assert.match(crawlerDockerfile, /^COPY data\/ data\/$/m);
  assert.match(
    crawlerDockerfile,
    /^COPY contracts\/v1\/python\/ contracts\/v1\/python\/$/m,
  );
  assert.match(
    crawlerDockerfile,
    /^COPY contracts\/v1\/privacy_registry\.json contracts\/v1\/privacy_registry\.json$/m,
  );
  assert.match(
    crawlerPyproject,
    /\[tool\.hatch\.build\.targets\.wheel\]\npackages = \["src", "contracts\/v1\/python\/jobseek_runtime_v1"\]/,
  );
  assert.match(
    crawlerPyproject,
    /"contracts\/v1\/privacy_registry\.json" = "jobseek_runtime_v1\/privacy_registry\.json"/,
  );
});

test("web build jobs use one deterministic secretless environment", () => {
  for (const jobId of ["test-web-isr", "web-smoke"]) {
    const job = jobBlock(jobId);
    assert.match(job, /uses: \.\/\.github\/actions\/setup-web-build-env/);
    assert.doesNotMatch(job, /environment: Production/);
    assert.doesNotMatch(job, /secrets\./);
  }

  for (const variable of [
    "DATABASE_URL",
    "DATABASE_URL_UNPOOLED",
    "TYPESENSE_HOST",
    "TYPESENSE_PORT",
    "TYPESENSE_PROTOCOL",
  ]) {
    assert.match(webBuildEnvAction, new RegExp(`echo '${variable}='`));
  }
  assert.match(webBuildEnvAction, /BETTER_AUTH_URL=\$APP_URL/);
  assert.match(webBuildEnvAction, /COMPANY_OG_PRERENDER_TOP_N=0/);
  assert.doesNotMatch(webBuildEnvAction, /secrets\./);
  assert.doesNotMatch(webBuildEnvAction, /postgres(?:ql)?:\/\//);
});

test("Codex deploy transport outlives the runner lock wait", () => {
  const workflowLockTimeout = deployCodexRunnerWorkflow.match(
    /^  JOBSEEK_CODEX_DEPLOY_LOCK_TIMEOUT_S: "(\d+)"$/m,
  );
  const hostLockTimeout = deployCodexRunnerHostScript.match(
    /LOCK_TIMEOUT_S="\$\{JOBSEEK_CODEX_DEPLOY_LOCK_TIMEOUT_S:-(\d+)\}"/,
  );
  const commandTimeout = deployCodexRunnerWorkflow.match(
    /^          command_timeout: (\d+[smh])$/m,
  );

  assert.ok(workflowLockTimeout, "missing workflow runner-lock timeout");
  assert.ok(hostLockTimeout, "missing host runner-lock timeout default");
  assert.ok(commandTimeout, "missing SSH command timeout");
  assert.equal(workflowLockTimeout[1], hostLockTimeout[1]);
  assert.match(
    deployCodexRunnerWorkflow,
    /envs: GITHUB_SHA,JOBSEEK_CODEX_DEPLOY_LOCK_TIMEOUT_S/,
  );
  assert.ok(
    durationSeconds(commandTimeout[1]) >= Number(workflowLockTimeout[1]) + 900,
    "SSH command timeout must include the lock wait plus 15 minutes for deployment",
  );
  assert.match(deployCodexRunnerWorkflow, /cancel-in-progress: false/);
});

test("CSV sync cannot publish configuration ahead of its crawler runtime", () => {
  assert.match(
    deployCrawlerWorkflow,
    /^concurrency:\n\s+group: crawler-production-sync\n\s+cancel-in-progress: false/m,
  );
  assert.match(
    syncDataWorkflow,
    /^concurrency:\n(?:\s+#.*\n)*\s+group: crawler-production-csv-sync\n\s+cancel-in-progress: false/m,
  );
  assert.match(
    crawlerDeployScript,
    /exec 9>\/run\/lock\/jobseek-crawler-mutation\.lock[\s\S]*go-typesense-exporter --sync-registry/,
  );
  assert.match(
    syncDataWorkflow,
    /\/usr\/local\/sbin\/jobseek-maintenance window[\s\S]*--operation csv-data-sync/,
  );
  assert.match(
    crawlerMaintenanceScript,
    /MUTATION_LOCK = Path\("\/run\/lock\/jobseek-crawler-mutation\.lock"\)/,
  );
  assert.match(
    syncDataWorkflow,
    /SYNC_REVISION: \$\{\{ inputs\.revision \|\| github\.sha \}\}[\s\S]*id: runtime_contract[\s\S]*--revision "\$SYNC_REVISION"[\s\S]*envs: SYNC_REVISION,SYNC_RUNTIME_CONTRACT_SHA256,SYNC_DATA_CONTRACT_SHA256,SYNC_CANDIDATE_ID,SYNC_ARCHIVE_SHA256[\s\S]*"\$SYNC_REVISION" "\$SYNC_RUNTIME_CONTRACT_SHA256"/,
  );
  assert.match(
    syncDataWorkflow,
    /name: Check out trusted CSV sync runner[\s\S]*ref: \$\{\{ github\.sha \}\}[\s\S]*scripts\/crawler-csv-sync-host\.sh[\s\S]*scripts\/derive-crawler-runtime-contract\.mjs[\s\S]*sparse-checkout-cone-mode: false/,
  );
  assert.match(
    syncDataWorkflow,
    /name: Check out revision-pinned CSV data[\s\S]*ref: \$\{\{ inputs\.revision \|\| github\.sha \}\}[\s\S]*path: csv-source/,
  );
  assert.match(
    syncDataWorkflow,
    /name: Check out revision-pinned CSV data[\s\S]*fetch-depth: 0[\s\S]*path: csv-source/,
  );
  assert.equal(
    syncDataWorkflow.match(
      /\+refs\/heads\/main:refs\/remotes\/origin\/main/g,
    )?.length,
    2,
  );
  assert.match(
    syncDataWorkflow,
    /git -C csv-source rev-parse HEAD[\s\S]*git -C csv-source merge-base --is-ancestor/,
  );
  assert.match(
    syncDataWorkflow,
    /--kind data[\s\S]*target_data_contract[\s\S]*current_data_contract[\s\S]*requested CSV snapshot is stale relative to current main/,
  );
  assert.match(
    syncDataWorkflow,
    /name: Revalidate publishable CSV snapshot[\s\S]*--kind data[\s\S]*current main CSV snapshot advanced before publication/,
  );
  assert.doesNotMatch(syncDataWorkflow, /current_runtime_contract/);
  assert.match(
    syncDataWorkflow,
    /SYNC_RUNTIME_CONTRACT_SHA256: \$\{\{ steps\.runtime_contract\.outputs\.runtime_contract_sha256 \}\}/,
  );
  assert.doesNotMatch(syncDataWorkflow, /\/home\/deploy\/\.env/);
  // The runtime floor remains revision-bound. The committed immutable image
  // is consulted only to select maintenance restoration actors after that
  // floor passes, never to replace the requested publication contract.
  assert.match(
    syncDataWorkflow,
    /CRAWLER_IMAGE_REF=.*\/home\/deploy\/\.crawler-active-release\/environment\.env/,
  );
  assert.match(
    syncDataWorkflow,
    /image_refs\[0\].*ghcr[\s\S]*org\.jobseek\.crawler\.default-native-runtime[\s\S]*v1\) maintenance_services\+=\(ordinary-go lease-reaper\)/,
  );
  assert.match(syncDataWorkflow, /if \[\[ "\$before_contract" != "\$target_contract" \]\]/);
  assert.match(syncDataWorkflow, /run_sync=false/);
  const compatibilityPoll = syncDataWorkflow.indexOf("--check-runtime");
  const mutationWindow = syncDataWorkflow.indexOf(
    "/usr/local/sbin/jobseek-maintenance window",
  );
  assert.ok(compatibilityPoll >= 0 && compatibilityPoll < mutationWindow);
  const committedTopology = syncDataWorkflow.indexOf("mapfile -t image_refs");
  assert.ok(compatibilityPoll < committedTopology && committedTopology < mutationWindow);
  assert.match(
    syncDataWorkflow,
    /if \[\[ "\$status" -eq 75 \]\][\s\S]*sleep 15[\s\S]*Crawler generation changed before sync lock; retrying/,
  );
  assert.match(
    deployCrawlerWorkflow,
    /'!apps\/crawler\/data\/\*\*'[\s\S]*'apps\/crawler\/data\/industries\.csv'[\s\S]*'apps\/crawler\/data\/occupations\.csv'[\s\S]*'apps\/crawler\/data\/seniority\.csv'[\s\S]*'apps\/crawler\/data\/technologies\.csv'/,
  );
  assert.match(crawlerCsvSyncHostScript, /\.crawler-active-release/);
  assert.match(crawlerCsvSyncHostScript, /JOBSEEK_RUNTIME_CONTRACT_SHA256/);
  assert.match(crawlerCsvSyncHostScript, /WAIT: CSV config requires[\s\S]*return 75/);
  assert.match(crawlerCsvSyncHostScript, /grep -E "\^\$\{key\}=" "\$release\/environment.env"/);
  assert.match(
    crawlerCsvSyncHostScript,
    /read_exact_value "\$generation\/environment.env" CRAWLER_IMAGE_REF/,
  );
  assert.match(syncDataWorkflow, /\/home\/deploy\/csv-candidates\/\$\{\{ steps\.candidate\.outputs\.candidate_id \}\}/);
  assert.doesNotMatch(syncDataWorkflow, /\/home\/deploy\/csv-overlay/);
  assert.match(crawlerCsvSyncHostScript, /DATA_CONTRACT_SHA256/);
  assert.match(crawlerCsvSyncHostScript, /CSV candidate archive digest mismatch/);
  assert.match(crawlerCsvSyncHostScript, /"\$ACTIVE_DATA_DIR:\/app\/data:ro"/);
  assert.match(crawlerCsvSyncHostScript, /live crawler environment drifted from committed release/);
  assert.match(crawlerCsvSyncHostScript, /RECOVERY_ACTION/);
  assert.match(crawlerCsvSyncHostScript, /trap cleanup EXIT/);
  assert.match(crawlerCsvSyncHostScript, /docker rm -f "\$NAME"/);
});

test("CSV sync history and main refresh survive a shallow push checkout", () => {
  const deployJob = deployCrawlerWorkflow.slice(
    deployCrawlerWorkflow.indexOf("\n  deploy:"),
    deployCrawlerWorkflow.indexOf("\n  promote:"),
  );
  assert.match(
    deployJob,
    /actions\/checkout@[0-9a-f]+[^\n]*\n\s+with:\n\s+fetch-depth: 0/,
  );
  assert.match(
    resolveCrawlerDeployRevisionsScript,
    /git rev-parse --verify "\$\{previous_revision\}\^\{commit\}"[\s\S]*git merge-base --is-ancestor "\$previous_revision" "\$GITHUB_SHA"/,
  );
  assert.match(
    deployJob,
    /PREVIOUS_REVISION: \$\{\{ needs\.preflight\.outputs\.previous_revision \}\}[\s\S]*git archive "\$PREVIOUS_REVISION"/,
  );
  const dir = mkdtempSync(join(tmpdir(), "csv-sync-history-"));
  const source = join(dir, "source");
  const checkout = join(dir, "checkout");
  const git = (cwd, args, expectedStatus = 0) => {
    const result = spawnSync("git", args, { cwd, encoding: "utf8" });
    assert.equal(
      result.status,
      expectedStatus,
      `${args.join(" ")}\n${result.stderr}`,
    );
    return result.stdout.trim();
  };
  try {
    mkdirSync(join(source, "apps/crawler/src"), { recursive: true });
    mkdirSync(join(source, "apps/crawler/data"), { recursive: true });
    git(source, ["init", "--initial-branch", "main"]);
    git(source, ["config", "user.email", "ci@example.invalid"]);
    git(source, ["config", "user.name", "CI Test"]);
    writeFileSync(join(source, "apps/crawler/src/runtime.py"), "VERSION = 1\n");
    writeFileSync(join(source, "apps/crawler/data/boards.csv"), "slug\nfirst\n");
    git(source, ["add", "."]);
    git(source, ["commit", "-m", "initial"]);
    const before = git(source, ["rev-parse", "HEAD"]);

    writeFileSync(join(source, "apps/crawler/src/runtime.py"), "VERSION = 2\n");
    git(source, ["add", "."]);
    git(source, ["commit", "-m", "runtime push"]);
    const target = git(source, ["rev-parse", "HEAD"]);

    git(dir, [
      "clone",
      "--depth",
      "1",
      "--branch",
      "main",
      `file://${source}`,
      checkout,
    ]);
    git(checkout, ["cat-file", "-e", `${before}^{commit}`], 128);
    git(checkout, ["archive", "--format=tar", before, "apps/crawler/data"], 128);

    // The deploy checkout's fetch-depth:0 must make github.event.before
    // available to both ancestry validation and the rollback archive build.
    git(checkout, ["fetch", "--unshallow", "origin"]);
    git(checkout, ["cat-file", "-e", `${before}^{commit}`]);
    assert.equal(git(checkout, ["rev-parse", "HEAD"]), target);
    assert.equal(git(checkout, ["rev-parse", `${before}^{commit}`]), before);
    git(checkout, ["merge-base", "--is-ancestor", before, target]);
    git(checkout, ["archive", "--format=tar", before, "apps/crawler/data"]);

    writeFileSync(
      join(source, "apps/crawler/data/boards.csv"),
      "slug\nfirst\nsecond\n",
    );
    git(source, ["add", "."]);
    git(source, ["commit", "-m", "data advance"]);
    const advancedMain = git(source, ["rev-parse", "HEAD"]);
    assert.equal(git(checkout, ["rev-parse", "origin/main"]), target);

    // Both workflow validations use this explicit destination refspec, so a
    // main advance cannot remain hidden in FETCH_HEAD.
    git(checkout, [
      "fetch",
      "--no-tags",
      "origin",
      "+refs/heads/main:refs/remotes/origin/main",
    ]);
    assert.equal(git(checkout, ["rev-parse", "origin/main"]), advancedMain);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("Codex deploy reserves the next runner-lock handoff", () => {
  const pauseCall = deployCodexRunnerHostScript.indexOf(
    "  pause_timer_activations\n",
  );
  const lockWait = deployCodexRunnerHostScript.indexOf(
    '  if ! flock -w "${LOCK_TIMEOUT_S}" 9; then',
  );

  assert.ok(pauseCall >= 0, "deployment must pause timer activations");
  assert.ok(lockWait > pauseCall, "timers must pause before waiting for the lock");
  assert.match(
    deployCodexRunnerHostScript,
    /systemctl is-enabled --quiet "\$\{timer\}"[\s\S]*systemctl is-active --quiet "\$\{timer\}"[\s\S]*systemctl stop "\$\{ACTIVE_TIMERS_BEFORE_DEPLOY\[@\]\}"/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /systemctl enable "\$\{enable_candidates\[@\]\}"/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /systemctl disable "\$\{disable_candidates\[@\]\}"/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /trap restore_timers_on_exit EXIT/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /for timer in "\$\{TIMERS\[@\]\}"; do[\s\S]*timer.*OBSERVATION_TIMER[\s\S]*timer_in_list[\s\S]*ACTIVE_TIMERS_BEFORE_DEPLOY[\s\S]*restore_candidates\+=\("\$\{timer\}"\)[\s\S]*restore_candidates=\("\$\{ACTIVE_TIMERS_BEFORE_DEPLOY\[@\]\}"\)/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /for timer in "\$\{restore_candidates\[@\]-\}"; do[\s\S]*jobseek-codex-daily-annotations\.timer[\s\S]*LABELLER_CONTRACT_VERIFIED[\s\S]*safe_restore\+=\("\$\{timer\}"\)/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /if \(\(\$\{#safe_restore\[@\]\} > 0\)\); then[\s\S]*systemctl start "\$\{safe_restore\[@\]\}"/,
  );
  assert.doesNotMatch(
    deployCodexRunnerHostScript,
    /systemctl start "\$\{ACTIVE_TIMERS_BEFORE_DEPLOY\[@\]\}"/,
    "deployment must restore only timers that satisfy their runtime contracts",
  );
  assert.doesNotMatch(
    deployCodexRunnerHostScript,
    /systemctl stop "\$\{UNITS\[@\]\}"/,
    "deployment must not interrupt an active service",
  );
});

test("Codex deploy persists Docker lifecycle evidence before daily review", () => {
  assert.match(
    deployCodexRunnerHostScript,
    /jobseek-codex-docker-lifecycle\.service/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /scripts\/codex-docker-lifecycle-watch\.py/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /systemctl enable "\$\{ALWAYS_ON_SERVICES\[@\]\}"/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /verify_entrypoints\n  start_always_on_services/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /systemctl restart "\$\{ALWAYS_ON_SERVICES\[@\]\}"[\s\S]*systemctl is-active --quiet "\$\{service\}"/,
  );
});

test("Codex deploy installs the maintenance contract without granting runner Docker access", () => {
  assert.match(
    deployCodexRunnerHostScript,
    /install_maintenance_contract[\s\S]*jobseek_maintenance_provenance\.py[\s\S]*jobseek-maintenance\.py/,
  );
  assert.match(
    deployCodexRunnerHostScript,
    /python3 \/usr\/local\/sbin\/jobseek-maintenance --self-test/,
  );
  assert.match(
    deployCodexRunnerWorkflow,
    /test ! -w \/var\/run\/docker\.sock/,
  );
  assert.match(
    deployCodexRunnerWorkflow,
    /runuser -u codex-runner -- docker ps/,
  );
  assert.match(
    deployCodexRunnerWorkflow,
    /codex-runner unexpectedly has Docker access/,
  );
});

test("maintenance wrapper self-test covers the cross-owner lock path", () => {
  const result = spawnSync(
    "python3",
    ["scripts/jobseek-maintenance.py", "--self-test"],
    {
      cwd: process.cwd(),
      encoding: "utf8",
    },
  );

  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /maintenance provenance self-test passed/);
});

test("Codex deploy restores prior timer state after failure", () => {
  const dir = mkdtempSync(join(tmpdir(), "codex-deploy-timers-"));
  const log = join(dir, "systemctl.log");
  const result = spawnSync(
    "bash",
    [
      "-c",
      `set -euo pipefail
source scripts/deploy-codex-runner-host.sh
TIMERS=(alpha.timer jobseek-codex-daily-annotations.timer beta.timer)
START_TIMERS=0
LABELLER_CONTRACT_VERIFIED=0
systemctl() {
  printf '%s\\n' "$*" >> "$MOCK_SYSTEMCTL_LOG"
  if [[ "$1" == "is-enabled" ]]; then
    [[ "$3" == "alpha.timer" || "$3" == "jobseek-codex-daily-annotations.timer" ]]
    return
  fi
  if [[ "$1" == "is-active" ]]; then
    [[ "$3" == "alpha.timer" || "$3" == "jobseek-codex-daily-annotations.timer" ]]
    return
  fi
  return 0
}
pause_timer_activations
exit 23
`,
    ],
    {
      cwd: process.cwd(),
      env: { ...process.env, MOCK_SYSTEMCTL_LOG: log },
      encoding: "utf8",
    },
  );
  const calls = readFileSync(log, "utf8");
  rmSync(dir, { recursive: true, force: true });

  assert.equal(result.status, 23, result.stderr);
  assert.match(calls, /^is-active --quiet alpha\.timer$/m);
  assert.match(
    calls,
    /^is-active --quiet jobseek-codex-daily-annotations\.timer$/m,
  );
  assert.match(calls, /^is-active --quiet beta\.timer$/m);
  assert.match(
    calls,
    /^stop alpha\.timer jobseek-codex-daily-annotations\.timer$/m,
  );
  assert.match(calls, /^start alpha\.timer$/m);
  assert.doesNotMatch(
    calls,
    /^start .*jobseek-codex-daily-annotations\.timer/m,
  );
  assert.doesNotMatch(calls, /^start beta\.timer$/m);
});

test("Codex deploy restores both previously active daily timers without opting in others", () => {
  const dir = mkdtempSync(join(tmpdir(), "codex-deploy-daily-timers-"));
  const log = join(dir, "systemctl.log");
  const result = spawnSync(
    "bash",
    [
      "-c",
      `set -euo pipefail
source scripts/deploy-codex-runner-host.sh
TIMERS=(alpha.timer jobseek-codex-daily-annotations.timer jobseek-codex-daily-error-review.timer inactive.timer)
START_TIMERS=0
LABELLER_CONTRACT_VERIFIED=1
systemctl() {
  printf '%s\\n' "$*" >> "$MOCK_SYSTEMCTL_LOG"
  if [[ "$1" == "is-enabled" ]]; then
    [[ "$3" != "inactive.timer" ]]
    return
  fi
  if [[ "$1" == "is-active" ]]; then
    [[ "$3" == "alpha.timer" || "$3" == "jobseek-codex-daily-annotations.timer" || "$3" == "jobseek-codex-daily-error-review.timer" ]]
    return
  fi
  return 0
}
pause_timer_activations
exit 23
`,
    ],
    {
      cwd: process.cwd(),
      env: { ...process.env, MOCK_SYSTEMCTL_LOG: log },
      encoding: "utf8",
    },
  );
  const calls = readFileSync(log, "utf8");
  rmSync(dir, { recursive: true, force: true });

  assert.equal(result.status, 23, result.stderr);
  assert.match(
    calls,
    /^stop alpha\.timer jobseek-codex-daily-annotations\.timer jobseek-codex-daily-error-review\.timer$/m,
  );
  assert.match(
    calls,
    /^start alpha\.timer jobseek-codex-daily-annotations\.timer jobseek-codex-daily-error-review\.timer$/m,
  );
  assert.doesNotMatch(calls, /^start .*inactive\.timer/m);
});

test("Codex deploy preserves disabled timers while restoring enabled timers", () => {
  const dir = mkdtempSync(join(tmpdir(), "codex-deploy-enabled-timers-"));
  const log = join(dir, "systemctl.log");
  const result = spawnSync(
    "bash",
    [
      "-c",
      `set -euo pipefail
source scripts/deploy-codex-runner-host.sh
TIMERS=(governor.timer annotations.timer error-review.timer)
START_TIMERS=0
systemctl() {
  printf '%s\\n' "$*" >> "$MOCK_SYSTEMCTL_LOG"
  if [[ "$1" == "is-enabled" ]]; then
    [[ "$3" == "governor.timer" ]]
    return
  fi
  if [[ "$1" == "is-active" ]]; then
    [[ "$3" == "governor.timer" ]]
    return
  fi
  return 0
}
pause_timer_activations
restore_timer_enablement
trap - EXIT
`,
    ],
    {
      cwd: process.cwd(),
      env: { ...process.env, MOCK_SYSTEMCTL_LOG: log },
      encoding: "utf8",
    },
  );
  const calls = readFileSync(log, "utf8");
  rmSync(dir, { recursive: true, force: true });

  assert.equal(result.status, 0, result.stderr);
  assert.match(calls, /^enable governor\.timer$/m);
  assert.match(calls, /^disable annotations\.timer error-review\.timer$/m);
  assert.doesNotMatch(calls, /^enable .*annotations\.timer/m);
  assert.doesNotMatch(calls, /^enable .*error-review\.timer/m);
});

test("scheduled maintenance always reports host hygiene independently", () => {
  assert.match(crawlerHostHygieneScript, /from datetime import datetime, timezone/);
  assert.match(crawlerHostHygieneScript, /UTC = timezone\.utc/);
  assert.doesNotMatch(crawlerHostHygieneScript, /from datetime import UTC/);
  assert.match(
    crawlerScheduledMaintenanceWorkflow,
    /docker run --rm[\s\S]*\|\| maintenance_status=\$\?[\s\S]*run_native_host_hygiene \|\| hygiene_status=\$\?/,
  );
  assert.match(
    crawlerScheduledMaintenanceWorkflow,
    /maintenance_status != 0 \|\| hygiene_status != 0/,
  );
});

test("scheduled maintenance attests native checks before operating", () => {
  const workflow = crawlerScheduledMaintenanceWorkflow;
  assert.match(workflow, /build-deploy-tools\.sh "\$GITHUB_SHA" apps\/crawler\/scripts/);
  assert.match(workflow, /initialize_native_deploy_tools .* "\$GITHUB_SHA"/);
  assert.match(workflow, /run_native_postgresql_preflight/);
  assert.doesNotMatch(workflow, /python3|uv run|crawler-host-hygiene\.py/);
  assert.ok(workflow.indexOf("initialize_native_deploy_tools") < workflow.indexOf("run_native_postgresql_preflight"));
  for (const artifact of ["native-deploy-tools.sh", "crawler-deploy-tools-amd64", "crawler-deploy-tools-arm64", "crawler-deploy-tools.source", "crawler-deploy-tools.sha256"]) {
    assert.ok(workflow.includes(`apps/crawler/scripts/${artifact}`), artifact);
  }
});

test("scheduled maintenance one-offs carry exact validated provenance labels", () => {
  for (const label of [
    "com.docker.compose.project=deploy",
    "com.docker.compose.oneoff=True",
    "jobseek.maintenance.operation=${TASK}",
    "maintenance_issue=2630",
    "jobseek.maintenance.revision=${GITHUB_SHA}",
    "jobseek.maintenance.budget-seconds=${operation_budget}",
  ]) {
    assert.ok(
      crawlerScheduledMaintenanceWorkflow.includes(label),
      `missing maintenance label ${label}`,
    );
  }
  assert.match(
    crawlerScheduledMaintenanceWorkflow,
    /envs: GITHUB_SHA,EXPECTED_CRAWLER_REVISION/,
  );
  assert.match(crawlerScheduledMaintenanceWorkflow, /operation_budget=7200/);
  assert.match(
    crawlerScheduledMaintenanceWorkflow,
    /if \[\[ "\$TASK" == backfill-typesense \|\| "\$TASK" == verify-typesense-taxonomies \|\| "\$TASK" == \*-removed-board-postings \]\]; then[\s\S]*operation_budget=14400/,
  );
  assert.match(
    crawlerScheduledMaintenanceWorkflow,
    /timeout --foreground --signal=TERM --kill-after=90s "\$operation_budget" docker run --rm/,
  );
  assert.match(crawlerScheduledMaintenanceWorkflow, /command_timeout: 8h/);
});

test("taxonomy verification dispatch is exact-revision and verification-only", () => {
  assert.match(
    crawlerScheduledMaintenanceWorkflow,
    /options:[\s\S]*- refresh-typesense[\s\S]*- backfill-typesense[\s\S]*- verify-typesense-taxonomies/,
  );
  assert.match(
    crawlerScheduledMaintenanceWorkflow,
    /if \[\[ "\$task" == backfill-typesense \|\| "\$task" == verify-typesense-taxonomies \|\| "\$task" == \*-removed-board-postings \]\]; then[\s\S]*\^\[0-9a-f\]\{40\}\$/,
  );
  assert.match(
    crawlerScheduledMaintenanceWorkflow,
    /if \[\[ "\$TASK" == backfill-typesense \|\| "\$TASK" == verify-typesense-taxonomies \|\| "\$TASK" == \*-removed-board-postings \]\]; then[\s\S]*Live crawler revision does not match the requested deployment[\s\S]*Expected exactly one live exporter container[\s\S]*Live exporter still has a relational mirror credential/,
  );
  const verificationBranch = crawlerScheduledMaintenanceWorkflow.match(
    /elif \[\[ "\$TASK" == verify-typesense-taxonomies \]\]; then[\s\S]*?^              fi$/m,
  );
  assert.ok(verificationBranch);
  assert.match(
    verificationBranch[0],
    /operation_command=\(go-typesense-exporter --verify-taxonomies\)/,
  );
  assert.doesNotMatch(verificationBranch[0], /crawler backfill-typesense/);
  assert.doesNotMatch(verificationBranch[0], /crawler reconcile/);
  assert.match(
    crawlerScheduledMaintenanceWorkflow,
    /\^crawler-\(backfill-typesense\|refresh-typesense\|verify-typesense-taxonomies\|inspect-removed-board-postings\|repair-removed-board-postings\)-/,
  );
});

test("removed-board repair requires a digest-bound inspect task on the active release", () => {
  const workflow = crawlerScheduledMaintenanceWorkflow;
  assert.match(workflow, /inspect-removed-board-postings[\s\S]*repair-removed-board-postings/);
  assert.match(workflow, /refs\/heads\/main[\s\S]*INPUT_REMOVED_BOARD_PLAN_SHA.*\{64\}/);
  assert.match(workflow, /flock -w 7200 9[\s\S]*Live crawler revision does not match the requested deployment[\s\S]*DATA_FILES_SHA256/);
  assert.match(workflow, /boards\.csv,dst=\/run\/jobseek-boards\.csv,readonly/);
  assert.match(workflow, /removed-board-postings[\s\S]*required_env=\(LOCAL_DATABASE_URL\)/);
  assert.match(workflow, /verify_removed_board_release "\$release" "\$active_revision" "\$image"[\s\S]*runtime_env_source="\$release\/environment\.env"[\s\S]*required_env=\(LOCAL_DATABASE_URL\)[\s\S]*read_exact_env "\$key" "\$runtime_env_source"/);
  assert.match(workflow, /operation_budget=120[\s\S]*--sweep-removed-board-postings[\s\S]*repair-removed-board-postings[\s\S]*operation_command\+=\("\$REMOVED_BOARD_PLAN_SHA"\)/);
});

test("removed-board maintenance rejects a mixed generation and supports data-only revisions", (t) => {
  const workflow = crawlerScheduledMaintenanceWorkflow;
  const exactEnv = workflow.match(/^ {12}read_exact_env\(\) \{[\s\S]*?^ {12}\}/m)?.[0];
  const verifyRelease = workflow.match(/^ {12}verify_removed_board_release\(\) \{[\s\S]*?^ {12}\}/m)?.[0];
  assert.ok(exactEnv && verifyRelease);

  const release = mkdtempSync(join(tmpdir(), "removed-board-release-"));
  t.after(() => rmSync(release, { recursive: true, force: true }));
  const revision = "a".repeat(40);
  const dataRevision = "b".repeat(40);
  const repository = "ghcr.io/colophon-group/jobseek-crawler";
  const image = `${repository}@sha256:${"c".repeat(64)}`;
  const identity = `JOBSEEK_DEPLOY_REVISION=${revision}\nCRAWLER_IMAGE_REF=${image}\n`;
  const environment = identity + "LOCAL_DATABASE_URL=fixture-value\n";
  const hash = (body) => createHash("sha256").update(body).digest("hex");
  function writeRelease(env = environment, success = identity) {
    writeFileSync(join(release, "environment.env"), env, { mode: 0o600 });
    writeFileSync(join(release, "success.env"), success);
    writeFileSync(join(release, "release.manifest"), [
      "RELEASE_FORMAT_VERSION=3",
      `ENVIRONMENT_SHA256=${hash(env)}`,
      `SUCCESS_SHA256=${hash(success)}`,
      `DATA_REVISION=${dataRevision}`,
      "",
    ].join("\n"));
  }
  function verify() {
    return spawnSync("bash", [
      "-ec",
      `${exactEnv}\n${verifyRelease}\nverify_removed_board_release "$@"`,
      "verify-release",
      release,
      revision,
      image,
    ], { encoding: "utf8" });
  }

  writeRelease();
  const valid = verify();
  assert.equal(valid.status, 0, valid.stderr);

  writeFileSync(join(release, "environment.env"), environment + "ALTERED=true\n");
  const wrongEnvironmentHash = verify();
  assert.equal(wrongEnvironmentHash.status, 1);
  assert.doesNotMatch(wrongEnvironmentHash.stderr, /fixture-value/);

  writeRelease();
  writeFileSync(join(release, "success.env"), identity + "ALTERED=true\n");
  assert.equal(verify().status, 1);

  writeRelease(environment, identity.replace(revision, dataRevision));
  assert.equal(verify().status, 1);

  writeRelease(environment.replace(image, `${repository}@sha256:${"d".repeat(64)}`));
  assert.equal(verify().status, 1);
});

test("recurring crawler operations use the bounded maintenance wrapper", () => {
  for (const [source, operation, issue, budget, mode, lockTimeout, timeout] of [
    [
      syncDataWorkflow,
      "csv-data-sync",
      "2623",
      "1800",
      "window",
      "1500",
      "2h",
    ],
    [
      refreshCurrencyRatesWorkflow,
      "refresh-currency-rates",
      "3576",
      "600",
      "oneoff",
      "600",
      "30m",
    ],
  ]) {
    assert.match(
      source,
      new RegExp(`/usr/local/sbin/jobseek-maintenance ${mode}`),
    );
    assert.ok(source.includes(`--operation ${operation}`));
    assert.ok(source.includes(`--issue ${issue}`));
    assert.ok(source.includes(`--budget-seconds ${budget}`));
    assert.ok(source.includes(`--lock-timeout-seconds ${lockTimeout}`));
    if (operation === "csv-data-sync") {
      assert.ok(source.includes('--revision "$SYNC_REVISION"'));
      assert.match(source, /envs: SYNC_REVISION/);
    } else {
      assert.ok(source.includes('--revision "$GITHUB_SHA"'));
      assert.match(source, /envs: GITHUB_SHA/);
    }
    assert.ok(source.includes(`command_timeout: ${timeout}`));
  }
  assert.match(
    crawlerCsvSyncHostScript,
    /docker run --rm[\s\S]*--name "\$NAME"/,
  );
  assert.match(
    refreshCurrencyRatesWorkflow,
    /docker run --rm[\s\S]*--name "\$NAME"/,
  );
});

test("maybe-auto-merge reconciles the queue on automatic and required gate wakes", () => {
  const job = workflowJobBlock(maybeAutoMergeWorkflow, "label-and-merge");
  assert.match(maybeAutoMergeWorkflow, /workflows: \["CI", "CodeQL", "Crawler Deploy Gate"\]/);
  assert.match(maybeAutoMergeWorkflow, /schedule:\n    - cron: "\*\/15 \* \* \* \*"/);
  assert.match(maybeAutoMergeWorkflow, /workflow_dispatch:/);
  assert.match(job, /select-company-prs\.sh/);
  assert.match(job, /GITHUB_EVENT_PATH: \$\{\{ github\.event_path \}\}/);
  assert.match(job, /ref: \$\{\{ github\.workflow_sha \}\}/);
  assert.match(job, /continuing the company queue/);
});

test("maybe-auto-merge script skips image PRs and retries pending merges", () => {
  assert.match(maybeAutoMergeScript, /apps\/crawler\/data\/images\//);
  assert.match(maybeAutoMergeScript, /upload-company-images will handle it/);
  assert.match(maybeAutoMergeScript, /label-pr\.sh/);
  assert.match(maybeAutoMergeScript, /git rebase origin\/main/);
  assert.match(maybeAutoMergeScript, /merge_company_csv_rebase\.py/);
  assert.match(maybeAutoMergeScript, /census_conflicted=true[\s\S]*uv run --frozen python -m src\.lightpanda\.census/);
  assert.match(maybeAutoMergeWorkflow, /astral-sh\/setup-uv@bec219d24cd3e171d82865faccec33120bb574f4/);
  assert.doesNotMatch(maybeAutoMergeScript, /grep -qxF/);
  assert.match(maybeAutoMergeScript, /dispatch-pr-checks\.sh/);
  assert.match(maybeAutoMergeScript, /required_ci_state\(\)/);
  assert.match(maybeAutoMergeScript, /required_ci_succeeded\(\)/);
  assert.doesNotMatch(maybeAutoMergeScript, /sleep 10[\s\S]*Required CI did not/);
  assert.match(maybeAutoMergeScript, /Required CI is successful/);
  assert.match(maybeAutoMergeScript, /gh pr merge "\$PR" --repo "\$REPO" --rebase/);
  assert.match(
    maybeAutoMergeScript,
    /gh pr merge "\$PR" --repo "\$REPO" --rebase[\s\S]*dispatch-company-production-sync\.sh[\s\S]*close-linked-company-request-issues\.sh/,
  );
  assert.match(maybeAutoMergeScript, /scheduled\/workflow_run retries will revisit it/);
});

test("company auto-merges dispatch exact-revision guarded sync without deploying web", () => {
  for (const source of [maybeAutoMergeWorkflow, uploadCompanyImagesWorkflow]) {
    assert.match(
      source,
      /cp \.github\/scripts\/dispatch-company-production-sync\.sh "\$RUNNER_TEMP\/trusted-scripts\/dispatch-company-production-sync\.sh"/,
    );
  }

  assert.match(
    uploadCompanyImagesWorkflow,
    /gh workflow run maybe-auto-merge\.yml/,
  );
  assert.match(
    dispatchCompanyProductionSyncScript,
    /target_revision=\$\(gh api[\s\S]*gh workflow run sync-data\.yml[\s\S]*-f revision="\$target_revision"/,
  );
  assert.doesNotMatch(
    dispatchCompanyProductionSyncScript,
    /prewarm-company-og-cache|run watch/,
  );
  assert.doesNotMatch(
    dispatchCompanyProductionSyncScript,
    /deploy-web-production\.yml/,
  );

  for (const fixture of [
    { defaultBranch: "main", includeDefaultBranch: false },
    { defaultBranch: "release", includeDefaultBranch: true },
  ]) {
    const result = runDispatchCompanyProductionSync(fixture);
    assert.equal(result.status, 0, result.stderr);
    const expectedBranch = fixture.includeDefaultBranch
      ? fixture.defaultBranch
      : "main";
    const calls = result.calls.trim().split("\n");
    assert.equal(
      calls[0],
      `api repos/colophon-group/jobseek/commits/${expectedBranch} --jq .sha`,
    );
    assert.equal(
      calls[1],
      `workflow run sync-data.yml --repo colophon-group/jobseek --ref ${expectedBranch} -f revision=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`,
    );
    assert.equal(calls.length, 2);
    assert.doesNotMatch(result.calls, /deploy-web-production\.yml/);
  }
});

test("every CSV publication target gets a unique exact-revision OG attestation", () => {
  for (const fixture of [
    { defaultBranch: "main", includeDefaultBranch: false },
    { defaultBranch: "release", includeDefaultBranch: true },
  ]) {
    const result = runEnsureCompanyOgPrewarm(fixture);
    assert.equal(result.status, 0, result.stderr);
    const expectedBranch = fixture.includeDefaultBranch
      ? fixture.defaultBranch
      : "main";
    const calls = result.calls.trim().split("\n");
    assert.equal(
      calls[0],
      `workflow run prewarm-company-og-cache.yml --repo colophon-group/jobseek --ref ${expectedBranch} -f concurrency=4 -f target_revision=cccccccccccccccccccccccccccccccccccccccc -f handoff_token=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb`,
    );
    assert.match(
      calls[1],
      new RegExp(
        `^run list --repo colophon-group/jobseek --workflow prewarm-company-og-cache\\.yml --branch ${expectedBranch} --event workflow_dispatch[\\s\\S]*Prewarm company OG c{40} b{32}`,
      ),
    );
    assert.equal(
      calls[2],
      'api repos/colophon-group/jobseek/actions/runs/4242 --jq [.status, (.conclusion // "")] | @tsv',
    );
  }

  // Models failed source commit A followed by unrelated target B: B's own
  // exact prewarm still fails closed, irrespective of the immediate diff.
  const failedTargetB = runEnsureCompanyOgPrewarm({ prewarmWatchStatus: 1 });
  assert.equal(failedTargetB.status, 1);
  assert.match(failedTargetB.calls, /target_revision=c{40}/);
});

test("company OG observation errors keep the original dispatched run authoritative", () => {
  const result = runEnsureCompanyOgPrewarm({
    prewarmListFailures: 1,
    prewarmStatuses: ["api-error", "in_progress", "success"],
  });
  assert.equal(result.status, 0, result.stderr);
  const calls = result.calls.trim().split("\n");
  assert.equal(calls.filter((line) => line.startsWith("workflow run ")).length, 1);
  const observations = calls.filter((line) => line.startsWith("api "));
  assert.equal(observations.length, 3);
  assert.ok(observations.every((line) => line.includes("/actions/runs/4242 ")));
  assert.doesNotMatch(result.calls, /run watch|\/jobs(?:[/?\s]|$)/);
  assert.match(result.stdout, /retrying the same run/);
  assert.match(result.stdout, /coverage attested/);

  const failed = runEnsureCompanyOgPrewarm({
    prewarmStatuses: ["api-error", "failure"],
  });
  assert.equal(failed.status, 1);
  assert.doesNotMatch(failed.stdout, /coverage attested/);
  assert.equal(
    failed.calls.split("\n").filter((line) => line.startsWith("workflow run ")).length,
    1,
  );
});

test("company OG workflow is incremental, exact-revision, and write-budgeted", () => {
  const prewarmWorkflow = readFileSync(
    ".github/workflows/prewarm-company-og-cache.yml",
    "utf8",
  );
  assert.match(
    prewarmWorkflow,
    /ref: \$\{\{ github\.event\.repository\.default_branch \}\}/,
  );
  assert.match(prewarmWorkflow, /fetch-depth: 0/);
  assert.match(
    prewarmWorkflow,
    /git merge-base --is-ancestor "\$PREWARM_TARGET_REVISION" "\$default_tip"/,
  );
  assert.match(
    prewarmWorkflow,
    /git switch --detach "\$PREWARM_TARGET_REVISION"/,
  );
  assert.match(prewarmWorkflow, /max_planned_writes=1000/);
  assert.match(prewarmWorkflow, /max_put_attempts=3000/);
  assert.match(prewarmWorkflow, /PREWARM_CONCURRENCY > 4/);
  assert.match(prewarmWorkflow, /full rebuilds are manual-only/);
  assert.match(
    prewarmWorkflow,
    /group: prewarm-company-og-cache-production/,
  );
  assert.match(prewarmWorkflow, /REBUILD-COMPANY-OG/);
  assert.doesNotMatch(prewarmWorkflow, /apps\/crawler\/data\/.*\.csv/);
  assert.match(
    prewarmWorkflow,
    /run-name: Prewarm company OG[\s\S]*inputs\.handoff_token[\s\S]*PREWARM_HANDOFF_TOKEN[\s\S]*\^\[a-f0-9\]\{32\}\$/,
  );
  assert.match(syncDataWorkflow, /permissions:[\s\S]*actions: write/);
  assert.match(
    syncDataWorkflow,
    /name: Ensure exact-revision company OG coverage[\s\S]*if: steps\.runtime_contract\.outputs\.run_sync == 'true'[\s\S]*TARGET_REVISION: \$\{\{ env\.SYNC_REVISION \}\}[\s\S]*ensure-company-og-prewarm\.sh/,
  );
  const syncAttestation = syncDataWorkflow.slice(
    syncDataWorkflow.indexOf("- name: Ensure exact-revision company OG coverage"),
    syncDataWorkflow.indexOf("- name: Build immutable CSV candidate"),
  );
  assert.doesNotMatch(syncAttestation, /BEFORE_REVISION|git diff|event_name/);
  assert.match(syncDataWorkflow, /workflow_dispatch:[\s\S]*revision:/);
  assert.match(
    ensureCompanyOgPrewarmScript,
    /TARGET_REVISION[\s\S]*handoff_token=\$\(openssl rand -hex 16\)[\s\S]*-f target_revision="\$TARGET_REVISION"[\s\S]*-f handoff_token="\$handoff_token"[\s\S]*gh api/,
  );
  // Share-image availability is a web concern, independent of native runtime
  // activation. CSV publication above keeps its existing OG attestation.
  assert.doesNotMatch(deployCrawlerWorkflow, /company-og:|ensure-company-og-prewarm/);
  assert.match(deployCrawlerWorkflow, /deploy:\n\s+needs: \[preflight, build\]/);
  assert.doesNotMatch(prewarmWorkflow, /--force|force=true|PREWARM_FORCE/);
});

test("bot-authored company branch updates dispatch both required gates", () => {
  assert.match(dispatchPrChecksScript, /gh workflow run ci\.yml --repo "\$REPO" --ref "\$branch" -f "pr=\$PR"/);
  assert.match(dispatchPrChecksScript, /gh workflow run crawler-deploy-gate\.yml --repo "\$REPO" --ref main/);
  assert.doesNotMatch(dispatchPrChecksScript, /codeql\.yml/);
  assert.doesNotMatch(dispatchPrChecksScript, /add-company\/\*/);
  assert.match(dispatchPrChecksScript, /"\$BRANCH" != "\$pr_branch"/);
  assert.match(dispatchPrChecksScript, /Unexpected inputs provided: \\\["pr"\\\]/);
  assert.match(dispatchPrChecksScript, /later rebase retry will dispatch CI/);

  assert.match(maybeAutoMergeWorkflow, /actions: write/);
  assert.match(maybeAutoMergeWorkflow, /dispatch-pr-checks\.sh/);

  assert.match(uploadCompanyImagesWorkflow, /actions: write/);
  assert.match(uploadCompanyImagesWorkflow, /id: image-sync/);
  assert.match(uploadCompanyImagesWorkflow, /steps\.image-sync\.outputs\.pushed == 'true'/);
  assert.match(uploadCompanyImagesWorkflow, /Dispatch checks for image commit/);
  assert.doesNotMatch(uploadCompanyImagesWorkflow, /gh pr merge/);
  assert.match(uploadCompanyImagesWorkflow, /maybe-auto-merge-pr\.sh/);
  assert.match(uploadCompanyImagesWorkflow, /Retry trusted auto-merge/);
  assert.match(uploadCompanyImagesWorkflow, /gh workflow run maybe-auto-merge\.yml/);
});

test("company image upload is PR-scoped and waits for Required CI", () => {
  assert.match(
    uploadCompanyImagesWorkflow,
    /git diff --name-only --diff-filter=ACMRT "\$trusted_ref"\.\.\.HEAD/,
  );
  assert.match(uploadCompanyImagesWorkflow, /image_args\+=\(--slug "\$slug"\)/);
  assert.match(
    uploadCompanyImagesWorkflow,
    /uv run python -m src\.image_sync "\$\{image_args\[@\]\}"/,
  );
  assert.doesNotMatch(uploadCompanyImagesWorkflow, /git add apps\/crawler\/data\//);
  assert.match(
    uploadCompanyImagesWorkflow,
    /gh workflow run maybe-auto-merge\.yml/,
  );
  assert.doesNotMatch(
    uploadCompanyImagesWorkflow,
    /gh pr checks "\$PR" --repo "\$REPO" --watch --fail-fast \|\| true/,
  );
});

test("trusted image cleanup dispatches add-company and coding-mode PRs", () => {
  for (const branch of ["add-company/example", "fix-crawler/example-repair"]) {
    const result = runDispatchPrChecks({ branch });
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.calls, /workflow run ci\.yml/);
    assert.match(result.calls, /workflow run crawler-deploy-gate\.yml --repo colophon-group\/jobseek --ref main/);
    assert.match(result.calls, new RegExp(`--ref ${branch.replace("/", "\\/")}`));
    assert.match(result.calls, /-f pr=123/);
  }
});

test("trusted image cleanup does not dispatch forks, drafts, or closed PRs", () => {
  for (const fixture of [
    { owner: "external-contributor" },
    { isDraft: true },
    { state: "CLOSED" },
  ]) {
    const result = runDispatchPrChecks(fixture);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.calls, "");
  }
});

test("trusted image cleanup rejects an event branch that disagrees with the PR", () => {
  const result = runDispatchPrChecks({
    branch: "fix-crawler/current-head",
    requestedBranch: "fix-crawler/stale-event",
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /not requested branch/);
  assert.equal(result.calls, "");
});

test("company image cleanup commits cannot absorb trusted source changes", () => {
  assert.match(
    uploadCompanyImagesWorkflow,
    /git restore --source="\$trusted_ref" --worktree -- \\\n+              apps\/crawler\/src/,
  );
  assert.doesNotMatch(
    uploadCompanyImagesWorkflow,
    /git restore --source="\$trusted_ref" --staged/,
  );
  assert.match(
    uploadCompanyImagesWorkflow,
    /git add -A -- "\$\{target_paths\[@\]\}"/,
  );
  assert.match(
    uploadCompanyImagesWorkflow,
    /if \[\[ "\$staged_path" == "apps\/crawler\/data\/images\/\$slug\/"\* \]\]/,
  );
  assert.match(uploadCompanyImagesWorkflow, /git diff --cached --name-only/);
  assert.match(
    uploadCompanyImagesWorkflow,
    /Refusing to commit paths outside the PR-scoped image update/,
  );
});

test("company PR label script applies decision labels idempotently", () => {
  assert.match(labelPrScript, /gh pr view "\$PR" --repo "\$REPO" --json labels/);
  assert.match(labelPrScript, /DESIRED_LABELS=",\$LABELS,"/);
  assert.match(labelPrScript, /has_desired_label\(\)/);
  assert.doesNotMatch(labelPrScript, /declare -A/);
  assert.match(labelPrScript, /Removing stale label:/);
  assert.match(labelPrScript, /Adding label:/);
  assert.doesNotMatch(
    labelPrScript,
    /for L in \$ALL_DECISION_LABELS; do\s+gh pr edit "\$PR" --repo "\$REPO" --remove-label "\$L"/,
  );
});

function shellAllowlist(name) {
  const match = labelPrScript.match(new RegExp(`^${name}='([^']*)'$`, "m"));
  assert.ok(match, `missing shell allowlist: ${name}`);
  return new Set(match[1].split("|"));
}

function registeredTypes(directory) {
  const types = new Set();
  for (const filename of readdirSync(directory)) {
    if (!filename.endsWith(".py")) continue;
    const source = readFileSync(join(directory, filename), "utf8");
    for (const match of source.matchAll(/\bregister\(\s*["']([^"']+)/g)) {
      types.add(match[1]);
    }
  }
  return types;
}

function netAddedCsvRows(diff) {
  const result = spawnSync("python3", [labelPrCsvDiffHelper], {
    cwd: process.cwd(),
    input: diff,
    encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout.trim() ? result.stdout.trim().split("\n") : [];
}

test("company PR static type allowlists match runtime registrations", () => {
  assert.deepEqual(
    shellAllowlist("VALID_MONITOR_TYPES"),
    registeredTypes("apps/crawler/src/core/monitors"),
  );
  assert.deepEqual(
    shellAllowlist("VALID_SCRAPER_TYPES"),
    registeredTypes("apps/crawler/src/core/scrapers"),
  );
});

test("company PR workflows capture the semantic diff helper as trusted code", () => {
  for (const source of [maybeAutoMergeWorkflow, uploadCompanyImagesWorkflow]) {
    assert.match(
      source,
      /cp \.github\/scripts\/label_pr_csv_diff\.py "\$RUNNER_TEMP\/trusted-scripts\/label_pr_csv_diff\.py"/,
    );
    assert.match(
      source,
      /cp \.github\/scripts\/merge_company_csv_rebase\.py "\$RUNNER_TEMP\/trusted-scripts\/merge_company_csv_rebase\.py"/,
    );
  }
});

test("company PR classifier cancels CSV row moves", () => {
  const moved = "old,same,row";
  const added = "company,board,https://example.com,sitemap,,skip,";
  const diff = `diff --git a/apps/crawler/data/boards.csv b/apps/crawler/data/boards.csv
--- a/apps/crawler/data/boards.csv
+++ b/apps/crawler/data/boards.csv
@@ -1,2 +1,2 @@
-${moved}
+${added}
 ${moved}
@@ -10,1 +10,1 @@
-${added}
+${moved}
`;

  assert.deepEqual(netAddedCsvRows(diff), []);
});

test("company PR classifier retains only net-new CSV rows in order", () => {
  const moved = "existing,Existing,https://existing.example,,,,,,";
  const company = "new-company,New Company,https://new.example,,,,,,,";
  const board = "new-company,careers,https://new.example/jobs,comeet,{},skip,";
  const diff = `diff --git a/apps/crawler/data/companies.csv b/apps/crawler/data/companies.csv
--- a/apps/crawler/data/companies.csv
+++ b/apps/crawler/data/companies.csv
@@ -1 +1,2 @@
-${moved}
+${company}
+${moved}
diff --git a/apps/crawler/data/boards.csv b/apps/crawler/data/boards.csv
--- a/apps/crawler/data/boards.csv
+++ b/apps/crawler/data/boards.csv
@@ -1 +1 @@
+${board}
`;

  assert.deepEqual(netAddedCsvRows(diff), [company, board]);
});

test("company PR labeler auto-merges valid config despite moved historical rows", () => {
  const moved =
    "old-company,careers,https://old.example/jobs,paylocity,,paylocity,";
  const board =
    "new-company,careers,https://new.example/jobs,comeet,{},skip,";
  const company = "new-company,New Company,https://new.example,,,,,,,";
  const description = "new-company,English,German,French,Italian";
  const diff = `diff --git a/apps/crawler/data/boards.csv b/apps/crawler/data/boards.csv
--- a/apps/crawler/data/boards.csv
+++ b/apps/crawler/data/boards.csv
@@ -1 +1,2 @@
-${moved}
+${board}
+${moved}
diff --git a/apps/crawler/data/companies.csv b/apps/crawler/data/companies.csv
--- a/apps/crawler/data/companies.csv
+++ b/apps/crawler/data/companies.csv
@@ -1 +1 @@
+${company}
diff --git a/apps/crawler/data/company_descriptions.csv b/apps/crawler/data/company_descriptions.csv
--- a/apps/crawler/data/company_descriptions.csv
+++ b/apps/crawler/data/company_descriptions.csv
@@ -1 +1 @@
+${description}
`;
  const result = runCompanyPrLabeler(diff);

  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /Applied labels: auto-merge/);
  assert.match(result.outputs, /^labels=auto-merge$/m);
  assert.match(result.calls, /--remove-label review-code/);
  assert.match(result.calls, /--add-label auto-merge/);
});

function companyCsvDiff(path, removed, added) {
  return `diff --git a/${path} b/${path}
--- a/${path}
+++ b/${path}
@@ -1,${removed.length} +1,${added.length} @@
${removed.map((row) => `-${row}\n`).join("")}${added.map((row) => `+${row}\n`).join("")}`;
}

const reconfigurationDiff = companyCsvDiff(
  "apps/crawler/data/boards.csv",
  ["example,careers,https://example.com/old,sitemap,,skip,"],
  ["example,careers,https://example.com/jobs,greenhouse,,skip,"],
);

test("company reconfigurations receive the same cost classification as additions", () => {
  for (const [stats, labels] of [
    [{ jobs: 499, monitor_time: 60 }, "auto-merge"],
    [{ jobs: 500, monitor_time: 1 }, "review-size"],
    [{ jobs: 10, monitor_time: 60.1 }, "auto-merge,review-load"],
    [{ jobs: 500, monitor_time: 61 }, "review-size,review-load"],
    [{}, "review-size"],
    [{ jobs: -1, monitor_time: 0 }, "review-size"],
  ]) {
    const result = runCompanyPrLabeler(reconfigurationDiff, {
      branch: "fix-crawler/example",
      stats: `<!-- crawl-stats ${JSON.stringify(stats)} -->`,
    });
    assert.equal(result.status, 0, result.stderr);
    assert.ok(result.outputs.includes(`labels=${labels}\n`), result.stdout);
  }
  const missing = runCompanyPrLabeler(reconfigurationDiff, {
    branch: "fix-crawler/example", stats: "",
  });
  assert.equal(missing.status, 0, missing.stderr);
  assert.match(missing.outputs, /^labels=review-size$/m);
});

test("company metadata reconfiguration can auto-merge without a new board row", () => {
  const result = runCompanyPrLabeler(companyCsvDiff(
    "apps/crawler/data/companies.csv",
    ["example,Example,https://old.example,,,,,,,"],
    ["example,Example,https://example.com,,,,,,,"],
  ), { branch: "fix-crawler/example" });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.outputs, /^labels=auto-merge$/m);
});

test("company reconfiguration cannot auto-merge after removing its last board", () => {
  const result = runCompanyPrLabeler(companyCsvDiff(
    "apps/crawler/data/boards.csv",
    ["example,careers,https://example.com/old,sitemap,,skip,"], [],
  ), { branch: "fix-crawler/example", boards: "company_slug,board_slug,board_url,monitor_type\n" });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.outputs, /^labels=incomplete$/m);
  assert.match(result.stdout, /no boards configured/);
});

test("company reconfiguration authority excludes source, identity deletion, and multiple companies", () => {
  const company = "example,Example,https://example.com,,,,,,,";
  for (const options of [
    { files: ["apps/crawler/src/core/monitors/greenhouse.py"] },
    { diff: companyCsvDiff("apps/crawler/data/companies.csv", [company], []) },
    { diff: companyCsvDiff("apps/crawler/data/companies.csv", [company], [company.replaceAll("example", "renamed")]) },
    { diff: reconfigurationDiff + companyCsvDiff("apps/crawler/data/boards.csv", [], ["other,careers,https://other.example,sitemap,,skip,"]) },
    { diff: "" },
  ]) {
    const result = runCompanyPrLabeler(options.diff ?? reconfigurationDiff, {
      ...options, branch: "fix-crawler/example",
    });
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.outputs, /^labels=review-code$/m, result.stdout);
  }
});

function runCompanyPrSelector(pages, options = {}) {
  const dir = mkdtempSync(join(tmpdir(), "select-company-prs-"));
  const output = join(dir, "output");
  const eventPath = join(dir, "event.json");
  const gh = join(dir, "gh");
  writeFileSync(eventPath, JSON.stringify(options.payload ?? {}));
  writeFileSync(gh, `#!/bin/sh
test "$1 $2" = "api --paginate" || exit 4
printf '%s\n' "$MOCK_PAGES"
exit "$MOCK_STATUS"
`);
  chmodSync(gh, 0o755);
  const result = spawnSync("bash", [".github/scripts/select-company-prs.sh"], {
    encoding: "utf8",
    env: {
      ...process.env,
      PATH: `${dir}:${process.env.PATH}`,
      GH_TOKEN: "fake", REPO: "colophon-group/jobseek",
      RUNNER_TEMP: dir, GITHUB_OUTPUT: output,
      GITHUB_EVENT_PATH: eventPath,
      EVENT_NAME: options.event ?? "schedule", INPUT_PR: options.pr ?? "",
      MOCK_PAGES: pages.map((page) => JSON.stringify(page)).join("\n"),
      MOCK_STATUS: String(options.status ?? 0),
    },
  });
  const outputs = existsSync(output) ? readFileSync(output, "utf8") : "";
  rmSync(dir, { recursive: true, force: true });
  return { ...result, outputs };
}

test("company queue selection paginates and includes config reconfiguration branches", () => {
  const pr = (number, branch, extra = {}) => ({
    number, draft: false, base: { ref: "main" },
    head: { ref: branch, repo: { full_name: "colophon-group/jobseek" } },
    ...extra,
  });
  const pages = [
    Array.from({ length: 100 }, (_, i) => pr(1000 + i, "dependabot/package")),
    [pr(1, "add-company/old"), pr(2, "fix-crawler/example"),
      pr(3, "add-company/draft", { draft: true }),
      pr(4, "fix-crawler/fork", { head: { ref: "fix-crawler/fork", repo: { full_name: "external/jobseek" } } }),
      pr(5, "add-company/other-base", { base: { ref: "other" } })],
  ];
  const result = runCompanyPrSelector(pages, { event: "schedule" });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout, "1\n2\n");
  assert.match(result.outputs, /^count=2$/m);
});

test("company PR and check events target their own PR", () => {
  const opened = runCompanyPrSelector([], {
    event: "pull_request_target", status: 1,
    payload: { pull_request: { number: 123 } },
  });
  assert.equal(opened.status, 0, opened.stderr);
  assert.equal(opened.stdout, "123\n");

  const checked = runCompanyPrSelector([], {
    event: "workflow_run", status: 1,
    payload: { workflow_run: { pull_requests: [{ number: 321 }] } },
  });
  assert.equal(checked.status, 0, checked.stderr);
  assert.equal(checked.stdout, "321\n");

  const dispatched = runCompanyPrSelector([[{
    number: 456, draft: false, base: { ref: "main" },
    head: { ref: "add-company/example", repo: { full_name: "colophon-group/jobseek" } },
  }]], {
    event: "workflow_run",
    payload: { workflow_run: { pull_requests: [], head_branch: "add-company/example",
      head_repository: { full_name: "colophon-group/jobseek" } } },
  });
  assert.equal(dispatched.status, 0, dispatched.stderr);
  assert.equal(dispatched.stdout, "456\n");

  const unrelated = runCompanyPrSelector([], {
    event: "workflow_run", status: 1,
    payload: { workflow_run: { pull_requests: [], head_branch: "main",
      head_repository: { full_name: "colophon-group/jobseek" } } },
  });
  assert.equal(unrelated.status, 0, unrelated.stderr);
  assert.equal(unrelated.stdout, "");
});

test("company queue manual retry validates the PR and listing failures fail closed", () => {
  const target = runCompanyPrSelector([], { event: "workflow_dispatch", pr: "123" });
  assert.equal(target.status, 0, target.stderr);
  assert.equal(target.stdout, "123\n");
  const invalid = runCompanyPrSelector([], { event: "workflow_dispatch", pr: "123oops" });
  assert.notEqual(invalid.status, 0);
  const failed = runCompanyPrSelector([], { status: 1 });
  assert.notEqual(failed.status, 0);
  assert.equal(failed.outputs, "");
});

test("CodeQL skips full analysis for non-code pull requests", () => {
  const changesJob = workflowJobBlock(codeqlWorkflow, "changes");
  assert.match(codeqlWorkflow, /pull_request:\n    branches: \[main\]\n    paths-ignore:/);
  assert.match(changesJob, /name: Detect CodeQL changes/);
  assert.match(changesJob, /id: manual-pr/);
  assert.match(changesJob, /\.github\/scripts\/classify-pr-paths\.sh/);
  assert.match(changesJob, /uses: dorny\/paths-filter@ceb8a2b8f2d89434be7ff52d3de7ec3738c5cc9d # v4\.0\.3/);
  assert.match(changesJob, /predicate-quantifier: every/);
  assert.match(changesJob, /codeql:\n(?:              - .+\n)+/);

  for (const pattern of [
    "'!**/*.md'",
    "'!docs/**'",
    "'!.github/dependabot.yml'",
    "'!.github/dependabot.yaml'",
    "'!.github/ISSUE_TEMPLATE/**'",
    "'!.github/DISCUSSION_TEMPLATE/**'",
    "'!apps/crawler/data/**'",
    "'!apps/crawler/traces/**'",
    "'!apps/crawler/tests/lightpanda/fixtures/census.json'",
    "'!apps/crawler/VERSION'",
  ]) {
    assert.ok(changesJob.includes(pattern), `missing CodeQL filter pattern ${pattern}`);
  }

  const analyzeJob = workflowJobBlock(codeqlWorkflow, "analyze");
  assert.match(analyzeJob, /name: Analyze \(\$\{\{ matrix\.language \}\}\)/);
  assert.match(analyzeJob, /needs: changes/);
  assert.doesNotMatch(analyzeJob, /\n    if: needs\.changes\.outputs\.codeql/);
  assert.match(analyzeJob, /name: Skip CodeQL analysis for non-code PR/);
  assert.match(analyzeJob, /if: needs\.changes\.outputs\.codeql != 'true'/);
  assert.match(analyzeJob, /Initialize CodeQL[\s\S]*if: needs\.changes\.outputs\.codeql == 'true'/);
  assert.match(analyzeJob, /Perform CodeQL Analysis[\s\S]*if: needs\.changes\.outputs\.codeql == 'true'/);
});

test("Dependabot updates and groups the pnpm workspace from its root", () => {
  const npmConfig = dependabotConfig.match(
    /  - package-ecosystem: "npm"\n([\s\S]*?)(?=\n  - package-ecosystem:)/,
  )?.[1];

  assert.ok(npmConfig, "missing npm Dependabot configuration");
  assert.match(npmConfig, /^    directory: "\/"$/m);
  assert.doesNotMatch(npmConfig, /^    directories:/m);
  assert.doesNotMatch(npmConfig, /exclude-paths:/);
  assert.match(
    npmConfig,
    /security-updates:\n        applies-to: "security-updates"\n        patterns:\n          - "\*"/,
  );
  assert.match(npmConfig, /next-react:\n        applies-to: "version-updates"/);
  assert.match(npmConfig, /test-tooling:\n        applies-to: "version-updates"/);
  assert.match(
    npmConfig,
    /workspace-dependencies:\n        applies-to: "version-updates"\n        patterns:\n          - "\*"\n        # Keep the catch-all as one reviewable workspace update\./,
  );
  assert.doesNotMatch(npmConfig, /group-by: "dependency-name"/);
});

test("Dependabot suppresses CairoSVG updates at both LGPL-gated lockfiles", () => {
  for (const directory of ["/apps/crawler", "/apps/crawler/ws-package"]) {
    const escapedDirectory = directory.replaceAll("/", "\\/");
    const uvConfig = dependabotConfig.match(
      new RegExp(
        `  - package-ecosystem: "uv"\\n([\\s\\S]*?directory: "${escapedDirectory}"[\\s\\S]*?)(?=\\n  - package-ecosystem:)`,
      ),
    )?.[1];

    assert.ok(uvConfig, `missing uv Dependabot configuration for ${directory}`);
    assert.match(uvConfig, /ignore:\n[\s\S]*- dependency-name: "cairosvg"/);
  }
});

test("the pnpm workspace has one JavaScript lockfile authority", () => {
  assert.equal(existsSync("pnpm-lock.yaml"), true);
  assert.equal(existsSync("apps/trace-viewer/package-lock.json"), false);
});

test("dependency review scopes the sharp libvips license exception", () => {
  const dependencyReviewJob = workflowJobBlock(workflow, "dependency-review");

  assert.match(
    dependencyReviewJob,
    /deny-licenses: .*LGPL-2\.0, LGPL-2\.1, LGPL-3\.0/,
  );
  for (const platform of [
    "darwin-arm64",
    "darwin-x64",
    "linux-arm",
    "linux-arm64",
    "linux-ppc64",
    "linux-riscv64",
    "linux-s390x",
    "linux-x64",
    "linuxmusl-arm64",
    "linuxmusl-x64",
  ]) {
    assert.match(
      dependencyReviewJob,
      new RegExp(`pkg:npm/@img/sharp-libvips-${platform}`),
    );
  }
  assert.doesNotMatch(dependencyReviewJob, /allow-licenses:/);
});

test("main branch ruleset requires CI and the crawler deployment gate", () => {
  assert.equal(mainStrictGateRuleset.name, "main-strict-gate");
  assert.equal(
    mainStrictGateRuleset.rules.some((rule) => rule.type === "code_scanning"),
    false,
  );

  const statusRule = mainStrictGateRuleset.rules.find(
    (rule) => rule.type === "required_status_checks",
  );
  assert.ok(statusRule, "main-strict-gate should require status checks");
  assert.equal(statusRule.parameters.strict_required_status_checks_policy, false);
  const contexts = statusRule.parameters.required_status_checks.map(
    (check) => check.context,
  );

  assert.deepEqual(contexts, ["Required CI", "Crawler Deploy Gate"]);
  for (const check of statusRule.parameters.required_status_checks) {
    assert.equal(Object.hasOwn(check, "integration_id"), false);
  }
});

test("crawler deploy gate runs trusted from main after every CI run", () => {
  assert.match(crawlerDeployGateWorkflow, /workflow_dispatch:/);
  assert.doesNotMatch(crawlerDeployGateWorkflow, /inputs\.pr/);
  assert.doesNotMatch(crawlerDeployGateWorkflow, /pull_request_target/);
  assert.doesNotMatch(crawlerDeployGateWorkflow, /github\.event\.workflow_run/);
  assert.doesNotMatch(crawlerDeployGateWorkflow, /github\.event\.pull_request/);
  assert.doesNotMatch(crawlerDeployGateWorkflow, /github\.head_ref/);
  assert.match(
    crawlerDeployGateWorkflow,
    /\n  workflow_run:\n    workflows: \["CI"\]\n    types: \[requested, completed\]\n/,
  );
  assert.match(crawlerDeployGateWorkflow, /github\.event_name == 'workflow_run'/);
  assert.match(crawlerDeployGateWorkflow, /issues:/);
  assert.match(crawlerDeployGateWorkflow, /deployment-hold:crawler/);
  assert.match(crawlerDeployGateWorkflow, /permissions: \{\}/);
  assert.match(
    crawlerDeployGateWorkflow,
    /if \[\[ "\$GITHUB_REF" != refs\/heads\/main \]\]; then[\s\S]*?exit 1\n[\s\S]*?- name: Check out the trusted workflow revision/,
  );
  assert.match(
    crawlerDeployGateWorkflow,
    /ref: \$\{\{ github\.workflow_sha \}\}/,
  );
  assert.match(crawlerDeployGateWorkflow, /persist-credentials: false/);
  assert.match(crawlerDeployGateWorkflow, /statuses: write/);
  assert.match(crawlerDeployGateWorkflow, /group: crawler-deploy-gate-status-writer/);
  assert.match(crawlerDeployGateWorkflow, /cancel-in-progress: false/);
  assert.match(crawlerDeployGateWorkflow, /Re-evaluate every open PR at its exact head/);
  assert.match(crawlerDeployGateWorkflow, /reconcile-crawler-deploy-gate\.sh/);
  assert.match(reconcileCrawlerDeployGateScript, /statuses\/\$head_sha/);
  assert.match(reconcileCrawlerDeployGateScript, /context="Crawler Deploy Gate"/);
  assert.match(reconcileCrawlerDeployGateScript, /state=failure/);
  assert.match(reconcileCrawlerDeployGateScript, /read_gh pr view "\$pr"/);
  assert.match(reconcileCrawlerDeployGateScript, /context\(name: "Crawler Deploy Gate"\)/);
  assert.doesNotMatch(reconcileCrawlerDeployGateScript, /statusCheckRollup/);
  assert.match(
    reconcileCrawlerDeployGateScript,
    /Draft PR; no merge authority is granted/,
  );
  assert.match(crawlerDeployGateScript, /\.previous_filename \/\/ empty/);
  assert.match(crawlerDeployGateScript, /deployment-hold:crawler/);
});

test("crawler deploy gate follows the CI workflow by its exact name", () => {
  const ciName = workflow.match(/^name: (.+)$/m)?.[1];
  const followed = crawlerDeployGateWorkflow.match(
    /\n  workflow_run:\n    workflows: \[(.+)\]\n/,
  )?.[1];
  assert.ok(ciName, "ci.yml must declare a workflow name");
  assert.ok(followed, "crawler deploy gate must follow a workflow_run list");
  assert.deepEqual(JSON.parse(`[${followed}]`), [ciName]);
});

test("crawler deploy gate grants no authority or API access while draft", () => {
  const result = runCrawlerDeployGate({
    draft: true,
    files: ["apps/crawler/src/core/monitor.py"],
    holds: [{ number: 6632, title: "capacity", url: "https://example.test/6632" }],
  });

  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /draft; no merge authority is granted/);
  assert.equal(result.calls, "");
});

test("crawler deploy gate blocks ready runtime changes during a hold", () => {
  const result = runCrawlerDeployGate({
    files: ["apps/crawler/src/core/monitor.py"],
    holds: [{ number: 6632, title: "Typesense capacity", url: "https://example.test/6632" }],
  });

  assert.equal(result.status, 1);
  assert.match(result.stderr, /changes crawler runtime paths while deployment is held/);
  assert.match(result.stderr, /#6632 Typesense capacity/);
  assert.match(result.calls, /pulls\/123\/files\?per_page=100/);
  assert.match(result.calls, /issue list.*deployment-hold:crawler/);
});

test("crawler deploy gate fails closed when PR file classification fails", () => {
  const result = runCrawlerDeployGate({ fileApiStatus: 1 });

  assert.equal(result.status, 1);
  assert.match(result.stderr, /could not classify files for PR #123/);
  assert.doesNotMatch(result.stdout, /does not trigger/);
  assert.doesNotMatch(result.calls, /issue list/);
});

test("crawler deploy gate mirrors runtime deploy path exclusions", () => {
  const excluded = runCrawlerDeployGate({
    files: [
      "apps/crawler/data/companies.csv",
      "apps/crawler/data/images/example/logo.png",
      "apps/crawler/traces/example.json",
      "apps/crawler/tests/lightpanda/fixtures/census.json",
      "apps/crawler/ws-package/README.txt",
      "apps/crawler/docs/nested.md",
    ],
    holds: [{ number: 6632, title: "capacity", url: "https://example.test/6632" }],
  });
  const taxonomy = runCrawlerDeployGate({
    files: ["apps/crawler/data/technologies.csv"],
    holds: [{ number: 6632, title: "capacity", url: "https://example.test/6632" }],
  });

  assert.equal(excluded.status, 0, excluded.stderr);
  assert.match(excluded.stdout, /does not trigger the crawler runtime deployment/);
  assert.doesNotMatch(excluded.calls, /issue list/);
  assert.equal(taxonomy.status, 1);
});

test("crawler deploy gate classifies every explicit deploy self-trigger as active", () => {
  for (const file of [
    ".github/scripts/resolve-crawler-deploy-revisions.sh",
    "scripts/derive-crawler-build-version.mjs",
  ]) {
    const result = runCrawlerDeployGate({
      files: [file],
      holds: [
        { number: 6632, title: "capacity", url: "https://example.test/6632" },
      ],
    });

    assert.equal(result.status, 1, `${file}: ${result.stderr}`);
    assert.match(result.calls, /issue list.*deployment-hold:crawler/);
  }
});

test("crawler deploy gate classifies pure runtime-v1 diffs as active", () => {
  for (const files of [
    ["apps/crawler/contracts/go.mod"],
    ["apps/crawler/contracts/go.sum"],
    ["apps/crawler/contracts/v1/runtime.proto"],
    [
      "apps/crawler/contracts/v1/old-name.proto",
      "apps/crawler/contracts/v1/new-name.proto",
    ],
  ]) {
    const result = runCrawlerDeployGate({
      files,
      holds: [
        { number: 6632, title: "capacity", url: "https://example.test/6632" },
      ],
    });
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.calls, /issue list.*deployment-hold:crawler/);
  }
});

test("crawler deploy gate rejects an empty changed-path set", () => {
  const result = runCrawlerDeployGate({ files: [] });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /returned no paths/);
  assert.doesNotMatch(result.calls, /issue list/);
});

test("crawler deploy gate keeps runtime mixtures and renames strict", () => {
  for (const files of [
    [
      "apps/crawler/contracts/v1/runtime.proto",
      "apps/crawler/src/cli.py",
    ],
    [
      "apps/crawler/contracts/v1/runtime.proto",
      "apps/crawler/Dockerfile",
    ],
    [
      "apps/crawler/src/old.py",
      "apps/crawler/contracts/v1/old.py",
    ],
    [
      "apps/crawler/contracts/v1/new.py",
      "apps/crawler/src/new.py",
    ],
    [
      "apps/crawler/contracts/v1/runtime.proto",
      "apps/crawler/VERSION",
    ],
    ["apps/crawler/contracts/v2/runtime.proto"],
  ]) {
    const result = runCrawlerDeployGate({
      files,
      holds: [
        { number: 6632, title: "capacity", url: "https://example.test/6632" },
      ],
    });
    assert.equal(result.status, 1, `${files.join(", ")}: ${result.stderr}`);
    assert.match(result.calls, /issue list.*deployment-hold:crawler/);
  }
});

test("crawler deploy gate no longer exempts the former #8071 policy bridge", () => {
  const policyFiles = [
    ".github/scripts/check-crawler-deploy-gate.sh",
    ".github/workflows/deploy-ats-inventory.yml",
    ".github/workflows/deploy-crawler-browser.yml",
    "apps/crawler/tests/test_ats_inventory_deployment.py",
    "scripts/check-crawler-version.mjs",
    "scripts/ci-workflow.test.mjs",
    "scripts/crawler-runtime-contract.test.mjs",
    "scripts/crawler-version.test.mjs",
    "scripts/derive-crawler-runtime-contract.mjs",
  ];
  const exact = runCrawlerDeployGate({
    files: policyFiles,
    holds: [
      { number: 6632, title: "capacity", url: "https://example.test/6632" },
    ],
  });
  const mixed = runCrawlerDeployGate({
    files: [...policyFiles, "apps/crawler/src/cli.py"],
    holds: [
      { number: 6632, title: "capacity", url: "https://example.test/6632" },
    ],
  });

  assert.equal(exact.status, 1, exact.stderr);
  assert.match(exact.calls, /issue list.*deployment-hold:crawler/);
  assert.equal(mixed.status, 1, mixed.stderr);
  assert.match(mixed.calls, /issue list.*deployment-hold:crawler/);
});

test("crawler deploy gate blocks a runtime file renamed into an excluded path", () => {
  const result = runCrawlerDeployGate({
    // The GitHub files query emits both filename and previous_filename.
    files: [
      "apps/crawler/data/archive/monitor.py",
      "apps/crawler/src/core/monitor.py",
    ],
    holds: [{ number: 6632, title: "capacity", url: "https://example.test/6632" }],
  });

  assert.equal(result.status, 1);
  assert.match(result.stderr, /apps\/crawler\/src\/core\/monitor\.py/);
});

test("production renderer paths honor crawler deployment holds", () => {
  for (const file of [
    "apps/lightpanda/main.go",
    "deploy/lightpanda-renderer/install-host.sh",
    ".github/workflows/lightpanda-renderer.yml",
    ".github/workflows/deploy-lightpanda-renderer.yml",
  ]) {
    const result = runCrawlerDeployGate({ files: [file], holds: [{ number: 42, title: "runtime held", url: "https://example.test/hold" }] });
    assert.notEqual(result.status, 0, `${file} must honor the deployment hold`);
  }
});

test("crawler deploy gate permits a ready runtime change when holds are clear", () => {
  const result = runCrawlerDeployGate({
    files: ["scripts/derive-crawler-runtime-contract.mjs"],
    holds: [],
  });

  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /no deployment hold is active/);
});

test("draft and hold transitions replace a prior ready success with failure", () => {
  const ready = runCrawlerDeployReconciler();
  const priorReady = [{
    context: "Crawler Deploy Gate",
    state: "success",
    description: "No crawler deployment hold applies",
  }];
  const draft = runCrawlerDeployReconciler({ isDraft: true, statuses: priorReady });
  const readyDuringHold = runCrawlerDeployReconciler({
    holds: [{ number: 6632, title: "capacity", url: "https://example.test/6632" }],
    statuses: priorReady,
  });

  assert.equal(ready.status, 0, ready.stderr);
  assert.match(ready.calls, /statuses\/a{40}.*-f state=success/);
  assert.equal(draft.status, 0, draft.stderr);
  assert.match(draft.calls, /statuses\/a{40}.*-f state=failure/);
  assert.doesNotMatch(draft.calls, /pulls\/123\/files/);
  assert.equal(readyDuringHold.status, 0, readyDuringHold.stderr);
  assert.match(readyDuringHold.calls, /statuses\/a{40}.*-f state=failure/);
});

test("crawler gate does not repost an unchanged status", () => {
  const result = runCrawlerDeployReconciler({
    statuses: [{
      context: "Crawler Deploy Gate",
      state: "success",
      description: "No crawler deployment hold applies",
    }],
  });

  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /gate unchanged/);
  assert.doesNotMatch(result.calls, /\/statuses\//);
  assert.doesNotMatch(result.calls, /pr view/);
  assert.doesNotMatch(result.calls, /\/pulls\/|\/commits\//);
  assert.equal((result.calls.match(/issue list/g) ?? []).length, 1);
});

test("crawler gate skips file classification for a new ready PR when no hold exists", () => {
  const result = runCrawlerDeployReconciler();

  assert.equal(result.status, 0, result.stderr);
  assert.match(result.calls, /statuses\/a{40}.*-f state=success/);
  assert.doesNotMatch(result.calls, /\/pulls\//);
});

test("crawler gate dispatch sweeps all pages if a hold event was replaced", () => {
  const result = runCrawlerDeployReconciler({
    pageSize: 1,
    prs: [
      { number: 123, isDraft: false, headRefOid: "a".repeat(40) },
      { number: 456, isDraft: false, headRefOid: "b".repeat(40) },
    ],
  });

  assert.equal(result.status, 0, result.stderr);
  assert.match(result.calls, /api graphql --paginate --slurp/);
  assert.match(result.calls, /pr view 123/);
  assert.match(result.calls, /pr view 456/);
  assert.match(result.calls, /statuses\/a{40}.*-f state=success/);
  assert.match(result.calls, /statuses\/b{40}.*-f state=success/);
});

test("crawler gate retries a failed listing without using its partial output", () => {
  const result = runCrawlerDeployReconciler({ failedListReads: 1 });

  assert.equal(result.status, 0, result.stderr);
  assert.equal((result.calls.match(/^api graphql /gm) ?? []).length, 2);
  assert.match(result.calls, /statuses\/a{40}.*-f state=success/);
});

test("crawler gate writes no statuses when the listing is incomplete or retry attempts run out", () => {
  for (const [options, reads, error] of [
    [{ incompleteList: true }, 1, /malformed or incomplete JSON/],
    [{ failedListReads: 4 }, 3, /could not list open pull requests/],
  ]) {
    const result = runCrawlerDeployReconciler(options);

    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, error);
    assert.equal((result.calls.match(/^api graphql /gm) ?? []).length, reads);
    assert.doesNotMatch(result.calls, /pr view|issue list|\/statuses\//);
  }
});

test("crawler gate refreshes a listed success from a different head or repository", () => {
  for (const override of [
    { listedStatusHead: "b".repeat(40) },
    { listedStatusRepo: "contributor/jobseek" },
  ]) {
    const result = runCrawlerDeployReconciler({
      prs: [{
        number: 123,
        isDraft: false,
        headRefOid: "a".repeat(40),
        listedGateState: "SUCCESS",
        ...override,
      }],
    });

    assert.equal(result.status, 0, result.stderr);
    assert.match(result.calls, /pr view 123/);
    assert.match(result.calls, /statuses\/a{40}.*-f state=success/);
    assert.doesNotMatch(result.calls, /statuses\/b{40}/);
  }
});

test("crawler gate does not write status after a head or draft transition", () => {
  for (const finalPrOverride of [
    { state: "OPEN", isDraft: false, headRefOid: "b".repeat(40) },
    { state: "OPEN", isDraft: true, headRefOid: "a".repeat(40) },
  ]) {
    const result = runCrawlerDeployReconciler({ finalPrOverride });

    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /changed before gate status write/);
    assert.doesNotMatch(result.calls, /\/statuses\//);
  }
});

test("crawler gate fails closed when a deployment hold opens before status write", () => {
  const result = runCrawlerDeployReconciler({
    lateHolds: [{ number: 6632, title: "capacity", url: "https://example.test/6632" }],
  });

  assert.equal(result.status, 0, result.stderr);
  assert.match(result.calls, /statuses\/a{40}.*-f state=failure/);
  assert.doesNotMatch(result.calls, /statuses\/a{40}.*-f state=success/);
});

test("a stale queued evaluator converges every PR to the current hold state", () => {
  const result = runCrawlerDeployReconciler({
    holds: [{ number: 6632, title: "capacity", url: "https://example.test/6632" }],
    prs: [
      { number: 123, isDraft: false, headRefOid: "a".repeat(40) },
      { number: 456, isDraft: false, headRefOid: "b".repeat(40) },
    ],
  });

  assert.equal(result.status, 0, result.stderr);
  assert.match(result.calls, /statuses\/a{40}.*-f state=failure/);
  assert.match(result.calls, /statuses\/b{40}.*-f state=failure/);
  assert.equal((result.calls.match(/issue list/g) ?? []).length, 3);
});

test("workflow-dispatched CI publishes the Required CI status context", () => {
  const requiredCiJob = jobBlock("required-ci");
  assert.match(requiredCiJob, /permissions:\n      statuses: write/);
  assert.match(requiredCiJob, /INPUT_PR: \$\{\{ github\.event\.inputs\.pr \|\| '' \}\}/);
  assert.match(requiredCiJob, /if \[\[ "\$EVENT_NAME" == "workflow_dispatch" && -n "\$INPUT_PR" \]\]/);
  assert.match(requiredCiJob, /repos\/\$GITHUB_REPOSITORY\/statuses\/\$GITHUB_SHA/);
  assert.match(requiredCiJob, /-f context="Required CI"/);
  assert.match(requiredCiJob, /exit "\$status"/);
});

test("CI runs Typesense E2E suites against a service container", () => {
  const webJob = jobBlock("test-web-typesense-e2e");
  assert.match(webJob, /services:\n      typesense:/);
  assert.match(webJob, /image: mirror\.gcr\.io\/typesense\/typesense:27\.1@sha256:5c12af89130b8ee0be11541321ba8a3a7c7a538d7c6cd95e0409dc2d75ca6455/);
  assert.match(webJob, /options: --tmpfs \/data:rw/);
  assert.match(webJob, /TYPESENSE_API_KEY: local_dev_typesense_key/);
  assert.match(webJob, /TYPESENSE_DATA_DIR: \/data/);
  assert.match(webJob, /REQUIRE_TYPESENSE_E2E: "true"/);
  assert.match(webJob, /name: Wait for Typesense[\s\S]*curl -fsS http:\/\/localhost:8108\/health/);
  assert.match(
    webJob,
    /pnpm --filter @jobseek\/web exec vitest run src\/lib\/search\/__tests__\/typesense\.e2e\.test\.ts/,
  );

  const crawlerJob = jobBlock("test-crawler-typesense-e2e");
  assert.match(crawlerJob, /services:\n      typesense:/);
  assert.match(crawlerJob, /image: mirror\.gcr\.io\/typesense\/typesense:27\.1@sha256:5c12af89130b8ee0be11541321ba8a3a7c7a538d7c6cd95e0409dc2d75ca6455/);
  assert.match(crawlerJob, /options: --tmpfs \/data:rw/);
  assert.match(crawlerJob, /TYPESENSE_DATA_DIR: \/data/);
  assert.match(crawlerJob, /TYPESENSE_OPERATIONS_KEY: local_dev_typesense_key/);
  assert.match(crawlerJob, /REQUIRE_TYPESENSE_E2E: "true"/);
  assert.match(
    crawlerJob,
    /name: Wait for Typesense[\s\S]*curl -fsS http:\/\/localhost:8108\/health/,
  );
  assert.match(crawlerJob, /name: Build Go Typesense schema runtime/);
  assert.match(crawlerJob, /go build -trimpath -o "\$RUNNER_TEMP\/jobseek-go-bin\/go-typesense-exporter" \./);
  assert.match(crawlerJob, /uv run python \.\.\/\.\.\/scripts\/typesense-setup\.py --force/);
  assert.match(crawlerJob, /uv run pytest tests\/e2e\/test_typesense_indexing\.py -v/);
});

test("Typesense credentials are separated by consumer and host promotion is manual", () => {
  assert.match(
    deployTypesenseHostWorkflow,
    /pull_request:\n    branches: \[main\]\n    paths:/,
  );
  assert.match(
    deployCrawlerWorkflow,
    /TYPESENSE_OPERATIONS_KEY: \$\{\{ secrets\.TYPESENSE_OPERATIONS_KEY \}\}/,
  );
  assert.doesNotMatch(deployCrawlerWorkflow, /TYPESENSE_ADMIN_KEY/);
  assert.match(
    deployDataBackupsWorkflow,
    /JOBSEEK_TYPESENSE_BACKUP_KEY: \$\{\{ matrix\.service == 'typesense' && secrets\.TYPESENSE_BACKUP_KEY \|\| '' \}\}/,
  );
  assert.match(
    deployTypesenseHostWorkflow,
    /TYPESENSE_BOOTSTRAP_KEY: \$\{\{ secrets\.TYPESENSE_BOOTSTRAP_KEY \}\}/,
  );
  assert.match(
    deployTypesenseHostWorkflow,
    /CLOUDFLARE_TUNNEL_TOKEN: \$\{\{ secrets\.CLOUDFLARE_TUNNEL_TOKEN \}\}/,
  );
  assert.doesNotMatch(
    deployTypesenseHostWorkflow,
    /envs: [^\n]*TYPESENSE_BOOTSTRAP_KEY[^\n]*CLOUDFLARE_TUNNEL_TOKEN|envs: [^\n]*CLOUDFLARE_TUNNEL_TOKEN[^\n]*TYPESENSE_BOOTSTRAP_KEY/,
  );
  assert.match(
    deployTypesenseHostWorkflow,
    /deploy:\n    if: github\.event_name == 'workflow_dispatch'/,
  );
  assert.match(
    deployTypesenseHostWorkflow,
    /--config=\/run\/secrets\/typesense-server\.ini/,
  );
  assert.match(
    deployTypesenseHostWorkflow,
    /-p 127\.0\.0\.1:18108:8108[\s\S]*http:\/\/127\.0\.0\.1:18108\/health/,
  );
  assert.match(deployTypesenseHostWorkflow, /echo '\[server\]'/);
  assert.match(
    deployTypesenseHostWorkflow,
    /--ulimit nofile=65536:65536[\s\S]*--log-opt max-size=50m[\s\S]*--log-opt max-file=3/,
  );
  assert.match(
    deployTypesenseHostWorkflow,
    /\.State\.Status[\s\S]*docker logs "\$container"[\s\S]*docker inspect "\$container"/,
  );
  assert.match(
    deployTypesenseHostWorkflow,
    /cleanup\(\)[\s\S]*docker rm -f "\$container"[\s\S]*sudo rm -rf -- "\$root"/,
  );
  assert.doesNotMatch(
    deployTypesenseHostWorkflow,
    /--api-key[= ]\$\{\{/,
  );
});

test("broad CI test jobs exclude service-backed Typesense E2E suites", () => {
  const webJob = jobBlock("test-web");
  assert.match(
    webJob,
    /pnpm --filter @jobseek\/web exec vitest run[\s\S]*--exclude src\/lib\/search\/__tests__\/typesense\.e2e\.test\.ts/,
  );
  assert.match(webJob, /pnpm --filter @jobseek\/trace-viewer test/);
  assert.match(webJob, /pnpm --filter @jobseek\/trace-viewer build/);

  const crawlerJob = jobBlock("test-crawler");
  assert.match(crawlerJob, /uv run pytest tests\/ -v --ignore=tests\/e2e\/test_typesense_indexing\.py/);

  const coverageWebJob = jobBlock("coverage-web");
  assert.match(
    coverageWebJob,
    /pnpm --filter @jobseek\/web exec vitest run[\s\S]*--config vitest\.coverage\.config\.ts[\s\S]*--exclude src\/lib\/search\/__tests__\/typesense\.e2e\.test\.ts/,
  );
});

test("crawler compatibility checks out authenticated prior-main history", () => {
  const crawlerJob = jobBlock("test-crawler");
  assert.match(
    crawlerJob,
    /actions\/checkout@[0-9a-f]+[^\n]*\n\s+with:\n\s+fetch-depth: 0/,
  );
});

test("Required CI gates Typesense E2E jobs", () => {
  assert.match(workflow, /needs:[\s\S]*- test-web-typesense-e2e/);
  assert.match(workflow, /needs:[\s\S]*- test-crawler-typesense-e2e/);
  assert.match(workflow, /"test-web-typesense-e2e"/);
  assert.match(workflow, /"test-crawler-typesense-e2e"/);
});

test("Required CI gates PostgreSQL reconciliation and sampling E2E", () => {
  const postgresJob = jobBlock("test-crawler-postgres-cdc-e2e");

  assert.match(workflow, /needs:[\s\S]*- test-crawler-postgres-cdc-e2e/);
  assert.match(workflow, /"test-crawler-postgres-cdc-e2e"/);
  assert.match(
    postgresJob,
    /uv run pytest[\s\S]*tests\/e2e\/test_postgres_cdc_commit_order\.py/,
  );
  assert.match(
    postgresJob,
    /tests\/e2e\/test_labeller_sampling_plan\.py[\s\S]*-v/,
  );
});

test("CI setup-uv steps cache uv downloads by crawler lockfile", () => {
  const blocks = setupUvBlocks(workflow);
  assert.ok(blocks.length > 0, "CI should use setup-uv");

  for (const block of blocks) {
    assert.match(block, /enable-cache: true/);
    assert.match(block, /prune-cache: true/);
    assert.match(block, /cache-dependency-glob: "apps\/crawler\/uv\.lock"/);
  }
});

test("pull_request_target image uploads disable the uv cache", () => {
  const blocks = setupUvBlocks(uploadCompanyImagesWorkflow);
  assert.ok(blocks.length > 0, "upload-company-images should use setup-uv");

  for (const block of blocks) {
    assert.match(block, /enable-cache: false/);
    assert.doesNotMatch(block, /prune-cache|cache-dependency-glob/);
  }
});

test("MCP publish workflow caches the pnpm store", () => {
  assert.match(
    publishMcpServerWorkflow,
    /pnpm\/action-setup@ea17c68df8912ef543352723c149a84f56e3d413 # v6\.1\.0[\s\S]*actions\/setup-node@820762786026740c76f36085b0efc47a31fe5020 # v6/,
  );
  assert.match(publishMcpServerWorkflow, /cache: pnpm/);
  assert.match(publishMcpServerWorkflow, /cache-dependency-path: pnpm-lock\.yaml/);
});

test("MCP publish workflow uses npm trusted publishing", () => {
  assert.match(publishMcpServerWorkflow, /id-token: write/);
  assert.match(
    publishMcpServerWorkflow,
    /npm install --global npm@11\.19\.0/,
  );
  assert.match(publishMcpServerWorkflow, /npm publish --access public/);
  assert.doesNotMatch(publishMcpServerWorkflow, /NPM_TOKEN|NODE_AUTH_TOKEN/);
  assert.doesNotMatch(
    publishMcpServerWorkflow,
    /npm view @jseek\/mcp-server version[^\n]*\|\|/,
  );
});
