"use client";

import Link from "next/link";
import { useEffect, useState, type FormEvent } from "react";

import { getFriendlyAuthError } from "@/components/providers/auth-provider";
import { getRetryAfterSeconds } from "@/lib/api/errors";
import { AuthCard } from "@/components/shared/auth-card";
import { OtpField } from "@/components/shared/otp-field";
import { PasswordField } from "@/components/shared/password-field";
import { Button } from "@/components/ui/button";
import { confirmPasswordReset, requestPasswordReset } from "@/lib/api/auth";

export default function ForgotPasswordPage() {
  const [phase, setPhase] = useState<"request" | "confirm">("request");
  const [phoneNumber, setPhoneNumber] = useState("");
  const [code, setCode] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [passwordConfirm, setPasswordConfirm] = useState("");
  const [cooldown, setCooldown] = useState(0);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setInterval(() => {
      setCooldown((current) => Math.max(0, current - 1));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [cooldown]);

  async function requestCode(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (isSubmitting || cooldown > 0) return;
    setError("");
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
      setIsSubmitting(false);
    }
  }

  async function resetPassword(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (isSubmitting) return;
    setError("");
    if (newPassword !== passwordConfirm) {
      setError("رمز عبور و تکرار آن یکسان نیستند.");
      return;
    }
    setIsSubmitting(true);
    try {
      await confirmPasswordReset({ phone_number: phoneNumber.trim(), code, new_password: newPassword, password_confirm: passwordConfirm });
      setStatus("رمز عبور شما تغییر کرد. اکنون وارد حساب کاربری شوید.");
      setNewPassword("");
      setPasswordConfirm("");
    } catch (caught) {
      const retryAfter = getRetryAfterSeconds(caught);
      if (retryAfter > 0) setCooldown(retryAfter);
      setError(getFriendlyAuthError(caught, "کد تأیید نامعتبر یا منقضی شده است."));
    } finally {
      setIsSubmitting(false);
    }
  }

  async function resendCode() {
    if (isSubmitting || cooldown > 0) return;
    setError("");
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
      setIsSubmitting(false);
    }
  }

  return (
    <AuthCard
      description={phase === "request" ? "شماره موبایل حساب خود را وارد کنید." : "کد پیامک‌شده و رمز عبور جدید را وارد کنید."}
      footerHref="/login"
      footerLink="بازگشت به ورود"
      footerText="رمز عبور را به خاطر آورده‌اید؟"
      title="بازیابی رمز عبور"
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
      ) : (
        <form className="space-y-4" onSubmit={resetPassword}>
          <OtpField code={code} onChange={setCode} />
          <PasswordField label="رمز عبور جدید" onChange={(event) => setNewPassword(event.target.value)} value={newPassword} />
          <PasswordField label="تکرار رمز عبور جدید" onChange={(event) => setPasswordConfirm(event.target.value)} value={passwordConfirm} />
          <Status error={error} status={status} />
          {status.includes("تغییر کرد") ? <Link className="block text-center text-sm font-bold text-coral" href="/login">ورود به حساب کاربری</Link> : <><Button className="w-full" disabled={isSubmitting || code.length !== 6} type="submit" variant="coral">{isSubmitting ? "در حال تغییر..." : "تغییر رمز عبور"}</Button><Button className="w-full" disabled={isSubmitting || cooldown > 0} onClick={resendCode} type="button" variant="outline">{cooldown > 0 ? `ارسال دوباره کد تا ${cooldown.toLocaleString("fa-IR")} ثانیه` : "ارسال دوباره کد"}</Button></>}
        </form>
      )}
    </AuthCard>
  );
}

function Status({ error, status }: { error: string; status: string }) {
  const message = error || status;
  return message ? <p className={`rounded-2xl px-4 py-3 text-right text-sm font-bold leading-7 ${error ? "bg-rose-50 text-rose-700" : "bg-emerald-50 text-emerald-700"}`} dir="rtl" role={error ? "alert" : "status"}>{message}</p> : null;
}
