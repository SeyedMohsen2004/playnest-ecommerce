export type PaginatedResponse<T> = {
  count: number;
  next: string | null;
  previous: string | null;
  results: T[];
};

export type Category = {
  id: number;
  name: string;
  slug: string;
  parent: number | null;
  description: string;
  is_active: boolean;
  created_at: string;
  updated_at: string;
};

export type Brand = {
  id: number;
  name: string;
  slug: string;
  description: string;
  is_active: boolean;
  created_at: string;
  updated_at: string;
};

export type ProductImage = {
  id: number;
  image: string;
  alt_text: string;
  is_main: boolean;
  created_at: string;
};

export type Product = {
  id: number;
  name: string;
  slug: string;
  description: string;
  short_description: string | null;
  sku: string;
  price: number;
  discount_price: number | null;
  final_price: number;
  stock: number;
  is_in_stock: boolean;
  age_group: "0_2" | "3_5" | "6_8" | "9_12" | "12_plus";
  gender: "unisex" | "boy" | "girl";
  is_active: boolean;
  is_featured: boolean;
  category: number | Category;
  category_detail?: Category | null;
  brand: number | Brand | null;
  brand_detail?: Brand | null;
  images?: ProductImage[];
  main_image?: ProductImage | null;
  average_rating?: number | string | null;
  review_count?: number;
  created_at: string;
  updated_at?: string;
};

export type ProductListItem = Product & {
  category: Category;
  brand: Brand | null;
  main_image: ProductImage | null;
};

export type ProductDetail = Product & {
  category: number;
  category_detail: Category;
  brand: number | null;
  brand_detail: Brand | null;
  images: ProductImage[];
};

export type ProductReview = {
  id: number;
  user_name: string;
  product: string;
  rating: number;
  comment: string;
  is_approved: boolean;
  created_at: string;
  updated_at: string;
};

export type HomepageSectionKey =
  | "hero_slider"
  | "popular_marquee"
  | "latest_carousel"
  | "board_games"
  | "construction"
  | "featured_products"
  | "educational";

export type HomepageProductSlot = {
  id: number;
  section: HomepageSectionKey;
  product: Product;
  title_override: string;
  subtitle_override: string;
  badge_text: string;
  sort_order: number;
};

export type HomepageSectionsResponse = Record<
  HomepageSectionKey,
  HomepageProductSlot[]
>;

export type User = {
  id: number;
  phone_number: string;
  first_name: string;
  last_name: string;
  email?: string;
  is_phone_verified?: boolean;
  date_joined?: string;
};

export type AuthResponse = {
  access: string;
  user: User;
};

export type PendingRegistrationResponse = {
  message: string;
  retry_after: number;
};

export type RegisterPayload = {
  phone_number: string;
  first_name: string;
  last_name: string;
  email?: string;
  password: string;
  password_confirm: string;
};

export type LoginPayload = {
  phone_number: string;
  password: string;
};

export type VerifyRegistrationPayload = {
  phone_number: string;
  code: string;
};

export type ResendRegistrationPayload = {
  phone_number: string;
};

export type PasswordResetRequestPayload = {
  phone_number: string;
};

export type PasswordResetConfirmPayload = {
  phone_number: string;
  code: string;
  new_password: string;
  password_confirm: string;
};

export type MessageResponse = {
  message: string;
};

export type CartItem = {
  id: number;
  product: Product;
  quantity: number;
  line_total?: number;
  subtotal?: number;
  created_at?: string;
};

export type Cart = {
  id?: number;
  items: CartItem[];
  total_items: number;
  total_price?: number;
  subtotal?: number;
  subtotal_amount?: number;
};

export type ShippingZone = "tabriz" | "nationwide";

export type ShippingRate = {
  label: string;
  fee: number;
};

export type ShippingRatesResponse = Record<ShippingZone, ShippingRate>;

export type Coupon = {
  id: number;
  code: string;
  discount_type: "percentage" | "fixed";
  discount_value: number;
  max_discount_amount: number | null;
  min_order_amount: number;
  usage_limit: number | null;
  used_count: number;
  starts_at: string | null;
  expires_at: string | null;
  is_active: boolean;
  created_at: string;
  updated_at: string;
};

export type OrderItem = {
  id: number;
  product: number | Product;
  product_slug?: string;
  product_image?: ProductImage | null;
  product_name: string;
  product_price: number;
  unit_price?: number;
  quantity: number;
  line_total: number;
  total_price?: number;
};

export type Order = {
  postal_tracking_code?: string | null;
  id: number;
  user?: number | User;
  status:
    | "pending"
    | "payment_failed"
    | "paid"
    | "processing"
    | "shipped"
    | "delivered"
    | "cancelled";
  status_label?: string;
  payment_status?: "pending" | "paid" | "failed" | "cancelled" | null;
  payment_status_label?: string | null;
  payment_ref_id?: string | null;
  can_retry_payment?: boolean;
  can_cancel?: boolean;
  can_edit_shipping_info?: boolean;
  stock_reduced: boolean;
  requires_manual_review: boolean;
  manual_review_message?: string | null;
  coupon: number | Coupon | null;
  subtotal_amount: number;
  discount_amount: number;
  shipping_zone: ShippingZone | null;
  shipping_zone_display: string;
  shipping_cost: number;
  total_amount: number;
  shipping_address: string;
  shipping_city?: string;
  shipping_province?: string;
  postal_code: string;
  recipient_name: string;
  recipient_phone: string;
  items?: OrderItem[];
  created_at: string;
  updated_at: string;
};

export type CheckoutPayload = {
  shipping_address: string;
  postal_code: string;
  shipping_city: string;
  shipping_province: string;
  recipient_name: string;
  recipient_phone: string;
  shipping_zone: ShippingZone;
  coupon_code?: string;
};

export type OrderShippingPayload = {
  shipping_address?: string;
  postal_code?: string;
  recipient_name?: string;
  recipient_phone?: string;
};

export type CheckoutResponse = Order | { order: Order };

export type CouponPreviewResponse = {
  subtotal?: number;
  subtotal_amount?: number;
  discount?: number;
  discount_amount?: number;
  shipping?: number;
  shipping_cost?: number;
  total?: number;
  total_amount?: number;
  message?: string;
};

export type Payment = {
  id: number;
  order: number | Order;
  gateway: "zarinpal" | "torobpay";
  amount: number;
  coupon_discount_amount: number;
  online_discount_percentage: number;
  online_discount_amount: number;
  shipping_amount: number;
  status: "pending" | "paid" | "failed" | "cancelled";
  attempt_lifecycle: "open" | "uncertain" | "terminal";
  request_stage: "not_started" | "eligibility_check" | "create_request_sent" | "authority_or_token_received";
  ref_id: string | null;
  card_pan: string | null;
  payment_url?: string | null;
  created_at: string;
  updated_at: string;
  paid_at: string | null;
  verified_at: string | null;
};

export type PaymentQuote = {
  subtotal_amount: number;
  coupon_discount_amount: number;
  online_discount_percentage: number;
  online_discount_amount: number;
  shipping_amount: number;
  total_amount: number;
  available: boolean;
};

export type PaymentOptions = {
  discount_percentage: number;
  active_gateway?: "zarinpal" | "torobpay" | null;
  active_attempt_lifecycle?: "open" | "uncertain" | "terminal" | null;
  active_request_stage?: Payment["request_stage"] | null;
  zarinpal: PaymentQuote;
  torobpay: PaymentQuote & {
    eligible: boolean;
    title_message: string;
    description: string;
  };
};
