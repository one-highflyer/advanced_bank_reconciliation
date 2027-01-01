# GitHub releases

CI runs on pull requests and pushes to `main` with read access. The shared
release workflow checks the latest push CI result and the current commit on
`main`. A manual run uses the same checks.

## Version 15

The first successful release after `v1.11.1` uses the version and changelog
committed in the pull request. The GitHub App creates `v15.0.0` on the tested
commit. A retry on that commit skips publication. Later commits use
semantic-release for patches and minor releases on the stable 15.x series.
A `BREAKING CHANGE:` footer triggers a minor release within this series.
Releases outside that series require a separate version policy change.

## Repository setup

1. Install the public release GitHub App on selected public repositories only.
   Grant it **Contents** read and write access. The workflow requests a token
   for this repository alone.
2. Restrict the `release` environment to the `main` branch. Set the environment
   variable `HF_PUBLIC_RELEASE_APP_CLIENT_ID` and the environment secret
   `HF_PUBLIC_RELEASE_APP_PRIVATE_KEY`. Pass only this secret by the same
   name in the release workflow. Keep CI free of release credentials.
3. Limit the App's bypass to the pull request ruleset. Keep force pushes and
   branch deletion blocked in a separate ruleset.
4. Review changes to workflows, release tools and `.releaserc`. Pin both
   reusable workflows to the same reviewed commit.

## Local checks

Use Node.js 24.10 or later. Run these commands from the repository root.

```sh
npm ci --ignore-scripts --prefix .github/release-tools
npm test --prefix .github/release-tools
```

The tests use a temporary local Git remote. They need no GitHub credentials.
