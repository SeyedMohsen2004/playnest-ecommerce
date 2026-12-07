import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const authApi = read("./lib/api/auth.ts");
const provider = read("./components/providers/auth-provider.tsx");
const registration = read("./app/register/page.tsx");
const recovery = read("./app/forgot-password/page.tsx");
const login = read("./app/login/page.tsx");
const otpField = read("./components/shared/otp-field.tsx");
const passwordField = read("./components/shared/password-field.tsx");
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

test("cooldowns follow backend retry_after and synchronous guards block duplicates", () => {
  for (const source of [registration, recovery]) {
    assert.match(source, /useRef\(createSingleFlightGuard\(\)\)/u);
    assert.match(source, /getRetryAfterSeconds/u);
    assert.match(source, /if \(retryAfter > 0\) setCooldown\(retryAfter\)/u);
    assert.match(
      source,
      /if \(cooldown > 0 \|\| !submitGuardRef\.current\.tryStart\(\)\) return;/u,
    );
    assert.match(source, /finally\s*\{\s*submitGuardRef\.current\.release\(\);/u);
    assert.doesNotMatch(source, /if \(isSubmitting \|\| cooldown > 0\) return;/u);
    assert.match(source, /toLocaleString\("fa-IR"\)/u);
    assert.match(source, /disabled=\{isSubmitting \|\| cooldown > 0\}/u);
    assert.ok(
      (source.match(/submitGuardRef\.current\.tryStart\(\)/gu) ?? []).length >= 3,
    );
  }
  assert.match(errors, /export function getRetryAfterSeconds/u);
  assert.match(errors, /invalid or expired verification code/u);
  assert.match(errors, /otp delivery could not be confirmed/u);
});

test("registration phone editing clears stale OTP state but preserves form data", () => {
  const edit = registration.slice(
    registration.indexOf("function editPhoneNumber()"),
    registration.lastIndexOf("return ("),
  );

  assert.match(edit, /setCooldown\(0\)/u);
  assert.match(edit, /setCode\(""\)/u);
  assert.match(edit, /setErrorMessage\(""\)/u);
  assert.match(edit, /setStatusMessage\(""\)/u);
  assert.match(edit, /setPhase\("details"\)/u);
  assert.doesNotMatch(edit, /setFormData/u);
});

test("password recovery uses an explicit success phase and clears secrets", () => {
  assert.match(recovery, /type Phase = "request" \| "confirm" \| "success"/u);
  assert.match(recovery, /setPhase\("success"\)/u);
  assert.doesNotMatch(recovery, /status\.includes/u);
  assert.match(
    recovery,
    /setCode\(""\);\s*setNewPassword\(""\);\s*setPasswordConfirm\(""\);/u,
  );
});

test("password recovery phone editing clears OTP and password fields", () => {
  const edit = recovery.slice(
    recovery.indexOf("function editPhoneNumber()"),
    recovery.indexOf("async function requestCode"),
  );

  assert.match(edit, /setCooldown\(0\)/u);
  assert.match(edit, /setCode\(""\)/u);
  assert.match(edit, /setNewPassword\(""\)/u);
  assert.match(edit, /setPasswordConfirm\(""\)/u);
  assert.match(edit, /setError\(""\)/u);
  assert.match(edit, /setStatus\(""\)/u);
  assert.match(edit, /setPhase\("request"\)/u);
  assert.doesNotMatch(edit, /setPhoneNumber/u);
});

test("password fields expose appropriate autocomplete values", () => {
  assert.match(passwordField, /autoComplete\?: string/u);
  assert.match(passwordField, /autoComplete=\{autoComplete\}/u);
  assert.match(registration, /autoComplete="new-password"/u);
  assert.match(recovery, /autoComplete="new-password"/u);
  assert.match(login, /autoComplete="current-password"/u);
});

test("password recovery uses OTP confirmation without creating a session", () => {
  assert.match(authApi, /"\/accounts\/password-reset\/"/u);
  assert.match(authApi, /"\/accounts\/password-reset\/confirm\/"/u);
  assert.match(recovery, /confirmPasswordReset/u);
  assert.match(recovery, /password_confirm/u);
  assert.doesNotMatch(recovery, /replaceSessionAccessToken|useAuth\(/u);
});

test("login uses a synchronous ref guard and releases it in finally", () => {
  assert.match(login, /useRef\(createSingleFlightGuard\(\)\)/u);
  assert.match(login, /if \(!submitGuardRef\.current\.tryStart\(\)\) return;/u);
  assert.match(
    login,
    /finally\s*\{\s*submitGuardRef\.current\.release\(\);\s*setIsSubmitting\(false\);/u,
  );
});
