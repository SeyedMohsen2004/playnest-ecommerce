"use client";

import { normalizeOtpDigits } from "@/lib/auth/otp";

export function OtpField({
  code,
  onChange,
}: {
  code: string;
  onChange: (value: string) => void;
}) {
  return (
    <label className="block">
      <span className="text-sm font-bold text-ink">کد تأیید</span>
      <input
        aria-label="کد تأیید شش‌رقمی"
        autoComplete="one-time-code"
        className="mt-2 h-12 w-full rounded-2xl border border-ink/10 bg-cream px-4 text-center text-lg font-bold tracking-[0.35em] outline-none transition placeholder:text-ink/30 focus:border-coral"
        dir="ltr"
        inputMode="numeric"
        maxLength={6}
        onChange={(event) => onChange(normalizeOtpDigits(event.target.value))}
        pattern="[0-9]{6}"
        placeholder="000000"
        required
        value={code}
      />
    </label>
  );
}
