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

// A semantic major bump from 1.x would produce 2.0.0. Publish the reviewed
// 15.0.0 version and notes once, then let semantic-release use that tag.
export function releasePlan(env, run = git) {
  if (!canRelease(env, run)) {
    return { action: "skip", reason: "Main changed after CI. Waiting for the next successful run." };
  }

  const tag = "v15.0.0";
  const versionFile = "advanced_bank_reconciliation/__init__.py";
  if (!run("tag", "--list", tag)) {
    if (run("tag", "--list", "v15.*") ||
        run("describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", "HEAD") !== "v1.11.1" ||
        run("show", "HEAD:" + versionFile) !== '__version__ = "15.0.0"') {
      throw new Error("Expected version 15.0.0 after v1.11.1.");
    }
    const [entry] = run("show", "HEAD:CHANGELOG.md").split(/\n#{1,2} /, 1);
    if (!entry.startsWith("## [15.0.0](") || !entry.includes("\n\n")) {
      throw new Error("Expected release notes for 15.0.0.");
    }
    return {
      action: "initial",
      args: ["release", "create", tag, "--repo", env.GITHUB_REPOSITORY,
        "--target", env.RELEASE_TESTED_SHA, "--title", tag, "--notes", entry.trim()],
    };
  }

  run("merge-base", "--is-ancestor", tag, "HEAD");
  if (run("show", tag + ":" + versionFile) !== '__version__ = "15.0.0"') {
    throw new Error("The v15.0.0 tag does not contain version 15.0.0.");
  }
  if (run("rev-parse", tag + "^{commit}") === env.RELEASE_TESTED_SHA) {
    return { action: "skip", reason: "The tested commit already has the v15.0.0 tag." };
  }
  return { action: "semantic" };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const plan = releasePlan(process.env);
  if (plan.action === "initial") {
    execFileSync("gh", plan.args, { stdio: "inherit" });
  } else if (plan.action === "semantic") {
    const { default: semanticRelease } = await import("semantic-release");
    await semanticRelease();
  } else {
    console.log(plan.reason);
  }
}
