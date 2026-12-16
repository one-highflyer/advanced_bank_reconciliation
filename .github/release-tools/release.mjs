import { execFileSync } from "node:child_process";
import { pathToFileURL } from "node:url";

function git(...args) {
  return execFileSync("git", args, { encoding: "utf8" }).trim();
}

// Approval or another release can delay the job after the CI check.
export function canRelease(env, run = git) {
  if (env.GITHUB_REPOSITORY !== "one-highflyer/advanced_bank_reconciliation" ||
      env.GITHUB_REF !== "refs/heads/main" ||
      !/^[a-f0-9]{40}$/.test(env.RELEASE_TESTED_SHA || "") ||
      env.RELEASE_TESTED_SHA !== env.GITHUB_SHA) {
    throw new Error("Expected a verified main commit in the release repository.");
  }
  if (run("branch", "--show-current") !== "main" || run("status", "--porcelain")) {
    throw new Error("A clean checkout of main is required.");
  }
  const head = run("rev-parse", "HEAD");
  const [remote] = run("ls-remote", "--exit-code", "origin", "refs/heads/main").split(/\s+/);
  return head === env.RELEASE_TESTED_SHA && head === remote;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  if (canRelease(process.env)) {
    const { default: semanticRelease } = await import("semantic-release");
    await semanticRelease();
  } else {
    console.log("Main changed after CI. Waiting for the next successful run.");
  }
}
