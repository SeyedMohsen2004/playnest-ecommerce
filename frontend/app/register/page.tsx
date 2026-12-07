"use client";

import { useRouter } from "next/navigation";
import {
  useEffect,
  useRef,
  useState,
  type ChangeEventHandler,
  type FormEvent,
} from "react";

import { getFriendlyAuthError, useAuth } from "@/components/providers/auth-provider";
import { getRetryAfterSeconds } from "@/lib/api/errors";
import { createSingleFlightGuard } from "@/lib/auth/submit-guard";
import { AuthCard } from "@/components/shared/auth-card";
import { OtpField } from "@/components/shared/otp-field";
import { PasswordField } from "@/components/shared/password-field";
import { Button } from "@/components/ui/button";

type RegistrationForm = {
  phone_number: string;
  first_name: string;
  last_name: string;
  email: string;
  password: string;
  password_confirm: string;
};

export default function RegisterPage() {
  const router = useRouter();
  const { register, resendRegistration, verifyRegistration } = useAuth();
  const [formData, setFormData] = useState<RegistrationForm>({ phone_number: "", first_name: "", last_name: "", email: "", password: "", password_confirm: "" });
  const [phase, setPhase] = useState<"details" | "verify">("details");
  const [code, setCode] = useState("");
  const [cooldown, setCooldown] = useState(0);
  const [errorMessage, setErrorMessage] = useState("");
  const [statusMessage, setStatusMessage] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);
  const submitGuardRef = useRef(createSingleFlightGuard());

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setInterval(() => setCooldown((current) => Math.max(0, current - 1)), 1000);
    return () => window.clearInterval(timer);
  }, [cooldown]);

  function updateField(field: keyof RegistrationForm, value: string) {
    setFormData((current) => ({ ...current, [field]: value }));
  }

  async function submitRegistration(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (cooldown > 0 || !submitGuardRef.current.tryStart()) return;
    setErrorMessage("");
    setStatusMessage("");
    if (formData.password !== formData.password_confirm) {
      setErrorMessage("رمز عبور و تکرار آن یکسان نیستند.");
      submitGuardRef.current.release();
      return;
    }
    setIsSubmitting(true);
    try {
      const response = await register({ ...formData, phone_number: formData.phone_number.trim(), first_name: formData.first_name.trim(), last_name: formData.last_name.trim(), email: formData.email.trim() });
      setCooldown(response.retry_after);
      setStatusMessage("کد تأیید ارسال شد. پیامک را بررسی کنید.");
      setPhase("verify");
    } catch (error) {
      const retryAfter = getRetryAfterSeconds(error);
      if (retryAfter > 0) setCooldown(retryAfter);
      setErrorMessage(getFriendlyAuthError(error, "ثبت‌نام انجام نشد. لطفاً دوباره تلاش کنید."));
    } finally {
      submitGuardRef.current.release();
      setIsSubmitting(false);
    }
  }

  async function submitVerification(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!submitGuardRef.current.tryStart()) return;
    setErrorMessage("");
    setStatusMessage("");
    setIsSubmitting(true);
    try {
      await verifyRegistration({ phone_number: formData.phone_number.trim(), code: code.trim() });
      router.push("/");
    } catch (error) {
      const retryAfter = getRetryAfterSeconds(error);
      if (retryAfter > 0) setCooldown(retryAfter);
      setErrorMessage(getFriendlyAuthError(error, "کد تأیید نامعتبر یا منقضی شده است."));
    } finally {
      submitGuardRef.current.release();
      setIsSubmitting(false);
    }
  }

  async function resendCode() {
    if (cooldown > 0 || !submitGuardRef.current.tryStart()) return;
    setErrorMessage("");
    setStatusMessage("");
    setIsSubmitting(true);
    try {
      const response = await resendRegistration({ phone_number: formData.phone_number.trim() });
      setCooldown(response.retry_after);
      setStatusMessage("کد جدید ارسال شد.");
      setCode("");
    } catch (error) {
      const retryAfter = getRetryAfterSeconds(error);
      if (retryAfter > 0) setCooldown(retryAfter);
      setErrorMessage(getFriendlyAuthError(error, "ارسال دوباره کد انجام نشد. کمی بعد تلاش کنید."));
    } finally {
      submitGuardRef.current.release();
      setIsSubmitting(false);
    }
  }

  function editPhoneNumber() {
    setCooldown(0);
    setCode("");
    setErrorMessage("");
    setStatusMessage("");
    setPhase("details");
  }

  return (
    <AuthCard
      description={phase === "details" ? "برای ایجاد حساب، اطلاعات زیر را وارد کنید." : "کد شش‌رقمی ارسال‌شده به شماره موبایل خود را وارد کنید."}
      footerHref="/login"
      footerLink="وارد شوید"
      footerText="قبلاً ثبت‌نام کرده‌اید؟"
      title={phase === "details" ? "ثبت‌نام در IpakToys" : "تأیید شماره موبایل"}
    >
      {phase === "details" ? (
        <form className="space-y-4" onSubmit={submitRegistration}>
          <Field label="شماره موبایل" ltr onChange={(event) => updateField("phone_number", event.target.value)} placeholder="09121111111" type="tel" value={formData.phone_number} />
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="نام" onChange={(event) => updateField("first_name", event.target.value)} placeholder="نام" type="text" value={formData.first_name} />
            <Field label="نام خانوادگی" onChange={(event) => updateField("last_name", event.target.value)} placeholder="نام خانوادگی" type="text" value={formData.last_name} />
          </div>
          <Field label="ایمیل (اختیاری)" ltr onChange={(event) => updateField("email", event.target.value)} placeholder="name@example.com" required={false} type="email" value={formData.email} />
          <PasswordField autoComplete="new-password" label="رمز عبور" onChange={(event) => updateField("password", event.target.value)} value={formData.password} />
          <PasswordField autoComplete="new-password" label="تکرار رمز عبور" onChange={(event) => updateField("password_confirm", event.target.value)} value={formData.password_confirm} />
          {cooldown > 0 ? (
            <p className="rounded-2xl bg-sunshine/15 px-4 py-3 text-right text-sm font-bold leading-7 text-ink [overflow-wrap:anywhere]" dir="rtl" role="status">لطفاً {cooldown.toLocaleString("fa-IR")} ثانیه صبر کنید و سپس دوباره تلاش کنید.</p>
          ) : null}
          <StatusMessages error={errorMessage} />
          <Button className="w-full" disabled={isSubmitting || cooldown > 0} type="submit" variant="coral">{isSubmitting ? "در حال ارسال کد..." : "ادامه و دریافت کد"}</Button>
        </form>
      ) : (
        <form className="space-y-4" onSubmit={submitVerification}>
          <p className="rounded-2xl bg-sunshine/15 px-4 py-3 text-sm leading-7 text-ink" dir="rtl">کد به شماره <bdi dir="ltr">{formData.phone_number}</bdi> ارسال شده است.</p>
          <button
            className="text-sm font-bold text-coral underline-offset-4 hover:underline disabled:opacity-50"
            disabled={isSubmitting}
            onClick={editPhoneNumber}
            type="button"
          >
            ویرایش شماره موبایل
          </button>
          <OtpField code={code} onChange={setCode} />
          <StatusMessages error={errorMessage} status={statusMessage} />
          <Button className="w-full" disabled={isSubmitting || code.length !== 6} type="submit" variant="coral">{isSubmitting ? "در حال تأیید..." : "تأیید و ورود"}</Button>
          <Button className="w-full" disabled={isSubmitting || cooldown > 0} onClick={resendCode} type="button" variant="outline">{cooldown > 0 ? `ارسال دوباره کد تا ${cooldown.toLocaleString("fa-IR")} ثانیه` : "ارسال دوباره کد"}</Button>
        </form>
      )}
    </AuthCard>
  );
}

function StatusMessages({ error, status }: { error: string; status?: string }) {
  const message = error || status;
  if (!message) return null;
  return <p className={`rounded-2xl px-4 py-3 text-right text-sm font-bold leading-7 [overflow-wrap:anywhere] ${error ? "bg-rose-50 text-rose-700" : "bg-emerald-50 text-emerald-700"}`} dir="rtl" role={error ? "alert" : "status"}>{message}</p>;
}

function Field({ label, ltr = false, ...props }: { label: string; placeholder: string; type: string; value: string; onChange: ChangeEventHandler<HTMLInputElement>; ltr?: boolean; required?: boolean }) {
  return <label className="block"><span className="text-sm font-bold text-ink">{label}</span><input className="mt-2 h-12 w-full rounded-2xl border border-ink/10 bg-cream px-4 text-sm outline-none transition placeholder:text-ink/30 focus:border-coral" dir={ltr ? "ltr" : "rtl"} required={props.required ?? true} {...props} /></label>;
}
