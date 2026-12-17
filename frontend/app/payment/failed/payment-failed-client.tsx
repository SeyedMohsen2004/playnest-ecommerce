"use client";

import { CheckCircle2, XCircle } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";

import { useAuth } from "@/components/providers/auth-provider";
import { Button } from "@/components/ui/button";
import { getOrder } from "@/lib/api/orders";
import { requestPayment } from "@/lib/api/payments";
import {
  trackEventOnce,
  type PaymentFailureReason,
} from "@/lib/analytics";
import { getAccessToken } from "@/lib/auth/token-storage";
import type { Order } from "@/types/api";

const reasonMessages: Record<string, string> = {
  missing_authority: "اطلاعات بازگشت از درگاه کامل نبود.",
  invalid_callback_status: "وضعیت بازگشتی درگاه معتبر نبود.",
  payment_not_found: "تراکنش موردنظر پیدا نشد.",
  cancelled_or_failed: "پرداخت در درگاه لغو شد یا تکمیل نشد.",
  verification_failed: "تأیید پرداخت توسط درگاه انجام نشد.",
  verification_unavailable: "ارتباط با درگاه برای تأیید نهایی برقرار نشد.",
  finalization_failed: "ثبت نهایی نتیجه پرداخت نیازمند بررسی است.",
  order_cancelled: "این سفارش پیش از تأیید پرداخت لغو شده بود.",
};

export function PaymentFailedClient() {
  const searchParams = useSearchParams();
  const orderId = Number(searchParams.get("order_id"));
  const reason = searchParams.get("reason") || "";
  const { isAuthenticated, isLoading: isAuthLoading } = useAuth();
  const [order, setOrder] = useState<Order | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [isRetrying, setIsRetrying] = useState(false);
  const [retryConfirmed, setRetryConfirmed] = useState(false);
  const [errorMessage, setErrorMessage] = useState("");

  useEffect(() => {
    if (isAuthLoading) return;

    async function loadOrderState() {
      if (!isAuthenticated || !Number.isFinite(orderId) || orderId <= 0) {
        setIsLoading(false);
        return;
      }
      const accessToken = getAccessToken();
      if (!accessToken) {
        setIsLoading(false);
        return;
      }
      try {
        const loadedOrder = await getOrder(accessToken, orderId);
        setOrder(loadedOrder);

        if (loadedOrder.payment_status !== "paid") {
          const failureReason = getAnalyticsFailureReason(reason);
          trackEventOnce(
            `payment_failed:${loadedOrder.id}:${failureReason}`,
            "payment_failed",
            { reason: failureReason },
          );
        }
      } catch {
        setErrorMessage("امکان دریافت وضعیت سفارش وجود ندارد.");
      } finally {
        setIsLoading(false);
      }
    }

    loadOrderState();
  }, [isAuthenticated, isAuthLoading, orderId, reason]);

  async function handleRetry() {
    if (!order || !retryConfirmed) return;
    const accessToken = getAccessToken();
    if (!accessToken) return;

    setIsRetrying(true);
    setErrorMessage("");
    try {
      const payment = await requestPayment(accessToken, order.id);
      if (!payment.payment_url) throw new Error("Payment URL was not returned.");
      window.location.assign(payment.payment_url);
    } catch {
      setErrorMessage("آماده‌سازی پرداخت مجدد انجام نشد. لطفاً دوباره تلاش کنید.");
      setIsRetrying(false);
    }
  }

  if (isAuthLoading || isLoading) {
    return <ResultCard>در حال بررسی وضعیت سفارش...</ResultCard>;
  }

  const authoritativePaid = order?.payment_status === "paid";

  return (
    <ResultCard>
      {authoritativePaid ? (
        <CheckCircle2 className="mx-auto size-16 text-emerald-600" aria-hidden="true" />
      ) : (
        <XCircle className="mx-auto size-16 text-rose-600" aria-hidden="true" />
      )}
      <h1 className="mt-5 text-3xl font-black text-ink dark:text-white">
        {authoritativePaid && order?.requires_manual_review
          ? "پرداخت دریافت شد و سفارش در حال بررسی است"
          : authoritativePaid
            ? "پرداخت سفارش تأیید شده است"
            : reason === "verification_unavailable"
              ? "وضعیت پرداخت در حال بررسی است"
              : "پرداخت ناموفق بود"}
      </h1>
      <p className="mt-3 text-sm leading-7 text-ink/60 dark:text-white/60">
        {authoritativePaid && order?.requires_manual_review
          ? "پرداخت در سرور ثبت شده است و سفارش برای بررسی دستی متوقف مانده است."
          : authoritativePaid
            ? "پرداخت در سرور تأیید شده است. وضعیت سفارش را از جزئیات سفارش دنبال کنید."
            : reason === "verification_unavailable"
          ? "نتیجه پرداخت هنوز از سوی درگاه به‌طور قطعی مشخص نشده است. از ثبت پرداخت جدید خودداری کنید؛ وضعیت سفارش پس از بررسی به‌روزرسانی می‌شود."
              : "سفارش شما ثبت شده اما پرداخت انجام نشده است."}
      </p>
      <p className="mt-4 rounded-2xl bg-rose-50 px-4 py-3 text-sm font-bold leading-7 text-rose-700 dark:bg-rose-950/40 dark:text-rose-100">
        {authoritativePaid
          ? "پرداخت این سفارش در سرور تأیید شده است؛ جزئیات سفارش را مشاهده کنید."
          : reasonMessages[reason] || "پرداخت تکمیل نشد. می‌توانید از جزئیات سفارش دوباره تلاش کنید."}
      </p>
      {errorMessage ? (
        <p className="mt-4 text-sm font-bold text-rose-700 dark:text-rose-200">
          {errorMessage}
        </p>
      ) : null}
      <div className="mt-7 grid gap-3 sm:grid-cols-2">
        {order?.can_retry_payment ? (
          <div className="sm:col-span-2">
            <label className="mb-3 flex cursor-pointer items-start gap-3 text-sm leading-6 text-ink/70 dark:text-white/70">
              <input
                checked={retryConfirmed}
                className="mt-1 accent-coral"
                onChange={(event) => setRetryConfirmed(event.target.checked)}
                type="checkbox"
              />
              <span>روش پرداخت و مبلغ نهایی را برای تلاش دوباره تأیید می‌کنم.</span>
            </label>
            <Button
              disabled={isRetrying || !retryConfirmed}
              onClick={handleRetry}
              type="button"
              variant="coral"
            >
              {isRetrying ? "در حال انتقال..." : "تأیید و تلاش دوباره"}
            </Button>
          </div>
        ) : null}
        {Number.isFinite(orderId) && orderId > 0 ? (
          <Button asChild variant="outline">
            <Link href={`/account/orders/${orderId}`}>جزئیات سفارش</Link>
          </Button>
        ) : null}
        <Button asChild variant="outline">
          <Link href="/cart">بازگشت به سبد خرید</Link>
        </Button>
        <Button asChild variant="outline">
          <Link href="/account/orders">سفارش‌های من</Link>
        </Button>
      </div>
    </ResultCard>
  );
}

function ResultCard({ children }: { children: React.ReactNode }) {
  return (
    <section className="mx-auto max-w-3xl px-4 py-12 sm:px-6">
      <div className="rounded-[2rem] bg-white p-8 text-center shadow-sm dark:bg-slate-900/80 sm:p-10">
        {children}
      </div>
    </section>
  );
}

function getAnalyticsFailureReason(reason: string): PaymentFailureReason {
  return Object.prototype.hasOwnProperty.call(reasonMessages, reason)
    ? (reason as PaymentFailureReason)
    : "unknown";
}
