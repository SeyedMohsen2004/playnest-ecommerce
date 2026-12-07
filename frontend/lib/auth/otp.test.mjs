import assert from "node:assert/strict";
import test from "node:test";

import { normalizeOtpDigits } from "./otp.ts";

test("converts Persian digits to ASCII", () => {
  assert.equal(normalizeOtpDigits("۱۲۳۴۵۶"), "123456");
});

test("converts Arabic-Indic digits to ASCII", () => {
  assert.equal(normalizeOtpDigits("١٢٣٤٥٦"), "123456");
});

test("preserves ASCII digits", () => {
  assert.equal(normalizeOtpDigits("123456"), "123456");
});

test("normalizes mixed digit systems", () => {
  assert.equal(normalizeOtpDigits("۱2٣۴5۶"), "123456");
});

test("removes letters and punctuation", () => {
  assert.equal(normalizeOtpDigits("۱-۲ a٣.۴/۵!۶"), "123456");
  assert.equal(normalizeOtpDigits("abc"), "");
});

test("enforces the six-digit maximum", () => {
  assert.equal(normalizeOtpDigits("۱۲۳۴۵۶۷۸۹"), "123456");
  assert.equal(normalizeOtpDigits("1234567890"), "123456");
  assert.equal(normalizeOtpDigits("۱۲3٤56789"), "123456");
});
