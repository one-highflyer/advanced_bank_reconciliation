import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { analyzeCommits } from "@semantic-release/commit-analyzer";
import changelog from "@semantic-release/changelog";
import gitPlugin from "@semantic-release/git";
import { load } from "js-yaml";
import { canRelease, releasePlan } from "./release.mjs";
import version from "./version.cjs";

const config = JSON.parse(readFileSync(".releaserc", "utf8"));
const options = (name) => config.plugins.find((plugin) => plugin[0] === name)[1];
const versionFile = "advanced_bank_reconciliation/__init__.py";
const logger = { log() {} };
const env = {
  GITHUB_REPOSITORY: "one-highflyer/advanced_bank_reconciliation",
  GITHUB_REF: "refs/heads/main",
  GITHUB_SHA: "a".repeat(40),
  RELEASE_TESTED_SHA: "a".repeat(40),
};

test("only the release caller maps the public App key", () => {
  const ci = load(readFileSync(".github/workflows/ci.yml", "utf8")).jobs.tests;
  const release = load(readFileSync(".github/workflows/release.yml", "utf8")).jobs.release;
  assert.equal(ci.secrets, undefined);
  assert.deepEqual(release.secrets, {
    HF_PUBLIC_RELEASE_APP_PRIVATE_KEY: "${{ secrets.HF_PUBLIC_RELEASE_APP_PRIVATE_KEY }}",
  });
  assert.equal(release.uses.split("@")[1], ci.uses.split("@")[1]);
});

test("only the tested main commit in this repository can publish", () => {
  for (const change of [
    { GITHUB_REPOSITORY: "fork/advanced_bank_reconciliation" },
    { GITHUB_REF: "refs/heads/topic" },
    { GITHUB_SHA: "" },
    { RELEASE_TESTED_SHA: "" },
    { RELEASE_TESTED_SHA: "b".repeat(40) },
  ]) {
    assert.throws(() => canRelease({ ...env, ...change }, assert.fail), /verified main/);
  }
  const commands = {
    branch: "main",
    status: "",
    "rev-parse": env.GITHUB_SHA,
    "ls-remote": env.GITHUB_SHA + "\trefs/heads/main",
  };
  const check = (changes) => canRelease(env, (cmd) => ({ ...commands, ...changes })[cmd]);
  assert.equal(check({}), true);
  assert.equal(check({ "ls-remote": "b".repeat(40) }), false);
  assert.equal(check({ "rev-parse": "b".repeat(40) }), false);
  assert.throws(() => check({ branch: "other" }), /clean checkout/);
  assert.throws(() => check({ status: " M CHANGELOG.md" }), /clean checkout/);
});

test("GitHub releases need no issue, pull request or npm write access", async () => {
  assert.equal(config.repositoryUrl, `https://github.com/${env.GITHUB_REPOSITORY}.git`);
  assert.deepEqual(config.branches, ["main"]);
  assert.equal(config.tagFormat, "v${version}");
  assert.deepEqual(options("@semantic-release/github"), {
    successCommentCondition: false,
    failCommentCondition: false,
    releasedLabels: false,
  });
  await assert.rejects(import("@semantic-release/npm"), /npm publisher is disabled/);
});

test("CI changes do not alter the release from earlier commits", async () => {
  const analyze = (...messages) => analyzeCommits(options("@semantic-release/commit-analyzer"), {
    cwd: process.cwd(),
    commits: messages.map((message) => ({ message })),
    logger,
  });
  const ci = "ci: change release automation";
  assert.equal(await analyze(ci), null);
  assert.equal(await analyze(ci, "fix(bank-rec): correct a balance"), "patch");
  assert.equal(await analyze("feat: add a report"), "minor");
  assert.equal(await analyze("refactor: simplify a helper"), "patch");
  assert.equal(await analyze("fix: update the API\n\nBREAKING CHANGE: replace a field"), "minor");
  assert.equal(await analyze("chore: update dependencies\n\nBREAKING CHANGE: drop a dependency"), "minor");
});

test("stable releases stay on the v15 series", () => {
  for (const value of ["1.11.2", "2.0.0", "15.0.1-rc", "16.0.0"]) {
    assert.throws(() => version.verifyRelease({}, { nextRelease: { version: value } }), /stable 15/);
  }
  version.verifyRelease({}, { nextRelease: { version: "15.1.0" } });
});

test("the tested v15.0.0 commit is published once before normal version bumps", async (t) => {
  const root = mkdtempSync(join(tmpdir(), "abr-release-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const cwd = join(root, "checkout");
  const remote = join(root, "remote.git");
  const gitEnv = {
    ...process.env,
    GIT_CONFIG_NOSYSTEM: "1",
    GIT_CONFIG_GLOBAL: "/dev/null",
    GIT_ALLOW_PROTOCOL: "file",
  };
  const git = (...args) => execFileSync("git", args, {
    cwd, env: gitEnv, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"],
  }).trim();
  mkdirSync(join(cwd, "advanced_bank_reconciliation"), { recursive: true });
  git("init", "--initial-branch=main");
  git("init", "--bare", "--initial-branch=main", remote);
  git("config", "user.name", "Test Bot");
  git("config", "user.email", "test@example.invalid");
  git("remote", "add", "origin", remote);
  writeFileSync(join(cwd, versionFile), '__version__ = "1.11.1"\n');
  writeFileSync(join(cwd, "CHANGELOG.md"), "Previous release.\n");
  git("add", ".");
  git("commit", "-m", "chore: initial release");
  git("tag", "v1.11.1");
  git("push", "origin", "main");
  const plan = () => {
    const sha = git("rev-parse", "HEAD");
    return releasePlan({ ...env, GITHUB_SHA: sha, RELEASE_TESTED_SHA: sha }, git);
  };
  assert.throws(plan, /Expected version/);
  writeFileSync(join(cwd, versionFile), '__version__ = "15.0.0"\n');
  git("commit", "-am", "ci: start the v15 release series");
  assert.equal(plan().action, "skip");
  git("push", "origin", "main");
  assert.throws(plan, /release notes/);
  const notes = "## [15.0.0](compare)\n\n### Bug Fixes\n\nImproved matching.";
  const history = notes + "\n\n## [1.11.1](compare)\n\nPrevious release.\n";
  writeFileSync(join(cwd, "CHANGELOG.md"), history);
  git("commit", "-am", "fix: improve matching");
  git("push", "origin", "main");
  const baseline = load(readFileSync(".github/workflows/release.yml", "utf8")).jobs.release.with.baseline;
  const describe = () => git("describe", "--tags", "--match", baseline, "--abbrev=0", "HEAD");
  assert.equal(describe(), "v1.11.1");
  const first = git("rev-parse", "HEAD");
  assert.deepEqual(plan(), {
    action: "initial",
    args: ["release", "create", "v15.0.0", "--repo", env.GITHUB_REPOSITORY,
      "--target", first, "--title", "v15.0.0", "--notes", notes],
  });
  git("tag", "v15.0.0", first);
  assert.equal(plan().action, "skip");
  git("commit", "--allow-empty", "-m", "fix: correct a balance");
  git("push", "origin", "main");
  assert.equal(describe(), "v15.0.0");
  assert.equal(plan().action, "semantic");
  const head = git("rev-parse", "HEAD");
  assert.ok(canRelease({ ...env, GITHUB_SHA: head, RELEASE_TESTED_SHA: head }, git));
  const ctx = {
    cwd, logger, env: gitEnv,
    options: { repositoryUrl: remote },
    branch: { name: "main" },
    lastRelease: { version: "15.0.0" },
    nextRelease: { version: "15.0.1", notes: "Bug fix.", gitTag: "v15.0.1" },
  };
  assert.throws(() => version.prepare({}, { ...ctx, lastRelease: { version: "1.1.0" } }), /last release/);
  assert.throws(() => version.prepare({}, { ...ctx, nextRelease: { version: "15.0.1-rc" } }), /stable/);
  await changelog.prepare(options("@semantic-release/changelog"), ctx);
  version.prepare({}, ctx);
  writeFileSync(join(cwd, "unrelated.txt"), "Unrelated change\n");
  await gitPlugin.prepare(options("@semantic-release/git"), ctx);
  assert.equal(git("diff", "--name-only", head, "HEAD"), "CHANGELOG.md\n" + versionFile);
  assert.equal(git("show", "HEAD:" + versionFile), '__version__ = "15.0.1"');
  assert.equal(git("show", "HEAD:CHANGELOG.md"), "Bug fix.\n\n" + history.trim());
  assert.equal(git("log", "-1", "--format=%s"), "chore(release): 15.0.1");
  assert.equal(git("ls-remote", "origin", "refs/heads/main").split(/\s+/)[0], git("rev-parse", "HEAD"));
});
