"use client";

import { CreditCard, LogIn } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { useAuth } from "@/components/providers/auth-provider";
import { Button } from "@/components/ui/button";
import { APIError } from "@/lib/api/client";
import { getOrder } from "@/lib/api/orders";
import { getPaymentOptions, requestPayment } from "@/lib/api/payments";
import { clearTokens, getAccessToken } from "@/lib/auth/token-storage";
import { formatToman, toPersianDigits } from "@/lib/format";
import type { Order, PaymentOptions, Payment } from "@/types/api";

export function PaymentClient({ orderId }: { orderId: string }) {
  const numericOrderId = Number(orderId);
  const { isAuthenticated, isLoading: isAuthLoading, logout } = useAuth();
  const [order, setOrder] = useState<Order | null>(null);
  const [options, setOptions] = useState<PaymentOptions | null>(null);
  const [gateway, setGateway] = useState<Payment["gateway"]>("zarinpal");
  const [confirmed, setConfirmed] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  const [isRequesting, setIsRequesting] = useState(false);
  const [errorMessage, setErrorMessage] = useState("");

  const handleUnauthorized = useCallback(() => {
    clearTokens();
    logout();
    setErrorMessage("نشست شما منقضی شده است. لطفاً دوباره وارد شوید.");
  }, [logout]);

  useEffect(() => {
    if (isAuthLoading) return;

    async function loadOrder() {
      if (!isAuthenticated || !Number.isFinite(numericOrderId)) {
        setIsLoading(false);
        return;
      }
      const accessToken = getAccessToken();
      if (!accessToken) {
        handleUnauthorized();
        setIsLoading(false);
        return;
      }
      try {
        const loadedOrder = await getOrder(accessToken, numericOrderId);
        setOrder(loadedOrder);
        const paymentOptions = await getPaymentOptions(accessToken, numericOrderId);
        setOptions(paymentOptions);
        if (paymentOptions.active_gateway) setGateway(paymentOptions.active_gateway);
      } catch (error) {
        if (error instanceof APIError && error.status === 401) {
          handleUnauthorized();
        } else {
          setErrorMessage("سفارش پیدا نشد یا امکان پرداخت آن وجود ندارد.");
        }
      } finally {
        setIsLoading(false);
      }
    }

    loadOrder();
  }, [handleUnauthorized, isAuthenticated, isAuthLoading, numericOrderId]);

  async function handlePayment() {
    if (!order || !confirmed || isRequesting) return;
    const accessToken = getAccessToken();
    if (!accessToken) {
      handleUnauthorized();
      return;
    }

    setIsRequesting(true);
    setErrorMessage("");
    try {
      const payment = await requestPayment(accessToken, order.id, gateway);
      if (!payment.payment_url) {
        if (payment.attempt_lifecycle === "uncertain") {
          setErrorMessage("وضعیت درخواست پرداخت در حال بررسی است. برای جلوگیری از ایجاد پرداخت تکراری، فعلاً درخواست دیگری ثبت نکنید.");
          setIsRequesting(false);
          return;
        }
        throw new Error("Payment URL was not returned.");
      }
      window.location.assign(payment.payment_url);
    } catch (error) {
      if (error instanceof APIError && error.status === 401) {
        handleUnauthorized();
      } else {
        setErrorMessage("آماده‌سازی درگاه پرداخت انجام نشد. لطفاً دوباره تلاش کنید.");
      }
      setIsRequesting(false);
    }
  }

  if (isAuthLoading || isLoading) {
    return <StateCard>در حال آماده‌سازی پرداخت...</StateCard>;
  }

  if (!isAuthenticated) {
    return (
      <StateCard>
        <LogIn className="mx-auto size-9 text-coral" aria-hidden="true" />
        <p className="mt-4">برای پرداخت سفارش وارد حساب کاربری خود شوید.</p>
        <Button asChild className="mt-5" variant="coral">
          <Link href="/login">ورود به حساب کاربری</Link>
        </Button>
      </StateCard>
    );
  }

  return (
    <section className="mx-auto max-w-3xl px-4 py-12 sm:px-6">
      <div className="rounded-[2rem] bg-white p-6 shadow-sm dark:bg-slate-900/80 sm:p-8">
        <span className="flex size-16 items-center justify-center rounded-3xl bg-coral/10 text-coral">
          <CreditCard className="size-8" aria-hidden="true" />
        </span>
        <p className="mt-6 text-sm font-bold text-coral">انتخاب روش پرداخت</p>
        <h1 className="mt-2 text-3xl font-black text-ink dark:text-white">
          سفارش شماره {toPersianDigits(orderId)}
        </h1>
        {order && options ? (
          <div className="mt-6 rounded-3xl bg-cream p-5 dark:bg-slate-950/60">
            {options.active_attempt_lifecycle === "uncertain" ? (
              <p className="mb-4 rounded-xl bg-amber-50 px-4 py-3 text-sm font-bold leading-7 text-amber-800 dark:bg-amber-950/40 dark:text-amber-100">
                نتیجه درخواست قبلی هنوز قطعی نیست و در حال بررسی است. تا تعیین تکلیف، امکان ثبت درخواست پرداخت دیگری وجود ندارد.
              </p>
            ) : null}
            {options.zarinpal.available ? <label className="flex cursor-pointer items-start gap-3 border-b border-ink/10 pb-4 dark:border-white/10">
              <input checked={gateway === "zarinpal"} disabled={Boolean(options.active_gateway && options.active_gateway !== "zarinpal")} className="mt-1 accent-coral disabled:opacity-50" name="payment_gateway" onChange={() => { setGateway("zarinpal"); setConfirmed(false); }} type="radio" />
              <span className="flex-1">
                <strong className="block text-ink dark:text-white">پرداخت آنلاین</strong>
                <span className="mt-1 block text-sm text-ink/60 dark:text-white/60">پرداخت آنلاین از طریق درگاه بانکی</span>
              </span>
            </label> : null}
            {options.torobpay.available && options.torobpay.eligible ? (
              <label className="flex cursor-pointer items-start gap-3 border-b border-ink/10 py-4 dark:border-white/10">
                <input checked={gateway === "torobpay"} disabled={Boolean(options.active_gateway && options.active_gateway !== "torobpay")} className="mt-1 accent-coral disabled:opacity-50" name="payment_gateway" onChange={() => { setGateway("torobpay"); setConfirmed(false); }} type="radio" />
                <span className="flex-1">
                  <strong className="block text-ink dark:text-white">خرید اعتباری ترب‌پی</strong>
                  <span className="mt-1 block text-sm text-ink/60 dark:text-white/60">پرداخت اعتباری و اقساطی از طریق ترب‌پی، در صورت تأیید صلاحیت</span>
                </span>
              </label>
            ) : null}
            {(() => {
              const quote = gateway === "zarinpal" ? options.zarinpal : options.torobpay;
              return <div className="mt-4 space-y-3">
                <PriceRow label="مبلغ کالاها" value={quote.subtotal_amount} />
                <PriceRow label="تخفیف کد خرید" value={-quote.coupon_discount_amount} />
                <PriceRow
                  label={gateway === "zarinpal"
                    ? `تخفیف پرداخت آنلاین (${toPersianDigits(quote.online_discount_percentage)}٪)`
                    : "تخفیف پرداخت آنلاین"}
                  value={-quote.online_discount_amount}
                />
                <PriceRow label="هزینه ارسال" value={quote.shipping_amount} />
                <div className="flex items-center justify-between border-t border-ink/10 pt-4 dark:border-white/10">
                  <span className="font-black text-ink dark:text-white">مبلغ نهایی با {gateway === "zarinpal" ? "پرداخت آنلاین" : "ترب‌پی"}</span>
                  <strong className="text-lg text-ink dark:text-white">{formatToman(quote.total_amount)}</strong>
                </div>
              </div>;
            })()}
            <label className="mt-5 flex cursor-pointer items-start gap-3 text-sm leading-6 text-ink/70 dark:text-white/70">
              <input checked={confirmed} className="mt-1 accent-coral" onChange={(event) => setConfirmed(event.target.checked)} type="checkbox" />
              <span>روش پرداخت انتخاب‌شده و مبلغ نهایی را تأیید می‌کنم.</span>
            </label>
          </div>
        ) : null}
        <p className="mt-5 text-sm leading-7 text-ink/60 dark:text-white/60">
          با انتخاب دکمه پرداخت به درگاه انتخاب‌شده منتقل می‌شوید. نتیجه
          نهایی پرداخت فقط پس از تأیید سرور نمایش داده می‌شود.
        </p>
        {errorMessage ? (
          <p className="mt-5 rounded-2xl bg-rose-50 px-4 py-3 text-sm font-bold text-rose-700 dark:bg-rose-950/40 dark:text-rose-100">
            {errorMessage}
          </p>
        ) : null}
        <div className="mt-7 flex flex-col gap-3 sm:flex-row">
          {order?.can_retry_payment ? (
            <Button
              disabled={isRequesting || !confirmed || !options || (gateway === "torobpay" && !options.torobpay.eligible)}
              onClick={handlePayment}
              type="button"
              variant="coral"
            >
              {isRequesting ? "در حال انتقال به درگاه..." : "تأیید و ادامه پرداخت"}
            </Button>
          ) : null}
          <Button asChild variant="outline">
            <Link href={`/account/orders/${orderId}`}>مشاهده جزئیات سفارش</Link>
          </Button>
        </div>
      </div>
    </section>
  );
}

function StateCard({ children }: { children: React.ReactNode }) {
  return (
    <section className="mx-auto max-w-3xl px-4 py-12 sm:px-6">
      <div className="rounded-[2rem] bg-white p-10 text-center text-sm font-black text-ink/60 shadow-sm dark:bg-slate-900/80 dark:text-white/70">
        {children}
      </div>
    </section>
  );
}

function PriceRow({ label, value }: { label: string; value: number }) {
  return (
    <div className="flex items-center justify-between gap-4 text-sm">
      <span className="text-ink/60 dark:text-white/60">{label}</span>
      <span className="font-bold text-ink dark:text-white">
        {value < 0 ? "−" : ""}{formatToman(Math.abs(value))}
      </span>
    </div>
  );
}
