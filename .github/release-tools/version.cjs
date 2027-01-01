const { readFileSync, writeFileSync } = require("node:fs");
const { join } = require("node:path");

exports.verifyRelease = (_, { nextRelease }) => {
  if (!/^15\.\d+\.\d+$/.test(nextRelease.version)) {
    throw new Error("Expected a stable 15.x release version.");
  }
};

exports.prepare = (config, context) => {
  exports.verifyRelease(config, context);
  const { cwd, lastRelease, nextRelease } = context;
  const path = join(cwd, "advanced_bank_reconciliation/__init__.py");
  const source = readFileSync(path, "utf8");
  const assignment = /^__version__ = "(\d+\.\d+\.\d+)"$/m;
  const current = source.match(assignment);
  if (!current || current[1] !== lastRelease.version) {
    throw new Error("The Python version must match the last release tag.");
  }
  writeFileSync(path, source.replace(assignment, `__version__ = "${nextRelease.version}"`));
};
