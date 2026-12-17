import { apiClient } from "@/lib/api/client";
import { trackEvent } from "@/lib/analytics";
import type { Payment, PaymentOptions } from "@/types/api";

export function getPaymentOptions(accessToken: string, orderId: number) {
  return apiClient.get<PaymentOptions>("/payments/options/", {
    token: accessToken,
    params: { order_id: orderId },
  });
}

export async function requestPayment(
  accessToken: string,
  orderId: number,
  gateway: Payment["gateway"] = "zarinpal",
) {
  const payment = await apiClient.post<Payment>(
    "/payments/request/",
    { order_id: orderId, gateway },
    { token: accessToken },
  );

  if (payment.payment_url) {
    trackEvent("payment_started", { amount: payment.amount });
  }

  return payment;
}
