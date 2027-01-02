import assert from "node:assert/strict";
import test from "node:test";
import { importUtility } from "./import_utility.mjs";

const { formatMoney, formatStatementDifference } = await importUtility("format");

test("the statement waits for a valid closing balance and a loaded summary", () => {
  assert.equal(formatStatementDifference(" ", 0), null);
  assert.equal(formatStatementDifference("invalid", 0), null);
  assert.equal(formatStatementDifference("0", undefined), null);
  assert.equal(formatStatementDifference("0", NaN), null);
  assert.deepEqual(formatStatementDifference("0", 0), {
    balanced: true,
    text: formatMoney(0),
  });
});

test("a negative floating-point remainder shows an unsigned balanced zero", () => {
  assert.deepEqual(formatStatementDifference("0.30", 0.1 + 0.2, "NZD"), {
    balanced: true,
    text: formatMoney(0, "NZD"),
  });
});

test("the difference agrees with the displayed balance at a half cent", () => {
  for (const sign of [-1, 1]) {
    const cleared = sign * 100.005;
    assert.deepEqual(formatStatementDifference(String(sign * 100), cleared, "NZD"), {
      balanced: false,
      text: formatMoney(-sign * 0.01, "NZD"),
    });
    assert.deepEqual(formatStatementDifference(String(sign * 100.01), cleared, "NZD"), {
      balanced: true,
      text: formatMoney(0, "NZD"),
    });
  }
});

test("the difference and balance status use the same currency precision", () => {
  for (const [currency, unit] of [
    ["JPY", 1],
    ["NZD", 0.01],
    ["BHD", 0.001],
  ]) {
    for (const sign of [-1, 1]) {
      const amount = sign * unit;
      assert.deepEqual(formatStatementDifference("0", -amount / 4, currency), {
        balanced: true,
        text: formatMoney(0, currency),
      });
      for (const delta of [amount / 2, amount]) {
        assert.deepEqual(formatStatementDifference("0", -delta, currency), {
          balanced: false,
          text: formatMoney(amount, currency),
        });
      }
    }
  }
});
