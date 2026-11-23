import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const authApi = read("./lib/api/auth.ts");
const provider = read("./components/providers/auth-provider.tsx");
const registration = read("./app/register/page.tsx");
const recovery = read("./app/forgot-password/page.tsx");
const otpField = read("./components/shared/otp-field.tsx");
const errors = read("./lib/api/errors.ts");

test("registration uses pending OTP responses without authenticating early", () => {
  assert.match(authApi, /registerUser[\s\S]*PendingRegistrationResponse/u);
  assert.match(registration, /setPhase\("verify"\)/u);
  const registerImplementation = provider.slice(
    provider.indexOf("const register ="),
    provider.indexOf("const verify ="),
  );
  assert.match(registerImplementation, /return registerUser\(payload\)/u);
  assert.doesNotMatch(registerImplementation, /replaceSessionAccessToken/u);
});

test("registration exposes verification and cooldown controls", () => {
  assert.match(registration, /verifyRegistration/u);
  assert.match(registration, /resendRegistration/u);
  assert.match(registration, /ارسال دوباره کد/u);
  assert.match(otpField, /one-time-code/u);
});

test("cooldowns follow backend retry_after and block duplicate submissions", () => {
  for (const source of [registration, recovery]) {
    assert.match(source, /getRetryAfterSeconds/u);
    assert.match(source, /if \(retryAfter > 0\) setCooldown\(retryAfter\)/u);
    assert.match(source, /if \(isSubmitting \|\| cooldown > 0\) return;/u);
    assert.match(source, /toLocaleString\("fa-IR"\)/u);
    assert.match(source, /disabled=\{isSubmitting \|\| cooldown > 0\}/u);
  }
  assert.match(errors, /export function getRetryAfterSeconds/u);
  assert.match(errors, /invalid or expired verification code/u);
  assert.match(errors, /otp delivery could not be confirmed/u);
});

test("password recovery uses OTP confirmation without creating a session", () => {
  assert.match(authApi, /"\/accounts\/password-reset\/"/u);
  assert.match(authApi, /"\/accounts\/password-reset\/confirm\/"/u);
  assert.match(recovery, /confirmPasswordReset/u);
  assert.match(recovery, /password_confirm/u);
  assert.doesNotMatch(recovery, /replaceSessionAccessToken|useAuth\(/u);
});
