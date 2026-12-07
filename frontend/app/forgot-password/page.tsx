"use client";

import Link from "next/link";
import { useEffect, useRef, useState, type FormEvent } from "react";

import { getFriendlyAuthError } from "@/components/providers/auth-provider";
import { getRetryAfterSeconds } from "@/lib/api/errors";
import { createSingleFlightGuard } from "@/lib/auth/submit-guard";
import { AuthCard } from "@/components/shared/auth-card";
import { OtpField } from "@/components/shared/otp-field";
import { PasswordField } from "@/components/shared/password-field";
import { Button } from "@/components/ui/button";
import { confirmPasswordReset, requestPasswordReset } from "@/lib/api/auth";

type Phase = "request" | "confirm" | "success";

export default function ForgotPasswordPage() {
  const [phase, setPhase] = useState<Phase>("request");
  const [phoneNumber, setPhoneNumber] = useState("");
  const [code, setCode] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [passwordConfirm, setPasswordConfirm] = useState("");
  const [cooldown, setCooldown] = useState(0);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);
  const submitGuardRef = useRef(createSingleFlightGuard());

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setInterval(() => {
      setCooldown((current) => Math.max(0, current - 1));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [cooldown]);

  function editPhoneNumber() {
    setCooldown(0);
    setCode("");
    setNewPassword("");
    setPasswordConfirm("");
    setError("");
    setStatus("");
    setPhase("request");
  }

  async function requestCode(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (cooldown > 0 || !submitGuardRef.current.tryStart()) return;
    setError("");
    setStatus("");
    setIsSubmitting(true);
    try {
      const response = await requestPasswordReset({ phone_number: phoneNumber.trim() });
      setCooldown(response.retry_after);
      setStatus("اگر حساب واجد شرایط باشد، کد بازیابی ارسال شده است.");
      setPhase("confirm");
    } catch (caught) {
      const retryAfter = getRetryAfterSeconds(caught);
      if (retryAfter > 0) setCooldown(retryAfter);
      setError(getFriendlyAuthError(caught, "درخواست بازیابی انجام نشد. لطفاً دوباره تلاش کنید."));
    } finally {
      submitGuardRef.current.release();
      setIsSubmitting(false);
    }
  }

  async function resetPassword(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!submitGuardRef.current.tryStart()) return;
    setError("");
    setStatus("");
    if (newPassword !== passwordConfirm) {
      setError("رمز عبور و تکرار آن یکسان نیستند.");
      submitGuardRef.current.release();
      return;
    }
    setIsSubmitting(true);
    try {
      await confirmPasswordReset({ phone_number: phoneNumber.trim(), code, new_password: newPassword, password_confirm: passwordConfirm });
      setCode("");
      setNewPassword("");
      setPasswordConfirm("");
      setStatus("رمز عبور شما تغییر کرد. اکنون وارد حساب کاربری شوید.");
      setPhase("success");
    } catch (caught) {
      const retryAfter = getRetryAfterSeconds(caught);
      if (retryAfter > 0) setCooldown(retryAfter);
      setError(getFriendlyAuthError(caught, "کد تأیید نامعتبر یا منقضی شده است."));
    } finally {
      submitGuardRef.current.release();
      setIsSubmitting(false);
    }
  }

  async function resendCode() {
    if (cooldown > 0 || !submitGuardRef.current.tryStart()) return;
    setError("");
    setStatus("");
    setIsSubmitting(true);
    try {
      const response = await requestPasswordReset({ phone_number: phoneNumber.trim() });
      setCooldown(response.retry_after);
      setStatus("اگر حساب واجد شرایط باشد، کد جدید ارسال شده است.");
      setCode("");
    } catch (caught) {
      const retryAfter = getRetryAfterSeconds(caught);
      if (retryAfter > 0) setCooldown(retryAfter);
      setError(getFriendlyAuthError(caught, "ارسال دوباره کد انجام نشد. کمی بعد تلاش کنید."));
    } finally {
      submitGuardRef.current.release();
      setIsSubmitting(false);
    }
  }

  return (
    <AuthCard
      description={
        phase === "request"
          ? "شماره موبایل حساب خود را وارد کنید."
          : phase === "confirm"
            ? "کد پیامک‌شده و رمز عبور جدید را وارد کنید."
            : "رمز عبور شما با موفقیت تغییر کرد."
      }
      footerHref="/login"
      footerLink="بازگشت به ورود"
      footerText="رمز عبور را به خاطر آوردهاید؟"
      title={phase === "success" ? "رمز عبور تغییر کرد" : "بازیابی رمز عبور"}
    >
      {phase === "request" ? (
        <form className="space-y-5" onSubmit={requestCode}>
          <label className="block"><span className="text-sm font-bold text-ink">شماره موبایل</span><input className="mt-2 h-12 w-full rounded-2xl border border-ink/10 bg-cream px-4 text-left text-sm outline-none transition placeholder:text-ink/30 focus:border-coral" dir="ltr" inputMode="tel" onChange={(event) => setPhoneNumber(event.target.value)} placeholder="09120000000" required type="tel" value={phoneNumber} /></label>
          {cooldown > 0 ? (
            <p className="rounded-2xl bg-sunshine/15 px-4 py-3 text-right text-sm font-bold leading-7 text-ink [overflow-wrap:anywhere]" dir="rtl" role="status">لطفاً {cooldown.toLocaleString("fa-IR")} ثانیه صبر کنید و سپس دوباره تلاش کنید.</p>
          ) : null}
          <Status error={error} status={status} />
          <Button className="w-full" disabled={isSubmitting || cooldown > 0} type="submit" variant="coral">{isSubmitting ? "در حال ارسال..." : "ارسال کد بازیابی"}</Button>
        </form>
      ) : phase === "confirm" ? (
        <form className="space-y-4" onSubmit={resetPassword}>
          <p className="rounded-2xl bg-sunshine/15 px-4 py-3 text-sm leading-7 text-ink" dir="rtl">کد به شماره <bdi dir="ltr">{phoneNumber}</bdi> ارسال شده است.</p>
          <button
            className="text-sm font-bold text-coral underline-offset-4 hover:underline disabled:opacity-50"
            disabled={isSubmitting}
            onClick={editPhoneNumber}
            type="button"
          >
            ویرایش شماره موبایل
          </button>
          <OtpField code={code} onChange={setCode} />
          <PasswordField autoComplete="new-password" label="رمز عبور جدید" onChange={(event) => setNewPassword(event.target.value)} value={newPassword} />
          <PasswordField autoComplete="new-password" label="تکرار رمز عبور جدید" onChange={(event) => setPasswordConfirm(event.target.value)} value={passwordConfirm} />
          <Status error={error} status={status} />
          <Button className="w-full" disabled={isSubmitting || code.length !== 6} type="submit" variant="coral">{isSubmitting ? "در حال تغییر..." : "تغییر رمز عبور"}</Button>
          <Button className="w-full" disabled={isSubmitting || cooldown > 0} onClick={resendCode} type="button" variant="outline">{cooldown > 0 ? `ارسال دوباره کد تا ${cooldown.toLocaleString("fa-IR")} ثانیه` : "ارسال دوباره کد"}</Button>
        </form>
      ) : (
        <div className="space-y-4">
          <Status error="" status={status} />
          <Link className="block text-center text-sm font-bold text-coral" href="/login">ورود به حساب کاربری</Link>
        </div>
      )}
    </AuthCard>
  );
}

function Status({ error, status }: { error: string; status: string }) {
  const message = error || status;
  return message ? <p className={`rounded-2xl px-4 py-3 text-right text-sm font-bold leading-7 ${error ? "bg-rose-50 text-rose-700" : "bg-emerald-50 text-emerald-700"}`} dir="rtl" role={error ? "alert" : "status"}>{message}</p> : null;
}
